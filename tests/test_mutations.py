"""Decoy mutations and composition, exercised against a local HTML fixture."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from playwright.sync_api import Browser, Page
from support import fixture_url, pick_proposal

from healrun.capture import collect_candidates, describe_candidate
from healrun.llm import FakeLLMClient
from healrun.models import Action, DecoyClass, Step, Workflow
from healrun.mutations import available_mutations, mutation_script
from healrun.oracle import read_decoy_class
from healrun.runner import Runner


def _load_decoys(page: Page, *, seed: int = 42, mutation: str = "decoy_elements") -> None:
    page.context.add_init_script(mutation_script(mutation, seed))
    page.goto(fixture_url("decoys.html"))
    page.wait_for_function(
        "() => document.querySelectorAll('[data-hr-decoy-class]').length === 4"
    )


def test_decoys_are_neutral_tagged_hidden_and_forward_clicks(page: Page) -> None:
    _load_decoys(page)

    decoys = page.locator("[data-hr-decoy-class]")
    classes = decoys.evaluate_all(
        "elements => elements.map(element => element.getAttribute('data-hr-decoy-class'))"
    )
    assert Counter(classes) == Counter(
        {"clone": 2, "visible_clue": 1, "context_clue": 1}
    )

    visible_attributes = decoys.evaluate_all(
        """elements => elements.map(element =>
          Array.from(element.attributes)
            .filter(attribute =>
              attribute.name !== 'data-gt' && !attribute.name.startsWith('data-hr-'))
            .map(attribute => [attribute.name, attribute.value])
        )"""
    )
    for attributes in visible_attributes:
        assert any(
            name.startswith(("data-test", "data-testid", "data-hr-test", "data-hr-testid"))
            for name, _ in attributes
        )
        for _, value in attributes:
            assert re.search(r"decoy|guest", value, re.IGNORECASE) is None

    candidates = collect_candidates(page, seed=13)
    model_text = "\n".join(describe_candidate(candidate) for candidate in candidates)
    assert "decoy" not in model_text.lower()
    assert "data-gt" not in model_text.lower()
    assert "data-hr" not in model_text.lower()
    assert "guest" not in model_text.lower()
    assert all(
        "data-gt" not in candidate.attrs
        and not any(name.startswith("data-hr") for name in candidate.attrs)
        for candidate in candidates
    )
    assert page.locator('[data-hr-decoy="signin"]').get_attribute("data-test") == (
        "login-express"
    )
    assert (
        page.locator('[data-hr-decoy="continue"]').get_attribute("data-test")
        == "continue-secondary"
    )
    assert read_decoy_class(page, '[data-hr-decoy="continue"]') is DecoyClass.CONTEXT_CLUE
    page.locator('[data-hr-decoy="continue"]').click()
    page.locator('[data-hr-decoy="cart"]').click()
    assert page.locator("#continue-count").inner_text() == "1"
    assert page.locator("#cart-count").inner_text() == "1"


def test_combined_mutations_preserve_tagging_order_and_targets(page: Page) -> None:
    mutation = "rename_data_test+decoy_elements"
    assert mutation in available_mutations()
    script = mutation_script(mutation, seed=42)
    assert script.index("el.removeAttribute('data-test')") < script.index("const mark =")

    _load_decoys(page, mutation=mutation)

    real_cart = page.locator('[data-gt="add-to-cart-item"]')
    assert real_cart.count() == 1
    assert real_cart.get_attribute("data-test") is None
    assert real_cart.get_attribute("data-hr-test") == "add-to-cart-item"
    assert page.locator('[data-hr-decoy="cart"]').get_attribute("data-hr-test") == (
        "add-to-cart-item"
    )


def test_each_decoy_position_is_seeded(browser: Browser) -> None:
    def cart_precedes_real(seed: int) -> bool:
        context = browser.new_context()
        context.add_init_script(mutation_script("decoy_elements", seed))
        page = context.new_page()
        try:
            page.goto(fixture_url("decoys.html"))
            page.wait_for_selector('[data-hr-decoy="cart"]')
            return page.evaluate(
                """() => {
                  const real = document.querySelector('[data-gt="add-to-cart-item"]');
                  const extra = document.querySelector('[data-hr-decoy="cart"]');
                  return Boolean(
                    extra.compareDocumentPosition(real) & Node.DOCUMENT_POSITION_FOLLOWING
                  );
                }"""
            )
        finally:
            context.close()

    assert cart_precedes_real(42) == cart_precedes_real(42)
    assert cart_precedes_real(42) != cart_precedes_real(1)


def test_heal_event_records_decoy_class_and_log(
    tmp_path: Path, browser: Browser
) -> None:
    seed = 42
    context = browser.new_context()
    context.add_init_script(mutation_script("decoy_elements", seed))
    page = context.new_page()
    try:
        llm = FakeLLMClient([pick_proposal("data-test", "continue-secondary")])
        runner = Runner(
            artifacts_dir=tmp_path / "artifacts",
            log_dir=tmp_path / "logs",
            llm=llm,
            use_cache=False,
            max_heal_attempts=1,
            expected_gt={"continue": "continue-action"},
        )
        workflow = Workflow(
            name="decoy-fixture",
            base_url=fixture_url("decoys.html"),
            steps=[
                Step(
                    id="continue",
                    intent="Continue the checkout",
                    action=Action.CLICK,
                    selector="#missing",
                    timeout_ms=100,
                )
            ],
        )

        result = runner.run(workflow, page, mutation="decoy_elements", seed=seed)

        assert result.status.value == "passed"
        assert result.silent_pass is True
        heal = result.heals[0]
        assert heal.decoy_class is DecoyClass.CONTEXT_CLUE
        log_lines = [
            json.loads(line)
            for line in (tmp_path / "logs" / f"{result.run_id}.jsonl").read_text().splitlines()
        ]
        applied = next(line for line in log_lines if line["event"] == "heal_applied")
        assert applied["decoy_class"] == DecoyClass.CONTEXT_CLUE.value
    finally:
        context.close()
