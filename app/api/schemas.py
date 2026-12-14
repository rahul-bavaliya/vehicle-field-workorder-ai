"""HTTP request models."""
from pydantic import AliasChoices, BaseModel, Field


class LiveObservationUpdate(BaseModel):
    obs_id: str | None = None
    source_type: str = Field(default="text", pattern="^(audio|image|video|text|fused)$")
    # What the technician said or typed. "observation" is still accepted from older clients.
    text: str = Field(validation_alias=AliasChoices("text", "observation"), min_length=1)
    # Optional cause/correction found in the field, applied to job line `line_no` (default 1).
    line_no: int | None = Field(default=None, ge=1)
    cause: str | None = None
    correct: str | None = None
    # Asset details read in the field (e.g. the serial plate once the mud is washed off).
    serial_number: str | None = None
    make: str | None = None
    model: str | None = None
    state: str = Field(default="in_progress", pattern="^(unverified|in_progress|resolved|superseded)$")
    supersedes_obs_id: str | None = None
    media_uri: str | None = None
    workorder_status: str | None = Field(
        default=None, pattern="^(draft|open|in_progress|pending_review|closed)$"
    )
    resolve_missing_info: list[str] = Field(default_factory=list)
    # Earlier observations that this update resolves (e.g. the closeout note resolves the
    # findings captured from the glasses/video).
    resolves_obs_ids: list[str] = Field(default_factory=list)
    force_close: bool = False


class LiveSessionStart(BaseModel):
    source: str | None = Field(default="camera", max_length=40)
    workorder_id: str | None = None


class AudioLevelIn(BaseModel):
    noise_db: float = Field(ge=-120, le=10)
    speech_db: float = Field(ge=-120, le=10)
    level: str = Field(pattern="^(ok|noisy|too_noisy)$")


class LiveChunkIn(BaseModel):
    seq: int = Field(ge=0, le=1_000_000)
    t_sec: float = Field(default=0, ge=0)
    frame: str | None = None
    audio: str | None = None
    video: str | None = None
    audio_level: AudioLevelIn | None = None
    speech_text: str | None = Field(default=None, max_length=5000)


class LiveSessionFinish(BaseModel):
    notes: str | None = Field(default=None, max_length=5000)


class ReviewedJobLineIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    job_type: str = Field(default="general", max_length=40)
    customer_complaint: str | None = Field(default=None, max_length=500)
    cause: str | None = Field(default=None, max_length=500)
    correct: str | None = Field(default=None, max_length=500)


class TechReviewIn(BaseModel):
    job_lines: list[ReviewedJobLineIn] = Field(min_length=1, max_length=20)
    make: str | None = Field(default=None, max_length=80)
    model: str | None = Field(default=None, max_length=80)
    serial_number: str | None = Field(default=None, max_length=80)
    resolved_missing_info: list[str] = Field(default_factory=list, max_length=50)
    notes: str | None = Field(default=None, max_length=2000)
    reviewer: str | None = Field(default=None, max_length=80)
    status: str = Field(default="pending_review", pattern="^(in_progress|pending_review)$")
