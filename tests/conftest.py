"""Pytest fixtures: one headless browser, a fresh page per test, local files only.

Tests never touch the network. If Chromium (or its system libraries) is missing
the browser fixture skips instead of failing every browser-backed test.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as exc:  # no browser binary or missing system libraries
            pytest.skip(f"Chromium is unavailable: {exc}")
        yield browser
        browser.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    yield page
    context.close()


@pytest.fixture
def fixture_page(page: Page) -> Page:
    page.goto((FIXTURES / "app.html").resolve().as_uri())
    return page
