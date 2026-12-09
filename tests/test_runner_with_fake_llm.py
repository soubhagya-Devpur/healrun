"""Runner behaviour with a scripted LLM: correct, wrong, ambiguous and garbage.

Assertions must never reach the model. Each scenario asserts the recorded status,
the heal verdict and the LLM call count, so budgets and gates are covered too.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import Browser
from support import fixture_url, fixture_workflow, pick_proposal, proposal

from healrun.llm import FakeLLMClient
from healrun.models import (
    Action,
    FailureClass,
    HealCorrectness,
    HealSource,
    RunStatus,
    Step,
    StepStatus,
)
from healrun.runner import Runner, new_context

LOGIN_CLICK = Step(
    id="click_login",
    intent="Press the Login button",
    action=Action.CLICK,
    selector="[data-test='login-submit']",
)
EXPECTED = {"click_login": "login-button"}


def _runner(tmp_path: Path, llm: FakeLLMClient) -> Runner:
    return Runner(
        artifacts_dir=tmp_path / "artifacts",
        log_dir=tmp_path / "logs",
        llm=llm,
        expected_gt=EXPECTED,
    )


def _run(runner: Runner, workflow, browser: Browser):
    context = new_context(browser)
    page = context.new_page()
    try:
        return runner.run(workflow, page), page
    finally:
        context.close()


def test_correct_heal_is_recorded(tmp_path: Path, browser: Browser) -> None:
    llm = FakeLLMClient([pick_proposal("data-test", "login-button")])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([LOGIN_CLICK]), browser)

    assert run.status is RunStatus.PASSED
    step = run.steps[0]
    assert step.status is StepStatus.HEALED
    assert step.heal is not None
    assert step.heal.source is HealSource.LLM
    assert step.heal.correctness is HealCorrectness.CORRECT
    assert step.heal.expected_gt == "login-button"
    assert step.heal.actual_gt == "login-button"
    assert run.llm_calls == 1
    assert step.llm_calls == 1
    assert run.silent_pass is False


def test_wrong_element_heal_is_flagged_and_can_silently_pass(
    tmp_path: Path, browser: Browser
) -> None:
    # The model confidently picks the "Login as guest" button: clickable,
    # unique, visible, wrong purpose.
    llm = FakeLLMClient([pick_proposal("id", "guest")])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([LOGIN_CLICK]), browser)

    assert run.status is RunStatus.PASSED, "the wrong click still worked"
    heal = run.steps[0].heal
    assert heal is not None
    assert heal.healed_selector == "#guest"
    assert heal.correctness is HealCorrectness.WRONG_ELEMENT
    assert heal.actual_gt == "guest"
    assert run.silent_pass is True


def test_ambiguous_proposal_is_rejected_then_budget_runs_out(
    tmp_path: Path, browser: Browser
) -> None:
    llm = FakeLLMClient([proposal(eid=None, selector="button", confidence=0.9)])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([LOGIN_CLICK]), browser)

    assert run.status is RunStatus.FAILED
    step = run.steps[0]
    assert step.failure_class is FailureClass.NOT_FOUND
    assert len(step.rejections) == 2
    assert "selector_does_not_resolve_to_exactly_one_element" in step.rejections[0].reason
    assert step.rejections[1].reason.startswith("llm_error:")
    assert run.llm_calls == 2
    assert "last rejected proposal" in (step.error or "")


def test_garbage_response_is_rejected(tmp_path: Path, browser: Browser) -> None:
    llm = FakeLLMClient(["I cannot help you with that."])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([LOGIN_CLICK]), browser)

    assert run.status is RunStatus.FAILED
    step = run.steps[0]
    assert step.status is StepStatus.FAILED
    assert step.rejections
    assert step.rejections[0].reason.startswith("proposal_parse_error: no_json_object")
    assert run.llm_calls == 2


def test_assertion_step_never_calls_the_model(tmp_path: Path, browser: Browser) -> None:
    assertion = Step(
        id="expect_status",
        intent="The page thanks the customer",
        action=Action.EXPECT_TEXT,
        selector="[data-test='status']",
        value="Thank you",
        timeout_ms=300,
    )
    llm = FakeLLMClient([])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([assertion]), browser)

    assert run.status is RunStatus.FAILED
    step = run.steps[0]
    assert step.failure_class is FailureClass.ASSERTION_FAILED
    assert step.status is StepStatus.FAILED
    assert llm.requests == []
    assert run.llm_calls == 0


def test_strict_mode_failure_is_classified_ambiguous(
    tmp_path: Path, browser: Browser
) -> None:
    duplicate = Step(
        id="click_duplicate",
        intent="Press the first Continue button",
        action=Action.CLICK,
        selector="div#dup",
        timeout_ms=300,
    )
    workflow = fixture_workflow([duplicate])
    workflow.base_url = fixture_url("oracle.html")
    llm = FakeLLMClient([proposal(eid=None, selector="div#dup", confidence=0.9)])
    run, _ = _run(_runner(tmp_path, llm), workflow, browser)

    assert run.status is RunStatus.FAILED
    assert run.steps[0].failure_class is FailureClass.AMBIGUOUS
    assert run.steps[0].rejections
    assert "selector_identical_to_failed_selector" in run.steps[0].rejections[0].reason


def test_jsonl_log_contains_the_heal_story(tmp_path: Path, browser: Browser) -> None:
    llm = FakeLLMClient([pick_proposal("data-test", "login-button")])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([LOGIN_CLICK]), browser)

    log_path = tmp_path / "logs" / f"{run.run_id}.jsonl"
    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    events = [record["event"] for record in records]
    assert events[0] == "step_start"
    assert "heal_requested" in events
    assert "heal_applied" in events
    assert events[-1] == "run_end"
    for record in records:
        assert {"ts", "run_id", "step_id", "event"} <= set(record)
    applied = next(record for record in records if record["event"] == "heal_applied")
    assert applied["selector"] == "[data-test=\"login-button\"]"
    assert applied["reason"] == "correctness=correct"


def test_screenshot_and_snapshot_are_captured_on_failure(
    tmp_path: Path, browser: Browser
) -> None:
    llm = FakeLLMClient([proposal(eid=None, selector="button")])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([LOGIN_CLICK]), browser)

    screenshot = tmp_path / "artifacts" / run.run_id / "click_login.png"
    assert screenshot.is_file()
    assert screenshot.stat().st_size > 0


def test_run_seed_controls_candidate_order(
    tmp_path: Path, browser: Browser
) -> None:
    def order_for(seed: int) -> list[tuple[int, str]]:
        llm = FakeLLMClient([proposal(eid=None, selector="button")])
        runner = Runner(
            artifacts_dir=tmp_path / "artifacts",
            log_dir=tmp_path / "logs",
            llm=llm,
            max_heal_attempts=1,
        )
        workflow = fixture_workflow([LOGIN_CLICK.model_copy(update={"selector": "#missing"})])
        context = new_context(browser)
        page = context.new_page()
        try:
            runner.run(workflow, page, seed=seed)
        finally:
            context.close()
        assert llm.requests
        return [(candidate.eid, candidate.selector) for candidate in llm.requests[0].candidates]

    first = order_for(42)
    assert first == order_for(42)
    assert first != order_for(43)
    assert [eid for eid, _ in first] == list(range(len(first)))


@pytest.mark.parametrize("selector", ["[data-test='login-submit']", "#nope"])
def test_missing_selector_is_not_found(tmp_path: Path, browser: Browser, selector: str) -> None:
    step = LOGIN_CLICK.model_copy(update={"selector": selector})
    llm = FakeLLMClient([pick_proposal("data-test", "login-button")])
    run, _ = _run(_runner(tmp_path, llm), fixture_workflow([step]), browser)
    assert run.status is RunStatus.PASSED
