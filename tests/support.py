"""Shared helpers for tests: fixture URLs, candidate lookup and scripted proposals."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from playwright.sync_api import Page

from healrun.capture import collect_candidates, page_signature
from healrun.models import (
    Action,
    Candidate,
    FailureClass,
    HealRequest,
    Step,
    Workflow,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_url(name: str) -> str:
    """Return a ``file://`` URL for a fixture, so tests never touch the network."""
    return (FIXTURES / name).resolve().as_uri()


def make_request(
    page: Page,
    *,
    action: Action = Action.FILL,
    intent: str = "Enter the username",
    failed_selector: str = "[data-test='missing']",
    failure_class: FailureClass = FailureClass.NOT_FOUND,
    candidates: list[Candidate] | None = None,
) -> HealRequest:
    return HealRequest(
        step_id="fixture_step",
        intent=intent,
        action=action,
        failed_selector=failed_selector,
        failure_class=failure_class,
        url=page.url,
        page_signature=page_signature(page),
        candidates=candidates if candidates is not None else collect_candidates(page),
    )


def eid_for(candidates: list[Candidate], **attrs: str) -> int:
    """Find the eid of the first candidate whose attrs contain every match."""
    for candidate in candidates:
        if all(candidate.attrs.get(key) == value for key, value in attrs.items()):
            return candidate.eid
    raise AssertionError(f"no candidate with {attrs}; got {[c.attrs for c in candidates]}")


def proposal(
    *,
    eid: int | None = None,
    selector: str = "",
    confidence: float = 0.9,
    reason: str = "test proposal",
) -> str:
    return json.dumps(
        {"eid": eid, "selector": selector, "confidence": confidence, "reason": reason}
    )


def pick_proposal(attr: str, value: str, confidence: float = 0.9) -> Callable[[HealRequest], str]:
    """Return a FakeLLM response callable that points at the matching candidate."""

    def respond(request: HealRequest) -> str:
        eid = eid_for(request.candidates, **{attr: value})
        candidate = next(c for c in request.candidates if c.eid == eid)
        return proposal(eid=eid, selector=candidate.selector, confidence=confidence)

    return respond


def fixture_workflow(steps: list[Step], name: str = "fixture") -> Workflow:
    return Workflow(name=name, base_url=fixture_url("app.html"), steps=steps)
