"""Safe ids: every id that becomes a file name goes through here."""
import re

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class InvalidIdError(ValueError):
    """Raised when an id cannot be used safely as a file name."""


def validate_id(value: str, kind: str = "id") -> str:
    """Reject ids that could escape the memory folders (e.g. "../../x")."""
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value) or ".." in value:
        raise InvalidIdError(
            f"Invalid {kind} {value!r}: use letters, digits, '.', '_' or '-' (max 128 chars)."
        )
    return value


def slugify_id(value: str, fallback: str) -> str:
    """Turn free text (e.g. a serial number or asset id from a payload) into a safe id."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-.")
    slug = slug.replace("..", ".")[:128]
    return slug or fallback
