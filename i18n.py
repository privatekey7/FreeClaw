"""Bilingual support for FreeClaw. Language is set via FREECLAW_LANG env var (ru/en, default: ru)."""
import os

LANG = os.environ.get("FREECLAW_LANG", "ru")

def _t(ru: str, en: str) -> str:
    """Return ru or en string based on FREECLAW_LANG env var."""
    return en if LANG == "en" else ru
