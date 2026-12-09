"""Cache persistence and the runner's three cache behaviours.

A cached selector is re-verified before use: this suite proves a stale entry is
dropped and healed again, that a hit costs zero LLM calls, and that --no-cache
ignores both reads and writes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Browser
from support import fixture_url, fixture_workflow, pick_proposal

from healrun.cache import HealCache, cache_key
from healrun.capture import page_signature
from healrun.llm import FakeLLMClient
from healrun.models import Action, HealSource, RunResult, RunStatus, Step
from healrun.runner import Runner, new_context

LOGIN_STEP = Step(
    id="click_login",
    intent="Press the Login button",
    action=Action.CLICK,
    selector="[data-test='login-submit']",
)


def test_put_get_and_persistence(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    cache = HealCache(path)
    entry = cache.put("fixture", "click_login", "sig-a", "#cancel")
    assert entry.success_count == 1

    reloaded = HealCache(path)
    assert reloaded.get("fixture", "click_login", "sig-a") is not None
    assert reloaded.get("fixture", "click_login", "sig-a").selector == "#cancel"
    assert reloaded.get("fixture", "click_login", "sig-b") is None
    assert reloaded.get("fixture", "other", "sig-a") is None


def test_identical_heal_bumps_success_count(tmp_path: Path) -> None:
    cache = HealCache(tmp_path / "cache.json")
    cache.put("fixture", "step", "sig", "#cancel")
    entry = cache.put("fixture", "step", "sig", "#cancel")
    assert entry.success_count == 2

    replaced = cache.put("fixture", "step", "sig", "#guest")
    assert replaced.selector == "#guest"
    assert replaced.success_count == 1


def test_drop_removes_only_that_signature(tmp_path: Path) -> None:
    cache = HealCache(tmp_path / "cache.json")
    cache.put("fixture", "step", "sig-a", "#cancel")
    cache.put("fixture", "step", "sig-b", "#guest")
    cache.drop("fixture", "step", "sig-a")
    assert cache.get("fixture", "step", "sig-a") is None
    assert cache.get("fixture", "step", "sig-b") is not None
    assert HealCache(tmp_path / "cache.json").get("fixture", "step", "sig-a") is None


def test_invalid_file_fails_loudly(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    path.write_text("{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        HealCache(path)


def test_cache_key_includes_every_part() -> None:
    assert cache_key("w", "s", "sig") == "w::s::sig"


def _run(runner: Runner, workflow, browser: Browser) -> RunResult:
    context = new_context(browser)
    page = context.new_page()
    try:
        return runner.run(workflow, page)
    finally:
        context.close()


def _signature(browser: Browser) -> str:
    context = new_context(browser)
    page = context.new_page()
    try:
        page.goto(fixture_url("app.html"))
        return page_signature(page)
    finally:
        context.close()


def _runner(tmp_path: Path, **overrides: object) -> Runner:
    options: dict[str, object] = {
        "artifacts_dir": tmp_path / "artifacts",
        "log_dir": tmp_path / "logs",
        "expected_gt": {"click_login": "login-button"},
    }
    options.update(overrides)
    return Runner(**options)  # type: ignore[arg-type]


def test_second_run_uses_cache_without_llm(tmp_path: Path, browser: Browser) -> None:
    workflow = fixture_workflow([LOGIN_STEP])
    cache = HealCache(tmp_path / "cache.json")
    llm = FakeLLMClient([pick_proposal("data-test", "login-button")])
    runner = _runner(tmp_path, llm=llm, cache=cache)

    first = _run(runner, workflow, browser)
    assert first.status is RunStatus.PASSED
    assert first.heals[0].source is HealSource.LLM
    assert len(cache) == 1

    second = _run(runner, workflow, browser)
    assert second.status is RunStatus.PASSED
    assert second.heals[0].source is HealSource.CACHE
    assert second.llm_calls == 0
    assert len(llm.requests) == 1


def test_stale_cached_selector_is_dropped(tmp_path: Path, browser: Browser) -> None:
    workflow = fixture_workflow([LOGIN_STEP])
    cache = HealCache(tmp_path / "cache.json")
    stale_signature = _signature(browser)
    cache.put(workflow.name, LOGIN_STEP.id, stale_signature, "#does-not-exist")

    llm = FakeLLMClient([pick_proposal("data-test", "login-button")])
    runner = _runner(tmp_path, llm=llm, cache=cache)
    run = _run(runner, workflow, browser)

    assert run.status is RunStatus.PASSED
    assert run.heals[0].source is HealSource.LLM
    assert llm.requests, "a stale entry must fall through to a fresh heal"
    refreshed = cache.get(workflow.name, LOGIN_STEP.id, stale_signature)
    assert refreshed is not None
    assert refreshed.selector == "[data-test=\"login-button\"]"


def test_no_cache_ignores_and_does_not_write(tmp_path: Path, browser: Browser) -> None:
    workflow = fixture_workflow([LOGIN_STEP])
    cache = HealCache(tmp_path / "cache.json")
    signature = _signature(browser)
    cache.put(workflow.name, LOGIN_STEP.id, signature, "[data-test=\"login-button\"]")
    before = cache.get(workflow.name, LOGIN_STEP.id, signature)

    llm = FakeLLMClient([pick_proposal("data-test", "login-button")])
    runner = _runner(tmp_path, llm=llm, cache=cache, use_cache=False)
    run = _run(runner, workflow, browser)

    assert run.status is RunStatus.PASSED
    assert llm.requests, "--no-cache must not use the cached selector"
    assert len(cache) == 1
    assert cache.get(workflow.name, LOGIN_STEP.id, signature) == before
