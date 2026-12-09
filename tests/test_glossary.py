import json
from pathlib import Path

import pytest

from answer_lineage.glossary import Calculation, load_glossary, search
from answer_lineage.ledger import load_schema

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = load_schema(ROOT / "schema" / "flights.json")
GLOSSARY_FILE = ROOT / "glossary" / "flights.json"


def test_certified_measures_hold_their_signed_off_calculations() -> None:
    glossary = load_glossary(GLOSSARY_FILE, SCHEMA)

    calculations = {measure.name: measure.calculation for measure in glossary.measures}
    parts = ("Year", "Quarter", "Month")
    assert calculations == {
        "On-time rate": Calculation(
            table="flights",
            top="ArrDel15 = 0 AND Cancelled = 0 AND Diverted = 0",
            bottom=None,
            period="FlightDate",
            period_parts=parts,
        ),
        "Cancellation rate": Calculation(
            table="flights",
            top="Cancelled = 1",
            bottom=None,
            period="FlightDate",
            period_parts=parts,
        ),
    }


@pytest.mark.parametrize(
    ("words", "matched_by_name"),
    [
        ("cancelled", ["Cancellation", "Cancellation reason", "Cancellation rate"]),
        ("delays", ["Delay", "Delay cause"]),
        (
            "on-time",
            [
                "Local time",
                "Scheduled departure time",
                "Actual departure time",
                "Scheduled arrival time",
                "Actual arrival time",
                "On-time rate",
            ],
        ),
        ("summer", []),
    ],
)
def test_a_search_finds_word_forms_and_puts_name_matches_first(words, matched_by_name) -> None:
    glossary = load_glossary(GLOSSARY_FILE, SCHEMA)

    names = [entry.name for entry in search(glossary, words)]

    assert names[: len(matched_by_name)] == matched_by_name
    assert not set(names[len(matched_by_name) :]) & set(matched_by_name)
    if not matched_by_name:
        assert names == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda file: file["terms"][0]["columns"].append(
                "flights.Flight_Number_Reporting_Airline"
            ),
            "flights.Flight_Number_Reporting_Airline",
        ),
        (
            lambda file: file["measures"][0]["calculation"].update(top="ArrDel15 = 0 AND Late = 0"),
            "Late",
        ),
        (
            lambda file: file["measures"][0]["calculation"].update(period="FlightDay"),
            "FlightDay",
        ),
        (
            lambda file: file["measures"][0]["calculation"].update(top="ArrDel15 = = 0"),
            "not a SQL condition",
        ),
    ],
    ids=[
        "a term names a column the table lacks",
        "a calculation names a column the table lacks",
        "a period column the table lacks",
        "a calculation that is not SQL",
    ],
)
def test_a_glossary_that_does_not_match_the_data_is_refused(change, message, tmp_path) -> None:
    file = json.loads(GLOSSARY_FILE.read_text(encoding="utf-8"))
    change(file)
    path = tmp_path / "glossary.json"
    path.write_text(json.dumps(file), encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_glossary(path, SCHEMA)
