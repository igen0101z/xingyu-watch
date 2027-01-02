from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import httpx

from ..config import GatewaySettings
from ..lang import tr
from ..language_rules import EMOTIONS, after_a_tool, before_the_rules, fitting, pattern
from ..languages import Speech, on_screen, speech_of
from ..mcp_manager import (
    McpManager,
    format_mcp_tools_anthropic,
    inject_mcp_prompt_hint_into_text,
)
from ..model_profiles import (
    LLMHTTPError,
    ModelNotSelectedError,
    ModelProfile,
    ModelProfileManager,
    ModelProfileUpdate,
    broken_off,
    classify_llm_http_error,
    error_in_stream,
    format_llm_http_error,
    missing_model_message,
    refused_for_content,
)
from ..profiles import (
    CharacterProfile,
    ProfileManager,
    annotate_user_message_with_time,
    split_system_prompt_for_caching,
)
from ..storage import key_in_use
from ..usage_billing import AnswerUsage, estimate_messages_tokens, estimate_tokens_for_text
from ..web_search import (
    WebSearch,
    parse_web_search_args,
)
from .base import (
    EngineCallbacks,
    VoiceEngine,
)
from ..voice_service import VoiceService, explain_service_error
from .history import for_model
from .refused_tools import ONE_OF_THEM, RefusedTools, about_one_tool, takes_no_search, takes_no_tools
from .reply_pipeline import ReplyPipeline, no_tool_now, reason_for_log

logger = logging.getLogger("watchbot.anthropic")

ANTHROPIC_API_VERSION = "2023-06-01"
ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"

ANTHROPIC_WEB_SEARCH_TOOL: dict[str, Any] = {
    "type": "web_search_20250305",
    "name": "web_search",
    "max_uses": 3,
}

ANTHROPIC_WEB_SEARCH_HINT = (
    "【即時聯網查詢能力】你已內建即時網路搜尋工具（web_search）。"
    "當主人詢問今天天氣、氣溫、最新新聞、股價、匯率、賽果或任何需要最新資訊的問題時，"
    "請直接靜默呼叫 web_search（絕對不要在呼叫工具前先輸出「讓我查一下」「請稍等」等過渡句），"
    "取得最新事實後再以你的角色口吻簡短自然回覆結果（1～3 句）；"
    "絕對不要說自己「無法上網」或「查不到即時資料」，也不要唸出網址或引用標記。"
    "【重要】即使搜尋結果是中文或英文，最終回覆仍必須 100% 嚴格遵守下方規定的語言模式與字幕格式（若目前為日本語模式，務必把查到的事實自然翻成純日語，嚴格照每行 `純日語||台灣繁體中文` 輸出，絕不可改回中文）。"
)


ANTHROPIC_WEB_SEARCH_HINT_JA_BILINGUAL = (
    "【Web検索ツール使用ルール】あなたはリアルタイム検索ツール（web_search）を持っています。"
    "天気・気温・ニュース・最新情報を聞かれたら、前置き（「調べます」「お待ちください」など）は一切出力せず、"
    "無言で直接 web_search を呼び出し、結果を得た後にキャラクター口調で1〜3文にまとめて返答してください。"
    "検索結果が中国語や英語であっても、返答は必ず「[感情タグ] 純粋な日本語||自然な台湾繁体字中国語」の形式を厳守し、URLや引用番号は出力しないでください。"
)

ANTHROPIC_WEB_SEARCH_HINT_JA_ONLY = (
    "【Web検索ツール使用ルール】あなたはリアルタイム検索ツール（web_search）を持っています。"
    "天気・気温・ニュース・最新情報を聞かれたら、前置きは一切出力せず無言で直接 web_search を呼び出し、"
    "検索結果が中国語や英語であっても、必ず「[感情タグ] 純粋な日本語」のみで1〜3文にまとめて返答してください（URLや引用番号は禁止）。"
)


ANTHROPIC_WEB_SEARCH_HINT_EN = (
    "【Web search tool】You have a live web search tool (web_search). When you are asked about the weather, news, prices or "
    "anything else that needs current information, call web_search directly and silently, without saying that you will look it "
    "up. Then sum up what you found in 1 to 3 sentences in your own voice. The results may be in Chinese or another language: "
    "your answer still keeps to the form “[emotion tag] {form}”. Leave out URLs and citation marks."
)


def _search_hint(speech: Speech) -> str:
    if speech.say == "en":
        return ANTHROPIC_WEB_SEARCH_HINT_EN.replace("{form}", pattern(speech) if speech.translated else "natural English")
    if speech.say == "ja":
        if not speech.translated:
            return ANTHROPIC_WEB_SEARCH_HINT_JA_ONLY
        return ANTHROPIC_WEB_SEARCH_HINT_JA_BILINGUAL.replace("自然な台湾繁体字中国語", "自然な英語" if speech.reads == "en" else "自然な台湾繁体字中国語")
    return fitting(ANTHROPIC_WEB_SEARCH_HINT, speech)


def _search_reminder(speech: Speech) -> str:
    """Goes with the newest message: search results in Chinese pull Claude back to Chinese."""
    if speech.say == "ja":
        if speech.translated:
            return (
                "\n\n（返信フォーマット厳守：検索結果が中国語や英語であっても、必ず先頭に [neutral]/[happy]/[shy]/[excited]/[thinking]/[surprised] を付け、"
                f"各文を「純粋な日本語||{'自然な英語' if speech.reads == 'en' else '自然な台湾繁体字中国語'}」の1〜3行で出力してください。中国語だけの文や前置きは禁止。）"
            )
        return "\n\n（返信フォーマット厳守：検索結果が中国語や英語であっても、必ず先頭に感情タグを付け、純粋な日本語のみで1〜3文出力してください。）"
    form = f"1 to 3 lines in the form “{pattern(speech)}”" if speech.translated else "1 to 3 sentences in English only"
    return f"\n\n(Format: even if the search results are in Chinese, begin with one emotion tag ({EMOTIONS}) and write {form}. No introduction.)"


def _inject_anthropic_search_hint(sys_text: str, speech: Speech) -> str:
    """Insert the web search hint in front of the rules for the language, so that the form of the answer always takes top priority."""
    hint = _search_hint(speech)
    if not sys_text:
        return hint
    if "web_search" in sys_text or "即時聯網" in sys_text or "Web検索ツール" in sys_text:
        return sys_text
    return before_the_rules(sys_text, hint)


_WEB_SEARCH_RE = re.compile(r"web[ _]search\w*", re.IGNORECASE)
# Any family name is accepted, so a new model line needs no change here
_CLAUDE_VER_FAMILY_FIRST_RE = re.compile(
    r"claude-[a-z]+-(\d{1,2})(?:[.-](\d{1,2})(?=$|[-@:\s]))?(?=$|[-@:\s])"
)
_CLAUDE_VER_NUM_FIRST_RE = re.compile(
    r"claude-(\d{1,2})(?:[.-](\d{1,2})(?=$|[-@:\s]))?(?=$|[-@:\s])"
)


def _parse_claude_version(model: str) -> tuple[int, int] | None:
    """Parse (major, minor) Claude version from model IDs without matching 8-digit date suffixes."""
    low = (model or "").strip().lower()
    m = _CLAUDE_VER_FAMILY_FIRST_RE.search(low) or _CLAUDE_VER_NUM_FIRST_RE.search(low)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or 0)


def _model_deprecates_temperature(model: str) -> bool:
    """Claude 5.x+ and Opus 4.7+ adaptive models deprecate the `temperature` parameter."""
    low = (model or "").strip().lower()
    ver = _parse_claude_version(low)
    if ver is None:
        return False
    major, minor = ver
    if major >= 5:
        return True
    if "opus" in low and (major, minor) >= (4, 7):
        return True
    return False


def resolve_supports_temperature(model: str, override: bool | None) -> bool:
    """Resolve whether `temperature` should be sent (explicit bool override wins; None uses version heuristic)."""
    if override is not None:
        return bool(override)
    return not _model_deprecates_temperature(model)


def resolve_supports_disable_thinking(model: str, override: bool | None) -> bool:
    """Resolve whether `thinking: {type: disabled}` is supported (explicit override wins; None defaults True)."""
    if override is not None:
        return bool(override)
    return True


def normalize_anthropic_base_url(raw_url: str) -> str:
    """Normalize an Anthropic API root URL (accepts https://api.anthropic.com or .../v1 or .../v1/messages)."""
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ANTHROPIC_DEFAULT_BASE_URL
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    if url.endswith("/v1/messages"):
        url = url[: -len("/v1/messages")]
    elif url.endswith("/v1"):
        url = url[: -len("/v1")]
    return url.rstrip("/")


def normalize_anthropic_messages(messages: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
    """Split system prompts out and enforce Anthropic's strict alternating user/assistant turn rules."""
    sys_parts: list[str] = []
    convo: list[dict[str, str]] = []
    for m in messages:
        role = (m.get("role") or "").strip().lower()
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        if role == "system":
            sys_parts.append(content)
            continue
        if role not in ("user", "assistant"):
            continue
        # Anthropic requires the conversation array to begin with a 'user' turn
        if not convo and role == "assistant":
            continue
        if convo and convo[-1]["role"] == role:
            convo[-1]["content"] = f"{convo[-1]['content']}\n{content}"
        else:
            convo.append({"role": role, "content": content})

    if not convo:
        convo.append({"role": "user", "content": "你好"})
    return "\n\n".join(sys_parts).strip(), convo


def estimate_anthropic_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    search_calls: int = 0,
) -> float:
    """Estimate Anthropic USD spend including Prompt Caching discounts and web_search fee."""
    low = (model or "").lower()
    if "opus" in low:
        in_rate, out_rate = 5.0, 25.0
    elif "sonnet" in low:
        in_rate, out_rate = 3.0, 15.0
    else:
        # Haiku 4.5 / 5.5 fast tier
        in_rate, out_rate = 1.0, 5.0
    cost = (
        (max(0, input_tokens) * in_rate)
        + (max(0, cache_creation_tokens) * in_rate * 1.25)
        + (max(0, cache_read_tokens) * in_rate * 0.10)
        + (max(0, output_tokens) * out_rate)
    ) / 1_000_000.0
    if search_calls > 0:
        cost += search_calls * 0.01
    return round(cost, 6)


class _AnthropicRetryStripField(Exception):
    def __init__(self, field: str, detail: str = "") -> None:
        super().__init__(detail)
        self.field = field
        self.detail = detail


class AnthropicEngine(VoiceEngine):
    """Native Anthropic Claude Messages API streaming engine + Mac Studio Qwen3-ASR / Qwen3-TTS voice pipeline."""

    name = "anthropic"

    def __init__(
        self,
        get_settings,
        voice_service: VoiceService,
        profile_mgr: ProfileManager | None = None,
        model_mgr: ModelProfileManager | None = None,
        mcp_mgr: McpManager | None = None,
    ) -> None:
        self._get_settings = get_settings
        self._voice = voice_service
        self._profile_mgr = profile_mgr
        self._model_mgr = model_mgr
        self._mcp_mgr = mcp_mgr
        self._refused_tools = RefusedTools()
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    def _active_profile(self) -> CharacterProfile | None:
        return self._profile_mgr.active_profile if self._profile_mgr is not None else None

    def _active_model_profile(self, prof: CharacterProfile | None = None) -> ModelProfile | None:
        if self._model_mgr is None:
            return None
        target = prof if prof is not None else self._active_profile()
        return self._model_mgr.resolve_for_character(target)

    def _get_http_client(self) -> httpx.AsyncClient:
        cur_loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not cur_loop:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=10.0),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
            self._http_loop = cur_loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None
        self._http_loop = None

    def _headers(self, api_key: str) -> dict[str, str]:
        key_in_use.set(api_key.strip())
        return {
            "x-api-key": api_key.strip(),
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }

    def _to_display(self, text: str, so_far: str = "") -> str:
        return on_screen(self.settings, text, so_far)

    async def test_connection(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        model_profile: ModelProfile | None = None,
    ) -> dict[str, Any]:
        mp = model_profile if model_profile is not None else self._active_model_profile()
        eff_base = normalize_anthropic_base_url(
            (base_url if base_url is not None else (mp.llm_base_url if mp else "")) or ANTHROPIC_DEFAULT_BASE_URL
        )
        eff_key = (api_key if api_key is not None else (mp.llm_api_key if mp else "")).strip()
        eff_model = (model if model is not None else (mp.llm_model if mp else "")).strip()

        if not eff_model:
            return {"ok": False, "base_url": eff_base, "model": "", "error": missing_model_message(mp.name if mp else "Claude")}
        if not eff_key:
            return {"ok": False, "error": tr("尚未設定 Anthropic API Key")}

        client = self._get_http_client()
        try:
            resp = await client.get(
                f"{eff_base}/v1/models",
                headers=self._headers(eff_key),
                timeout=httpx.Timeout(12.0, connect=6.0),
            )
            if resp.status_code == 200:
                data = resp.json()
                models = [str(m.get("id")) for m in (data.get("data") or []) if m.get("id")]
                return {
                    "ok": True,
                    "base_url": eff_base,
                    "model": eff_model,
                    "models_count": len(models),
                    "model_found": (eff_model in models) if models else True,
                    "models": models[:25],
                }
            return {
                "ok": False,
                "base_url": eff_base,
                "model": eff_model,
                "error": format_llm_http_error(resp.status_code, resp.text, content_type=resp.headers.get("content-type", ""), model=eff_model),
            }
        except Exception as exc:
            return {"ok": False, "base_url": eff_base, "model": eff_model, "error": explain_service_error(exc, kind="llm")}

    async def _stream_llm_and_tts(
        self,
        messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        s = self.settings
        prof = self._active_profile()
        mp = self._active_model_profile(prof)
        if mp is None:
            raise RuntimeError(tr("找不到可用的 Anthropic 模型設定檔"))

        base_url = normalize_anthropic_base_url(mp.llm_base_url)
        api_key = (mp.llm_api_key or "").strip()
        model = (mp.llm_model or "").strip()
        if not model:
            raise ModelNotSelectedError(missing_model_message(mp.name))
        if not api_key:
            raise RuntimeError(tr("模型「{name}」尚未設定 Anthropic API Key，請前往「設定 → 對話模型」設定。", name=mp.name))

        speech = speech_of(prof, s)
        temperature = float(mp.llm_temperature if mp.llm_temperature is not None else 0.75)
        web_search = WebSearch(s)
        search_mode = mp.resolved_search_mode()
        use_native_search = search_mode == "native"
        use_search_service = (search_mode == "searxng") and web_search.ready
        mcp_tools = (
            self._mcp_mgr.get_tools_for_profile(
                prof.id if prof else None,
                profile_mcp_enabled=getattr(prof, "mcp_enabled", True) if prof else True,
            )
            if self._mcp_mgr is not None
            else []
        )
        mcp_tool_names = {t.full_name for t in mcp_tools}
        enable_web_search = use_native_search or use_search_service
        disable_thinking = bool(mp.llm_disable_thinking)
        supports_temperature = resolve_supports_temperature(model, mp.llm_supports_temperature)
        supports_disable_thinking = resolve_supports_disable_thinking(model, mp.llm_supports_disable_thinking)
        effective_disable_thinking = disable_thinking and supports_disable_thinking
        base_max_tokens = int(mp.llm_max_tokens if mp.llm_max_tokens is not None else 360)
        if effective_disable_thinking:
            max_tokens = max(base_max_tokens, 640 if (speech.translated or enable_web_search) else 480)
        else:
            # Thinking models share max_tokens between hidden reasoning and visible reply!
            max_tokens = max(base_max_tokens, 1600)

        min_chunk_chars = max(4, int(s.omlx_tts_min_chunk_chars))
        async with ReplyPipeline(
            callbacks=callbacks,
            synthesize_sentence=self._voice.synthesize_sentence,
            profile=prof,
            speech=speech,
            to_display=self._to_display,
            min_chunk_chars=min_chunk_chars,
            normal_min_chars=max(min_chunk_chars + 6, 16),
            engine_label="Anthropic",
            strip_final_text=False,
            logger_obj=logger,
        ) as pipeline:
            def _what_it_reads(*, tools: bool) -> tuple[str, list[dict[str, Any]]]:
                sys_text, convo_msgs = normalize_anthropic_messages(effective_messages)
                if enable_web_search and tools:
                    sys_text = _inject_anthropic_search_hint(sys_text, speech)
                if mcp_tools and tools:
                    sys_text = inject_mcp_prompt_hint_into_text(sys_text, mcp_tools)
                # An ephemeral reminder on the last user message (never stored in history); the cached system prompt stays untouched.
                if speech.say != "zh" and enable_web_search and tools and convo_msgs and convo_msgs[-1].get("role") == "user":
                    convo_msgs = [*convo_msgs[:-1], {**convo_msgs[-1], "content": f"{convo_msgs[-1]['content']}{_search_reminder(speech)}"}]
                return sys_text, convo_msgs

            def _in_blocks(sys_text: str) -> list[dict[str, Any]]:
                static_sys, dynamic_sys = split_system_prompt_for_caching(sys_text)
                sys_blocks: list[dict[str, Any]] = [
                    {
                        "type": "text",
                        "text": static_sys,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
                if dynamic_sys:
                    sys_blocks.append({"type": "text", "text": dynamic_sys})
                return sys_blocks

            await callbacks.on_status("thinking")
            search_alone = RefusedTools.about(mp.id, base_url, model, "native", ())
            if use_native_search and mcp_tools and search_alone in self._refused_tools:
                use_native_search = enable_web_search = False
                await self._refused_tools.tell(search_alone, callbacks)
            offered = RefusedTools.about(mp.id, base_url, model, "native" if use_native_search else "searxng" if use_search_service else "", mcp_tool_names)
            refused_now: list[tuple] = []
            without_tools = offered in self._refused_tools
            if without_tools:
                await self._refused_tools.tell(offered, callbacks)
            effective_messages = for_model(messages, speech)
            sys_text, convo_msgs = _what_it_reads(tools=not without_tools)

            payload: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "messages": convo_msgs,
                "stream": True,
            }
            if supports_temperature:
                payload["temperature"] = temperature
            if effective_disable_thinking:
                payload["thinking"] = {"type": "disabled"}
            if sys_text:
                payload["system"] = _in_blocks(sys_text)
            ant_tools: list[dict[str, Any]] = []
            if use_native_search:
                ant_tools.append(dict(ANTHROPIC_WEB_SEARCH_TOOL))
            elif use_search_service:
                ant_tools.append(web_search.tool("anthropic"))
            if mcp_tools:
                ant_tools.extend(format_mcp_tools_anthropic(mcp_tools))
            if ant_tools and not without_tools:
                payload["tools"] = ant_tools

            client = self._get_http_client()
            headers = self._headers(api_key)
            url = f"{base_url}/v1/messages"

            used_web_search = False
            search_calls = 0
            server_in_tokens = 0
            server_out_tokens = 0
            cache_create_tokens = 0
            cache_read_tokens = 0
            has_server_usage = False
            used = AnswerUsage()
            stop_reason, refused = "", False

            def _build_usage(final_text: str, *, stopped: bool = False) -> dict[str, Any]:
                cached = cache_create_tokens + cache_read_tokens
                if stopped:
                    eff_in, eff_out, estimated = used.when_stopped()
                elif has_server_usage:
                    eff_in, eff_out, estimated = server_in_tokens + cached, server_out_tokens, False
                else:
                    eff_in, eff_out, estimated = estimate_messages_tokens(effective_messages), estimate_tokens_for_text(final_text), True
                eff_search = max(search_calls, 1 if used_web_search else 0)
                est_cost = estimate_anthropic_cost_usd(
                    model,
                    eff_in - cached,
                    eff_out,
                    cache_creation_tokens=cache_create_tokens,
                    cache_read_tokens=cache_read_tokens,
                    search_calls=(eff_search if use_native_search else 0),
                )
                return {
                    "model_profile_id": mp.id,
                    "provider": "anthropic",
                    "model": model,
                    "input_tokens": eff_in,
                    "output_tokens": eff_out,
                    "search_calls": eff_search,
                    "cost_usd": est_cost,
                    "estimated": estimated,
                }

            async def _consume_anthropic_sse(req_payload: dict[str, Any]) -> list[dict[str, Any]]:
                nonlocal used_web_search, search_calls, server_in_tokens, server_out_tokens
                nonlocal cache_create_tokens, cache_read_tokens, has_server_usage, stop_reason
                stop_reason = ""
                client_tool_blocks: dict[int, dict[str, Any]] = {}
                search_failed = False
                async with client.stream("POST", url, headers=headers, json=req_payload) as resp:
                    if resp.status_code == 400:
                        body = await resp.aread()
                        body_text = body.decode("utf-8", errors="ignore")
                        ctype = (getattr(resp, "headers", None) or {}).get("content-type", "")
                        if refused_for_content(body_text) or classify_llm_http_error(400, body_text, content_type=ctype, model=model) == "model_not_found":
                            raise LLMHTTPError(400, body_text, content_type=ctype, model=model)
                        body_l = body.lower()
                        if "tools" in req_payload and (_WEB_SEARCH_RE.search(body_text) or b"tool" in body_l or takes_no_tools(body_text, model)):
                            raise _AnthropicRetryStripField("tools", body_text)
                        if "thinking" in req_payload and b"thinking" in body_l:
                            raise _AnthropicRetryStripField("thinking", body_text)
                        if isinstance(req_payload.get("system"), list) and b"cache_control" in body_l:
                            raise _AnthropicRetryStripField("cache_control", body_text)
                        if "temperature" in req_payload and b"temperature" in body_l:
                            raise _AnthropicRetryStripField("temperature", body_text)
                        raise LLMHTTPError(400, body_text, content_type=ctype, model=model)
                    if resp.status_code != 200:
                        body_text = (await resp.aread()).decode("utf-8", errors="ignore")
                        if "tools" in req_payload and resp.status_code in (404, 500) and takes_no_tools(body_text, model):  # OpenRouter, llama.cpp
                            raise _AnthropicRetryStripField("tools", body_text)
                        raise LLMHTTPError(
                            resp.status_code,
                            body_text,
                            content_type=(getattr(resp, "headers", None) or {}).get("content-type", ""),
                            model=model,
                        )

                    used.taken([{"content": sys_text}, *req_payload["messages"]])
                    pipeline.usage_builder = _build_usage
                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            ev = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        ev_type = str(ev.get("type") or "")
                        if ev_type != "error":
                            await self._refused_tools.confirm(refused_now, callbacks)
                        if ev_type == "message_start":
                            u = (ev.get("message") or {}).get("usage")
                            if isinstance(u, dict):
                                went_in, created, read = (int(u.get(key) or 0) for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                                server_in_tokens += went_in
                                cache_create_tokens += created
                                cache_read_tokens += read
                                used.reported(went_in + created + read, 0)  # its output is the first token only: the total comes at the end
                                if server_in_tokens or cache_create_tokens or cache_read_tokens:
                                    has_server_usage = True
                        elif ev_type == "content_block_start":
                            cb = ev.get("content_block") or {}
                            cb_type = cb.get("type")
                            if cb_type == "server_tool_use" and "search" in str(cb.get("name") or ""):
                                used_web_search = True
                                search_calls += 1
                                await pipeline.reset_for_tool_round(clear_buffers=True)
                                await callbacks.on_subtitle(tr("🔍 正在聯網搜尋即時資訊..."), False, False)
                            elif cb_type == "tool_use":
                                idx = int(ev.get("index", len(client_tool_blocks)))
                                given = cb.get("input", {})  # what is not a set of arguments stays that way, unless the parts bring one (C-66)
                                client_tool_blocks[idx] = {
                                    "id": str(cb.get("id") or f"toolu_{idx}"),
                                    "name": str(cb.get("name") or "web_search"),
                                    "input": given if isinstance(given, dict) else {},
                                    "instead": "" if isinstance(given, dict) else json.dumps(given, ensure_ascii=False),
                                    "raw_json": "",
                                }
                            elif cb_type == "web_search_tool_result":
                                search_failed = isinstance(cb.get("content"), dict)  # an error in place of what was found
                            elif cb_type in ("thinking", "redacted_thinking") and not search_failed:  # if no answer comes, that is the reason
                                pipeline.mark_reasoning_seen()
                        elif ev_type == "content_block_delta":
                            delta = ev.get("delta") or {}
                            d_type = delta.get("type")
                            used.wrote(delta.get("text"), delta.get("thinking"), delta.get("partial_json"))
                            if d_type == "text_delta" and not client_tool_blocks:
                                txt = str(delta.get("text") or "")
                                if not await pipeline.feed(txt):
                                    break
                            elif d_type == "input_json_delta":
                                idx = int(ev.get("index", 0))
                                if idx in client_tool_blocks:
                                    client_tool_blocks[idx]["raw_json"] += str(delta.get("partial_json") or "")
                        elif ev_type == "message_delta":
                            d_obj = ev.get("delta")
                            if isinstance(d_obj, dict) and d_obj.get("stop_reason"):
                                stop_reason = str(d_obj.get("stop_reason"))
                            u = ev.get("usage")
                            if isinstance(u, dict):
                                ot = int(u.get("output_tokens") or 0)
                                if ot:
                                    server_out_tokens += ot
                                    has_server_usage = True
                                    used.reported(0, ot)
                                stu = u.get("server_tool_use")
                                if isinstance(stu, dict):
                                    ws_reqs = int(stu.get("web_search_requests") or 0)
                                    if ws_reqs > 0:
                                        used_web_search = True
                                        search_calls = max(search_calls, ws_reqs)
                        elif ev_type == "message_stop":
                            break
                        elif ev_type == "error":
                            raw_err = json.dumps(ev, ensure_ascii=False)
                            if refused_for_content(raw_err) or classify_llm_http_error(404, raw_err, content_type="application/json", model=model) == "model_not_found":
                                raise LLMHTTPError(404, raw_err, content_type="application/json", model=model)
                            raise error_in_stream(ev, model) or broken_off()
                    else:
                        if not stop_reason:
                            raise broken_off()

                ordered_tools: list[dict[str, Any]] = []
                for idx in sorted(client_tool_blocks.keys()):
                    tb = client_tool_blocks[idx]
                    raw_j = tb.get("raw_json", "").strip() or tb["instead"]
                    if raw_j:
                        try:
                            parsed = json.loads(raw_j)
                            if isinstance(parsed, dict):
                                tb["input"] = parsed
                            else:
                                cut_off[tb["id"]] = raw_j
                        except json.JSONDecodeError:
                            if tb["name"] == "web_search":
                                q_s, tr_s = parse_web_search_args(raw_j)
                                tb["input"] = {"query": q_s, **({"time_range": tr_s} if tr_s else {})}
                            else:
                                cut_off[tb["id"]] = raw_j
                    ordered_tools.append({"type": "tool_use", "id": tb["id"], "name": tb["name"], "input": tb["input"]})
                return ordered_tools

            cut_off: dict[str, str] = {}  # what was asked of a tool, when it did not arrive whole
            has_client_tools = use_search_service or bool(mcp_tools)
            max_tool_rounds = 2 if has_client_tools else 0
            persisted_rejected_caps: set[str] = set()
            for round_idx in range(max_tool_rounds + 1):
                if has_client_tools and round_idx >= max_tool_rounds:
                    if use_native_search:
                        payload["tools"] = [dict(ANTHROPIC_WEB_SEARCH_TOOL)]
                    else:
                        payload.pop("tools", None)
                client_tools: list[dict[str, Any]] = []
                stripped_this_round: set[str] = set()
                for _attempt in range(5):
                    try:
                        client_tools = await _consume_anthropic_sse(payload)
                        break
                    except LLMHTTPError as exc:
                        if not exc.refused:
                            raise
                        stop_reason, refused = "refusal", True  # what came before it was shown already
                        stripped_this_round.clear()  # nobody knows whether the rest of the request was right
                        break
                    except _AnthropicRetryStripField as retry_exc:
                        logger.warning(
                            "Anthropic [%s] rejected '%s'; retrying without it.",
                            model,
                            retry_exc.field,
                        )
                        stripped_this_round.add(retry_exc.field)
                        if retry_exc.field == "cache_control":
                            payload["system"] = sys_text
                        elif retry_exc.field == "thinking":
                            payload.pop("thinking", None)
                            # If a model mandates thinking, give generous output budget so visible text never truncates!
                            payload["max_tokens"] = max(int(payload.get("max_tokens") or 512), 1600)
                        else:
                            payload.pop(retry_exc.field, None)
                            if retry_exc.field == "tools" and round_idx == 0:  # later it has used one, and what it found is among the messages
                                about_search = use_native_search and _WEB_SEARCH_RE.search(retry_exc.detail) is not None
                                only_search = about_search and bool(mcp_tools)
                                if only_search:  # an organization can have it switched off, and the external tools still work
                                    use_native_search = enable_web_search = False
                                    payload["tools"] = format_mcp_tools_anthropic(mcp_tools)
                                sys_text, payload["messages"] = _what_it_reads(tools=only_search)
                                if not sys_text:
                                    payload.pop("system", None)
                                else:  # not in blocks any more when `cache_control` was refused
                                    payload["system"] = _in_blocks(sys_text) if isinstance(payload["system"], list) else sys_text
                                if about_search:
                                    if takes_no_search(retry_exc.detail, model, _WEB_SEARCH_RE.pattern):
                                        refused_now.append(search_alone)
                                    else:  # it does not say that there is no search: the next question tries it again
                                        refused_now.append(RefusedTools.about(mp.id, base_url, model, ONE_OF_THEM, ()))
                                elif takes_no_tools(retry_exc.detail, model):
                                    refused_now[:] = [offered]  # the search is among them
                                elif about_one_tool(retry_exc.detail, model):
                                    refused_now.append(RefusedTools.about(mp.id, base_url, model, ONE_OF_THEM, mcp_tool_names))
                else:
                    client_tools = await _consume_anthropic_sse(payload)

                # Once a retry succeeds, persist rejected capability overrides so future turns skip the 400 round-trip.
                if stripped_this_round and self._model_mgr is not None:
                    cap_updates: dict[str, bool] = {}
                    if "temperature" in stripped_this_round and "temperature" not in persisted_rejected_caps:
                        cap_updates["llm_supports_temperature"] = False
                    if "thinking" in stripped_this_round and "thinking" not in persisted_rejected_caps:
                        cap_updates["llm_supports_disable_thinking"] = False
                    if cap_updates:
                        try:
                            cur_mp = self._model_mgr.get(mp.id)
                            if cur_mp is not None and (cur_mp.llm_model or "").strip() == (mp.llm_model or "").strip():
                                self._model_mgr.update(mp.id, ModelProfileUpdate(**cap_updates))
                                if "llm_supports_temperature" in cap_updates:
                                    persisted_rejected_caps.add("temperature")
                                if "llm_supports_disable_thinking" in cap_updates:
                                    persisted_rejected_caps.add("thinking")
                                logger.info(
                                    "Anthropic [%s] persisted rejected capabilities to model profile '%s': %s",
                                    model,
                                    mp.id,
                                    cap_updates,
                                )
                        except Exception as persist_exc:
                            logger.warning(
                                "Anthropic [%s] failed persisting capability override to '%s': %s",
                                model,
                                mp.id,
                                persist_exc,
                            )

                if not client_tools or no_tool_now(stop_reason) or not has_client_tools or round_idx >= max_tool_rounds:
                    break

                await pipeline.reset_for_tool_round(clear_buffers=True)
                await callbacks.on_subtitle(tr("🔍 正在聯網搜尋即時資訊..."), False, False)
                tool_results: list[dict[str, Any]] = []
                for tb in client_tools:
                    t_name = str(tb.get("name") or "")
                    if t_name == "web_search" and web_search.tool("anthropic") in payload.get("tools", ()):  # it can ask for what it was not offered
                        used_web_search = True
                        search_calls += 1
                        q_str, res_txt = await web_search.answer(tb.get("input") or {})
                        if q_str:
                            await callbacks.on_subtitle(tr("🔍 正在搜尋：{what}...", what=q_str[:24]), False, False)
                    elif t_name in mcp_tool_names and self._mcp_mgr is not None:
                        lbl, res_txt = await self._mcp_mgr.call_tool(
                            t_name,
                            cut_off.get(tb["id"]) or tb.get("input") or {},
                            profile_id=prof.id if prof else None,
                            profile_mcp_enabled=getattr(prof, "mcp_enabled", True) if prof else True,
                        )
                        await callbacks.on_subtitle(f"🧩 {lbl[:26]}...", False, False)
                    else:
                        res_txt = f"不支援的工具：{t_name}"
                    res_txt = after_a_tool(res_txt, speech)
                    tool_results.append({"type": "tool_result", "tool_use_id": tb["id"], "content": res_txt})

                payload["messages"] = [
                    *payload["messages"],
                    {"role": "assistant", "content": client_tools},
                    {"role": "user", "content": tool_results},
                ]

            # nothing is estimated for a question that was refused at once
            at_once = refused and round_idx == 0 and pipeline.ttft_sec is None and not has_server_usage
            result = await pipeline.finish(stop_reason=stop_reason, usage_builder=None if at_once else _build_usage, after_a_tool=round_idx > 0, wanted_a_tool=bool(client_tools))
            logger.info(
                "Anthropic [%s] done | stop=%s out=%d search=%s cache_read=%d ttft=%.2fs first_audio=%s total=%.2fs",
                model,
                reason_for_log(stop_reason),
                server_out_tokens,
                "yes" if used_web_search else ("armed" if "tools" in payload else "off"),
                cache_read_tokens,
                result.ttft_sec or 0.0,
                f"{result.first_audio_sec:.2f}s" if result.first_audio_sec is not None else "n/a",
                time.perf_counter() - pipeline.start_time,
            )
            return result.full_text, result.final_emotion

    async def handle_audio_turn(
        self,
        pcm16_16k: bytes,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
        *,
        prev_timestamp: float | None = None,
    ) -> tuple[str, str, str]:
        await callbacks.on_status("thinking")
        prof = self._active_profile()
        user_text = await self._voice.transcribe(pcm16_16k, profile=prof)
        if not user_text:
            await callbacks.on_status("idle")
            return "", "", "neutral"
        await callbacks.on_user_transcript(user_text, True)
        llm_user_text = annotate_user_message_with_time(
            user_text,
            prev_timestamp=prev_timestamp,
            gap_threshold_hours=self.settings.conversation_gap_notice_hours,
        )
        messages = [*history_messages, {"role": "user", "content": llm_user_text}]
        assistant_text, emotion = await self._stream_llm_and_tts(messages, callbacks)
        return user_text, assistant_text, emotion

    async def handle_text_turn(
        self,
        user_text: str,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        messages = [*history_messages, {"role": "user", "content": user_text}]
        return await self._stream_llm_and_tts(messages, callbacks)
