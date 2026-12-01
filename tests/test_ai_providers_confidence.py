"""A model's confidence is a finite number from 0 to 1 (#799, DESIGN §11.1).

The parser reads the reply's ``confidence``. A JSON number in 0..1 counts,
and so does a string holding one (``"0.9"``): small local models often quote
their numbers. Anything else (``NaN``, ``Infinity``, a negative number, a
number above 1, a boolean, ``null``, any other string) makes the reply no
answer, never an answer that passes or misses the floor. Nothing is clamped.
Pure parsing: no provider, no database. The categorize pipeline's handling of
such a reply is tested in
``tests/test_categorize_ask.py`` (``TestConfidenceOutOfRange``).
"""

import pytest

from purser.ai_providers import Suggestion, _parse_reply

GROCERIES = "expenses.groceries"
SAVINGS = "[assets.savings]"
OFFERED = [GROCERIES, "expenses.dining", SAVINGS]

# The confidence as it appears in the reply's JSON text. Python's ``json``
# accepts NaN and Infinity, and ``float()`` reads "NaN" and "inf", so a model
# can send them either way.
NOT_A_CONFIDENCE = {
    "nan": "NaN",
    "infinity": "Infinity",
    "minus_infinity": "-Infinity",
    "overflow_to_infinity": "1e999",
    "negative": "-0.2",
    "above_one": "1.5",
    "percent": "95",
    "integer_above_one": "5",
    "huge_integer": "1" + "0" * 400,
    "string_nan": '"NaN"',
    "string_infinity": '"inf"',
    "string_percent": '"95"',
    "string_percent_sign": '"95%"',
    "string_negative": '"-0.1"',
    "empty_string": '""',
    "word": '"high"',
    "boolean": "true",
    "null": "null",
    "list": "[0.9]",
}


def _reply(category: str, confidence: str) -> str:
    return f'{{"category": "{category}", "confidence": {confidence}}}'


@pytest.mark.parametrize("category", [GROCERIES, SAVINGS], ids=["category", "account"])
@pytest.mark.parametrize("confidence", list(NOT_A_CONFIDENCE.values()), ids=list(NOT_A_CONFIDENCE))
def test_a_reply_without_a_usable_confidence_is_no_answer(category: str, confidence: str) -> None:
    assert _parse_reply(_reply(category, confidence), OFFERED, model="model-a") is None


@pytest.mark.parametrize(
    ("confidence", "expected"),
    [
        ("0", 0.0),
        ("0.0", 0.0),
        ("0.42", 0.42),
        ("1", 1.0),
        ("1.0", 1.0),
        # Small local models often quote their numbers (#799).
        ('"0.9"', 0.9),
        ('" 1 "', 1.0),
        ('"0"', 0.0),
    ],
)
def test_a_number_from_0_to_1_is_taken_as_given(confidence: str, expected: float) -> None:
    suggestion = _parse_reply(_reply(SAVINGS, confidence), OFFERED, model="model-a")
    assert suggestion == Suggestion(category_path=SAVINGS, confidence=expected, model="model-a")


def test_a_reply_without_the_field_keeps_the_default() -> None:
    suggestion = _parse_reply(f'{{"category": "{GROCERIES}"}}', OFFERED, model="model-a")
    assert suggestion is not None and suggestion.confidence == 0.5


@pytest.mark.parametrize("confidence", [float("nan"), float("inf"), -0.01, 1.01, 95.0])
def test_no_suggestion_holds_a_confidence_outside_0_to_1(confidence: float) -> None:
    """What the ask record and the bars rely on, whoever builds a Suggestion."""
    with pytest.raises(ValueError, match="from 0 to 1"):
        Suggestion(category_path=GROCERIES, confidence=confidence, model="model-a")
