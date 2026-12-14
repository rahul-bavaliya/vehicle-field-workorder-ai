import base64
import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from typing import Any

MAX_WO_TITLE_LEN = 200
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
    workorder = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    # Preserve if already recorded on an earlier update
    if isinstance(workorder.get("original_source_data"), dict) and workorder["original_source_data"]:
        return workorder["original_source_data"]

    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    ctx = payload.get("context_memory") if isinstance(payload.get("context_memory"), dict) else {}
    media_inputs = payload.get("media_inputs") if isinstance(payload.get("media_inputs"), dict) else {}
    raw_obs = ctx.get("observations") if isinstance(ctx.get("observations"), list) else []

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
            "raw_text": redact_pii(str(obs.get("observation") or "")).strip() or None,
            "observed_at": obs.get("observed_at") or captured_at,
        })

    raw_transcript = redact_pii(str(summary.get("primary_symptom") or "")).strip() or None

    return {
        "captured_at": captured_at,
        "schema_version": payload.get("schema_version") or "1.0.0",
        "transcript": raw_transcript,
        "media_urls": {
            "video_url": media_inputs.get("video_url"),
            "audio_url": media_inputs.get("audio_url"),
            "image_url": media_inputs.get("image_url"),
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


def _extract_media_parts(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    media_parts: list[dict[str, Any]] = []
    fetch_statuses: list[str] = []
    media_inputs = payload.get("media_inputs") if isinstance(payload.get("media_inputs"), dict) else {}

    for key, prefix, fallback_mime in (
        ("image_url", "image/", "image/jpeg"),
        ("audio_url", "audio/", "audio/mp3"),
        ("video_url", "video/", "video/mp4"),
    ):
        link = media_inputs.get(key)
        if isinstance(link, str) and link.strip():
            part, status = _fetch_remote_media_part(link.strip(), prefix, fallback_mime)
            fetch_statuses.append(f"{key}:{status}")
            if part:
                media_parts.append(part)

    ctx = payload.get("context_memory") if isinstance(payload.get("context_memory"), dict) else {}
    observations = ctx.get("observations") if isinstance(ctx.get("observations"), list) else []
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        for b64_key, fallback_mime in (("media_base64", "application/octet-stream"), ("photo_base64", "image/jpeg")):
            raw_b64 = obs.get(b64_key)
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                continue
            match = DATA_URL_RE.match(raw_b64.strip())
            if match:
                media_parts.append({
                    "inline_data": {
                        "mime_type": match.group("mime"),
                        "data": match.group("b64"),
                    }
                })
                fetch_statuses.append(f"{obs.get('obs_id', 'obs')}:inline({match.group('mime')})")
            else:
                media_parts.append({
                    "inline_data": {
                        "mime_type": fallback_mime,
                        "data": raw_b64.strip(),
                    }
                })
                fetch_statuses.append(f"{obs.get('obs_id', 'obs')}:inline({fallback_mime})")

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

    def add(job_type: str, index: int, line: dict[str, Any]) -> None:
        if job_type not in found:
            found[job_type] = {"job_type": job_type, "_index": index, **line}

    for idx, clause in enumerate(clauses):
        low = clause.lower()
        is_cab = "cab" in low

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
            })

        if "track" in low and _has(low, ("remov", "replace", "install")):
            add("track_service", idx, {
                "title": "SKID STEER TRACK REMOVAL",
                "customer_complaint": "SKID STEER TRACK REMOVAL NEEDED",
                "cause": None,
                "correct": "SKID STEER TRACK REMOVAL",
            })
        elif not is_cab and _has(low, ("mud", "wash", "clean", "debris", "dirty")):
            add("machine_wash", idx, {
                "title": "EQUIPMENT CLEANING & WASH",
                "customer_complaint": "MUD AND DEBRIS BUILDUP",
                "cause": None,
                "correct": "WASH AND CLEAN MACHINE",
            })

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
    for job_type, keywords in cause_map.items():
        if job_type in found:
            sentence = _sentence_with_keyword(text, keywords)
            if sentence and "cab" not in sentence.lower():
                found[job_type]["cause"] = _shorten_to_concise_phrase(sentence, max_words=6)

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


def _call_gemini_multimodal(
    safe_transcript: str,
    media_parts: list[dict[str, Any]],
    api_key: str,
    model: str,
) -> tuple[dict[str, Any] | None, dict[str, int | None]]:
    prompt = (
        "You are a heavy-equipment and vehicle field workorder intake extractor. "
        "Analyze the transcript and attached media files/frames/audio. "
        "Return ONLY valid JSON with these exact keys:\n"
        "{\n"
        '  "make": "manufacturer name in ALL CAPS or null",\n'
        '  "model": "model name/number in ALL CAPS or null",\n'
        '  "serial_number": "serial number in ALL CAPS or null",\n'
        f'  "workorder_title": "short job/issue title in ALL CAPS <= {MAX_WO_TITLE_LEN} chars; DO NOT include make or model",\n'
        '  "customer_complaint": "short complaint/problem statement ONLY (not the full conversation/transcript) in ALL CAPS",\n'
        '  "cause": "short root cause in ALL CAPS only if found/stated, otherwise null",\n'
        '  "correct": "short repair/removal/cleaning action in ALL CAPS only if stated/known, otherwise null",\n'
        '  "job_lines": [ one object PER SEPARATE JOB the technician asks for (e.g. wash machine, inspection, clean cab), '
        'in the order mentioned: { "job_type": "machine_wash|inspection|cab_cleaning|track_service|repair|general", '
        '"title": "ALL CAPS short job title", "customer_complaint": "ALL CAPS", "cause": "ALL CAPS or null", '
        '"correct": "ALL CAPS action or null" } ]\n'
        "}\n"
        "Rules: Keep customer_complaint brief and focused on the issue, not the entire transcript. "
        "Never merge different jobs into one job line. "
        "Do NOT include make or model in workorder_title. Use null if unknown.\n"
        f"Transcript: {safe_transcript or 'none'}"
    )

    parts: list[dict[str, Any]] = [{"text": prompt}]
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

    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    usage = raw.get("usageMetadata") if isinstance(raw.get("usageMetadata"), dict) else {}
    token_info: dict[str, int | None] = {
        "prompt_tokens": usage.get("promptTokenCount"),
        "candidates_tokens": usage.get("candidatesTokenCount"),
        "thoughts_tokens": usage.get("thoughtsTokenCount"),
        "total_tokens": usage.get("totalTokenCount"),
    }

    candidates = raw.get("candidates") or []
    if not candidates:
        return None, token_info
    content_parts = candidates[0].get("content", {}).get("parts") or []
    if not content_parts or "text" not in content_parts[0]:
        return None, token_info

    parsed = json.loads(content_parts[0]["text"])
    return (parsed if isinstance(parsed, dict) else None), token_info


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
            "cause": _shorten_to_concise_phrase(cause, max_words=6) if cause else None,
            "correct": _shorten_to_concise_phrase(correct, max_words=MAX_CORRECT_WORDS) if correct else None,
        })
    return lines


def extract_workorder_enrichment(payload: dict[str, Any]) -> dict[str, Any]:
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

    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    payload["summary"] = summary

    ctx = payload.get("context_memory") if isinstance(payload.get("context_memory"), dict) else {}
    payload["context_memory"] = ctx
    observations = ctx.get("observations") if isinstance(ctx.get("observations"), list) else []

    raw_transcript = summary.get("primary_symptom") or ""
    if not raw_transcript:
        audio_texts = [
            _strip_urls_and_placeholders(obs.get("observation", ""))
            for obs in observations
            if isinstance(obs, dict) and obs.get("source_type") in ("audio", "text") and obs.get("observation")
        ]
        raw_transcript = " ".join(t for t in audio_texts if t)

    safe_transcript = _strip_urls_and_placeholders(redact_pii(str(raw_transcript).strip()))

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    enabled = os.getenv("ENABLE_LLM_EXTRACTION", "0").strip() == "1"
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

    extracted: dict[str, Any] | None = None
    source = "deterministic_fallback"
    used_model = "deterministic-rules"
    fetch_statuses: list[str] = []
    token_usage: dict[str, int | None] = {
        "prompt_tokens": None,
        "candidates_tokens": None,
        "thoughts_tokens": None,
        "total_tokens": None,
    }

    if enabled and api_key:
        used_model = model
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
            else:
                source = "fallback_after_error:EmptyResponse"
        except Exception as exc:  # noqa: BLE001 - any LLM failure must fall back, never 500 the intake
            source = f"fallback_after_error:{type(exc).__name__}"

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

    raw_complaint = to_all_caps_or_none(extracted.get("customer_complaint"))
    complaint_caps = (
        _shorten_to_concise_phrase(raw_complaint, max_words=7)
        if raw_complaint
        else _shorten_to_concise_phrase(safe_transcript, max_words=7)
    )

    cause_caps = to_all_caps_or_none(extracted.get("cause"))
    if cause_caps:
        cause_caps = _shorten_to_concise_phrase(cause_caps, max_words=6)

    correct_caps = to_all_caps_or_none(extracted.get("correct"))
    if correct_caps:
        correct_caps = _shorten_to_concise_phrase(correct_caps, max_words=6)

    job_lines = _normalize_job_lines(extracted.get("job_lines"))
    if not job_lines:
        job_lines = [{
            "line_no": 1,
            "job_type": "general",
            "title": clamp_title(extracted.get("workorder_title") or complaint_caps, MAX_JOB_TITLE_LEN),
            "customer_complaint": complaint_caps,
            "cause": cause_caps,
            "correct": correct_caps,
        }]
    if len(job_lines) > 1:
        # Several jobs in one conversation: the header summarises all of them,
        # each job keeps its own complaint/cause/correction in job_lines.
        complaint_caps = "; ".join(line["customer_complaint"] for line in job_lines if line["customer_complaint"])
        cause_caps = "; ".join(line["cause"] for line in job_lines if line["cause"]) or None
        correct_caps = "; ".join(line["correct"] for line in job_lines if line["correct"]) or None
        extracted["workorder_title"] = ", ".join(line["title"] for line in job_lines)

    raw_title = workorder.get("title")
    if isinstance(raw_title, str) and _strip_urls_and_placeholders(raw_title.strip()):
        title_caps = clamp_title(redact_pii(raw_title.strip()), MAX_WO_TITLE_LEN)
    else:
        candidate_title = extracted.get("workorder_title") or complaint_caps
        title_caps = clamp_title(candidate_title, MAX_WO_TITLE_LEN)

    asset["make"] = make_caps
    asset["model"] = model_caps
    asset["serial_number"] = serial_caps
    asset["make_model_year"] = (
        " ".join(p for p in [make_caps, model_caps] if p)
        or to_all_caps_or_none(asset.get("make_model_year"))
    )

    workorder["title"] = title_caps
    workorder["status"] = workorder.get("status") or "draft"
    workorder["workorder_draft_timestamp"] = now_iso

    summary["primary_symptom"] = complaint_caps
    summary["customer_complaint"] = complaint_caps
    summary["cause"] = cause_caps
    summary["correct"] = correct_caps
    summary["job_lines"] = job_lines

    obs_parts = [f"CUSTOMER COMPLAINT: {complaint_caps}"]
    if cause_caps:
        obs_parts.append(f"CAUSE: {cause_caps}")
    if correct_caps:
        obs_parts.append(f"CORRECT: {correct_caps}")
    formatted_obs = " | ".join(obs_parts)

    for obs in observations:
        if isinstance(obs, dict):
            obs["subject"] = (make_caps or model_caps or serial_caps or "ASSET").upper()
            obs["observation"] = formatted_obs
            obs.pop("media_base64", None)

    payload["workorder_draft_timestamp"] = now_iso
    payload["draft_memory"] = {
        "workorder_id": workorder.get("workorder_id"),
        "draft_timestamp": now_iso,
        "make": make_caps,
        "model": model_caps,
        "serial_number": serial_caps,
        "workorder_title": title_caps,
        "customer_complaint": complaint_caps,
        "cause": cause_caps,
        "correct": correct_caps,
        "job_lines": job_lines,
        "original_source_data": original_source_data,
        "observation_count": len(observations),
    }
    payload["extraction_meta"] = {
        "source": source,
        "model": used_model,
        "token": token_usage,
        "media_fetch": fetch_statuses,
    }

    return payload