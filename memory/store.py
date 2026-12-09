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
                "unit_number": None,
                "vin": None,
                "workorder_ids": [],
                "recent_observations": [],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        return json.loads(path.read_text(encoding="utf-8"))

    def ingest_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        wo_meta = payload.get("workorder", {})
        asset_meta = payload.get("asset", {})
        summary_meta = payload.get("summary", {})
        ctx_meta = payload.get("context_memory", {})

        wo_id = wo_meta.get("workorder_id") or "wo-unknown"
        asset_id = asset_meta.get("asset_id") or "veh-unknown"

        existing = self.get_workorder_memory(wo_id) or {
            "workorder_id": wo_id,
            "asset_id": asset_id,
            "status": wo_meta.get("status", "draft"),
            "priority": wo_meta.get("priority", "medium"),
            "title": wo_meta.get("title", f"{asset_id} Inspection"),
            "created_at": wo_meta.get("created_at", now),
            "updated_at": now,
            "asset": asset_meta,
            "summary": summary_meta,
            "observations": [],
            "missing_info": [],
        }

        # Update asset details if newly provided
        for k in ("unit_number", "vin", "make_model_year"):
            if asset_meta.get(k):
                existing["asset"][k] = asset_meta[k]

        if wo_meta.get("status"):
            existing["status"] = wo_meta["status"]
        if summary_meta.get("primary_symptom"):
            existing["summary"] = summary_meta

        # Merge observations by obs_id and mark superseded items
        obs_by_id = {o["obs_id"]: o for o in existing["observations"] if "obs_id" in o}
        incoming_obs = ctx_meta.get("observations", [])
        for obs in incoming_obs:
            clean_obs = {k: v for k, v in obs.items() if k != "photo_base64"}
            clean_obs.setdefault("state", "unverified")
            clean_obs.setdefault("supersedes_obs_id", None)

            prev_id = clean_obs.get("supersedes_obs_id")
            if prev_id and prev_id in obs_by_id:
                obs_by_id[prev_id]["state"] = "superseded"

            obs_id = clean_obs.get("obs_id")
            if obs_id:
                obs_by_id[obs_id] = clean_obs
            else:
                existing["observations"].append(clean_obs)

        existing["observations"] = list(obs_by_id.values())

        # Merge missing_info without duplicates
        missing_set = list(dict.fromkeys((existing.get("missing_info") or []) + (ctx_meta.get("missing_info") or [])))
        existing["missing_info"] = missing_set
        existing["updated_at"] = now

        self._wo_path(wo_id).write_text(json.dumps(existing, indent=2), encoding="utf-8")

        # Update asset-level memory
        asset_mem = self.get_asset_memory(asset_id)
        if asset_meta.get("unit_number"):
            asset_mem["unit_number"] = asset_meta["unit_number"]
        if asset_meta.get("vin"):
            asset_mem["vin"] = asset_meta["vin"]
        if wo_id not in asset_mem["workorder_ids"]:
            asset_mem["workorder_ids"].append(wo_id)

        active_obs = [o for o in existing["observations"] if o.get("state") != "superseded"]
        asset_mem["recent_observations"] = (active_obs + asset_mem["recent_observations"])[:25]
        asset_mem["updated_at"] = now
        self._asset_path(asset_id).write_text(json.dumps(asset_mem, indent=2), encoding="utf-8")

        return existing

    def build_pre_job_briefing(self, workorder_id: str) -> dict[str, Any] | None:
        wo = self.get_workorder_memory(workorder_id)
        if not wo:
            return None
        asset = self.get_asset_memory(wo["asset_id"])
        active_obs = [o for o in wo["observations"] if o.get("state") != "superseded"]
        superseded_obs = [o for o in wo["observations"] if o.get("state") == "superseded"]

        return {
            "workorder_id": wo["workorder_id"],
            "asset_id": wo["asset_id"],
            "status": wo["status"],
            "priority": wo["priority"],
            "asset": wo["asset"],
            "primary_symptom": wo.get("summary", {}).get("primary_symptom"),
            "active_observations": active_obs,
            "superseded_observation_count": len(superseded_obs),
            "missing_info": wo.get("missing_info", []),
            "prior_workorders_for_asset": [w for w in asset.get("workorder_ids", []) if w != workorder_id],
        }