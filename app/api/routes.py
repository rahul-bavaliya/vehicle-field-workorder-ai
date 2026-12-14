"""HTTP routes. Each one parses the request, calls WorkorderService and maps errors to status codes."""
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.concurrency import run_in_threadpool

from app.api.access import access_code
from app.api.schemas import LiveObservationUpdate, TechReviewIn
from app.extraction.gemini import llm_settings
from app.services.workorders import (
    CloseoutBlocked,
    InvalidUpdate,
    ObservationUpdate,
    ReviewedJobLine,
    TechReview,
    WorkorderNotFound,
    WorkorderService,
)
from app.storage.ids import InvalidIdError

router = APIRouter()

CAPTURE_UI_DIR = Path(__file__).resolve().parents[2] / "capture-ui"


def _service(request: Request) -> WorkorderService:
    return request.app.state.workorders


def _not_found(workorder_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"No context memory found for workorder {workorder_id}")


@router.get("/")
def root() -> dict[str, Any]:
    _, model, disabled_reason = llm_settings()
    return {
        "status": "ok",
        "ai_extraction": {"enabled": disabled_reason is None, "model": model, "reason": disabled_reason},
        "access_code_required": bool(access_code()),
        "endpoints": [
            "POST /wms/workorders",
            "GET /memory/workorders",
            "GET /memory/workorders/{workorder_id}/briefing",
            "POST /memory/workorders/{workorder_id}/observations",
            "PUT /memory/workorders/{workorder_id}/review",
            "GET /memory/workorders/{workorder_id}/closeout",
            "GET /memory/assets/{asset_id}",
            "POST /live/sessions",
            "POST /live/sessions/{session_id}/chunks",
            "POST /live/sessions/{session_id}/finish",
            "GET /live/sessions/{session_id}",
            "POST /calls (body = call recording)",
            "GET /calls/{call_id}",
        ],
        "pages": {"capture": "/capture", "live": "/live", "workorders": "/workorders"},
    }


# The capture pages are served by the API itself, so a phone can open them over the same
# https address (Codespaces forwarded port): camera and mic only work on https or localhost.
@router.get("/capture", include_in_schema=False)
def capture_page():
    return FileResponse(CAPTURE_UI_DIR / "index.html", media_type="text/html")


@router.get("/ui/common.js", include_in_schema=False)
def common_js():
    return FileResponse(CAPTURE_UI_DIR / "common.js", media_type="text/javascript")


@router.get("/workorders", include_in_schema=False)
def workorders_page():
    return FileResponse(CAPTURE_UI_DIR / "workorders.html", media_type="text/html")


@router.get("/live", include_in_schema=False)
def live_page():
    return FileResponse(CAPTURE_UI_DIR / "live.html", media_type="text/html")


@router.post("/wms/workorders")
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

    # Extraction (AI call, media downloads) and file writes block, so run them off the event loop.
    try:
        return await run_in_threadpool(_service(request).create_from_capture, payload)
    except InvalidIdError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/memory/workorders")
def list_workorders(request: Request, status: str | None = None, limit: int = 100):
    return {"workorders": _service(request).list(status=status, limit=max(1, min(limit, 500)))}


@router.get("/memory/workorders/{workorder_id}/briefing")
def get_briefing(workorder_id: str, request: Request):
    try:
        return _service(request).briefing(workorder_id)
    except WorkorderNotFound as exc:
        raise _not_found(workorder_id) from exc


@router.post("/memory/workorders/{workorder_id}/observations")
def append_observation(workorder_id: str, update: LiveObservationUpdate, request: Request):
    try:
        updated = _service(request).add_observation(workorder_id, ObservationUpdate(**update.model_dump()))
    except WorkorderNotFound as exc:
        raise HTTPException(status_code=404, detail=f"Workorder {workorder_id} not found in memory") from exc
    except InvalidUpdate as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CloseoutBlocked as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Closeout blocked: resolve open observations and missing_info first, or set force_close=true.",
                "closeout_report": exc.report,
            },
        ) from exc
    return {"status": "updated", "workorder_memory": updated}


@router.put("/memory/workorders/{workorder_id}/review")
def review_workorder(workorder_id: str, body: TechReviewIn, request: Request):
    """The technician's corrections from the phone: asset identity and the full list of job lines."""
    data = body.model_dump()
    review = TechReview(**{**data, "job_lines": [ReviewedJobLine(**line) for line in data["job_lines"]]})
    try:
        return _service(request).review(workorder_id, review)
    except WorkorderNotFound as exc:
        raise _not_found(workorder_id) from exc
    except InvalidUpdate as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/memory/workorders/{workorder_id}/closeout")
def get_closeout(workorder_id: str, request: Request):
    try:
        return _service(request).closeout(workorder_id)
    except WorkorderNotFound as exc:
        raise _not_found(workorder_id) from exc


@router.get("/memory/assets/{asset_id}")
def get_asset(asset_id: str, request: Request):
    try:
        return _service(request).asset(asset_id)
    except InvalidIdError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
