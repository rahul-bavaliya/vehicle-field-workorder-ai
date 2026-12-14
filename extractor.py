import base64
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

MAX_WO_TITLE_LEN = 200
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
MISSING_SERIAL = "SERIAL NUMBER NOT CAPTURED: READ THE SERIAL/PIN PLATE"
MISSING_MAKE_MODEL = "MAKE/MODEL NOT IDENTIFIED: CAPTURE THE MODEL DECAL"
MAX_INLINE_MEDIA_BYTES = 15_000_000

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


def _strip_urls_and_placeholders(text: str) -> str:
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
    cleaned = redact_pii(re.sub(r"\s+", " ", _strip_urls_and_placeholders(value))).strip()
    if not cleaned or cleaned.lower() in {"null", "none", "n/a", "na", "unknown"}:
        return None
    return cleaned.upper()


def _shorten_to_concise_phrase(text: str, max_words: int = 6) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\s/&-]+", " ", _strip_urls_and_placeholders(text or "")).strip().upper()
    if not cleaned:
        return "GENERAL EQUIPMENT INSPECTION"
    words = [w for w in cleaned.split() if w]
    return " ".join(words[:max_words])


def clamp_title(title: str, max_len: int = MAX_WO_TITLE_LEN) -> str:
    cleaned = re.sub(r"\s+", " ", _strip_urls_and_placeholders(title or "")).strip().upper()
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    truncated = cleaned[: max_len - 3].rsplit(" ", 1)[0].strip()
    return f"{truncated or cleaned[: max_len - 3]}..."


def _build_original_source_data(payload: dict[str, Any], captured_at: str) -> dict[str, Any]:
    """Snapshot of what was captured, before extraction rewrites anything (PII redacted)."""
    workorder = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    # Preserve if already recorded on an earlier update
    if isinstance(workorder.get("original_source_data"), dict) and workorder["original_source_data"]:
        return workorder["original_source_data"]

    media = payload.get("media") if isinstance(payload.get("media"), dict) else {}
    raw_obs = payload.get("observations") if isinstance(payload.get("observations"), list) else []

    source_items: list[dict[str, Any]] = []
    for idx, obs in enumerate(raw_obs, start=1):
        if not isinstance(obs, dict):
            continue
        has_inline_media = bool(obs.get("photo_base64") or obs.get("media_base64"))
        source_items.append({
            "obs_id": obs.get("obs_id") or f"obs-{idx:03d}",
            "source_type": obs.get("source_type") or "unknown",
            "media_uri": obs.get("media_uri"),
            "has_inline_media": has_inline_media,
            "raw_text": redact_pii(str(obs.get("text") or "")).strip() or None,
            "observed_at": obs.get("observed_at") or captured_at,
        })

    raw_transcript = redact_pii(str(payload.get("transcript") or "")).strip() or None

    return {
        "captured_at": captured_at,
        "schema_version": payload.get("schema_version") or "2.0",
        "transcript": raw_transcript,
        "media_urls": {
            "video_url": media.get("video_url"),
            "audio_url": media.get("audio_url"),
            "image_url": media.get("image_url"),
        },
        "sources": source_items,
    }


def _is_safe_http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    trimmed = url.strip()
    return trimmed.startswith("https://") or trimmed.startswith("http://")


def _is_youtube_url(url: str) -> bool:
    return bool(re.search(r"(?:youtube\.com|youtu\.be)", url or "", re.IGNORECASE))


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
        return None, f"{url}:youtube_page_not_direct_stream"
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
            return part, f"{url}:fetched({mime},{len(raw_bytes)}_bytes)"
    except Exception as exc:
        return None, f"{url}:fetch_failed({type(exc).__name__})"


MAX_TOTAL_INLINE_BYTES = 18_000_000  # keep the whole Gemini request under its inline size limit


def payload_has_media(payload: dict[str, Any]) -> bool:
    media = payload.get("media") if isinstance(payload.get("media"), dict) else {}
    if any(isinstance(v, str) and v.strip() for v in media.values()):
        return True
    observations = payload.get("observations") if isinstance(payload.get("observations"), list) else []
    return any(
        isinstance(o, dict) and (o.get("photo_base64") or o.get("media_base64")) for o in observations
    )


def _extract_media_parts(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Media for Gemini: linked photo/audio/video, inline photos, video frames and clips, audio.
    Each media part is preceded by a short label so the model knows what it is looking at."""
    media_parts: list[dict[str, Any]] = []
    fetch_statuses: list[str] = []
    total_bytes = 0

    def add_part(label: str, part: dict[str, Any], status: str) -> None:
        nonlocal total_bytes
        size = len(part["inline_data"]["data"]) * 3 // 4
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


# Order matters: the first match wins. Word boundaries on both sides keep "cat" from
# matching inside words such as "Bobcat" or "location".
KNOWN_MAKES: list[tuple[str, str]] = [
    (r"\b(?:john\s+deere|jd)\b", "JOHN DEERE"),
    (r"\bbobcat\b", "BOBCAT"),
    (r"\b(?:caterpillar|cat)\b", "CATERPILLAR"),
    (r"\bkubota\b", "KUBOTA"),
    (r"\bkomatsu\b", "KOMATSU"),
    (r"\btakeuchi\b", "TAKEUCHI"),
    (r"\bvolvo\b", "VOLVO"),
    (r"\bcase\b(?=\s+[A-Z]{0,3}\d)", "CASE"),  # "Case 580", not "in case"
    (r"\bford\b", "FORD"),
]

CAUSE_KEYWORDS = ("mud", "debris", "buildup", "built up", "leak", "seepage", "worn", "crack", "loose", "broken", "damaged")
CORRECTION_KEYWORDS = ("track removal", "track remov", "clean", "wash", "replace", "tighten", "torque", "repair")


def _sentence_with_keyword(text: str, keywords: tuple[str, ...]) -> str | None:
    """Return the first sentence that mentions one of the keywords."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        lowered = sentence.lower()
        if any(k in lowered for k in keywords):
            return sentence
    return None


MAX_JOB_LINES = 10
MAX_CORRECT_WORDS = 12
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<=[.!?;])\s+|\n+|,?\s+\b(?:then|and then|also|plus)\b\s+"
    # "wash the machine and clean the cab" -> two clauses (split on "and" before a job verb)
    r"|,?\s+and\s+(?=(?:wash|clean|check|inspect|do|replace|repair|remove|install|tighten)\b)",
    re.IGNORECASE,
)
_WASH_WORDS = ("mud", "wash", "clean", "debris", "dirty")
_WASH_AREAS = ("tracks", "undercarriage", "bucket", "boom", "engine bay", "radiator")
_CAB_ITEMS = ("floor mats", "mats", "glass", "windows", "windshield", "seat", "dash", "controls", "joysticks")


def _split_clauses(text: str) -> list[str]:
    return [c.strip(" ,") for c in _SENTENCE_SPLIT_RE.split(text or "") if c and c.strip(" ,")]


def _has(text: str, words: tuple[str, ...]) -> bool:
    return any(w in text for w in words)


_TRAILING_FILLER = {"FOR", "ANY", "THE", "AND", "OR", "OF", "TO", "A", "AN", "WITH"}


def _phrase_from(clause: str, starters: tuple[str, ...], max_words: int) -> str | None:
    """Words from the first starter found (in priority order) onwards,
    e.g. "check the tracks, rollers and hoses"."""
    lowered = clause.lower()
    for starter in starters:
        pos = lowered.find(starter)
        if pos >= 0:
            words = _shorten_to_concise_phrase(clause[pos:], max_words=max_words).split()
            while words and words[-1] in _TRAILING_FILLER:
                words.pop()
            return " ".join(words) or None
    return None


def _detect_job_lines(text: str) -> list[dict[str, Any]]:
    """Split a technician's conversation into separate job lines (one per requested job).

    Each line has job_type, title, customer_complaint, cause and correct (ALL CAPS).
    Lines are ordered by where the job is first mentioned.
    """
    clauses = _split_clauses(text)
    found: dict[str, dict[str, Any]] = {}

    def add(job_type: str, index: int, line: dict[str, Any], words: tuple[str, ...] = ()) -> None:
        if job_type not in found:
            # Order by clause, then by where in the clause the job is mentioned.
            positions = [clauses[index].lower().find(w) for w in words if w in clauses[index].lower()]
            found[job_type] = {"job_type": job_type, "_index": (index, min(positions, default=0)), **line}

    wash_areas: list[str] = []
    for idx, clause in enumerate(clauses):
        low = clause.lower()
        is_cab = "cab" in low
        # The parts of the clause that are not about the cab, so "mud in the tracks, and the
        # cab needs cleaning" still yields the machine wash as well as the cab job.
        non_cab = " ".join(seg for seg in re.split(r",|\band\b", low) if "cab" not in seg)

        if is_cab and _has(low, ("clean", "dirty", "wipe", "vacuum", "mats", "glass", "wash")):
            items = [i for i in _CAB_ITEMS if i in low]
            if "floor mats" in items and "mats" in items:
                items.remove("mats")
            detail = " AND ".join(i.upper() for i in items)
            add("cab_cleaning", idx, {
                "title": "CAB INTERIOR CLEANING",
                "customer_complaint": "CAB INTERIOR DIRTY",
                "cause": None,
                "correct": f"CLEAN CAB {detail}".strip() if detail else "CLEAN CAB INTERIOR",
            }, ("cab",))

        if "track" in low and _has(low, ("remov", "replace", "install")):
            add("track_service", idx, {
                "title": "SKID STEER TRACK REMOVAL",
                "customer_complaint": "SKID STEER TRACK REMOVAL NEEDED",
                "cause": None,
                "correct": "SKID STEER TRACK REMOVAL",
            })
        elif _has(non_cab, _WASH_WORDS):
            add("machine_wash", idx, {
                "title": "EQUIPMENT CLEANING & WASH",
                "customer_complaint": "MUD AND DEBRIS BUILDUP",
                "cause": None,
                "correct": "WASH AND CLEAN MACHINE",
            }, _WASH_WORDS)
            wash_areas.extend(a for a in _WASH_AREAS if a in non_cab and a not in wash_areas)

        if _has(low, ("inspect", "walk-around", "walk around", "walkaround", "check ")):
            scope = _phrase_from(clause, ("check ", "inspect"), max_words=MAX_CORRECT_WORDS)
            add("inspection", idx, {
                "title": "WALK-AROUND INSPECTION",
                "customer_complaint": "MACHINE INSPECTION REQUESTED",
                "cause": None,
                "correct": scope or "PERFORM WALK-AROUND INSPECTION",
            })

        if not is_cab and _has(low, ("leak", "seepage", "crack", "broken", "worn", "loose", "damaged")) and _has(
            low, ("repair", "replace", "fix", "tighten", "torque", "needs", "need")
        ):
            add("repair", idx, {
                "title": _shorten_to_concise_phrase(clause, max_words=5) + " REPAIR",
                "customer_complaint": _shorten_to_concise_phrase(clause, max_words=7),
                "cause": None,
                "correct": _phrase_from(clause, ("repair", "replace", "fix", "tighten", "torque"), 6),
            })

    # A cause is attached to the job whose clauses state it (mud -> wash, worn track -> track).
    cause_map = {
        "machine_wash": ("mud", "debris", "buildup", "built up"),
        "track_service": ("worn", "crack", "broken", "damaged", "loose"),
        "repair": ("leak", "seepage", "crack", "broken", "worn", "loose", "damaged"),
    }
    segments = [seg.strip() for seg in re.split(r"[.!?;,\n—–]+|\s-\s|\band\b", text) if seg.strip()]
    for job_type, keywords in cause_map.items():
        if job_type in found:
            segment = next(
                (seg for seg in segments if "cab" not in seg.lower() and any(k in seg.lower() for k in keywords)),
                None,
            )
            if segment:
                found[job_type]["cause"] = _shorten_to_concise_phrase(segment, max_words=8)

    if "machine_wash" in found and wash_areas:
        areas = " AND ".join(a.upper() for a in wash_areas)
        found["machine_wash"]["correct"] = f"WASH MACHINE & CLEAN {areas}"

    lines = sorted(found.values(), key=lambda line: line.pop("_index"))
    return lines[:MAX_JOB_LINES]


def _deterministic_extract(text: str) -> dict[str, Any]:
    clean_text = _strip_urls_and_placeholders(text).strip()
    lowered = clean_text.lower()

    make = None
    for pattern, name in KNOWN_MAKES:
        if re.search(pattern, clean_text, re.IGNORECASE):
            make = name
            break

    model = None
    model_match = re.search(r"\b(333G|135P|320\s*GC|F-?550)\b", clean_text, re.IGNORECASE)
    if not model_match and make:
        # Generic fallback: the first token right after the make that contains a digit,
        # e.g. "BOBCAT T770" -> "T770", "KUBOTA SVL 75" is not matched on purpose.
        make_word = re.escape(make.split()[-1])
        model_match = re.search(
            rf"\b{make_word}\s+([A-Z]{{0,4}}-?\d{{2,5}}[A-Z]{{0,3}})\b", clean_text, re.IGNORECASE
        )
    if model_match:
        model = re.sub(r"\s+", " ", model_match.group(1)).upper()

    serial_number = None
    serial_match = re.search(r"\b(?:serial(?:\s+number)?|s/n)\s*(?:is|:)?\s*([A-Z0-9]{8,20})\b", clean_text, re.IGNORECASE)
    if serial_match:
        serial_number = serial_match.group(1).upper()

    if "track" in lowered and any(w in lowered for w in ("remov", "replace", "install", "service")):
        short_job = "SKID STEER TRACK REMOVAL"
        complaint = "SKID STEER TRACK REMOVAL NEEDED"
    elif any(w in lowered for w in ("mud", "clean", "wash")):
        short_job = "EQUIPMENT CLEANING & WASH"
        complaint = "MUD AND DEBRIS BUILDUP"
    else:
        short_job = _shorten_to_concise_phrase(clean_text, max_words=5)
        complaint = _shorten_to_concise_phrase(clean_text, max_words=7)

    cause = None
    cause_sentence = _sentence_with_keyword(clean_text, CAUSE_KEYWORDS)
    if cause_sentence:
        # Use the sentence that states the cause, not the start of the transcript
        # (which is usually the make/model/serial introduction).
        cause = _shorten_to_concise_phrase(cause_sentence, max_words=6)

    correction = None
    if any(k in lowered for k in CORRECTION_KEYWORDS):
        correction = short_job

    job_lines = _detect_job_lines(clean_text)
    if not job_lines:
        job_lines = [{
            "job_type": "general",
            "title": short_job,
            "customer_complaint": complaint,
            "cause": cause,
            "correct": correction,
        }]

    return {
        "make": make,
        "model": model,
        "serial_number": serial_number,
        "workorder_title": clamp_title(short_job, MAX_WO_TITLE_LEN),
        "customer_complaint": complaint,
        "cause": cause,
        "correct": correction,
        "job_lines": job_lines,
    }


class LLMError(Exception):
    """Gemini call failed; the message is safe to show (never contains the API key)."""


GEMINI_PROMPT = (
    "You are a heavy-equipment and vehicle field work order intake assistant. A technician is "
    "standing at a machine wearing smart glasses or holding a phone. You get what they said "
    "(transcript and/or audio) and what they see (photos, video frames, video clips).\n"
    "Analyse ALL of it together:\n"
    "- Listen to the audio and read the transcript for the jobs the technician asks for.\n"
    "- Look at every photo, frame and clip: read decals, badges and the serial/PIN plate for make, "
    "model and serial number; note visible condition (mud, damage, leaks, wear) as evidence.\n"
    "- Create ONE job line PER SEPARATE JOB requested (e.g. wash the machine, inspect it, clean "
    "the cab). Never merge different jobs. Add a job only for work that was asked for or is "
    "clearly needed from what is visible, and say so in its cause.\n"
    "Return ONLY valid JSON with exactly these keys, all text in ALL CAPS:\n"
    "{\n"
    '  "make": "manufacturer or null",\n'
    '  "model": "model number or null",\n'
    '  "serial_number": "serial/PIN or null (only if actually read or said)",\n'
    '  "job_lines": [ { "job_type": "machine_wash|inspection|cab_cleaning|track_service|repair|general", '
    '"title": "short job title, no make/model", "customer_complaint": "short problem statement", '
    '"cause": "short cause or null", "correct": "short action to perform or null" } ],\n'
    '  "missing_info": [ "what the technician still needs to confirm or capture" ],\n'
    '  "evidence": [ { "source": "transcript|audio|photo|video", "finding": "what it showed" } ]\n'
    "}\n"
    "Use null when unknown; never guess a serial number.\n"
)


def _response_text(raw: dict[str, Any]) -> str | None:
    candidates = raw.get("candidates") or []
    if not candidates:
        return None
    parts = (candidates[0].get("content") or {}).get("parts") or []
    texts = [p["text"] for p in parts if isinstance(p, dict) and "text" in p and not p.get("thought")]
    return "".join(texts).strip() or None


def _call_gemini_multimodal(
    safe_transcript: str,
    media_parts: list[dict[str, Any]],
    api_key: str,
    model: str,
) -> tuple[dict[str, Any] | None, dict[str, int | None]]:
    parts: list[dict[str, Any]] = [
        {"text": GEMINI_PROMPT + f"Transcript: {safe_transcript or 'none (use the audio and images)'}"}
    ]
    parts.extend(media_parts)

    request_body = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.15,
            "responseMimeType": "application/json",
        },
    }

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(request_body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("error", {}).get("message", "")
        except Exception:  # noqa: BLE001
            message = ""
        raise LLMError(f"Gemini HTTP {exc.code}: {message[:300]}".strip()) from exc

    usage = raw.get("usageMetadata") if isinstance(raw.get("usageMetadata"), dict) else {}
    token_info: dict[str, int | None] = {
        "prompt_tokens": usage.get("promptTokenCount"),
        "candidates_tokens": usage.get("candidatesTokenCount"),
        "thoughts_tokens": usage.get("thoughtsTokenCount"),
        "total_tokens": usage.get("totalTokenCount"),
    }

    text = _response_text(raw)
    if not text:
        block = (raw.get("promptFeedback") or {}).get("blockReason")
        raise LLMError(f"Gemini returned no answer{f' (blocked: {block})' if block else ''}")
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    parsed = json.loads(text)
    return (parsed if isinstance(parsed, dict) else None), token_info


def llm_settings() -> tuple[str, str, str | None]:
    """(api_key, model, reason_disabled). The AI path is on whenever GEMINI_API_KEY is set,
    unless ENABLE_LLM_EXTRACTION=0."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    if os.getenv("ENABLE_LLM_EXTRACTION", "").strip() == "0":
        return api_key, model, "disabled (ENABLE_LLM_EXTRACTION=0)"
    if not api_key:
        return api_key, model, "no GEMINI_API_KEY set"
    return api_key, model, None


MAX_JOB_TITLE_LEN = 120


def _normalize_job_lines(raw_lines: Any) -> list[dict[str, Any]]:
    """Clean job lines from the LLM or the rules: ALL CAPS, short, numbered, no empty ones."""
    if not isinstance(raw_lines, list):
        return []
    lines: list[dict[str, Any]] = []
    for raw in raw_lines[:MAX_JOB_LINES]:
        if not isinstance(raw, dict):
            continue
        title = to_all_caps_or_none(raw.get("title"))
        complaint = to_all_caps_or_none(raw.get("customer_complaint"))
        if not title and not complaint:
            continue
        cause = to_all_caps_or_none(raw.get("cause"))
        correct = to_all_caps_or_none(raw.get("correct"))
        job_type = str(raw.get("job_type") or "general").strip().lower() or "general"
        lines.append({
            "line_no": len(lines) + 1,
            "job_type": re.sub(r"[^a-z0-9_]+", "_", job_type),
            "title": clamp_title(title or complaint, MAX_JOB_TITLE_LEN),
            "customer_complaint": _shorten_to_concise_phrase(complaint or title, max_words=7),
            "cause": _shorten_to_concise_phrase(cause, max_words=8) if cause else None,
            "correct": _shorten_to_concise_phrase(correct, max_words=MAX_CORRECT_WORDS) if correct else None,
        })
    return lines


def extract_workorder_enrichment(payload: dict[str, Any]) -> dict[str, Any]:
    """Fill in a v2 work order payload (see workorder_schema.py) in place:
    asset make/model/serial, workorder title, job_lines and extraction_meta (ALL CAPS)."""
    if not isinstance(payload, dict):
        return payload

    now_iso = datetime.now(timezone.utc).isoformat()
    workorder = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    payload["workorder"] = workorder
    workorder.pop("description", None)

    original_source_data = _build_original_source_data(payload, now_iso)
    workorder["original_source_data"] = original_source_data

    asset = payload.get("asset") if isinstance(payload.get("asset"), dict) else {}
    payload["asset"] = asset

    observations = payload.get("observations") if isinstance(payload.get("observations"), list) else []
    payload["observations"] = observations

    raw_transcript = payload.get("transcript") or ""
    if not raw_transcript:
        spoken = [
            _strip_urls_and_placeholders(obs.get("text") or "")
            for obs in observations
            if isinstance(obs, dict) and obs.get("source_type") in ("audio", "text")
        ]
        raw_transcript = " ".join(t for t in spoken if t)

    safe_transcript = _strip_urls_and_placeholders(redact_pii(str(raw_transcript).strip()))
    payload["transcript"] = redact_pii(str(raw_transcript).strip())

    api_key, model, disabled_reason = llm_settings()
    has_media = payload_has_media(payload)

    extracted: dict[str, Any] | None = None
    source = "rules"
    used_model = "deterministic-rules"
    fallback_reason: str | None = disabled_reason
    fetch_statuses: list[str] = []
    media_parts: list[dict[str, Any]] = []
    token_usage: dict[str, int | None] = {
        "prompt_tokens": None,
        "candidates_tokens": None,
        "thoughts_tokens": None,
        "total_tokens": None,
    }

    if disabled_reason is None:
        try:
            media_parts, fetch_statuses = _extract_media_parts(payload)
            llm_data, token_usage = _call_gemini_multimodal(
                safe_transcript=safe_transcript,
                media_parts=media_parts,
                api_key=api_key,
                model=model,
            )
            if llm_data:
                extracted = llm_data
                source = "gemini"
                used_model = model
            else:
                fallback_reason = "Gemini returned an empty answer"
        except LLMError as exc:
            fallback_reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - any LLM failure must fall back, never 500 the intake
            fallback_reason = f"Gemini call failed: {type(exc).__name__}"

    if not extracted:
        extracted = _deterministic_extract(safe_transcript)

    # Values the WMS/capture payload already provides are kept when extraction finds nothing.
    make_caps = to_all_caps_or_none(extracted.get("make")) or to_all_caps_or_none(asset.get("make"))
    model_caps = to_all_caps_or_none(extracted.get("model")) or to_all_caps_or_none(asset.get("model"))
    serial_caps = (
        to_all_caps_or_none(extracted.get("serial_number"))
        or to_all_caps_or_none(asset.get("serial_number"))
        or to_all_caps_or_none(asset.get("vin"))
    )

    job_lines = _normalize_job_lines(extracted.get("job_lines"))
    if not job_lines:
        # LLM answered without job_lines: one line from its single complaint/cause/correct.
        raw_complaint = to_all_caps_or_none(extracted.get("customer_complaint"))
        complaint_caps = _shorten_to_concise_phrase(raw_complaint or safe_transcript, max_words=7)
        cause_caps = to_all_caps_or_none(extracted.get("cause"))
        correct_caps = to_all_caps_or_none(extracted.get("correct"))
        job_lines = [{
            "line_no": 1,
            "job_type": "general",
            "title": clamp_title(extracted.get("workorder_title") or complaint_caps, MAX_JOB_TITLE_LEN),
            "customer_complaint": complaint_caps,
            "cause": _shorten_to_concise_phrase(cause_caps, max_words=6) if cause_caps else None,
            "correct": _shorten_to_concise_phrase(correct_caps, max_words=MAX_CORRECT_WORDS) if correct_caps else None,
        }]

    raw_title = workorder.get("title")
    if isinstance(raw_title, str) and _strip_urls_and_placeholders(raw_title.strip()):
        title_caps = clamp_title(redact_pii(raw_title.strip()), MAX_WO_TITLE_LEN)
    else:
        # The title always names the job lines, so it can never disagree with them.
        title_caps = clamp_title(", ".join(line["title"] for line in job_lines), MAX_WO_TITLE_LEN)

    asset["make"] = make_caps
    asset["model"] = model_caps
    asset["serial_number"] = serial_caps

    workorder["title"] = title_caps
    workorder["status"] = workorder.get("status") or "draft"
    workorder["workorder_draft_timestamp"] = now_iso

    payload["job_lines"] = job_lines

    for obs in observations:
        if isinstance(obs, dict):
            # Keep what was said/seen (redacted, ALL CAPS); the job lines hold the summary.
            text = re.sub(r"\s+", " ", redact_pii(str(obs.get("text") or ""))).strip()
            obs["text"] = text.upper() or None
            obs.pop("media_base64", None)

    # What still needs confirming: from the AI, plus any asset identity we could not get.
    missing = payload.get("missing_info") if isinstance(payload.get("missing_info"), list) else []
    llm_missing = extracted.get("missing_info") if isinstance(extracted.get("missing_info"), list) else []
    missing.extend(str(m).strip() for m in llm_missing if isinstance(m, str) and m.strip())
    if not serial_caps:
        missing.append(MISSING_SERIAL)
    if not make_caps or not model_caps:
        missing.append(MISSING_MAKE_MODEL)
    payload["missing_info"] = list(dict.fromkeys(missing))

    evidence = [
        {"source": str(e.get("source") or "").lower() or None, "finding": to_all_caps_or_none(e.get("finding"))}
        for e in (extracted.get("evidence") or [])
        if isinstance(e, dict) and e.get("finding")
    ]

    warnings: list[str] = []
    if source != "gemini" and has_media:
        warnings.append(
            "PHOTO/VIDEO/AUDIO WERE NOT ANALYSED (" + (fallback_reason or "AI unavailable").upper()
            + "). THE WORK ORDER IS BASED ON THE TRANSCRIPT ONLY."
        )
    if source != "gemini" and not safe_transcript:
        warnings.append("NO TRANSCRIPT AND NO AI: NOTHING TO EXTRACT JOBS FROM.")

    payload["extraction_meta"] = {
        "source": source,
        "model": used_model,
        "fallback_reason": fallback_reason if source != "gemini" else None,
        "media_analyzed": source == "gemini" and any("inline_data" in p for p in media_parts),
        "media_sent": fetch_statuses,
        "evidence": evidence,
        "warnings": warnings,
        "token": token_usage,
    }

    return payload
