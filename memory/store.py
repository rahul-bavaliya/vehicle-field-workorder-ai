import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from workorder_schema import SCHEMA_VERSION, header_fields, upgrade_stored_workorder

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class InvalidIdError(ValueError):
    """Raised when an id cannot be used safely as a file name."""


def validate_id(value: str, kind: str = "id") -> str:
    """Reject ids that could escape the memory folders (e.g. "../../x")."""
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value) or ".." in value:
        raise InvalidIdError(
            f"Invalid {kind} {value!r}: use letters, digits, '.', '_' or '-' (max 128 chars)."
        )
    return value


def slugify_id(value: str, fallback: str) -> str:
    """Turn free text (e.g. a serial number or asset id from a payload) into a safe id."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-.")
    slug = slug.replace("..", ".")[:128]
    return slug or fallback


class ContextMemoryStore:
    def __init__(self, base_dir: Path = Path("memory")) -> None:
        self.base_dir = base_dir
        self.wo_dir = self.base_dir / "workorders"
        self.asset_dir = self.base_dir / "assets"
        self.wo_dir.mkdir(parents=True, exist_ok=True)
        self.asset_dir.mkdir(parents=True, exist_ok=True)

    def _wo_path(self, workorder_id: str) -> Path:
        return self.wo_dir / f"{validate_id(workorder_id, 'workorder_id')}.json"

    def _asset_path(self, asset_id: str) -> Path:
        return self.asset_dir / f"{validate_id(asset_id, 'asset_id')}.json"

    def save_workorder_memory(self, wo: dict[str, Any]) -> None:
        self._wo_path(wo["workorder_id"]).write_text(json.dumps(wo, indent=2), encoding="utf-8")

    def get_workorder_memory(self, workorder_id: str) -> dict[str, Any] | None:
        try:
            path = self._wo_path(workorder_id)
        except InvalidIdError:
            return None
        if not path.exists():
            return None
        return upgrade_stored_workorder(json.loads(path.read_text(encoding="utf-8")))

    def get_asset_memory(self, asset_id: str) -> dict[str, Any]:
        asset_id = slugify_id(asset_id, "veh-unknown")
        path = self._asset_path(asset_id)
        if not path.exists():
            return {
                "asset_id": asset_id,
                "make": None,
                "model": None,
                "serial_number": None,
                "workorder_ids": [],
                "recent_observations": [],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        return json.loads(path.read_text(encoding="utf-8"))

    def ingest_payload(
        self,
        payload: dict[str, Any],
        resolved_missing_info: list[str] | None = None,
    ) -> dict[str, Any]:
        """Merge a v2 payload (workorder_schema.to_v2) into the work order and asset memory."""
        now = datetime.now(timezone.utc).isoformat()
        wo_meta = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
        asset_meta = payload.get("asset") if isinstance(payload.get("asset"), dict) else {}
        extraction_meta = payload.get("extraction_meta") if isinstance(payload.get("extraction_meta"), dict) else {}
        media_meta = payload.get("media") if isinstance(payload.get("media"), dict) else {}
        incoming_lines = payload.get("job_lines") if isinstance(payload.get("job_lines"), list) else []
        incoming_obs = payload.get("observations") if isinstance(payload.get("observations"), list) else []
        incoming_missing = payload.get("missing_info") if isinstance(payload.get("missing_info"), list) else []

        wo_id = validate_id(wo_meta.get("workorder_id") or "wo-unknown", "workorder_id")
        asset_id = slugify_id(
            asset_meta.get("asset_id") or asset_meta.get("serial_number"), "veh-unknown"
        )
        draft_ts = wo_meta.get("workorder_draft_timestamp") or now
        original_source = wo_meta.get("original_source_data") if isinstance(wo_meta.get("original_source_data"), dict) else {}

        existing = self.get_workorder_memory(wo_id) or {
            "schema_version": SCHEMA_VERSION,
            "workorder_id": wo_id,
            "asset_id": asset_id,
            "status": wo_meta.get("status", "draft"),
            "priority": wo_meta.get("priority", "medium"),
            "title": str(wo_meta.get("title") or f"{asset_id} INSPECTION")[:200].upper(),
            "workorder_draft_timestamp": draft_ts,
            "original_source_data": original_source,
            "created_at": wo_meta.get("created_at", now),
            "updated_at": now,
            "asset": {},
            "transcript": "",
            "media": {},
            "job_lines": [],
            "observations": [],
            "missing_info": [],
            "draft_memory": {},
            "extraction_meta": extraction_meta,
        }
        existing["schema_version"] = SCHEMA_VERSION

        # Keep one asset per workorder: live updates must not move it to another asset file.
        asset_id = slugify_id(existing.get("asset_id"), asset_id)

        if not isinstance(existing.get("asset"), dict):
            existing["asset"] = {}
        for k in ("make", "model", "serial_number", "unit_number", "vin"):
            if asset_meta.get(k) is not None:
                existing["asset"][k] = asset_meta[k]
        existing["asset"]["asset_id"] = asset_id

        if wo_meta.get("status"):
            existing["status"] = wo_meta["status"]
        if wo_meta.get("priority"):
            existing["priority"] = wo_meta["priority"]
        if wo_meta.get("title"):
            existing["title"] = str(wo_meta["title"])[:200].upper()
        if original_source and not existing.get("original_source_data"):
            existing["original_source_data"] = original_source
        existing["workorder_draft_timestamp"] = draft_ts
        if payload.get("transcript"):
            existing["transcript"] = payload["transcript"]
        if any(media_meta.values()):
            existing["media"] = media_meta
        if incoming_lines:
            existing["job_lines"] = incoming_lines
        if extraction_meta:
            existing["extraction_meta"] = extraction_meta

        obs_by_id = {
            o["obs_id"]: o
            for o in existing.get("observations", [])
            if isinstance(o, dict) and o.get("obs_id")
        }
        unkeyed_obs = [
            o
            for o in existing.get("observations", [])
            if isinstance(o, dict) and not o.get("obs_id")
        ]

        for obs in incoming_obs:
            if not isinstance(obs, dict):
                continue
            clean_obs = {k: v for k, v in obs.items() if k not in ("photo_base64", "media_base64")}
            clean_obs.setdefault("state", "unverified")
            clean_obs.setdefault("supersedes_obs_id", None)

            prev_id = clean_obs.get("supersedes_obs_id")
            if prev_id and prev_id in obs_by_id:
                obs_by_id[prev_id]["state"] = "superseded"

            # A resolving observation (e.g. the closeout note) can close earlier open ones.
            for resolved_id in clean_obs.get("resolves_obs_ids") or []:
                prev = obs_by_id.get(resolved_id)
                if prev and prev.get("state") in ("unverified", "in_progress"):
                    prev["state"] = "resolved"
                    prev["resolved_by_obs_id"] = clean_obs.get("obs_id")

            obs_id = clean_obs.get("obs_id")
            if obs_id:
                obs_by_id[obs_id] = clean_obs
            else:
                unkeyed_obs.append(clean_obs)

        existing["observations"] = list(obs_by_id.values()) + unkeyed_obs

        existing_missing = existing.get("missing_info") if isinstance(existing.get("missing_info"), list) else []
        resolved_missing = set(resolved_missing_info or [])
        existing["missing_info"] = [
            m for m in dict.fromkeys(existing_missing + incoming_missing) if m not in resolved_missing
        ]
        existing["updated_at"] = now

        active_obs = [o for o in existing["observations"] if o.get("state") != "superseded"]
        existing["draft_memory"] = {
            "workorder_id": wo_id,
            "draft_timestamp": draft_ts,
            "make": existing["asset"].get("make"),
            "model": existing["asset"].get("model"),
            "serial_number": existing["asset"].get("serial_number"),
            "workorder_title": existing.get("title"),
            **header_fields(existing["job_lines"]),
            "job_lines": existing["job_lines"],
            "original_source_data": existing.get("original_source_data", {}),
            "active_observations": active_obs,
            "missing_info": existing["missing_info"],
        }

        self.save_workorder_memory(existing)

        asset_mem = self.get_asset_memory(asset_id)
        for k in ("make", "model", "serial_number"):
            if existing["asset"].get(k):
                asset_mem[k] = existing["asset"][k]
        if wo_id not in asset_mem["workorder_ids"]:
            asset_mem["workorder_ids"].append(wo_id)
        asset_mem["recent_observations"] = (active_obs + asset_mem.get("recent_observations", []))[:25]
        asset_mem["updated_at"] = now
        self._asset_path(asset_id).write_text(json.dumps(asset_mem, indent=2), encoding="utf-8")

        return existing

    @staticmethod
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
        }

    def build_pre_job_briefing(self, workorder_id: str) -> dict[str, Any] | None:
        wo = self.get_workorder_memory(workorder_id)
        if not wo:
            return None
        asset = self.get_asset_memory(wo["asset_id"])
        observations = wo.get("observations", [])
        active_obs = [o for o in observations if o.get("state") != "superseded"]
        superseded_obs = [o for o in observations if o.get("state") == "superseded"]

        return {
            **self.header(wo),
            "workorder_draft_timestamp": wo.get("workorder_draft_timestamp"),
            "transcript": wo.get("transcript"),
            "original_source_data": wo.get("original_source_data", {}),
            "draft_memory": wo.get("draft_memory", {}),
            "extraction_meta": wo.get("extraction_meta", {}),
            "status": wo["status"],
            "active_observations": active_obs,
            "missing_info": wo.get("missing_info", []),
            "superseded_observation_count": len(superseded_obs),
            "prior_workorders_for_asset": [w for w in asset.get("workorder_ids", []) if w != workorder_id],
        }

    def build_closeout_report(self, workorder_id: str) -> dict[str, Any] | None:
        wo = self.get_workorder_memory(workorder_id)
        if not wo:
            return None

        observations = wo.get("observations", [])
        resolved_obs = [o for o in observations if o.get("state") == "resolved"]
        superseded_obs = [o for o in observations if o.get("state") == "superseded"]
        open_obs = [o for o in observations if o.get("state") in ("unverified", "in_progress")]
        missing_info = wo.get("missing_info", [])

        ready_to_close = len(open_obs) == 0 and len(missing_info) == 0
        return {
            **self.header(wo),
            "workorder_draft_timestamp": wo.get("workorder_draft_timestamp"),
            "original_source_data": wo.get("original_source_data", {}),
            "draft_memory": wo.get("draft_memory", {}),
            "ready_to_close": ready_to_close,
            "blockers": {
                "open_observations_count": len(open_obs),
                "open_observations": open_obs,
                "remaining_missing_info": missing_info,
            },
            "summary_counts": {
                "total_observations": len(observations),
                "resolved": len(resolved_obs),
                "superseded": len(superseded_obs),
            },
        }
