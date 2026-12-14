"""Saves inline photos from a capture into the data directory and points the observation at them."""
import base64
import re
from pathlib import Path
from typing import Any

from app.storage.ids import slugify_id, validate_id

DATA_URL_IMAGE_RE = re.compile(r"^data:image/(?P<ext>[a-zA-Z0-9+.-]+);base64,(?P<b64>.+)$", re.DOTALL)


def save_observation_images(payload: dict[str, Any], media_dir: Path) -> list[str]:
    """Write each observation's photo_base64 to media_dir/<workorder_id>/<obs_id>.<ext>.

    Sets the observation's media_uri to the path relative to the data directory
    (e.g. "media/wo-1/obs-002.jpg") and removes the base64 data.
    """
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
        match = DATA_URL_IMAGE_RE.match(b64_data)
        if match:
            ext = re.sub(r"[^a-z0-9]", "", match.group("ext").lower().replace("jpeg", "jpg")) or "jpg"
            b64_data = match.group("b64")

        try:
            img_bytes = base64.b64decode(b64_data, validate=True)
        except Exception:  # noqa: BLE001 - a broken image must not fail the whole capture
            continue

        obs_id = slugify_id(obs.get("obs_id"), f"obs-{idx:03d}")
        target_dir = media_dir / wo_id
        target_dir.mkdir(parents=True, exist_ok=True)
        img_path = target_dir / f"{obs_id}.{ext}"
        img_path.write_bytes(img_bytes)

        relative = f"{media_dir.name}/{wo_id}/{img_path.name}"
        obs["media_uri"] = relative
        obs.pop("photo_base64", None)
        saved_paths.append(relative)

    return saved_paths
