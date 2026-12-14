"""Fill the data directory with the demo work orders and assets from seed/demo.

    python -m app.seed            # skips files that already exist
    python -m app.seed --force    # overwrite them
    python -m app.seed --legacy   # also move in work orders saved by older versions in ./memory
"""
import shutil
import sys
from pathlib import Path

from app.config import get_settings

SEED_DIR = Path(__file__).resolve().parent.parent / "seed" / "demo"


def seed(data_dir: Path, force: bool = False, source: Path = SEED_DIR) -> int:
    copied = 0
    for kind in ("workorders", "assets"):
        target = data_dir / kind
        target.mkdir(parents=True, exist_ok=True)
        for src in sorted((source / kind).glob("*.json")):
            dest = target / src.name
            if dest.exists() and not force:
                continue
            shutil.copyfile(src, dest)
            copied += 1
    return copied


if __name__ == "__main__":
    settings = get_settings()
    force = "--force" in sys.argv
    count = seed(settings.data_dir, force=force)
    print(f"Copied {count} demo file(s) into {settings.data_dir.resolve()}")
    if "--legacy" in sys.argv and Path("memory").is_dir():
        legacy = seed(settings.data_dir, force=force, source=Path("memory"))
        print(f"Copied {legacy} file(s) from ./memory (older versions); you can delete ./memory now")
