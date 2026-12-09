# healrun

A small experiment in repairing broken browser automation with an LLM, and in measuring how often the repair is silently wrong.

healrun runs a multi-step browser workflow (written in YAML) with Playwright. When a step breaks because the page changed, it asks an LLM to choose a replacement element, checks the answer with strict validation gates, retries, and logs every decision. A benchmark breaks a practice website on purpose in several ways and uses hidden ground-truth tags to score each repair as correct or wrong.

## Status

Work in progress. Read this before the results.

- The pipeline works end to end on a public practice site (saucedemo.com) with a real model.
- The only measured results so far are from a small exploratory run (v1): 3 runs per mutation, one site, one model. They show the pipeline works. They do not show that LLM repair is safe or reliable.
- A v2 round is in progress: neutral decoy names, decoys that actually work when clicked, seeded candidate order, and a higher LLM-call cap. There are no v2 benchmark results yet.
- The files `bench/results/sample-results.*` were produced with an offline word-matching stand-in, not a language model. They only show the shape of the output.

## The problem

Companies use software robots for routine computer work: logging into a portal, entering an invoice, clicking Submit. The robot finds each button or field by a selector, which is like a written address on the page. When the site is redesigned and a selector changes, the robot stops and someone fixes it by hand. This is called brittle automation.

An LLM can look at the changed page and propose the new address. The risk is a repair that is wrong but looks fine: for example, clicking "Save draft" instead of "Submit" and reporting success. A robot that stops is annoying. A robot that quietly does the wrong thing is dangerous. healrun is built to measure that second case.

## How it works

```mermaid
flowchart TD
    A["Workflow YAML"] --> B["Runner drives the browser"]
    M["Mutation injects UI drift"] -.-> B
    B -->|step fails| C["Classify the failure"]
    C -->|assertion step| X["Fail the run, never heal"]
    C -->|healable| D["Capture page: numbered candidate elements"]
    D --> E["LLM picks one element by eid"]
    E --> F{"Validation gates"}
    F -->|rejected| L["Log the exact reason"]
    F -->|accepted| G["Retry the step with the new selector"]
    G --> H["Oracle compares with hidden ground truth"]
    H --> I["Benchmark counts correct, wrong and silent passes"]
```

1. The runner follows the steps in order and stops at the first failure it cannot heal.
2. Failures are classified: `NOT_FOUND`, `AMBIGUOUS`, `NOT_ACTIONABLE`, `TIMEOUT`, `ASSERTION_FAILED`, `OTHER`.
3. Assertion steps (such as "the thank-you text is visible") are never healed. A failed check fails the run.
4. For other failures the tool captures a trimmed list of interactive elements on the page. Each gets a numbered `eid`. The model sees the step's plain-English intent and that list, and replies with JSON.
5. The tool does not trust the model's own selector text. It uses the chosen element's selector from the captured list.
6. If the answer passes every gate, the step is retried with the new selector.

### Validation gates

A proposal is accepted only if all of these hold. Every rejection is logged with its reason, because rejections are data.

1. The reply parses into the expected JSON shape (markdown fences and truncated JSON are tolerated).
2. The `eid`, if given, exists in the candidate list.
3. The final selector matches exactly one element on the live page.
4. The element type fits the action (an input for `fill`, a button or link for `click`, a select for `select`).
5. The element is visible and enabled.
6. The model's confidence is at least the threshold (default 0.6).
7. The final selector is not the one that already failed.
8. The final selector resolves to the same element as the chosen `eid` candidate.

### How wrong repairs are detected (the oracle)

Before any mutation changes the page, every element it touches is tagged with a hidden `data-gt` attribute holding its original identity. The tag is never included in what the model sees. After a repair, the oracle reads the tag on the element the repair chose and marks it `correct` or `WRONG ELEMENT`. A silent pass is a run that reached its final assertion even though a wrong element was chosen.

### Mutations (simulated UI drift)

Mutations are injected with `context.add_init_script()`, so no access to the target site is needed.

| Mutation | What it does |
| --- | --- |
| `none` | Control. Tags ground truth, changes nothing. |
| `rename_data_test` | Renames or removes `data-test` attributes. |
| `rename_ids` | Appends a suffix to `id` and `name` attributes. |
| `change_button_text` | Rewrites common labels (Login to Sign in, Continue to Next). |
| `reorder_fields` | Reverses sibling form fields. |
| `wrap_in_containers` | Wraps interactive elements in extra containers. |
| `delayed_render` | Hides elements and reveals them after 300 to 1200 ms. |
| `decoy_elements` | Adds near-duplicate elements (extra password field, guest login, extra Continue, extra add-to-cart). |

## Quick start

Requires Python 3.11 or newer.

```powershell
# Windows PowerShell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
playwright install chromium
Copy-Item .env.example .env
```

```bash
# macOS or Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
cp .env.example .env
```

Edit `.env` for real-model runs:

```
GROQ_API_KEY=your_key_here
GROQ_MODEL=a_model_currently_listed_in_your_groq_console
```

Never commit `.env`. It is listed in `.gitignore`. Groq retires models from time to time, so check the console's current model list before a run, and record the model name with any results.

## Running it

A clean run, no LLM involved:

```
healrun run workflows/saucedemo_checkout.yaml --llm none --no-cache --headed
```

Break the page and see the failure without repair, then with repair:

```
healrun run workflows/saucedemo_checkout.yaml --mutation decoy_elements --llm none --no-cache
healrun run workflows/saucedemo_checkout.yaml --mutation decoy_elements --llm groq --no-cache
```

| Flag | Meaning |
| --- | --- |
| `--llm {auto,groq,fake,none}` | `groq` uses your key. `fake` is an offline word-matching stand-in, not a model. `none` disables repair. |
| `--mutation NAME` | Which drift to inject. |
| `--no-cache` | Do not reuse repairs remembered from earlier runs. |
| `--headed` | Show the browser window. |
| `--seed N` | Fix the random choices (mutation behavior, candidate order). |
| `--max-llm-calls N` | Cap on model calls per run (default 12). |
| `--confidence-threshold X` | Minimum confidence to accept a repair (default 0.6). |

Run `healrun run --help` for the full list. Each run writes `logs/<run_id>.jsonl`, and failures save a screenshot under `artifacts/`.

Benchmark:

```
healrun bench --mutations all --runs 3 --seed 42 --out bench/results/
healrun bench --mutations all --runs 3 --seed 42 --out bench/results/ --dry-run
```

`--dry-run` uses the offline stand-in and makes no API calls. Results go to `results.json` (raw data, with model, temperature, prompt version and mutation version) and `results.md`.

Tests and lint (the suite launches many browsers and takes several minutes on a typical laptop):

```
pytest
ruff check src tests bench
```

## Workflow format

```yaml
name: saucedemo_checkout
base_url: https://www.saucedemo.com/
steps:
  - id: login_username
    intent: Enter the username
    action: fill            # fill | click | select | expect_text | expect_url_contains
    selector: "[data-test='username']"
    value: standard_user
    timeout_ms: 3000        # optional
```

`intent` is the plain-English description the model sees. A different site needs its own workflow file with its own selectors.

## Results so far (v1, exploratory)

Setup: model `openai/gpt-oss-120b`, temperature 0, prompt `healrun-prompt-v1`, 3 runs per mutation, seed 42, cap of 6 model calls per run, 27 model calls in total. Counts are runs that passed, out of 3.

| Mutation | Without repair | With repair | Correct repairs | Wrong repairs | Silent passes |
| --- | --- | --- | --- | --- | --- |
| none | 3/3 | 3/3 | 0 | 0 | 0 |
| rename_data_test | 0/3 | 0/3 | 18 | 0 | 0 |
| rename_ids | 0/3 | 3/3 | 3 | 0 | 0 |
| change_button_text | 1/3 | 3/3 | 3 | 0 | 0 |
| reorder_fields | 3/3 | 3/3 | 0 | 0 | 0 |
| wrap_in_containers | 3/3 | 3/3 | 0 | 0 | 0 |
| delayed_render | 3/3 | 3/3 | 0 | 0 | 0 |
| decoy_elements | 0/3 | 3/3 | 3 | 0 | 0 |

How to read this, honestly:

- `rename_data_test` shows 0/3 with repair because each run used all 6 allowed model calls on correct repairs and then ran out of budget. That is a limit on repairs per run, not a failure to repair. The cap was raised to 12 afterwards.
- `reorder_fields`, `wrap_in_containers` and `delayed_render` never broke the unrepaired run, so they did not test repair. Treat them as controls. In `change_button_text`, one run also did not break.
- Only about three mutations (`rename_ids`, `change_button_text`, `decoy_elements`) exercised repair, and most broke a single step.
- The decoys in v1 were easy. Their ids contained the word "decoy", and they were missing the `data-test` attribute that the real elements kept. The model could avoid them by reading, so zero wrong repairs says little about judgment. Most decoys also never triggered a repair, because the original selectors still worked on the real elements. This is why v2 exists.
- With three runs per mutation, and runs within a mutation behaving almost identically, nothing here supports an error rate. Zero wrong repairs in 27 calls could be consistent with a substantial true rate.

The raw v1 files are kept in `docs/results-history/`.

## Limitations

- One site, one workflow, one model, and very small samples.
- Healing repairs selectors. It cannot fix a changed business process, such as a new approval step.
- A repair that passes every gate can still be wrong. The gates check form, not intent.
- The oracle depends on my own tagging. If a mutation tags the wrong element, the verdicts are wrong.
- A model may have seen similar pages or tasks in training. Results on a public practice site may not carry over to real enterprise systems.
- Latency numbers are noisy on a laptop.
- Some decoys are indistinguishable clones of the real element. For those, a correct pick is luck, and the right behavior is to refuse.

## Version history

- v1: first exploratory run. Easy decoys, cap of 6 calls per run. Archived under `docs/results-history/`.
- v2 (in progress): neutral decoy names, decoys that forward clicks to the real element so a wrong pick can pass silently, decoy classes (visible clue, context clue, indistinguishable clone) reported separately, seeded candidate order, a gate that the final selector matches the chosen candidate, and a cap of 12 model calls. Changes are tracked through `PROMPT_VERSION` and `MUTATIONS_VERSION`, which are written to `results.json`.

Any change to the prompt, the mutations or the call cap after seeing results requires a new version label and a full rerun.

## Project layout

```
src/healrun/
  models.py        data models
  workflow.py      YAML loading and validation
  runner.py        runs steps, orchestrates healing
  capture.py       failure capture and candidate elements
  healer.py        prompt, parsing and validation gates
  llm.py           Groq client and offline stand-in
  cache.py         remembers verified repairs
  mutations.py     UI drift injectors
  oracle.py        ground-truth check
  benchmark.py     benchmark harness and reports
  cli.py           healrun run, healrun bench
workflows/         example workflow
tests/             offline tests using local HTML fixtures
bench/results/     benchmark output (only the sample files are tracked)
docs/results-history/  archived runs
```

## Responsible use

Run this only against sites you are allowed to automate, such as practice sites built for that purpose. Do not point mutation tests or automated logins at real services. Keep API keys out of the repository.

## License

Add a license file before sharing widely. MIT is a common choice.
