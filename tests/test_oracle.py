"""Oracle correctness on a local fixture: ground truth, verdicts and silent passes."""

from __future__ import annotations

from playwright.sync_api import Page
from support import fixture_url

from healrun.capture import build_snapshot, collect_candidates
from healrun.models import (
    Action,
    HealCorrectness,
    HealEvent,
    HealSource,
    RunResult,
    RunStatus,
    StepResult,
    StepStatus,
)
from healrun.oracle import classify_heal, detect_silent_pass, expected_gt_from_run, read_gt


def _run_with(status: RunStatus, correctness: HealCorrectness | None) -> RunResult:
    steps: list[StepResult] = []
    if correctness is not None:
        steps.append(
            StepResult(
                step_id="s",
                action=Action.CLICK,
                status=StepStatus.HEALED,
                selector_used="#a",
                heal=HealEvent(
                    step_id="s",
                    source=HealSource.LLM,
                    original_selector="#missing",
                    healed_selector="#a",
                    correctness=correctness,
                    expected_gt="login-button",
                    actual_gt=(
                        "login-button" if correctness is HealCorrectness.CORRECT else "cancel"
                    ),
                ),
            )
        )
    return RunResult(run_id="r", workflow="w", status=status, steps=steps)


def test_read_gt(page: Page) -> None:
    page.goto(fixture_url("oracle.html"))
    assert read_gt(page, "#a") == "login-button"
    assert read_gt(page, "#b") == "cancel"
    assert read_gt(page, "#c") is None
    assert read_gt(page, "div#dup") is None, "ambiguous matches must not yield a verdict"
    assert read_gt(page, "#missing") is None


def test_ground_truth_never_reaches_the_snapshot(page: Page) -> None:
    page.goto(fixture_url("oracle.html"))
    candidates = collect_candidates(page)
    snapshot = build_snapshot(page.url, "oracle", [], candidates)
    assert candidates, "fixture should expose candidates"
    assert "data-gt" not in snapshot
    assert all("data-gt" not in candidate.attrs for candidate in candidates)


def test_candidate_order_is_deterministic_for_seed(page: Page) -> None:
    page.goto(fixture_url("app.html"))

    first = collect_candidates(page, seed=42)
    repeat = collect_candidates(page, seed=42)
    different_seed = collect_candidates(page, seed=43)
    first_order = [candidate.selector for candidate in first]

    assert first_order == [candidate.selector for candidate in repeat]
    assert first_order != [candidate.selector for candidate in different_seed]
    assert [candidate.eid for candidate in first] == list(range(len(first)))
    assert {candidate.selector for candidate in first} == {
        candidate.selector for candidate in different_seed
    }


def test_classify_heal() -> None:
    assert classify_heal("login-button", "login-button") is HealCorrectness.CORRECT
    assert classify_heal("login-button", "cancel") is HealCorrectness.WRONG_ELEMENT
    assert classify_heal(None, "cancel") is HealCorrectness.UNKNOWN
    assert classify_heal("login-button", None) is HealCorrectness.UNKNOWN


def test_silent_pass_detection() -> None:
    assert detect_silent_pass(_run_with(RunStatus.PASSED, HealCorrectness.WRONG_ELEMENT)) is True
    assert detect_silent_pass(_run_with(RunStatus.PASSED, HealCorrectness.CORRECT)) is False
    assert detect_silent_pass(_run_with(RunStatus.FAILED, HealCorrectness.WRONG_ELEMENT)) is False
    assert detect_silent_pass(_run_with(RunStatus.PASSED, None)) is False


def test_golden_ground_truth_extraction() -> None:
    run = RunResult(
        run_id="r",
        workflow="w",
        status=RunStatus.PASSED,
        steps=[
            StepResult(
                step_id="login",
                action=Action.CLICK,
                status=StepStatus.OK,
                selector_used="#a",
                resolved_gt="login-button",
            ),
            StepResult(
                step_id="assert",
                action=Action.EXPECT_TEXT,
                status=StepStatus.OK,
                selector_used="#status",
                resolved_gt=None,
            ),
        ],
    )
    assert expected_gt_from_run(run) == {"login": "login-button"}
