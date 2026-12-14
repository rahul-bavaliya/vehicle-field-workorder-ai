"""Work order context shape (schema v2) and conversion from the older v1 payload.

v2 payload (see schemas/workorder_context.schema.json):

    {
      "schema_version": "2.0",
      "workorder": {"workorder_id", "status", "priority", "title", "created_at"},
      "asset": {"asset_id", "make", "model", "serial_number", "unit_number", "vin"},
      "transcript": "what the technician said",
      "media": {"video_url", "audio_url", "image_url"},
      "job_lines": [{"line_no", "job_type", "title", "customer_complaint", "cause", "correct"}],
      "observations": [{"obs_id", "observed_at", "source_type", "text", "media_uri",
                        "state", "supersedes_obs_id"}],
      "missing_info": ["..."]
    }

The header CUSTOMER COMPLAINT / CAUSE / CORRECT are not stored: they are derived from the
job lines with header_fields().
"""
from typing import Any

SCHEMA_VERSION = "2.0"

_ASSET_KEYS = ("asset_id", "make", "model", "serial_number", "unit_number", "vin")
_MEDIA_KEYS = ("video_url", "audio_url", "image_url")
_OBS_KEYS = (
    "obs_id",
    "observed_at",
    "source_type",
    "text",
    "media_uri",
    "state",
    "supersedes_obs_id",
    "resolves_obs_ids",
    "resolved_by_obs_id",
    # Inline media sent by the capture page; removed once saved to data/.
    "photo_base64",
    "media_base64",
)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def is_v1_payload(payload: dict[str, Any]) -> bool:
    return any(key in payload for key in ("context_memory", "summary", "media_inputs"))


def _observation_to_v2(obs: dict[str, Any]) -> dict[str, Any]:
    converted = {key: obs.get(key) for key in _OBS_KEYS if key in obs}
    if "text" not in converted and "observation" in obs:
        converted["text"] = obs.get("observation")
    return converted


def to_v2(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the payload in the v2 shape. v1 payloads (summary/context_memory) are converted,
    so captures queued offline by an older capture page still work."""
    if is_v1_payload(payload):
        summary = _dict(payload.get("summary"))
        ctx = _dict(payload.get("context_memory"))
        source = {
            "workorder": payload.get("workorder"),
            "asset": payload.get("asset"),
            "transcript": summary.get("primary_symptom"),
            "media": payload.get("media_inputs"),
            "job_lines": summary.get("job_lines"),
            "observations": ctx.get("observations"),
            "missing_info": ctx.get("missing_info"),
        }
    else:
        source = payload

    workorder = dict(_dict(source.get("workorder")))
    asset_in = _dict(source.get("asset"))
    media_in = _dict(source.get("media"))
    transcript = source.get("transcript")

    return {
        "schema_version": SCHEMA_VERSION,
        "workorder": workorder,
        "asset": {key: asset_in.get(key) for key in _ASSET_KEYS},
        "transcript": transcript.strip() if isinstance(transcript, str) else "",
        "media": {key: media_in.get(key) for key in _MEDIA_KEYS},
        "job_lines": [line for line in _list(source.get("job_lines")) if isinstance(line, dict)],
        "observations": [
            _observation_to_v2(obs) for obs in _list(source.get("observations")) if isinstance(obs, dict)
        ],
        "missing_info": [m for m in _list(source.get("missing_info")) if isinstance(m, str)],
    }


def header_fields(job_lines: list[dict[str, Any]]) -> dict[str, str | None]:
    """Work order header CUSTOMER COMPLAINT / CAUSE / CORRECT, summarising all job lines."""

    def join(key: str) -> str | None:
        return "; ".join(line[key] for line in job_lines if line.get(key)) or None

    return {
        "customer_complaint": join("customer_complaint"),
        "cause": join("cause"),
        "correct": join("correct"),
    }


def upgrade_stored_workorder(wo: dict[str, Any]) -> dict[str, Any]:
    """Bring a work order memory file saved by the v1 code up to the v2 shape (in memory only)."""
    wo.pop("draft_memory", None)  # derived data; older files stored a copy
    summary = wo.pop("summary", None)
    if isinstance(summary, dict):
        if not wo.get("job_lines"):
            lines = _list(summary.get("job_lines"))
            if not lines and any(summary.get(k) for k in ("customer_complaint", "cause", "correct")):
                lines = [{
                    "line_no": 1,
                    "job_type": "general",
                    "title": wo.get("title"),
                    "customer_complaint": summary.get("customer_complaint"),
                    "cause": summary.get("cause"),
                    "correct": summary.get("correct"),
                }]
            wo["job_lines"] = lines
        if not wo.get("transcript"):
            transcript = _dict(wo.get("original_source_data")).get("transcript")
            wo["transcript"] = transcript or ""
    wo.setdefault("job_lines", [])
    wo.setdefault("transcript", "")
    wo.setdefault("media", _dict(_dict(wo.get("original_source_data")).get("media_urls")))
    wo["observations"] = [
        _observation_to_v2(o) if "text" not in o else o
        for o in _list(wo.get("observations"))
        if isinstance(o, dict)
    ]
    wo.setdefault("missing_info", [])
    return wo
