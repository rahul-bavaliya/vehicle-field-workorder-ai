import json
from datetime import datetime, timezone
from pathlib import Path
from fastapi import FastAPI, Request

app = FastAPI(title="WMS Mock Receiver")
OUT_DIR = Path("received_wms_payloads")
OUT_DIR.mkdir(exist_ok=True)


@app.post("/wms/workorders")
async def receive_workorder(request: Request):
    payload = await request.json()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = OUT_DIR / f"wms_{stamp}.json"
    out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {
        "status": "accepted_by_mock_wms",
        "saved_to": str(out_file),
        "workorder_id": payload.get("workorder", {}).get("workorder_id"),
    }