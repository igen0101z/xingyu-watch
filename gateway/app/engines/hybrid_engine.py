from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any

from ..config import GatewaySettings
from ..lang import tr
from ..language_rules import after_a_tool, before_the_rules, fitting
from ..languages import on_screen, speech_of
from ..mcp_manager import (
    McpManager,
    format_mcp_tools_gemini,
    inject_mcp_prompt_hint_into_text,
)
from ..model_profiles import (
    LLMHTTPError,
    ModelNotSelectedError,
    ModelProfile,
    ModelProfileManager,
    broken_off,
    ended_badly,
    classify_llm_http_error,
    error_in_stream,
    format_llm_http_error,
    gemini_model_of,
    missing_model_message,
)
from ..profiles import ProfileManager, annotate_user_message_with_time, build_effective_system_prompt
from ..protocol import pcm16_to_wav_bytes
from ..storage import key_in_use, what_failed
from ..usage_billing import estimate_messages_tokens, estimate_tokens_for_text
from ..web_search import (
    GEMINI_SEARXNG_TOOL,
    LOCAL_WEB_SEARCH_HINT,
    execute_searxng_tool_call,
    normalize_searxng_url,
    parse_web_search_args,
)
from .base import (
    EngineCallbacks,
    VoiceEngine,
)
from ..voice_service import VoiceService, explain_service_error
from .history import for_model
from .reply_pipeline import ReplyPipeline, blocked_by_gemini, no_tool_now, reason_for_log

logger = logging.getLogger("watchbot.hybrid")

# Models supporting ultra-fast `minimal` thinking in the Interactions API
_MINIMAL_THINKING_HINTS = ("flash-lite", "3.6-flash", "3.5-flash", "3-flash", "3.1-flash-lite")


def resolve_thinking_config(model_name: str, preferred_level: str = "auto_min") -> tuple[str, int]:
    """Pick the requested (or fastest supported) thinking_level + safe max_output_tokens for a Gemini model."""
    low_name = (model_name or "").lower()
    pref = (preferred_level or "auto_min").strip().lower()
    supports_minimal = any(hint in low_name for hint in _MINIMAL_THINKING_HINTS)

    if pref in ("auto_min", "minimal"):
        if supports_minimal:
            return "minimal", 320
        # Gemini 4 (hydrogen/argon/neon/carbon) and 3.8-flash have `low` as minimum thinking_level;
        # keep enough token budget so internal thoughts never truncate the 1-3 sentence watch reply.
        return "low", 1024
    if pref == "low":
        return "low", 1024
    if pref == "medium":
        if "3-pro" in low_name:
            return "high", 2048
        return "medium", 1536
    if pref == "high":
        return "high", 2048
    return ("minimal", 320) if supports_minimal else ("low", 1024)


def build_stateless_steps(
    history_messages: list[dict[str, str]],
    current_input: str | list[dict[str, Any]],
    max_history_messages: int = 16,
) -> list[dict[str, Any]]:
    """Convert local SessionHub history + current input into Interactions API StepParam list (for store=False)."""
    steps: list[dict[str, Any]] = []
    relevant = [
        m
        for m in (history_messages or [])
        if m.get("role") in ("user", "assistant") and (m.get("text") or m.get("content") or "").strip()
    ]
    for m in relevant[-max_history_messages:]:
        txt = (m.get("content") if "content" in m else m.get("text") or "").strip()
        if not txt:
            continue
        step_type = "user_input" if m["role"] == "user" else "model_output"
        steps.append({"type": step_type, "content": [{"type": "text", "text": txt}]})

    if isinstance(current_input, str):
        steps.append({"type": "user_input", "content": [{"type": "text", "text": current_input}]})
    else:
        steps.append({"type": "user_input", "content": current_input})
    return steps


class HybridEngine(VoiceEngine):
    """Hybrid engine: Low-latency stateless Gemini Interactions API + Mac oMLX Qwen3-TTS (Base Clone / VoiceDesign)."""

    name = "hybrid"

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
        self._cached_client: Any = None
        self._cached_api_key: str = ""

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    def _get_client(self, api_key: str):
        """Reuse a single genai.Client across turns to keep TLS 1.3 / HTTP/2 connections warm."""
        key_in_use.set(api_key)
        if self._cached_client is None or self._cached_api_key != api_key:
            from google import genai

            self._cached_client = genai.Client(api_key=api_key)
            self._cached_api_key = api_key
        return self._cached_client

    def _to_display(self, text: str, so_far: str = "") -> str:
        return on_screen(self.settings, text, so_far)

    def reset_conversation(self, profile_id: str | None = None) -> None:
        # Stateless mode reads directly from SessionHub history; nothing server-side to clear.
        pass

    async def _run_gemini_interaction_with_qwen_tts(
        self,
        input_payload: Any,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
        asr_sec: float = 0.0,
    ) -> tuple[str, str]:
        s = self.settings
        active_prof = self._profile_mgr.active_profile if self._profile_mgr else None
        active_mp = self._model_mgr.resolve_for_character(active_prof) if self._model_mgr else None
        mp_is_gemini = active_mp is not None and active_mp.llm_provider == "gemini"
        model_name = gemini_model_of(active_mp, s)
        if not model_name:
            raise ModelNotSelectedError(missing_model_message(active_mp.name if active_mp else "Gemini"))
        api_key = ((active_mp.llm_api_key if mp_is_gemini else "") or "").strip() or s.gemini_api_key.strip()
        if not api_key:
            raise RuntimeError(tr("尚未設定 Gemini API Key，請前往「設定 → 對話模型」設定。"))

        speech = speech_of(active_prof, s)
        passed_sys = next(
            (str(m.get("content") or "").strip() for m in (history_messages or []) if m.get("role") == "system"),
            "",
        )
        if passed_sys:
            sys_prompt = passed_sys
        else:
            sys_prompt = (
                build_effective_system_prompt(active_prof, speech)
                if active_prof and active_prof.system_prompt.strip()
                else s.bot_system_prompt
            )
        searxng_url = normalize_searxng_url(s.searxng_base_url)
        search_mode = active_mp.resolved_search_mode() if mp_is_gemini else ("native" if s.gemini_enable_search else "off")
        use_native_search = search_mode == "native"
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
        enable_search = use_native_search or use_searxng_search
        thinking_pref = getattr(active_mp, "llm_thinking_level", "auto_min") if mp_is_gemini else "auto_min"
        thinking_level, max_output_tokens = resolve_thinking_config(model_name, thinking_pref)
        if mp_is_gemini and getattr(active_mp, "llm_max_tokens", 0):
            max_output_tokens = max(max_output_tokens, min(2048, int(active_mp.llm_max_tokens)))
        if speech.translated or enable_search:
            max_output_tokens = max(max_output_tokens, 512)
        context_turns = max(4, min(30, int(getattr(active_mp, "llm_context_turns", 12)))) if mp_is_gemini else 12

        if use_searxng_search and "web_search" not in sys_prompt and "即時聯網" not in sys_prompt:
            sys_prompt = before_the_rules(sys_prompt, fitting(LOCAL_WEB_SEARCH_HINT, speech))
        if mcp_tools:
            sys_prompt = inject_mcp_prompt_hint_into_text(sys_prompt, mcp_tools)

        client = self._get_client(api_key)
        search_invoked = False

        async with ReplyPipeline(
            callbacks=callbacks,
            synthesize_sentence=self._voice.synthesize_sentence,
            profile=active_prof,
            speech=speech,
            to_display=self._to_display,
            min_chunk_chars=max(4, s.omlx_tts_min_chunk_chars),
            normal_min_chars=max(14, s.omlx_tts_min_chunk_chars + 8),
            use_think_filter=False,
            engine_label="Hybrid",
            repetition_fallback_bilingual=(
                "あっ、ごめんね……ちょっとぼーっとしちゃったにゃ！",
                "啊、抱歉……剛才稍微分神了一下喵，主人可以再說一次嗎？",
            ) if (speech.say, speech.reads) == ("ja", "zh") else None,
            logger_obj=logger,
        ) as pipeline:
            await callbacks.on_status("thinking")
            if isinstance(input_payload, str):
                *effective_history, newest = for_model([*history_messages, {"role": "user", "content": input_payload}], speech)
                effective_input = newest["content"]
            else:
                effective_history, effective_input = for_model(history_messages, speech), input_payload
            steps = build_stateless_steps(effective_history, effective_input, max_history_messages=context_turns * 2)
            search_calls = 0
            server_in_tokens = 0
            server_out_tokens = 0
            has_server_usage = False
            stop_reason, refused = "", False
            has_client_tools = use_searxng_search or bool(mcp_tools)
            max_tool_rounds = 2 if has_client_tools else 0
            gem_mcp_tools = format_mcp_tools_gemini(mcp_tools)

            for round_idx in range(max_tool_rounds + 1):
                stop_reason = ""
                create_kwargs: dict[str, Any] = {
                    "model": model_name,
                    "input": steps,
                    "system_instruction": sys_prompt,
                    "generation_config": {
                        "max_output_tokens": max_output_tokens,
                        "thinking_level": thinking_level,
                    },
                    "stream": True,
                    # store=False avoids ~3-4s of server-side DB persistence latency per turn;
                    # local SessionHub already preserves per-character conversation history.
                    "store": False,
                }
                round_tools: list[dict[str, Any]] = []
                if use_native_search:
                    round_tools.append({"type": "google_search"})
                elif use_searxng_search and round_idx < max_tool_rounds:
                    round_tools.append(dict(GEMINI_SEARXNG_TOOL))
                if gem_mcp_tools and round_idx < max_tool_rounds:
                    round_tools.extend(gem_mcp_tools)
                if round_tools:
                    create_kwargs["tools"] = round_tools

                fn_calls: list[dict[str, Any]] = []
                active_fc: dict[str, Any] | None = None
                stream_steps_by_idx: dict[int, dict[str, Any]] = {}
                completed_model_steps: list[dict[str, Any]] = []

                def _serialize_step(st: Any) -> dict[str, Any] | None:
                    if isinstance(st, dict):
                        return dict(st)
                    dump_fn = getattr(st, "model_dump", None)
                    if callable(dump_fn):
                        try:
                            d = dump_fn(mode="json", exclude_none=True)
                            if isinstance(d, dict) and d.get("type"):
                                return d
                        except Exception:
                            try:
                                d = dump_fn(exclude_none=True)
                                if isinstance(d, dict) and d.get("type"):
                                    return d
                            except Exception:
                                pass
                    st_type = getattr(st, "type", None)
                    if not st_type:
                        return None
                    out: dict[str, Any] = {"type": str(st_type)}
                    for attr in ("id", "name", "arguments", "signature", "summary", "content", "result", "call_id"):
                        val = getattr(st, attr, None)
                        if val is not None:
                            out[attr] = dict(val) if isinstance(val, dict) else val
                    return out

                try:
                    stream = await client.aio.interactions.create(**create_kwargs)
                except Exception as api_exc:
                    code = int(getattr(api_exc, "code", None) or getattr(api_exc, "status_code", None) or 0)
                    msg_str = str(api_exc)
                    body = getattr(api_exc, "body", None)
                    if isinstance(body, dict) and isinstance(body.get("error"), dict) and blocked_by_gemini(body["error"].get("code")):
                        stop_reason, refused = "content_filter", True
                        break
                    if code in (400, 404, 422):
                        raise LLMHTTPError(code, msg_str, content_type="application/json", model=model_name) from api_exc
                    if classify_llm_http_error(404, msg_str, content_type="application/json", model=model_name) == "model_not_found":
                        raise LLMHTTPError(404, msg_str, content_type="application/json", model=model_name) from api_exc
                    if code:  # the package puts the whole answer of the service into its own words
                        raise LLMHTTPError(code, msg_str, content_type="application/json", model=model_name) from api_exc
                    raise
                complete = False
                async for event in stream:
                    ev_type = getattr(event, "event_type", "")
                    if ev_type == "error":
                        error = getattr(event, "error", None)
                        if blocked_by_gemini(getattr(error, "code", None)):
                            stop_reason = "content_filter"
                            fn_calls.clear()  # nothing is looked up for an answer that does not come
                            break
                        said = {"code": getattr(error, "code", None), "message": getattr(error, "message", None) or "unknown error"}
                        raise error_in_stream({"error": said}, model_name) or broken_off()
                    if ev_type == "step.start":
                        step = getattr(event, "step", None)
                        step_idx = getattr(event, "index", None)
                        step_type = getattr(step, "type", None) if step else None
                        if step_type == "google_search_call":
                            search_invoked = True
                            search_calls += 1
                            await callbacks.on_subtitle(tr("🔍 正在聯網搜尋即時資訊..."), False, False)
                            ser = _serialize_step(step)
                            if ser is not None:
                                idx_k = int(step_idx) if step_idx is not None else len(stream_steps_by_idx)
                                stream_steps_by_idx[idx_k] = ser
                        elif step_type == "thought":
                            pipeline.mark_reasoning_seen()
                            idx_k = int(step_idx) if step_idx is not None else len(stream_steps_by_idx)
                            ser = _serialize_step(step) or {"type": "thought"}
                            stream_steps_by_idx[idx_k] = ser
                        elif step_type == "function_call":
                            fc_id = str(getattr(step, "id", "") or f"fc_{len(fn_calls)}")
                            fc_name = str(getattr(step, "name", "") or "web_search")
                            fc_args = getattr(step, "arguments", None)
                            idx_k = int(step_idx) if step_idx is not None else len(stream_steps_by_idx)
                            stream_steps_by_idx[idx_k] = {
                                "type": "function_call",
                                "id": fc_id,
                                "name": fc_name,
                                "arguments": dict(fc_args) if isinstance(fc_args, dict) else {},
                            }
                            active_fc = {
                                "id": fc_id,
                                "name": fc_name,
                                "arguments": dict(fc_args) if isinstance(fc_args, dict) else {},
                                "raw_args": "",
                                "step_idx": idx_k,
                            }
                            fn_calls.append(active_fc)
                        elif step_type == "model_output" and not fn_calls:
                            for item in getattr(step, "content", None) or []:
                                if getattr(item, "type", None) == "text" and getattr(item, "text", None):
                                    if not await pipeline.feed(item.text):
                                        break
                            if pipeline.repetition_tripped:
                                break
                    elif ev_type == "step.delta":
                        delta = getattr(event, "delta", None)
                        step_idx = getattr(event, "index", None)
                        d_type = getattr(delta, "type", None) if delta else None
                        if d_type == "text" and getattr(delta, "text", None) and not fn_calls:
                            if not await pipeline.feed(delta.text):
                                break
                        elif d_type == "thought_signature":
                            sig = getattr(delta, "signature", None)
                            if sig:
                                idx_k = int(step_idx) if step_idx is not None else len(stream_steps_by_idx)
                                entry = stream_steps_by_idx.get(idx_k)
                                if entry is None:
                                    entry = {"type": "thought"}
                                    stream_steps_by_idx[idx_k] = entry
                                entry["signature"] = sig
                        elif d_type in ("arguments", "arguments_delta") and active_fc is not None:
                            arg_part = getattr(delta, "arguments", None)
                            if isinstance(arg_part, dict):
                                active_fc["arguments"].update(arg_part)
                            elif arg_part:
                                active_fc["raw_args"] += str(arg_part)
                    elif ev_type == "interaction.status_update":
                        st_val = getattr(event, "status", None)
                        if st_val:
                            stop_reason = str(st_val)
                    elif ev_type in ("interaction.complete", "interaction.completed"):
                        complete = True
                        inter = getattr(event, "interaction", None)
                        st_val = getattr(inter, "status", None) if inter is not None else None
                        if st_val:
                            stop_reason = str(st_val)
                        u_obj = getattr(inter, "usage", None) if inter is not None else None
                        if u_obj is not None:
                            in_t = int(getattr(u_obj, "total_input_tokens", 0) or getattr(u_obj, "input_tokens", 0) or 0)
                            out_t = int(getattr(u_obj, "total_output_tokens", 0) or getattr(u_obj, "output_tokens", 0) or 0)
                            if in_t or out_t:
                                server_in_tokens += in_t
                                server_out_tokens += out_t
                                has_server_usage = True
                        # Capture ALL completed model steps (including thought + signature + function_call) verbatim!
                        for st in getattr(inter, "steps", None) or []:
                            ser = _serialize_step(st)
                            if ser is not None and ser.get("type") not in ("user_input", "function_result"):
                                completed_model_steps.append(ser)
                            if getattr(st, "type", None) == "function_call":
                                st_id = str(getattr(st, "id", "") or f"fc_{len(fn_calls)}")
                                st_name = str(getattr(st, "name", "") or "web_search")
                                st_args = getattr(st, "arguments", None)
                                match = next((c for c in fn_calls if c["id"] == st_id), None)
                                if match is not None:
                                    if isinstance(st_args, dict) and st_args:
                                        match["arguments"] = dict(st_args)
                                else:
                                    fn_calls.append(
                                        {
                                            "id": st_id,
                                            "name": st_name,
                                            "arguments": dict(st_args) if isinstance(st_args, dict) else {},
                                            "raw_args": "",
                                        }
                                    )
                else:
                    if not complete or ended_badly(stop_reason):
                        raise broken_off()

                if not fn_calls or no_tool_now(stop_reason) or not has_client_tools or round_idx >= max_tool_rounds:
                    break

                await pipeline.reset_for_tool_round(clear_buffers=True)
                # Finalize streamed function_call arguments in stream_steps_by_idx as fallback
                for fc in fn_calls:
                    eff_args_tmp: Any = fc["arguments"] if fc["arguments"] else fc["raw_args"]
                    if not fc["arguments"] and isinstance(eff_args_tmp, str) and eff_args_tmp.strip():
                        try:
                            parsed_a = json.loads(eff_args_tmp)
                            if isinstance(parsed_a, dict):
                                fc["arguments"] = parsed_a
                        except json.JSONDecodeError:
                            pass
                    sidx = fc.get("step_idx")
                    if sidx is not None and sidx in stream_steps_by_idx:
                        stream_steps_by_idx[sidx]["arguments"] = dict(fc["arguments"])

                # Replay ALL model-generated steps from this round verbatim (preserving thought signatures!)
                model_replay_steps: list[dict[str, Any]] = []
                if completed_model_steps and any(st.get("type") == "function_call" for st in completed_model_steps):
                    has_thought_sig = any(
                        st.get("type") == "thought" and st.get("signature") for st in completed_model_steps
                    )
                    if not has_thought_sig:
                        for idx_k in sorted(stream_steps_by_idx.keys()):
                            st_d = stream_steps_by_idx[idx_k]
                            if st_d.get("type") == "thought" and st_d.get("signature"):
                                model_replay_steps.append(st_d)
                    model_replay_steps.extend(completed_model_steps)
                elif stream_steps_by_idx:
                    for idx_k in sorted(stream_steps_by_idx.keys()):
                        model_replay_steps.append(stream_steps_by_idx[idx_k])
                else:
                    for fc in fn_calls:
                        model_replay_steps.append(
                            {"type": "function_call", "id": fc["id"], "name": fc["name"], "arguments": fc["arguments"]}
                        )
                steps.extend(model_replay_steps)

                for fc in fn_calls:
                    eff_args: Any = fc["arguments"] if fc["arguments"] else fc["raw_args"]
                    q_s, tr_s = parse_web_search_args(eff_args)
                    norm_args = fc["arguments"] or ({"query": q_s, **({"time_range": tr_s} if tr_s else {})} if q_s else {})
                    if fc["name"] == "web_search" and use_searxng_search:
                        search_invoked = True
                        search_calls += 1
                        await callbacks.on_subtitle(tr("🔍 正在搜尋即時資訊..."), False, False)
                        q_str, res_txt = await execute_searxng_tool_call(
                            searxng_url,
                            norm_args,
                            max_results=s.searxng_max_results,
                        )
                        if q_str:
                            await callbacks.on_subtitle(tr("🔍 正在搜尋：{what}...", what=q_str[:24]), False, False)
                    elif fc["name"] in mcp_tool_names and self._mcp_mgr is not None:
                        await callbacks.on_subtitle(tr("🧩 正在查詢外部工具..."), False, False)
                        lbl, res_txt = await self._mcp_mgr.call_tool(
                            fc["name"],
                            eff_args,
                            profile_id=active_prof.id if active_prof else None,
                            profile_mcp_enabled=getattr(active_prof, "mcp_enabled", True) if active_prof else True,
                        )
                        await callbacks.on_subtitle(f"🧩 {lbl[:26]}...", False, False)
                    else:
                        res_txt = f"不支援的工具：{fc['name']}"
                    res_txt = after_a_tool(res_txt, speech)
                    steps.append(
                        {
                            "type": "function_result",
                            "call_id": fc["id"],
                            "name": fc["name"],
                            "result": [{"type": "text", "text": res_txt}],
                        }
                    )

            llm_sec = time.perf_counter() - pipeline.start_time

            def _build_usage(final_text: str) -> dict[str, Any]:
                est_in = estimate_tokens_for_text(sys_prompt) + estimate_messages_tokens(effective_history)
                if isinstance(effective_input, str):
                    est_in += estimate_tokens_for_text(effective_input)
                else:
                    est_in += 120
                in_tok = server_in_tokens if has_server_usage else est_in
                out_tok = server_out_tokens if has_server_usage else estimate_tokens_for_text(final_text)
                return {
                    "model_profile_id": active_mp.id if active_mp is not None else "gemini",
                    "provider": "gemini",
                    "model": model_name,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "search_calls": max(search_calls, 1 if search_invoked else 0),
                    "cost_usd": 0.0,
                    "estimated": not has_server_usage,
                }

            # nothing is estimated for a question that was refused at once
            at_once = refused and round_idx == 0 and pipeline.ttft_sec is None and not has_server_usage
            result = await pipeline.finish(stop_reason=stop_reason, usage_builder=None if at_once else _build_usage, after_a_tool=round_idx > 0, wanted_a_tool=bool(fn_calls))
            logger.info(
                "Hybrid latency | model=%s thinking=%s search=%s stop=%s | ASR=%.2fs | TTFT=%.2fs | LLM=%.2fs | FirstAudio=%.2fs",
                model_name,
                thinking_level,
                search_invoked,
                reason_for_log(stop_reason),
                asr_sec,
                result.ttft_sec if result.ttft_sec is not None else -1.0,
                llm_sec,
                result.first_audio_sec if result.first_audio_sec is not None else -1.0,
            )
            return result.full_text, result.final_emotion

    async def handle_audio_turn(
        self,
        pcm16_16k: bytes,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
        *,
        prev_timestamp: float | None = None,
        skip_asr: bool = False,
    ) -> tuple[str, str, str]:
        await callbacks.on_status("thinking")
        t_asr = time.perf_counter()
        user_text = ""
        if not skip_asr:
            try:
                active_prof = self._profile_mgr.active_profile if self._profile_mgr else None
                user_text = await self._voice.transcribe(pcm16_16k, profile=active_prof)
            except Exception as exc:
                logger.info("Voice ASR unavailable (%s), sending inline audio directly to Gemini", what_failed(exc))
        asr_sec = time.perf_counter() - t_asr

        gap_hrs = self.settings.conversation_gap_notice_hours
        if user_text:
            await callbacks.on_user_transcript(user_text, True)
            input_payload: Any = annotate_user_message_with_time(
                user_text,
                prev_timestamp=prev_timestamp,
                gap_threshold_hours=gap_hrs,
            )
        else:
            wav_bytes = pcm16_to_wav_bytes(pcm16_16k, sample_rate=16000)
            b64_wav = base64.b64encode(wav_bytes).decode("ascii")
            user_text = "（語音訊息）"
            await callbacks.on_user_transcript(user_text, True)
            prompt_text = annotate_user_message_with_time(
                "請聽這段語音並直接用角色口吻簡短回覆。",
                prev_timestamp=prev_timestamp,
                gap_threshold_hours=gap_hrs,
            )
            input_payload = [
                {"type": "text", "text": prompt_text},
                {"type": "audio", "data": b64_wav, "mime_type": "audio/wav"},
            ]

        assistant_text, emo = await self._run_gemini_interaction_with_qwen_tts(
            input_payload, history_messages, callbacks, asr_sec=asr_sec
        )
        return user_text, assistant_text, emo

    async def test_connection(
        self,
        *,
        api_key: str | None = None,
        model_name: str | None = None,
        profile_name: str = "Gemini",
    ) -> dict[str, Any]:
        s = self.settings
        eff_key = (api_key or "").strip() or s.gemini_api_key.strip()
        eff_model = (s.gemini_text_model if model_name is None else model_name).strip()
        if not eff_model:
            return {"ok": False, "model": "", "error": missing_model_message(profile_name)}
        if not eff_key:
            return {"ok": False, "model": eff_model, "error": tr("尚未設定 Gemini API Key")}
        try:
            client = self._get_client(eff_key)
            resp = await client.aio.interactions.create(
                model=eff_model,
                input=[{"type": "user_input", "content": [{"type": "text", "text": "ping"}]}],
                generation_config={"max_output_tokens": 16, "thinking_level": resolve_thinking_config(eff_model)[0]},
                stream=False,
                store=False,
            )
            _ = resp
            return {"ok": True, "model": eff_model}
        except Exception as exc:
            code = int(getattr(exc, "code", None) or getattr(exc, "status_code", None) or 0)
            msg_str = str(exc)
            if code or classify_llm_http_error(404, msg_str, content_type="application/json", model=eff_model) == "model_not_found":
                return {
                    "ok": False,
                    "model": eff_model,
                    "error": format_llm_http_error(code or 404, msg_str, content_type="application/json", model=eff_model),
                }
            return {"ok": False, "model": eff_model, "error": explain_service_error(exc, kind="llm")}

    async def handle_text_turn(
        self,
        user_text: str,
        history_messages: list[dict[str, str]],
        callbacks: EngineCallbacks,
    ) -> tuple[str, str]:
        return await self._run_gemini_interaction_with_qwen_tts(user_text, history_messages, callbacks)
