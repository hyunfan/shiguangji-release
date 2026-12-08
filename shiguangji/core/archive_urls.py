"""Archive URL normalisation shared by every layer (stdlib only).

Kept in core so that core helpers never depend on platform parsers.
"""
import html
from pathlib import PurePosixPath
import re


def unescape_urls(value: str) -> str:
    return html.unescape(str(value or "")).replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/").replace("\\u0026", "&")


def original_url(value: str) -> str:
    value = html.unescape(str(value or "")).replace("\\/", "/").replace("\\u0026", "&")
    if value.startswith("//"):
        value = "https:" + value
    m = re.match(r"^(?:https?://web\.archive\.org)?/web/\d{1,14}[a-z_]*?/(https?://.+)$", value)
    return m.group(1) if m else value


def safe_rel(value) -> str:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        return ""
    p = PurePosixPath(value)
    if p.is_absolute() or any(part in {"", ".", ".."} for part in p.parts):
        return ""
    return value
