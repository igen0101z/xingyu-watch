"""What someone who installs this can read. The public version has a short README and the details on pages of their own, each in two languages."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def guides() -> str:
    pages = [folder / f"{name}{language}.md" for folder, name in ((ROOT, "README"), (ROOT / "docs", "INSTALL"), (ROOT / "docs", "PRIVACY")) for language in ("", ".zh-TW")]
    return "\n".join(page.read_text(encoding="utf-8") for page in pages if page.is_file())
