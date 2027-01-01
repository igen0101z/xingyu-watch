from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx

from ..config import GatewaySettings, omlx_key_for
from ..lang import tr
from ..language_rules import after_a_tool, fitting
from ..languages import on_screen, speech_of
from ..mcp_manager import (
    McpManager,
    format_mcp_tools_openai,
    inject_mcp_prompt_hint_into_messages,
)
from ..model_profiles import (
    LLMHTTPError,
    ModelNotSelectedError,
    ModelProfile,
    ModelProfileManager,
    broken_off,
    ended_badly,
    build_disable_thinking_fields,
    classify_llm_http_error,
    error_in_stream,
    missing_model_message,
    refused_for_content,
)
from ..profiles import CharacterProfile, ProfileManager, annotate_user_message_with_time
from ..voice_profiles import VoiceProfile, VoiceProfileManager
from ..voice_service import (
    explain_service_error,
    EMOJI_RE,
    OPENAI_AUDIO_DEFAULT_ASR_MODEL,
    OPENAI_AUDIO_DEFAULT_BASE_URL,
    OPENAI_AUDIO_DEFAULT_TTS_MODEL,
    OPENAI_AUDIO_DEFAULT_TTS_VOICE,
    SPEAKABLE_RE,
    VoiceService,
    _clean_for_tts,
    _detect_tts_language,
    apply_ja_name_phonetics,
    decode_openai_audio_response,
    normalize_openai_audio_base_url,
)
from ..text_convert import converter
from ..storage import key_in_use
from ..usage_billing import estimate_messages_tokens, estimate_tokens_for_text
from ..web_search import (
    LOCAL_WEB_TOOLS,
    LOCAL_WEB_SEARCH_HINT,
    inject_local_web_search_hint,
    normalize_searxng_url,
    searxng_search,
)
from .base import (
    EngineCallbacks,
    VoiceEngine,
)
from .history import for_model
from .refused_tools import ONE_OF_THEM, RefusedTools, about_one_tool, takes_no_tools
from .reply_pipeline import PCM_CHUNK_BYTES, ReplyPipeline, no_tool_now

logger = logging.getLogger("watchbot.omlx")


class OmlxEngine(VoiceEngine):
    """Mac oMLX streaming pipeline with Dual-Track OpenCC and VoiceService delegation."""

    name = "omlx"

    def __init__(
        self,
        get_settings,
        profile_mgr: ProfileManager | None = None,
        model_mgr: ModelProfileManager | None = None,
        mcp_mgr: McpManager | None = None,
        voice_mgr: VoiceProfileManager | None = None,
        voice_service: VoiceService | None = None,
    ) -> None:
        self._get_settings = get_settings
        self._profile_mgr = profile_mgr
        self._model_mgr = model_mgr
        self._mcp_mgr = mcp_mgr
        self._voice_mgr = voice_mgr
        self._supports_chat_template_kwargs: bool | None = None
        self._refused_tools = RefusedTools()
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self._voice: VoiceService = (
            voice_service
            if voice_service is not None
            else VoiceService(
                get_settings,
                profile_mgr=profile_mgr,
                model_mgr=model_mgr,
                voice_mgr=voice_mgr,
                get_http_client=self._get_http_client,
            )
        )

    def _get_http_client(self) -> httpx.AsyncClient:
        """Reuse a persistent HTTP keep-alive client to Mac oMLX across ASR/LLM/TTS calls."""
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(120.0, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
            )
            self._http_loop = loop
        return self._http_client

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    def _active_profile(self, override: CharacterProfile | None = None) -> CharacterProfile | None:
        if override is not None:
            return override
        return self._profile_mgr.active_profile if self._profile_mgr is not None else None

    def _active_model_profile(self, profile: CharacterProfile | None = None) -> ModelProfile | None:
        if self._model_mgr is None:
            return None
        return self._model_mgr.resolve_for_character(self._active_profile(profile))

    def _active_voice_profile(
        self,
        profile: CharacterProfile | None = None,
        voice_profile: VoiceProfile | None = None,
    ) -> VoiceProfile | None:
        if voice_profile is not None:
            return voice_profile
        if self._voice_mgr is None:
            return None
        return self._voice_mgr.resolve_for_character(self._active_profile(profile))

    def _headers(self, api_key_override: str | None = None, base_url: str = "") -> dict[str, str]:
        api_key = (api_key_override or "").strip() or omlx_key_for(self.settings, base_url) or "not-needed"
        key_in_use.set(api_key)
        return {"Authorization": f"Bearer {api_key}"}

    def _base_url(self, override: str | None = None) -> str:
        return ((override or "").strip() or self.settings.omlx_base_url).rstrip("/")

    def _resolve_voice_cfg(self, profile: CharacterProfile | None = None) -> tuple[str, dict[str, str], str, str, str]:
        return self._voice._resolve_voice_cfg(profile)

    def _is_openai_audio_pipeline(self, profile: CharacterProfile | None = None) -> bool:
        return self._voice._is_openai_audio_pipeline(profile)

    @staticmethod
    def _openai_audio_headers(api_key: str) -> dict[str, str]:
        return VoiceService._openai_audio_headers(api_key)

    def _resolve_openai_audio_asr_cfg(
        self,
        profile: CharacterProfile | None = None,
        *,
        model_profile: ModelProfile | None = None,
    ) -> tuple[str, dict[str, str], str]:
        return self._voice._resolve_openai_audio_asr_cfg(profile, model_profile=model_profile)

    def _resolve_openai_audio_tts_cfg(
        self,
        profile: CharacterProfile | None = None,
        *,
        model_profile: ModelProfile | None = None,
        voice_profile: VoiceProfile | None = None,
    ) -> tuple[str, dict[str, str], str, str]:
        return self._voice._resolve_openai_audio_tts_cfg(
            profile,
            model_profile=model_profile,
            voice_profile=voice_profile,
        )

    async def test_openai_audio_connection(self, mp: ModelProfile) -> dict[str, Any]:
        return await self._voice.test_openai_audio_connection(mp)

    def _resolve_llm_cfg(self, profile: CharacterProfile | None = None) -> tuple[str, dict[str, str], str, float, int, bool]:
        """Resolve (base_url, headers, llm_model, temperature, max_tokens, disable_thinking)."""
        s = self.settings
        mp = self._active_model_profile(profile)
        if mp is not None and mp.llm_provider == "omlx":
            return (
                self._base_url(mp.llm_base_url),
                self._headers(mp.llm_api_key, mp.llm_base_url),
                (mp.llm_model or "").strip() or s.omlx_llm_model,
                float(mp.llm_temperature),
                int(mp.llm_max_tokens),
                bool(mp.llm_disable_thinking),
            )
        return (
            self._base_url(),
            self._headers(),
            s.omlx_llm_model,
            float(s.omlx_temperature),
            int(s.omlx_max_tokens),
            bool(s.omlx_disable_thinking),
        )

    def _to_display(self, text: str, so_far: str = "") -> str:
        return on_screen(self.settings, text, so_far)

    def _to_tts_input(self, text: str, lang: str | None) -> str:
        if self.settings.dual_track_opencc and lang == "Chinese":
            return converter.to_simplified(text)
        return text

    async def test_connection(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        llm_model: str | None = None,
        stt_model: str | None = None,
        tts_base_model: str | None = None,
        tts_design_model: str | None = None,
    ) -> dict[str, Any]:
        """Probe Mac oMLX /models endpoint and verify LLM, STT, VoiceDesign TTS, and Base Clone TTS."""
        url = f"{self._base_url(base_url)}/models"
        s = self.settings
        eff_llm = (llm_model or "").strip() or s.omlx_llm_model
        eff_stt = (stt_model or "").strip() or s.omlx_stt_model
        eff_tts = (tts_design_model or "").strip() or s.omlx_tts_model
        eff_tts_base = (tts_base_model or "").strip() or s.omlx_tts_base_model
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(url, headers=self._headers(api_key, base_url or ""))
                resp.raise_for_status()
                payload = resp.json()
            ids = [item.get("id", "") for item in payload.get("data", []) if isinstance(item, dict)]
            return {
                "ok": True,
                "url": url,
                "models_count": len(ids),
                "models": ids,
                "configured": {
                    "llm": {"model": eff_llm, "found": eff_llm in ids},
                    "stt": {"model": eff_stt, "found": eff_stt in ids},
                    "tts": {"model": eff_tts, "found": eff_tts in ids},
                    "tts_base": {"model": eff_tts_base, "found": eff_tts_base in ids},
                },
            }
        except Exception as exc:
            return {"ok": False, "url": url, "error": explain_service_error(exc, kind="llm")}

    async def transcribe(
        self,
        pcm16_16k: bytes,
        *,
        convert_display: bool = True,
        profile: CharacterProfile | None = None,
    ) -> str:
        return await self._voice.transcribe(pcm16_16k, convert_display=convert_display, profile=profile)

    async def synthesize_sentence(
        self,
        text: str,
        profile: CharacterProfile | None = None,
        language_override: str | None = None,
        *,
        voice_profile: VoiceProfile | None = None,
    ) -> bytes:
        return await self._voice.synthesize_sentence(
            text,
            profile=profile,
            language_override=language_override,
            voice_profile=voice_profile,
        )

    async def _stream_llm_and_tts(
        self,
        messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        s = self.settings
        active_prof = self._active_profile()
        active_mp = self._active_model_profile(active_prof)
        llm_base, llm_headers, llm_model, llm_temp, llm_max_tokens, llm_disable_thinking = self._resolve_llm_cfg(active_prof)
        if not (llm_model or "").strip():
            raise ModelNotSelectedError(missing_model_message(active_mp.name if active_mp else "oMLX"))
        searxng_url = normalize_searxng_url(s.searxng_base_url)
        search_mode = active_mp.resolved_search_mode() if active_mp is not None else "searxng"
        search_enabled = bool(searxng_url and search_mode == "searxng")
        mcp_tools = (
            self._mcp_mgr.get_tools_for_profile(
                active_prof.id if active_prof else None,
                profile_mcp_enabled=getattr(active_prof, "mcp_enabled", True) if active_prof else True,
            )
            if self._mcp_mgr is not None
            else []
        )
        mcp_tool_names = {t.full_name for t in mcp_tools}
        combined_tools = (list(LOCAL_WEB_TOOLS) if search_enabled else []) + format_mcp_tools_openai(mcp_tools)
        has_any_tools = bool(combined_tools)
        url = f"{llm_base}/chat/completions"
        speech = speech_of(active_prof, s)

        server_in_tokens = 0
        server_out_tokens = 0
        has_server_usage = False
        search_calls = 0
        stop_reason, refused = "", False

        def _parse_tool_args(raw_args: str) -> dict[str, Any]:
            txt = (raw_args or "").strip()
            if not txt:
                return {}
            try:
                parsed = json.loads(txt)
                return parsed if isinstance(parsed, dict) else {"query": str(parsed)}
            except json.JSONDecodeError:
                m = re.search(r'"query"\s*:\s*"([^"]+)"', txt)
                return {"query": m.group(1)} if m else {"query": txt[:120]}

        async with ReplyPipeline(
            callbacks=callbacks,
            synthesize_sentence=self.synthesize_sentence,
            profile=active_prof,
            speech=speech,
            to_display=self._to_display,
            min_chunk_chars=max(4, s.omlx_tts_min_chunk_chars),
            normal_min_chars=max(14, s.omlx_tts_min_chunk_chars + 8),
            engine_label="degenerate oMLX",
            logger_obj=logger,
        ) as pipeline:
            async def _run_stream_round(
                round_messages: list[dict[str, Any]],
                *,
                use_template_kwargs: bool,
                include_tools: bool,
            ) -> tuple[list[dict[str, Any]], str]:
                nonlocal server_in_tokens, server_out_tokens, has_server_usage, stop_reason
                stop_reason = ""
                max_toks = max(llm_max_tokens, 360) if speech.translated else llm_max_tokens
                payload: dict[str, Any] = {
                    "model": llm_model,
                    "messages": round_messages,
                    "temperature": llm_temp,
                    "max_tokens": max_toks,
                    "stream": True,
                }
                if use_template_kwargs:
                    payload.update(
                        build_disable_thinking_fields(
                            "omlx",
                            base_url=llm_base,
                            model=llm_model,
                            disable_thinking=llm_disable_thinking,
                        )
                    )
                if include_tools and combined_tools:
                    payload["tools"] = combined_tools
                    payload["tool_choice"] = "auto"

                tool_calls_acc: dict[int, dict[str, Any]] = {}
                round_raw_content: list[str] = []
                used_before, used_in, used_out = (server_in_tokens, server_out_tokens), 0, 0

                client = self._get_http_client()
                async with client.stream(
                    "POST",
                    url,
                    headers={**llm_headers, "Content-Type": "application/json"},
                    json=payload,
                ) as resp:
                    if resp.status_code in (400, 422):
                        body = (await resp.aread()).decode("utf-8", errors="ignore")
                        ctype = (getattr(resp, "headers", None) or {}).get("content-type", "")
                        if refused_for_content(body) or classify_llm_http_error(resp.status_code, body, content_type=ctype, model=llm_model) == "model_not_found":
                            raise LLMHTTPError(resp.status_code, body, content_type=ctype, model=llm_model)
                        body_low = body.lower()
                        if use_template_kwargs and (
                            "chat_template_kwargs" in body_low
                            or "enable_thinking" in body_low
                        ):
                            raise _RetryWithoutTemplateKwargs(body)
                        if include_tools and (
                            "tool" in body_low
                            or "function" in body_low
                            or "not supported" in body_low
                            or "extra_forbidden" in body_low
                            or "unrecognized" in body_low
                            or takes_no_tools(body, llm_model)
                        ):
                            raise _RetryWithoutTools(body)
                    if resp.status_code in (404, 500):
                        body = (await resp.aread()).decode("utf-8", errors="ignore")
                        if include_tools and takes_no_tools(body, llm_model):  # OpenRouter, llama.cpp
                            raise _RetryWithoutTools(body)
                        if resp.status_code == 404:
                            raise LLMHTTPError(
                                404,
                                body,
                                content_type=(getattr(resp, "headers", None) or {}).get("content-type", ""),
                                model=llm_model,
                            )
                    resp.raise_for_status()
                    if use_template_kwargs:
                        self._supports_chat_template_kwargs = True

                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            event = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if (failed := error_in_stream(event, llm_model)) is not None:
                            raise failed
                        await self._refused_tools.confirm(refused_now, callbacks)
                        usage_obj = event.get("usage")
                        if isinstance(usage_obj, dict):
                            pt = int(usage_obj.get("prompt_tokens") or usage_obj.get("input_tokens") or 0)
                            ct = int(usage_obj.get("completion_tokens") or usage_obj.get("output_tokens") or 0)
                            if pt or ct:  # some services send it with every piece, each time for all of the answer so far
                                used_in, used_out = max(used_in, pt), max(used_out, ct)
                                server_in_tokens, server_out_tokens = used_before[0] + used_in, used_before[1] + used_out
                                has_server_usage = True
                        choices = event.get("choices") or []
                        if not choices:
                            continue
                        choice0 = choices[0]
                        fr = choice0.get("finish_reason")
                        if fr:
                            stop_reason = str(fr)
                        if ended_badly(fr):
                            raise broken_off()
                        delta = choice0.get("delta") or {}

                        # Accumulate OpenAI-standard streamed tool_calls chunks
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

                        if delta.get("reasoning_content") or delta.get("reasoning"):
                            pipeline.mark_reasoning_seen()
                        token = delta.get("content") or ""
                        if not token:
                            continue
                        round_raw_content.append(token)
                        if tool_calls_acc:
                            continue

                        if not await pipeline.feed(token):
                            # E-6 verified on oMLX 0.8.7 (2026-12-23): exiting client.stream() (or cancelling the
                            # task) closes the HTTP connection and drops oMLX active_requests 1 -> 0 within ~60ms.
                            break
                    else:
                        if not stop_reason:
                            raise broken_off()

                assembled: list[dict[str, Any]] = []
                for idx in sorted(tool_calls_acc.keys()):
                    item = tool_calls_acc[idx]
                    if not item["function"]["name"]:
                        continue
                    if not item["id"]:
                        item["id"] = f"call_local_{idx}"
                    assembled.append(item)
                return assembled, "".join(round_raw_content)

            async def _execute_round_with_fallbacks(
                round_messages: list[dict[str, Any]],
                *,
                allow_tools: bool,
            ) -> tuple[list[dict[str, Any]], str]:
                nonlocal stop_reason, refused, working_messages
                try_kwargs = self._supports_chat_template_kwargs is not False and llm_disable_thinking
                use_tools = allow_tools
                while True:
                    try:
                        return await _run_stream_round(
                            round_messages,
                            use_template_kwargs=try_kwargs,
                            include_tools=use_tools,
                        )
                    except LLMHTTPError as exc:  # oMLX has no rules of its own, but something else can be at its address
                        if not exc.refused:
                            raise
                        stop_reason, refused = "content_filter", True  # what came before it was shown already
                        return [], ""
                    except _RetryWithoutTemplateKwargs:
                        logger.info("oMLX rejected chat_template_kwargs, retrying standard request")
                        self._supports_chat_template_kwargs = False
                        try_kwargs = False
                    except _RetryWithoutTools as exc:
                        logger.warning("oMLX rejected tools payload, falling back to standard chat")
                        use_tools = False
                        if round_idx == 0:  # later it has used one, and what it found is among the messages
                            round_messages = working_messages = _what_it_reads(tools=False)
                            if takes_no_tools(str(exc), llm_model):
                                refused_now.append(offered)
                            elif about_one_tool(str(exc), llm_model):
                                refused_now.append(RefusedTools.about(offered[0], llm_base, llm_model, ONE_OF_THEM, mcp_tool_names))

            def _what_it_reads(*, tools: bool) -> list[dict[str, Any]]:
                out = for_model(messages, speech)
                if search_enabled and tools:
                    out = inject_local_web_search_hint(out, hint_text=fitting(LOCAL_WEB_SEARCH_HINT, speech))
                if mcp_tools and tools:
                    out = inject_mcp_prompt_hint_into_messages(out, mcp_tools)
                return list(out)

            await callbacks.on_status("thinking")
            offered = RefusedTools.about(active_mp.id if active_mp is not None else "", llm_base, llm_model, "searxng" if search_enabled else "", mcp_tool_names)
            refused_now: list[tuple] = []
            if offered in self._refused_tools:
                has_any_tools = False
                await self._refused_tools.tell(offered, callbacks)
            working_messages = _what_it_reads(tools=has_any_tools)
            max_tool_rounds = 2
            for round_idx in range(max_tool_rounds + 1):
                allow_tools = has_any_tools and (round_idx < max_tool_rounds)
                tool_calls, round_raw = await _execute_round_with_fallbacks(
                    working_messages,
                    allow_tools=allow_tools,
                )
                if not tool_calls or no_tool_now(stop_reason) or not allow_tools or pipeline.repetition_tripped:
                    break

                # Execute requested web_search / MCP tool calls and continue conversation
                await pipeline.reset_for_tool_round(clear_buffers=True)
                working_messages.append(
                    {
                        "role": "assistant",
                        "content": round_raw or None,
                        "tool_calls": tool_calls,
                    }
                )
                http_client = self._get_http_client()
                for tc in tool_calls:
                    fn_name = (tc.get("function") or {}).get("name") or ""
                    raw_args = (tc.get("function") or {}).get("arguments") or ""
                    args = _parse_tool_args(raw_args)
                    if fn_name == "web_search" and search_enabled:
                        q = str(args.get("query") or "").strip()
                        period = str(args.get("time_range") or "").strip()
                        res = await searxng_search(
                            searxng_url,
                            q,
                            max_results=s.searxng_max_results,
                            time_range=period,
                            client=http_client,
                        )
                        search_calls += 1
                        logger.info(
                            "oMLX SearXNG web_search -> ok=%s count=%d (%.0fms)",
                            res.get("ok"),
                            res.get("count", 0),
                            res.get("latency_ms", 0.0),
                        )
                        tool_output = res.get("formatted") or f"搜尋失敗：{res.get('error', '未知錯誤')}"
                    elif fn_name in mcp_tool_names and self._mcp_mgr is not None:
                        await callbacks.on_subtitle(tr("🧩 正在查詢外部工具..."), False, False)
                        lbl, tool_output = await self._mcp_mgr.call_tool(
                            fn_name,
                            raw_args,
                            profile_id=active_prof.id if active_prof else None,
                            profile_mcp_enabled=getattr(active_prof, "mcp_enabled", True) if active_prof else True,
                        )
                        await callbacks.on_subtitle(f"🧩 {lbl[:26]}...", False, False)
                    else:
                        tool_output = f"不支援的工具：{fn_name}"
                    tool_output = after_a_tool(tool_output, speech)

                    working_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": fn_name or "web_search",
                            "content": tool_output,
                        }
                    )

            resolved_mp = self._model_mgr.resolve_for_character(active_prof) if self._model_mgr is not None else None

            def _build_usage(final_text: str) -> dict[str, Any]:
                in_tok = server_in_tokens if has_server_usage else estimate_messages_tokens(messages)
                out_tok = server_out_tokens if has_server_usage else estimate_tokens_for_text(final_text)
                return {
                    "model_profile_id": resolved_mp.id if resolved_mp is not None else "qwen",
                    "provider": "omlx",
                    "model": llm_model,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "search_calls": search_calls,
                    "cost_usd": 0.0,
                    "estimated": not has_server_usage,
                }

            # nothing is estimated for a question that was refused at once
            at_once = refused and round_idx == 0 and pipeline.ttft_sec is None and not has_server_usage
            result = await pipeline.finish(stop_reason=stop_reason, usage_builder=None if at_once else _build_usage, after_a_tool=round_idx > 0, wanted_a_tool=bool(tool_calls))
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
        user_text = await self.transcribe(pcm16_16k)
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


class _RetryWithoutTemplateKwargs(Exception):
    pass


class _RetryWithoutTools(Exception):
    pass
