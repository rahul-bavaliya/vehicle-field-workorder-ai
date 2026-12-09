import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

MAX_WO_TITLE_LEN = 200

PII_PATTERNS = [
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),  # emails
    re.compile(r"\b(?:\+?\d{1,2}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}\b"),  # phone numbers
]

DATA_URL_RE = re.compile(r"^data:(?P<mime>image/[a-zA-Z0-9+.-]+);base64,(?P<b64>.+)$", re.DOTALL)
VALID_SEVERITIES = {"low", "medium", "high", "critical"}


def redact_pii(text: str) -> str:
    if not isinstance(text, str):
        return ""
    redacted = text
    for pat in PII_PATTERNS:
        redacted = pat.sub("[REDACTED]", redacted)
    return redacted


def clamp_title(title: str, max_len: int = MAX_WO_TITLE_LEN) -> str:
    cleaned = re.sub(r"\s+", " ", (title or "")).strip()
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]
    truncated = cleaned[: max_len - 3].rsplit(" ", 1)[0].strip()
    return f"{truncated or cleaned[: max_len - 3]}..."


def format_all_caps_observation(
    complaint: str | None = None,
    cause: str | None = None,
    correction: str | None = None,
) -> str:
    c_val = redact_pii(complaint or "").strip().upper() or "UNSPECIFIED"
    u_val = redact_pii(cause or "").strip().upper() or "PENDING INSPECTION"
    r_val = redact_pii(correction or "").strip().upper() or "PENDING ACTION"
    return f"COMPLAINT: {c_val} | CAUSE: {u_val} | CORRECTION: {r_val}"


def infer_subsystem_and_parts(note: str) -> tuple[str | None, list[str]]:
    lowered = (note or "").lower()
    if any(k in lowered for k in ("mud", "clean", "wash", "cab", "track", "tracks", "undercarriage")):
        return "undercarriage_and_cab_cleaning", ["pressure wash tracks/undercarriage", "interior cab cleaning & inspection"]
    if any(k in lowered for k in ("coolant", "water pump", "radiator", "overheat", "belt", "tensioner", "ticking")):
        return "cooling_and_accessory_drive", ["water pump inspection", "serpentine belt / tensioner check"]
    if any(k in lowered for k in ("brake", "pad", "rotor", "caliper", "squeal", "grind")):
        return "brakes", ["brake pad / rotor inspection", "brake fluid check"]
    if any(k in lowered for k in ("battery", "alternator", "starter", "voltage", "fuse", "wiring")):
        return "electrical", ["battery load test", "alternator / charging check"]
    return None, []


def infer_fallback_identifiers(text: str) -> dict[str, str | None]:
    result: dict[str, str | None] = {
        "unit_number": None,
        "make": None,
        "model": None,
        "serial_number": None,
        "vin": None,
    }
    if not text:
        return result

    unit_match = re.search(r"\b(?:unit|asset)\s*#?\s*([A-Za-z0-9-]+)\b", text, re.IGNORECASE)
    if unit_match:
        result["unit_number"] = f"Unit {unit_match.group(1)}"

    if re.search(r"\b(?:john\s+deere|jd)\b", text, re.IGNORECASE):
        result["make"] = "John Deere"
    elif re.search(r"\bcaterpillar|cat\b", text, re.IGNORECASE):
        result["make"] = "Caterpillar"

    model_match = re.search(r"\b(135P|320\s*GC|F-?550)\b", text, re.IGNORECASE)
    if model_match:
        result["model"] = model_match.group(1).upper()

    serial_match = re.search(r"\b(?:serial(?:\s+number)?|s/n)\s*(?:is|:)?\s*([A-Z0-9]{8,20})\b", text, re.IGNORECASE)
    if serial_match:
        result["serial_number"] = serial_match.group(1).upper()

    vin_match = re.search(r"\b([A-HJ-NPR-Z0-9]{17})\b", text)
    if vin_match:
        result["vin"] = vin_match.group(1).upper()

    return result


def build_fallback_wo_title(
    asset: dict[str, Any],
    safe_symptom: str,
    observations: list[Any],
) -> str:
    prefix_parts = [p for p in [asset.get("make"), asset.get("model"), asset.get("unit_number")] if p]
    prefix = " ".join(prefix_parts) or "Draft Inspection"
    obs_texts = [
        redact_pii(o.get("observation", "")).strip()
        for o in observations
        if isinstance(o, dict)
        and o.get("source_type") != "image"
        and isinstance(o.get("observation"), str)
        and o.get("observation").strip()
    ]
    focus = safe_symptom or (obs_texts[0] if obs_texts else "Field capture")
    return clamp_title(f"{prefix} - {focus}", MAX_WO_TITLE_LEN)


def _extract_media_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    ctx = payload.get("context_memory")
    if not isinstance(ctx, dict):
        return []
    observations = ctx.get("observations")
    if not isinstance(observations, list):
        return []

    media_parts: list[dict[str, Any]] = []
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        raw_b64 = obs.get("photo_base64")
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
        else:
            media_parts.append({
                "inline_data": {
                    "mime_type": "image/jpeg",
                    "data": raw_b64.strip(),
                }
            })
        if len(media_parts) >= 5:
            break
    return media_parts


def _call_gemini_multimodal(
    safe_transcript: str,
    obs_summary: str,
    media_parts: list[dict[str, Any]],
    api_key: str,
    model: str,
) -> dict[str, Any] | None:
    prompt = (
        "You are an automated fleet and heavy-equipment workorder intake assistant. "
        "The technician only provided Photo, Video frames, and/or Audio Transcript. "
        "Automatically extract all available workorder and asset fields from the visual evidence and transcript. "
        "Only populate make, model, serial_number, vin, or unit_number if clearly visible or stated; otherwise return null. "
        f"Generate a single combined 'workorder_title' strictly <= {MAX_WO_TITLE_LEN} characters. "
        "Also break observations into 'complaint', 'cause', and 'correction' strings (all caps in final output). "
        "Return ONLY valid JSON with these exact keys:\n"
        '{\n'
        '  "unit_number": "unit/asset ID or null",\n'
        '  "make": "manufacturer name or null",\n'
        '  "model": "model number/name or null",\n'
        '  "serial_number": "serial number or null",\n'
        '  "vin": "17-char VIN if visible/stated or null",\n'
        '  "severity": "low | medium | high | critical",\n'
        '  "subsystem": "short snake_case subsystem name",\n'
        '  "primary_symptom": "concise summary of issue or inspection task",\n'
        '  "workorder_title": "single combined workorder title/summary <= 200 chars",\n'
        '  "complaint": "reported issue or symptom",\n'
        '  "cause": "observed or inferred root cause / condition",\n'
        '  "correction": "recommended or performed repair/cleaning/inspection action",\n'
        '  "visual_finding": "concise description of what is visible in the photo/video frames or null",\n'
        '  "suggested_parts": ["action or part 1", "action or part 2"],\n'
        '  "missing_info": ["specific follow-up detail needed"]\n'
        '}\n'
        f"Audio Transcript / Notes: {safe_transcript or 'none'}\n"
        f"Capture Observations: {obs_summary or 'none'}"
    )

    parts: list[dict[str, Any]] = [{"text": prompt}]
    parts.extend(media_parts)

    request_body = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.2,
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

    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    candidates = raw.get("candidates") or []
    if not candidates:
        return None
    content_parts = candidates[0].get("content", {}).get("parts") or []
    if not content_parts or "text" not in content_parts[0]:
        return None

    parsed = json.loads(content_parts[0]["text"])
    return parsed if isinstance(parsed, dict) else None


def extract_workorder_enrichment(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Automatically extracts asset fields, severity, subsystem, ALL CAPS observations
    (COMPLAINT / CAUSE / CORRECTION), and a single <= 200 char workorder title.
    """
    if not isinstance(payload, dict):
        return payload

    workorder = payload.get("workorder")
    if not isinstance(workorder, dict):
        workorder = {}
        payload["workorder"] = workorder
    workorder.pop("description", None)

    asset = payload.get("asset")
    if not isinstance(asset, dict):
        asset = {}
        payload["asset"] = asset

    summary = payload.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        payload["summary"] = summary

    ctx = payload.get("context_memory")
    if not isinstance(ctx, dict):
        ctx = {}
        payload["context_memory"] = ctx

    observations = ctx.get("observations")
    if not isinstance(observations, list):
        observations = []

    raw_symptom = summary.get("primary_symptom")
    transcript_pieces: list[str] = []
    if isinstance(raw_symptom, str) and raw_symptom.strip():
        transcript_pieces.append(raw_symptom.strip())

    obs_lines: list[str] = []
    for obs in observations:
        if isinstance(obs, dict):
            if isinstance(obs.get("observation"), str):
                obs["observation"] = redact_pii(obs["observation"])
            if obs.get("observation"):
                obs_lines.append(f"[{obs.get('source_type', 'capture')}] {obs['observation']}")
                if obs.get("source_type") in ("audio", "text") and obs["observation"] not in transcript_pieces:
                    transcript_pieces.append(obs["observation"])

    safe_transcript = redact_pii(" ".join(transcript_pieces).strip())
    summary["primary_symptom"] = safe_transcript or "Field inspection capture from media"

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    enabled = os.getenv("ENABLE_LLM_EXTRACTION", "0").strip() == "1"
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

    llm_result: dict[str, Any] | None = None
    if enabled and api_key:
        try:
            media_parts = _extract_media_parts(payload)
            llm_result = _call_gemini_multimodal(
                safe_transcript=safe_transcript,
                obs_summary="; ".join(obs_lines),
                media_parts=media_parts,
                api_key=api_key,
                model=model,
            )
            summary["extraction_source"] = f"gemini:{model}"
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, KeyError) as exc:
            summary["extraction_source"] = f"fallback_after_error:{type(exc).__name__}"

    if llm_result:
        for field in ("unit_number", "make", "model", "serial_number", "vin"):
            val = llm_result.get(field)
            if not asset.get(field) and isinstance(val, str) and val.strip() and val.strip().lower() != "null":
                asset[field] = redact_pii(val.strip())

        sev = str(llm_result.get("severity") or "").strip().lower()
        if sev in VALID_SEVERITIES:
            summary["severity"] = sev
            workorder["priority"] = sev

        if isinstance(llm_result.get("primary_symptom"), str) and llm_result["primary_symptom"].strip():
            summary["primary_symptom"] = redact_pii(llm_result["primary_symptom"].strip())

        if isinstance(llm_result.get("subsystem"), str) and llm_result["subsystem"].strip():
            summary["subsystem"] = llm_result["subsystem"].strip()

        parts = llm_result.get("suggested_parts")
        if isinstance(parts, list):
            summary["suggested_parts"] = [str(p).strip() for p in parts if str(p).strip()]

        llm_missing = llm_result.get("missing_info")
        if isinstance(llm_missing, list):
            existing_missing = ctx.get("missing_info") if isinstance(ctx.get("missing_info"), list) else []
            cleaned_missing = [redact_pii(str(m).strip()) for m in llm_missing if str(m).strip()]
            ctx["missing_info"] = list(dict.fromkeys(existing_missing + cleaned_missing))
    else:
        summary.setdefault("extraction_source", "deterministic_fallback")
        fallback_ids = infer_fallback_identifiers(safe_transcript)
        for field, val in fallback_ids.items():
            if not asset.get(field) and val:
                asset[field] = val

        if not summary.get("severity"):
            summary["severity"] = "medium"
        workorder.setdefault("priority", summary["severity"])

        inferred_subsystem, inferred_parts = infer_subsystem_and_parts(safe_transcript)
        if not summary.get("subsystem") and inferred_subsystem:
            summary["subsystem"] = inferred_subsystem
        existing_parts = summary.get("suggested_parts")
        if (not isinstance(existing_parts, list) or len(existing_parts) == 0) and inferred_parts:
            summary["suggested_parts"] = inferred_parts

    if not asset.get("asset_id"):
        seed = asset.get("unit_number") or asset.get("serial_number") or asset.get("vin") or "unknown"
        slug = re.sub(r"[^a-z0-9]+", "-", str(seed).lower()).strip("-") or "unknown"
        asset["asset_id"] = f"veh-{slug}"

    asset["make_model_year"] = " ".join(p for p in [asset.get("make"), asset.get("model")] if p) or None

    # Format observations in ALL CAPS with COMPLAINT, CAUSE, and CORRECTION
    complaint_text = (
        (llm_result.get("complaint") if isinstance(llm_result, dict) else None)
        or summary.get("primary_symptom")
        or safe_transcript
    )
    cause_text = (
        (llm_result.get("cause") if isinstance(llm_result, dict) else None)
        or (llm_result.get("visual_finding") if isinstance(llm_result, dict) else None)
        or summary.get("subsystem")
    )
    parts_list = summary.get("suggested_parts") if isinstance(summary.get("suggested_parts"), list) else []
    correction_text = (
        (llm_result.get("correction") if isinstance(llm_result, dict) else None)
        or (", ".join(parts_list) if parts_list else None)
    )
    caps_obs = format_all_caps_observation(complaint_text, cause_text, correction_text)

    for obs in observations:
        if isinstance(obs, dict):
            obs["subject"] = (asset.get("unit_number") or asset.get("asset_id") or "ASSET").upper()
            obs["observation"] = caps_obs

    # Single combined workorder_title <= 200 chars
    raw_title = workorder.get("title")
    title_blank = not isinstance(raw_title, str) or not raw_title.strip()
    if title_blank:
        llm_title = llm_result.get("workorder_title") if isinstance(llm_result, dict) else None
        if isinstance(llm_title, str) and llm_title.strip():
            workorder["title"] = clamp_title(redact_pii(llm_title.strip()), MAX_WO_TITLE_LEN)
        else:
            workorder["title"] = build_fallback_wo_title(asset, summary["primary_symptom"], observations)
    else:
        workorder["title"] = clamp_title(redact_pii(raw_title.strip()), MAX_WO_TITLE_LEN)

    return payload