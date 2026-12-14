from app.extraction.rules import extract_with_rules as _deterministic_extract


def test_bobcat_is_not_detected_as_caterpillar():
    result = _deterministic_extract("Bobcat T770 here, left track is worn and needs replacing.")
    assert result["make"] == "BOBCAT"
    assert result["model"] == "T770"


def test_cat_still_detected_as_caterpillar():
    assert _deterministic_extract("Cat 320 GC excavator with a hydraulic leak.")["make"] == "CATERPILLAR"


def test_john_deere_transcript():
    text = (
        "I've got the John Deere 135P here, serial number 1FF135PAASF001983. "
        "There's quite a bit of mud and debris built up around the tracks. "
        "We need to wash it."
    )
    result = _deterministic_extract(text)
    assert result["make"] == "JOHN DEERE"
    assert result["model"] == "135P"
    assert result["serial_number"] == "1FF135PAASF001983"
    assert result["workorder_title"] == "EQUIPMENT CLEANING & WASH"


def test_cause_comes_from_the_sentence_that_states_it():
    text = "Bobcat T770 serial number is ABCD12345678. The left track is worn. Replace the track."
    cause = _deterministic_extract(text)["cause"]
    assert cause == "THE LEFT TRACK IS WORN"
    assert "SERIAL" not in cause
