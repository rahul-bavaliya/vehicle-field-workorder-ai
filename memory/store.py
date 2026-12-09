import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class ContextMemoryStore:
    def __init__(self, base_dir: Path = Path("memory")) -> None:
        self.base_dir = base_dir
        self.wo_dir = self.base_dir / "workorders"
        self.asset_dir = self.base_dir / "assets"
        self.wo_dir.mkdir(parents=True, exist_ok=True)
        self.asset_dir.mkdir(parents=True, exist_ok=True)

    def _wo_path(self, workorder_id: str) -> Path:
        return self.wo_dir / f"{workorder_id}.json"

    def _asset_path(self, asset_id: str) -> Path:
        return self.asset_dir / f"{asset_id}.json"

    def get_workorder_memory(self, workorder_id: str) -> dict[str, Any] | None:
        path = self._wo_path(workorder_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def get_asset_memory(self, asset_id: str) -> dict[str, Any]:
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

    def ingest_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        wo_meta = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
        asset_meta = payload.get("asset") if isinstance(payload.get("asset"), dict) else {}
        summary_meta = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
        ctx_meta = payload.get("context_memory") if isinstance(payload.get("context_memory"), dict) else {}
        extraction_meta = payload.get("extraction_meta") if isinstance(payload.get("extraction_meta"), dict) else {}

        wo_id = wo_meta.get("workorder_id") or "wo-unknown"
        asset_id = asset_meta.get("asset_id") or asset_meta.get("serial_number") or "veh-unknown"
        draft_ts = (
            payload.get("workorder_draft_timestamp")
            or wo_meta.get("workorder_draft_timestamp")
            or now
        )
        original_source = wo_meta.get("original_source_data") if isinstance(wo_meta.get("original_source_data"), dict) else {}

        existing = self.get_workorder_memory(wo_id) or {
            "workorder_id": wo_id,
            "asset_id": asset_id,
            "status": wo_meta.get("status", "draft"),
            "priority": wo_meta.get("priority", "medium"),
            "title": str(wo_meta.get("title") or f"{asset_id} INSPECTION")[:200].upper(),
            "workorder_draft_timestamp": draft_ts,
            "original_source_data": original_source,
            "created_at": wo_meta.get("created_at", now),
            "updated_at": now,
            "asset": asset_meta,
            "summary": summary_meta,
            "observations": [],
            "missing_info": [],
            "draft_memory": payload.get("draft_memory") or {},
            "extraction_meta": extraction_meta,
        }

        if not isinstance(existing.get("asset"), dict):
            existing["asset"] = {}
        for k in ("make", "model", "serial_number", "unit_number", "vin", "make_model_year"):
            if asset_meta.get(k) is not None:
                existing["asset"][k] = asset_meta[k]

        if wo_meta.get("status"):
            existing["status"] = wo_meta["status"]
        if wo_meta.get("priority"):
            existing["priority"] = wo_meta["priority"]
        if wo_meta.get("title"):
            existing["title"] = str(wo_meta["title"])[:200].upper()
        if original_source and not existing.get("original_source_data"):
            existing["original_source_data"] = original_source
        existing["workorder_draft_timestamp"] = draft_ts
        if summary_meta:
            existing["summary"] = summary_meta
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

        incoming_obs = ctx_meta.get("observations", [])
        if isinstance(incoming_obs, list):
            for obs in incoming_obs:
                if not isinstance(obs, dict):
                    continue
                clean_obs = {k: v for k, v in obs.items() if k not in ("photo_base64", "media_base64")}
                clean_obs.setdefault("state", "unverified")
                clean_obs.setdefault("supersedes_obs_id", None)

                prev_id = clean_obs.get("supersedes_obs_id")
                if prev_id and prev_id in obs_by_id:
                    obs_by_id[prev_id]["state"] = "superseded"

                obs_id = clean_obs.get("obs_id")
                if obs_id:
                    obs_by_id[obs_id] = clean_obs
                else:
                    unkeyed_obs.append(clean_obs)

        existing["observations"] = list(obs_by_id.values()) + unkeyed_obs

        existing_missing = existing.get("missing_info") if isinstance(existing.get("missing_info"), list) else []
        incoming_missing = ctx_meta.get("missing_info") if isinstance(ctx_meta.get("missing_info"), list) else []
        existing["missing_info"] = list(dict.fromkeys(existing_missing + incoming_missing))
        existing["updated_at"] = now

        active_obs = [o for o in existing["observations"] if o.get("state") != "superseded"]
        existing["draft_memory"] = {
            "workorder_id": wo_id,
            "draft_timestamp": draft_ts,
            "make": existing["asset"].get("make"),
            "model": existing["asset"].get("model"),
            "serial_number": existing["asset"].get("serial_number"),
            "workorder_title": existing.get("title"),
            "customer_complaint": existing.get("summary", {}).get("customer_complaint"),
            "cause": existing.get("summary", {}).get("cause"),
            "correct": existing.get("summary", {}).get("correct"),
            "original_source_data": existing.get("original_source_data", {}),
            "active_observations": active_obs,
            "missing_info": existing["missing_info"],
        }

        self._wo_path(wo_id).write_text(json.dumps(existing, indent=2), encoding="utf-8")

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

    def build_pre_job_briefing(self, workorder_id: str) -> dict[str, Any] | None:
        wo = self.get_workorder_memory(workorder_id)
        if not wo:
            return None
        asset = self.get_asset_memory(wo["asset_id"])
        observations = wo.get("observations", [])
        active_obs = [o for o in observations if o.get("state") != "superseded"]
        superseded_obs = [o for o in observations if o.get("state") == "superseded"]

        return {
            "MAKE": wo.get("asset", {}).get("make"),
            "MODEL": wo.get("asset", {}).get("model"),
            "SERIAL NUMBER": wo.get("asset", {}).get("serial_number"),
            "WORKORDER ID": wo["workorder_id"],
            "WORKORDER TITLE": wo.get("title"),
            "CUSTOMER COMPLAINT": wo.get("summary", {}).get("customer_complaint"),
            "CAUSE": wo.get("summary", {}).get("cause"),
            "CORRECT": wo.get("summary", {}).get("correct"),
            "workorder_draft_timestamp": wo.get("workorder_draft_timestamp"),
            "original_source_data": wo.get("original_source_data", {}),
            "draft_memory": wo.get("draft_memory", {}),
            "extraction_meta": wo.get("extraction_meta", {}),
            "status": wo["status"],
            "active_observations": active_obs,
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
            "MAKE": wo.get("asset", {}).get("make"),
            "MODEL": wo.get("asset", {}).get("model"),
            "SERIAL NUMBER": wo.get("asset", {}).get("serial_number"),
            "WORKORDER ID": wo["workorder_id"],
            "WORKORDER TITLE": wo.get("title"),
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