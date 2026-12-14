# vehicle-field-workorder-ai

Demo: turn what a technician sees and says (Meta glasses / phone video, photos, voice) into a clean, ALL CAPS draft work order, then keep it up to date in the field until closeout.

## Flow

1. **Capture** (`capture-ui/index.html`): record or paste the transcript, attach a photo, audio or video (frames are pulled from the video in the browser), or paste media links. Press **Send** to post the payload to `POST /wms/workorders`. If the server can't be reached the payload is queued in the browser and can be retried.
2. **Extract** (`extractor.py`): pulls MAKE, MODEL, SERIAL NUMBER, WORKORDER TITLE, CUSTOMER COMPLAINT, CAUSE and CORRECT from the transcript and media. When the technician asks for several jobs in one conversation ("wash the machine, do a walk-around inspection, clean the cab"), each job becomes its own entry in `JOB LINES` (job type, title, complaint, cause, correction), and the header fields summarise all of them. With `GEMINI_API_KEY` set it sends the transcript, photos, video and audio to Gemini; otherwise (or if the call fails) it uses deterministic rules on the transcript and says so in the response. PII (emails, phone numbers) is redacted.
3. **Context memory** (`memory/store.py`): the draft is stored per work order (`memory/workorders/<id>.json`) and per asset (`memory/assets/<id>.json`).
4. **Execute**: `GET /memory/workorders/{id}/briefing` for the pre-job briefing, `POST /memory/workorders/{id}/observations` for live notes (supersede an older observation with `supersedes_obs_id`, resolve earlier ones with `resolves_obs_ids`, clear questions with `resolve_missing_info`).
5. **Close out**: `GET /memory/workorders/{id}/closeout` shows blockers. Posting `workorder_status: "closed"` is refused (409, status set to `pending_review`) while observations or missing info are still open, unless `force_close` is set. The capture UI resolves the open observations when you close, after you confirm.

See `docs/context-memory-design.md` for the memory design and `schemas/workorder_context.schema.json` for the payload.

## Payload (schema v2)

```json
{
  "schema_version": "2.0",
  "workorder": { "workorder_id": "wo-…", "status": "draft", "priority": "medium", "title": "", "created_at": "…" },
  "asset": { "asset_id": null, "make": null, "model": null, "serial_number": null, "unit_number": null, "vin": null },
  "transcript": "what the technician said",
  "media": { "video_url": null, "audio_url": null, "image_url": null },
  "observations": [
    { "obs_id": "obs-001", "observed_at": "…", "source_type": "audio", "text": "…", "media_uri": null, "state": "unverified" }
  ],
  "missing_info": []
}
```

Extraction adds `job_lines` (one per job: `line_no`, `job_type`, `title`, `customer_complaint`, `cause`, `correct`) and fills in the asset and title. The header CUSTOMER COMPLAINT / CAUSE / CORRECT are derived from the job lines, not stored. Older v1 payloads (`summary` / `context_memory` / `media_inputs`) and work order files saved by older versions are still accepted and converted (`workorder_schema.py`).

Live updates (`POST /memory/workorders/{id}/observations`) take `text` (or the older `observation`), an optional `line_no` with `cause` / `correct` to update one job line, and `serial_number` / `make` / `model` when they are read in the field (this clears the matching `missing_info` entry and moves the work order off the "unknown" asset).

The create response is the ALL CAPS header plus `JOB LINES`, `status`, `missing_info`, `extraction` (source, fallback reason, warnings, evidence, tokens), `observations` and `saved_images`. A missing serial or make/model is added to `missing_info`.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn wms_mock_server:app --reload --port 8000
```

Open `capture-ui/index.html` in a browser (for a phone on the same network, serve the folder with `python -m http.server 5500 -d capture-ui` and set the endpoint field to `http://<your-computer-ip>:8000/wms/workorders`).

Try it without the UI:

```bash
curl -s -X POST localhost:8000/wms/workorders -H 'content-type: application/json' \
  -d @examples/wms_workorder_payload.json
```

### AI extraction (photo, video, audio and transcript)

With a Gemini API key set, every capture sends the transcript **and** all media to Gemini: photos, video frames and clips, audio recordings, and linked media URLs (up to ~18 MB per request). Gemini reads decals and the serial/PIN plate, listens to the audio, and returns the job lines, make/model/serial, what still needs confirming, and the evidence it used. Without a key, or if the call fails, the built-in rules use the transcript only, and the response says so in `extraction.fallback_reason` and `extraction.warnings` (the capture page shows this too).

Set the key one of these ways (never commit it):

- **GitHub Codespaces:** add a Codespaces secret named `GEMINI_API_KEY` (GitHub → Settings → Codespaces → New secret, give it access to this repository), then rebuild or restart the codespace.
- **Local or in the codespace terminal:** `cp .env.example .env` and put the key in `.env` (git-ignored), or `export GEMINI_API_KEY=...` before starting uvicorn.

Optional: `GEMINI_MODEL` (default `gemini-3.5-flash-lite`; or e.g. `gemini-3.6-flash`), `ENABLE_LLM_EXTRACTION=0` to force the rules.

Check it is on: `curl localhost:8000/` shows `"ai_extraction": {"enabled": true, ...}`. After a capture, `extraction.source` is `gemini` and `extraction.media_analyzed` is `true`.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

Tests write to a temporary folder and never touch `memory/` or `data/`.
