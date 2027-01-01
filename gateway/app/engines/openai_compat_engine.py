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
from ..language_rules import after_a_tool, before_the_rules, fitting
from ..languages import on_screen, speech_of
from ..mcp_manager import (
    McpManager,
    format_mcp_tools_openai,
    format_mcp_tools_xai_responses,
    inject_mcp_prompt_hint_into_messages,
)
from ..model_profiles import (
    LLMHTTPError,
    ModelNotSelectedError,
    ModelProfile,
    ModelProfileManager,
    REPLY_LIMIT_FIELDS,
    THINKING_REPLY_LIMIT,
    broken_off,
    ended_badly,
    build_disable_thinking_fields,
    classify_llm_http_error,
    error_in_stream,
    format_llm_http_error,
    is_local_endpoint,
    is_openai_official,
    missing_model_message,
    nothing_left,
    refused_for_content,
    rejected_limit_field,
    rejects_temperature,
    rename_limit_field,
    reply_limit_field,
)
from ..profiles import CharacterProfile, ProfileManager, annotate_user_message_with_time
from ..storage import key_in_use
from ..usage_billing import XAI_USD_TICKS_PER_DOLLAR, estimate_messages_tokens, estimate_tokens_for_text
from ..web_search import (
    LOCAL_WEB_SEARCH_HINT,
    LOCAL_WEB_TOOLS,
    execute_searxng_tool_call,
    inject_local_web_search_hint,
    normalize_searxng_url,
    strip_urls_for_speech,
)
from .base import (
    EngineCallbacks,
    VoiceEngine,
)
from ..voice_service import VoiceService, explain_service_error
from .history import for_model
from .refused_tools import ONE_OF_THEM, RefusedTools, about_one_tool, takes_no_search, takes_no_tools
from .reply_pipeline import ReplyPipeline, no_tool_now, reason_for_log

logger = logging.getLogger("watchbot.openai_compat")


def normalize_openai_base_url(raw_url: str) -> str:
    """Normalize an OpenAI-compatible base URL (local runtimes default to http://, cloud endpoints to https://)."""
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        scheme = "http" if is_local_endpoint(url) else "https"
        url = f"{scheme}://{url}"
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")].rstrip("/")
    if not re.search(r"/v\d+(?:beta|alpha)?(?:/.*)?$", url) and not url.endswith("/openai"):
        # Standardizing to /v1 works cleanly across DeepSeek, OpenAI, Ollama, vLLM, OneAPI, NewAPI,
        # while preserving versioned paths like Z.ai / Zhipu `/api/paas/v4` or Gemini `/v1beta/openai`.
        url = f"{url}/v1"
    return url


def is_zhipu_endpoint(base_url: str, preset: str = "") -> bool:
    """Detect whether an OpenAI-compatible endpoint targets Z.ai / Zhipu BigModel (GLM) API."""
    url_l = (base_url or "").strip().lower()
    if "api.z.ai" in url_l or "bigmodel.cn" in url_l:
        return True
    return (preset or "").strip().lower() == "zhipu" and (not url_l or "z.ai" in url_l or "bigmodel" in url_l)


def is_deepseek_endpoint(base_url: str, preset: str = "") -> bool:
    """Detect whether an OpenAI-compatible endpoint targets DeepSeek Official API."""
    url_l = (base_url or "").strip().lower()
    if "deepseek.com" in url_l:
        return True
    return (preset or "").strip().lower() == "deepseek" and (not url_l or "deepseek" in url_l)


def is_xai_endpoint(base_url: str, preset: str = "") -> bool:
    """Detect whether an OpenAI-compatible endpoint targets xAI Official Grok API."""
    url_l = (base_url or "").strip().lower()
    if "api.x.ai" in url_l or url_l.endswith("x.ai/v1"):
        return True
    return (preset or "").strip().lower() == "xai" and (not url_l or "x.ai" in url_l)


DEEPSEEK_WEB_TOOLS: list[dict[str, str]] = [
    {"type": "deepseek_web_search", "name": "deepseek_web_search"},
    {"type": "deepseek_read_url", "name": "deepseek_read_url"},
]

XAI_WEB_TOOLS: list[dict[str, str]] = [
    {"type": "web_search"},
    {"type": "x_search"},
]

DEEPSEEK_WEB_SEARCH_HINT = (
    "【即時聯網查詢能力】你已內建即時網路搜尋工具（deepseek_web_search）。"
    "當主人詢問天氣、氣溫、新聞、股價、賽事、即時資訊，或請你幫忙查詢／搜尋時，"
    "請直接靜默呼叫 deepseek_web_search（不要先說「讓我查一下」「請稍等」），取得最新事實後再直接以你的角色口吻簡短回覆最終結果（1～3 句）；"
    "切勿說自己無法連網或憑空猜測，也不要把內心思考過程、搜尋步驟或「我要用什麼口吻」講出來。"
    "即使搜尋結果是中文或英文，最終回覆仍必須嚴格遵守目前的語言模式與輸出格式（日語模式務必翻成純日語，雙語模式每行嚴格使用 `純日語||台灣繁體中文`）。"
    "平常日常閒聊不需要搜尋，直接自然回應即可。"
)

XAI_WEB_SEARCH_HINT = (
    "【即時聯網與 X 動態查詢能力】你已內建即時網路搜尋（web_search）與 X 社群動態搜尋（x_search）。"
    "只有在主人「這一輪明確詢問」天氣、氣溫、新聞、股價、賽事、X 熱門話題或其他需要即時外部查證的資訊，或明確請你幫忙查詢／搜尋時，"
    "才靜默呼叫搜尋工具（不要先說「讓我查一下」「請稍等」），取得最新事實後再直接以你的角色口吻簡短回覆最終結果（1～3 句）；"
    "切勿說自己無法連網或憑空猜測，也不要把內心思考過程、搜尋步驟或網址唸出來。"
    "【嚴禁沒事亂搜】若主人只是打招呼（如你好、早安、晚安）、外語玩笑、日常閒聊、情緒互動或未點名查詢外部資訊，"
    "一律禁止呼叫 web_search 或 x_search，也絕對不要因為長期記憶裡記得主人的居住城市或上一輪問過天氣，就主動重複播報天氣或新聞。"
    "即使搜尋結果是中文或英文，最終回覆仍必須嚴格遵守目前的語言模式與輸出格式（日語模式務必翻成純日語，雙語模式每行嚴格使用 `純日語||台灣繁體中文`）。"
)

# Some models or regions only have the other one
XAI_WITHOUT_X_HINT = (
    XAI_WEB_SEARCH_HINT.replace("與 X 動態查詢", "查詢").replace("與 X 社群動態搜尋（x_search）", "").replace("、X 熱門話題或", "或").replace(" 或 x_search", "")
)


def inject_web_search_hint(
    messages: list[dict[str, str]],
    *,
    hint_text: str = DEEPSEEK_WEB_SEARCH_HINT,
) -> list[dict[str, str]]:
    """Inject runtime web-search capability note into the system message without mutating stored history."""
    out = [dict(m) for m in messages]
    for m in out:
        if m.get("role") == "system":
            content = m.get("content") or ""
            if "deepseek_web_search" in content or "即時聯網" in content:
                return out
            m["content"] = before_the_rules(content, hint_text)
            return out
    out.insert(0, {"role": "system", "content": hint_text})
    return out


class OpenAICompatEngine(VoiceEngine):
    """Generic OpenAI-compatible LLM streaming engine (DeepSeek, OpenAI, OpenRouter, custom APIs)
    paired with local Mac oMLX Qwen3-ASR + Qwen3-TTS voice cloning.
    """

    name = "openai_compat"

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

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    def _active_profile(self) -> CharacterProfile | None:
        return self._profile_mgr.active_profile if self._profile_mgr else None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(90.0, connect=12.0),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
        return self._http_client

    def _resolve_model_profile(
        self,
        profile: CharacterProfile | None,
        model_profile: ModelProfile | None = None,
    ) -> ModelProfile | None:
        if model_profile is not None:
            return model_profile
        if self._model_mgr is not None and profile is not None:
            cand = self._model_mgr.get(profile.model_profile_id)
            if cand is not None and cand.llm_provider == "openai_compat":
                return cand
        return None

    def _resolve_endpoint(
        self,
        profile: CharacterProfile | None,
        model_profile: ModelProfile | None = None,
    ) -> tuple[str, str, str, float, int]:
        mp = self._resolve_model_profile(profile, model_profile=model_profile)
        if mp is not None:
            base_url = normalize_openai_base_url(mp.llm_base_url)
            api_key = (mp.llm_api_key or "").strip()
            model = (mp.llm_model or "").strip()
            if not model:
                raise ModelNotSelectedError(missing_model_message(mp.name))
            if not base_url:
                raise RuntimeError(tr("模型設定檔「{name}」尚未設定 API 位址（Base URL）", name=mp.name))
            temp = float(mp.llm_temperature if mp.llm_temperature is not None else 0.75)
            max_toks = int(mp.llm_max_tokens if mp.llm_max_tokens is not None else 320)
            return base_url, api_key, model, max(0.0, min(2.0, temp)), max(64, min(2048, max_toks))

        if profile is None:
            raise RuntimeError(tr("找不到目前角色設定"))
        base_url = normalize_openai_base_url(profile.openai_base_url)
        api_key = (profile.openai_api_key or "").strip()
        model = (profile.openai_model or "").strip()
        if not model:
            raise ModelNotSelectedError(missing_model_message(profile.name))
        if not base_url:
            raise RuntimeError(tr("角色「{name}」尚未設定 OpenAI 相容 API 位址（Base URL）", name=profile.name))
        temp = float(profile.openai_temperature if profile.openai_temperature is not None else 0.75)
        max_toks = int(profile.openai_max_tokens if profile.openai_max_tokens is not None else 320)
        return base_url, api_key, model, max(0.0, min(2.0, temp)), max(64, min(2048, max_toks))

    @staticmethod
    def _headers(api_key: str) -> dict[str, str]:
        key_in_use.set(api_key)
        h = {"Content-Type": "application/json"}
        if api_key and api_key != "not-needed":
            h["Authorization"] = f"Bearer {api_key}"
        return h

    def _to_display(self, text: str, so_far: str = "") -> str:
        return on_screen(self.settings, text, so_far)

    async def test_connection(
        self,
        profile: CharacterProfile | None = None,
        model_profile: ModelProfile | None = None,
    ) -> dict[str, Any]:
        prof = profile or self._active_profile()
        try:
            base_url, api_key, model, _, _ = self._resolve_endpoint(prof, model_profile=model_profile)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        client = self._get_http_client()
        headers = self._headers(api_key)
        # 1) Try standard GET /models first
        try:
            resp = await client.get(f"{base_url}/models", headers=headers, timeout=httpx.Timeout(12.0, connect=8.0))
            if resp.status_code == 200:
                data = resp.json()
                raw_list = data.get("data") if isinstance(data, dict) else []
                ids = [str(m.get("id")) for m in (raw_list or []) if isinstance(m, dict) and m.get("id")]
                return {
                    "ok": True,
                    "base_url": base_url,
                    "model": model,
                    "model_found": (model in ids) if ids else True,
                    "models_count": len(ids),
                    "sample_models": ids[:12],
                }
            if resp.status_code in (401, 403):
                return {"ok": False, "base_url": base_url, "error": tr("API Key 驗證失敗（HTTP {status_code}）", status_code=resp.status_code)}
        except Exception as exc:
            # Some custom OpenAI-compatible gateways disable /models; fall through to tiny chat probe
            logger.debug("GET %s/models failed (%s); falling back to minimal chat probe.", base_url, exc)

        # 2) Fallback: minimal 1-token chat completion probe
        try:
            probe_payload = {
                "model": model,
                "messages": [{"role": "user", "content": "hi"}],
                reply_limit_field(base_url): 16,
                "stream": False,
            }
            for _attempt in range(2):
                resp2 = await client.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json=probe_payload,
                    timeout=httpx.Timeout(18.0, connect=8.0),
                )
                refused = rejected_limit_field(probe_payload, resp2.text) if resp2.status_code in (400, 422) else ""
                if not refused:
                    break
                rename_limit_field(probe_payload, refused)
            if resp2.status_code == 200:
                return {
                    "ok": True,
                    "base_url": base_url,
                    "model": model,
                    "model_found": True,
                    "models_count": 1,
                    "sample_models": [model],
                }
            return {
                "ok": False,
                "base_url": base_url,
                "error": format_llm_http_error(resp2.status_code, resp2.text, content_type=resp2.headers.get("content-type", ""), model=model),
            }
        except Exception as exc:
            return {"ok": False, "base_url": base_url, "error": explain_service_error(exc, kind="llm")}

    async def _stream_llm_and_tts(
        self,
        messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        s = self.settings
        active_prof = self._active_profile()
        mp = self._resolve_model_profile(active_prof)
        base_url, api_key, model, temperature, base_max_tokens = self._resolve_endpoint(active_prof, model_profile=mp)
        preset_key = (mp.llm_preset if mp is not None else (active_prof.openai_preset if active_prof else "")) or ""
        deepseek_official = is_deepseek_endpoint(base_url, preset_key)
        xai_official = is_xai_endpoint(base_url, preset_key)
        zhipu_official = is_zhipu_endpoint(base_url, preset_key)
        searxng_url = normalize_searxng_url(s.searxng_base_url)
        search_mode = (
            mp.resolved_search_mode()
            if mp is not None
            else ("native" if (deepseek_official or xai_official) else "off")
        )
        use_native_search = (search_mode == "native") and (deepseek_official or xai_official)
        use_searxng_search = (search_mode == "searxng") and bool(searxng_url)
        mcp_tools = (
            self._mcp_mgr.get_tools_for_profile(
                active_prof.id if active_prof else None,
                profile_mcp_enabled=getattr(active_prof, "mcp_enabled", True) if active_prof else True,
            )
            if self._mcp_mgr is not None
            else []
        )
        mcp_tool_names = {t.full_name for t in mcp_tools}
        disable_thinking = mp.llm_disable_thinking if mp is not None else True
        # DeepSeek officially forbids mixing `deepseek_web_search` with client function tools
        # unless thinking mode is enabled; bypass the wasted HTTP 400 round-trip upfront!
        if deepseek_official and use_native_search and mcp_tools and disable_thinking:
            use_native_search = False
            if searxng_url:
                use_searxng_search = True
        enable_web_search = use_native_search or use_searxng_search
        use_xai_responses = xai_official and use_native_search
        speech = speech_of(active_prof, s)
        max_tokens = max(base_max_tokens, 480 if enable_web_search else 420) if speech.translated else base_max_tokens

        async with ReplyPipeline(
            callbacks=callbacks,
            synthesize_sentence=self._voice.synthesize_sentence,
            profile=active_prof,
            speech=speech,
            to_display=self._to_display,
            min_chunk_chars=max(4, s.omlx_tts_min_chunk_chars),
            normal_min_chars=max(14, s.omlx_tts_min_chunk_chars + 8),
            engine_label="OpenAI-compat",
            strip_final_text=False,
            logger_obj=logger,
        ) as pipeline:
            def _what_it_reads(*, tools: bool) -> list[dict[str, Any]]:
                out = for_model(messages, speech)
                if not tools:
                    return out
                if use_native_search:
                    out = inject_web_search_hint(
                        out,
                        hint_text=fitting(XAI_WITHOUT_X_HINT if xai_drop_x_search else XAI_WEB_SEARCH_HINT if xai_official else DEEPSEEK_WEB_SEARCH_HINT, speech),
                    )
                elif use_searxng_search:
                    out = inject_local_web_search_hint(
                        out,
                        hint_text=fitting(LOCAL_WEB_SEARCH_HINT, speech),
                    )
                if mcp_tools:
                    out = inject_mcp_prompt_hint_into_messages(out, mcp_tools)
                return out

            def _tools_refused(error_text: str) -> None:
                """Of the first round. Later the model has used one, and what it found is among the messages."""
                nonlocal effective_messages
                effective_messages = _what_it_reads(tools=False)
                if takes_no_tools(error_text, model):
                    refused_now.append(offered)
                elif about_one_tool(error_text, model):
                    refused_now.append(RefusedTools.about(offered[0], base_url, model, ONE_OF_THEM, mcp_tool_names))

            await callbacks.on_status("thinking")
            offered = RefusedTools.about(mp.id if mp is not None else "", base_url, model, "native" if use_native_search else "searxng" if use_searxng_search else "", mcp_tool_names)
            x_alone = RefusedTools.about(mp.id if mp is not None else "", base_url, model, "x_search", ())
            xai_drop_x_search = use_xai_responses and x_alone in self._refused_tools
            refused_now: list[tuple] = []
            stripped_fields: set[str] = set()
            if offered in self._refused_tools:
                stripped_fields.add("tools")
                await self._refused_tools.tell(offered, callbacks)
            effective_messages = _what_it_reads(tools="tools" not in stripped_fields)

            client = self._get_http_client()
            headers = self._headers(api_key)
            used_web_search = False
            search_calls = 0
            server_in_tokens = 0
            server_out_tokens = 0
            server_cost_usd = 0.0
            has_server_usage = False
            stop_reason, refused = "", False
            payload: dict[str, Any] = {}

            if use_xai_responses:
                responses_url = f"{base_url}/responses"
                xai_mcp_tools = format_mcp_tools_xai_responses(mcp_tools)
                responses_input: list[dict[str, Any]] = list(effective_messages)
                max_xai_rounds = 2 if mcp_tools else 0

                async def _consume_xai_responses(req_payload: dict[str, Any]) -> list[dict[str, Any]]:
                    nonlocal used_web_search, search_calls, server_in_tokens, server_out_tokens, server_cost_usd, has_server_usage, stop_reason
                    stop_reason = ""
                    fn_calls_by_id: dict[str, dict[str, Any]] = {}
                    fn_call_order: list[str] = []
                    async with client.stream("POST", responses_url, headers=headers, json=req_payload) as resp:
                        if resp.status_code == 400:
                            body = await resp.aread()
                            body_text = body.decode("utf-8", errors="ignore")
                            ctype = (getattr(resp, "headers", None) or {}).get("content-type", "")
                            if refused_for_content(body_text) or classify_llm_http_error(400, body_text, content_type=ctype, model=model) == "model_not_found":
                                raise LLMHTTPError(400, body_text, content_type=ctype, model=model)
                            body_l = body.lower()
                            if "tools" in req_payload and (b"x_search" in body_l or b"web_search" in body_l or b"tool" in body_l or b"function" in body_l):
                                raise _RetryStripField("tools", body_text)
                            if "temperature" in req_payload and b"temperature" in body_l:
                                raise _RetryStripField("temperature", body_text)
                            if "max_output_tokens" in req_payload and b"max_output_tokens" in body_l:
                                raise _RetryStripField("max_output_tokens", body_text)
                            raise LLMHTTPError(400, body_text, content_type=ctype, model=model)
                        if resp.status_code != 200:
                            body = await resp.aread()
                            body_text = body.decode("utf-8", errors="ignore")
                            if _is_transient_overload_error(resp.status_code, body_text):
                                raise _RetryTransientOverload(resp.status_code, body_text)
                            raise LLMHTTPError(
                                resp.status_code,
                                body_text,
                                content_type=(getattr(resp, "headers", None) or {}).get("content-type", ""),
                                model=model,
                            )
                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                ev = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            ev_type = str(ev.get("type") or "")
                            if ev_type not in ("response.failed", "error"):
                                await self._refused_tools.confirm(refused_now, callbacks)
                            if "search" in ev_type:
                                used_web_search = True
                                if ev_type.endswith(".completed") or ev_type.endswith(".searching"):
                                    search_calls = max(search_calls, 1)
                            elif ev_type == "response.output_item.added":
                                item = ev.get("item") or {}
                                item_type = str(item.get("type") or "")
                                if "search" in item_type:
                                    used_web_search = True
                                    search_calls += 1
                                elif item_type == "function_call":
                                    cid = str(item.get("call_id") or item.get("id") or f"xai_fc_{len(fn_call_order)}")
                                    if cid not in fn_calls_by_id:
                                        fn_calls_by_id[cid] = {
                                            "call_id": cid,
                                            "name": str(item.get("name") or ""),
                                            "arguments": str(item.get("arguments") or ""),
                                        }
                                        fn_call_order.append(cid)
                            elif ev_type == "response.function_call_arguments.delta":
                                cid = str(ev.get("call_id") or ev.get("item_id") or (fn_call_order[-1] if fn_call_order else ""))
                                if cid and cid in fn_calls_by_id:
                                    fn_calls_by_id[cid]["arguments"] += str(ev.get("delta") or "")
                            elif ev_type == "response.output_item.done":
                                item = ev.get("item") or {}
                                if str(item.get("type") or "") == "function_call":
                                    cid = str(item.get("call_id") or item.get("id") or (fn_call_order[-1] if fn_call_order else "xai_fc_0"))
                                    if cid not in fn_calls_by_id:
                                        fn_call_order.append(cid)
                                    fn_calls_by_id[cid] = {
                                        "call_id": cid,
                                        "name": str(item.get("name") or fn_calls_by_id.get(cid, {}).get("name") or ""),
                                        "arguments": str(item.get("arguments") or fn_calls_by_id.get(cid, {}).get("arguments") or ""),
                                    }
                            elif ev_type == "response.output_text.delta":
                                if fn_call_order:
                                    continue
                                delta_txt = ev.get("delta") or ""
                                if not await pipeline.feed(delta_txt):
                                    break
                            elif ev_type in ("response.completed", "response.incomplete"):
                                resp_obj = ev.get("response") or {}
                                if ev_type == "response.incomplete":
                                    inc = resp_obj.get("incomplete_details") if isinstance(resp_obj, dict) else None
                                    inc_reason = str(inc.get("reason") or "") if isinstance(inc, dict) else ""
                                    stop_reason = inc_reason or "incomplete"
                                else:
                                    stop_reason = str(resp_obj.get("status") or "completed") if isinstance(resp_obj, dict) else "completed"
                                    if ended_badly(stop_reason):
                                        raise broken_off()
                                usage_obj = resp_obj.get("usage") if isinstance(resp_obj, dict) else None
                                if isinstance(usage_obj, dict):
                                    server_in_tokens += int(usage_obj.get("input_tokens") or usage_obj.get("prompt_tokens") or 0)
                                    server_out_tokens += int(usage_obj.get("output_tokens") or usage_obj.get("completion_tokens") or 0)
                                    if server_in_tokens or server_out_tokens:
                                        has_server_usage = True
                                    ticks = usage_obj.get("cost_in_usd_ticks")
                                    if ticks is not None:
                                        try:
                                            server_cost_usd += float(ticks) / XAI_USD_TICKS_PER_DOLLAR
                                        except (TypeError, ValueError):
                                            pass
                                break
                            elif ev_type in ("response.failed", "error"):
                                err_obj = ev.get("error") or (ev.get("response") or {}).get("error")
                                err_obj = err_obj or {k: ev[k] for k in ("code", "message") if ev.get(k)}  # without a box of its own
                                raise error_in_stream({"error": err_obj}, model) or broken_off()
                        else:
                            raise broken_off()
                    return [fn_calls_by_id[cid] for cid in fn_call_order if fn_calls_by_id[cid].get("name")]

                for round_idx in range(max_xai_rounds + 1):
                    xai_tools: list[dict[str, Any]] = (
                        [{"type": "web_search"}] if xai_drop_x_search else [dict(t) for t in XAI_WEB_TOOLS]
                    )
                    if xai_mcp_tools and round_idx < max_xai_rounds:
                        xai_tools.extend(xai_mcp_tools)
                    payload = {
                        "model": model,
                        "input": responses_input,
                        "tools": xai_tools,
                        "temperature": temperature,
                        "max_output_tokens": max_tokens,
                        "stream": True,
                        "store": False,
                    }
                    for sf in stripped_fields:
                        payload.pop(sf, None)

                    xai_fn_calls: list[dict[str, Any]] = []
                    xai_overload_retries = 0
                    for _attempt in range(6):
                        try:
                            xai_fn_calls = await _consume_xai_responses(payload)
                            break
                        except LLMHTTPError as exc:
                            if not exc.refused:
                                raise
                            stop_reason, refused = "content_filter", True  # what came before it was shown already
                            break
                        except _RetryTransientOverload as ov_exc:
                            if xai_overload_retries < len(TRANSIENT_OVERLOAD_BACKOFFS):
                                delay = TRANSIENT_OVERLOAD_BACKOFFS[xai_overload_retries]
                                xai_overload_retries += 1
                                logger.warning(
                                    "xAI Responses [%s] transient HTTP %d; retrying in %.1fs (%d/%d)...",
                                    model,
                                    ov_exc.status_code,
                                    delay,
                                    xai_overload_retries,
                                    len(TRANSIENT_OVERLOAD_BACKOFFS),
                                )
                                await asyncio.sleep(delay)
                                continue
                            raise LLMHTTPError(ov_exc.status_code, ov_exc.detail, model=model) from ov_exc
                        except _RetryStripField as retry_exc:
                            logger.warning(
                                "xAI Responses [%s] rejected '%s'; retrying without it.",
                                model,
                                retry_exc.field,
                            )
                            if retry_exc.field == "tools" and any(t.get("type") == "x_search" for t in payload.get("tools", [])):
                                xai_drop_x_search = True
                                payload["tools"] = [{"type": "web_search"}] + (xai_mcp_tools if round_idx < max_xai_rounds else [])
                                if takes_no_search(retry_exc.detail, model, "x_search"):
                                    refused_now.append(x_alone)
                                if round_idx == 0:
                                    effective_messages = _what_it_reads(tools=True)
                                    responses_input = payload["input"] = list(effective_messages)
                            else:
                                stripped_fields.add(retry_exc.field)
                                payload.pop(retry_exc.field, None)
                                if retry_exc.field == "tools" and round_idx == 0:
                                    _tools_refused(retry_exc.detail)
                                    responses_input = payload["input"] = list(effective_messages)
                    else:
                        xai_fn_calls = await _consume_xai_responses(payload)

                    if not xai_fn_calls or no_tool_now(stop_reason) or not mcp_tools or round_idx >= max_xai_rounds:
                        break

                    await pipeline.reset_for_tool_round(clear_buffers=True)
                    for fc in xai_fn_calls:
                        fn_name = fc["name"]
                        raw_args = fc.get("arguments") or "{}"
                        if fn_name in mcp_tool_names and self._mcp_mgr is not None:
                            await callbacks.on_subtitle(tr("🧩 正在查詢外部工具..."), False, False)
                            lbl, out_txt = await self._mcp_mgr.call_tool(
                                fn_name,
                                raw_args,
                                profile_id=active_prof.id if active_prof else None,
                                profile_mcp_enabled=getattr(active_prof, "mcp_enabled", True) if active_prof else True,
                            )
                            await callbacks.on_subtitle(f"🧩 {lbl[:26]}...", False, False)
                        else:
                            out_txt = f"不支援的工具：{fn_name}"
                        out_txt = after_a_tool(out_txt, speech)
                        responses_input.append(
                            {
                                "type": "function_call",
                                "call_id": fc["call_id"],
                                "name": fn_name,
                                "arguments": raw_args,
                            }
                        )
                        responses_input.append(
                            {
                                "type": "function_call_output",
                                "call_id": fc["call_id"],
                                "output": out_txt,
                            }
                        )
            else:
                url = f"{base_url}/chat/completions"

                async def _consume_sse(req_payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
                    nonlocal used_web_search, search_calls, server_in_tokens, server_out_tokens, has_server_usage, stop_reason
                    stop_reason = ""
                    tool_calls_acc: dict[int, dict[str, Any]] = {}
                    round_raw_content: list[str] = []
                    used_before, used_in, used_out = (server_in_tokens, server_out_tokens), 0, 0
                    async with client.stream("POST", url, headers=headers, json=req_payload) as resp:
                        if resp.status_code in (400, 422):
                            body = await resp.aread()
                            body_l = body.lower()
                            body_text = body.decode("utf-8", errors="ignore")
                            ctype = (getattr(resp, "headers", None) or {}).get("content-type", "")
                            if refused_for_content(body_text) or classify_llm_http_error(resp.status_code, body_text, content_type=ctype, model=model) == "model_not_found":
                                raise LLMHTTPError(resp.status_code, body_text, content_type=ctype, model=model)
                            # These two name the field they are about, so they come before the guesses below:
                            # "unsupported" alone would switch off the wrong thing
                            refused_limit = "" if limit_renamed else rejected_limit_field(req_payload, body_text)
                            if refused_limit:
                                raise _RetryStripField(refused_limit, body_text)
                            if rejects_temperature(req_payload, body_text):
                                raise _RetryStripField("temperature", body_text)
                            if "tools" in req_payload and (
                                b"tool" in body_l or b"deepseek_web_search" in body_l or b"function" in body_l or takes_no_tools(body_text, model)
                            ):
                                raise _RetryStripField("tools", body_text)
                            for think_field in ("reasoning_effort", "chat_template_kwargs", "thinking"):
                                if think_field in req_payload and (
                                    think_field.encode() in body_l
                                    or b"enable_thinking" in body_l
                                    or b"reasoning" in body_l
                                    or b"thinking" in body_l
                                    or b"extra_forbidden" in body_l
                                    or b"unrecognized" in body_l
                                    or b"unknown" in body_l
                                    or b"unexpected" in body_l
                                    or b"unsupported" in body_l
                                ):
                                    raise _RetryStripField(think_field, body_text)
                            if "tools" in req_payload and b"unsupported" in body_l:
                                raise _RetryStripField("tools", body_text)
                            if "temperature" in req_payload and b"temperature" in body_l:
                                raise _RetryStripField("temperature", body_text)
                            raise LLMHTTPError(resp.status_code, body_text, content_type=ctype, model=model)
                        if resp.status_code != 200:
                            body = await resp.aread()
                            body_text = body.decode("utf-8", errors="ignore")
                            if _is_transient_overload_error(resp.status_code, body_text):
                                raise _RetryTransientOverload(resp.status_code, body_text)
                            if "tools" in req_payload and resp.status_code in (404, 500) and takes_no_tools(body_text, model):  # OpenRouter, llama.cpp
                                raise _RetryStripField("tools", body_text)
                            raise LLMHTTPError(
                                resp.status_code,
                                body_text,
                                content_type=(getattr(resp, "headers", None) or {}).get("content-type", ""),
                                model=model,
                            )
                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            if (failed := error_in_stream(chunk, model)) is not None:
                                raise failed
                            await self._refused_tools.confirm(refused_now, callbacks)
                            usage_obj = chunk.get("usage")
                            if isinstance(usage_obj, dict):
                                pt = int(usage_obj.get("prompt_tokens") or usage_obj.get("input_tokens") or 0)
                                ct = int(usage_obj.get("completion_tokens") or usage_obj.get("output_tokens") or 0)
                                if pt or ct:  # some services send it with every piece, each time for all of the answer so far
                                    used_in, used_out = max(used_in, pt), max(used_out, ct)
                                    server_in_tokens, server_out_tokens = used_before[0] + used_in, used_before[1] + used_out
                                    has_server_usage = True
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            choice0 = choices[0]
                            fr = choice0.get("finish_reason")
                            delta = choice0.get("delta") or {}
                            if delta.get("refusal"):  # the model says no here instead of in the answer, and ends with "stop" like always
                                stop_reason = "refusal"
                            elif fr and stop_reason != "refusal":
                                stop_reason = str(fr)
                            if ended_badly(fr):
                                raise broken_off()
                            if delta.get("server_tool_calls") or delta.get("annotations"):
                                if not used_web_search:
                                    search_calls = max(search_calls, 1)
                                used_web_search = True
                            tc_deltas = delta.get("tool_calls")
                            if isinstance(tc_deltas, list):
                                for tc in tc_deltas:
                                    if not isinstance(tc, dict):
                                        continue
                                    idx = int(tc.get("index", len(tool_calls_acc)))
                                    entry = tool_calls_acc.get(idx)
                                    if entry is None:
                                        entry = {
                                            "id": "",
                                            "type": "function",
                                            "function": {"name": "", "arguments": ""},
                                        }
                                        tool_calls_acc[idx] = entry
                                    if tc.get("id"):
                                        entry["id"] = str(tc["id"])
                                    if tc.get("type"):
                                        entry["type"] = str(tc["type"])
                                    fn = tc.get("function") or {}
                                    if isinstance(fn, dict):
                                        if fn.get("name"):
                                            fname = str(fn["name"])
                                            if entry["function"]["name"] != fname:
                                                entry["function"]["name"] += fname
                                        if fn.get("arguments"):
                                            entry["function"]["arguments"] += str(fn["arguments"])
                            # Only speak actual assistant content; track reasoning_content so thinking-only turns report clearly
                            if delta.get("reasoning_content") or delta.get("reasoning"):
                                pipeline.mark_reasoning_seen()
                            token = delta.get("content") or ""
                            if not token:
                                continue
                            round_raw_content.append(token)
                            if tool_calls_acc:
                                continue
                            if not await pipeline.feed(token):
                                break
                        else:
                            if not stop_reason:
                                raise broken_off()
                    assembled: list[dict[str, Any]] = []
                    for idx in sorted(tool_calls_acc.keys()):
                        item = tool_calls_acc[idx]
                        if not item["id"]:
                            item["id"] = f"call_sx_{idx}"
                        assembled.append(item)
                    return assembled, "".join(round_raw_content)

                round_messages: list[dict[str, Any]] = list(effective_messages)
                oai_mcp_tools = format_mcp_tools_openai(mcp_tools)
                has_client_tools = use_searxng_search or bool(oai_mcp_tools)
                max_tool_rounds = 2 if has_client_tools else 0
                openai_official = is_openai_official(base_url, preset_key)
                limit_field = reply_limit_field(base_url, preset_key)
                limit_renamed = False
                ds_fallback_searxng = False

                for round_idx in range(max_tool_rounds + 1):
                    payload = {
                        "model": model,
                        "messages": round_messages,
                        "temperature": temperature,
                        limit_field: max_tokens,
                        "stream": True,
                    }
                    if "temperature" in stripped_fields:
                        payload.pop("temperature", None)
                    think_fields = build_disable_thinking_fields(
                        "openai_compat",
                        base_url=base_url,
                        preset=preset_key,
                        model=model,
                        disable_thinking=disable_thinking,
                    )
                    for k_think, v_think in think_fields.items():
                        if k_think not in stripped_fields:
                            payload[k_think] = v_think
                    if openai_official and "reasoning_effort" not in payload:
                        payload[limit_field] = max(max_tokens, THINKING_REPLY_LIMIT)

                    if "tools" not in stripped_fields:
                        round_tools: list[dict[str, Any]] = []
                        if deepseek_official and use_native_search and not ds_fallback_searxng:
                            round_tools.extend(dict(t) for t in DEEPSEEK_WEB_TOOLS)
                        elif (use_searxng_search or ds_fallback_searxng) and searxng_url and round_idx < max_tool_rounds:
                            round_tools.extend(LOCAL_WEB_TOOLS)
                        if oai_mcp_tools and round_idx < max_tool_rounds:
                            round_tools.extend(oai_mcp_tools)
                        if round_tools:
                            payload["tools"] = round_tools
                            if all(t.get("type") == "function" for t in round_tools):
                                payload["tool_choice"] = "auto"

                    tool_calls: list[dict[str, Any]] = []
                    round_raw_text = ""
                    overload_retries = 0
                    for _attempt in range(7):
                        try:
                            tool_calls, round_raw_text = await _consume_sse(payload)
                            break
                        except LLMHTTPError as exc:
                            if not exc.refused:
                                raise
                            stop_reason, refused = "content_filter", True  # what came before it was shown already
                            break
                        except _RetryTransientOverload as ov_exc:
                            if overload_retries < len(TRANSIENT_OVERLOAD_BACKOFFS):
                                delay = TRANSIENT_OVERLOAD_BACKOFFS[overload_retries]
                                overload_retries += 1
                                logger.warning(
                                    "OpenAI-compat [%s] transient HTTP %d; retrying in %.1fs (%d/%d)...",
                                    model,
                                    ov_exc.status_code,
                                    delay,
                                    overload_retries,
                                    len(TRANSIENT_OVERLOAD_BACKOFFS),
                                )
                                await asyncio.sleep(delay)
                                continue
                            raise LLMHTTPError(ov_exc.status_code, ov_exc.detail, model=model) from ov_exc
                        except _RetryStripField as retry_exc:
                            logger.warning(
                                "OpenAI-compat [%s] rejected '%s'; retrying without it.",
                                model,
                                retry_exc.field,
                            )
                            if (
                                retry_exc.field == "tools"
                                and deepseek_official
                                and use_native_search
                                and oai_mcp_tools
                                and not ds_fallback_searxng
                            ):
                                # If DeepSeek rejects mixing server-side web_search + function tools,
                                # seamlessly downgrade search to free SearXNG function tool + keep MCP tools!
                                ds_fallback_searxng = True
                                fallback_tools = (list(LOCAL_WEB_TOOLS) if searxng_url else []) + list(oai_mcp_tools)
                                payload["tools"] = fallback_tools
                                payload["tool_choice"] = "auto"
                            elif retry_exc.field in REPLY_LIMIT_FIELDS:
                                limit_field = rename_limit_field(payload, retry_exc.field)
                                limit_renamed = True
                            else:
                                stripped_fields.add(retry_exc.field)
                                payload.pop(retry_exc.field, None)
                                if retry_exc.field == "tools":
                                    payload.pop("tool_choice", None)
                                    if round_idx == 0:
                                        _tools_refused(retry_exc.detail)
                                        round_messages = payload["messages"] = list(effective_messages)
                                if openai_official and retry_exc.field == "reasoning_effort":
                                    payload[limit_field] = max(max_tokens, THINKING_REPLY_LIMIT)
                    else:
                        tool_calls, round_raw_text = await _consume_sse(payload)

                    if not tool_calls or no_tool_now(stop_reason) or not (use_searxng_search or ds_fallback_searxng or oai_mcp_tools) or round_idx >= max_tool_rounds:
                        break

                    await pipeline.reset_for_tool_round(clear_buffers=True)
                    round_messages.append(
                        {
                            "role": "assistant",
                            "content": round_raw_text or None,
                            "tool_calls": tool_calls,
                        }
                    )
                    for tc in tool_calls:
                        fn_name = (tc.get("function") or {}).get("name") or ""
                        raw_args = (tc.get("function") or {}).get("arguments") or ""
                        if fn_name == "web_search" and searxng_url:
                            used_web_search = True
                            search_calls += 1
                            await callbacks.on_subtitle(tr("🔍 正在搜尋即時資訊..."), False, False)
                            q_str, result_text = await execute_searxng_tool_call(
                                searxng_url,
                                raw_args,
                                max_results=s.searxng_max_results,
                            )
                            if q_str:
                                await callbacks.on_subtitle(tr("🔍 正在搜尋：{what}...", what=q_str[:24]), False, False)
                        elif fn_name in mcp_tool_names and self._mcp_mgr is not None:
                            await callbacks.on_subtitle(tr("🧩 正在查詢外部工具..."), False, False)
                            lbl, result_text = await self._mcp_mgr.call_tool(
                                fn_name,
                                raw_args,
                                profile_id=active_prof.id if active_prof else None,
                                profile_mcp_enabled=getattr(active_prof, "mcp_enabled", True) if active_prof else True,
                            )
                            await callbacks.on_subtitle(f"🧩 {lbl[:26]}...", False, False)
                        else:
                            result_text = f"不支援的工具：{fn_name}"
                        result_text = after_a_tool(result_text, speech)
                        round_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "name": fn_name or "web_search",
                                "content": result_text,
                            }
                        )

            def _build_usage(final_text: str) -> dict[str, Any]:
                in_tok = server_in_tokens if has_server_usage else estimate_messages_tokens(effective_messages)
                out_tok = server_out_tokens if has_server_usage else estimate_tokens_for_text(final_text)
                return {
                    "model_profile_id": mp.id if mp is not None else "",
                    "provider": "openai_compat",
                    "model": model,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "search_calls": max(search_calls, 1 if used_web_search else 0),
                    "cost_usd": server_cost_usd,
                    "estimated": not has_server_usage,
                }

            # nothing is estimated for a question that was refused at once
            at_once = refused and round_idx == 0 and pipeline.ttft_sec is None and not has_server_usage
            wanted = bool(xai_fn_calls if use_xai_responses else tool_calls)
            result = await pipeline.finish(stop_reason=stop_reason, usage_builder=None if at_once else _build_usage, after_a_tool=round_idx > 0, wanted_a_tool=wanted)
            logger.info(
                "OpenAI-compat [%s] done | stop=%s search=%s ttft=%.2fs first_audio=%s total=%.2fs",
                model,
                reason_for_log(stop_reason),
                "yes" if used_web_search else ("armed" if "tools" in payload else "off"),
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
        active_prof = self._active_profile()
        user_text = await self._voice.transcribe(pcm16_16k, profile=active_prof)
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


TRANSIENT_OVERLOAD_BACKOFFS: tuple[float, ...] = (1.2, 2.2)


def _is_transient_overload_error(status_code: int, body_text: str = "") -> bool:
    """Return True for short-lived capacity/rate spikes (e.g. Z.ai 429 code 1305, HTTP 502/503/504/529).

    Never retries permanent billing/quota exhaustion (e.g. Z.ai 1113 Insufficient balance, 1308 usage limit) or auth errors.
    """
    if status_code in (502, 503, 504, 529):
        return True
    if status_code == 429:
        low = (body_text or "")[:240].lower()
        permanent_markers = ("insufficient", "balance", "recharge", "billing", "credit", "quota")
        if nothing_left(body_text) or any(m in low for m in permanent_markers):
            return False
        return True
    return False


class _RetryStripField(Exception):
    def __init__(self, field: str, detail: str = "") -> None:
        super().__init__(detail)
        self.field = field
        self.detail = detail


class _RetryTransientOverload(Exception):
    def __init__(self, status_code: int, detail: str = "") -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
