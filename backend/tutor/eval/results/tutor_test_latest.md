# Tutor eval (split: test)

- dialogues: 6 (2 repeat(s) per persona and scenario), tutor turns: 50
- errors: 0 (tutor 0, student 0, harness 0); judge errors: 0
- mode: replay (no spend; recorded tutor cost $0.0351, student $0.0173)
- judge rubric version: 2

| metric | value |
|---|---|
| checks_understanding | 100% (6/6) |
| no_dumping | 67% (4/6) |
| cites | 50% (3/6) |
| follows_plan | 83% (5/6) |
| dialogue_completion | 100% (6/6) |
| nodes_per_turn | 3.00 |
| tool_calls_per_turn | 0.66 |
| tokens_per_turn | 6616 |
| cost_per_turn_usd | 0.00070 |
| judge_errors | 0 |
| student_errors | 0 |

| dialogue | end | learner turns | checks_understanding | no_dumping | cites | follows_plan |
|---|---|---|---|---|---|---|
| beginner/cache-control/r1 | done | 5 | pass | pass | FAIL | pass |
| beginner/cache-control/r2 | max_turns | 6 | pass | pass | pass | pass |
| confused/cache-control/r1 | max_turns | 6 | pass | FAIL | pass | pass |
| confused/cache-control/r2 | max_turns | 6 | pass | pass | pass | pass |
| advanced/cache-control/r1 | max_turns | 6 | pass | FAIL | FAIL | FAIL |
| advanced/cache-control/r2 | max_turns | 6 | pass | pass | FAIL | pass |

Transcripts: `results/tutor_transcripts/`.
