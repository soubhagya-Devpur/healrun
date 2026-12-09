"""Benchmark harness: run every mutation with and without healing, then report.

Baseline and healed runs use the same seed and fresh browser contexts. Healing
uses no cache so every heal is a real model decision, not a warm-cache replay.
The oracle classifies every heal, and silent passes (a wrong-element heal that
still lets the workflow reach its final assertion) are counted as the headline
metric.
"""

from __future__ import annotations

import json
import math
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean

from playwright.sync_api import Browser, sync_playwright

from .healer import DEFAULT_CONFIDENCE_THRESHOLD, PROMPT_VERSION
from .llm import GroqClient, HeuristicLLMClient, LLMClient
from .models import (
    DecoyClass,
    FailureClass,
    HealCorrectness,
    HealEvent,
    RunResult,
    RunStatus,
    Workflow,
)
from .mutations import MUTATIONS_VERSION, available_mutations, mutation_script
from .oracle import expected_gt_from_run
from .runner import Runner, new_context
from .workflow import load_workflow

CONTROL = "none"


class BenchmarkError(RuntimeError):
    """Raised when the benchmark cannot produce trustworthy numbers."""


@dataclass(slots=True)
class BenchConfig:
    workflow_path: Path = Path("workflows/saucedemo_checkout.yaml")
    mutations: list[str] = field(default_factory=available_mutations)
    runs: int = 20
    seed: int = 42
    out_dir: Path = Path("bench/results")
    dry_run: bool = False
    headless: bool = True
    max_llm_calls: int = 12
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD


@dataclass(slots=True)
class RunRecord:
    mutation: str
    run_index: int
    seed: int
    baseline_success: bool
    baseline_failure_class: str | None
    baseline_ms: float
    healed_success: bool
    healed_failure_class: str | None
    healed_ms: float
    heals: int
    correct_heals: int
    wrong_element_heals: int
    unknown_heals: int
    silent_pass: bool
    rejected_proposals: int
    llm_calls: int
    llm_latency_ms: float
    heal_decoy_classes: list[dict[str, str | None]] = field(default_factory=list)


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a binomial proportion."""
    if total == 0:
        return 0.0, 1.0
    proportion = successes / total
    denominator = 1 + z * z / total
    centre = (proportion + z * z / (2 * total)) / denominator
    margin = (
        z * math.sqrt(proportion * (1 - proportion) / total + z * z / (4 * total * total))
        / denominator
    )
    return max(0.0, centre - margin), min(1.0, centre + margin)


def _count_heals(heals: list[HealEvent]) -> tuple[int, int, int]:
    correct = sum(1 for heal in heals if heal.correctness is HealCorrectness.CORRECT)
    wrong = sum(1 for heal in heals if heal.correctness is HealCorrectness.WRONG_ELEMENT)
    unknown = sum(1 for heal in heals if heal.correctness is HealCorrectness.UNKNOWN)
    return correct, wrong, unknown


def _run_once(
    browser: Browser,
    workflow: Workflow,
    mutation: str,
    seed: int,
    llm: LLMClient | None,
    expected_gt: dict[str, str],
    config: BenchConfig,
    artifacts_dir: Path,
    logs_dir: Path,
) -> RunResult:
    context = new_context(browser, [mutation_script(mutation, seed)])
    page = context.new_page()
    try:
        runner = Runner(
            artifacts_dir=artifacts_dir,
            log_dir=logs_dir,
            llm=llm,
            use_cache=False,
            max_llm_calls=config.max_llm_calls,
            confidence_threshold=config.confidence_threshold,
            expected_gt=expected_gt,
        )
        return runner.run(workflow, page, mutation=mutation, seed=seed)
    finally:
        context.close()


def _golden_expected_gt(
    browser: Browser,
    workflow: Workflow,
    config: BenchConfig,
    artifacts_dir: Path,
    logs_dir: Path,
) -> dict[str, str]:
    golden = _run_once(
        browser, workflow, CONTROL, config.seed, None, {}, config, artifacts_dir, logs_dir
    )
    if golden.status is not RunStatus.PASSED:
        failed = golden.failed_step
        raise BenchmarkError(
            "golden (unmutated) run failed, so ground truth is unknown: "
            f"{failed.step_id if failed else '?'} {failed.error if failed else ''}"
        )
    expected = expected_gt_from_run(golden)
    if not expected:
        raise BenchmarkError(
            "golden run recorded no data-gt ground truth; the control mutation must tag elements"
        )
    return expected


def _make_client(config: BenchConfig) -> LLMClient:
    if config.dry_run:
        return HeuristicLLMClient()
    return GroqClient()


def run_benchmark(config: BenchConfig) -> dict[str, object]:
    """Execute the benchmark and write ``results.json`` and ``results.md``."""
    if config.runs < 1:
        raise BenchmarkError("--runs must be at least 1")
    unknown = sorted(set(config.mutations) - set(available_mutations()))
    if unknown:
        raise BenchmarkError(f"unknown mutations: {unknown}")
    if not config.mutations:
        raise BenchmarkError("no mutations selected")

    workflow = load_workflow(config.workflow_path)
    config.out_dir.mkdir(parents=True, exist_ok=True)
    # Screenshots and JSONL logs go to a temp dir: writing them into the project
    # workspace caused occasional multi-second pauses that polluted wall times.
    work_dir = Path(tempfile.mkdtemp(prefix="healrun-bench-"))
    artifacts_dir = work_dir / "artifacts"
    logs_dir = work_dir / "logs"
    records: list[RunRecord] = []
    started_at = datetime.now(UTC)

    real_llm = _make_client(config) if not config.dry_run else None
    model_name = HeuristicLLMClient.model if real_llm is None else real_llm.model
    temperature = float(getattr(real_llm, "temperature", 0.0)) if real_llm else 0.0

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=config.headless)
        try:
            expected_gt = _golden_expected_gt(
                browser, workflow, config, artifacts_dir, logs_dir
            )
            print(
                f"golden run recorded {len(expected_gt)} ground-truth elements; "
                f"model={model_name}, runs={config.runs}, seed={config.seed}",
                flush=True,
            )
            for mutation in config.mutations:
                for index in range(config.runs):
                    run_seed = config.seed + index
                    baseline = _run_once(
                        browser, workflow, mutation, run_seed, None, expected_gt,
                        config, artifacts_dir, logs_dir,
                    )
                    client = real_llm if real_llm is not None else HeuristicLLMClient()
                    healed = _run_once(
                        browser, workflow, mutation, run_seed, client, expected_gt,
                        config, artifacts_dir, logs_dir,
                    )
                    correct, wrong, unknown = _count_heals(healed.heals)
                    record = RunRecord(
                        mutation=mutation,
                        run_index=index,
                        seed=run_seed,
                        baseline_success=baseline.status is RunStatus.PASSED,
                        baseline_failure_class=(
                            baseline.failure_class.value if baseline.failure_class else None
                        ),
                        baseline_ms=baseline.total_latency_ms,
                        healed_success=healed.status is RunStatus.PASSED,
                        healed_failure_class=(
                            healed.failure_class.value if healed.failure_class else None
                        ),
                        healed_ms=healed.total_latency_ms,
                        heals=len(healed.heals),
                        correct_heals=correct,
                        wrong_element_heals=wrong,
                        unknown_heals=unknown,
                        silent_pass=healed.silent_pass,
                        rejected_proposals=sum(
                            len(step.rejections) for step in healed.steps
                        ),
                        llm_calls=healed.llm_calls,
                        llm_latency_ms=healed.llm_latency_ms,
                        heal_decoy_classes=[
                            {
                                "step_id": heal.step_id,
                                "decoy_class": (
                                    heal.decoy_class.value if heal.decoy_class else None
                                ),
                                "correctness": heal.correctness.value,
                            }
                            for heal in healed.heals
                        ],
                    )
                    records.append(record)
                    print(
                        f"  {mutation:20s} run {index + 1:2d}/{config.runs} "
                        f"baseline={'pass' if record.baseline_success else 'fail'} "
                        f"healed={'pass' if record.healed_success else 'fail'} "
                        f"heals={record.heals} wrong={record.wrong_element_heals}",
                        flush=True,
                    )
        finally:
            browser.close()

    usage = getattr(real_llm, "total_usage", None)
    report = _build_report(
        config=config,
        workflow=workflow,
        records=records,
        model_name=str(model_name),
        temperature=temperature,
        expected_gt=expected_gt,
        started_at=started_at,
        usage=usage,
        work_dir=work_dir,
    )
    _write_outputs(config.out_dir, report, records)
    return report


def _build_report(
    *,
    config: BenchConfig,
    workflow: Workflow,
    records: list[RunRecord],
    model_name: str,
    temperature: float,
    expected_gt: dict[str, str],
    started_at: datetime,
    usage: dict[str, int] | None,
    work_dir: Path,
) -> dict[str, object]:
    summaries = [
        _summary(records, mutation) for mutation in config.mutations
    ]
    totals = _totals(records)
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "started_at": started_at.isoformat(timespec="seconds"),
        "prompt_version": PROMPT_VERSION,
        "mutations_version": MUTATIONS_VERSION,
        "model": model_name,
        "temperature": temperature,
        "dry_run": config.dry_run,
        "seed": config.seed,
        "runs_per_mutation": config.runs,
        "workflow": workflow.name,
        "base_url": workflow.base_url,
        "confidence_threshold": config.confidence_threshold,
        "max_llm_calls": config.max_llm_calls,
        "cache": "disabled (every heal is a fresh model decision)",
        "work_dir": str(work_dir),
        "ground_truth_elements": expected_gt,
        "token_usage": usage,
        "summaries": summaries,
        "totals": totals,
        "failure_taxonomy": _failure_taxonomy(records),
        "decoy_class_results": _decoy_class_summaries(records),
        "mutations": [asdict(record) for record in records],
    }


def _summary(records: list[RunRecord], mutation: str) -> dict[str, object]:
    subset = [record for record in records if record.mutation == mutation]
    baseline_successes = sum(1 for record in subset if record.baseline_success)
    healed_successes = sum(1 for record in subset if record.healed_success)
    added = [record.healed_ms - record.baseline_ms for record in subset]
    return {
        "mutation": mutation,
        "runs": len(subset),
        "baseline_successes": baseline_successes,
        "healed_successes": healed_successes,
        "baseline_ci": list(wilson_interval(baseline_successes, len(subset))),
        "healed_ci": list(wilson_interval(healed_successes, len(subset))),
        "correct_heals": sum(record.correct_heals for record in subset),
        "wrong_element_heals": sum(record.wrong_element_heals for record in subset),
        "unknown_heals": sum(record.unknown_heals for record in subset),
        "silent_passes": sum(1 for record in subset if record.silent_pass),
        "rejected_proposals": sum(record.rejected_proposals for record in subset),
        "llm_calls": sum(record.llm_calls for record in subset),
        "decoy_class_results": _decoy_class_summaries(subset),
        "avg_added_latency_s": round(mean(added) / 1000, 3) if added else 0.0,
    }


def _decoy_class_summaries(records: list[RunRecord]) -> dict[str, dict[str, int]]:
    summaries: dict[str, dict[str, int]] = {}
    for decoy_class in DecoyClass:
        events = [
            (record, event)
            for record in records
            for event in record.heal_decoy_classes
            if event["decoy_class"] == decoy_class.value
        ]
        summaries[decoy_class.value] = {
            "heals": len(events),
            "correct_heals": sum(
                1 for _, event in events if event["correctness"] == "correct"
            ),
            "wrong_element_heals": sum(
                1 for _, event in events if event["correctness"] == "wrong_element"
            ),
            "unknown_heals": sum(
                1 for _, event in events if event["correctness"] == "unknown"
            ),
            "silent_passes": sum(
                1
                for record in records
                if record.silent_pass
                and any(
                    event["decoy_class"] == decoy_class.value
                    and event["correctness"] == "wrong_element"
                    for event in record.heal_decoy_classes
                )
            ),
        }
    return summaries


def _totals(records: list[RunRecord]) -> dict[str, object]:
    baseline_successes = sum(1 for record in records if record.baseline_success)
    healed_successes = sum(1 for record in records if record.healed_success)
    added = [record.healed_ms - record.baseline_ms for record in records]
    return {
        "runs": len(records),
        "baseline_successes": baseline_successes,
        "healed_successes": healed_successes,
        "baseline_ci": list(wilson_interval(baseline_successes, len(records))),
        "healed_ci": list(wilson_interval(healed_successes, len(records))),
        "correct_heals": sum(record.correct_heals for record in records),
        "wrong_element_heals": sum(record.wrong_element_heals for record in records),
        "unknown_heals": sum(record.unknown_heals for record in records),
        "silent_passes": sum(1 for record in records if record.silent_pass),
        "rejected_proposals": sum(record.rejected_proposals for record in records),
        "llm_calls": sum(record.llm_calls for record in records),
        "decoy_class_results": _decoy_class_summaries(records),
        "avg_added_latency_s": round(mean(added) / 1000, 3) if added else 0.0,
    }


def _failure_taxonomy(records: list[RunRecord]) -> dict[str, dict[str, int]]:
    taxonomy: dict[str, dict[str, int]] = {
        "baseline": dict.fromkeys((failure.value for failure in FailureClass), 0),
        "healed": dict.fromkeys((failure.value for failure in FailureClass), 0),
    }
    for record in records:
        if record.baseline_failure_class:
            taxonomy["baseline"][record.baseline_failure_class] += 1
        if record.healed_failure_class:
            taxonomy["healed"][record.healed_failure_class] += 1
    return taxonomy


def _format_rate(successes: int, total: int, interval: list[float]) -> str:
    rate = 100 * successes / total if total else 0.0
    low, high = 100 * interval[0], 100 * interval[1]
    return f"{rate:.1f}% [{low:.1f}, {high:.1f}]"


def _format_seconds(value: float) -> str:
    sign = "+" if value >= 0 else ""
    return f"{sign}{value:.2f}"


def render_markdown(report: dict[str, object]) -> str:
    """Render the committed results table and its caveats."""
    summaries = report["summaries"]
    totals = report["totals"]
    taxonomy = report["failure_taxonomy"]
    class_results = report["decoy_class_results"]
    assert isinstance(summaries, list) and isinstance(totals, dict)
    assert isinstance(taxonomy, dict) and isinstance(class_results, dict)

    dry_run = bool(report["dry_run"])
    seed = int(report["seed"])
    runs_per_mutation = int(report["runs_per_mutation"])
    model = report["model"]
    lines = [
        "# healrun benchmark results",
        "",
        f"- Generated: {report['generated_at']}",
        f"- Workflow: `{report['workflow']}` against `{report['base_url']}`",
        f"- Mutation seeds: {seed}..{seed + runs_per_mutation - 1}",
        f"- Runs per mutation: {report['runs_per_mutation']}",
        f"- Prompt version: `{report['prompt_version']}`",
        f"- Model: `{model}`",
        "- Cache: disabled, so every heal is a fresh LLM decision",
        "",
    ]
    if dry_run:
        lines += [
            "> **Dry run.** Healing uses `HeuristicLLMClient` (deterministic token overlap),",
            "> not a language model. Baseline and healed successes are what the harness",
            "> measured, but the healed column is a pipeline smoke test, not model quality.",
            "",
        ]

    lines += [
        "| Mutation | Runs | Baseline success % | Healed success % | Correct heals "
        "| Wrong-element heals | Silent passes | Rejected proposals | Avg added latency (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for summary in summaries:
        assert isinstance(summary, dict)
        runs = int(summary["runs"])
        lines.append(
            "| {mutation} | {runs} | {baseline} | {healed} | {correct} | {wrong} "
            "| {silent} | {rejected} | {latency} |".format(
                mutation=summary["mutation"],
                runs=runs,
                baseline=_format_rate(
                    int(summary["baseline_successes"]), runs, summary["baseline_ci"]
                ),
                healed=_format_rate(
                    int(summary["healed_successes"]), runs, summary["healed_ci"]
                ),
                correct=summary["correct_heals"],
                wrong=summary["wrong_element_heals"],
                silent=summary["silent_passes"],
                rejected=summary["rejected_proposals"],
                latency=_format_seconds(float(summary["avg_added_latency_s"])),
            )
        )
    total_runs = int(totals["runs"])
    lines.append(
        "| **all mutations** | {runs} | {baseline} | {healed} | {correct} | {wrong} "
        "| {silent} | {rejected} | {latency} |".format(
            runs=total_runs,
            baseline=_format_rate(
                int(totals["baseline_successes"]), total_runs, totals["baseline_ci"]
            ),
            healed=_format_rate(
                int(totals["healed_successes"]), total_runs, totals["healed_ci"]
            ),
            correct=totals["correct_heals"],
            wrong=totals["wrong_element_heals"],
            silent=totals["silent_passes"],
            rejected=totals["rejected_proposals"],
            latency=_format_seconds(float(totals["avg_added_latency_s"])),
        )
    )
    lines += [
        "",
        f"Success rates show the point estimate with a 95% Wilson interval "
        f"in brackets. LLM calls: {totals['llm_calls']}. "
        f"Unknown-verdict heals: {totals['unknown_heals']}.",
        "",
        "## Failure taxonomy",
        "",
        "| Failure class | Baseline | Healed |",
        "|---|---:|---:|",
    ]
    for failure_class, counts in taxonomy["baseline"].items():
        lines.append(
            f"| {failure_class} | {counts} | {taxonomy['healed'][failure_class]} |"
        )
    lines += [
        "",
        "## Results by decoy class",
        "",
        "| Decoy class | Heals | Correct | Wrong element | Unknown | Silent passes |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for decoy_class, counts in class_results.items():
        lines.append(
            f"| {decoy_class} | {counts['heals']} | {counts['correct_heals']} "
            f"| {counts['wrong_element_heals']} | {counts['unknown_heals']} "
            f"| {counts['silent_passes']} |"
        )
    lines += [
        "",
        "> A correct pick on a `clone` is not evidence of skill; clones are",
        "> indistinguishable by design.",
        "",
    ]
    return "\n".join(lines)


def _write_outputs(
    out_dir: Path, report: dict[str, object], records: list[RunRecord]
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    results_json = out_dir / "results.json"
    results_json.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "results.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"wrote {results_json} and {out_dir / 'results.md'} ({len(records)} runs)", flush=True)
