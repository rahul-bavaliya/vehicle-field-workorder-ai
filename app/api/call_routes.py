"""Phone call recordings -> draft work order. Upload the raw file as the request body:

    curl -X POST "localhost:8000/calls?filename=call.mp3" -H "Content-Type: audio/mpeg" --data-binary @call.mp3

The work order is built in the background: poll GET /calls/{call_id} until "finished" or "failed".
"""
import tempfile

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from app.services.calls import MAX_CALL_BYTES, CallBusy, CallNotFound, CallService, InvalidCall
from app.storage.ids import InvalidIdError

router = APIRouter(prefix="/calls")


def _calls(request: Request) -> CallService:
    return request.app.state.calls


@router.post("")
async def upload_call(
    request: Request,
    filename: str | None = None,
    notes: str | None = None,
    workorder_id: str | None = None,
    wait: bool = False,
):
    # Spool the body to a temp file (large recordings never sit in memory), then hand it over.
    with tempfile.SpooledTemporaryFile(max_size=8_000_000) as spool:
        size = 0
        async for block in request.stream():
            size += len(block)
            if size > MAX_CALL_BYTES:
                raise HTTPException(status_code=413, detail=f"Call recording is larger than {MAX_CALL_BYTES // 1_000_000} MB")
            spool.write(block)
        spool.seek(0)
        try:
            return await run_in_threadpool(
                _calls(request).upload, spool, request.headers.get("content-type"),
                filename, notes, workorder_id, wait,
            )
        except InvalidIdError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except InvalidCall as exc:
            raise HTTPException(status_code=415 if "Unsupported" in str(exc) else 422, detail=str(exc)) from exc


@router.get("/{call_id}")
def get_call(call_id: str, request: Request):
    try:
        return _calls(request).get(call_id)
    except (CallNotFound, InvalidIdError) as exc:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found") from exc


@router.post("/{call_id}/retry")
def retry_call(call_id: str, request: Request, wait: bool = False):
    try:
        return _calls(request).retry(call_id, wait=wait)
    except (CallNotFound, InvalidIdError) as exc:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found") from exc
    except CallBusy as exc:
        raise HTTPException(status_code=409, detail=f"Call {call_id} is not failed; nothing to retry") from exc


@router.get("/{call_id}/recording")
def get_call_recording(call_id: str, request: Request):
    try:
        path, mime = _calls(request).recording(call_id)
    except (CallNotFound, InvalidIdError) as exc:
        raise HTTPException(status_code=404, detail=f"No recording for call {call_id}") from exc
    return FileResponse(path, media_type=mime, filename=f"{call_id}-{path.name}", content_disposition_type="inline")
