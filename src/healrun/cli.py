"""Command-line interface: ``healrun run`` for one workflow and ``healrun bench``."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .benchmark import BenchConfig, BenchmarkError, run_benchmark
from .cache import DEFAULT_CACHE_PATH, HealCache
from .healer import DEFAULT_CONFIDENCE_THRESHOLD
from .llm import GroqClient, HeuristicLLMClient, LLMClient, LLMError
from .models import HealCorrectness, RunResult, StepStatus
from .mutations import available_mutations, mutation_script
from .oracle import expected_gt_from_run
from .runner import Runner, RunnerError, new_context
from .workflow import WorkflowParseError, load_workflow

console = Console(stderr=False)
error_console = Console(stderr=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="healrun",
        description="Self-healing browser workflow runner with an honest benchmark.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="run one workflow")
    run_parser.add_argument("workflow", type=Path, help="path to a workflow YAML file")
    run_parser.add_argument("--base-url", default=None, help="override the workflow base URL")
    run_parser.add_argument(
        "--mutation",
        default=None,
        choices=[*available_mutations(), None],
        help="inject this UI drift before running",
    )
    run_parser.add_argument("--seed", type=int, default=42, help="mutation seed")
    run_parser.add_argument(
        "--llm",
        default="auto",
        choices=["auto", "groq", "fake", "none"],
        help="healing client: auto uses groq when GROQ_API_KEY is set, fake is offline",
    )
    run_parser.add_argument("--headed", action="store_true", help="show the browser window")
    run_parser.add_argument(
        "--no-cache", action="store_true", help="ignore and do not write the heal cache"
    )
    run_parser.add_argument("--cache-file", type=Path, default=DEFAULT_CACHE_PATH)
    run_parser.add_argument("--artifacts-dir", type=Path, default=Path("artifacts"))
    run_parser.add_argument("--log-dir", type=Path, default=Path("logs"))
    run_parser.add_argument(
        "--confidence-threshold", type=float, default=DEFAULT_CONFIDENCE_THRESHOLD
    )
    run_parser.add_argument("--max-llm-calls", type=int, default=12)

    bench_parser = subparsers.add_parser(
        "bench", help="benchmark mutations with and without healing"
    )
    bench_parser.add_argument(
        "--workflow", type=Path, default=Path("workflows/saucedemo_checkout.yaml")
    )
    bench_parser.add_argument(
        "--mutations",
        default="all",
        help=f"comma-separated list or 'all' ({', '.join(available_mutations())})",
    )
    bench_parser.add_argument("--runs", type=int, default=20, help="runs per mutation")
    bench_parser.add_argument("--seed", type=int, default=42)
    bench_parser.add_argument("--out", type=Path, default=Path("bench/results"))
    bench_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="use the offline heuristic client instead of Groq (no API calls)",
    )
    bench_parser.add_argument("--headed", action="store_true")
    bench_parser.add_argument(
        "--confidence-threshold", type=float, default=DEFAULT_CONFIDENCE_THRESHOLD
    )
    bench_parser.add_argument("--max-llm-calls", type=int, default=12)
    return parser


def _build_client(mode: str) -> LLMClient | None:
    if mode == "none":
        return None
    if mode == "fake":
        console.print("[yellow]Using the offline heuristic client; this is not a model.[/yellow]")
        return HeuristicLLMClient()
    if mode == "groq" or os.environ.get("GROQ_API_KEY"):
        return GroqClient()
    console.print(
        "[yellow]GROQ_API_KEY is not set, so healing is disabled. "
        "Add it to .env or use --llm fake.[/yellow]"
    )
    return None


def _parse_mutations(value: str) -> list[str]:
    if value.strip() == "all":
        return available_mutations()
    mutations = [part.strip() for part in value.split(",") if part.strip()]
    unknown = sorted(set(mutations) - set(available_mutations()))
    if unknown:
        raise BenchmarkError(f"unknown mutations: {unknown}")
    return mutations


def _status_markup(status: StepStatus) -> str:
    if status is StepStatus.OK:
        return "[green]ok[/green]"
    if status is StepStatus.HEALED:
        return "[yellow]healed[/yellow]"
    return "[red]failed[/red]"


def _print_run(run: RunResult) -> None:
    table = Table(title=f"healrun - {run.workflow}", show_lines=False)
    table.add_column("Step", style="bold")
    table.add_column("Status")
    table.add_column("Selector", overflow="fold")
    table.add_column("ms", justify="right")
    table.add_column("Heal")
    for step in run.steps:
        heal = ""
        if step.heal is not None:
            heal = f"{step.heal.source.value} -> {escape(step.heal.healed_selector)}"
            if step.heal.correctness is HealCorrectness.WRONG_ELEMENT:
                heal += " [red](WRONG ELEMENT)[/red]"
            elif step.heal.correctness is HealCorrectness.CORRECT:
                heal += " [green](correct)[/green]"
            if step.heal.rejected:
                heal += f" ({len(step.heal.rejected)} rejected)"
        elif step.rejections:
            heal = f"[red]{len(step.rejections)} proposal(s) rejected[/red]"
        table.add_row(
            step.step_id,
            _status_markup(step.status),
            escape(step.selector_used),
            f"{step.latency_ms:.0f}",
            heal,
        )
    console.print(table)
    status = "[green]PASSED[/green]" if run.status.value == "passed" else "[red]FAILED[/red]"
    console.print(
        f"{status}  run_id={run.run_id}  steps={len(run.steps)}  "
        f"latency={run.total_latency_ms:.0f}ms  llm_calls={run.llm_calls}  "
        f"llm_latency={run.llm_latency_ms:.0f}ms"
    )
    if run.silent_pass:
        console.print(
            "[bold red]SILENT PASS:[/bold red] a wrong-element heal still reached "
            "the final assertion."
        )
    failed = run.failed_step
    if failed is not None:
        failure = failed.failure_class.value if failed.failure_class else "FAILED"
        console.print(f"[red]{failure}:[/red] {failed.error}")


def cmd_run(args: argparse.Namespace) -> int:
    workflow = load_workflow(args.workflow, base_url=args.base_url)
    llm = _build_client(args.llm)
    cache = None if args.no_cache else HealCache(args.cache_file)
    runner = Runner(
        artifacts_dir=args.artifacts_dir,
        log_dir=args.log_dir,
        llm=llm,
        cache=cache,
        use_cache=not args.no_cache,
        max_llm_calls=args.max_llm_calls,
        confidence_threshold=args.confidence_threshold,
    )
    init_scripts = (
        [mutation_script(args.mutation, args.seed)] if args.mutation else []
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=not args.headed)
        expected_gt: dict[str, str] = {}
        if args.mutation:
            expected_gt = _golden_ground_truth(browser, workflow, args)
            runner.expected_gt = expected_gt
        context = new_context(browser, init_scripts)
        page = context.new_page()
        try:
            run = runner.run(workflow, page, mutation=args.mutation, seed=args.seed)
        finally:
            context.close()
            browser.close()
    if args.mutation and not expected_gt:
        console.print(
            "[yellow]No ground truth available; oracle verdicts will be UNKNOWN.[/yellow]"
        )
    _print_run(run)
    console.print(f"log: {runner.log_dir / (run.run_id + '.jsonl')}")
    return 0 if run.status.value == "passed" else 1


def _golden_ground_truth(
    browser,
    workflow,
    args: argparse.Namespace,
) -> dict[str, str]:
    """Run the control mutation to learn each step's original element identity."""
    context = new_context(browser, [mutation_script("none", args.seed)])
    page = context.new_page()
    try:
        golden = Runner(
            artifacts_dir=args.artifacts_dir,
            log_dir=args.log_dir,
            use_cache=False,
        ).run(workflow, page, seed=args.seed)
    finally:
        context.close()
    if golden.status.value != "passed":
        return {}
    return expected_gt_from_run(golden)


def cmd_bench(args: argparse.Namespace) -> int:
    config = BenchConfig(
        workflow_path=args.workflow,
        mutations=_parse_mutations(args.mutations),
        runs=args.runs,
        seed=args.seed,
        out_dir=args.out,
        dry_run=args.dry_run,
        headless=not args.headed,
        max_llm_calls=args.max_llm_calls,
        confidence_threshold=args.confidence_threshold,
    )
    report = run_benchmark(config)
    totals = report["totals"]
    assert isinstance(totals, dict)
    table = Table(title="healrun bench")
    table.add_column("Mutation")
    table.add_column("Runs", justify="right")
    table.add_column("Baseline", justify="right")
    table.add_column("Healed", justify="right")
    table.add_column("Correct", justify="right")
    table.add_column("Wrong", justify="right")
    table.add_column("Silent", justify="right")
    summaries = report["summaries"]
    assert isinstance(summaries, list)
    for summary in summaries:
        assert isinstance(summary, dict)
        table.add_row(
            str(summary["mutation"]),
            str(summary["runs"]),
            f"{summary['baseline_successes']}/{summary['runs']}",
            f"{summary['healed_successes']}/{summary['runs']}",
            str(summary["correct_heals"]),
            str(summary["wrong_element_heals"]),
            str(summary["silent_passes"]),
        )
    console.print(table)
    console.print(
        f"results: {args.out / 'results.md'} and {args.out / 'results.json'}  "
        f"(model={report['model']}, prompt={report['prompt_version']}, "
        f"llm_calls={totals['llm_calls']})"
    )
    if args.dry_run:
        console.print(
            "[yellow]Dry run: healed numbers come from the offline heuristic, not a model.[/yellow]"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return cmd_run(args)
        return cmd_bench(args)
    except (WorkflowParseError, BenchmarkError, LLMError, RunnerError, ValueError) as exc:
        error_console.print(f"[red]error:[/red] {exc}", markup=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
