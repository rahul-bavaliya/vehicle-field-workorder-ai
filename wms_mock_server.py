import base64
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="WMS Mock Receiver")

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

DATA_URL_RE = re.compile(r"^data:image/(?P<ext>[a-zA-Z0-9+.-]+);base64,(?P<b64>.+)$", re.DOTALL)


def save_observation_images(payload: dict) -> list[str]:
    saved_paths: list[str] = []
    wo_id = payload.get("workorder", {}).get("workorder_id") or "unknown_wo"
    observations = payload.get("context_memory", {}).get("observations", [])

    for idx, obs in enumerate(observations, start=1):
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

        obs_id = obs.get("obs_id") or f"obs-{idx:03d}"
        target_dir = DATA_DIR / wo_id
        target_dir.mkdir(parents=True, exist_ok=True)
        img_path = target_dir / f"{obs_id}.{ext}"
        img_path.write_bytes(img_bytes)

        obs["media_uri"] = str(img_path)
        obs.pop("photo_base64", None)  # keep JSON lean once image file is saved
        saved_paths.append(str(img_path))

    return saved_paths


@app.get("/")
async def root():
    return {"status": "ok", "endpoint": "/wms/workorders"}


@app.post("/wms/workorders")
async def receive_workorder(request: Request):
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=400, detail="Request body is empty; expected JSON payload")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

    saved_images = save_observation_images(payload)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = OUT_DIR / f"wms_{stamp}.json"
    out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return {
        "status": "accepted_by_mock_wms",
        "saved_to": str(out_file),
        "saved_images": saved_images,
        "workorder_id": payload.get("workorder", {}).get("workorder_id"),
    }