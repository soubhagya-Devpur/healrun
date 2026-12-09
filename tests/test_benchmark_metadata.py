"""Reproducibility metadata and default run budgets."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from healrun.benchmark import BenchConfig, RunRecord, _build_report, _write_outputs
from healrun.cli import build_parser
from healrun.healer import PROMPT_VERSION
from healrun.models import Action, Step, Workflow
from healrun.mutations import MUTATIONS_VERSION
from healrun.runner import Runner


def test_default_llm_call_cap_is_twelve() -> None:
    parser = build_parser()
    run_args = parser.parse_args(["run", "workflow.yaml"])
    bench_args = parser.parse_args(["bench"])

    assert Runner().max_llm_calls == 12
    assert BenchConfig().max_llm_calls == 12
    assert run_args.max_llm_calls == 12
    assert bench_args.max_llm_calls == 12


def test_results_json_records_versions_model_and_temperature(tmp_path: Path) -> None:
    config = BenchConfig(mutations=["none"], runs=1, out_dir=tmp_path)
    workflow = Workflow(
        name="fixture",
        base_url="file:///fixture.html",
        steps=[Step(id="click", intent="Click button", action=Action.CLICK, selector="#button")],
    )
    record = RunRecord(
        mutation="none",
        run_index=0,
        seed=42,
        baseline_success=True,
        baseline_failure_class=None,
        baseline_ms=0.0,
        healed_success=True,
        healed_failure_class=None,
        healed_ms=0.0,
        heals=1,
        correct_heals=1,
        wrong_element_heals=0,
        unknown_heals=0,
        silent_pass=False,
        rejected_proposals=0,
        llm_calls=0,
        llm_latency_ms=0.0,
        heal_decoy_classes=[
            {
                "step_id": "click",
                "decoy_class": "clone",
                "correctness": "correct",
            }
        ],
    )
    report = _build_report(
        config=config,
        workflow=workflow,
        records=[record],
        model_name="test-model",
        temperature=0.25,
        expected_gt={},
        started_at=datetime.now(UTC),
        usage=None,
        work_dir=tmp_path,
    )

    _write_outputs(tmp_path, report, [record])
    results = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))

    assert results["prompt_version"] == PROMPT_VERSION == "healrun-prompt-v2"
    assert results["mutations_version"] == MUTATIONS_VERSION == "v2"
    assert results["model"] == "test-model"
    assert results["temperature"] == 0.25
    assert results["mutations"][0]["heal_decoy_classes"][0]["decoy_class"] == "clone"
    assert results["decoy_class_results"]["clone"]["correct_heals"] == 1
    assert "not evidence of skill" in (tmp_path / "results.md").read_text(encoding="utf-8")
