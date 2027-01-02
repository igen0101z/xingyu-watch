from __future__ import annotations

import ipaddress
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from . import config as _cfg_mod
from .config import DATA_DIR, EngineMode, GatewaySettings, omlx_key_for
from .host import DOCKER_HOST, beside, usual_omlx
from .lang import listed, tr
from .profiles import OPENAI_COMPAT_PRESETS, CharacterProfile, CharacterProfileUpdate, ProfileManager
from .storage import InFile, backup_corrupt_file, is_there, load_json_safe, sanitize_error_message

LlmProvider = Literal["omlx", "gemini", "openai_compat", "anthropic", "muse_bridge"]
VoicePipeline = Literal["shared_omlx", "custom_omlx", "vllm_omni", "sglang_omni", "openai_audio", "gemini_live"]
ThinkingLevelPref = Literal["auto_min", "low", "medium", "high"]
# "searxng" is the search service that is chosen in the settings, whichever that is (C-40). The word stays: an older version
# sets the whole file of the models aside when it finds one that it does not know
SearchMode = Literal["off", "native", "searxng"]

LOCAL_LLM_PRESETS = frozenset({"ollama", "lmstudio", "llamacpp", "vllm", "sglang"})
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def is_local_endpoint(raw_url: str) -> bool:
    """Return True if `raw_url` targets a local/LAN/Tailscale host rather than a public internet domain.

    Covers loopback, RFC 1918 private IPs, IPv6 ULA/link-local, Tailscale CGNAT (100.64.0.0/10),
    `.local` / `.lan` mDNS/LAN domains, single-label hostnames without dots, and the host as Docker calls it. Other names
    that end in `.internal` can be servers of a company.
    """
    s = (raw_url or "").strip()
    if not s:
        return False
    probe = s if "://" in s else f"http://{s}"
    try:
        parsed = urlparse(probe)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".lan") or host == DOCKER_HOST:
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT:
            return True
        return False
    except ValueError:
        return "." not in host


def is_openai_official(base_url: str = "", preset: str = "") -> bool:
    """OpenAI's own service, not the many others that speak the same protocol."""
    low_url = (base_url or "").strip().lower()
    return "api.openai.com" in low_url or (not low_url and (preset or "").strip().lower() == "openai")


# How long a reply may get. OpenAI renamed the field and its current models refuse the old name;
# most other services only know the old one.
REPLY_LIMIT_FIELDS = ("max_tokens", "max_completion_tokens")
# A model that thinks first spends this limit on its thoughts too, and would run out before it says a word.
THINKING_REPLY_LIMIT = 1600


def reply_limit_field(base_url: str = "", preset: str = "") -> str:
    return "max_completion_tokens" if is_openai_official(base_url, preset) else "max_tokens"


def rejected_limit_field(payload: dict[str, Any], error_text: str) -> str:
    """The reply-limit field in `payload` that the service's error message names, or an empty string."""
    low = (error_text or "").lower()
    return next((f for f in REPLY_LIMIT_FIELDS if f in payload and f in low), "")


def rename_limit_field(payload: dict[str, Any], field: str) -> str:
    """Sends the same limit under its other name. Returns that name."""
    other = REPLY_LIMIT_FIELDS[1 - REPLY_LIMIT_FIELDS.index(field)]
    payload[other] = payload.pop(field)
    return other


def rejects_temperature(payload: dict[str, Any], error_text: str) -> bool:
    """True when the error is about the temperature and not about one of the thinking fields."""
    low = (error_text or "").lower()
    return "temperature" in payload and "temperature" in low and not any(
        f in payload and f in low for f in ("reasoning_effort", "chat_template_kwargs", "thinking")
    )


def build_disable_thinking_fields(
    provider: str,
    *,
    base_url: str = "",
    preset: str = "",
    model: str = "",
    disable_thinking: bool = True,
) -> dict[str, Any]:
    """Single source of truth for disable-thinking payload fields shared by chat engines and memory extraction.

    - oMLX / llama.cpp / vLLM / SGLang: `chat_template_kwargs: {"enable_thinking": False}`
    - Ollama / LM Studio: `reasoning_effort: "none"` (never Ollama's `think` param on OpenAI-compat)
    - DeepSeek official: `thinking: {"type": "disabled"}` (skip on `reasoner` models)
    - Zhipu / Z.ai GLM: `thinking: {"type": "disabled" | "enabled"}`
    - OpenAI official: `reasoning_effort: "none"` (its models think by default, and refuse tools here while they do)
    """
    prov = (provider or "").strip().lower()
    low_url = (base_url or "").strip().lower()
    low_preset = (preset or "").strip().lower()
    low_model = (model or "").strip().lower()

    if prov == "omlx":
        return {"chat_template_kwargs": {"enable_thinking": False}} if disable_thinking else {}

    if prov != "openai_compat":
        return {}

    is_ds = "deepseek.com" in low_url or (low_preset == "deepseek" and (not low_url or "deepseek" in low_url))
    if is_ds:
        if disable_thinking and "reasoner" not in low_model:
            return {"thinking": {"type": "disabled"}}
        return {}

    is_zhipu = "api.z.ai" in low_url or "bigmodel.cn" in low_url or (
        low_preset == "zhipu" and (not low_url or "z.ai" in low_url or "bigmodel" in low_url)
    )
    if is_zhipu:
        return {"thinking": {"type": "disabled" if disable_thinking else "enabled"}}

    if not disable_thinking:
        return {}

    if low_preset in ("ollama", "lmstudio") or is_openai_official(base_url, preset):
        return {"reasoning_effort": "none"}

    if low_preset in ("llamacpp", "vllm", "sglang"):
        return {"chat_template_kwargs": {"enable_thinking": False}}

    # Heuristic for custom preset pointing to a local runtime
    if low_preset in ("", "custom") and is_local_endpoint(base_url):
        try:
            parsed = urlparse(base_url if "://" in base_url else f"http://{base_url}")
            port = parsed.port
        except ValueError:
            port = None
        if port in (11434, 1234):
            return {"reasoning_effort": "none"}
        return {"chat_template_kwargs": {"enable_thinking": False}}

    return {}


def supports_native_search(provider: str, base_url: str = "", preset: str = "") -> bool:
    """Return True if the provider/endpoint offers a built-in server-side web search tool."""
    prov = (provider or "").strip().lower()
    if prov in ("gemini", "anthropic"):
        return True
    if prov == "openai_compat":
        low_url = (base_url or "").strip().lower()
        low_preset = (preset or "").strip().lower()
        is_ds = "deepseek.com" in low_url or (low_preset == "deepseek" and (not low_url or "deepseek" in low_url))
        is_xai = "api.x.ai" in low_url or low_url.endswith("x.ai/v1") or (low_preset == "xai" and (not low_url or "x.ai" in low_url))
        return is_ds or is_xai
    return False

MODEL_PROFILES_PATH: Path | None = None
BUILTIN_MODEL_PROFILE_IDS = frozenset({"qwen", "gemini"})


class ModelNotSelectedError(RuntimeError):
    """Raised when a character's model profile has no model selected yet."""


def missing_model_message(name: str) -> str:
    label = (name or "").strip() or tr("此設定")
    return tr("「{label}」尚未選擇模型，請前往「設定 → 對話模型」選擇", label=label)


def gemini_model_of(mp: Any, settings: GatewaySettings, *, live: bool = False) -> str:
    """The Gemini model that a profile uses ("" when none was chosen). The one in the settings (`.env`) is that of the
    built-in profile; another profile that has none does not quietly use it."""
    is_gemini = mp is not None and getattr(mp, "llm_provider", "") == "gemini"
    own = (getattr(mp, "gemini_live_model" if live else "llm_model", "") or "").strip() if is_gemini else ""
    if own or (is_gemini and getattr(mp, "id", "gemini") != "gemini"):
        return own
    return ((settings.gemini_live_model if live else settings.gemini_text_model) or "").strip()


def has_model(mp: ModelProfile, settings: GatewaySettings) -> bool:
    """Whether a model was ever chosen for this profile. The console tells it the same way (`noModelOf` in services.js)."""
    if mp.llm_provider == "muse_bridge":
        return True
    if mp.llm_provider == "omlx":
        return bool(mp.llm_model.strip() or settings.omlx_llm_model.strip())
    if mp.llm_provider == "gemini":
        return bool(gemini_model_of(mp, settings)) and (mp.voice_pipeline != "gemini_live" or bool(gemini_model_of(mp, settings, live=True)))
    return bool(mp.llm_model.strip())


class LLMHTTPError(RuntimeError):
    """Structured HTTP error from an LLM provider so 404/400 model-not-found vs wrong-URL can be formatted cleanly."""

    def __init__(
        self,
        status_code: int,
        body: str = "",
        *,
        content_type: str = "",
        model: str = "",
    ) -> None:
        self.status_code = int(status_code or 0)
        self.body = str(body or "")
        self.content_type = str(content_type or "")
        self.model = str(model or "").strip()
        super().__init__(f"HTTP {self.status_code}: {self.body[:240]}")

    @property
    def refused(self) -> bool:
        return refused_for_content(self.body)


# How a service says that its rules do not allow what was said, or the answer to it. `code`, `type` or OpenRouter's `error_type`,
# always the whole word: `throttling.data_inspection` only means that nobody could look at it. From the documentation of each
# one, December 2026.
_REFUSED_CODES = frozenset({
    "content_filter",  # Azure, Kimi
    "content_policy_violation", "refusal",  # OpenAI, OpenRouter
    "1301",  # Z.ai
    "data_inspection_failed", "datainspectionfailed", "ipinfringementsuspect",  # Alibaba Model Studio
    "custom_role_blocked", "customroleblocked", "faq_rule_blocked", "faqruleblocked",
})  # fmt: skip
# These have only words for it. OpenAI's code `invalid_prompt` can also be a mistake in the request.
_REFUSED_WORDS = (
    "content exists risk",  # DeepSeek
    "blocked by content filtering policy",  # Anthropic
    "flagged as potentially violating",  # OpenAI
    "limited access to this content for safety reasons",  # OpenAI as well. Only in the tests of its own program Codex
    "violates usage guidelines",  # xAI. Only in the tests of its own program Grok Build
    "prompt injection patterns detected", "request blocked by content filter",  # OpenRouter's own filters, if they are turned on
)


def refused_for_content(body: str) -> bool:
    """Whether this error is about what was said. Then the same question would be refused every time, and what is sent
    together with it as well."""
    try:
        said = json.loads(body)
    except ValueError:
        return False
    if not isinstance(said, dict):
        return False
    error = said.get("error")
    error = error if isinstance(error, dict) else {**said, "message": error if isinstance(error, str) else said.get("message")}
    more = error.get("metadata")
    more = more if isinstance(more, dict) else {}
    if (inner := more.get("raw")) and refused_for_content(inner if isinstance(inner, str) else json.dumps(inner)):
        return True  # OpenRouter only says that something went wrong, and hands on what the service behind it said
    if "flagged_input" in more or any(str(c or "").strip().lower() in _REFUSED_CODES for c in (error.get("code"), error.get("type"), error.get("error_type"), more.get("error_type"))):
        return True
    message = str(error.get("message") or "").lower()
    return any(words in message for words in _REFUSED_WORDS)


# The quota is used up, or the plan has ended: OpenAI, and four of Z.ai. With its others (1302, 1303, 1305) it is only busy.
_NOTHING_LEFT = frozenset({"insufficient_quota", "1113", "1308", "1309", "1310"})
# The status of HTTP that an error would have had. In the middle of an answer there is only the `code`, `status` or `type`.
_STATUS_OF = {
    **dict.fromkeys(("invalid_request_error", "invalid_request", "invalid_argument", "invalid_prompt", "context_length_exceeded"), 400),
    **dict.fromkeys(("authentication_error", "unauthenticated"), 401),
    "billing_error": 402,
    **dict.fromkeys(("permission_error", "permission_denied"), 403),
    "request_too_large": 413,
    **dict.fromkeys(("rate_limit_exceeded", "rate_limit_error", "too_many_requests", "resource_exhausted", "1302", "1303", "1305", *_NOTHING_LEFT), 429),
    **dict.fromkeys(("server_error", "api_error", "internal_error", "internal"), 500),
    **dict.fromkeys(("unavailable", "service_unavailable"), 503),
    **dict.fromkeys(("timeout_error", "deadline_exceeded"), 504),
    "overloaded_error": 529,
}  # fmt: skip


def _codes_of(error: Any) -> list[str]:
    return [str(error.get(k) or "").strip().lower() for k in ("code", "status", "type")] if isinstance(error, dict) else []


def nothing_left(body: str) -> bool:
    """Whether this error stays until somebody pays, or the quota is renewed."""
    try:
        said = json.loads(body)
    except ValueError:
        return False
    if isinstance(said, list):  # Google's way to answer
        said = next(iter(said), None)
    if not isinstance(said, dict):
        return False
    error = said.get("error")
    error = error if isinstance(error, dict) else {**said, "message": error if isinstance(error, str) else said.get("message")}
    more = error.get("metadata")
    if isinstance(more, dict) and (inner := more.get("raw")) and nothing_left(inner if isinstance(inner, str) else json.dumps(inner)):
        return True  # OpenRouter hands on what the service behind it said, and LiteLLM has it in its message
    return not _NOTHING_LEFT.isdisjoint(_codes_of(error)) or re.search(r"\bcode\W{1,5}(?:1113|1308|1309|1310)\b", str(error.get("message") or "")) is not None


def error_in_stream(event: dict[str, Any], model: str = "") -> LLMHTTPError | None:
    """An answer that has begun with HTTP 200 can still fail. The service then sends the error as one more event."""
    error = event.get("error")
    if not error:
        return None
    known = [_STATUS_OF.get(c) or (int(c) if c.isdigit() else 0) for c in _codes_of(error)]
    status = next((n for n in known if 400 <= n < 600 and n != 500), 500 if 500 in known else 0)  # 0: what the service says is shown
    return LLMHTTPError(status, json.dumps({"error": error}, ensure_ascii=False), content_type="application/json", model=model)


def broken_off() -> RuntimeError:
    """The stream is over, but the service has not said that the answer is complete: the connection was lost on the way."""
    return RuntimeError(tr("模型的回答中斷，請再試一次"))


_ENDED_BADLY = frozenset({"error", "failed", "cancelled", "canceled", "abort", "aborted", "network_error", "insufficient_system_resource"})


def ended_badly(reason: Any) -> bool:
    """Whether a service says that it could not finish: `reason` is what it gives as the reason for the end (GLM, DeepSeek
    and vLLM have words of their own for it). Then what has come so far is not the answer (C-58)."""
    return str(reason or "").strip().lower() in _ENDED_BADLY


_MODEL_NOT_FOUND_PHRASES = (
    "model_not_found",
    "model_decommissioned",
    "decommissioned",
    "model not exist",
    "model_not_exist",
    "not found for api version",
    "unknown model",
    "invalid model name",
    "invalid model id",
    "invalid_model",
    "no endpoints found for",
    "no such model",
    "model is not found",
    "model not found",
    "is not a valid model",
    "not a valid model",
    "unsupported model",
    "model has been deprecated",
    "model was deprecated",
    "model is deprecated",
    "model is retired",
    "模型不存在",
    "找不到模型",
    "无效的模型",
    "無效的模型",
)

# A 400 is often about one field that can be left out, and names the model only in passing. There it has to say that the
# model itself is missing, or a conversation that could go on ends with the wrong reason.
_MODEL_ITSELF_MISSING = re.compile(r"\bmodels?\b[\s:=]*(?:[`'\"“‘]?[^\s`'\"”’]+[`'\"”’]?\s+)?(?:(?:is|was|could)\s+)?(?:not\s+(?:be\s+)?found|does\s+not\s+exist|doesn't\s+exist|not\s+exist)")
_BAD_KEY_PHRASES = ("api key not valid", "api_key_invalid", "invalid api key", "invalid_api_key", "incorrect api key")

_WRONG_URL_PHRASES = (
    "cannot post ",
    "cannot get ",
    "404 page not found",
    "404 not found",
    "page not found",
    "route not found",
    "endpoint not found",
    "no route matched",
    "invalid url",
    "unrecognized request url",
    "<!doctype html",
    "<html",
)


def classify_llm_http_error(
    status_code: int,
    body: str = "",
    *,
    content_type: str = "",
    model: str = "",
) -> Literal["model_not_found", "wrong_url", "ambiguous_404", "other"]:
    """Distinguish a removed/missing model (404/400/422) from a wrong endpoint URL (404)."""
    if status_code not in (400, 404, 422):
        return "other"

    raw = (body or "").strip()
    low = raw.lower()
    ctype = (content_type or "").split(";")[0].strip().lower()
    model_l = (model or "").strip().lower()

    parsed: dict[str, Any] | None = None
    err_code = ""
    err_type = ""
    err_msg = ""
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
                err_obj = obj.get("error")
                if isinstance(err_obj, dict):
                    err_code = str(err_obj.get("code") or "").strip().lower()
                    err_type = str(err_obj.get("type") or err_obj.get("status") or "").strip().lower()
                    err_msg = str(err_obj.get("message") or "").strip().lower()
                elif isinstance(err_obj, str):
                    err_msg = err_obj.strip().lower()
                else:
                    err_msg = str(obj.get("message") or obj.get("detail") or "").strip().lower()
        except Exception:
            parsed = None

    combined = " ".join(p for p in (err_code, err_type, err_msg, low) if p)

    is_html = ctype == "text/html" or "<html" in low or "<!doctype html" in low
    if status_code == 404 and is_html:
        return "wrong_url"
    if status_code == 404 and parsed is not None:
        if list(parsed.keys()) == ["detail"] and str(parsed.get("detail") or "").strip().lower() == "not found":
            return "wrong_url"
    if status_code == 404 and any(p in combined for p in _WRONG_URL_PHRASES):
        if "model_not_found" not in combined and "does not exist" not in combined:
            return "wrong_url"

    if any(p in combined for p in _MODEL_NOT_FOUND_PHRASES):
        return "model_not_found"
    if status_code != 404:
        own_name = bool(model_l) and re.search(re.escape(model_l) + r"[`'\"]?\s+(?:(?:is|was)\s+)?(?:not\s+found|does\s+not\s+exist)", combined)
        return "model_not_found" if own_name or _MODEL_ITSELF_MISSING.search(combined) else "other"
    if "does not exist" in combined and ("model" in combined or (model_l and model_l in combined)):
        return "model_not_found"
    if ("not_found" in combined or "not found" in combined) and (
        "model" in combined or (model_l and model_l in combined)
    ):
        return "model_not_found"

    if ctype == "text/plain" and raw:
        return "wrong_url"
    return "ambiguous_404"


def _first_words(said: Any) -> str:
    """The explanation in an answer, wherever this service puts it."""
    if isinstance(said, list):
        return next(filter(None, map(_first_words, said)), "")
    if isinstance(said, dict):
        return next(filter(None, (_first_words(said.get(k)) for k in ("error", "message", "detail", "msg", "code", "type"))), "")
    return said.strip() if isinstance(said, str) else ""


def _service_says(body: str) -> str:
    """The service's own explanation, for errors that nothing else is known about."""
    raw = (body or "").strip()
    try:
        text = _first_words(json.loads(raw)) or raw
    except ValueError:
        # Google's package puts a Python dict behind the number, not JSON
        found = re.search(r"""['"]message['"]\s*:\s*(['"])(.+?)(?<!\\)\1""", raw)
        text = re.sub(r"\\(['\"\\])", r"\1", found.group(2)) if found else "" if raw.startswith("<") else raw
    text = " ".join(sanitize_error_message(text, strip_urls=True).split())
    return f"：{text[:140]}{'…' if len(text) > 140 else ''}" if text else ""


def format_llm_http_error(
    status_code: int,
    body: str = "",
    *,
    content_type: str = "",
    model: str = "",
) -> str:
    """Format an LLM HTTP error into plain Traditional Chinese per C-20 #3."""
    if refused_for_content(body):
        return tr("因內容限制，模型沒有回答")
    kind = classify_llm_http_error(status_code, body, content_type=content_type, model=model)
    m = (model or "").strip()
    if kind == "model_not_found":
        if m:
            return tr("對話模型 {m} 可能已停用，請前往「設定 → 對話模型」重新選擇", m=m)
        return tr("對話模型可能已停用，請前往「設定 → 對話模型」重新選擇")
    if kind == "wrong_url":
        return tr("找不到對話模型的網址（404），請確認「設定 → 對話模型」中的網址是否正確")
    if kind == "ambiguous_404":
        if m:
            return tr("找不到對話模型 {m}（404），模型可能已停用，或網址設定錯誤", m=m)
        return tr("找不到對話模型（404），模型可能已停用，或網址設定錯誤")
    if status_code in (502, 503, 504, 529):
        return tr("對話模型暫時無法使用（{status_code}）", status_code=status_code)
    if status_code in (401, 403) or any(p in body.lower() for p in _BAD_KEY_PHRASES):
        return tr("對話模型驗證失敗（{status_code}）", status_code=status_code) if status_code else tr("對話模型驗證失敗")
    if status_code == 402:
        return tr("對話模型的帳戶餘額不足（402）")
    if status_code == 429 and nothing_left(body):
        return tr("對話模型的額度已用完或方案已到期（429）{what}", what=_service_says(body))
    if status_code == 429:
        return tr("對話模型已達用量上限或請求過於頻繁（429）{what}", what=_service_says(body))
    if status_code in (400, 422):
        return tr("對話模型拒絕要求（{status_code}）{what}", status_code=status_code, what=_service_says(body))
    if status_code == 500:
        return tr("對話模型發生內部錯誤（500）")
    return tr("對話模型回應錯誤（{status_code}）{what}", status_code=status_code, what=_service_says(body)) if status_code else tr("對話模型回應錯誤{what}", what=_service_says(body))


def _resolve_model_profiles_path() -> Path:
    if MODEL_PROFILES_PATH is not None:
        return MODEL_PROFILES_PATH
    return _cfg_mod.DATA_DIR / "model_profiles.json"
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")
_LEADING_NON_ALNUM_RE = re.compile(r"^[^\w\u4e00-\u9fff]+", re.UNICODE)


def clean_model_display_name(raw: str, fallback: str = "Custom") -> str:
    """Strip leading decorative emoji from legacy labels (e.g. '🐋 DeepSeek' -> 'DeepSeek')."""
    txt = (raw or "").strip()
    if not txt:
        return fallback
    stripped = _LEADING_NON_ALNUM_RE.sub("", txt).strip()
    return (stripped or txt)[:24]


class ModelProfile(BaseModel):
    """Reusable AI Model Profile decoupled into LLM brain + ASR/TTS voice pipeline."""

    id: str
    name: str
    badge: str = "🤖"

    # Part 1: LLM Brain
    llm_provider: LlmProvider = "openai_compat"
    llm_preset: str = "deepseek"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_temperature: float = 0.75
    llm_max_tokens: int = 320
    llm_disable_thinking: bool = True
    llm_supports_temperature: bool | None = None
    llm_supports_disable_thinking: bool | None = None
    llm_thinking_level: ThinkingLevelPref = "auto_min"
    llm_context_turns: int = 12
    llm_enable_search: bool = True
    llm_search_mode: SearchMode | None = None
    billing_api_key: str = ""
    billing_team_id: str = ""
    billing_force_paid: bool = False

    # Part 1b: Meta Muse Bridge (used when llm_provider == "muse_bridge")
    muse_session_id: str = ""
    muse_wearable_hint: bool = True
    muse_max_spoken_sentences: int = 5

    # Part 2: ASR / TTS Voice Pipeline
    voice_pipeline: VoicePipeline = "shared_omlx"
    voice_base_url: str = ""
    voice_api_key: str = ""
    voice_tts_base_url: str = ""
    voice_tts_api_key: str = ""
    asr_model: str = ""
    tts_base_model: str = ""
    tts_design_model: str = ""
    tts_custom_voice_model: str = ""
    voice_tts_model: str = ""
    voice_tts_voice: str = ""
    gemini_live_model: str = ""
    gemini_voice_name: str = "Zephyr"

    def resolved_engine_mode(self) -> EngineMode:
        if self.llm_provider == "omlx":
            return "omlx"
        if self.llm_provider == "gemini":
            return "gemini_live" if self.voice_pipeline == "gemini_live" else "hybrid"
        if self.llm_provider == "anthropic":
            return "anthropic"
        if self.llm_provider == "muse_bridge":
            return "muse_bridge"
        return "openai_compat"

    def resolved_search_mode(self) -> SearchMode:
        """Resolve effective search mode (`off` | `native` | `searxng`) with legacy boolean migration."""
        has_native = supports_native_search(self.llm_provider, self.llm_base_url, self.llm_preset)
        if self.llm_search_mode is not None:
            if self.llm_search_mode == "native" and not has_native:
                return "searxng"
            return self.llm_search_mode
        if not self.llm_enable_search:
            return "off"
        if has_native:
            return "native"
        if self.llm_provider == "omlx" or self.llm_preset in LOCAL_LLM_PRESETS:
            return "searxng"
        return "off"


class ModelProfileCreate(BaseModel):
    id: str | None = None
    name: str
    badge: str = "🔌"
    llm_provider: LlmProvider = "openai_compat"
    llm_preset: str = "deepseek"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_temperature: float = Field(default=0.75, ge=0.0, le=2.0)
    llm_max_tokens: int = Field(default=320, ge=32, le=2048)
    llm_disable_thinking: bool = True
    llm_supports_temperature: bool | None = None
    llm_supports_disable_thinking: bool | None = None
    llm_thinking_level: ThinkingLevelPref = "auto_min"
    llm_context_turns: int = Field(default=12, ge=4, le=30)
    llm_enable_search: bool = True
    llm_search_mode: SearchMode | None = None
    billing_api_key: str = ""
    billing_team_id: str = ""
    billing_force_paid: bool = False
    muse_session_id: str = ""
    muse_wearable_hint: bool = True
    muse_max_spoken_sentences: int = Field(default=5, ge=0, le=20)
    voice_pipeline: VoicePipeline = "shared_omlx"
    voice_base_url: str = ""
    voice_api_key: str = ""
    voice_tts_base_url: str = ""
    voice_tts_api_key: str = ""
    asr_model: str = ""
    tts_base_model: str = ""
    tts_design_model: str = ""
    tts_custom_voice_model: str = ""
    voice_tts_model: str = ""
    voice_tts_voice: str = ""
    gemini_live_model: str = ""
    gemini_voice_name: str = "Zephyr"


class ModelProfileUpdate(BaseModel):
    name: str | None = None
    badge: str | None = None
    llm_provider: LlmProvider | None = None
    llm_preset: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    llm_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    llm_max_tokens: float | int | None = Field(default=None, ge=32, le=2048)
    llm_disable_thinking: bool | None = None
    llm_supports_temperature: bool | None = None
    llm_supports_disable_thinking: bool | None = None
    llm_thinking_level: ThinkingLevelPref | None = None
    llm_context_turns: float | int | None = Field(default=None, ge=4, le=30)
    llm_enable_search: bool | None = None
    llm_search_mode: SearchMode | None = None
    billing_api_key: str | None = None
    billing_team_id: str | None = None
    billing_force_paid: bool | None = None
    muse_session_id: str | None = None
    muse_wearable_hint: bool | None = None
    muse_max_spoken_sentences: float | int | None = Field(default=None, ge=0, le=20)
    voice_pipeline: VoicePipeline | None = None
    voice_base_url: str | None = None
    voice_api_key: str | None = None
    voice_tts_base_url: str | None = None
    voice_tts_api_key: str | None = None
    asr_model: str | None = None
    tts_base_model: str | None = None
    tts_design_model: str | None = None
    tts_custom_voice_model: str | None = None
    voice_tts_model: str | None = None
    voice_tts_voice: str | None = None
    gemini_live_model: str | None = None
    gemini_voice_name: str | None = None


def _default_builtin_models(settings: GatewaySettings) -> dict[str, ModelProfile]:
    return {
        "qwen": ModelProfile(
            id="qwen",
            name="Qwen",
            badge="🍎",
            llm_provider="omlx",
            llm_preset="custom",
            llm_base_url="",
            llm_api_key="",
            llm_model=settings.omlx_llm_model,
            llm_temperature=settings.omlx_temperature,
            llm_max_tokens=settings.omlx_max_tokens,
            llm_disable_thinking=settings.omlx_disable_thinking,
            llm_enable_search=True,
            voice_pipeline="shared_omlx",
        ),
        "gemini": ModelProfile(
            id="gemini",
            name="Gemini",
            badge="✨",
            llm_provider="gemini",
            llm_preset="custom",
            llm_base_url="",
            llm_api_key=settings.gemini_api_key,
            llm_model=settings.gemini_text_model,
            llm_temperature=0.75,
            llm_max_tokens=512,
            llm_disable_thinking=True,
            llm_enable_search=settings.gemini_enable_search,
            voice_pipeline="shared_omlx",
            gemini_live_model=settings.gemini_live_model,
            gemini_voice_name=settings.gemini_voice_name or "Zephyr",
        ),
    }


class ModelProfileManager(InFile):
    """Manages reusable Model Profiles (LLM + ASR/TTS) in `data/model_profiles.json`."""

    _kept_in_file = ("_models",)

    def __init__(self, settings: GatewaySettings, profile_mgr: ProfileManager | None = None) -> None:
        self._models: dict[str, ModelProfile] = _default_builtin_models(settings)
        self._load_and_migrate(settings, profile_mgr)
        self._as_in_file()

    def _load_and_migrate(self, settings: GatewaySettings, profile_mgr: ProfileManager | None) -> None:
        defaults = _default_builtin_models(settings)
        changed = False
        store_path = _resolve_model_profiles_path()
        existed = is_there(store_path)

        corrupt_loaded = False
        if existed:
            from .c20_migration import migrate_model_profiles_c20

            migrate_model_profiles_c20(store_path, settings)
            raw, was_corrupt = load_json_safe(store_path, kind=dict)
            if was_corrupt:
                corrupt_loaded = True
                self._models = defaults
            else:
                try:
                    items = raw.get("model_profiles") or {}
                    if not isinstance(items, dict):
                        items = {}
                    loaded: dict[str, ModelProfile] = {}
                    for mid, mdef in defaults.items():
                        if mid in items and isinstance(items[mid], dict):
                            loaded[mid] = ModelProfile(**{**mdef.model_dump(), **items[mid], "id": mid})
                        else:
                            loaded[mid] = mdef
                            changed = True
                    for mid, mdata in items.items():
                        if mid not in loaded and isinstance(mdata, dict):
                            loaded[mid] = ModelProfile(**{**mdata, "id": mid})
                    self._models = loaded
                except Exception as exc:
                    backup_corrupt_file(store_path, exc)
                    corrupt_loaded = True
                    self._models = defaults
        else:
            # First-time lossless migration from legacy runtime_config + profiles.json
            self._models = defaults
            changed = True
            if profile_mgr is not None:
                gemini_char = profile_mgr.get("gemini") or profile_mgr.get("hajimi")
                if gemini_char is not None:
                    self._models["gemini"] = self._models["gemini"].model_copy(
                        update={
                            "voice_pipeline": "gemini_live" if gemini_char.engine == "gemini_live" else "shared_omlx",
                            "gemini_voice_name": gemini_char.gemini_voice_name or settings.gemini_voice_name or "Zephyr",
                        }
                    )

        # Bind any unlinked characters and migrate legacy per-character openai_compat credentials
        if profile_mgr is not None and not corrupt_loaded:
            for prof in list(profile_mgr._profiles.values()):
                target_mp_id = (prof.model_profile_id or "").strip()
                if target_mp_id and target_mp_id in self._models:
                    continue

                if prof.engine == "openai_compat" or (prof.id not in ("qianwen", "gemini", "hajimi") and (prof.openai_base_url or prof.openai_api_key)):
                    preset_key = (prof.openai_preset or "deepseek").strip().lower()
                    preset_info = OPENAI_COMPAT_PRESETS.get(preset_key, OPENAI_COMPAT_PRESETS["custom"])
                    raw_label = prof.openai_label or str(preset_info.get("label") or preset_key)
                    clean_name = clean_model_display_name(raw_label, fallback=preset_key.title() or "OpenAI")
                    if preset_key == "deepseek" and not prof.openai_label:
                        clean_name = "DeepSeek"
                    elif preset_key == "openai" and not prof.openai_label:
                        clean_name = "OpenAI"
                    elif preset_key == "openrouter" and not prof.openai_label:
                        clean_name = "OpenRouter"
                    badge_map = {"deepseek": "🐋", "openai": "🟢", "openrouter": "🔀", "custom": "🔌"}
                    badge = badge_map.get(preset_key, "🔌")
                    # Reuse an identical existing model profile if already created for the same URL+model+key
                    existing_match = next(
                        (
                            m
                            for m in self._models.values()
                            if m.llm_provider == "openai_compat"
                            and m.llm_base_url.rstrip("/") == (prof.openai_base_url or str(preset_info.get("base_url") or "")).rstrip("/")
                            and m.llm_model == (prof.openai_model or str(preset_info.get("default_model") or ""))
                            and m.llm_api_key == (prof.openai_api_key or "")
                        ),
                        None,
                    )
                    if existing_match is not None:
                        target_mp_id = existing_match.id
                    else:
                        new_id = self._generate_unique_id(preset_key if preset_key != "custom" else prof.id, clean_name)
                        self._models[new_id] = ModelProfile(
                            id=new_id,
                            name=clean_name,
                            badge=badge,
                            llm_provider="openai_compat",
                            llm_preset=preset_key if preset_key in OPENAI_COMPAT_PRESETS else "custom",
                            llm_base_url=(prof.openai_base_url or str(preset_info.get("base_url") or "")).strip(),
                            llm_api_key=(prof.openai_api_key or "").strip(),
                            llm_model=(prof.openai_model or str(preset_info.get("default_model") or "")).strip(),
                            llm_temperature=prof.openai_temperature,
                            llm_max_tokens=prof.openai_max_tokens,
                            voice_pipeline="shared_omlx",
                        )
                        target_mp_id = new_id
                        changed = True
                elif prof.engine in ("hybrid", "gemini_live") or prof.id in ("gemini", "hajimi"):
                    target_mp_id = "gemini"
                else:
                    target_mp_id = "qwen"

                profile_mgr._profiles[prof.id] = prof.model_copy(
                    update={"model_profile_id": target_mp_id}
                )
                profile_mgr._save()

            # E-12: Re-derive engine & enabled_engines from each character's bound ModelProfile on startup
            for mid in list(self._models.keys()):
                self.sync_bound_characters(profile_mgr, mid)

        for mid, m in self._models.items():
            if settled := self._own_keys_of_omlx(m, settings):
                self._models[mid] = m.model_copy(update=settled)
                changed = True

        if not corrupt_loaded and (changed or not existed):
            self._save()

    @staticmethod
    def _own_keys_of_omlx(m: ModelProfile, settings: GatewaySettings) -> dict[str, str]:
        """An oMLX without an address is the shared one, and that one has its own key (C-69). Before, there could be another
        key here, and it went along when the shared one moved to another computer. It stays with the one it was used with."""
        shared, address, updates = settings.omlx_api_key.strip(), settings.omlx_base_url.strip(), {}
        for is_omlx, url, key in ((m.llm_provider == "omlx", "llm_base_url", "llm_api_key"), (m.voice_pipeline == "custom_omlx", "voice_base_url", "voice_api_key")):
            own = getattr(m, key).strip()
            if is_omlx and own and not getattr(m, url).strip():
                updates |= {url: address} if address and own not in (shared, "not-needed") else {key: ""}
        return updates

    def _file(self) -> Path:
        return _resolve_model_profiles_path()

    def _save(self) -> None:
        from .c20_migration import C20_SCHEMA_VERSION

        payload = {
            "schema_version": C20_SCHEMA_VERSION,
            "model_profiles": {mid: m.model_dump() for mid, m in self._models.items()},
        }
        self._write_or_undo(payload)

    def _generate_unique_id(self, requested_id: str | None, name: str) -> str:
        raw = (requested_id or "").strip().lower()
        if not raw:
            ascii_name = _SLUG_SAFE_RE.sub("_", name.strip().lower()).strip("_")
            base = ascii_name if len(ascii_name) >= 2 else "model"
        else:
            base = _SLUG_SAFE_RE.sub("_", raw).strip("_") or "model"
        base = base[:24]
        cand = base
        idx = 2
        while cand in self._models or cand in ("all", "default", "shared", "auto", "none"):  # these mean something in the settings
            cand = f"{base}_{idx}"
            idx += 1
        return cand

    def get(self, model_profile_id: str | None) -> ModelProfile | None:
        if not model_profile_id:
            return None
        return self._models.get(model_profile_id)

    def resolve_for_character(self, profile: CharacterProfile | None) -> ModelProfile:
        """Resolve the ModelProfile bound to a character, with safe fallback by engine."""
        if profile is not None:
            bound = self.get(profile.model_profile_id)
            if bound is not None:
                return bound
            if profile.engine in ("hybrid", "gemini_live") and "gemini" in self._models:
                return self._models["gemini"]
            if profile.engine == "muse_bridge":
                first_muse = next((m for m in self._models.values() if m.llm_provider == "muse_bridge"), None)
                if first_muse is not None:
                    return first_muse
            if profile.engine == "openai_compat":
                first_oai = next((m for m in self._models.values() if m.llm_provider == "openai_compat"), None)
                if first_oai is not None:
                    return first_oai
        return self._models.get("qwen") or next(iter(self._models.values()))

    def resolve_engine_mode(self, profile: CharacterProfile | None) -> EngineMode:
        if profile is not None and profile.model_profile_id:
            mp = self.get(profile.model_profile_id)
            if mp is not None:
                return mp.resolved_engine_mode()
        if profile is not None:
            return profile.engine
        return "omlx"

    def public_dict(self, mp: ModelProfile, settings: GatewaySettings | None = None) -> dict[str, Any]:
        data = mp.model_dump()
        eff_llm_key = (mp.llm_api_key or "").strip() or (
            (settings.gemini_api_key or "").strip() if (settings and mp.llm_provider == "gemini") else ""
        )
        data["llm_api_key_set"] = bool(eff_llm_key)
        # Another Gemini model without a key of its own uses the one of the built-in Gemini
        data["llm_api_key_borrowed"] = bool(eff_llm_key) and not (mp.llm_api_key or "").strip() and mp.id != "gemini"
        data["llm_api_key_lent"] = settings is not None and self._lends_gemini_key(settings) is self._models.get(mp.id)
        data["llm_api_key"] = "***" if eff_llm_key else ""
        has_voice_key = bool((mp.voice_api_key or "").strip())
        data["voice_api_key_set"] = has_voice_key
        data["voice_api_key"] = "***" if has_voice_key else ""
        has_voice_tts_key = bool((mp.voice_tts_api_key or "").strip())
        data["voice_tts_api_key_set"] = has_voice_tts_key
        data["voice_tts_api_key"] = "***" if has_voice_tts_key else ""
        has_billing_key = bool((mp.billing_api_key or "").strip())
        data["billing_api_key_set"] = has_billing_key
        data["billing_api_key"] = "***" if has_billing_key else ""
        data["builtin"] = mp.id in BUILTIN_MODEL_PROFILE_IDS
        data["engine_mode"] = mp.resolved_engine_mode()
        data["resolved_search_mode"] = mp.resolved_search_mode()
        data["supports_native_search"] = supports_native_search(mp.llm_provider, mp.llm_base_url, mp.llm_preset)
        data["is_local_endpoint"] = (
            mp.llm_provider == "omlx"
            or mp.llm_preset in LOCAL_LLM_PRESETS
            or is_local_endpoint(mp.llm_base_url)
        )
        eff_voice_prov = (
            (settings.shared_voice_provider if settings is not None else "omlx")
            if mp.voice_pipeline == "shared_omlx"
            else ("omlx" if mp.voice_pipeline == "custom_omlx" else mp.voice_pipeline)
        )
        data["effective_voice_provider"] = eff_voice_prov
        return data

    def list_public(self, settings: GatewaySettings | None = None) -> list[dict[str, Any]]:
        return [self.public_dict(m, settings=settings) for m in self._models.values()]

    def create(self, req: ModelProfileCreate) -> ModelProfile:
        name = (req.name or "").strip()[:24]
        if not name:
            raise ValueError(tr("請輸入模型名稱"))
        preset_key = (req.llm_preset or "deepseek").strip().lower()
        preset_info = OPENAI_COMPAT_PRESETS.get(preset_key, OPENAI_COMPAT_PRESETS["custom"])
        mid = self._generate_unique_id(req.id, name)

        base_url = (req.llm_base_url or "").strip()
        model = (req.llm_model or "").strip()
        api_key = (req.llm_api_key or "").strip()
        if req.llm_provider == "openai_compat":
            base_url = base_url or beside(str(preset_info.get("base_url") or ""))
        elif req.llm_provider == "anthropic":
            base_url = base_url or "https://api.anthropic.com"
        elif req.llm_provider == "muse_bridge":
            base_url = ""
            model = model or "meta-muse"

        # oMLX without a name uses the shared one from the settings
        if req.llm_provider not in ("muse_bridge", "omlx") and api_key and api_key != "not-needed" and not model:
            raise ValueError(tr("請先選擇模型"))
        api_key = self._key_to_keep(req.llm_provider, base_url, api_key)

        voice_pipe = req.voice_pipeline
        if voice_pipe == "gemini_live" and req.llm_provider != "gemini":
            voice_pipe = "shared_omlx"
        hearing, speaking = self._voice_origins(voice_pipe, req.voice_base_url or "", req.voice_tts_base_url or "")

        badge = (req.badge or "").strip()[:4]
        if not badge:
            badge = {"omlx": "🍎", "gemini": "✨", "anthropic": "🟠", "muse_bridge": "🌌"}.get(req.llm_provider, "🔌")

        has_native = supports_native_search(req.llm_provider, base_url, preset_key)
        if req.llm_provider == "muse_bridge":
            eff_search_mode = "off"
            eff_enable_search = False
        elif req.llm_search_mode is not None:
            eff_search_mode: SearchMode = "searxng" if (req.llm_search_mode == "native" and not has_native) else req.llm_search_mode
            eff_enable_search = eff_search_mode != "off"
        else:
            eff_enable_search = bool(req.llm_enable_search)
            if not eff_enable_search:
                eff_search_mode = "off"
            elif has_native:
                eff_search_mode = "native"
            elif req.llm_provider == "omlx" or preset_key == "zhipu" or preset_key in LOCAL_LLM_PRESETS:
                eff_search_mode = "searxng"
            else:
                eff_search_mode = "off"

        mp = ModelProfile(
            id=mid,
            name=name,
            badge=badge,
            llm_provider=req.llm_provider,
            llm_preset=preset_key if preset_key in OPENAI_COMPAT_PRESETS else "custom",
            llm_base_url=base_url,
            llm_api_key=api_key,
            llm_model=model,
            llm_temperature=req.llm_temperature,
            llm_max_tokens=req.llm_max_tokens,
            llm_disable_thinking=req.llm_disable_thinking,
            llm_supports_temperature=req.llm_supports_temperature,
            llm_supports_disable_thinking=req.llm_supports_disable_thinking,
            llm_thinking_level=req.llm_thinking_level,
            llm_context_turns=max(4, min(30, int(req.llm_context_turns))),
            llm_enable_search=eff_enable_search,
            llm_search_mode=eff_search_mode,
            billing_api_key=(req.billing_api_key or "").strip(),
            billing_team_id=(req.billing_team_id or "").strip(),
            billing_force_paid=bool(req.billing_force_paid),
            muse_session_id=(req.muse_session_id or "").strip()[:120],
            muse_wearable_hint=bool(req.muse_wearable_hint),
            muse_max_spoken_sentences=max(0, min(20, int(req.muse_max_spoken_sentences))),
            voice_pipeline=voice_pipe,
            voice_base_url=(req.voice_base_url or "").strip(),
            voice_api_key=(req.voice_api_key or "").strip() if hearing else "",
            voice_tts_base_url=(req.voice_tts_base_url or "").strip(),
            voice_tts_api_key=(req.voice_tts_api_key or "").strip() if speaking else "",
            asr_model=(req.asr_model or "").strip(),
            tts_base_model=(req.tts_base_model or "").strip(),
            tts_design_model=(req.tts_design_model or "").strip(),
            tts_custom_voice_model=(req.tts_custom_voice_model or "").strip(),
            voice_tts_model=(req.voice_tts_model or "").strip(),
            voice_tts_voice=(req.voice_tts_voice or "").strip(),
            gemini_live_model=(req.gemini_live_model or "").strip(),
            gemini_voice_name=(req.gemini_voice_name or "Zephyr").strip(),
        )
        self._models[mid] = mp
        self._save()
        return mp

    @staticmethod
    def _url_origin_key(raw_url: str) -> str:
        s = (raw_url or "").strip()
        if not s:
            return ""
        if not s.startswith(("http://", "https://")):
            s = f"{'http' if is_local_endpoint(s) else 'https'}://{s}"
        p = urlparse(s)
        scheme = (p.scheme or "https").lower()
        host = (p.hostname or "").lower()
        port = p.port or (443 if scheme == "https" else 80)
        return f"{scheme}://{host}:{port}" if host else ""

    @classmethod
    def _llm_key_home(cls, provider: str, base_url: str) -> str:
        """Return who receives the LLM key: the server in the URL, or the usual one when there is no URL. An oMLX without a
        URL is the shared one, which has its own key."""
        if provider in ("gemini", "muse_bridge"):
            return provider  # these ignore the URL
        if provider == "anthropic":  # there an address without http:// is asked with https, also at home
            base_url = (base_url or "").strip() or "api.anthropic.com"
            base_url = base_url if base_url.startswith(("http://", "https://")) else f"https://{base_url}"
        return cls._url_origin_key(base_url)

    def _lends_gemini_key(self, settings: GatewaySettings) -> ModelProfile | None:
        """The first Gemini model that has a key, when that one is used instead of the shared key. The shared one is that of the
        built-in model: when it has moved to another service, nobody can see or change the shared key any more. The key goes to
        Google, so a model that has another address does not lend it."""
        built_in = self._models.get("gemini")
        if settings.gemini_api_key.strip() and built_in is not None and built_in.llm_provider == "gemini":
            return None
        places = ("", self._url_origin_key("https://generativelanguage.googleapis.com"))
        return next((m for m in self._models.values() if m.llm_provider == "gemini" and m.llm_api_key.strip() and self._url_origin_key(m.llm_base_url) in places), None)

    def gemini_key(self, settings: GatewaySettings) -> str:
        """The key for what belongs to no model, such as searching the memories."""
        lender = self._lends_gemini_key(settings)
        return lender.llm_api_key.strip() if lender is not None else settings.gemini_api_key.strip()

    @classmethod
    def _key_to_keep(cls, provider: str, base_url: str, entered_key: str) -> str:
        """A key that is kept without an address would go to whichever one is entered next (C-66). "not-needed" is not kept
        then either: an oMLX without an address is the shared one, and that one may need its own key (C-71)."""
        if cls._llm_key_home(provider, base_url):
            return entered_key
        if entered_key and entered_key != "not-needed":
            raise ValueError(tr("請先輸入網址"))
        return ""

    @classmethod
    def _voice_origins(cls, pipeline: str, asr_url: str, tts_url: str) -> tuple[str, str]:
        """Return the servers that receive the ASR and TTS keys. For `openai_audio` an empty URL still means a real
        server (the official OpenAI API). For `custom_omlx` it means the shared oMLX, which has its own key. An empty TTS
        URL means the ASR server. The shared service and Gemini Live get none of them."""
        if pipeline in ("shared_omlx", "gemini_live"):
            return "", ""
        asr = cls._url_origin_key(asr_url or ("https://api.openai.com" if pipeline == "openai_audio" else ""))
        return asr, cls._url_origin_key(tts_url) or asr

    def update(self, model_profile_id: str, patch: ModelProfileUpdate) -> ModelProfile:
        if model_profile_id not in self._models:
            raise KeyError(f"Unknown model profile: {model_profile_id}")
        cur = self._models[model_profile_id]
        updates = patch.model_dump(exclude_none=True)
        # Allow callers to explicitly reset tri-state capability overrides back to None ("auto")
        for nullable_cap in ("llm_supports_temperature", "llm_supports_disable_thinking"):
            if nullable_cap in patch.model_fields_set and getattr(patch, nullable_cap) is None:
                updates[nullable_cap] = None
        # A learned "unsupported" belongs to the model that rejected it, so go back to auto when the model or
        # endpoint changes. The web form resends the stored value, hence the comparison with `cur`.
        if any(k in updates and updates[k] != getattr(cur, k) for k in ("llm_provider", "llm_base_url", "llm_model")):
            for cap in ("llm_supports_temperature", "llm_supports_disable_thinking"):
                if getattr(cur, cap) is False and updates.get(cap, False) is False:
                    updates[cap] = None
        explicit_llm_key = "llm_api_key" in updates and updates["llm_api_key"] != "***"
        explicit_voice_key = "voice_api_key" in updates and updates["voice_api_key"] != "***"
        explicit_voice_tts_key = "voice_tts_api_key" in updates and updates["voice_tts_api_key"] != "***"
        if updates.get("llm_api_key") == "***":
            updates.pop("llm_api_key", None)
        if updates.get("voice_api_key") == "***":
            updates.pop("voice_api_key", None)
        if updates.get("voice_tts_api_key") == "***":
            updates.pop("voice_tts_api_key", None)
        elif "voice_tts_api_key" in updates:
            updates["voice_tts_api_key"] = str(updates["voice_tts_api_key"]).strip()
        if updates.get("billing_api_key") == "***":
            updates.pop("billing_api_key", None)
        elif "billing_api_key" in updates:
            updates["billing_api_key"] = str(updates["billing_api_key"]).strip()
        # R5: Never keep a stored secret key when the endpoint host/origin changes without supplying a new key.
        # The same goes for another provider: a DeepSeek key must not reach Google because the model became Gemini.
        new_provider = updates.get("llm_provider", cur.llm_provider)
        old_home = self._llm_key_home(cur.llm_provider, cur.llm_base_url)
        new_home = self._llm_key_home(new_provider, str(updates.get("llm_base_url", cur.llm_base_url)))
        if explicit_llm_key:
            updates["llm_api_key"] = self._key_to_keep(new_provider, str(updates.get("llm_base_url", cur.llm_base_url)), str(updates["llm_api_key"]).strip())
        elif old_home != new_home or (not new_home and new_provider != cur.llm_provider):
            updates["llm_api_key"] = ""
        if old_home and old_home != new_home and "billing_api_key" not in updates:  # for the balance of xAI, and of nobody else
            updates["billing_api_key"] = ""
            if updates.get("billing_team_id", cur.billing_team_id) == cur.billing_team_id:
                updates["billing_team_id"] = ""
        old_asr, old_tts = self._voice_origins(cur.voice_pipeline, cur.voice_base_url, cur.voice_tts_base_url)
        new_asr, new_tts = self._voice_origins(
            updates.get("voice_pipeline", cur.voice_pipeline),
            updates.get("voice_base_url", cur.voice_base_url),
            updates.get("voice_tts_base_url", cur.voice_tts_base_url),
        )
        if not new_asr if explicit_voice_key else old_asr != new_asr:
            updates["voice_api_key"] = ""
        if not new_tts if explicit_voice_tts_key else old_tts != new_tts:
            updates["voice_tts_api_key"] = ""
        for strip_field in ("voice_tts_base_url", "voice_tts_model", "voice_tts_voice"):
            if strip_field in updates:
                updates[strip_field] = str(updates[strip_field]).strip()
        if "billing_team_id" in updates:
            updates["billing_team_id"] = str(updates["billing_team_id"]).strip()
        if "name" in updates:
            clean_n = str(updates["name"]).strip()[:24]
            if not clean_n:
                raise ValueError(tr("請輸入模型名稱"))
            updates["name"] = clean_n
        if "llm_max_tokens" in updates:
            updates["llm_max_tokens"] = int(updates["llm_max_tokens"])
        if "llm_context_turns" in updates:
            updates["llm_context_turns"] = max(4, min(30, int(updates["llm_context_turns"])))
        if "muse_session_id" in updates:
            updates["muse_session_id"] = str(updates["muse_session_id"]).strip()[:120]
        if "muse_max_spoken_sentences" in updates:
            updates["muse_max_spoken_sentences"] = max(0, min(20, int(updates["muse_max_spoken_sentences"])))

        next_provider = updates.get("llm_provider", cur.llm_provider)
        next_base = updates.get("llm_base_url", cur.llm_base_url)
        next_preset = updates.get("llm_preset", cur.llm_preset)
        has_native = supports_native_search(next_provider, next_base, next_preset)
        if "llm_search_mode" in updates:
            sm = updates["llm_search_mode"]
            if sm == "native" and not has_native:
                sm = "searxng"
            updates["llm_search_mode"] = sm
            updates["llm_enable_search"] = sm != "off"
        elif "llm_enable_search" in updates:
            if not updates["llm_enable_search"]:
                updates["llm_search_mode"] = "off"
            else:
                prev_mode = cur.resolved_search_mode()
                if prev_mode != "off":
                    updates["llm_search_mode"] = "searxng" if (prev_mode == "native" and not has_native) else prev_mode
                else:
                    updates["llm_search_mode"] = "native" if has_native else "searxng"
        next_voice = updates.get("voice_pipeline", cur.voice_pipeline)
        if next_voice == "gemini_live" and next_provider != "gemini":
            updates["voice_pipeline"] = "shared_omlx"

        updated = cur.model_copy(update=updates)
        next_key = (updated.llm_api_key or "").strip()
        if (
            updated.llm_provider not in ("muse_bridge", "omlx")
            and next_key
            and next_key != "not-needed"
            and not (updated.llm_model or "").strip()
        ):
            raise ValueError(tr("請先選擇模型"))
        self._models[model_profile_id] = updated
        self._save()
        return updated

    def delete(self, model_profile_id: str, profile_mgr: ProfileManager | None = None) -> bool:
        if model_profile_id in BUILTIN_MODEL_PROFILE_IDS:
            raise ValueError(tr("無法刪除內建模型"))
        if model_profile_id not in self._models:
            raise KeyError(f"Unknown model profile: {model_profile_id}")
        if profile_mgr is not None:
            in_use = [p.name for p in profile_mgr._profiles.values() if p.model_profile_id == model_profile_id]
            if in_use:
                raise ValueError(tr("無法刪除使用中的模型（{names}），請先變更角色的模型", names=listed(in_use)))
        self._models.pop(model_profile_id, None)
        self._save()
        return True

    def sync_bound_characters(self, profile_mgr: ProfileManager, model_profile_id: str) -> list[str]:
        """Keep bound characters' derived `engine` synced whenever a ModelProfile changes."""
        mp = self.get(model_profile_id)
        if mp is None:
            return []
        derived_eng = mp.resolved_engine_mode()
        allowed_engs: list[EngineMode] = ["hybrid", "gemini_live"] if mp.llm_provider == "gemini" else [derived_eng]
        touched: list[str] = []
        for pid, prof in list(profile_mgr._profiles.items()):
            if prof.model_profile_id == model_profile_id:
                if prof.engine != derived_eng or prof.enabled_engines != allowed_engs:
                    profile_mgr._profiles[pid] = prof.model_copy(
                        update={"engine": derived_eng, "enabled_engines": allowed_engs}
                    )
                    touched.append(pid)
        if touched:
            profile_mgr._save()
        return touched

    def give_to_everybody(self, profile_mgr: ProfileManager, model_profile_id: str, settings: GatewaySettings) -> list[str]:
        """The model that was just set up goes to every character, as long as none of them has one that was ever chosen
        (C-72). A character begins with the first one in the list, whichever service somebody then sets up. When one of
        them already has a model, the others are waiting for their own, and stay as they are."""
        mp = self.get(model_profile_id)
        if mp is None or mp.llm_provider == "muse_bridge" or not has_model(mp, settings):
            return []
        if any(has_model(self.resolve_for_character(prof), settings) for prof in profile_mgr._profiles.values()):
            return []
        given = list(profile_mgr._profiles)
        for pid in given:
            profile_mgr._profiles[pid] = profile_mgr._profiles[pid].model_copy(update={"model_profile_id": mp.id})
        if given:
            profile_mgr._save()
            self.sync_bound_characters(profile_mgr, mp.id)
        return given


def _classify_omlx_model(model_id: str) -> str:
    low = (model_id or "").lower()
    if any(k in low for k in ("embed", "bge-", "e5-", "rerank")):
        return "embedding"
    if any(k in low for k in ("asr", "whisper", "stt", "transcri")):
        return "asr"
    if any(k in low for k in ("tts", "snac", "kokoro", "cosyvoice", "f5-", "chatterbox", "speech")):
        return "tts"
    return "llm"


def _classify_openai_compat_model(model_id: str) -> str:
    low = (model_id or "").lower()
    if any(k in low for k in ("embed", "bge", "text-embedding", "nomic", "mxbai", "snowflake-arctic")):
        return "embedding"
    if any(k in low for k in ("whisper", "transcri", "stt", "asr", "parakeet", "sensevoice")):
        return "asr"
    if any(k in low for k in ("tts", "speech", "kokoro", "audio-preview", "edge-tts", "piper", "cosyvoice", "f5-")) and "chat" not in low:
        return "tts"
    if any(k in low for k in ("dall-e", "imagen", "grok-2-image", "grok-imagine", "video", "moderation", "sora")):
        return "other"
    return "llm"


def _parse_model_created_ts(item: dict[str, Any]) -> float | None:
    """Parse Unix timestamp (`created`) or RFC 3339 date (`created_at`) when provided by the service."""
    raw = item.get("created")
    if raw is not None and not isinstance(raw, bool):
        if isinstance(raw, (int, float)):
            return float(raw) if raw > 0 else None
        if isinstance(raw, str) and raw.strip():
            s = raw.strip()
            try:
                val = float(s)
                return val if val > 0 else None
            except ValueError:
                try:
                    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass
    raw_at = item.get("created_at")
    if isinstance(raw_at, str) and raw_at.strip():
        try:
            return datetime.fromisoformat(raw_at.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return None


def _apply_created_order(items: list[dict[str, Any]]) -> None:
    """Sort newest-first when the service provides creation timestamps; otherwise preserve service order."""
    if any(it.get("_created") is not None for it in items):
        items.sort(
            key=lambda it: (
                0 if it.get("_created") is not None else 1,
                -(it["_created"]) if it.get("_created") is not None else 0.0,
                it.get("_ord", 0),
            )
        )
    for idx, it in enumerate(items):
        it["_ord"] = idx
        it.pop("_created", None)


def _sort_discovered_models(items: list[dict[str, Any]], category: str = "llm") -> list[dict[str, Any]]:
    """Prioritize models matching the requested `category` while keeping all others accessible below."""
    cat = (category or "llm").strip().lower()
    if cat == "all":
        for it in items:
            it.pop("_ord", None)
        return items

    def _rank(item: dict[str, Any]) -> tuple[int, int]:
        ic = item.get("category", "llm")
        if ic == cat:
            return (0, item.get("_ord", 0))
        if ic == "llm":
            return (1, item.get("_ord", 0))
        return (2, item.get("_ord", 0))

    ordered = sorted(items, key=_rank)
    for it in ordered:
        it.pop("_ord", None)
    return ordered


async def discover_provider_models(
    *,
    provider: str,
    settings: GatewaySettings,
    base_url: str = "",
    api_key: str = "",
    preset: str = "",
    category: str = "llm",
    timeout: float = 12.0,
    raise_errors: bool = False,
) -> dict[str, Any]:
    """Fetch available models live from oMLX, Gemini, Anthropic, or OpenAI-compatible `/models` (zero token cost).

    With `raise_errors` a service that does not answer is an exception and not an answer with `error`."""
    from .engines.anthropic_engine import ANTHROPIC_API_VERSION, ANTHROPIC_DEFAULT_BASE_URL, normalize_anthropic_base_url
    from .engines.openai_compat_engine import normalize_openai_base_url

    prov = (provider or "openai_compat").strip().lower()
    cat = (category or "llm").strip().lower()
    t0 = time.perf_counter()

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=6.0)) as client:
            if prov == "omlx":
                stored_base = (settings.omlx_base_url or usual_omlx()).strip().rstrip("/")
                if not stored_base.startswith(("http://", "https://")):
                    stored_base = f"{'http' if is_local_endpoint(stored_base) else 'https'}://{stored_base}"
                if not stored_base.endswith("/v1"):
                    stored_base += "/v1"
                req_base_raw = (base_url or "").strip()
                eff_base = (req_base_raw or stored_base).rstrip("/")
                if not eff_base.startswith(("http://", "https://")):
                    eff_base = f"{'http' if is_local_endpoint(eff_base) else 'https'}://{eff_base}"
                if not eff_base.endswith("/v1"):
                    eff_base += "/v1"
                own_key = (api_key or "").strip() if req_base_raw else ""  # without an address it is the shared one, with its key (C-66)
                eff_key = own_key or omlx_key_for(settings, req_base_raw) or "not-needed"
                headers = {"Authorization": f"Bearer {eff_key}"}
                resp = await client.get(f"{eff_base}/models", headers=headers)
                if resp.status_code in (401, 403):
                    return {"ok": False, "provider": prov, "error": tr("oMLX 驗證失敗（HTTP {status_code}）", status_code=resp.status_code), "models": []}
                resp.raise_for_status()
                raw_data = resp.json().get("data") or []
                items: list[dict[str, Any]] = []
                for idx, m in enumerate(raw_data):
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("id") or "").strip()
                    if not mid:
                        continue
                    items.append(
                        {
                            "id": mid,
                            "label": mid,
                            "category": _classify_omlx_model(mid),
                            "_ord": idx,
                            "_created": _parse_model_created_ts(m),
                        }
                    )
                _apply_created_order(items)
                sorted_items = _sort_discovered_models(items, category=cat)
                return {
                    "ok": True,
                    "provider": prov,
                    "category": cat,
                    "count": len(sorted_items),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "models": sorted_items,
                }

            if prov == "gemini":
                eff_key = (api_key or "").strip() or settings.gemini_api_key.strip()
                if not eff_key:
                    return {"ok": False, "provider": prov, "error": tr("請輸入 Gemini API Key"), "models": []}
                resp = await client.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    params={"pageSize": 100},
                    headers={"x-goog-api-key": eff_key},
                )
                if resp.status_code in (400, 401, 403):
                    return {"ok": False, "provider": prov, "error": tr("Gemini API Key 驗證失敗（HTTP {status_code}）", status_code=resp.status_code), "models": []}
                resp.raise_for_status()
                raw_models = resp.json().get("models") or []
                items = []
                for idx, m in enumerate(raw_models):
                    if not isinstance(m, dict):
                        continue
                    raw_name = str(m.get("name") or "").strip()
                    mid = raw_name.removeprefix("models/")
                    if not mid:
                        continue
                    low = mid.lower()
                    methods = {str(x) for x in (m.get("supportedGenerationMethods") or [])}
                    disp = str(m.get("displayName") or "").strip()
                    if "embed" in low or "embedContent" in methods:
                        mcat = "embedding"
                    elif "live" in low or "bidiGenerateContent" in methods:
                        mcat = "gemini_live"
                    elif any(
                        k in low
                        for k in (
                            "imagen",
                            "veo",
                            "aqa",
                            "tts",
                            "lyria",
                            "nano-banana",
                            "-image",
                            "image-generation",
                            "genie",
                            "omni",
                            "robotics",
                            "computer-use",
                            "deep-research",
                        )
                    ):
                        mcat = "other"
                    elif "gemini" in low or "generateContent" in methods:
                        mcat = "llm"
                    else:
                        mcat = "other"
                    items.append(
                        {
                            "id": mid,
                            "label": disp if (disp and disp.lower() != mid.lower()) else mid,
                            "category": mcat,
                            "_ord": idx,
                            "_created": _parse_model_created_ts(m),
                        }
                    )
                # Google gives no dates and begins with its oldest models. The names carry the version, so they are sorted by name
                items.sort(key=lambda it: it["id"], reverse=True)
                items.sort(key=lambda it: 0 if it["id"].lower().startswith("gemini-") else 1)
                for idx, it in enumerate(items):
                    it["_ord"] = idx
                _apply_created_order(items)
                sorted_items = _sort_discovered_models(items, category=cat)
                return {
                    "ok": True,
                    "provider": prov,
                    "category": cat,
                    "count": len(sorted_items),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "models": sorted_items,
                }

            if prov == "anthropic":
                eff_key = (api_key or "").strip()
                if not eff_key:
                    return {"ok": False, "provider": prov, "error": tr("請輸入 Anthropic API Key"), "models": []}
                eff_base = normalize_anthropic_base_url((base_url or "").strip() or ANTHROPIC_DEFAULT_BASE_URL)
                headers = {
                    "x-api-key": eff_key,
                    "anthropic-version": ANTHROPIC_API_VERSION,
                }
                resp = await client.get(f"{eff_base}/v1/models", headers=headers, params={"limit": 100})
                if resp.status_code in (401, 403):
                    return {"ok": False, "provider": prov, "error": tr("Anthropic API Key 驗證失敗（HTTP {status_code}）", status_code=resp.status_code), "models": []}
                resp.raise_for_status()
                raw_data = resp.json().get("data") or []
                items = []
                for idx, m in enumerate(raw_data):
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("id") or "").strip()
                    if not mid:
                        continue
                    disp = str(m.get("display_name") or "").strip()
                    items.append(
                        {
                            "id": mid,
                            "label": disp if (disp and disp.lower() != mid.lower()) else mid,
                            "category": "llm",
                            "_ord": idx,
                            "_created": _parse_model_created_ts(m),
                        }
                    )
                _apply_created_order(items)
                sorted_items = _sort_discovered_models(items, category=cat)
                return {
                    "ok": True,
                    "provider": prov,
                    "category": cat,
                    "count": len(sorted_items),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "models": sorted_items,
                }

            # Generic OpenAI-compatible (DeepSeek / xAI Grok / OpenAI / OpenRouter / Custom)
            preset_info = OPENAI_COMPAT_PRESETS.get((preset or "").strip().lower(), {})
            eff_base = normalize_openai_base_url((base_url or "").strip() or beside(str(preset_info.get("base_url") or "")))
            if not eff_base:
                return {"ok": False, "provider": prov, "error": tr("請輸入 API Base URL"), "models": []}
            headers = {"Accept": "application/json"}
            if (api_key or "").strip() and (api_key or "").strip() != "not-needed":
                headers["Authorization"] = f"Bearer {api_key.strip()}"
            resp = await client.get(f"{eff_base}/models", headers=headers)
            if resp.status_code in (401, 403):
                return {"ok": False, "provider": prov, "error": tr("API Key 驗證失敗（HTTP {status_code}）", status_code=resp.status_code), "models": []}
            if resp.status_code == 404:
                return {"ok": False, "provider": prov, "error": tr("此服務未提供模型清單，請自行輸入模型名稱"), "models": [], "no_list": True}
            resp.raise_for_status()
            body = resp.json()
            raw_list = body.get("data") if isinstance(body, dict) else (body if isinstance(body, list) else [])
            items = []
            seen: set[str] = set()
            for idx, m in enumerate(raw_list or []):
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("id") or "").strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                disp = str(m.get("name") or "").strip()
                items.append(
                    {
                        "id": mid,
                        "label": disp if (disp and disp.lower() != mid.lower()) else mid,
                        "category": _classify_openai_compat_model(mid),
                        "_ord": idx,
                        "_created": _parse_model_created_ts(m),
                    }
                )
            _apply_created_order(items)
            sorted_items = _sort_discovered_models(items, category=cat)
            return {
                "ok": True,
                "provider": prov,
                "category": cat,
                "count": len(sorted_items),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "models": sorted_items,
            }
    except Exception as exc:
        if raise_errors:
            raise
        from .voice_service import explain_service_error

        return {
            "ok": False,
            "provider": prov,
            "category": cat,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "error": explain_service_error(exc),
            "models": [],
        }
