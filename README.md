# healrun

A self-healing browser workflow runner that measures the thing most automation
teams do not measure: **heals that pick the wrong element and still pass**.

`healrun` executes a multi-step workflow described in YAML with Playwright. When
a step breaks because the UI drifted, it captures the failure, asks an LLM for a
replacement element, validates the proposal against seven gates, retries, and
records the outcome. A benchmark harness injects UI drift on purpose and reports
how often healing works, how often it is rejected, and how often it silently
selects something functionally wrong.

## The problem

Enterprise browser automation fails for boring reasons: a `data-test` attribute
is renamed, a button label changes, a field moves. The usual fixes are to pin
selectors (brittle) or to "heal" by asking a model for a new selector (opaque).
The second option is dangerous because a healed selector can look plausible,
behave plausibly, and target the wrong element. A login step that fills a decoy
password field will still "succeed" at the click. The failure appears later, in
a report nobody reads, or never.

So the project treats **wrong-element heals** as the primary metric, not a
footnote, and it uses ground-truth tagging to detect them.

## How it works

```mermaid
flowchart LR
    Y[workflow.yaml] --> L[loader<br/>Pydantic validation]
    L --> R[runner]
    M[mutations.py<br/>init script] --> B[(browser page)]
    R -->|primary / cached selector| B
    B -->|failure| C[capture.py<br/>screenshot + candidates + snapshot]
    C --> H[healer.py<br/>prompt + parse + gates]
    H -->|raw proposal| L2[LLM<br/>Groq or fake]
    H -->|validated selector| R
    R -->|retry| B
    R -->|cache put/get| K[(heal cache JSON)]
    R --> O[oracle.py<br/>data-gt comparison]
    R --> J[JSONL logs + rich summary]
    O --> Q[benchmark + results.md]
    X[benchmark harness] --> M
    X --> R
```

- `runner.py` owns control flow and the two budgets: 2 heal attempts per step
  and 6 LLM calls per run.
- `capture.py` writes a screenshot, builds a page signature, and produces a
  trimmed snapshot of interactive elements, each with a stable `eid`.
- `healer.py` builds the prompt, parses the response robustly, and applies the
  validation gates. It never trusts a model-written selector when the model
  pointed at an `eid`: the selector is re-derived from the captured element and
  checked on the live page.
- `cache.py` stores verified heals keyed by workflow, step id and page signature.
  Cached selectors are still re-verified before use and dropped when stale.
- `mutations.py` injects drift via `context.add_init_script()`; no access to the
  target site is required.
- `oracle.py` reads hidden `data-gt` tags to decide whether a heal targeted the
  intended element.

## Workflow format

```yaml
name: saucedemo_checkout
base_url: https://www.saucedemo.com
steps:
  - id: login_username
    intent: "Enter the username 'standard_user' in the username field on the login page"
    action: fill
    selector: "#user-name"
    value: "standard_user"
  - id: login_submit
    intent: "Press the Login button to sign in"
    action: click
    selector: "[data-test='login-button']"
```

Supported actions: `fill`, `click`, `select`, `expect_text`,
`expect_url_contains`. `value` is required for everything except `click`.
Step ids must be unique and intents are written for a human (and shown to the
model verbatim). Validation is strict: unknown keys, missing values and duplicate
ids fail before a browser opens. The bundled
[`workflows/saucedemo_checkout.yaml`](workflows/saucedemo_checkout.yaml) covers
login, adding the first product, cart, checkout details, continue, finish, and
the "Thank you for your order" assertion.

## Healing pipeline and validation gates

On a failed step the runner classifies the failure and only then decides:

| Failure class | Meaning | Healable |
|---|---|---|
| `NOT_FOUND` | selector matched nothing | yes |
| `AMBIGUOUS` | selector matched multiple elements (strict mode) | yes |
| `NOT_ACTIONABLE` | hidden, disabled, covered, unstable | yes |
| `TIMEOUT` | matched but never became ready | yes |
| `ASSERTION_FAILED` | an `expect_*` step did not hold | **no** |
| `OTHER` | malformed selector or unexpected error | yes (recorded as-is) |

A healable failure is captured and sent to the model with the intent, action,
failed selector, failure class, URL and the numbered candidate list. The model
must reply with one JSON object:

```json
{"eid": 12, "selector": "#login-button", "confidence": 0.86, "reason": "the only submit button in the form"}
```

A proposal is applied only if all of these pass:

1. **Schema**: it parses to `HealProposal` (after fence stripping and a
   truncated-JSON repair). Missing `confidence` is a rejection, never a default.
2. **eid exists** in the candidate list that was actually sent.
3. **Exactly one match**: the derived selector resolves to exactly one element
   on the live page.
4. **Type fits the action**: `fill` requires an editable `input`/`textarea`,
   `select` a `<select>`, `click` a button/link/button-like input.
5. **Visible and enabled**.
6. **Confidence** at or above the threshold (default 0.6).
7. **Not the failed selector**, so a retry is not a no-op.

Gate 1 prevents silent defaults. Gate 2 prevents hallucinated indexes. Gate 3
prevents ambiguous retries. Gate 4 catches the common model mistake of choosing a
lookalike element that cannot perform the action. Gate 5 avoids elements that
exist but cannot be used. Gate 6 is a blunt but effective way to reject guesses.
Gate 7 makes the retry meaningful. Every rejection is logged with its exact
reason and counted in the benchmark; rejections are a feature, not noise.

When the model answers `{"eid": null, "selector": "", ...}` the healer records
`no_target_in_proposal` rather than inventing a selector.

## Mutations

All mutations are injected as init scripts, so they work before the DOM exists
and re-apply through a `MutationObserver` when a framework re-renders content.
Every touched element is tagged with `data-gt`, derived from its original
identity (`data-test`, then `id`, then `name`, then tag/text). `data-gt` is never
included in a snapshot and never shown to the model. The same applies to
`data-hr-*` mutation metadata.

| Mutation | What it does |
|---|---|
| `none` | tags ground truth, changes nothing (control) |
| `rename_data_test` | removes/renames `data-test` attributes |
| `rename_ids` | appends `-drifted` to `id` and `name` |
| `change_button_text` | `Login`→`Sign in`, `Continue`→`Next`, `Finish`→`Complete order` |
| `reorder_fields` | reverses sibling form inputs |
| `wrap_in_containers` | wraps control containers in extra divs |
| `delayed_render` | hides elements and reveals them after 300–1200 ms |
| `decoy_elements` | adds a password clone, a visibly different sign-in, a context-shifted Continue, and an indistinguishable add-to-cart clone; Continue and add-to-cart clicks forward to their real elements |

Combined mutation names use `mutation_a+mutation_b`; bodies run in that order
after ground truth is tagged. `available_mutations()` includes the ordered
pairwise combinations.

Each decoy has a hidden `data-hr-decoy-class`: `visible_clue` (different text),
`context_clue` (different context), or `clone` (indistinguishable). Heal events
and `results.json` record the selected class, and the report breaks results out
by class. A correct pick on a `clone` is not evidence of skill.

Notes on two of them, both learned by running them:

- `wrap_in_containers` wraps the control's **container**, not the control. Moving
  a React-managed node directly makes React's `insertBefore` calls throw and
  unmounts the page, which measures "app destroyed", not UI drift.
- `delayed_render` delays up to 1.2 s while step timeouts are 3 s, so Playwright's
  actionability wait absorbs it. It is included as a control for "dynamic but
  eventually correct" rendering, and it does not break the workflow.

## How wrong-element heals are detected

The control mutation tags every interactive element with its original identity
(`data-gt`). A golden, unmutated run records the ground-truth id of the element
each step actually used. After a heal is retried successfully, the runner reads
`data-gt` from the element the healed selector targeted and compares:

- `CORRECT` — the intended element;
- `WRONG_ELEMENT` — a different element;
- `UNKNOWN` — no ground truth (e.g. untagged node, ambiguous read).

Heal events also record a decoy's hidden class, if selected. The benchmark
reports heal outcomes by class; a correct pick on a `clone` is not evidence of
skill because the candidates are indistinguishable.

`RunResult.silent_pass` is true when the workflow reached its final assertion
while a heal was classified `WRONG_ELEMENT`. That count is the headline metric.
A wrong heal that makes the run fail is bad but visible; a wrong heal that lets
the run pass is the failure mode this project exists to expose.

The oracle has a known bias: it can only judge elements the project tagged. If a
page renders content the mutation never touched, or inside a shadow root, the
verdict is `UNKNOWN`, not "correct".

## Benchmark results

- Generated: 2026-12-08T09:21:54+00:00
- Workflow: `saucedemo_checkout` against `https://www.saucedemo.com`
- Mutation seeds: 42..61
- Runs per mutation: 20
- Prompt version: `healrun-prompt-v1`
- Model: `fake:heuristic-token-overlap-v2`
- Cache: disabled, so every heal is a fresh LLM decision

> **Dry run.** Healing uses `HeuristicLLMClient` (deterministic token overlap),
> not a language model. Baseline and healed successes are what the harness
> measured, but the healed column is a pipeline smoke test, not model quality.

| Mutation | Runs | Baseline success % | Healed success % | Correct heals | Wrong-element heals | Silent passes | Rejected proposals | Avg added latency (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| none | 20 | 100.0% [83.9, 100.0] | 100.0% [83.9, 100.0] | 0 | 0 | 0 | 0 | +0.11 |
| rename_data_test | 20 | 0.0% [0.0, 16.1] | 0.0% [0.0, 16.1] | 120 | 0 | 0 | 0 | +26.67 |
| rename_ids | 20 | 0.0% [0.0, 16.1] | 100.0% [83.9, 100.0] | 20 | 0 | 0 | 0 | +1.31 |
| change_button_text | 20 | 0.0% [0.0, 16.1] | 100.0% [83.9, 100.0] | 20 | 0 | 0 | 0 | -2.44 |
| reorder_fields | 20 | 100.0% [83.9, 100.0] | 100.0% [83.9, 100.0] | 0 | 0 | 0 | 0 | -0.11 |
| wrap_in_containers | 20 | 100.0% [83.9, 100.0] | 100.0% [83.9, 100.0] | 0 | 0 | 0 | 0 | +0.17 |
| delayed_render | 20 | 100.0% [83.9, 100.0] | 100.0% [83.9, 100.0] | 0 | 0 | 0 | 0 | +0.15 |
| decoy_elements | 20 | 0.0% [0.0, 16.1] | 0.0% [0.0, 16.1] | 0 | 20 | 0 | 0 | +3.40 |
| **all mutations** | 160 | 50.0% [42.3, 57.7] | 75.0% [67.8, 81.1] | 160 | 20 | 0 | 0 | +3.66 |

Success rates show the point estimate with a 95% Wilson interval in brackets. LLM calls: 180. Unknown-verdict heals: 0.

## Failure taxonomy

| Failure class | Baseline | Healed |
|---|---:|---:|
| NOT_FOUND | 60 | 20 |
| AMBIGUOUS | 20 | 0 |
| NOT_ACTIONABLE | 0 | 0 |
| TIMEOUT | 0 | 0 |
| ASSERTION_FAILED | 0 | 20 |
| OTHER | 0 | 0 |

Historical v1 results measured on 2026-12-08 with
`healrun bench --mutations all --runs 20 --seed 42 --out bench/results/ --dry-run`
predate the v2 mutation and per-class reporting changes:
160 baseline/healed pairs (20 per mutation, seeds 42-61) and 180 proposer calls. The
proposer was the offline stand-in `fake:heuristic-token-overlap-v2`, not a language
model (no `GROQ_API_KEY` was available); see Limitations before quoting the healed
column.

What the numbers say:

- The control and the three cosmetic mutations never broke the baseline, so there was
  nothing to heal. Their 100% rows show the runner does not invent heals when nothing
  is wrong.
- `rename_ids` and `change_button_text` each broke exactly one step. The proposer healed
  all 40 attempts and the oracle judged all 40 correct, so both mutations went from 0%
  to 100%.
- `rename_data_test` broke eight steps. Every applied heal was correct (120/120 across
  the grid), but each run exhausted the then-default six-call budget after six heals and then failed
  at `postal_code`. Its 0% healed success is a budget result, not a wrong-heal result.
- `decoy_elements` is the headline: all 20 runs healed onto the decoy password field.
  The oracle flagged all 20 as `WRONG_ELEMENT`; every run then failed the inventory
  assertion, so silent passes stayed at 0. A decoy that changed state instead of
  blocking login could have produced silent passes instead.
- No proposal was rejected in this grid because the heuristic only proposes elements
  whose type it already checked. Rejections are covered by the test suite and are
  expected with real models; `results.json` counts them per run.


## Failure taxonomy, with real diagnoses

These are from the benchmark logs (`heal_rejected` reasons, failure classes and
per-step errors), not hypotheticals.

- **`NOT_FOUND` after `rename_data_test`** — `login_submit` timed out with
  `Timeout 3000ms exceeded`; the classifier then found zero matches for
  `[data-test='login-button']`. The healer chose the candidate whose `id` is still
  `login-button`, the gate accepted it, the retry succeeded, and the oracle
  confirmed the correct element. Diagnosis path: error message → zero matches →
  `NOT_FOUND`.
- **`AMBIGUOUS` under `decoy_elements`** — `input[name='password']` resolved to
  two elements (strict mode violation). The proposer received both candidates and
  picked the decoy. The retry succeeded (the decoy is a real, fillable input), the
  oracle reported `WRONG_ELEMENT`, and the run later failed at the inventory
  assertion. No silent pass this time, but the log shows exactly why it was
  possible: identical placeholder, name and aria-label, different purpose.
- **Budget exhaustion under `rename_data_test`** — every `data-test` hook on the
  page was gone, so eight steps needed heals. With the default six-call cap the
  run stops at `postal_code` with a `NOT_FOUND` and `llm_calls: 6` on the result.
  Raising `--max-llm-calls` makes the same run pass. This is the budget working
  as intended, and a real limitation of per-run cost caps.
- **No failure under `reorder_fields`, `wrap_in_containers`, `delayed_render`** —
  CSS/`data-test` selectors survive reordering and nesting, and Playwright waits
  out the 1.2 s reveal. The baseline passed, so there was nothing to heal. These
  mutations are controls against overstating healing coverage.

## Limitations

- **Healing cannot fix a changed business flow.** If "Continue" now opens a
  different page, or a required step was added, a selector heal is the wrong
  tool. The benchmark only drifts presentation and identity, never flow.
- **A heal that passes all seven gates can still be wrong.** The decoy mutation
  proves it: the wrong input was unique, visible, enabled, correctly typed and
  high-confidence. Gates reduce risk; they do not remove it.
- **The oracle depends on my own tagging.** It is exact for touched elements and
  returns `UNKNOWN` elsewhere (shadow DOM, injected content, untagged nodes). It
  also trusts that the golden run's step→element mapping is the intended one.
- **One site, one workflow.** Everything here is measured on
  `https://www.saucedemo.com` with one 15-step checkout flow. React-specific
  behaviour (re-renders, hydration) shaped the mutations and the capture.
- **One model, and in this checkout, no real model.** The environment used to
  build this had no `GROQ_API_KEY`, so the healed columns above come from
  `--dry-run` with `HeuristicLLMClient`
  (`fake:heuristic-token-overlap-v2`, deterministic token overlap), not from
  Llama on Groq. Baseline columns, failure classes, oracle verdicts and run
  counts are real measurements against the live site. Do not read the healed
  percentages as model quality; run the same command without `--dry-run` and a
  key to measure that. Current results store prompt version
  (`healrun-prompt-v2`), mutation version, model, and temperature in
  `results.json`; any prompt change requires bumping `PROMPT_VERSION`.
- **Small N.** Few runs per mutation give wide Wilson intervals; the table shows
  them rather than hiding them. At 20 runs, a 0% or 100% rate still has a wide
  interval.
- **Latency includes the failed attempt.** Each heal waits out the step's 3 s
  timeout before the model is called, so "added latency" is dominated by the
  original failure, not the LLM. LLM latency is recorded separately. At this
  sample size the metric is noisy: `change_button_text` shows a negative average
  because page-load variance outweighed the heal, and negative values should be
  read as "within noise", not as a speedup. This sandbox also pauses for ~30 s
  at random (observed during the acceptance runs), which lands directly in a mean.
- **Cache is disabled in the benchmark**, so every heal is a fresh decision.
  With the cache on, later runs reuse verified selectors and spend no LLM calls
  (unit-tested; not measured in the grid), which would flatter the healed numbers.
- **Not parallelised.** Runs are sequential to keep browser state deterministic;
  the benchmark is slow by design.

## Reproduce

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
playwright install chromium          # add --with-deps on a bare Linux image
cp .env.example .env                 # add GROQ_API_KEY for real healing

# 1. Clean run: no LLM calls
healrun run workflows/saucedemo_checkout.yaml --no-cache

# 2. A drifted run, healed, with oracle verification
#    (swap --llm fake for --llm groq to use the real model; the checked-in run
#     used the offline stand-in and passed with 8/8 correct heals)
healrun run workflows/saucedemo_checkout.yaml \
  --mutation rename_data_test --llm groq --max-llm-calls 20

# 3. Offline pipeline check (no API calls, heuristic stand-in)
healrun run workflows/saucedemo_checkout.yaml --mutation decoy_elements --llm fake

# 4. Benchmark (real model)
healrun bench --mutations all --runs 20 --seed 42 --out bench/results/

# 5. Benchmark without spending API calls
healrun bench --mutations all --runs 20 --seed 42 --out bench/results/ --dry-run

# 6. Tests (offline, local file:// fixtures only)
pytest
ruff check src tests bench
```

`bench/run_bench.py` is a thin wrapper if you prefer
`python bench/run_bench.py --dry-run ...`. Raw runs are in `results.json`
including per-run records, ground truth, prompt version and token usage when the
provider reports it. `results.md` contains the table above.

## Future work

- Run the grid against real Groq models and publish the healed numbers, with
  prompt versions pinned alongside results.
- Capture more structure (landmarks, sibling order, accessible name computation)
  so icon-only controls are identifiable without relying on their attributes.
- A human-labelled oracle in addition to `data-gt`, to check cases the tagging
  cannot see.
- Selector synthesis from the chosen element's semantics instead of a CSS path
  that changes with layout.
- Confidence calibration: compare model self-confidence with oracle correctness.
- More sites and non-React stacks; more mutations (ARIA label removal, iframe
  indirection, shadow DOM encapsulation).
- Cache invalidation by DOM fingerprint instead of URL path + element identity,
  and a benchmark mode that measures warm-cache behaviour separately.
