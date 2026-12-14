import extractor
from extractor import _deterministic_extract, extract_workorder_enrichment

TRANSCRIPT_135P = (
    "Okay, I'm at the John Deere 135P excavator on the north site. "
    "The machine is covered in mud, especially the tracks and undercarriage, there's a lot of mud and debris built up. "
    "Job today is to wash and clean the whole machine, then do a full walk-around inspection, "
    "check the tracks, rollers, hoses and the boom for any damage or leaks. "
    "Also the cab is dirty inside, floor mats and glass need cleaning. "
    "The serial plate is covered in mud so I can't read it yet."
)


def _payload(transcript):
    return {
        "workorder": {"workorder_id": "wo-lines", "title": ""},
        "asset": {},
        "summary": {"primary_symptom": transcript},
        "context_memory": {"observations": [{"obs_id": "obs-001", "source_type": "audio", "observation": transcript}]},
    }


def test_one_conversation_gives_three_job_lines():
    lines = _deterministic_extract(TRANSCRIPT_135P)["job_lines"]
    assert [line["job_type"] for line in lines] == ["machine_wash", "inspection", "cab_cleaning"]
    wash, inspection, cab = lines
    assert wash["cause"] == "THE MACHINE IS COVERED IN MUD"
    assert inspection["correct"] == "CHECK THE TRACKS ROLLERS HOSES AND THE BOOM FOR ANY DAMAGE"
    assert cab["correct"] == "CLEAN CAB FLOOR MATS AND GLASS"


def test_header_summarises_all_job_lines():
    payload = extract_workorder_enrichment(_payload(TRANSCRIPT_135P))
    title = payload["workorder"]["title"]
    assert title == "EQUIPMENT CLEANING & WASH, WALK-AROUND INSPECTION, CAB INTERIOR CLEANING"
    summary = payload["summary"]
    assert summary["customer_complaint"] == "MUD AND DEBRIS BUILDUP; MACHINE INSPECTION REQUESTED; CAB INTERIOR DIRTY"
    assert [line["line_no"] for line in summary["job_lines"]] == [1, 2, 3]
    assert payload["draft_memory"]["job_lines"] == summary["job_lines"]


def test_and_between_jobs_is_split():
    lines = _deterministic_extract("Please wash the machine and clean the cab glass.")["job_lines"]
    assert [line["job_type"] for line in lines] == ["machine_wash", "cab_cleaning"]


def test_single_job_keeps_single_line_and_header():
    payload = extract_workorder_enrichment(_payload("Bobcat T770, left track is worn, remove and replace the track."))
    lines = payload["summary"]["job_lines"]
    assert len(lines) == 1
    assert lines[0]["job_type"] == "track_service"
    assert payload["workorder"]["title"] == "SKID STEER TRACK REMOVAL"


def test_unrecognised_text_falls_back_to_one_general_line():
    lines = extract_workorder_enrichment(_payload("Customer says it makes a strange noise"))["summary"]["job_lines"]
    assert len(lines) == 1
    assert lines[0]["job_type"] == "general"


def test_llm_job_lines_are_normalised(monkeypatch):
    def fake_gemini(**_kwargs):
        return {
            "make": "john deere",
            "model": "135p",
            "job_lines": [
                {"job_type": "Machine Wash", "title": "wash machine", "customer_complaint": "muddy", "correct": "pressure wash"},
                {"title": "", "customer_complaint": ""},  # empty lines are dropped
                {"job_type": "cab_cleaning", "title": "clean cab", "customer_complaint": "dirty cab", "cause": None},
            ],
        }, {}

    monkeypatch.setenv("ENABLE_LLM_EXTRACTION", "1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(extractor, "_extract_media_parts", lambda payload: ([], []))
    monkeypatch.setattr(extractor, "_call_gemini_multimodal", fake_gemini)

    payload = extract_workorder_enrichment(_payload(TRANSCRIPT_135P))
    lines = payload["summary"]["job_lines"]
    assert payload["extraction_meta"]["source"] == "gemini"
    assert [(line["line_no"], line["job_type"], line["title"]) for line in lines] == [
        (1, "machine_wash", "WASH MACHINE"),
        (2, "cab_cleaning", "CLEAN CAB"),
    ]
    assert payload["workorder"]["title"] == "WASH MACHINE, CLEAN CAB"
