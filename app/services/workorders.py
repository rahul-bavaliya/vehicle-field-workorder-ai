"""Work order use cases: create a draft from a capture, live updates, briefing and closeout.

The API layer (app/api/routes.py) only translates HTTP to these calls and errors to status codes.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.config import Settings
from app.extraction import MISSING_MAKE_MODEL, MISSING_SERIAL, extract_workorder_enrichment
from app.extraction.text import clamp_title, redact_pii, to_all_caps_or_none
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


JOB_TYPES = ("machine_wash", "inspection", "cab_cleaning", "track_service", "repair", "general")


@dataclass
class ReviewedJobLine:
    title: str
    job_type: str = "general"
    customer_complaint: str | None = None
    cause: str | None = None
    correct: str | None = None


@dataclass
class TechReview:
    """The technician's corrections to the AI draft, submitted from the phone."""

    job_lines: list[ReviewedJobLine]
    make: str | None = None
    model: str | None = None
    serial_number: str | None = None
    resolved_missing_info: list[str] = field(default_factory=list)
    notes: str | None = None
    reviewer: str | None = None
    status: str = "pending_review"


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
        **({"CALL": wo["call"]} if wo.get("call") else {}),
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
        capture_context: str | None = None,
        capture_warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        """Capture payload (v2, or v1 converted) -> draft work order. Raises InvalidIdError.

        live_media: extra media for the AI only (e.g. a live session's merged audio and key frames),
        as {"label", "mime_type", "data" (base64)}. It is analysed but not stored on the work order.
        recordings: references to saved recordings (video, audio, frames), kept on the work order.
        capture_context: short note for the AI about the capture (e.g. how noisy the shop was).
        capture_warnings: warnings to show with the result (e.g. noisy audio)."""
        payload = to_v2(raw_payload)
        validate_id(payload["workorder"].get("workorder_id") or "wo-unknown", "workorder_id")
        if live_media:
            payload["live_media"] = live_media
        if capture_context:
            payload["capture_context"] = capture_context
        if capture_warnings:
            payload["capture_warnings"] = capture_warnings

        payload = extract_workorder_enrichment(payload)
        saved_images = save_observation_images(payload, self.settings.media_dir)
        wo = self.store.ingest_payload(payload)
        if payload.get("call_details"):
            wo["call"] = payload["call_details"]
            self.store.save_workorder_memory(wo)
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

    # --- technician review ---------------------------------------------------------------
    def review(self, workorder_id: str, review: TechReview) -> dict[str, Any]:
        """Apply the technician's corrections: asset identity, the full list of job lines and
        resolved missing info. The AI's first draft is kept in "ai_draft" and the differences in
        "review", so a field test can measure how often the AI was right."""
        wo = self.store.get_workorder_memory(workorder_id)
        if not wo:
            raise WorkorderNotFound(workorder_id)
        if not review.job_lines:
            raise InvalidUpdate("A work order needs at least one job line")

        before_asset = dict(wo.get("asset") or {})
        before_lines = [dict(line) for line in wo.get("job_lines") or []]
        ai_draft = wo.get("ai_draft") or {
            "asset": {k: before_asset.get(k) for k in ("make", "model", "serial_number")},
            "job_lines": before_lines,
            "title": wo.get("title"),
        }

        lines = []
        for n, line in enumerate(review.job_lines, start=1):
            title = to_all_caps_or_none(line.title)
            if not title:
                raise InvalidUpdate(f"Job line {n} needs a title")
            lines.append({
                "line_no": n,
                "job_type": line.job_type if line.job_type in JOB_TYPES else "general",
                "title": clamp_title(title, 120),
                "customer_complaint": to_all_caps_or_none(line.customer_complaint) or title,
                "cause": to_all_caps_or_none(line.cause),
                "correct": to_all_caps_or_none(line.correct),
            })

        # Asset, status, and closing the open findings go through the normal live-update path,
        # which also re-keys the work order when the serial number becomes known.
        open_ids = [o["obs_id"] for o in wo.get("observations", []) if o.get("state") in ("unverified", "in_progress")]
        note = re.sub(r"\s+", " ", review.notes or "").strip()
        self.add_observation(workorder_id, ObservationUpdate(
            text=f"TECH REVIEW{' BY ' + review.reviewer if review.reviewer else ''}: "
                 f"{len(lines)} JOB LINE(S) CONFIRMED. {note}".strip(),
            source_type="text",
            state="resolved",
            make=review.make,
            model=review.model,
            serial_number=review.serial_number,
            resolve_missing_info=list(review.resolved_missing_info),
            resolves_obs_ids=open_ids,
            workorder_status=review.status if review.status in ("in_progress", "pending_review") else "pending_review",
        ))

        wo = self.store.get_workorder_memory(workorder_id)
        asset = wo.get("asset") or {}
        ai_titles = [line.get("title") for line in ai_draft["job_lines"]]
        ai_by_title = {line.get("title"): line for line in ai_draft["job_lines"]}
        new_titles = [line["title"] for line in lines]
        wo["job_lines"] = lines
        wo["title"] = clamp_title(", ".join(new_titles), 200)
        wo["ai_draft"] = ai_draft
        wo["review"] = {
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "reviewer": review.reviewer,
            "asset_fields_changed": [
                k for k in ("make", "model", "serial_number") if (ai_draft["asset"].get(k) or None) != (asset.get(k) or None)
            ],
            "job_lines_kept": sum(1 for t in new_titles if t in ai_titles),
            "job_lines_added": sum(1 for t in new_titles if t not in ai_titles),
            "job_lines_removed": sum(1 for t in ai_titles if t not in new_titles),
            "job_lines_edited": sum(
                1 for line in lines
                if line["title"] in ai_by_title
                and any((ai_by_title[line["title"]].get(k) or None) != (line.get(k) or None)
                        for k in ("job_type", "customer_complaint", "cause", "correct"))
            ),
        }
        self.store.save_workorder_memory(wo)
        return {
            **header(wo),
            "status": wo.get("status"),
            "missing_info": wo.get("missing_info", []),
            "review": wo["review"],
        }

    # --- read models ---------------------------------------------------------------------
    def list(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        rows = []
        for wo in self.store.list_workorders():
            if status and wo.get("status") != status:
                continue
            asset = wo.get("asset") or {}
            rows.append({
                "WORKORDER ID": wo["workorder_id"],
                "WORKORDER TITLE": wo.get("title"),
                "MAKE": asset.get("make"),
                "MODEL": asset.get("model"),
                "SERIAL NUMBER": asset.get("serial_number"),
                "status": wo.get("status"),
                "priority": wo.get("priority"),
                "capture_type": (wo.get("extraction_meta") or {}).get("capture_type") or "field",
                "drafted_at": wo.get("workorder_draft_timestamp"),
                "job_lines": len(wo.get("job_lines") or []),
                "missing_info": len(wo.get("missing_info") or []),
                "ai_source": (wo.get("extraction_meta") or {}).get("source"),
                "reviewed": bool(wo.get("review")),
                "review": wo.get("review"),
                "RECORDINGS": wo.get("recordings") or [],
            })
            if len(rows) >= limit:
                break
        return rows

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

