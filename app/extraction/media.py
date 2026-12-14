"""Collect the media of a capture (photos, video frames/clips, audio, links) for the AI."""
import base64
import re
import urllib.request
from typing import Any

from app.extraction.text import DATA_URL_RE


MAX_INLINE_MEDIA_BYTES = 15_000_000

def _is_safe_http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    trimmed = url.strip()
    return trimmed.startswith("https://") or trimmed.startswith("http://")

def _is_youtube_url(url: str) -> bool:
    return bool(re.search(r"(?:youtube\.com|youtu\.be)", url or "", re.IGNORECASE))

_YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)


def youtube_watch_url(url: str) -> str | None:
    """Canonical https://www.youtube.com/watch?v=ID for any YouTube link form, else None."""
    match = _YOUTUBE_ID_RE.search(url or "")
    return f"https://www.youtube.com/watch?v={match.group(1)}" if match else None


def is_link_part(part: dict[str, Any]) -> bool:
    return "file_data" in part


def is_media_part(part: dict[str, Any]) -> bool:
    return "inline_data" in part or "file_data" in part

def _guess_mime_from_url(url: str, default_mime: str) -> str:
    lower = url.lower().split("?", 1)[0]
    ext_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".webm": "video/webm",
        ".mpeg": "video/mpeg",
        ".mpg": "video/mpeg",
        ".mp3": "audio/mp3",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".flac": "audio/flac",
    }
    for ext, mime in ext_map.items():
        if lower.endswith(ext):
            return mime
    return default_mime

def _fetch_remote_media_part(
    url: str,
    expected_prefix: str,
    default_mime: str,
    max_bytes: int = MAX_INLINE_MEDIA_BYTES,
) -> tuple[dict[str, Any] | None, str]:
    if not _is_safe_http_url(url):
        return None, f"{url}:invalid_url_scheme"
    if _is_youtube_url(url):
        # Gemini reads public YouTube videos itself: pass the link, don't download it.
        watch_url = youtube_watch_url(url)
        if not watch_url:
            return None, f"{url}:youtube_link_without_video_id"
        return {"file_data": {"file_uri": watch_url}}, f"{url}:youtube_link_sent_to_gemini"
    try:
        req = urllib.request.Request(
            url.strip(),
            headers={"User-Agent": "FieldWorkorderIntake/1.0", "Accept": "*/*"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw_mime = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            mime = raw_mime if "/" in raw_mime else _guess_mime_from_url(url, default_mime)
            if mime.startswith("text/") or mime == "application/json":
                return None, f"{url}:non_media_content_type({mime})"
            raw_bytes = resp.read(max_bytes + 1)
            if not raw_bytes:
                return None, f"{url}:empty_response"
            if len(raw_bytes) > max_bytes:
                return None, f"{url}:exceeds_inline_size_limit({max_bytes}_bytes)"
            if expected_prefix and not mime.startswith(expected_prefix):
                guessed = _guess_mime_from_url(url, default_mime)
                if guessed.startswith(expected_prefix):
                    mime = guessed
            part = {
                "inline_data": {
                    "mime_type": mime,
                    "data": base64.b64encode(raw_bytes).decode("ascii"),
                }
            }
            if not mime.startswith(("image/", "video/", "audio/")):
                return None, f"{url}:non_media_content_type({mime})"
            return part, f"{url}:fetched({mime},{len(raw_bytes)}_bytes)"
    except Exception as exc:
        return None, f"{url}:fetch_failed({type(exc).__name__})"

MAX_TOTAL_INLINE_BYTES = 18_000_000  # keep the whole Gemini request under its inline size limit

def payload_has_media(payload: dict[str, Any]) -> bool:
    media = payload.get("media") if isinstance(payload.get("media"), dict) else {}
    if any(isinstance(v, str) and v.strip() for v in media.values()):
        return True
    observations = payload.get("observations") if isinstance(payload.get("observations"), list) else []
    if payload.get("live_media"):
        return True
    return any(
        isinstance(o, dict) and (o.get("photo_base64") or o.get("media_base64")) for o in observations
    )

def build_media_parts(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Media for Gemini: linked photo/audio/video, inline photos, video frames and clips, audio.
    Each media part is preceded by a short label so the model knows what it is looking at."""
    media_parts: list[dict[str, Any]] = []
    fetch_statuses: list[str] = []
    total_bytes = 0

    def add_part(label: str, part: dict[str, Any], status: str) -> None:
        nonlocal total_bytes
        size = len(part["inline_data"]["data"]) * 3 // 4 if "inline_data" in part else 0
        if total_bytes + size > MAX_TOTAL_INLINE_BYTES:
            fetch_statuses.append(f"{status}:skipped_request_size_limit")
            return
        total_bytes += size
        media_parts.append({"text": label})
        media_parts.append(part)
        fetch_statuses.append(status)

    media_inputs = payload.get("media") if isinstance(payload.get("media"), dict) else {}
    for key, prefix, fallback_mime in (
        ("image_url", "image/", "image/jpeg"),
        ("audio_url", "audio/", "audio/mp3"),
        ("video_url", "video/", "video/mp4"),
    ):
        link = media_inputs.get(key)
        if isinstance(link, str) and link.strip():
            part, status = _fetch_remote_media_part(link.strip(), prefix, fallback_mime)
            if part:
                add_part(f"Media from {key.replace('_url', '')} link:", part, f"{key}:{status}")
            else:
                fetch_statuses.append(f"{key}:{status}")

    for item in payload.get("live_media") or []:
        if isinstance(item, dict) and item.get("file_uri") and item.get("mime_type"):
            # Already uploaded with the Gemini Files API (large recordings).
            media_parts.append({"text": str(item.get("label") or "Live session media:")})
            media_parts.append({"file_data": {"mime_type": item["mime_type"], "file_uri": item["file_uri"]}})
            fetch_statuses.append(f"live:{item.get('name') or item['mime_type']}:files_api")
            continue
        if isinstance(item, dict) and item.get("data") and item.get("mime_type"):
            add_part(
                str(item.get("label") or "Live session media:"),
                {"inline_data": {"mime_type": item["mime_type"], "data": item["data"]}},
                f"live:{item.get('name') or item['mime_type']}",
            )

    observations = payload.get("observations") if isinstance(payload.get("observations"), list) else []
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        obs_id = obs.get("obs_id", "obs")
        for b64_key, fallback_mime in (("media_base64", "application/octet-stream"), ("photo_base64", "image/jpeg")):
            raw_b64 = obs.get(b64_key)
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                continue
            match = DATA_URL_RE.match(raw_b64.strip())
            mime = match.group("mime") if match else fallback_mime
            data = match.group("b64") if match else raw_b64.strip()
            label = f"Media {obs_id} ({obs.get('source_type') or 'unknown'}): {obs.get('text') or ''}".strip()
            add_part(label, {"inline_data": {"mime_type": mime, "data": data}}, f"{obs_id}:inline({mime})")

    return media_parts, fetch_statuses
