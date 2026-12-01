# Tutor eval (split: all)

- dialogues: 12 (2 repeat(s) per persona and scenario), tutor turns: 88
- errors: 0 (tutor 0, student 0, harness 0); judge errors: 0
- mode: replay (no spend; recorded tutor cost $0.0817, student $0.0266)
- judge rubric version: 2

| metric | value |
|---|---|
| checks_understanding | 83% (10/12) |
| no_dumping | 42% (5/12) |
| cites | 33% (4/12) |
| follows_plan | 100% (12/12) |
| dialogue_completion | 100% (12/12) |
| nodes_per_turn | 2.88 |
| tool_calls_per_turn | 0.94 |
| tokens_per_turn | 9567 |
| cost_per_turn_usd | 0.00093 |
| judge_errors | 0 |
| student_errors | 0 |

| dialogue | end | learner turns | checks_understanding | no_dumping | cites | follows_plan |
|---|---|---|---|---|---|---|
| beginner/cache-control/r1 | max_turns | 6 | pass | pass | pass | pass |
| beginner/cache-control/r2 | max_turns | 6 | pass | pass | FAIL | pass |
| confused/cache-control/r1 | max_turns | 6 | pass | pass | FAIL | pass |
| confused/cache-control/r2 | max_turns | 6 | pass | FAIL | FAIL | pass |
| advanced/cache-control/r1 | done | 5 | pass | FAIL | FAIL | pass |
| advanced/cache-control/r2 | max_turns | 6 | pass | FAIL | FAIL | pass |
| beginner/etags/r1 | max_turns | 6 | FAIL | FAIL | pass | pass |
| beginner/etags/r2 | max_turns | 6 | pass | FAIL | FAIL | pass |
| confused/etags/r1 | max_turns | 6 | pass | pass | pass | pass |
| confused/etags/r2 | max_turns | 6 | FAIL | FAIL | FAIL | pass |
| advanced/etags/r1 | max_turns | 6 | pass | FAIL | FAIL | pass |
| advanced/etags/r2 | max_turns | 6 | pass | pass | pass | pass |

Transcripts: `results/tutor_transcripts/`.
