"""Execute a workflow step by step, healing healable failures within strict budgets.

The runner owns the control flow: try the primary (or cached) selector, classify
the failure, capture evidence, ask the healer, retry the action, and record the
oracle's verdict. Assertions are never healed.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from playwright.sync_api import Browser, BrowserContext, Page, expect
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .cache import HealCache
from .capture import capture_failure, is_actionable, page_signature
from .healer import Healer
from .llm import LLMClient
from .logging_setup import JsonlLogger
from .models import (
    Action,
    FailureClass,
    HealEvent,
    HealRequest,
    HealSource,
    RejectedProposal,
    RunResult,
    RunStatus,
    Step,
    StepResult,
    StepStatus,
    Workflow,
)
from .oracle import classify_heal, detect_silent_pass, read_decoy_class, read_gt

DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
NAVIGATION_TIMEOUT_MS = 20_000

ANIMATION_KILLER_JS = """
(() => {
  const css = '*,*::before,*::after{transition:none!important;animation:none!important;'
    + 'scroll-behavior:auto!important;caret-color:transparent!important}';
  const install = () => {
    const style = document.createElement('style');
    style.id = 'healrun-no-animation';
    style.textContent = css;
    (document.head || document.documentElement).appendChild(style);
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', install, { once: true });
  } else {
    install();
  }
})();
"""

_ACTIONABILITY_MARKERS = (
    "not visible",
    "not enabled",
    "intercepts pointer events",
    "outside of the viewport",
    "not stable",
    "not attached",
)
_INVALID_SELECTOR_MARKERS = (
    "is not a valid selector",
    "failed to parse selector",
    "unexpected token",
    "unsupported token",
)


class RunnerError(RuntimeError):
    """Raised when the runner cannot even start (navigation, browser wiring)."""


def new_context(browser: Browser, init_scripts: Sequence[str] = ()) -> BrowserContext:
    """Create a deterministic browser context: fixed viewport, no animations."""
    context = browser.new_context(
        viewport=DEFAULT_VIEWPORT,
        locale="en-US",
        reduced_motion="reduce",
    )
    context.add_init_script(ANIMATION_KILLER_JS)
    for script in init_scripts:
        context.add_init_script(script)
    return context


def execute_step(page: Page, step: Step, selector: str) -> None:
    """Perform ``step``'s action through ``selector``; raises on any failure."""
    if step.action.requires_value and step.value is None:  # pragma: no cover - model guard
        raise RunnerError(f"step {step.id!r} needs a value")
    value = step.value if step.value is not None else ""

    locator = page.locator(selector)
    timeout = step.timeout_ms
    match step.action:
        case Action.FILL:
            locator.fill(value, timeout=timeout)
        case Action.CLICK:
            locator.click(timeout=timeout)
        case Action.SELECT:
            locator.select_option(value, timeout=timeout)
        case Action.EXPECT_TEXT:
            expect(locator).to_contain_text(value, timeout=timeout)
        case Action.EXPECT_URL_CONTAINS:
            expect(page).to_have_url(re.compile(re.escape(value)), timeout=timeout)
        case _:  # pragma: no cover - exhaustive enum
            raise RunnerError(f"unsupported action {step.action!r}")


def classify_failure(step: Step, selector: str, exc: BaseException, page: Page) -> FailureClass:
    """Map a Playwright exception to the failure taxonomy.

    Assertions are classified first and never become healable. For everything
    else the live page is the tiebreaker: a timeout with zero matches is
    ``NOT_FOUND``, while a timeout with a match is an actionability problem.
    """
    if step.action.is_assertion:
        return FailureClass.ASSERTION_FAILED

    message = str(exc).lower()
    if "strict mode violation" in message:
        return FailureClass.AMBIGUOUS
    if any(marker in message for marker in _ACTIONABILITY_MARKERS):
        return FailureClass.NOT_ACTIONABLE
    if any(marker in message for marker in _INVALID_SELECTOR_MARKERS):
        return FailureClass.OTHER

    try:
        count = page.locator(selector).count()
    except PlaywrightError:
        return FailureClass.OTHER

    if count == 0:
        return FailureClass.NOT_FOUND
    if count > 1:
        return FailureClass.AMBIGUOUS
    if isinstance(exc, PlaywrightTimeoutError) or "timeout" in message:
        return FailureClass.TIMEOUT
    return FailureClass.OTHER


class Runner:
    """Drive one workflow run: execute steps, heal when allowed, record results."""

    def __init__(
        self,
        *,
        artifacts_dir: str | Path = "artifacts",
        log_dir: str | Path = "logs",
        max_heal_attempts: int = 2,
        max_llm_calls: int = 12,
        confidence_threshold: float = 0.6,
        use_cache: bool = True,
        llm: LLMClient | None = None,
        cache: HealCache | None = None,
        expected_gt: Mapping[str, str] | None = None,
    ) -> None:
        if max_heal_attempts < 1:
            raise ValueError("max_heal_attempts must be at least 1")
        if max_llm_calls < 0:
            raise ValueError("max_llm_calls cannot be negative")
        self.artifacts_dir = Path(artifacts_dir)
        self.log_dir = Path(log_dir)
        self.max_heal_attempts = max_heal_attempts
        self.max_llm_calls = max_llm_calls
        self.confidence_threshold = confidence_threshold
        self.use_cache = use_cache
        self.cache = cache
        self.expected_gt = dict(expected_gt or {})
        self.logger: JsonlLogger | None = None
        self.healer = (
            Healer(llm, confidence_threshold=confidence_threshold) if llm is not None else None
        )

    def run(
        self,
        workflow: Workflow,
        page: Page,
        *,
        mutation: str | None = None,
        seed: int = 42,
    ) -> RunResult:
        """Navigate to the workflow base URL and execute steps in order."""
        run_id = uuid.uuid4().hex[:12]
        logger = JsonlLogger(run_id, self.log_dir)
        self.logger = logger
        if self.healer is not None:
            self.healer.logger = logger
        self._llm_calls = 0
        self._llm_latency_ms = 0.0
        started = time.perf_counter()

        try:
            page.goto(
                workflow.base_url,
                wait_until="domcontentloaded",
                timeout=NAVIGATION_TIMEOUT_MS,
            )
        except PlaywrightError as exc:
            raise RunnerError(f"could not open {workflow.base_url}: {exc}") from exc

        results: list[StepResult] = []
        status = RunStatus.PASSED
        failure_class: FailureClass | None = None

        for step in workflow.steps:
            result = self._run_step(page, step, workflow, run_id, seed)
            results.append(result)
            if result.status is StepStatus.FAILED:
                status = RunStatus.FAILED
                failure_class = result.failure_class
                break

        total_latency_ms = (time.perf_counter() - started) * 1000
        run = RunResult(
            run_id=run_id,
            workflow=workflow.name,
            status=status,
            steps=results,
            total_latency_ms=round(total_latency_ms, 2),
            llm_latency_ms=round(self._llm_latency_ms, 2),
            llm_calls=self._llm_calls,
            mutation=mutation,
            failure_class=failure_class,
        )
        run.silent_pass = detect_silent_pass(run)
        logger.emit(
            "run_end",
            reason=status.value,
            latency_ms=total_latency_ms,
            llm_latency_ms=self._llm_latency_ms,
            failure_class=failure_class.value if failure_class else None,
            llm_calls=self._llm_calls,
            heals=len(run.heals),
        )
        return run

    def _run_step(
        self, page: Page, step: Step, workflow: Workflow, run_id: str, seed: int
    ) -> StepResult:
        logger = self._require_logger()
        started = time.perf_counter()
        calls_before = self._llm_calls
        logger.emit("step_start", step_id=step.id, selector=step.selector)

        cached_selector, signature = self._cached_selector(page, workflow, step)
        selector_used = cached_selector or step.selector
        cached_source = cached_selector is not None

        gt_before_action = read_gt(page, selector_used)
        failure_class = FailureClass.OTHER
        error_message = ""
        failure_exc: BaseException | None = None
        try:
            execute_step(page, step, selector_used)
        except Exception as exc:
            failure_exc = exc
            failure_class = classify_failure(step, selector_used, exc, page)
            error_message = str(exc)
        else:
            latency_ms = (time.perf_counter() - started) * 1000
            resolved_gt = gt_before_action or read_gt(page, selector_used)
            if cached_source and cached_selector is not None:
                event = self._cache_heal_event(page, step, cached_selector)
                return self._finish_step(
                    step, StepStatus.HEALED, selector_used, latency_ms, logger,
                    heal=event, resolved_gt=resolved_gt, llm_calls=calls_before,
                )
            return self._finish_step(
                step, StepStatus.OK, selector_used, latency_ms, logger,
                resolved_gt=resolved_gt, llm_calls=calls_before,
            )

        if failure_exc is None:  # pragma: no cover - unreachable by construction
            raise RunnerError(f"step {step.id!r} failed without an exception")

        should_heal = (
            failure_class.healable
            and self.healer is not None
            and self._llm_calls < self.max_llm_calls
        )
        if not should_heal:
            # No capture: evidence is only collected when it will be used, so a
            # baseline run does not pay the healer's capture cost.
            logger.emit(
                "step_fail",
                step_id=step.id,
                failure_class=failure_class.value,
                selector=selector_used,
                latency_ms=(time.perf_counter() - started) * 1000,
                reason=error_message[:800],
            )
            return self._failed_step(
                step, selector_used, started, failure_class, error_message, [], logger,
                llm_calls=calls_before,
            )

        context = capture_failure(
            page,
            run_id=run_id,
            step=step,
            failure_class=failure_class,
            exc=failure_exc,
            seed=seed,
            artifacts_dir=self.artifacts_dir,
        )
        logger.emit(
            "step_fail",
            step_id=step.id,
            failure_class=failure_class.value,
            selector=selector_used,
            latency_ms=(time.perf_counter() - started) * 1000,
            reason=error_message[:800],
            screenshot=context.screenshot_path,
        )

        rejections: list[RejectedProposal] = []
        attempts = 0
        healed_selector = selector_used

        while (
            attempts < self.max_heal_attempts
            and self._llm_calls < self.max_llm_calls
        ):
            attempts += 1
            request = HealRequest(
                step_id=step.id,
                intent=step.intent,
                action=step.action,
                failed_selector=healed_selector,
                failure_class=failure_class,
                url=context.url,
                page_signature=context.page_signature,
                attempt=attempts,
                candidates=context.candidates,
            )
            outcome = self.healer.heal(request, page)
            self._llm_calls += outcome.llm_calls
            self._llm_latency_ms += outcome.llm_latency_ms
            rejections.extend(outcome.rejected)

            if outcome.event is None:
                continue

            event = outcome.event
            event.actual_gt = read_gt(page, event.healed_selector)
            event.decoy_class = read_decoy_class(page, event.healed_selector)
            try:
                execute_step(page, step, event.healed_selector)
            except Exception as exc:
                healed_selector = event.healed_selector
                failure_class = classify_failure(step, healed_selector, exc, page)
                error_message = str(exc)
                if not failure_class.healable:
                    break
                context = capture_failure(
                    page,
                    run_id=run_id,
                    step=step,
                    failure_class=failure_class,
                    exc=exc,
                    seed=seed,
                    artifacts_dir=self.artifacts_dir,
                )
                continue

            event.rejected = rejections
            event.expected_gt = self.expected_gt.get(step.id)
            event.actual_gt = event.actual_gt or read_gt(page, event.healed_selector)
            event.correctness = classify_heal(event.expected_gt, event.actual_gt)
            if self.use_cache and self.cache is not None:
                self.cache.put(
                    workflow.name,
                    step.id,
                    signature or context.page_signature,
                    event.healed_selector,
                )
            logger.emit(
                "heal_applied",
                step_id=step.id,
                selector=event.healed_selector,
                latency_ms=(time.perf_counter() - started) * 1000,
                llm_latency_ms=event.llm_latency_ms,
                reason=f"correctness={event.correctness.value}",
                source=event.source.value,
                rejected=len(rejections),
                decoy_class=event.decoy_class.value if event.decoy_class else None,
            )
            return self._finish_step(
                step,
                StepStatus.HEALED,
                event.healed_selector,
                (time.perf_counter() - started) * 1000,
                logger,
                heal=event,
                resolved_gt=event.actual_gt,
                llm_calls=calls_before,
            )

        return self._failed_step(
            step, healed_selector, started, failure_class, error_message, rejections, logger,
            llm_calls=calls_before,
        )

    def _cached_selector(
        self, page: Page, workflow: Workflow, step: Step
    ) -> tuple[str | None, str | None]:
        if not self.use_cache or self.cache is None or len(self.cache) == 0:
            return None, None
        signature = page_signature(page)
        entry = self.cache.get(workflow.name, step.id, signature)
        if entry is None:
            return None, signature
        usable, reason = is_actionable(page, entry.selector, step.action)
        if usable:
            return entry.selector, signature
        self.cache.drop(workflow.name, step.id, signature)
        self._require_logger().emit(
            "heal_rejected",
            step_id=step.id,
            selector=entry.selector,
            reason=f"stale_cache: {reason}",
        )
        return None, signature

    def _cache_heal_event(self, page: Page, step: Step, selector: str) -> HealEvent:
        event = HealEvent(
            step_id=step.id,
            source=HealSource.CACHE,
            original_selector=step.selector,
            healed_selector=selector,
            reason="cached heal re-verified on the live page",
        )
        event.expected_gt = self.expected_gt.get(step.id)
        event.actual_gt = read_gt(page, selector)
        event.decoy_class = read_decoy_class(page, selector)
        event.correctness = classify_heal(event.expected_gt, event.actual_gt)
        return event

    def _finish_step(
        self,
        step: Step,
        status: StepStatus,
        selector_used: str,
        latency_ms: float,
        logger: JsonlLogger,
        *,
        heal: HealEvent | None = None,
        resolved_gt: str | None = None,
        llm_calls: int,
    ) -> StepResult:
        logger.emit(
            "step_ok",
            step_id=step.id,
            selector=selector_used,
            latency_ms=latency_ms,
            reason=f"status={status.value}",
            rejected=len(heal.rejected) if heal else 0,
        )
        return StepResult(
            step_id=step.id,
            action=step.action,
            status=status,
            selector_used=selector_used,
            latency_ms=round(latency_ms, 2),
            heal=heal,
            rejections=list(heal.rejected) if heal else [],
            llm_calls=self._llm_calls - llm_calls,
            resolved_gt=resolved_gt,
        )

    def _failed_step(
        self,
        step: Step,
        selector_used: str,
        started: float,
        failure_class: FailureClass,
        error_message: str,
        rejections: Sequence[RejectedProposal],
        logger: JsonlLogger,
        *,
        llm_calls: int,
    ) -> StepResult:
        latency_ms = (time.perf_counter() - started) * 1000
        detail = f"{failure_class.value}: {error_message}"
        if rejections:
            last = rejections[-1].reason
            detail += f" | last rejected proposal: {last}"
        logger.emit(
            "step_fail",
            step_id=step.id,
            failure_class=failure_class.value,
            selector=selector_used,
            latency_ms=latency_ms,
            reason=detail[:1000],
            rejected=len(rejections),
        )
        return StepResult(
            step_id=step.id,
            action=step.action,
            status=StepStatus.FAILED,
            selector_used=selector_used,
            latency_ms=round(latency_ms, 2),
            failure_class=failure_class,
            error=detail[:1000],
            llm_calls=self._llm_calls - llm_calls,
            rejections=list(rejections),
        )

    def _require_logger(self) -> JsonlLogger:
        if self.logger is None:  # pragma: no cover - run() always sets it
            raise RunnerError("runner logger is not initialised; call run()")
        return self.logger
