"""Every validation gate gets a passing and a failing case.

The gates are the safety boundary: a proposal that fails any of them must never
be applied, and the rejection must explain exactly which gate failed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import Page
from support import eid_for, make_request, pick_proposal, proposal

from healrun.healer import (
    Healer,
    ProposalParseError,
    ValidationResult,
    _first_unique_selector,
    build_prompt,
    parse_proposal,
    validate_proposal,
)
from healrun.llm import FakeLLMClient
from healrun.logging_setup import JsonlLogger
from healrun.models import Action, HealProposal, HealRequest, HealSource


def validate(page: Page, request: HealRequest, raw: str) -> ValidationResult:
    return validate_proposal(page, request, parse_proposal(raw))


def reasons(result: ValidationResult) -> str:
    return " | ".join(result.reasons)


def test_gate_a_schema_parse() -> None:
    with pytest.raises(ProposalParseError, match="schema_error"):
        parse_proposal('{"eid": 1, "selector": "#x"}')
    parsed = parse_proposal(proposal(eid=1, selector="#x"))
    assert isinstance(parsed, HealProposal)
    assert parsed.confidence == 0.9


def test_gate_a_schema_missing_confidence() -> None:
    with pytest.raises(ProposalParseError, match="schema_error"):
        parse_proposal('{"eid": 1, "selector": "#x", "reason": "no confidence"}')


def test_gate_b_eid_must_exist(fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press Cancel")
    too_high = len(request.candidates) + 3
    result = validate(fixture_page, request, proposal(eid=too_high, selector="#cancel"))
    assert result.ok is False
    assert "eid_out_of_range" in reasons(result)

    good = validate(
        fixture_page,
        request,
        proposal(eid=eid_for(request.candidates, id="cancel"), selector=""),
    )
    assert good.ok is True
    assert good.selector == "#cancel"


def test_gate_c_selector_must_be_unique(fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press Cancel")
    ambiguous = validate(fixture_page, request, proposal(eid=None, selector="button"))
    assert ambiguous.ok is False
    assert "selector_does_not_resolve_to_exactly_one_element" in reasons(ambiguous)

    unique = validate(fixture_page, request, proposal(eid=None, selector="#cancel"))
    assert unique.ok is True


def test_gate_d_element_type_must_fit_action(fixture_page: Page) -> None:
    fill_request = make_request(fixture_page, action=Action.FILL, intent="Enter username")
    button_eid = eid_for(fill_request.candidates, id="login-button")
    wrong = validate(fixture_page, fill_request, proposal(eid=button_eid, selector=""))
    assert wrong.ok is False
    assert "element_type_input(submit)_fits_fill=false" in reasons(wrong)

    input_eid = eid_for(fill_request.candidates, id="user-name")
    right = validate(fixture_page, fill_request, proposal(eid=input_eid, selector=""))
    assert right.ok is True

    select_request = make_request(fixture_page, action=Action.SELECT, intent="Sort products")
    select_eid = eid_for(select_request.candidates, id="sort")
    assert validate(fixture_page, select_request, proposal(eid=select_eid)).ok is True
    assert (
        validate(fixture_page, select_request, proposal(eid=input_eid)).ok is False
    )


def test_gate_e_element_must_be_visible_and_enabled(fixture_page: Page) -> None:
    click_request = make_request(fixture_page, action=Action.CLICK, intent="Press the button")

    hidden = validate(
        fixture_page,
        click_request,
        proposal(eid=eid_for(click_request.candidates, id="hidden-button")),
    )
    assert hidden.ok is False
    assert "element_not_visible" in reasons(hidden)

    disabled = validate(
        fixture_page,
        click_request,
        proposal(eid=eid_for(click_request.candidates, id="disabled-button")),
    )
    assert disabled.ok is False
    assert "element_not_enabled" in reasons(disabled)

    visible = validate(
        fixture_page,
        click_request,
        proposal(eid=eid_for(click_request.candidates, id="cancel")),
    )
    assert visible.ok is True


def test_gate_f_confidence_threshold(fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press Cancel")
    cancel_eid = eid_for(request.candidates, id="cancel")

    too_low = validate(fixture_page, request, proposal(eid=cancel_eid, confidence=0.59))
    assert too_low.ok is False
    assert "confidence_below_threshold: 0.59 < 0.60" in reasons(too_low)

    at_threshold = validate(fixture_page, request, proposal(eid=cancel_eid, confidence=0.6))
    assert at_threshold.ok is True


def test_gate_g_selector_must_differ_from_failed_one(fixture_page: Page) -> None:
    request = make_request(
        fixture_page,
        action=Action.CLICK,
        intent="Press Cancel",
        failed_selector="#cancel",
    )
    same = validate(fixture_page, request, proposal(eid=None, selector="#cancel"))
    assert same.ok is False
    assert "selector_identical_to_failed_selector" in reasons(same)

    different = validate(fixture_page, request, proposal(eid=None, selector="#guest"))
    assert different.ok is True


def test_gate_g_checks_final_selector_not_raw_selector(fixture_page: Page) -> None:
    request = make_request(
        fixture_page,
        action=Action.CLICK,
        intent="Press Cancel",
        failed_selector="#cancel",
    )
    eid = eid_for(request.candidates, id="cancel")
    candidates = [
        candidate.model_copy(update={"selector": "button#cancel"})
        if candidate.eid == eid
        else candidate
        for candidate in request.candidates
    ]
    request = request.model_copy(update={"candidates": candidates})

    result = validate(
        fixture_page,
        request,
        proposal(eid=eid, selector="#cancel"),
    )

    assert result.ok is True
    assert result.selector == "button#cancel"


def test_eid_uses_candidate_selector_and_ignores_proposal_selector(fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press Cancel")
    eid = eid_for(request.candidates, id="cancel")
    candidates = [
        candidate.model_copy(update={"selector": "button#cancel"})
        if candidate.eid == eid
        else candidate
        for candidate in request.candidates
    ]
    request = request.model_copy(update={"candidates": candidates})

    result = validate(fixture_page, request, proposal(eid=eid, selector="#guest"))

    assert result.ok is True
    assert result.selector == "button#cancel"


def test_first_unique_selector_skips_playwright_errors(fixture_page: Page) -> None:
    assert _first_unique_selector(fixture_page, ["[", "#cancel"]) == "#cancel"


def test_first_unique_selector_does_not_suppress_unexpected_errors(
    fixture_page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raise_runtime_error(self: Page, selector: str) -> None:
        raise RuntimeError(f"unexpected selector error: {selector}")

    monkeypatch.setattr(type(fixture_page), "locator", raise_runtime_error)

    with pytest.raises(RuntimeError, match="unexpected selector error"):
        _first_unique_selector(fixture_page, ["#cancel"])


def test_no_target_proposal_is_rejected(fixture_page: Page) -> None:
    request = make_request(fixture_page)
    result = validate(fixture_page, request, proposal(eid=None, selector="", confidence=0.0))
    assert result.ok is False
    assert reasons(result) == "no_target_in_proposal"


def test_prompt_mentions_intent_url_and_eids(fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press the Cancel button")
    prompt = build_prompt(request)
    assert "Press the Cancel button" in prompt
    assert request.url in prompt
    assert f"[eid={request.candidates[0].eid}]" in prompt
    assert request.failed_selector in prompt


def test_healer_accepts_and_logs(tmp_path: Path, fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press the Cancel button")
    llm = FakeLLMClient([pick_proposal("id", "cancel")])
    logger = JsonlLogger("healer_ok", tmp_path)
    heal = Healer(llm, logger=logger)

    outcome = heal.heal(request, fixture_page)

    assert outcome.event is not None
    assert outcome.event.healed_selector == "#cancel"
    assert outcome.event.source is HealSource.LLM
    assert outcome.llm_calls == 1
    assert len(llm.requests) == 1
    records = [json.loads(line) for line in logger.path.read_text().splitlines()]
    assert [record["event"] for record in records] == ["heal_requested"]


def test_healer_rejects_and_logs_reason(tmp_path: Path, fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press the Cancel button")
    llm = FakeLLMClient([proposal(eid=None, selector="button")])
    logger = JsonlLogger("healer_reject", tmp_path)
    heal = Healer(llm, logger=logger)

    outcome = heal.heal(request, fixture_page)

    assert outcome.event is None
    assert len(outcome.rejected) == 1
    assert "selector_does_not_resolve_to_exactly_one_element" in outcome.rejected[0].reason
    lines = [json.loads(line) for line in logger.path.read_text().splitlines()]
    rejected = [line for line in lines if line["event"] == "heal_rejected"]
    assert rejected
    assert "selector_does_not_resolve" in rejected[-1]["reason"]


def test_healer_survives_llm_failure(tmp_path: Path, fixture_page: Page) -> None:
    request = make_request(fixture_page, action=Action.CLICK, intent="Press Cancel")
    heal = Healer(FakeLLMClient([]), logger=JsonlLogger("healer_llm_error", tmp_path))

    outcome = heal.heal(request, fixture_page)

    assert outcome.event is None
    assert outcome.rejected[0].reason.startswith("llm_error:")

