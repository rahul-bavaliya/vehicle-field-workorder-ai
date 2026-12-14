"""Live capture: start a session, stream chunks (frame + audio + speech text), finish into a work order."""
from fastapi import APIRouter, HTTPException, Request

from app.api.schemas import LiveChunkIn, LiveSessionFinish, LiveSessionStart
from app.services.live import (
    InvalidChunk,
    LiveChunk,
    LiveSessionClosed,
    LiveSessionNotFound,
    LiveSessionService,
)
from app.storage.ids import InvalidIdError

router = APIRouter(prefix="/live/sessions")


def _live(request: Request) -> LiveSessionService:
    return request.app.state.live


def _errors(session_id: str, exc: Exception) -> HTTPException:
    if isinstance(exc, (LiveSessionNotFound, InvalidIdError)):
        return HTTPException(status_code=404, detail=f"Live session {session_id} not found")
    if isinstance(exc, LiveSessionClosed):
        return HTTPException(status_code=409, detail=f"Live session {session_id} is already finished")
    return HTTPException(status_code=422, detail=str(exc))


# Plain `def` routes: FastAPI runs them in its threadpool, so file writes and the AI call
# don't block other requests.
@router.post("")
def start_session(body: LiveSessionStart, request: Request):
    try:
        return _live(request).start(source=body.source, workorder_id=body.workorder_id)
    except InvalidIdError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{session_id}/chunks")
def add_chunk(session_id: str, chunk: LiveChunkIn, request: Request):
    try:
        return _live(request).add_chunk(session_id, LiveChunk(**chunk.model_dump()))
    except (LiveSessionNotFound, InvalidIdError, LiveSessionClosed, InvalidChunk) as exc:
        raise _errors(session_id, exc) from exc


@router.get("/{session_id}")
def get_session(session_id: str, request: Request):
    try:
        return _live(request).get(session_id)
    except (LiveSessionNotFound, InvalidIdError) as exc:
        raise _errors(session_id, exc) from exc


@router.post("/{session_id}/finish")
def finish_session(session_id: str, request: Request, body: LiveSessionFinish | None = None):
    try:
        return _live(request).finish(session_id, notes=body.notes if body else None)
    except (LiveSessionNotFound, InvalidIdError, LiveSessionClosed, InvalidChunk) as exc:
        raise _errors(session_id, exc) from exc
