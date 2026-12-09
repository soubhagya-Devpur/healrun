"""Parsing tests: fences, prose, truncation and outright garbage.

Recovery is best effort. A response that is missing a required field must still
be rejected, because a silently defaulted confidence is how a bad heal slips
through.
"""

from __future__ import annotations

import pytest

from healrun.healer import ProposalParseError, parse_proposal, strip_markdown_fences

VALID = [
    (
        '{"eid": 3, "selector": "#cancel", "confidence": 0.9, "reason": "ok"}',
        3,
        "#cancel",
        0.9,
    ),
    (
        '```json\n{"eid": 2, "selector": "#a", "confidence": 0.8, "reason": "fenced"}\n```',
        2,
        "#a",
        0.8,
    ),
    (
        'Sure, here is the answer: {"eid": 1, "selector": "#b", "confidence": 0.7, '
        '"reason": "prose"} Hope this helps!',
        1,
        "#b",
        0.7,
    ),
    (
        '{"eid": 4, "selector": "#c", "confidence": 0.8, "reason": "the element looks',
        4,
        "#c",
        0.8,
    ),
    (
        '{"eid": 5, "selector": "#d", "confidence": 0.75,}',
        5,
        "#d",
        0.75,
    ),
    (
        '{"eid": 6, "selector": "#e", "confidence": 0.7, "reason":',
        6,
        "#e",
        0.7,
    ),
    (
        '{"eid": 7, "selector": "#f", "confidence": 0.',
        7,
        "#f",
        0.0,
    ),
    (
        '{"eid": 8, "selector": "#g", "confidence": 0.6',
        8,
        "#g",
        0.6,
    ),
    (
        '{"eid": 9, "selector": "#h", "confidence": 0.66, "rea',
        9,
        "#h",
        0.66,
    ),
    (
        '```\n{"eid": 10, "selector": "#i", "confidence": 0.5}\n```',
        10,
        "#i",
        0.5,
    ),
    (
        '{"eid": "11", "selector": "#j", "confidence": 0.9, "reason": "string eid"}',
        11,
        "#j",
        0.9,
    ),
    (
        '\n\n  {"eid": 12,\n   "selector": "#k",\n   "confidence": 0.85,\n'
        '   "reason": "multi\\nline"}\n\n',
        12,
        "#k",
        0.85,
    ),
]


@pytest.mark.parametrize(("raw", "eid", "selector", "confidence"), VALID)
def test_valid_and_recoverable_outputs(
    raw: str, eid: int, selector: str, confidence: float
) -> None:
    parsed = parse_proposal(raw)
    assert parsed.eid == eid
    assert parsed.selector == selector
    assert parsed.confidence == confidence


INVALID = [
    ("", "empty_response"),
    ("   \n\t ", "empty_response"),
    ("I think it is the Login button.", "no_json_object"),
    ("[1, 2, 3]", "no_json_object"),
    ("{'eid': 1, 'selector': '#x', 'confidence': 0.9}", "invalid_json"),
    ('{"eid": 1, "selector": "#x"}', "schema_error"),
    ('{"eid": 1, "selector": "#x", "confidence": 2.0}', "schema_error"),
    ('{"eid": -2, "selector": "#x", "confidence": 0.9}', "schema_error"),
    ('{"eid": 1, "selector": "#x", "confidence": "high"}', "schema_error"),
    ("```json\nnot json at all\n```", "no_json_object"),
]


@pytest.mark.parametrize(("raw", "reason"), INVALID)
def test_unusable_outputs_are_rejected(raw: str, reason: str) -> None:
    with pytest.raises(ProposalParseError, match=reason):
        parse_proposal(raw)


def test_no_target_proposal_parses_but_has_no_target() -> None:
    parsed = parse_proposal(
        '{"eid": null, "selector": "", "confidence": 0.0, "reason": "no candidate"}'
    )
    assert parsed.has_target is False


def test_strip_fences_leaves_plain_text_alone() -> None:
    assert strip_markdown_fences("  plain  ") == "plain"
    assert strip_markdown_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
