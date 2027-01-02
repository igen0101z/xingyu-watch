from __future__ import annotations

import asyncio
import logging
import math
import re
import struct
import time
from array import array
from typing import Any, Sequence

import httpx

from .config import GatewaySettings
from .host import usual_omlx
from .lang import tr
from .model_profiles import is_local_endpoint
from .storage import what_failed

try:
    import numpy as _np
except ImportError:  # pragma: no cover - pure-Python fallback
    _np = None

logger = logging.getLogger("watchbot.embeddings")


def normalize_vector(vec: Sequence[float]) -> list[float]:
    """Return an L2-normalized copy of `vec` (empty list if degenerate/zero)."""
    if not vec:
        return []
    if _np is not None:
        arr = _np.asarray(vec, dtype=_np.float32)
        if arr.ndim != 1 or arr.size == 0 or not _np.all(_np.isfinite(arr)):
            return []
        norm = float(_np.linalg.norm(arr))
        if norm <= 1e-12:
            return []
        return (arr / norm).tolist()

    vals = [float(x) for x in vec]
    if any(not math.isfinite(x) for x in vals):
        return []
    norm_sq = sum(x * x for x in vals)
    if norm_sq <= 1e-24:
        return []
    inv = 1.0 / math.sqrt(norm_sq)
    return [x * inv for x in vals]


def pack_embedding(vec: Sequence[float]) -> bytes:
    """L2-normalize and pack a vector as compact little-endian float32 bytes."""
    if not vec:
        return b""
    if _np is not None:
        arr = _np.asarray(vec, dtype=_np.float32)
        if arr.ndim != 1 or arr.size == 0 or not _np.all(_np.isfinite(arr)):
            return b""
        norm = float(_np.linalg.norm(arr))
        if norm <= 1e-12:
            return b""
        return _np.asarray(arr / norm, dtype="<f4").tobytes()

    normed = normalize_vector(vec)
    if not normed:
        return b""
    return struct.pack(f"<{len(normed)}f", *normed)


def unpack_embedding(blob: bytes | None) -> list[float]:
    """Unpack little-endian float32 bytes into a Python list of floats."""
    if not blob or len(blob) % 4 != 0:
        return []
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def embedding_dim(blob: bytes | None) -> int:
    if not blob or len(blob) % 4 != 0:
        return 0
    return len(blob) // 4


def cosine_similarity_blobs(blob_a: bytes | None, blob_b: bytes | None) -> float:
    """Compute cosine similarity between two pre-normalized float32 embedding blobs."""
    if not blob_a or not blob_b or len(blob_a) != len(blob_b) or len(blob_a) % 4 != 0:
        return 0.0
    if _np is not None:
        a = _np.frombuffer(blob_a, dtype="<f4")
        b = _np.frombuffer(blob_b, dtype="<f4")
        sim = float(_np.dot(a, b))
        return max(-1.0, min(1.0, sim)) if math.isfinite(sim) else 0.0

    arr_a = array("f")
    arr_b = array("f")
    arr_a.frombytes(blob_a)
    arr_b.frombytes(blob_b)
    sim = sum(x * y for x, y in zip(arr_a, arr_b))
    return max(-1.0, min(1.0, sim)) if math.isfinite(sim) else 0.0


def batch_cosine_similarities(query_blob: bytes, candidate_blobs: list[bytes]) -> list[float]:
    """Fast batch cosine similarity of one query blob against equal-dim candidate blobs."""
    if not query_blob or not candidate_blobs or len(query_blob) % 4 != 0:
        return [0.0] * len(candidate_blobs)
    q_len = len(query_blob)
    if _np is not None:
        q = _np.frombuffer(query_blob, dtype="<f4")
        valid_indices: list[int] = []
        rows: list[Any] = []
        for idx, b in enumerate(candidate_blobs):
            if b and len(b) == q_len:
                valid_indices.append(idx)
                rows.append(_np.frombuffer(b, dtype="<f4"))
        out = [0.0] * len(candidate_blobs)
        if rows:
            mat = _np.vstack(rows)
            sims = mat @ q
            for i, orig_idx in enumerate(valid_indices):
                val = float(sims[i])
                out[orig_idx] = max(-1.0, min(1.0, val)) if math.isfinite(val) else 0.0
        return out

    return [cosine_similarity_blobs(query_blob, b) for b in candidate_blobs]


def _in_order(data: list[Any]) -> list[list[float]]:
    """They are numbered, and can come in any order. With a number that is missing or comes twice, a text would get the meaning
    of another one. Without numbers, or when all of them are 0, they are in the order of the texts."""
    found = [item for item in data if isinstance(item, dict) and isinstance(item.get("embedding"), list)]
    numbers = [int(item.get("index", 0)) for item in found]
    if any(numbers) and sorted(numbers) != list(range(len(found))):
        raise RuntimeError(tr("語意比對服務傳回的結果數量錯誤"))
    return [item["embedding"] for _, item in sorted(zip(numbers, found), key=lambda pair: pair[0])]


class EmbeddingClient:
    """Async embedding client supporting Mac oMLX, standard OpenAI-compatible `/v1/embeddings` (e.g. Ollama), and Gemini API."""

    @staticmethod
    def _normalize_openai_embeddings_base_url(raw_url: str) -> str:
        url = (raw_url or "").strip().rstrip("/")
        if not url:
            return ""
        if not url.startswith(("http://", "https://")):
            url = f"{'http' if is_local_endpoint(url) else 'https'}://{url}"
        if url.endswith("/embeddings"):
            url = url[: -len("/embeddings")].rstrip("/")
        if not re.search(r"/v\d+(?:beta|alpha)?(?:/.*)?$", url) and not url.endswith("/openai"):
            url = f"{url}/v1"
        return url

    def __init__(self, get_settings, gemini_key=lambda s: (s.gemini_api_key or "").strip()) -> None:
        self._get_settings = get_settings
        self._gemini_key = gemini_key
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(12.0, connect=4.0),
                limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
            )
            self._http_loop = loop
        return self._http_client

    def active_model_key(self, settings: GatewaySettings | None = None) -> str:
        """Canonical `provider:model` identifier stored alongside each memory embedding."""
        s = settings or self._get_settings()
        prov = (s.memory_embedding_provider or "none").strip().lower()
        if prov == "none":
            return ""
        model = (s.memory_embedding_model or "").strip()
        if prov == "omlx":
            model = model or "Qwen3-Embedding-0.6B-8bit"
        return f"{prov}:{model}" if model else ""

    async def embed_batch(
        self,
        texts: list[str],
        *,
        timeout: float = 8.0,
        settings: GatewaySettings | None = None,
        failures: list[Exception] | None = None,
    ) -> tuple[list[bytes | None], str]:
        """Embed a batch of texts and return `(list_of_blobs, model_key)`. Never raises on transient errors: who wants to
        know why there are none gives a list for them."""
        s = settings or self._get_settings()
        prov = (s.memory_embedding_provider or "none").strip().lower()
        model_key = self.active_model_key(s)
        if prov == "none" or not model_key or not texts:
            return [None] * len(texts), model_key

        cleaned = [(t or "").strip()[:1000] for t in texts]
        non_empty_indices = [i for i, t in enumerate(cleaned) if t]
        if not non_empty_indices:
            return [None] * len(texts), model_key

        inputs = [cleaned[i] for i in non_empty_indices]
        try:
            if prov == "omlx":
                vecs = await self._embed_omlx(inputs, s, timeout=timeout)
            elif prov == "openai_compat":
                vecs = await self._embed_openai_compat(inputs, s, timeout=timeout)
            elif prov == "gemini":
                vecs = await self._embed_gemini(inputs, s, timeout=timeout)
            else:
                return [None] * len(texts), model_key
            if vecs and len(vecs) != len(inputs):  # nobody can say which text has none
                raise RuntimeError(tr("語意比對服務傳回的結果數量錯誤"))
        except Exception as exc:
            logger.warning("Embedding (%s) skipped: %s", model_key, what_failed(exc))
            if failures is not None:
                failures.append(exc)
            return [None] * len(texts), model_key

        out: list[bytes | None] = [None] * len(texts)
        for idx, vec in zip(non_empty_indices, vecs):
            blob = pack_embedding(vec)
            out[idx] = blob if blob else None
        return out, model_key

    async def embed_one(
        self,
        text: str,
        *,
        timeout: float = 4.0,
        settings: GatewaySettings | None = None,
    ) -> tuple[bytes | None, str]:
        blobs, model_key = await self.embed_batch([text], timeout=timeout, settings=settings)
        return (blobs[0] if blobs else None), model_key

    async def _embed_omlx(
        self,
        texts: list[str],
        s: GatewaySettings,
        *,
        timeout: float = 8.0,
    ) -> list[list[float]]:
        base = (s.omlx_base_url or usual_omlx()).strip().rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        model = (s.memory_embedding_model or "").strip() or "Qwen3-Embedding-0.6B-8bit"
        headers = {"Content-Type": "application/json"}
        api_key = (s.omlx_api_key or "").strip()
        if api_key and api_key != "not-needed":
            headers["Authorization"] = f"Bearer {api_key}"

        client = self._get_http_client()
        resp = await client.post(
            f"{base}/embeddings",
            headers=headers,
            json={"model": model, "input": texts},
            timeout=httpx.Timeout(timeout, connect=3.5),
        )
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data") or []
        if not isinstance(data, list):
            raise RuntimeError(tr("oMLX /embeddings 回傳格式異常"))
        return _in_order(data)

    async def _embed_openai_compat(
        self,
        texts: list[str],
        s: GatewaySettings,
        *,
        timeout: float = 8.0,
    ) -> list[list[float]]:
        """Call any standard OpenAI-compatible `/v1/embeddings` endpoint (e.g. Ollama, OpenAI, vLLM)."""
        base = self._normalize_openai_embeddings_base_url(s.memory_embedding_base_url)
        if not base:
            raise RuntimeError(tr("尚未設定標準 Embedding API Base URL（例如 http://127.0.0.1:11434/v1）"))
        model = (s.memory_embedding_model or "").strip()
        if not model:
            raise RuntimeError(tr("尚未選擇模型，目前僅比對關鍵字"))
        headers = {"Content-Type": "application/json"}
        api_key = (s.memory_embedding_api_key or "").strip()
        if api_key and api_key != "not-needed":
            headers["Authorization"] = f"Bearer {api_key}"

        client = self._get_http_client()
        resp = await client.post(
            f"{base}/embeddings",
            headers=headers,
            json={"model": model, "input": texts},
            timeout=httpx.Timeout(timeout, connect=3.5),
        )
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data") or []
        if not isinstance(data, list):
            raise RuntimeError(tr("標準 /embeddings 回傳格式異常"))
        return _in_order(data)

    async def _embed_gemini(
        self,
        texts: list[str],
        s: GatewaySettings,
        *,
        timeout: float = 10.0,
    ) -> list[list[float]]:
        api_key = self._gemini_key(s)
        if not api_key:
            raise RuntimeError(tr("尚未設定 Gemini API Key"))
        model = (s.memory_embedding_model or "").strip()
        if not model:
            raise RuntimeError(tr("尚未選擇模型，目前僅比對關鍵字"))
        if not model.startswith("models/"):
            model_path = f"models/{model}"
        else:
            model_path = model
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:batchEmbedContents"
        requests_body = [
            {"model": model_path, "content": {"parts": [{"text": t}]}}
            for t in texts
        ]
        client = self._get_http_client()
        resp = await client.post(
            url,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            json={"requests": requests_body},
            timeout=httpx.Timeout(timeout, connect=4.0),
        )
        resp.raise_for_status()
        payload = resp.json()
        embeddings = payload.get("embeddings") or []
        return [
            item.get("values") or []
            for item in embeddings
            if isinstance(item, dict)
        ]

    async def test_connection(self, settings: GatewaySettings | None = None) -> dict[str, Any]:
        """Probe the configured embedding provider/model and report dimensions & latency."""
        s = settings or self._get_settings()
        prov = (s.memory_embedding_provider or "none").strip().lower()
        model_key = self.active_model_key(s)
        if prov == "none":
            return {"ok": True, "provider": "none", "model": "", "dims": 0, "latency_ms": 0.0, "note": tr("已關閉向量嵌入（僅使用 FTS5 關鍵字檢索）")}
        if not model_key:
            return {"ok": False, "provider": prov, "model": "", "error": tr("尚未選擇模型，目前僅比對關鍵字")}
        t0 = time.perf_counter()
        try:
            if prov == "omlx":
                vecs = await self._embed_omlx(["星語記憶向量連線測試"], s, timeout=8.0)
            elif prov == "openai_compat":
                vecs = await self._embed_openai_compat(["星語記憶向量連線測試"], s, timeout=8.0)
            elif prov == "gemini":
                vecs = await self._embed_gemini(["星語記憶向量連線測試"], s, timeout=10.0)
            else:
                return {"ok": False, "provider": prov, "error": tr("不支援的向量提供者：{prov}", prov=prov)}
            dt = round((time.perf_counter() - t0) * 1000.0, 1)
            dims = len(vecs[0]) if vecs and vecs[0] else 0
            if dims <= 0:
                return {"ok": False, "provider": prov, "model": model_key, "latency_ms": dt, "error": tr("模型回傳空向量")}
            return {
                "ok": True,
                "provider": prov,
                "model": s.memory_embedding_model,
                "model_key": model_key,
                "dims": dims,
                "latency_ms": dt,
            }
        except Exception as exc:
            from .voice_service import explain_service_error

            dt = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "provider": prov,
                "model": s.memory_embedding_model,
                "model_key": model_key,
                "latency_ms": dt,
                "error": explain_service_error(exc),
            }
