"""Turn a v2 capture payload into a draft work order: AI first, rules as fallback."""
from datetime import datetime, timezone
import re
from typing import Any

from app.extraction import gemini, media
from app.extraction.rules import MAX_CORRECT_WORDS, MAX_JOB_LINES, extract_with_rules
from app.extraction.text import (
    MAX_WO_TITLE_LEN,
    clamp_title,
    redact_pii,
    shorten_phrase,
    strip_urls_and_placeholders,
    to_all_caps_or_none,
)


MISSING_SERIAL = "SERIAL NUMBER NOT CAPTURED: READ THE SERIAL/PIN PLATE"

MISSING_MAKE_MODEL = "MAKE/MODEL NOT IDENTIFIED: CAPTURE THE MODEL DECAL"

MAX_JOB_TITLE_LEN = 120

def build_original_source_data(payload: dict[str, Any], captured_at: str) -> dict[str, Any]:
    """Snapshot of what was captured, before extraction rewrites anything (PII redacted)."""
    workorder = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    # Preserve if already recorded on an earlier update
    if isinstance(workorder.get("original_source_data"), dict) and workorder["original_source_data"]:
        return workorder["original_source_data"]

    media_urls = payload.get("media") if isinstance(payload.get("media"), dict) else {}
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
            "video_url": media_urls.get("video_url"),
            "audio_url": media_urls.get("audio_url"),
            "image_url": media_urls.get("image_url"),
        },
        "sources": source_items,
    }

def normalize_job_lines(raw_lines: Any) -> list[dict[str, Any]]:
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
            "customer_complaint": shorten_phrase(complaint or title, max_words=7),
            "cause": shorten_phrase(cause, max_words=8) if cause else None,
            "correct": shorten_phrase(correct, max_words=MAX_CORRECT_WORDS) if correct else None,
        })
    return lines

_ASSET_PREFIX = r"(?:(?:MACHINE|EQUIPMENT|ASSET|UNIT|VEHICLE)\s+)?"
_BARE_SERIAL_RE = re.compile(
    rf"^{_ASSET_PREFIX}(?:SERIAL(?:\s+(?:NUMBER|NO))?|PIN|VIN|S/N)"
    r"(?:\s*(?:/|OR|AND)\s*(?:SERIAL(?:\s+NUMBER)?|PIN|VIN))?(?:\s+(?:PLATE|NUMBER))?$"
)
_BARE_MAKE_MODEL_RE = re.compile(
    rf"^{_ASSET_PREFIX}(?:MAKE|MODEL|MANUFACTURER|BRAND)"
    r"(?:\s*(?:/|AND|&|,)?\s*(?:MAKE|MODEL|MANUFACTURER|BRAND))?(?:\s+NUMBER)?$"
)


def dedupe_missing_info(items: list[str], has_serial: bool, has_make_model: bool) -> list[str]:
    """One entry per missing thing: bare "MAKE" / "MODEL" / "SERIAL NUMBER" from the AI fold into
    the standard asset entries, and are dropped once the asset identity is known."""
    out: dict[str, str] = {}
    for item in items:
        text = re.sub(r"\s+", " ", str(item or "")).strip()
        key = re.sub(r"[.:;!]+$", "", text).strip().upper()
        if not key:
            continue
        if key == MISSING_SERIAL or _BARE_SERIAL_RE.match(key):
            if has_serial:
                continue
            key, text = MISSING_SERIAL, MISSING_SERIAL
        elif key == MISSING_MAKE_MODEL or _BARE_MAKE_MODEL_RE.match(key):
            if has_make_model:
                continue
            key, text = MISSING_MAKE_MODEL, MISSING_MAKE_MODEL
        out.setdefault(key, text)
    # The standard asset entries go last, after the job-specific questions.
    ordered = [v for k, v in out.items() if k not in (MISSING_SERIAL, MISSING_MAKE_MODEL)]
    ordered += [v for k, v in out.items() if k in (MISSING_SERIAL, MISSING_MAKE_MODEL)]
    return ordered


_LINK_STATUS_RE = re.compile(r"^(image_url|audio_url|video_url):(.+):([a-z_]+(?:\([^)]*\))?)$")
_LINK_PROBLEMS = {
    "invalid_url_scheme": "IT IS NOT AN HTTP(S) LINK",
    "youtube_link_without_video_id": "NO YOUTUBE VIDEO ID FOUND IN THE LINK",
    "non_media_content_type": "THE LINK OPENS A WEB PAGE, NOT A MEDIA FILE",
    "empty_response": "THE LINK RETURNED NOTHING",
    "exceeds_inline_size_limit": "THE FILE IS TOO LARGE TO SEND (15 MB MAX)",
    "fetch_failed": "THE FILE COULD NOT BE DOWNLOADED",
    "skipped_request_size_limit": "THE REQUEST WAS ALREADY AT ITS SIZE LIMIT",
}


def _unusable_link_warnings(fetch_statuses: list[str]) -> list[str]:
    warnings = []
    for status in fetch_statuses:
        match = _LINK_STATUS_RE.match(status)
        if not match:
            continue
        kind, url, code = match.group(1), match.group(2), match.group(3).split("(", 1)[0]
        problem = _LINK_PROBLEMS.get(code)
        if problem:
            warnings.append(
                f"{kind.replace('_url', '').upper()} LINK NOT ANALYSED: {problem}. "
                "UPLOAD THE FILE, OR USE A DIRECT .MP4/.JPG LINK OR A PUBLIC YOUTUBE LINK. "
                f"({url})"
            )
    return warnings


def _without_link_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop file_data parts and the text label in front of each."""
    out: list[dict[str, Any]] = []
    for part in parts:
        if media.is_link_part(part):
            if out and "text" in out[-1]:
                out.pop()
            continue
        out.append(part)
    return out


def extract_workorder_enrichment(payload: dict[str, Any]) -> dict[str, Any]:
    """Fill in a v2 work order payload (see app/schema.py) in place:
    asset make/model/serial, workorder title, job_lines and extraction_meta (ALL CAPS)."""
    if not isinstance(payload, dict):
        return payload

    now_iso = datetime.now(timezone.utc).isoformat()
    workorder = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    payload["workorder"] = workorder
    workorder.pop("description", None)

    original_source_data = build_original_source_data(payload, now_iso)
    workorder["original_source_data"] = original_source_data

    asset = payload.get("asset") if isinstance(payload.get("asset"), dict) else {}
    payload["asset"] = asset

    observations = payload.get("observations") if isinstance(payload.get("observations"), list) else []
    payload["observations"] = observations

    raw_transcript = payload.get("transcript") or ""
    if not raw_transcript:
        spoken = [
            strip_urls_and_placeholders(obs.get("text") or "")
            for obs in observations
            if isinstance(obs, dict) and obs.get("source_type") in ("audio", "text")
        ]
        raw_transcript = " ".join(t for t in spoken if t)

    safe_transcript = strip_urls_and_placeholders(redact_pii(str(raw_transcript).strip()))
    payload["transcript"] = redact_pii(str(raw_transcript).strip())

    api_key, model, disabled_reason = gemini.llm_settings()
    has_media = media.payload_has_media(payload)
    capture_type = workorder.get("capture_type")
    capture_context = payload.get("capture_context") if isinstance(payload.get("capture_context"), str) else None

    extracted: dict[str, Any] | None = None
    source = "rules"
    used_model = "deterministic-rules"
    fallback_reason: str | None = disabled_reason
    fetch_statuses: list[str] = []
    media_parts: list[dict[str, Any]] = []
    link_warnings: list[str] = []
    token_usage: dict[str, int | None] = {
        "prompt_tokens": None,
        "candidates_tokens": None,
        "thoughts_tokens": None,
        "total_tokens": None,
    }

    if disabled_reason is None:
        try:
            media_parts, fetch_statuses = media.build_media_parts(payload)
            try:
                llm_data, token_usage = gemini.call_gemini(
                    safe_transcript=safe_transcript,
                    media_parts=media_parts,
                    api_key=api_key,
                    model=model,
                    capture_type=capture_type,
                    context=capture_context,
                )
            except gemini.LLMError as exc:
                if not any(media.is_link_part(p) for p in media_parts):
                    raise
                # A link Gemini can't open (private/age-restricted YouTube video, ...) should not
                # cost the photos, recordings and transcript: try once more without links.
                link_warnings.append(f"VIDEO LINK COULD NOT BE READ BY GEMINI ({exc}).".upper())
                media_parts = _without_link_parts(media_parts)
                llm_data, token_usage = gemini.call_gemini(
                    safe_transcript=safe_transcript,
                    media_parts=media_parts,
                    api_key=api_key,
                    model=model,
                    capture_type=capture_type,
                    context=capture_context,
                )
            if llm_data:
                extracted = llm_data
                source = "gemini"
                used_model = model
            else:
                fallback_reason = "Gemini returned an empty answer"
        except gemini.LLMError as exc:
            fallback_reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - any LLM failure must fall back, never 500 the intake
            fallback_reason = f"Gemini call failed: {type(exc).__name__}"

    if not extracted:
        extracted = extract_with_rules(safe_transcript)

    # Values the WMS/capture payload already provides are kept when extraction finds nothing.
    make_caps = to_all_caps_or_none(extracted.get("make")) or to_all_caps_or_none(asset.get("make"))
    model_caps = to_all_caps_or_none(extracted.get("model")) or to_all_caps_or_none(asset.get("model"))
    serial_caps = (
        to_all_caps_or_none(extracted.get("serial_number"))
        or to_all_caps_or_none(asset.get("serial_number"))
        or to_all_caps_or_none(asset.get("vin"))
    )

    job_lines = normalize_job_lines(extracted.get("job_lines"))
    if not job_lines:
        # LLM answered without job_lines: one line from its single complaint/cause/correct.
        raw_complaint = to_all_caps_or_none(extracted.get("customer_complaint"))
        complaint_caps = shorten_phrase(raw_complaint or safe_transcript, max_words=7)
        cause_caps = to_all_caps_or_none(extracted.get("cause"))
        correct_caps = to_all_caps_or_none(extracted.get("correct"))
        job_lines = [{
            "line_no": 1,
            "job_type": "general",
            "title": clamp_title(extracted.get("workorder_title") or complaint_caps, MAX_JOB_TITLE_LEN),
            "customer_complaint": complaint_caps,
            "cause": shorten_phrase(cause_caps, max_words=6) if cause_caps else None,
            "correct": shorten_phrase(correct_caps, max_words=MAX_CORRECT_WORDS) if correct_caps else None,
        }]

    raw_title = workorder.get("title")
    if isinstance(raw_title, str) and strip_urls_and_placeholders(raw_title.strip()):
        title_caps = clamp_title(redact_pii(raw_title.strip()), MAX_WO_TITLE_LEN)
    else:
        # The title always names the job lines, so it can never disagree with them.
        title_caps = clamp_title(", ".join(line["title"] for line in job_lines), MAX_WO_TITLE_LEN)

    asset["make"] = make_caps
    asset["model"] = model_caps
    asset["serial_number"] = serial_caps

    workorder["title"] = title_caps
    workorder["status"] = workorder.get("status") or "draft"

    # Phone calls: summary, location and urgency (which sets the priority).
    call = extracted.get("call") if capture_type == "phone_call" and isinstance(extracted.get("call"), dict) else None
    if call:
        details = {
            key: to_all_caps_or_none(redact_pii(str(call.get(key)))) if call.get(key) else None
            for key in ("summary", "location", "urgency", "requested_date", "unit_number")
        }
        payload["call_details"] = details
        priority = {"DOWN": "high", "SOON": "medium", "ROUTINE": "low"}.get(details.get("urgency") or "")
        if priority:
            workorder["priority"] = priority
        if details.get("unit_number") and not asset.get("unit_number"):
            asset["unit_number"] = details["unit_number"]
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
    payload["missing_info"] = dedupe_missing_info(
        missing, has_serial=bool(serial_caps), has_make_model=bool(make_caps and model_caps)
    )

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
    warnings.extend(link_warnings)
    warnings.extend(str(w).upper() for w in payload.pop("capture_warnings", None) or [] if w)
    audio_quality = str(extracted.get("audio_quality") or "").strip().lower() or None
    if audio_quality not in ("good", "noisy", "unusable"):
        audio_quality = None
    if audio_quality == "noisy":
        warnings.append("THE AUDIO WAS NOISY: CHECK EVERY JOB LINE AND NUMBER BEFORE CONFIRMING.")
    elif audio_quality == "unusable":
        warnings.append("THE SPEECH COULD NOT BE UNDERSTOOD: RECORD AGAIN CLOSER TO THE PHONE OR TYPE THE JOBS.")
    if source == "gemini":
        warnings.extend(_unusable_link_warnings(fetch_statuses))
    if source != "gemini" and not safe_transcript:
        warnings.append("NO TRANSCRIPT AND NO AI: NOTHING TO EXTRACT JOBS FROM.")

    payload.pop("live_media", None)  # analysed above; too large to keep on the work order
    payload.pop("capture_context", None)

    payload["extraction_meta"] = {
        "source": source,
        "model": used_model,
        "fallback_reason": fallback_reason if source != "gemini" else None,
        "media_analyzed": source == "gemini" and any(media.is_media_part(p) for p in media_parts),
        "media_sent": fetch_statuses,
        "evidence": evidence,
        "warnings": warnings,
        "token": token_usage,
        "audio_quality": audio_quality,
        "capture_type": capture_type or "field",
    }

    return payload
