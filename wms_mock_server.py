import base64
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import AliasChoices, BaseModel, Field

from extractor import (
    MISSING_MAKE_MODEL,
    MISSING_SERIAL,
    extract_workorder_enrichment,
    llm_settings,
    redact_pii,
    to_all_caps_or_none,
)
from memory.store import ContextMemoryStore, InvalidIdError, slugify_id, validate_id
from workorder_schema import SCHEMA_VERSION, to_v2

def load_dotenv(path: Path = Path(".env")) -> None:
    """Read KEY=VALUE lines from .env into the environment (real env vars win).
    Lets GEMINI_API_KEY live in an untracked .env file locally or in Codespaces."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        os.environ.setdefault(key, value.strip().strip("'\""))


load_dotenv()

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
    # What the technician said or typed. "observation" is still accepted from older clients.
    text: str = Field(validation_alias=AliasChoices("text", "observation"), min_length=1)
    # Optional cause/correction found in the field, applied to job line `line_no` (default 1).
    line_no: int | None = Field(default=None, ge=1)
    cause: str | None = None
    correct: str | None = None
    # Asset details read in the field (e.g. the serial plate once the mud is washed off).
    serial_number: str | None = None
    make: str | None = None
    model: str | None = None
    state: str = Field(default="in_progress", pattern="^(unverified|in_progress|resolved|superseded)$")
    supersedes_obs_id: str | None = None
    media_uri: str | None = None
    workorder_status: str | None = Field(
        default=None, pattern="^(draft|open|in_progress|pending_review|closed)$"
    )
    resolve_missing_info: list[str] = Field(default_factory=list)
    # Earlier observations that this update resolves (e.g. the closeout note resolves the
    # findings captured from the glasses/video).
    resolves_obs_ids: list[str] = Field(default_factory=list)
    force_close: bool = False


def save_observation_images(payload: dict[str, Any]) -> list[str]:
    saved_paths: list[str] = []
    wo_meta = payload.get("workorder") if isinstance(payload.get("workorder"), dict) else {}
    wo_id = validate_id(wo_meta.get("workorder_id") or "unknown_wo", "workorder_id")
    observations = payload.get("observations", [])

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


def _ai_status() -> dict[str, Any]:
    _, model, disabled_reason = llm_settings()
    return {
        "enabled": disabled_reason is None,
        "model": model,
        "reason": disabled_reason,
    }


@app.get("/")
def root():
    return {
        "status": "ok",
        "ai_extraction": _ai_status(),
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


def _process_workorder(raw_payload: dict[str, Any]) -> dict[str, Any]:
    payload = to_v2(raw_payload)
    validate_id(payload["workorder"].get("workorder_id") or "wo-unknown", "workorder_id")

    payload = extract_workorder_enrichment(payload)
    saved_images = save_observation_images(payload)
    wo_memory = store.ingest_payload(payload)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = OUT_DIR / f"wms_{stamp}.json"
    out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return {
        **store.header(wo_memory),
        "status": wo_memory.get("status"),
        "missing_info": wo_memory.get("missing_info", []),
        "extraction": wo_memory.get("extraction_meta"),
        "observations": wo_memory.get("observations", []),
        "saved_images": saved_images,
        "schema_version": SCHEMA_VERSION,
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

    job_lines = [dict(line) for line in wo.get("job_lines") or []]
    cause_caps = to_all_caps_or_none(update.cause)
    correct_caps = to_all_caps_or_none(update.correct)
    if cause_caps or correct_caps:
        line_no = update.line_no or 1
        target = next((line for line in job_lines if line.get("line_no") == line_no), None)
        if target is None:
            raise HTTPException(status_code=422, detail=f"Job line {line_no} does not exist on {workorder_id}")
        if cause_caps:
            target["cause"] = cause_caps
        if correct_caps:
            target["correct"] = correct_caps

    asset = dict(wo.get("asset") or {"asset_id": wo["asset_id"]})
    resolved_missing = list(update.resolve_missing_info)
    for field in ("serial_number", "make", "model"):
        value = to_all_caps_or_none(getattr(update, field))
        if value:
            asset[field] = value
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

    synthetic_payload = {
        "workorder": {
            "workorder_id": wo["workorder_id"],
            "status": update.workorder_status or wo.get("status", "in_progress"),
            "workorder_draft_timestamp": wo.get("workorder_draft_timestamp") or now,
        },
        "asset": asset,
        "job_lines": job_lines,
        "observations": [new_obs],
        "missing_info": [],
    }

    updated = store.ingest_payload(synthetic_payload, resolved_missing_info=resolved_missing)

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