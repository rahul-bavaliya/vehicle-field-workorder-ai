import os
import re
from typing import Any

PII_PATTERNS = [
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),  # emails
    re.compile(r"\b(?:\+?\d{1,2}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}\b"),  # phone numbers
]


def redact_pii(text: str) -> str:
    if not isinstance(text, str):
        return ""
    redacted = text
    for pat in PII_PATTERNS:
        redacted = pat.sub("[REDACTED]", redacted)
    return redacted


def infer_subsystem_and_parts(note: str) -> tuple[str | None, list[str]]:
    lowered = (note or "").lower()
    if any(k in lowered for k in ("coolant", "water pump", "radiator", "overheat", "belt", "tensioner", "ticking")):
        return "cooling_and_accessory_drive", ["water pump inspection", "serpentine belt / tensioner check"]
    if any(k in lowered for k in ("brake", "pad", "rotor", "caliper", "squeal", "grind")):
        return "brakes", ["brake pad / rotor inspection", "brake fluid check"]
    if any(k in lowered for k in ("battery", "alternator", "starter", "voltage", "fuse", "wiring")):
        return "electrical", ["battery load test", "alternator / charging check"]
    return None, []


def extract_workorder_enrichment(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Enriches workorder summary fields with PII redaction and deterministic fallback.
    Safe against missing/non-dict/non-string fields and optional LLM hooks.
    """
    if not isinstance(payload, dict):
        return payload

    summary = payload.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        payload["summary"] = summary

    raw_symptom = summary.get("primary_symptom")
    symptom_text = raw_symptom if isinstance(raw_symptom, str) else ""
    safe_symptom = redact_pii(symptom_text)
    summary["primary_symptom"] = safe_symptom

    inferred_subsystem, inferred_parts = infer_subsystem_and_parts(safe_symptom)
    if not summary.get("subsystem") and inferred_subsystem:
        summary["subsystem"] = inferred_subsystem

    existing_parts = summary.get("suggested_parts")
    if (not isinstance(existing_parts, list) or len(existing_parts) == 0) and inferred_parts:
        summary["suggested_parts"] = inferred_parts

    # Optional hook: only runs if explicitly enabled and GEMINI_API_KEY is present
    if os.getenv("ENABLE_LLM_EXTRACTION") == "1" and os.getenv("GEMINI_API_KEY"):
        try:
            pass
        except Exception:
            pass

    return payload