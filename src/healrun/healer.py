"""Ask the LLM for a replacement element, then accept it only if every gate passes.

The healer never trusts a model-written selector. It prefers the ``eid`` the
model points at, derives the selector from the captured candidate itself, and
re-checks the live page. Rejections are logged with their exact reason because
they are part of what the benchmark measures.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from pydantic import ValidationError

from .capture import describe_candidate, is_actionable
from .llm import LLMClient, LLMError
from .logging_setup import JsonlLogger
from .models import (
    HealEvent,
    HealProposal,
    HealRequest,
    HealSource,
    RejectedProposal,
)

PROMPT_VERSION = "healrun-prompt-v2"
DEFAULT_CONFIDENCE_THRESHOLD = 0.6

SYSTEM_PROMPT = (
    "You repair broken browser automation steps by choosing the element that "
    "matches the step intent. Reply with exactly one JSON object and nothing else."
)

_USER_TEMPLATE = """A browser automation step failed because the page changed.

STEP INTENT: {intent}
ACTION: {action}
FAILED SELECTOR: {failed_selector}
FAILURE CLASS: {failure_class}
CURRENT URL: {url}
ATTEMPT: {attempt}

CANDIDATE ELEMENTS (each has a stable eid):
{candidates}

Return ONLY a JSON object with this shape:
{{"eid": <integer eid or null>, "selector": "<css or playwright selector>",
  "confidence": <0..1>, "reason": "<short reason>"}}

Rules:
- Prefer "eid": pick the candidate that best matches the intent.
- If no candidate plausibly matches the intent, return
  {{"eid": null, "selector": "", "confidence": 0.0, "reason": "no candidate matches"}}.
- The selector must match exactly one element and must not be the failed selector.
- fill needs an input or textarea, select needs a <select>,
  click needs a button, link or button-like input.
- Never return a selector for a text assertion: assertions are not healed.
"""


class ProposalParseError(ValueError):
    """Raised when model output cannot be turned into a HealProposal."""


@dataclass(slots=True)
class ValidationResult:
    """Outcome of the validation gates, with every failure reason."""

    ok: bool
    selector: str | None = None
    reasons: tuple[str, ...] = ()


@dataclass(slots=True)
class HealOutcome:
    """One heal attempt: the accepted event (if any) and what was rejected."""

    event: HealEvent | None
    rejected: list[RejectedProposal] = field(default_factory=list)
    llm_calls: int = 0
    llm_latency_ms: float = 0.0


def build_prompt(request: HealRequest) -> str:
    """Render the numbered candidate list and instructions sent to the model."""
    candidates = "\n".join(describe_candidate(c) for c in request.candidates) or "(none)"
    return _USER_TEMPLATE.format(
        intent=request.intent,
        action=request.action.value,
        failed_selector=request.failed_selector,
        failure_class=request.failure_class.value,
        url=request.url,
        attempt=request.attempt,
        candidates=candidates,
    )


def build_messages(request: HealRequest) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_prompt(request)},
    ]


def strip_markdown_fences(raw: str) -> str:
    """Remove ```json ... ``` wrappers, keeping the inner text."""
    fenced = re.match(r"^\s*```(?:json|JSON)?\s*(.*?)\s*```\s*$", raw, re.DOTALL)
    if fenced:
        return fenced.group(1).strip()
    return raw.strip()


def _balanced_object(text: str, start: int) -> str | None:
    """Return the first complete JSON object starting at ``start``, if any."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _repair_truncated(fragment: str) -> str:
    """Best-effort repair of a truncated JSON object (closed strings and braces)."""
    text = fragment.strip()

    # Unterminated trailing key (``..., "rea``) or dangling key (``..., "reason":``).
    text = re.sub(r',\s*"[^"]*$', "", text)
    text = re.sub(r',\s*"[^"]*"\s*:\s*$', "", text)
    text = re.sub(r":\s*$", ": null", text)
    text = re.sub(r",\s*$", "", text)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    # Number cut mid-decimal: ``"confidence": 0.`` -> ``"confidence": 0``.
    text = re.sub(r"(:?\s*-?\d+)\.\s*$", r"\1", text)

    def _open_string(value: str) -> bool:
        escaped = False
        in_string = False
        for char in value:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = not in_string
        return in_string

    if _open_string(text):
        text += '"'
    text = re.sub(r",\s*$", "", text)

    stack: list[str] = []
    in_string = False
    escaped = False
    for char in text:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char in "{[":
            stack.append(char)
        elif char in "}]" and stack:
            stack.pop()

    closers = {"{": "}", "[": "]"}
    return text + "".join(closers[open_char] for open_char in reversed(stack))


def parse_proposal(raw: str) -> HealProposal:
    """Parse model output into a HealProposal, surviving fences and truncation."""
    if not raw or not raw.strip():
        raise ProposalParseError("empty_response")

    text = strip_markdown_fences(raw)
    start = text.find("{")
    if start == -1:
        raise ProposalParseError("no_json_object")

    candidates: list[str] = []
    balanced = _balanced_object(text, start)
    if balanced is not None:
        candidates.append(balanced)
    repaired = _repair_truncated(text[start:])
    if repaired not in candidates:
        candidates.append(repaired)

    last_json_error: str | None = None
    for candidate in candidates:
        try:
            data: Any = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_json_error = str(exc)
            continue
        if not isinstance(data, dict):
            raise ProposalParseError(f"json_is_not_an_object: {type(data).__name__}")
        try:
            return HealProposal.model_validate(data)
        except ValidationError as exc:
            first = exc.errors()[0]
            raise ProposalParseError(
                f"schema_error: {first['loc']}: {first['msg']}"
            ) from exc

    raise ProposalParseError(f"invalid_json: {last_json_error or 'no object found'}")


def _first_unique_selector(page: Page, selectors: list[str]) -> str | None:
    for selector in selectors:
        if not selector:
            continue
        try:
            if page.locator(selector).count() == 1:
                return selector
        except PlaywrightError:  # invalid selector text: try the next candidate
            continue
    return None


def validate_proposal(
    page: Page,
    request: HealRequest,
    proposal: HealProposal,
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> ValidationResult:
    """Run every gate (a is parsing, done before this call).

    Reasons are collected rather than short-circuited so a single rejection log
    line explains everything that was wrong with the proposal.
    """
    if not proposal.has_target:
        return ValidationResult(False, None, ("no_target_in_proposal",))

    reasons: list[str] = []
    candidate = None
    if proposal.eid is not None:
        if proposal.eid >= len(request.candidates):
            return ValidationResult(
                False,
                None,
                (f"eid_out_of_range: {proposal.eid} not in 0..{len(request.candidates) - 1}",),
            )
        candidate = request.candidates[proposal.eid]

    if proposal.confidence < confidence_threshold:
        reasons.append(
            f"confidence_below_threshold: {proposal.confidence:.2f} < {confidence_threshold:.2f}"
        )

    selector_options = (
        [candidate.selector]
        if candidate is not None
        else [proposal.selector.strip()]
    )
    selector = _first_unique_selector(page, selector_options)
    if selector is None:
        reasons.append("selector_does_not_resolve_to_exactly_one_element")
    else:
        actionable, reason = is_actionable(page, selector, request.action)
        if not actionable:
            reasons.append(f"element_unusable: {reason}")

    final_selector = selector or selector_options[0]
    failed = request.failed_selector.strip()
    if final_selector and final_selector.strip() == failed:
        reasons.append("selector_identical_to_failed_selector")

    if reasons:
        return ValidationResult(False, selector, tuple(reasons))
    return ValidationResult(True, selector)


class Healer:
    """One heal attempt per call: ask the model, parse, validate, log."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        logger: JsonlLogger | None = None,
    ) -> None:
        self.llm = llm
        self.confidence_threshold = confidence_threshold
        self.logger = logger

    def heal(self, request: HealRequest, page: Page) -> HealOutcome:
        """Ask the LLM once; return an accepted HealEvent or the rejection reasons."""
        self._emit(
            "heal_requested",
            request,
            reason=f"attempt {request.attempt}: {request.failure_class.value}",
        )
        started = time.perf_counter()
        try:
            raw = self.llm.propose_selector(request)
        except LLMError as exc:
            latency = (time.perf_counter() - started) * 1000
            rejected = RejectedProposal(
                attempt=request.attempt, reason=f"llm_error: {exc}"
            )
            self._emit(
                "heal_rejected",
                request,
                reason=rejected.reason,
                llm_latency_ms=latency,
            )
            return HealOutcome(None, [rejected], 1, round(latency, 2))

        latency = (time.perf_counter() - started) * 1000
        try:
            proposal = parse_proposal(raw)
        except ProposalParseError as exc:
            rejected = RejectedProposal(
                attempt=request.attempt,
                reason=f"proposal_parse_error: {exc}",
                raw_output=raw[:1200],
            )
            self._emit(
                "heal_rejected",
                request,
                reason=rejected.reason,
                llm_latency_ms=latency,
            )
            return HealOutcome(None, [rejected], 1, round(latency, 2))

        validation = validate_proposal(
            page,
            request,
            proposal,
            confidence_threshold=self.confidence_threshold,
        )
        if not validation.ok:
            rejected = RejectedProposal(
                attempt=request.attempt,
                reason="validation_rejected: " + "; ".join(validation.reasons),
                raw_output=raw[:1200],
                proposal=proposal,
            )
            self._emit(
                "heal_rejected",
                request,
                reason=rejected.reason,
                llm_latency_ms=latency,
            )
            return HealOutcome(None, [rejected], 1, round(latency, 2))

        if validation.selector is None:  # pragma: no cover - validate() guarantees it
            raise RuntimeError("validation passed without a selector")

        event = HealEvent(
            step_id=request.step_id,
            source=HealSource.LLM,
            original_selector=request.failed_selector,
            healed_selector=validation.selector,
            proposal=proposal,
            confidence=proposal.confidence,
            reason=proposal.reason,
            llm_latency_ms=round(latency, 2),
        )
        # ``heal_applied`` is logged by the runner, once the retry has succeeded.
        return HealOutcome(event, [], 1, round(latency, 2))

    def _emit(
        self,
        event: str,
        request: HealRequest,
        *,
        selector: str | None = None,
        reason: str | None = None,
        llm_latency_ms: float | None = None,
    ) -> None:
        if self.logger is None:
            return
        self.logger.emit(
            event,
            step_id=request.step_id,
            failure_class=request.failure_class.value,
            selector=selector or request.failed_selector,
            llm_latency_ms=llm_latency_ms,
            reason=reason,
            attempt=request.attempt,
        )
