"""Extraction: capture payload -> draft work order fields.

- text.py      shared text helpers (PII redaction, ALL CAPS, short phrases)
- rules.py     rule-based extraction from the transcript (fallback)
- media.py     collects photos / video / audio for the AI
- gemini.py    the Gemini multimodal call
- pipeline.py  runs AI first, rules as fallback, and fills in the payload
"""
from app.extraction.pipeline import MISSING_MAKE_MODEL, MISSING_SERIAL, extract_workorder_enrichment

__all__ = ["MISSING_MAKE_MODEL", "MISSING_SERIAL", "extract_workorder_enrichment"]
