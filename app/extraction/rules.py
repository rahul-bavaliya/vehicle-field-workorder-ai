"""Rule-based extraction from the transcript: make/model/serial and one job line per job.
Used when the AI is off or fails."""
import re
from typing import Any

from app.extraction.text import MAX_WO_TITLE_LEN, clamp_title, shorten_phrase, strip_urls_and_placeholders


# Order matters: the first match wins. Word boundaries on both sides keep "cat" from
# matching inside words such as "Bobcat" or "location".
KNOWN_MAKES: list[tuple[str, str]] = [
    (r"\b(?:john\s+deere|jd)\b", "JOHN DEERE"),
    (r"\bbobcat\b", "BOBCAT"),
    (r"\b(?:caterpillar|cat)\b", "CATERPILLAR"),
    (r"\bkubota\b", "KUBOTA"),
    (r"\bkomatsu\b", "KOMATSU"),
    (r"\btakeuchi\b", "TAKEUCHI"),
    (r"\bvolvo\b", "VOLVO"),
    (r"\bcase\b(?=\s+[A-Z]{0,3}\d)", "CASE"),  # "Case 580", not "in case"
    (r"\bford\b", "FORD"),
]

CAUSE_KEYWORDS = ("mud", "debris", "buildup", "built up", "leak", "seepage", "worn", "crack", "loose", "broken", "damaged")

CORRECTION_KEYWORDS = ("track removal", "track remov", "clean", "wash", "replace", "tighten", "torque", "repair")

def _sentence_with_keyword(text: str, keywords: tuple[str, ...]) -> str | None:
    """Return the first sentence that mentions one of the keywords."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        lowered = sentence.lower()
        if any(k in lowered for k in keywords):
            return sentence
    return None

MAX_JOB_LINES = 10

MAX_CORRECT_WORDS = 12

_SENTENCE_SPLIT_RE = re.compile(
    r"(?<=[.!?;])\s+|\n+|,?\s+\b(?:then|and then|also|plus)\b\s+"
    # "wash the machine and clean the cab" -> two clauses (split on "and" before a job verb)
    r"|,?\s+and\s+(?=(?:wash|clean|check|inspect|do|replace|repair|remove|install|tighten)\b)",
    re.IGNORECASE,
)

_WASH_WORDS = ("mud", "wash", "clean", "debris", "dirty")

_WASH_AREAS = ("tracks", "undercarriage", "bucket", "boom", "engine bay", "radiator")

_CAB_ITEMS = ("floor mats", "mats", "glass", "windows", "windshield", "seat", "dash", "controls", "joysticks")

def _split_clauses(text: str) -> list[str]:
    return [c.strip(" ,") for c in _SENTENCE_SPLIT_RE.split(text or "") if c and c.strip(" ,")]

def _has(text: str, words: tuple[str, ...]) -> bool:
    return any(w in text for w in words)

_TRAILING_FILLER = {"FOR", "ANY", "THE", "AND", "OR", "OF", "TO", "A", "AN", "WITH"}

def _phrase_from(clause: str, starters: tuple[str, ...], max_words: int) -> str | None:
    """Words from the first starter found (in priority order) onwards,
    e.g. "check the tracks, rollers and hoses"."""
    lowered = clause.lower()
    for starter in starters:
        pos = lowered.find(starter)
        if pos >= 0:
            words = shorten_phrase(clause[pos:], max_words=max_words).split()
            while words and words[-1] in _TRAILING_FILLER:
                words.pop()
            return " ".join(words) or None
    return None

def detect_job_lines(text: str) -> list[dict[str, Any]]:
    """Split a technician's conversation into separate job lines (one per requested job).

    Each line has job_type, title, customer_complaint, cause and correct (ALL CAPS).
    Lines are ordered by where the job is first mentioned.
    """
    clauses = _split_clauses(text)
    found: dict[str, dict[str, Any]] = {}

    def add(job_type: str, index: int, line: dict[str, Any], words: tuple[str, ...] = ()) -> None:
        if job_type not in found:
            # Order by clause, then by where in the clause the job is mentioned.
            positions = [clauses[index].lower().find(w) for w in words if w in clauses[index].lower()]
            found[job_type] = {"job_type": job_type, "_index": (index, min(positions, default=0)), **line}

    wash_areas: list[str] = []
    for idx, clause in enumerate(clauses):
        low = clause.lower()
        is_cab = "cab" in low
        # The parts of the clause that are not about the cab, so "mud in the tracks, and the
        # cab needs cleaning" still yields the machine wash as well as the cab job.
        non_cab = " ".join(seg for seg in re.split(r",|\band\b", low) if "cab" not in seg)

        if is_cab and _has(low, ("clean", "dirty", "wipe", "vacuum", "mats", "glass", "wash")):
            items = [i for i in _CAB_ITEMS if i in low]
            if "floor mats" in items and "mats" in items:
                items.remove("mats")
            detail = " AND ".join(i.upper() for i in items)
            add("cab_cleaning", idx, {
                "title": "CAB INTERIOR CLEANING",
                "customer_complaint": "CAB INTERIOR DIRTY",
                "cause": None,
                "correct": f"CLEAN CAB {detail}".strip() if detail else "CLEAN CAB INTERIOR",
            }, ("cab",))

        if "track" in low and _has(low, ("remov", "replace", "install")):
            add("track_service", idx, {
                "title": "SKID STEER TRACK REMOVAL",
                "customer_complaint": "SKID STEER TRACK REMOVAL NEEDED",
                "cause": None,
                "correct": "SKID STEER TRACK REMOVAL",
            })
        elif _has(non_cab, _WASH_WORDS):
            add("machine_wash", idx, {
                "title": "EQUIPMENT CLEANING & WASH",
                "customer_complaint": "MUD AND DEBRIS BUILDUP",
                "cause": None,
                "correct": "WASH AND CLEAN MACHINE",
            }, _WASH_WORDS)
            wash_areas.extend(a for a in _WASH_AREAS if a in non_cab and a not in wash_areas)

        if _has(low, ("inspect", "walk-around", "walk around", "walkaround", "check ")):
            scope = _phrase_from(clause, ("check ", "inspect"), max_words=MAX_CORRECT_WORDS)
            add("inspection", idx, {
                "title": "WALK-AROUND INSPECTION",
                "customer_complaint": "MACHINE INSPECTION REQUESTED",
                "cause": None,
                "correct": scope or "PERFORM WALK-AROUND INSPECTION",
            })

        if not is_cab and _has(low, ("leak", "seepage", "crack", "broken", "worn", "loose", "damaged")) and _has(
            low, ("repair", "replace", "fix", "tighten", "torque", "needs", "need")
        ):
            add("repair", idx, {
                "title": shorten_phrase(clause, max_words=5) + " REPAIR",
                "customer_complaint": shorten_phrase(clause, max_words=7),
                "cause": None,
                "correct": _phrase_from(clause, ("repair", "replace", "fix", "tighten", "torque"), 6),
            })

    # A cause is attached to the job whose clauses state it (mud -> wash, worn track -> track).
    cause_map = {
        "machine_wash": ("mud", "debris", "buildup", "built up"),
        "track_service": ("worn", "crack", "broken", "damaged", "loose"),
        "repair": ("leak", "seepage", "crack", "broken", "worn", "loose", "damaged"),
    }
    segments = [seg.strip() for seg in re.split(r"[.!?;,\n—–]+|\s-\s|\band\b", text) if seg.strip()]
    for job_type, keywords in cause_map.items():
        if job_type in found:
            segment = next(
                (seg for seg in segments if "cab" not in seg.lower() and any(k in seg.lower() for k in keywords)),
                None,
            )
            if segment:
                found[job_type]["cause"] = shorten_phrase(segment, max_words=8)

    if "machine_wash" in found and wash_areas:
        areas = " AND ".join(a.upper() for a in wash_areas)
        found["machine_wash"]["correct"] = f"WASH MACHINE & CLEAN {areas}"

    lines = sorted(found.values(), key=lambda line: line.pop("_index"))
    return lines[:MAX_JOB_LINES]

def extract_with_rules(text: str) -> dict[str, Any]:
    clean_text = strip_urls_and_placeholders(text).strip()
    lowered = clean_text.lower()

    make = None
    for pattern, name in KNOWN_MAKES:
        if re.search(pattern, clean_text, re.IGNORECASE):
            make = name
            break

    model = None
    model_match = re.search(r"\b(333G|135P|320\s*GC|F-?550)\b", clean_text, re.IGNORECASE)
    if not model_match and make:
        # Generic fallback: the first token right after the make that contains a digit,
        # e.g. "BOBCAT T770" -> "T770", "KUBOTA SVL 75" is not matched on purpose.
        make_word = re.escape(make.split()[-1])
        model_match = re.search(
            rf"\b{make_word}\s+([A-Z]{{0,4}}-?\d{{2,5}}[A-Z]{{0,3}})\b", clean_text, re.IGNORECASE
        )
    if model_match:
        model = re.sub(r"\s+", " ", model_match.group(1)).upper()

    serial_number = None
    serial_match = re.search(r"\b(?:serial(?:\s+number)?|s/n)\s*(?:is|:)?\s*([A-Z0-9]{8,20})\b", clean_text, re.IGNORECASE)
    if serial_match:
        serial_number = serial_match.group(1).upper()

    if "track" in lowered and any(w in lowered for w in ("remov", "replace", "install", "service")):
        short_job = "SKID STEER TRACK REMOVAL"
        complaint = "SKID STEER TRACK REMOVAL NEEDED"
    elif any(w in lowered for w in ("mud", "clean", "wash")):
        short_job = "EQUIPMENT CLEANING & WASH"
        complaint = "MUD AND DEBRIS BUILDUP"
    else:
        short_job = shorten_phrase(clean_text, max_words=5)
        complaint = shorten_phrase(clean_text, max_words=7)

    cause = None
    cause_sentence = _sentence_with_keyword(clean_text, CAUSE_KEYWORDS)
    if cause_sentence:
        # Use the sentence that states the cause, not the start of the transcript
        # (which is usually the make/model/serial introduction).
        cause = shorten_phrase(cause_sentence, max_words=6)

    correction = None
    if any(k in lowered for k in CORRECTION_KEYWORDS):
        correction = short_job

    job_lines = detect_job_lines(clean_text)
    if not job_lines:
        job_lines = [{
            "job_type": "general",
            "title": short_job,
            "customer_complaint": complaint,
            "cause": cause,
            "correct": correction,
        }]

    return {
        "make": make,
        "model": model,
        "serial_number": serial_number,
        "workorder_title": clamp_title(short_job, MAX_WO_TITLE_LEN),
        "customer_complaint": complaint,
        "cause": cause,
        "correct": correction,
        "job_lines": job_lines,
    }
