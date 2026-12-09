"""Tests for step/workflow/proposal validation and the YAML loader."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from healrun.models import Action, HealProposal, Step, Workflow
from healrun.workflow import DEFAULT_BASE_URL, WorkflowParseError, load_workflow

BUNDLED_WORKFLOW = Path(__file__).resolve().parents[1] / "workflows" / "saucedemo_checkout.yaml"


def step_data(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "id": "login",
        "intent": "Sign in",
        "action": "click",
        "selector": "#login",
    }
    data.update(overrides)
    return data


def test_click_step_has_defaults() -> None:
    step = Step.model_validate(step_data())
    assert step.timeout_ms == 3000
    assert step.value is None
    assert step.action is Action.CLICK
    assert step.action.requires_value is False


def test_fill_requires_value() -> None:
    with pytest.raises(ValidationError, match="requires a value"):
        Step.model_validate(step_data(action="fill"))


def test_click_rejects_value() -> None:
    with pytest.raises(ValidationError, match="does not take a value"):
        Step.model_validate(step_data(action="click", value="nope"))


def test_unknown_action_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Step.model_validate(step_data(action="hover"))


def test_timeout_bounds() -> None:
    with pytest.raises(ValidationError):
        Step.model_validate(step_data(timeout_ms=10))
    with pytest.raises(ValidationError):
        Step.model_validate(step_data(timeout_ms=999_999))


def test_typos_are_not_silently_ignored() -> None:
    with pytest.raises(ValidationError):
        Step.model_validate(step_data(selctor="#login"))


def test_workflow_rejects_duplicate_step_ids() -> None:
    with pytest.raises(ValidationError, match="duplicate step ids"):
        Workflow.model_validate(
            {
                "name": "dup",
                "base_url": "https://example.test",
                "steps": [step_data(), step_data()],
            }
        )


def test_workflow_requires_steps() -> None:
    with pytest.raises(ValidationError):
        Workflow.model_validate({"name": "empty", "base_url": "https://example.test", "steps": []})


def test_heal_proposal_target_and_confidence_bounds() -> None:
    no_target = HealProposal.model_validate({"eid": None, "selector": "", "confidence": 0.0})
    assert no_target.has_target is False
    assert HealProposal.model_validate({"eid": 1, "selector": "", "confidence": 0.5}).has_target
    with pytest.raises(ValidationError):
        HealProposal.model_validate({"eid": 1, "selector": "", "confidence": 1.4})


def test_bundled_workflow_is_valid() -> None:
    workflow = load_workflow(BUNDLED_WORKFLOW)
    assert workflow.name == "saucedemo_checkout"
    assert len(workflow.steps) == 15
    assert workflow.steps[0].action is Action.FILL
    assert workflow.steps[-1].action is Action.EXPECT_TEXT
    assert len(set(workflow.step_ids)) == len(workflow.steps)


def test_loader_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "wf.yaml"
    minimal = "name: t\nsteps:\n  - id: a\n    intent: x\n    action: click\n    selector: '#a'\n"
    path.write_text(minimal)

    monkeypatch.setenv("HEALRUN_BASE_URL", "https://from-env.test")
    assert load_workflow(path).base_url == "https://from-env.test"
    assert load_workflow(path, base_url="https://from-arg.test").base_url == "https://from-arg.test"

    path.write_text(
        "name: t\nbase_url: https://from-yaml.test\n"
        "steps:\n  - id: a\n    intent: x\n    action: click\n    selector: '#a'\n"
    )
    assert load_workflow(path).base_url == "https://from-yaml.test"

    monkeypatch.delenv("HEALRUN_BASE_URL")
    minimal = "name: t\nsteps:\n  - id: a\n    intent: x\n    action: click\n    selector: '#a'\n"
    path.write_text(minimal)
    assert load_workflow(path).base_url == DEFAULT_BASE_URL


def test_loader_reports_malformed_yaml(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("name: [unclosed\n")
    with pytest.raises(WorkflowParseError, match="invalid YAML"):
        load_workflow(path)


def test_loader_reports_schema_errors(tmp_path: Path) -> None:
    path = tmp_path / "schema.yaml"
    path.write_text(
        "name: t\nsteps:\n  - id: a\n    intent: x\n    action: click\n"
    )  # selector missing
    with pytest.raises(WorkflowParseError, match="invalid workflow"):
        load_workflow(path)


def test_loader_rejects_non_mapping(tmp_path: Path) -> None:
    path = tmp_path / "list.yaml"
    path.write_text("- one\n- two\n")
    with pytest.raises(WorkflowParseError, match="must be a YAML mapping"):
        load_workflow(path)


def test_loader_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(WorkflowParseError, match="not found"):
        load_workflow(tmp_path / "nope.yaml")
