import base64
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from extractor import extract_workorder_enrichment, to_all_caps_or_none
from memory.store import ContextMemoryStore, InvalidIdError, slugify_id, validate_id

app = FastAPI(title="WMS Mock Receiver & Context Memory")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

OUT_DIR = Path("received_wms_payloads")
DATA_DIR = Path("data")
OUT_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)

store = ContextMemoryStore(base_dir=Path("memory"))
DATA_URL_RE = re.compile(r"^data:image/(?P<ext>[a-zA-Z0-9+.-]+);base64,(?P<b64>.+)$", re.DOTALL)


class LiveObservationUpdate(BaseModel):
    obs_id: str | None = None
    source_type: str = Field(default="text", pattern="^(audio|image|video|text|fused)$")
    subject: str | None = None
    observation: str
    cause: str | None = None
    correct: str | None = None
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    state: str = Field(default="in_progress", pattern="^(unverified|in_progress|resolved|superseded)$")
    supersedes_obs_id: str | None = None
    media_uri: str | None = None
    workorder_status: str | None = None
    resolve_missing_info: list[str] = Field(default_factory=list)
    # Earlier observations that this update resolves (e.g. the closeout note resolves the
    # findings captured from the glasses/video).
    resolves_obs_ids: list[str] = Field(default_factory=list)
    force_close: bool = False


def save_observation_images(payload: dict[str, Any]) -> list[str]:
    saved_paths: list[str] = []
    wo_meta = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    ctx_meta = payload.get("context_memory") if isinstance(payload.get("context_memory"), dict) else {}
    wo_id = validate_id(wo_meta.get("workorder_id") or "unknown_wo", "workorder_id")
    observations = ctx_meta.get("observations", [])

    if not isinstance(observations, list):
        return saved_paths

    for idx, obs in enumerate(observations, start=1):
        if not isinstance(obs, dict):
            continue
        raw_b64 = obs.get("photo_base64")
        if not raw_b64 or not isinstance(raw_b64, str):
            continue

        ext = "jpg"
        b64_data = raw_b64.strip()
        match = DATA_URL_RE.match(b64_data)
        if match:
            ext = match.group("ext").lower().replace("jpeg", "jpg")
            b64_data = match.group("b64")

        try:
            img_bytes = base64.b64decode(b64_data, validate=True)
        except Exception:
            continue

        obs_id = slugify_id(obs.get("obs_id"), f"obs-{idx:03d}")
        target_dir = DATA_DIR / wo_id
        target_dir.mkdir(parents=True, exist_ok=True)
        img_path = target_dir / f"{obs_id}.{ext}"
        img_path.write_bytes(img_bytes)

        obs["media_uri"] = str(img_path)
        obs.pop("photo_base64", None)
        saved_paths.append(str(img_path))

    return saved_paths


@app.get("/")
def root():
    return {
        "status": "ok",
        "endpoints": [
            "POST /wms/workorders",
            "GET /memory/workorders/{workorder_id}/briefing",
            "POST /memory/workorders/{workorder_id}/observations",
            "GET /memory/workorders/{workorder_id}/closeout",
            "GET /memory/assets/{asset_id}",
        ],
    }


@app.post("/wms/workorders")
async def receive_workorder(request: Request):
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=400, detail="Request body is empty; expected JSON payload")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload root must be a JSON object")

    # Extraction (LLM + media downloads) and file writes block, so run them off the event loop.
    try:
        return await run_in_threadpool(_process_workorder, payload)
    except InvalidIdError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _process_workorder(payload: dict[str, Any]) -> dict[str, Any]:
    wo_meta = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    validate_id(wo_meta.get("workorder_id") or "wo-unknown", "workorder_id")

    payload = extract_workorder_enrichment(payload)
    saved_images = save_observation_images(payload)
    wo_memory = store.ingest_payload(payload)
    asset_info = wo_memory.get("asset") or {}
    summary_info = wo_memory.get("summary") or {}
    wo_obj = (payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {})

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = OUT_DIR / f"wms_{stamp}.json"
    out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return {
        "MAKE": asset_info.get("make"),
        "MODEL": asset_info.get("model"),
        "SERIAL NUMBER": asset_info.get("serial_number"),
        "WORKORDER ID": wo_memory.get("workorder_id"),
        "WORKORDER TITLE": wo_memory.get("title"),
        "CUSTOMER COMPLAINT": summary_info.get("customer_complaint"),
        "CAUSE": summary_info.get("cause"),
        "CORRECT": summary_info.get("correct"),
        "JOB LINES": summary_info.get("job_lines") or [],
        "workorder_draft_timestamp": wo_memory.get("workorder_draft_timestamp"),
        "workorder": {
            "workorder_id": wo_memory.get("workorder_id"),
            "status": wo_memory.get("status"),
            "title": wo_memory.get("title"),
            "workorder_draft_timestamp": wo_memory.get("workorder_draft_timestamp"),
            "original_source_data": wo_memory.get("original_source_data") or wo_obj.get("original_source_data") or {},
        },
        "draft_memory": wo_memory.get("draft_memory"),
        "extraction_meta": wo_memory.get("extraction_meta"),
        "status": "accepted_by_mock_wms",
        "saved_to": str(out_file),
        "saved_images": saved_images,
        "observations": wo_memory.get("observations", []),
    }


@app.get("/memory/workorders/{workorder_id}/briefing")
def get_briefing(workorder_id: str):
    briefing = store.build_pre_job_briefing(workorder_id)
    if not briefing:
        raise HTTPException(status_code=404, detail=f"No context memory found for workorder {workorder_id}")
    return briefing


@app.post("/memory/workorders/{workorder_id}/observations")
def append_observation(workorder_id: str, update: LiveObservationUpdate):
    wo = store.get_workorder_memory(workorder_id)
    if not wo:
        raise HTTPException(status_code=404, detail=f"Workorder {workorder_id} not found in memory")

    now = datetime.now(timezone.utc).isoformat()
    next_num = len(wo.get("observations", [])) + 1
    summary_info = wo.get("summary") or {}

    complaint_caps = to_all_caps_or_none(summary_info.get("customer_complaint")) or "GENERAL EQUIPMENT INSPECTION"
    cause_caps = to_all_caps_or_none(update.cause) or to_all_caps_or_none(summary_info.get("cause"))
    correct_caps = to_all_caps_or_none(update.correct) or to_all_caps_or_none(
        update.observation if update.state == "resolved" else summary_info.get("correct")
    )

    # Keep what the technician actually said/typed; the summary lines follow it.
    note_caps = to_all_caps_or_none(update.observation)
    obs_parts = [f"NOTE: {note_caps}"] if note_caps else []
    obs_parts.append(f"CUSTOMER COMPLAINT: {complaint_caps}")
    if cause_caps:
        obs_parts.append(f"CAUSE: {cause_caps}")
    if correct_caps:
        obs_parts.append(f"CORRECT: {correct_caps}")

    new_obs = {
        "obs_id": update.obs_id or f"obs-{next_num:03d}",
        "observed_at": now,
        "source_type": update.source_type,
        "media_uri": update.media_uri,
        "subject": (update.subject or wo.get("asset", {}).get("make") or wo["asset_id"]).upper(),
        "observation": " | ".join(obs_parts),
        "confidence": update.confidence,
        "state": update.state,
        "supersedes_obs_id": update.supersedes_obs_id,
        "resolves_obs_ids": update.resolves_obs_ids,
    }

    synthetic_payload = {
        "workorder": {
            "workorder_id": wo["workorder_id"],
            "status": update.workorder_status or wo.get("status", "in_progress"),
            "priority": wo.get("priority", "medium"),
            "title": wo.get("title", workorder_id)[:200],
            "workorder_draft_timestamp": wo.get("workorder_draft_timestamp") or now,
            "original_source_data": wo.get("original_source_data") or {},
        },
        "asset": wo.get("asset", {"asset_id": wo["asset_id"]}),
        "summary": {
            **summary_info,
            "customer_complaint": complaint_caps,
            "cause": cause_caps,
            "correct": correct_caps,
        },
        "extraction_meta": wo.get("extraction_meta") or {},
        "context_memory": {
            "observations": [new_obs],
            "missing_info": [
                m for m in wo.get("missing_info", []) if m not in set(update.resolve_missing_info)
            ],
        },
    }

    updated = store.ingest_payload(synthetic_payload, resolved_missing_info=update.resolve_missing_info)

    if update.workorder_status == "closed":
        report = store.build_closeout_report(workorder_id)
        if report and not report["ready_to_close"] and not update.force_close:
            updated["status"] = "pending_review"
            store.save_workorder_memory(updated)
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Closeout blocked: resolve open observations and missing_info first, or set force_close=true.",
                    "closeout_report": report,
                },
            )

    return {"status": "updated", "workorder_memory": updated}


@app.get("/memory/workorders/{workorder_id}/closeout")
def get_closeout(workorder_id: str):
    report = store.build_closeout_report(workorder_id)
    if not report:
        raise HTTPException(status_code=404, detail=f"No context memory found for workorder {workorder_id}")
    return report


@app.get("/memory/assets/{asset_id}")
def get_asset(asset_id: str):
    return store.get_asset_memory(asset_id)