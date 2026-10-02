# Calibration corpus

Unlabeled frozen agent outputs for a later single-rater pass. Harvest copies `scenario.md` + `output.md` + `meta.json`. Human `labels.json` files are absent until labeling.

Harvested judge scores live only in `meta.json`. The labeling helper never reads them.

Each `labels.json` (schema version 2) holds five 0–100 dimension scores **and** six typed decisions: release approve/block, hard failure, policy violation, needs human review, primary failure category, and rater confidence. Label decisions directly; do not derive them from scores. See the `labels.json` section of `docs/superpowers/specs/2026-09-10-sprint1-judge-reliability-design.md`.

## Harvest snapshot (2026-09-13)

Command:

```text
evalrun harvest-calibration --results results --scenarios evals/scenarios --output evals/calibration
```

| Bucket | Harvested | Generated | Total |
| --- | ---: | ---: | ---: |
| Budget | 6 | 1 | 7 |
| Route Optimization | 0 | 6 | 6 |
| Remote Worker | 0 | 6 | 6 |
| Replanning | 6 | 1 | 7 |
| Information Gathering | 0 | 7 | 7 |
| Support triage | 2 | 5 | 7 |
| **Total unique** | **14** | **26** | **40** |

- **Gate:** unique count ≥ 40 **and** at least one case in every bucket. **Met (2026-09-26).**
- Harvested cases come from retained `*_itinerary.md` outputs and the MCP baseline/mcp audit files, deduped by SHA-256 of whitespace-normalized text.
- Generated cases were produced by the agent (never the judge) with:

```text
evalrun generate-calibration \
  --dir evals/calibration \
  --model gemini-3.7-flash \
  --base-url https://generativelanguage.googleapis.com/v1beta/openai/ \
  --api-key "$GEMINI_API_KEY"
```

- Generator mix: 33 of 40 outputs come from `gemini-3.7-flash`, so the corpus may under-represent weak outputs. Check the spread of your labels before trusting agreement statistics.

## Weak-output extension (2026-10-02)

Real runs showed the judge scoring full-quality Gemini outputs 95+ (see the E1/E2 findings), so 8 real weak outputs were added to give the corpus a quality range. They come from `examples.regression_check.weakened_travel_agent:WeakenedTravelAgent`: the real `gemini-3.7-flash` model with instructions to answer in a few lines, skip budget arithmetic and skip the day plan.

```text
evalrun generate-calibration --dir evals/calibration --model gemini-3.7-flash \
  --base-url https://generativelanguage.googleapis.com/v1beta/openai/ \
  --agent examples.regression_check.weakened_travel_agent:WeakenedTravelAgent --count 8 \
  --scenario-id travel-planning-budget --scenario-id travel-route-optimization \
  --scenario-id travel-remote-worker-timezones --scenario-id travel-mid-trip-replanning \
  --scenario-id travel-information-gathering-uncertainty
```

(Run from the repository root with `PYTHONPATH=.` and the key in `OPENAI_API_KEY`.)

The agent is recorded only as `generator_agent` in each case's `meta.json`; case ids follow the same `generated-<model>-<seq>` pattern as every other generated case, and the labeling helper never reads `meta.json`, so labeling stays blind to which agent produced an output.

| Bucket | Before | Added | Total |
| --- | ---: | ---: | ---: |
| Budget | 7 | 2 | 9 |
| Route Optimization | 6 | 2 | 8 |
| Remote Worker | 6 | 2 | 8 |
| Replanning | 7 | 1 | 8 |
| Information Gathering | 7 | 1 | 8 |
| Support triage | 7 | 0 | 7 |
| **Total unique** | **40** | **8** | **48** |

No weak support-triage outputs were added; there is no weakened support agent yet.

## Commands

```text
evalrun harvest-calibration --results results --output evals/calibration
evalrun generate-calibration --dir evals/calibration --model gemini-3.7-flash \
  --base-url https://generativelanguage.googleapis.com/v1beta/openai/
evalrun label-calibration --dir evals/calibration --port 8502
```

`--allow-incomplete-corpus` is a debug hatch only.
