"""Official model catalog, SHA-256 verified downloader, and clean uninstaller for `voice-cpu`.

Models are NEVER bundled in the repository and NEVER downloaded until the user explicitly chooses
which components (`asr`, `zh`, `ja`) to install.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import ssl
import sys
import tarfile
import urllib.request
from dataclasses import dataclass
from functools import partial
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Sequence

VALID_COMPONENTS: tuple[str, ...] = ("asr", "zh", "ja")
VALID_KOKORO_VARIANTS: tuple[str, ...] = ("fp16", "fp32")
VOICE_DETECTOR = "silero_vad.onnx"
# What the installer prints. `ComponentSpec.name` goes to the web console
PLAN_NAMES = {"asr": "SenseVoice int8 (speech recognition)", "zh": "Kokoro v1.1-zh (Chinese speech)", "ja": "Kokoro v1.0 (Japanese and English speech)"}


@dataclass(frozen=True)
class ModelArtifact:
    """Single downloadable file with pinned official URL, byte size, and SHA-256 checksum."""

    filename: str
    url: str
    size_bytes: int
    sha256: str
    extract_tar_bz2: bool = False
    extracted_dir: str = ""
    required_files: tuple[str, ...] = ()
    optional: bool = False  # the component works without it, so one that cannot be downloaded does not stop anything


@dataclass(frozen=True)
class ComponentSpec:
    """Installable voice component with attribution, license, and artifacts."""

    id: str
    name: str
    role: str  # "asr" | "tts"
    languages: tuple[str, ...]
    subdir: str
    source_name: str
    source_url: str
    license_name: str
    license_note: str
    artifacts: tuple[ModelArtifact, ...]

    @property
    def total_download_bytes(self) -> int:
        return sum(a.size_bytes for a in self.artifacts)


def usual_variant() -> str:
    """What is used when nobody chose. Newer ARM processors really compute in half precision, and then many
    sentences have no sound, in every language. Other processors make full precision of it first (C-86)."""
    return "fp32" if platform.machine().lower() in ("aarch64", "arm64") else "fp16"


def build_catalog(kokoro_variant: str = "fp16") -> dict[str, ComponentSpec]:
    """Build the official pinned model catalog for `fp16` or `fp32` Kokoro weights."""
    variant = (kokoro_variant or "fp16").strip().lower()
    if variant not in VALID_KOKORO_VARIANTS:
        raise ValueError(f"Unsupported kokoro_variant: {kokoro_variant!r} (expected fp16 or fp32)")

    if variant == "fp16":
        zh_model = ModelArtifact(
            filename="kokoro-v1.1-zh.fp16.onnx",
            url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.1-zh.fp16.onnx",
            size_bytes=163_528_759,
            sha256="a628ea5d6fbde96d1a85f691a6a00847829937f9e488021ba2c5359bc6ea08b5",
        )
        ja_model = ModelArtifact(
            filename="kokoro-v1.0.fp16.onnx",
            url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.fp16.onnx",
            size_bytes=163_527_961,
            sha256="f3a290d384fbb27966d462905c71a46cef9e5fd00516b40df32a0b4afe77ac96",
        )
    else:
        zh_model = ModelArtifact(
            filename="kokoro-v1.1-zh.onnx",
            url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.1-zh.onnx",
            size_bytes=325_506_167,
            sha256="859f9ded9f53be16c24857cdab3254a45da53c3afd5ba6ef134c7de3f822e326",
        )
        ja_model = ModelArtifact(
            filename="kokoro-v1.0.onnx",
            url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.onnx",
            size_bytes=325_505_369,
            sha256="beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a",
        )

    return {
        "asr": ComponentSpec(
            id="asr",
            name="SenseVoice（語音辨識，int8 ONNX）",
            role="asr",
            languages=("zh", "ja", "en", "ko", "yue"),
            subdir="sensevoice",
            source_name="FunAudioLLM/SenseVoice, packaged by sherpa-onnx",
            source_url="https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models",
            license_name="FunASR Model License",
            license_note="not an open source license, attribution required, see voice-cpu/NOTICE; its voice detector, Silero VAD: MIT",
            artifacts=(
                ModelArtifact(
                    filename="sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2",
                    url="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2",
                    size_bytes=163_002_883,
                    sha256="7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e",
                    extract_tar_bz2=True,
                    extracted_dir="sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17",
                    required_files=("model.int8.onnx", "tokens.txt"),
                ),
                ModelArtifact(  # Silero VAD (MIT): whether anybody speaks at all (C-68)
                    filename=VOICE_DETECTOR,
                    url=f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{VOICE_DETECTOR}",
                    size_bytes=643_854,
                    sha256="9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
                    optional=True,
                ),
            ),
        ),
        "zh": ComponentSpec(
            id="zh",
            name=f"Kokoro v1.1-zh（中文語音合成，{variant}）",
            role="tts",
            languages=("zh", "en"),
            subdir="kokoro-v1.1-zh",
            source_name="hexgrad/Kokoro-82M-v1.1-zh, converted by kokoro-onnx",
            source_url="https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.1",
            license_name="Apache-2.0",
            license_note="open source",
            artifacts=(
                zh_model,
                ModelArtifact(
                    filename="voices-v1.1-zh.bin",
                    url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.1-zh.bin",
                    size_bytes=53_815_880,
                    sha256="14cb6186c99e4f6016871405f62046c5df863ae27465cbdc4ee08be7dd703acd",
                ),
                ModelArtifact(
                    filename="config.json",
                    url="https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh/resolve/main/config.json",
                    size_bytes=3_228,
                    sha256="bc333efa5ce4ceff433c8c8e5d027a1eca0166001e4e4a62bea2d26ff7a46890",
                ),
            ),
        ),
        "ja": ComponentSpec(
            id="ja",
            name=f"Kokoro v1.0（日文語音合成，{variant}）",
            role="tts",
            languages=("ja", "en"),
            subdir="kokoro-v1.0",
            source_name="hexgrad/Kokoro-82M, converted by kokoro-onnx",
            source_url="https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.1",
            license_name="Apache-2.0",
            license_note="open source",
            artifacts=(
                ja_model,
                ModelArtifact(
                    filename="voices-v1.0.bin",
                    url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin",
                    size_bytes=28_214_398,
                    sha256="bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
                ),
            ),
        ),
    }


def parse_components(raw: str | Sequence[str]) -> list[str]:
    """Normalize component spec such as `'asr,zh,ja'` or `'all'` into ordered unique IDs."""
    if isinstance(raw, str):
        tokens = [t.strip().lower() for t in raw.replace(" ", ",").split(",") if t.strip()]
    else:
        tokens = [str(t).strip().lower() for t in raw if str(t).strip()]
    if not tokens:
        return []
    if "all" in tokens:
        return list(VALID_COMPONENTS)
    out: list[str] = []
    for tok in tokens:
        if tok not in VALID_COMPONENTS:
            raise ValueError(f"Unknown component {tok!r}; choose from {', '.join(VALID_COMPONENTS)} or all")
        if tok not in out:
            out.append(tok)
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_sha256(path: Path, expected_sha256: str) -> bool:
    return path.is_file() and sha256_file(path).lower() == expected_sha256.strip().lower()


def _safe_extract_tar_bz2(tar_path: Path, dest_dir: Path) -> None:
    """Safely extract a tar.bz2 archive, rejecting path traversal or symlink escapes."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:bz2") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise ValueError(f"Refusing to extract link member from archive: {member.name}")
            target = (dest_resolved / member.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError(f"Refusing to extract archive member outside target dir: {member.name}")
        tf.extraction_filter = getattr(tarfile, "data_filter", None)  # the Python 3.11.2 of Debian 12 has none
        tf.extractall(dest_resolved)


def resolve_component_paths(models_dir: Path, component_id: str, *, kokoro_variant: str = "fp16") -> dict[str, Path]:
    """Locate installed model files for `component_id` inside `models_dir`.

    For Kokoro components, accepts either `fp16` or `fp32` if one of them is present on disk,
    preferring `kokoro_variant`.
    """
    base = Path(models_dir)
    if component_id == "asr":
        sv_root = base / "sensevoice"
        preferred = sv_root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
        detector = sv_root / VOICE_DETECTOR
        found = {"detector": detector} if detector.is_file() else {}  # installations from before 2027 do not have it
        for folder in (preferred, sv_root):
            if (folder / "model.int8.onnx").is_file() and (folder / "tokens.txt").is_file():
                return {"model": folder / "model.int8.onnx", "tokens": folder / "tokens.txt", "dir": folder, **found}
        return {}

    if component_id == "zh":
        zh_dir = base / "kokoro-v1.1-zh"
        candidates = (
            ("kokoro-v1.1-zh.fp16.onnx", "kokoro-v1.1-zh.onnx")
            if kokoro_variant == "fp16"
            else ("kokoro-v1.1-zh.onnx", "kokoro-v1.1-zh.fp16.onnx")
        )
        voices = zh_dir / "voices-v1.1-zh.bin"
        config = zh_dir / "config.json"
        if not (voices.is_file() and config.is_file()):
            return {}
        for cname in candidates:
            mpath = zh_dir / cname
            if mpath.is_file():
                return {"model": mpath, "voices": voices, "config": config, "dir": zh_dir}
        return {}

    if component_id == "ja":
        ja_dir = base / "kokoro-v1.0"
        candidates = (
            ("kokoro-v1.0.fp16.onnx", "kokoro-v1.0.onnx")
            if kokoro_variant == "fp16"
            else ("kokoro-v1.0.onnx", "kokoro-v1.0.fp16.onnx")
        )
        voices = ja_dir / "voices-v1.0.bin"
        if not voices.is_file():
            return {}
        for cname in candidates:
            mpath = ja_dir / cname
            if mpath.is_file():
                return {"model": mpath, "voices": voices, "dir": ja_dir}
        return {}

    raise ValueError(f"Unknown component_id: {component_id}")


def inspect_installed(models_dir: Path, *, kokoro_variant: str = "fp16") -> dict[str, dict[str, Any]]:
    """Return installation status, sizes, and licenses for every catalog component."""
    catalog = build_catalog(kokoro_variant=kokoro_variant)
    out: dict[str, dict[str, Any]] = {}
    for cid, spec in catalog.items():
        paths = resolve_component_paths(models_dir, cid, kokoro_variant=kokoro_variant)
        model_file = paths.get("model")
        out[cid] = {
            "id": spec.id,
            "name": spec.name,
            "role": spec.role,
            "languages": list(spec.languages),
            "installed": bool(paths),
            "missing": [a.filename for a in spec.artifacts if a.optional and paths and not (Path(models_dir) / spec.subdir / a.filename).is_file()],
            "model_file": model_file.name if model_file else "",
            "download_bytes": spec.total_download_bytes,
            "download_mb": round(spec.total_download_bytes / 1_000_000, 1),
            "source_name": spec.source_name,
            "source_url": spec.source_url,
            "license": spec.license_name,
            "license_note": spec.license_note,
        }
    return out


def _trusted() -> ssl.SSLContext:
    """What the computer trusts, and the list of Mozilla. A new Windows knows few authorities and only learns of
    the others through its own programs, so Python alone could not download anything there."""
    context = ssl.create_default_context()
    try:
        import certifi  # not at the top: the installers also show the plan with a Python that has no packages
    except ImportError:
        return context
    context.load_verify_locations(certifi.where())
    return context


def _default_download(url: str, dest: Path, timeout: float = 300) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "watchbot-voice-cpu/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_trusted()) as resp, open(tmp, "wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        tmp.replace(dest)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def install_components(
    models_dir: Path,
    components: Sequence[str],
    *,
    kokoro_variant: str = "fp16",
    downloader: Callable[[str, Path], None] | None = None,
    keep_archive: bool = False,
) -> dict[str, Any]:
    """Download, verify SHA-256, and install selected components into `models_dir`."""
    selected = parse_components(components)
    catalog = build_catalog(kokoro_variant=kokoro_variant)
    dl_fn = downloader or _default_download
    dl_optional = downloader or partial(_default_download, timeout=10)  # in Docker this runs before every start, and must not hold it up
    base = Path(models_dir)
    base.mkdir(parents=True, exist_ok=True)

    installed_summary: list[dict[str, Any]] = []
    for cid in selected:
        spec = catalog[cid]
        comp_dir = base / spec.subdir
        comp_dir.mkdir(parents=True, exist_ok=True)
        for art in spec.artifacts:
            if art.extract_tar_bz2 and art.extracted_dir:
                extracted_path = comp_dir / art.extracted_dir
                archive_path = comp_dir / art.filename
                # The archive goes when it is unpacked, so one that is still there was interrupted
                if all((extracted_path / f).is_file() for f in art.required_files) and (keep_archive or not archive_path.exists()):
                    continue
                if not verify_sha256(archive_path, art.sha256):
                    dl_fn(art.url, archive_path)
                    if not verify_sha256(archive_path, art.sha256):
                        archive_path.unlink(missing_ok=True)
                        raise RuntimeError(f"SHA-256 check failed for {art.filename}. The file was deleted")
                _safe_extract_tar_bz2(archive_path, comp_dir)
                if not all((extracted_path / f).is_file() for f in art.required_files):
                    raise RuntimeError(f"Files missing after extraction: {', '.join(art.required_files)}")
                if not keep_archive:
                    archive_path.unlink(missing_ok=True)
            else:
                dest = comp_dir / art.filename
                if verify_sha256(dest, art.sha256):
                    continue
                try:
                    (dl_optional if art.optional else dl_fn)(art.url, dest)
                    if not verify_sha256(dest, art.sha256):
                        dest.unlink(missing_ok=True)
                        raise RuntimeError(f"SHA-256 check failed for {art.filename}. The file was deleted")
                except (OSError, RuntimeError, HTTPException) as exc:
                    if not art.optional:
                        raise
                    print(f"Not downloaded: {art.filename} ({exc}). Recognition works without it, but noise is sometimes taken for a word. Run this again to get it.", file=sys.stderr)
        installed_summary.append({"id": cid, "name": spec.name, "license": spec.license_name})
    return {"ok": True, "installed": installed_summary, "status": inspect_installed(base, kokoro_variant=kokoro_variant)}


def uninstall_components(models_dir: Path, components: Sequence[str] | None = None) -> dict[str, Any]:
    """Remove installed model directories cleanly."""
    base = Path(models_dir)
    catalog = build_catalog()
    targets = list(VALID_COMPONENTS) if not components else parse_components(components)
    removed: list[str] = []
    for cid in targets:
        comp_dir = base / catalog[cid].subdir
        if comp_dir.exists():
            shutil.rmtree(comp_dir)
            removed.append(cid)
    # Remove models_dir itself if now completely empty
    if base.is_dir() and not any(base.iterdir()):
        base.rmdir()
    return {"ok": True, "removed": removed}


def format_download_plan(components: Sequence[str], *, kokoro_variant: str = "fp16") -> str:
    """Format a clear pre-download summary listing files, sizes, sources, and licenses."""
    selected = parse_components(components)
    catalog = build_catalog(kokoro_variant=kokoro_variant)
    if not selected:
        return "No components selected. No models will be downloaded."
    lines = [
        f"Speech models to download (Kokoro precision: {kokoro_variant}):",
        "",
    ]
    total = 0
    for cid in selected:
        spec = catalog[cid]
        total += spec.total_download_bytes
        lines.append(f"  - [{cid}] {PLAN_NAMES[cid]}")
        lines.append(f"      Size: about {spec.total_download_bytes / 1_000_000:.1f} MB")
        lines.append(f"      Source: {spec.source_name} ({spec.source_url})")
        lines.append(f"      License: {spec.license_name} ({spec.license_note})")
    lines.append("")
    lines.append(f"  Total: about {total / 1_000_000:.1f} MB (SHA-256 checked after the download)")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage XingYu voice-cpu ONNX models (opt-in, SHA-256 verified).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Show what will be downloaded, sizes, and licenses without downloading.")
    p_plan.add_argument("--components", default="asr,zh,ja")
    p_plan.add_argument("--variant", type=str.lower, choices=VALID_KOKORO_VARIANTS, default=usual_variant())

    p_inst = sub.add_parser("install", help="Download and SHA-256 verify selected components.")
    p_inst.add_argument("--models-dir", default=str(Path(__file__).resolve().parent.parent / "models"))
    p_inst.add_argument("--components", default="asr,zh,ja")
    p_inst.add_argument("--variant", type=str.lower, choices=VALID_KOKORO_VARIANTS, default=usual_variant())
    p_inst.add_argument("--yes", action="store_true", help="Skip interactive confirmation prompt.")

    p_stat = sub.add_parser("status", help="Show installed components as JSON.")
    p_stat.add_argument("--models-dir", default=str(Path(__file__).resolve().parent.parent / "models"))
    p_stat.add_argument("--variant", type=str.lower, choices=VALID_KOKORO_VARIANTS, default=usual_variant())

    p_rm = sub.add_parser("uninstall", help="Remove installed components.")
    p_rm.add_argument("--models-dir", default=str(Path(__file__).resolve().parent.parent / "models"))
    p_rm.add_argument("--components", default="all")

    args = parser.parse_args(argv)
    if args.cmd == "plan":
        print(format_download_plan(args.components, kokoro_variant=args.variant))
        return 0
    if args.cmd == "status":
        print(json.dumps(inspect_installed(Path(args.models_dir).expanduser(), kokoro_variant=args.variant), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "install":
        comps = parse_components(args.components)
        print(format_download_plan(comps, kokoro_variant=args.variant))
        if not comps:
            return 0
        if not args.yes:
            ans = input("\nDownload and install these models? [y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                print("Canceled. Nothing was downloaded.")
                return 0
        try:
            install_components(Path(args.models_dir).expanduser(), comps, kokoro_variant=args.variant)
        except (OSError, RuntimeError) as e:
            print(f"The models were not installed: {e}\nThe ones that are complete stay. Run this again to go on.", file=sys.stderr)
            return 1
        print("The models were downloaded and their SHA-256 checked.")
        return 0
    if args.cmd == "uninstall":
        res = uninstall_components(Path(args.models_dir).expanduser(), parse_components(args.components))
        print(json.dumps(res, ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
