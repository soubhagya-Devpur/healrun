# healrun benchmark results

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
