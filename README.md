# vehicle-field-workorder-ai

Demo: turn what a technician sees and says (Meta glasses / phone video, photos, voice) into a clean, ALL CAPS draft work order, then keep it up to date in the field until closeout.

## Flow

1. **Capture** (`capture-ui/index.html`): record or paste the transcript, attach a photo, audio or video (frames are pulled from the video in the browser), or paste media links. Press **Send** to post the payload to `POST /wms/workorders`. If the server can't be reached the payload is queued in the browser and can be retried.
2. **Extract** (`app/extraction/`): pulls MAKE, MODEL, SERIAL NUMBER, WORKORDER TITLE, CUSTOMER COMPLAINT, CAUSE and CORRECT from the transcript and media. When the technician asks for several jobs in one conversation ("wash the machine, do a walk-around inspection, clean the cab"), each job becomes its own entry in `JOB LINES` (job type, title, complaint, cause, correction), and the header fields summarise all of them. With `GEMINI_API_KEY` set it sends the transcript, photos, video and audio to Gemini; otherwise (or if the call fails) it uses deterministic rules on the transcript and says so in the response. PII (emails, phone numbers) is redacted.
3. **Context memory** (`app/storage/json_store.py`): the draft is stored per work order (`<data dir>/workorders/<id>.json`) and per asset (`<data dir>/assets/<id>.json`).
4. **Execute**: `GET /memory/workorders/{id}/briefing` for the pre-job briefing, `POST /memory/workorders/{id}/observations` for live notes (supersede an older observation with `supersedes_obs_id`, resolve earlier ones with `resolves_obs_ids`, clear questions with `resolve_missing_info`).
5. **Close out**: `GET /memory/workorders/{id}/closeout` shows blockers. Posting `workorder_status: "closed"` is refused (409, status set to `pending_review`) while observations or missing info are still open, unless `force_close` is set. The capture UI resolves the open observations when you close, after you confirm.

## Project layout

```
app/
  main.py                 FastAPI app factory (create_app), wires settings + service + routes
  config.py               settings from env / .env (data dir, AI key)
  api/
    routes.py             HTTP endpoints only: parse request, call the service, map errors
    live_routes.py        live capture session endpoints (/live/sessions)
    call_routes.py        phone call recording upload (/calls)
    access.py             optional access code (VFW_ACCESS_CODE)
    schemas.py            request models (live observation update, live sessions)
  services/
    workorders.py         use cases: create draft from capture, live update, briefing, closeout
    media.py              saves photos from a capture into the data dir
    live.py               live capture sessions: store chunks, merge audio, pick key frames, noise stats, build the WO
    calls.py              phone call recordings: save the file, build the WO from the conversation
  extraction/
    pipeline.py           AI first, rules as fallback; fills job lines, asset, missing info
    gemini.py             Gemini multimodal call (transcript + photo + video + audio)
    media.py              collects the capture's media for the AI
    rules.py              rule-based job lines / make / model / serial from the transcript
    text.py               PII redaction, ALL CAPS, short phrases
  storage/
    json_store.py         work order + asset memory as JSON files (atomic writes)
    ids.py                safe ids for file names
  schema.py               payload schema v2, v1 conversion, header fields
  seed.py                 python -m app.seed: copy demo data into the data dir
capture-ui/index.html     capture page: upload files or paste links (served at /capture)
capture-ui/live.html      live capture page: camera, virtual camera or shared tab, resume, review (served at /live)
capture-ui/workorders.html  work order list with recordings and AI accuracy (served at /workorders)
capture-ui/common.js      server address + access code shared by the pages
schemas/                  JSON schema of the capture payload
examples/                 example payload
seed/demo/                demo work orders and assets (read-only source for app.seed)
tests/                    pytest
wms_mock_server.py        shim so the old run command keeps working
```

## Data

Code and data are separate. All runtime data goes to the data directory, `./data` by default (git-ignored), or wherever `VFW_DATA_DIR` points:

```
data/
  workorders/<workorder_id>.json   work order memory
  assets/<asset_id>.json           asset history
  media/<workorder_id>/<obs>.jpg   photos from captures (observation media_uri is relative to data/)
  payloads/<workorder_id>_<time>.json   copy of each processed capture
  live/<session_id>/               live sessions: recording.webm, session_audio.wav, frames/, session.json
  calls/<call_id>/                 phone calls: recording.<ext>, call.json
```

`python -m app.seed` copies the demo data from `seed/demo/` into it. If you ran an older version, `python -m app.seed --legacy` also copies the work orders it saved in `./memory`; after that you can delete `./memory` and `./received_wms_payloads`.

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

Extraction adds `job_lines` (one per job: `line_no`, `job_type`, `title`, `customer_complaint`, `cause`, `correct`) and fills in the asset and title. The header CUSTOMER COMPLAINT / CAUSE / CORRECT are derived from the job lines, not stored. Older v1 payloads (`summary` / `context_memory` / `media_inputs`) and work order files saved by older versions are still accepted and converted (`app/schema.py`).

Live updates (`POST /memory/workorders/{id}/observations`) take `text` (or the older `observation`), an optional `line_no` with `cause` / `correct` to update one job line, and `serial_number` / `make` / `model` when they are read in the field (this clears the matching `missing_info` entry and moves the work order off the "unknown" asset).

The create response is the ALL CAPS header plus `JOB LINES`, `status`, `missing_info`, `extraction` (source, fallback reason, warnings, evidence, tokens), `observations` and `saved_images`. A missing serial or make/model is added to `missing_info`.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m app.seed          # optional: load the demo work orders into ./data
uvicorn app.main:app --reload --port 8000   # the old "uvicorn wms_mock_server:app" still works
```

The server also serves the capture pages: open `http://localhost:8000/capture` (upload or link media) or `http://localhost:8000/live` (live capture). On a phone, open the Codespaces **https** address of port 8000 (camera and microphone only work over https or on localhost).

Try it without the UI:

```bash
curl -s -X POST localhost:8000/wms/workorders -H 'content-type: application/json' \
  -d @examples/wms_workorder_payload.json
```

### Live capture (phone camera, virtual camera or a shared tab)

`/live` turns the browser into a live capture device:

1. Pick the source: the phone's rear camera, any camera the browser sees (including **OBS Virtual Camera**), or **Share a tab or screen** (desktop Chrome/Edge).
2. Press **Start live capture**, walk around the machine and describe the jobs. Every 3/5/10 seconds the page sends one camera frame, that stretch of audio (16 kHz WAV, microphone and tab audio mixed) and any live captions to `POST /live/sessions/{id}/chunks`.
3. Press **Finish & create WO**. The server joins the audio into one recording, picks up to 16 frames spread over the session, and builds the draft work order with the same extraction as `/wms/workorders` (Gemini when a key is set, otherwise the rules on the captions and typed notes).

Everything is saved under `data/live/<session_id>/`: `recording.webm` (the full video with sound, recorded by the browser and uploaded in segments with each chunk), `session_audio.wav` (the full audio, joined on finish), `frames/` and `audio/` (per chunk) and `session.json`. The work order keeps references to them in `RECORDINGS` (on the create response, briefing and closeout): each entry has `kind` (video, audio, frames), `uri` (path in the data dir) and `url` to play it from the API (`GET /live/sessions/{id}/recording`, `/audio`, `/frames/{name}`).

The AI gets the session audio, plus the video itself when audio and video together fit in one request (about 15 MB), with 4 stills; longer sessions send 16 stills instead of the video.

**Testing with a YouTube video as if a phone were streaming it:** play the video in OBS (Browser or Media source), click *Start Virtual Camera*, then pick *OBS Virtual Camera* on `/live`. Or choose *Share a tab or screen*, pick the tab playing the video and turn on *Also share tab audio*.

API: `POST /live/sessions` → `POST /live/sessions/{id}/chunks` (`seq`, `t_sec`, `frame`, `audio`, `video`, `speech_text`; a resent `seq` is ignored) → `POST /live/sessions/{id}/finish` (optional `notes`). `GET /live/sessions/{id}` shows progress and the result.

### Noisy shops

Repair shops are loud (impact wrenches, compressors, radios, other bays). The system handles it in three places:

1. **On the phone:** the microphone is opened with the browser's noise suppression, echo cancellation and auto gain. A level meter on `/live` shows the background noise and tells the technician live when it is too loud ("Noisy shop: speak up, hold the phone closer, say serial numbers twice"). Each chunk sends its measured noise level (`audio_level`: `noise_db`, `speech_db`, `level`).
2. **On the server:** the noise levels are summed up per session (`noise` on `GET /live/sessions/{id}`: share of noisy / too noisy chunks, median background dBFS). When the shop was noisy, the AI is told so and asked not to guess unclear words or numbers; when it was too noisy, the work order carries a warning to check every line.
3. **In the AI:** the prompt tells Gemini to ignore machines and other people's conversations, to add a missing info entry instead of guessing a serial or a number, and to rate the audio (`audio_quality`: good, noisy, unusable, in `extraction_meta`). Noisy or unusable audio adds a warning to the work order.

Best results: a headset or a clip-on (lavalier) mic on the technician, which helps far more than any software filter, and the technician reviewing the draft in **Review & correct**.

### Work orders from phone call recordings

A customer calling the shop ("my excavator is leaking hydraulic oil at the Main St site, it's down") can become a draft work order:

- On `/live`, use **Or: a phone call recording**: pick the file (MP3, M4A, WAV, AAC, OGG, FLAC, WebM, MP4; up to 300 MB), add notes if you like, upload. The page shows upload progress and waits for the work order, then the same Review & correct form.
- API: `POST /calls?filename=<name>&notes=<text>` with the raw file as the body (`Content-Type` = the audio type). Returns `call_id`; poll `GET /calls/{id}` until `status` is `finished`. `GET /calls/{id}/recording` plays it back, `POST /calls/{id}/retry` retries a failed one.

The AI tells the customer and the shop apart, turns the customer's complaints into job lines (cause left empty unless known, correct = the next step such as DIAGNOSE), and adds a `CALL` block: summary, location, urgency (DOWN, SOON, ROUTINE) and requested date. Urgency sets the priority (DOWN = high). Phone numbers and emails are left out. The recording is linked in `RECORDINGS` (kind `call`). Calls up to about 14 MB go inline; longer ones use the Gemini Files API. Without `GEMINI_API_KEY` only the typed notes are used.

Most call recorders (and Android's built-in recorder) save M4A or MP3, which work. AMR / 3GP are not supported by the AI: convert them to MP3 first. Recording calls needs the other person's consent in many places: say "this call is recorded" at the start.

Live calls (the AI listening while the call happens, e.g. through Twilio) are a later step, once the shop's phone system is known.

### Field test checklist

**Server (Codespaces)**
1. `git pull`, then set Codespaces secrets (or `.env`): `GEMINI_API_KEY` (required: without it the AI does not watch or listen to anything) and `VFW_ACCESS_CODE` (any phrase; the public URL is otherwise open to anyone who has it).
2. Start the server: `uvicorn app.main:app --host 0.0.0.0 --port 8000`. Check `GET /`: `ai_extraction.enabled` must be `true` and `access_code_required` `true`.
3. In the Ports tab make port 8000 **Public** and copy its https address. Keep the codespace running during the test (it stops after the idle timeout; data in `./data` survives a stop but not deleting the codespace, so download `data/` after the test).

**Each technician's phone (Android, Chrome)**
1. Open `https://<codespace>-8000.app.github.dev/live`, enter the access code once, allow camera and microphone. Add it to the home screen.
2. Captions are off by default on Android (they can mute the recording); the AI listens to the recorded audio.
3. Keep the screen on and the page open while recording. If the signal drops, chunks are kept on the phone and sent when it's back; if the page closes, reopen it and choose **Send & build WO** or **Continue recording**.
4. After **Finish**, wait for the work order (a long walkaround can take a minute), then fix anything wrong in **Review & correct** and tap **Confirm work order**.

**Noise:** watch the level meter; if it says too noisy, step away from the running machine or use a headset mic.

**What to capture:** say each job out loud ("wash the machine", "inspect the boom hoses", "clean the cab"), say or show the serial/PIN plate and the model decal, and point the camera at anything wrong while you describe it.

**After the test:** `/workorders` lists every work order with its recordings and shows how often the AI was right (job lines kept, missed, removed, asset corrected), measured from the technicians' reviews. Each reviewed work order keeps the AI's original draft in `ai_draft` and the differences in `review`.

**Long walkarounds:** finishing runs in the background and the page waits for it. Recordings too large for one AI request are uploaded with the Gemini Files API, so the whole video is analysed; if that upload fails the AI gets the audio and 16 stills and the work order says so.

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

Tests write to a temporary folder and never touch your data directory.

## Scaling

The demo runs as one process with JSON files on local disk, which is fine for a pilot with a handful of technicians. For many sites and technicians, swap these pieces (the service layer stays the same):

- **Storage:** `JsonWorkorderStore` → a database (e.g. Postgres with JSONB for job lines/observations). Files have no cross-process locking, so two server workers updating the same work order can overwrite each other.
- **Media:** photos and video go to object storage (S3/GCS) with signed upload URLs instead of base64 inside the JSON request.
- **AI calls:** live sessions already build the work order in a background thread; at scale use a job queue and workers with retries and per-key rate limits (Gemini calls take seconds to minutes and have quotas).
- **Security:** `VFW_ACCESS_CODE` is one shared code for a field test. For production add per-user authentication and tenant/site separation, and set `VFW_CORS_ORIGINS` to your real front-end origin(s).
