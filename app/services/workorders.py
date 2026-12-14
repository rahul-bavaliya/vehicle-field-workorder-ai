"""Work order use cases: create a draft from a capture, live updates, briefing and closeout.

The API layer (app/api/routes.py) only translates HTTP to these calls and errors to status codes.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.config import Settings
from app.extraction import MISSING_MAKE_MODEL, MISSING_SERIAL, extract_workorder_enrichment
from app.extraction.text import redact_pii, to_all_caps_or_none
from app.schema import SCHEMA_VERSION, header_fields, to_v2
from app.services.media import save_observation_images
from app.storage.ids import validate_id
from app.storage.json_store import JsonWorkorderStore, write_json_atomic


class WorkorderNotFound(LookupError):
    pass


class InvalidUpdate(ValueError):
    pass


class CloseoutBlocked(Exception):
    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__("Closeout blocked")
        self.report = report


@dataclass
class ObservationUpdate:
    """A live note from the field (see app/api/schemas.py for the HTTP model)."""

    text: str
    obs_id: str | None = None
    source_type: str = "text"
    line_no: int | None = None
    cause: str | None = None
    correct: str | None = None
    serial_number: str | None = None
    make: str | None = None
    model: str | None = None
    state: str = "in_progress"
    supersedes_obs_id: str | None = None
    media_uri: str | None = None
    workorder_status: str | None = None
    resolve_missing_info: list[str] = field(default_factory=list)
    resolves_obs_ids: list[str] = field(default_factory=list)
    force_close: bool = False


def header(wo: dict[str, Any]) -> dict[str, Any]:
    """ALL CAPS header shown on responses, briefing and closeout."""
    asset = wo.get("asset") or {}
    derived = header_fields(wo.get("job_lines") or [])
    return {
        "MAKE": asset.get("make"),
        "MODEL": asset.get("model"),
        "SERIAL NUMBER": asset.get("serial_number"),
        "WORKORDER ID": wo["workorder_id"],
        "WORKORDER TITLE": wo.get("title"),
        "CUSTOMER COMPLAINT": derived["customer_complaint"],
        "CAUSE": derived["cause"],
        "CORRECT": derived["correct"],
        "JOB LINES": wo.get("job_lines") or [],
        "RECORDINGS": wo.get("recordings") or [],
    }


class WorkorderService:
    def __init__(self, settings: Settings, store: JsonWorkorderStore | None = None) -> None:
        self.settings = settings
        self.store = store or JsonWorkorderStore(settings.data_dir)

    # --- create -----------------------------------------------------------------------
    def create_from_capture(
        self,
        raw_payload: dict[str, Any],
        live_media: list[dict[str, Any]] | None = None,
        recordings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Capture payload (v2, or v1 converted) -> draft work order. Raises InvalidIdError.

        live_media: extra media for the AI only (e.g. a live session's merged audio and key frames),
        as {"label", "mime_type", "data" (base64)}. It is analysed but not stored on the work order.
        recordings: references to saved recordings (video, audio, frames), kept on the work order."""
        payload = to_v2(raw_payload)
        validate_id(payload["workorder"].get("workorder_id") or "wo-unknown", "workorder_id")
        if live_media:
            payload["live_media"] = live_media

        payload = extract_workorder_enrichment(payload)
        saved_images = save_observation_images(payload, self.settings.media_dir)
        wo = self.store.ingest_payload(payload)
        if recordings:
            known = {r.get("uri") for r in wo.get("recordings") or []}
            wo["recordings"] = (wo.get("recordings") or []) + [r for r in recordings if r.get("uri") not in known]
            self.store.save_workorder_memory(wo)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        write_json_atomic(self.settings.payloads_dir / f"{wo['workorder_id']}_{stamp}.json", payload)

        return {
            **header(wo),
            "status": wo.get("status"),
            "missing_info": wo.get("missing_info", []),
            "extraction": wo.get("extraction_meta"),
            "observations": wo.get("observations", []),
            "saved_images": saved_images,
            "schema_version": SCHEMA_VERSION,
        }

    # --- live update ---------------------------------------------------------------------
    def add_observation(self, workorder_id: str, update: ObservationUpdate) -> dict[str, Any]:
        wo = self.store.get_workorder_memory(workorder_id)
        if not wo:
            raise WorkorderNotFound(workorder_id)

        now = datetime.now(timezone.utc).isoformat()
        next_num = len(wo.get("observations", [])) + 1

        job_lines = [dict(line) for line in wo.get("job_lines") or []]
        cause_caps = to_all_caps_or_none(update.cause)
        correct_caps = to_all_caps_or_none(update.correct)
        if cause_caps or correct_caps:
            line_no = update.line_no or 1
            target = next((line for line in job_lines if line.get("line_no") == line_no), None)
            if target is None:
                raise InvalidUpdate(f"Job line {line_no} does not exist on {workorder_id}")
            if cause_caps:
                target["cause"] = cause_caps
            if correct_caps:
                target["correct"] = correct_caps

        asset = dict(wo.get("asset") or {"asset_id": wo["asset_id"]})
        resolved_missing = list(update.resolve_missing_info)
        for name in ("serial_number", "make", "model"):
            value = to_all_caps_or_none(getattr(update, name))
            if value:
                asset[name] = value
        if asset.get("serial_number"):
            resolved_missing.append(MISSING_SERIAL)
        if asset.get("make") and asset.get("model"):
            resolved_missing.append(MISSING_MAKE_MODEL)

        new_obs = {
            "obs_id": update.obs_id or f"obs-{next_num:03d}",
            "observed_at": now,
            "source_type": update.source_type,
            "text": re.sub(r"\s+", " ", redact_pii(update.text)).strip().upper(),
            "media_uri": update.media_uri,
            "state": update.state,
            "supersedes_obs_id": update.supersedes_obs_id,
            "resolves_obs_ids": update.resolves_obs_ids,
        }

        updated = self.store.ingest_payload(
            {
                "workorder": {
                    "workorder_id": wo["workorder_id"],
                    "status": update.workorder_status or wo.get("status", "in_progress"),
                    "workorder_draft_timestamp": wo.get("workorder_draft_timestamp") or now,
                },
                "asset": asset,
                "job_lines": job_lines,
                "observations": [new_obs],
                "missing_info": [],
            },
            resolved_missing_info=resolved_missing,
        )

        if update.workorder_status == "closed":
            report = self.closeout(workorder_id)
            if not report["ready_to_close"] and not update.force_close:
                updated["status"] = "pending_review"
                self.store.save_workorder_memory(updated)
                raise CloseoutBlocked(report)

        return updated

    # --- read models ---------------------------------------------------------------------
    def briefing(self, workorder_id: str) -> dict[str, Any]:
        wo = self.store.get_workorder_memory(workorder_id)
        if not wo:
            raise WorkorderNotFound(workorder_id)
        asset = self.store.get_asset_memory(wo["asset_id"])
        observations = wo.get("observations", [])
        return {
            **header(wo),
            "status": wo["status"],
            "transcript": wo.get("transcript"),
            "missing_info": wo.get("missing_info", []),
            "active_observations": [o for o in observations if o.get("state") != "superseded"],
            "superseded_observation_count": sum(1 for o in observations if o.get("state") == "superseded"),
            "prior_workorders_for_asset": [w for w in asset.get("workorder_ids", []) if w != workorder_id],
            "extraction_meta": wo.get("extraction_meta", {}),
        }

    def closeout(self, workorder_id: str) -> dict[str, Any]:
        wo = self.store.get_workorder_memory(workorder_id)
        if not wo:
            raise WorkorderNotFound(workorder_id)
        observations = wo.get("observations", [])
        open_obs = [o for o in observations if o.get("state") in ("unverified", "in_progress")]
        missing_info = wo.get("missing_info", [])
        return {
            **header(wo),
            "status": wo["status"],
            "ready_to_close": not open_obs and not missing_info,
            "blockers": {
                "open_observations_count": len(open_obs),
                "open_observations": open_obs,
                "remaining_missing_info": missing_info,
            },
            "summary_counts": {
                "total_observations": len(observations),
                "resolved": sum(1 for o in observations if o.get("state") == "resolved"),
                "superseded": sum(1 for o in observations if o.get("state") == "superseded"),
            },
        }

    def asset(self, asset_id: str) -> dict[str, Any]:
        return self.store.get_asset_memory(asset_id)

