"""Text helpers shared by the extractors: PII redaction, ALL CAPS, short phrases, titles."""
import re
from typing import Any


MAX_WO_TITLE_LEN = 200

PII_PATTERNS = [
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    re.compile(r"\b(?:\+?\d{1,2}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}\b"),
]

DATA_URL_RE = re.compile(r"^data:(?P<mime>[a-zA-Z0-9/+.-]+);base64,(?P<b64>.+)$", re.DOTALL)

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

PLACEHOLDER_OBS_RE = re.compile(
    r"^(?:audio|photo|image|video)\s+(?:provided|link\s+provided|source\s+url\s+provided|clip\s+attached)\b.*$",
    re.IGNORECASE,
)

def redact_pii(text: str) -> str:
    if not isinstance(text, str):
        return ""
    redacted = text
    for pat in PII_PATTERNS:
        redacted = pat.sub("[REDACTED]", redacted)
    return redacted

def strip_urls_and_placeholders(text: str) -> str:
    if not isinstance(text, str):
        return ""
    no_urls = URL_RE.sub("", text)
    cleaned_lines: list[str] = []
    for part in re.split(r"[|\n]+", no_urls):
        item = part.strip()
        if not item:
            continue
        if PLACEHOLDER_OBS_RE.match(item):
            continue
        cleaned_lines.append(item)
    return " ".join(cleaned_lines).strip()

def to_all_caps_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = redact_pii(re.sub(r"\s+", " ", strip_urls_and_placeholders(value))).strip()
    if not cleaned or cleaned.lower() in {"null", "none", "n/a", "na", "unknown"}:
        return None
    return cleaned.upper()

def shorten_phrase(text: str, max_words: int = 6) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\s/&-]+", " ", strip_urls_and_placeholders(text or "")).strip().upper()
    if not cleaned:
        return "GENERAL EQUIPMENT INSPECTION"
    words = [w for w in cleaned.split() if w]
    return " ".join(words[:max_words])

def clamp_title(title: str, max_len: int = MAX_WO_TITLE_LEN) -> str:
    cleaned = re.sub(r"\s+", " ", strip_urls_and_placeholders(title or "")).strip().upper()
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    truncated = cleaned[: max_len - 3].rsplit(" ", 1)[0].strip()
    return f"{truncated or cleaned[: max_len - 3]}..."
