from __future__ import annotations

import array
import io
import math
import struct
import wave
from typing import Literal

EmotionType = Literal["neutral", "happy", "shy", "excited", "thinking", "surprised"]
VALID_EMOTIONS: set[str] = {"neutral", "happy", "shy", "excited", "thinking", "surprised"}

WATCH_INPUT_SAMPLE_RATE = 16000
WATCH_OUTPUT_SAMPLE_RATE = 24000


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = WATCH_INPUT_SAMPLE_RATE, channels: int = 1) -> bytes:
    """Wrap raw 16-bit little-endian PCM bytes in a standard RIFF WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _downmix_to_mono(samples: array.array, channels: int) -> array.array:
    if channels <= 1:
        return samples
    out = array.array("h")
    total = len(samples) - (len(samples) % channels)
    for i in range(0, total, channels):
        acc = 0
        for c in range(channels):
            acc += samples[i + c]
        out.append(int(acc / channels))
    return out


def _resample_pcm16_linear(samples: array.array, src_rate: int, dst_rate: int) -> array.array:
    if src_rate == dst_rate or len(samples) < 2:
        return samples
    ratio = src_rate / float(dst_rate)
    out_len = max(1, int(round(len(samples) / ratio)))
    out = array.array("h", [0] * out_len)
    max_idx = len(samples) - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        if idx >= max_idx:
            out[i] = samples[max_idx]
        else:
            val = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
            out[i] = int(val)
    return out


def wav_bytes_to_pcm16(wav_bytes: bytes, target_rate: int = WATCH_OUTPUT_SAMPLE_RATE) -> bytes:
    """Decode WAV bytes (8/16/24/32-bit PCM) into mono 16-bit LE PCM at target_rate."""
    if len(wav_bytes) < 12 or wav_bytes[:4] != b"RIFF":
        # Assume already raw PCM16 at target_rate if server returned raw pcm
        return wav_bytes

    buf = io.BytesIO(wav_bytes)
    with wave.open(buf, "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sampwidth == 2:
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    elif sampwidth == 1:
        # 8-bit unsigned PCM -> signed 16-bit
        samples = array.array("h", ((b - 128) << 8 for b in raw))
    elif sampwidth == 3:
        # 24-bit signed little-endian PCM -> 16-bit
        samples = array.array("h")
        for i in range(0, len(raw) - 2, 3):
            b0, b1, b2 = raw[i], raw[i + 1], raw[i + 2]
            val = b0 | (b1 << 8) | (b2 << 16)
            if val & 0x800000:
                val -= 0x1000000
            samples.append(max(-32768, min(32767, val >> 8)))
    elif sampwidth == 4:
        # 32-bit signed int PCM -> 16-bit
        samples = array.array("h")
        for i in range(0, len(raw) - 3, 4):
            (val,) = struct.unpack_from("<i", raw, i)
            samples.append(max(-32768, min(32767, val >> 16)))
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth}")

    mono = _downmix_to_mono(samples, channels)
    resampled = _resample_pcm16_linear(mono, framerate, target_rate)
    return resampled.tobytes()


def compute_pcm16_rms(pcm_bytes: bytes) -> float:
    """Compute normalized [0.0, 1.0] RMS loudness for PCM16 LE bytes."""
    count = len(pcm_bytes) // 2
    if count == 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[: count * 2])
    sum_sq = 0.0
    for s in samples:
        sum_sq += s * s
    rms = math.sqrt(sum_sq / count) / 32768.0
    return min(1.0, rms)


def boost_pcm16(pcm_bytes: bytes, gain: float = 6.0) -> bytes:
    """Apply hard-clipped gain boost for low-level smartwatch microphones (e.g. Galaxy Watch 8)."""
    count = len(pcm_bytes) // 2
    if count == 0 or gain == 1.0:
        return pcm_bytes
    samples = array.array("h")
    samples.frombytes(pcm_bytes[: count * 2])
    for i in range(count):
        v = int(samples[i] * gain)
        if v > 32767:
            v = 32767
        elif v < -32768:
            v = -32768
        samples[i] = v
    return samples.tobytes()
