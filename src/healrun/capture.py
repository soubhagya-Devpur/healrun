"""Capture failure evidence: screenshot, page signature and a trimmed candidate list.

The snapshot deliberately contains only interactive elements plus a short
heading/landmark outline. That keeps the LLM prompt small and prevents page copy
from drowning out the element list. Every candidate carries a stable ``eid`` so
the model can point at an element instead of writing a selector from memory.

Playwright removed its accessibility snapshot API (``page.accessibility``), so the
outline is built from headings, landmarks and ARIA roles in the DOM instead. The
ground-truth ``data-gt`` attribute is never collected, so it cannot leak into a
prompt.
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

from .models import Action, Candidate, FailureClass, FailureContext, Step

MAX_SNAPSHOT_CHARS = 24_000  # roughly 6000 tokens at 4 characters per token
MAX_TEXT_CHARS = 80

_KEEP_ATTRS = (
    "id",
    "name",
    "type",
    "role",
    "aria-label",
    "placeholder",
    "href",
    "data-test",
    "data-testid",
)

_COLLECT_JS = """
() => {
  const INTERACTIVE = 'input,button,a,select,textarea,[role]';
  const KEEP = ['id', 'name', 'type', 'role', 'aria-label', 'placeholder', 'href',
                'data-test', 'data-testid'];

  const landmark = (el) => {
    let node = el.parentElement;
    while (node && node !== document.documentElement) {
      const tag = node.tagName.toLowerCase();
      const role = node.getAttribute('role');
      if (['header', 'nav', 'main', 'form', 'footer', 'dialog', 'table', 'section']
            .includes(tag) || role) {
        const label = node.getAttribute('aria-label') || node.getAttribute('data-test') || '';
        return tag + (role && role !== 'presentation' ? `[role=${role}]` : '')
          + (label ? `:${label}` : '');
      }
      node = node.parentElement;
    }
    return '';
  };

  const cssPath = (el) => {
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && node !== document.documentElement) {
      const parent = node.parentElement;
      if (!parent) break;
      const index = Array.prototype.indexOf.call(parent.children, node) + 1;
      parts.unshift(`${node.tagName.toLowerCase()}:nth-child(${index})`);
      node = parent;
    }
    return parts.join(' > ');
  };

  const elements = [];
  document.querySelectorAll(INTERACTIVE).forEach((el, index) => {
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    const visible = rect.width > 0 && rect.height > 0
      && style.visibility !== 'hidden' && style.display !== 'none';
    const attrs = {};
    for (const name of KEEP) {
      const value = el.getAttribute(name);
      if (value !== null) attrs[name] = value;
    }
    for (const name of el.getAttributeNames()) {
      if (name.startsWith('data-test') && name !== 'data-gt') {
        attrs[name] = el.getAttribute(name);
      }
    }
    if (el.type) attrs.type = el.type;
    if (el.tagName === 'A' && el.getAttribute('href')) attrs.href = el.getAttribute('href');
    const text = (el.innerText || el.value || '').replace(/\\s+/g, ' ').trim();
    elements.push({
      tag: el.tagName.toLowerCase(),
      attrs: attrs,
      text: text.slice(0, 80),
      visible: visible,
      disabled: el.disabled === true || el.getAttribute('aria-disabled') === 'true',
      path: cssPath(el),
      context: landmark(el),
      index: index,
    });
  });

  const headings = [];
  document.querySelectorAll('h1,h2,h3,[role=heading],[role=dialog],[role=alert]').forEach((el) => {
    const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (text) headings.push({ tag: el.tagName.toLowerCase(), text: text.slice(0, 80) });
  });

  return {
    url: location.href,
    title: document.title,
    signatureParts: elements.map((e) => [e.tag, e.attrs.id || '', e.attrs.name || '',
      e.attrs['data-test'] || '', e.attrs.role || ''].join('|')),
    elements: elements,
    headings: headings.slice(0, 20),
  };
}
"""


def _css_string(value: str) -> str:
    """Return a double-quoted, escaped CSS string literal."""
    return json.dumps(value)


def _selector_candidates(element: dict[str, Any]) -> list[str]:
    """Ordered selector candidates for one captured element, most semantic first."""
    tag = element["tag"]
    attrs: dict[str, str] = element["attrs"]
    selectors: list[str] = []
    for attr in ("data-test", "data-testid"):
        if attrs.get(attr):
            selectors.append(f"[{attr}={_css_string(attrs[attr])}]")
    if attrs.get("id"):
        selectors.append(f"#{_css_escape(attrs['id'])}")
    if attrs.get("name"):
        selectors.append(f"{tag}[name={_css_string(attrs['name'])}]")
    if attrs.get("aria-label"):
        selectors.append(f"{tag}[aria-label={_css_string(attrs['aria-label'])}]")
    if attrs.get("placeholder"):
        selectors.append(f"{tag}[placeholder={_css_string(attrs['placeholder'])}]")
    if tag == "input" and attrs.get("type") in {"submit", "button"} and element["text"]:
        selectors.append(f"{tag}[value={_css_string(element['text'])}]")
    if tag in {"button", "a"} and element["text"]:
        selectors.append(f"{tag}:has-text({_css_string(element['text'])})")
    selectors.append(element["path"])
    return selectors


def _css_escape(identifier: str) -> str:
    """Minimal CSS ident escape (enough for the ids these pages use)."""
    escaped = []
    for index, char in enumerate(identifier):
        if char.isalnum() or char in "-_" or (index > 0 and char.isdigit()):
            escaped.append(char)
        else:
            escaped.append(f"\\{char}")
    return "".join(escaped)


def _unique_selector(page: Page, selectors: list[str]) -> str | None:
    for selector in selectors:
        try:
            if page.locator(selector).count() == 1:
                return selector
        except Exception:  # invalid CSS candidate: try the next one
            continue
    return None


def collect_candidates(page: Page, *, seed: int = 42) -> list[Candidate]:
    """Collect candidates in seeded order, with eids matching their final positions."""
    raw = page.evaluate(_COLLECT_JS)
    candidates: list[Candidate] = []
    for element in raw["elements"]:
        selector = _unique_selector(page, _selector_candidates(element))
        if selector is None:
            continue
        candidates.append(
            Candidate(
                eid=len(candidates),
                tag=element["tag"],
                selector=selector,
                text=element["text"],
                attrs={k: str(v) for k, v in element["attrs"].items()},
                context=str(element.get("context", "")),
                visible=bool(element["visible"]),
            )
        )
    random.Random(seed).shuffle(candidates)
    for eid, candidate in enumerate(candidates):
        candidate.eid = eid
    return candidates


def page_signature(page: Page) -> str:
    """Short hash of URL path plus the sorted interactive-element identities."""
    raw = page.evaluate(_COLLECT_JS)
    return _signature_from_parts(page.url, raw["signatureParts"])


def _signature_from_parts(url: str, signature_parts: list[str]) -> str:
    path = "/" + "/".join(url.split("?")[0].split("/")[3:])
    parts = sorted(signature_parts)
    digest = hashlib.sha1(f"{path}::{'|'.join(parts)}".encode()).hexdigest()
    return digest[:12]


def describe_candidate(candidate: Candidate) -> str:
    """One snapshot line describing a candidate for the LLM."""
    pieces = [f"[eid={candidate.eid}]", f"<{candidate.tag}"]
    for key in ("id", "name", "type", "role", "aria-label", "placeholder", "data-test"):
        if candidate.attrs.get(key):
            pieces.append(f"{key}={_css_string(candidate.attrs[key])}")
    for key, value in sorted(candidate.attrs.items()):
        if key.startswith("data-test") and key not in {"data-test", "data-testid"}:
            pieces.append(f"{key}={_css_string(value)}")
    if candidate.text:
        pieces.append(f"text={_css_string(candidate.text[:MAX_TEXT_CHARS])}")
    if candidate.context:
        pieces.append(f"near={_css_string(candidate.context)}")
    if not candidate.visible:
        pieces.append("visible=false")
    return " ".join(pieces) + ">"


def build_snapshot(
    url: str,
    title: str,
    headings: list[dict[str, str]],
    candidates: list[Candidate],
) -> str:
    """Render the trimmed snapshot, honoring the character cap without breaking eids."""
    lines = [f"URL: {url}", f"TITLE: {title}", "", "PAGE OUTLINE:"]
    lines.extend(f"  {h['tag']}: {h['text']}" for h in headings)
    lines.extend(["", "INTERACTIVE ELEMENTS (use the eid):"])

    kept: list[Candidate] = []
    budget = MAX_SNAPSHOT_CHARS - sum(len(line) + 1 for line in lines)
    for candidate in candidates:
        line = describe_candidate(candidate)
        if len(line) + 1 > budget:
            break
        kept.append(candidate)
        lines.append(line)
        budget -= len(line) + 1

    dropped = len(candidates) - len(kept)
    if dropped:
        lines.append(f"... {dropped} further candidates omitted to respect the snapshot cap")
    return "\n".join(lines)


def capture_failure(
    page: Page,
    *,
    run_id: str,
    step: Step,
    failure_class: FailureClass,
    exc: BaseException,
    seed: int = 42,
    artifacts_dir: str | Path = "artifacts",
) -> FailureContext:
    """Capture everything the healer and a human need about one failure."""
    step_dir = Path(artifacts_dir) / run_id
    step_dir.mkdir(parents=True, exist_ok=True)
    screenshot_path: Path | None = step_dir / f"{step.id}.png"
    try:
        page.screenshot(path=str(screenshot_path))
    except Exception:  # a closed page must not hide the original failure
        screenshot_path = None

    raw = page.evaluate(_COLLECT_JS)
    candidates = collect_candidates(page, seed=seed)
    snapshot = build_snapshot(
        url=raw["url"],
        title=raw["title"],
        headings=raw["headings"],
        candidates=candidates,
    )
    return FailureContext(
        step_id=step.id,
        intent=step.intent,
        action=step.action,
        failed_selector=step.selector,
        failure_class=failure_class,
        error_class=type(exc).__name__,
        error_message=str(exc)[:800],
        url=raw["url"],
        page_signature=_signature_from_parts(raw["url"], raw["signatureParts"]),
        screenshot_path=str(screenshot_path) if screenshot_path else None,
        candidates=candidates,
        snapshot=snapshot,
    )


def is_actionable(page: Page, selector: str, action: Action) -> tuple[bool, str]:
    """Check the type/visibility/enabled gates for ``selector`` against ``action``.

    Returns ``(ok, reason)``; the reason is human-readable and logged verbatim.
    """
    locator = page.locator(selector)
    try:
        count = locator.count()
    except Exception as exc:
        return False, f"selector_invalid: {exc}"
    if count != 1:
        return False, f"selector_matches_{count}_elements"

    element = locator.element_handle()
    if element is None:
        return False, "selector_resolved_to_no_element"

    tag = element.evaluate("el => el.tagName.toLowerCase()")
    attrs = element.evaluate(
        "el => ({type: (el.type || '').toLowerCase(), "
        "role: (el.getAttribute('role') || '').toLowerCase()})"
    )
    if not _type_fits(tag, attrs, action):
        kind = attrs.get("type") or attrs.get("role") or "-"
        return False, f"element_type_{tag}({kind})_fits_{action.value}=false"
    if not element.is_visible():
        return False, "element_not_visible"
    if not element.is_enabled():
        return False, "element_not_enabled"
    return True, "ok"


_UNFILLABLE_INPUT_TYPES = {
    "submit",
    "button",
    "checkbox",
    "radio",
    "file",
    "hidden",
    "image",
    "reset",
}


def _type_fits(tag: str, attrs: dict[str, str], action: Action) -> bool:
    if action is Action.FILL:
        if tag == "textarea":
            return True
        return tag == "input" and attrs.get("type", "text") not in _UNFILLABLE_INPUT_TYPES
    if action is Action.SELECT:
        return tag == "select"
    if action is Action.CLICK:
        if tag in {"button", "a"}:
            return True
        if tag == "input" and attrs.get("type") in {"submit", "button", "checkbox", "radio"}:
            return True
        return attrs.get("role") == "button"
    return True
