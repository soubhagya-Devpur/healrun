"""Ground-truth judgment of heals using the hidden ``data-gt`` tag.

Every mutation tags each element it touches with ``data-gt`` derived from the
element's original identity, and the golden run records the same identity for
each step. Comparing the two tells us whether a heal picked the intended
element or merely a working-looking one.
"""

from __future__ import annotations

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from .models import DecoyClass, HealCorrectness, RunResult, RunStatus


def read_gt(page: Page, selector: str) -> str | None:
    """Read ``data-gt`` from the single element matched by ``selector``."""
    locator = page.locator(selector)
    try:
        if locator.count() != 1:
            return None
        return locator.get_attribute("data-gt")
    except Exception:  # an unreadable element is unknown, never "correct"
        return None


def read_decoy_class(page: Page, selector: str) -> DecoyClass | None:
    """Read the hidden class marker from a uniquely resolved decoy element."""
    locator = page.locator(selector)
    try:
        if locator.count() != 1:
            return None
        value = locator.get_attribute("data-hr-decoy-class")
        return DecoyClass(value) if value is not None else None
    except PlaywrightError:
        return None


def classify_heal(expected_gt: str | None, actual_gt: str | None) -> HealCorrectness:
    """Compare the intended element with the one the heal actually used."""
    if expected_gt is None or actual_gt is None:
        return HealCorrectness.UNKNOWN
    if expected_gt == actual_gt:
        return HealCorrectness.CORRECT
    return HealCorrectness.WRONG_ELEMENT


def detect_silent_pass(result: RunResult) -> bool:
    """True when the workflow passed end to end despite a wrong-element heal."""
    return result.status is RunStatus.PASSED and any(
        heal.correctness is HealCorrectness.WRONG_ELEMENT for heal in result.heals
    )


def expected_gt_from_run(result: RunResult) -> dict[str, str]:
    """Extract the per-step ground truth recorded by a golden (unmutated) run."""
    expected: dict[str, str] = {}
    for step in result.steps:
        if step.resolved_gt is not None:
            expected[step.step_id] = step.resolved_gt
    return expected
