# Context Memory & Workorder Execution Loop

## Memory Scoping
- **Workorder Memory (`<data dir>/workorders/<workorder_id>.json`):** Tracks the transcript, job lines (complaint / cause / correction per job), observations, open `missing_info`, and lifecycle status for a specific work order (schema v2, see `app/schema.py`).
- **Asset Memory (`<data dir>/assets/<asset_id>.json`):** Tracks cross-workorder history, unit number, VIN, and recent active observations for a vehicle/asset.

## Observation Lifecycle
- `unverified`: Initial capture from photo or voice/text before field check.
- `in_progress`: Actively being diagnosed or repaired during execution.
- `superseded`: Replaced by a newer or clearer observation (`supersedes_obs_id`) without erasing audit history.
- `resolved`: Confirmed fixed or verified during closeout.

## Execution Loop
1. **Pre-Job Briefing (`GET /memory/workorders/{workorder_id}/briefing`):** Pulls active observations, open questions (`missing_info`), and prior workorders on the asset.
2. **Live Field Update (`POST /memory/workorders/{workorder_id}/observations`):** Appends new observations, supersedes stale assumptions, updates workorder status, and clears resolved `missing_info`.
3. **Closeout Verification:** Compares initial fault observations against latest verified/resolved observations before marking the workorder completed.
