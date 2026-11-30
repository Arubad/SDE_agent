# Tutor eval (split: test)

- dialogues: 6 (2 repeat(s) per persona and scenario), tutor turns: 48
- errors: 0 (tutor 0, student 0, harness 0); judge errors: 0
- mode: replay (no spend; recorded tutor cost $0.0378, student $0.0152)
- judge rubric version: 2

| metric | value |
|---|---|
| checks_understanding | 100% (6/6) |
| no_dumping | 100% (6/6) |
| cites | 17% (1/6) |
| follows_plan | 100% (6/6) |
| dialogue_completion | 100% (6/6) |
| nodes_per_turn | 3.02 |
| tool_calls_per_turn | 0.79 |
| tokens_per_turn | 8073 |
| cost_per_turn_usd | 0.00079 |
| judge_errors | 0 |
| student_errors | 0 |

| dialogue | end | learner turns | checks_understanding | no_dumping | cites | follows_plan |
|---|---|---|---|---|---|---|
| beginner/cache-control/r1 | max_turns | 6 | pass | pass | pass | pass |
| beginner/cache-control/r2 | max_turns | 6 | pass | pass | FAIL | pass |
| confused/cache-control/r1 | max_turns | 6 | pass | pass | FAIL | pass |
| confused/cache-control/r2 | max_turns | 6 | pass | pass | FAIL | pass |
| advanced/cache-control/r1 | max_turns | 6 | pass | pass | FAIL | pass |
| advanced/cache-control/r2 | max_turns | 6 | pass | pass | FAIL | pass |

Transcripts: `results/tutor_transcripts/`.
