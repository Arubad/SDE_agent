# Tutor eval (split: dev)

- dialogues: 6 (2 repeat(s) per persona and scenario), tutor turns: 42
- errors: 0 (tutor 0, student 0, harness 0); judge errors: 0
- mode: replay (no spend; recorded tutor cost $0.0424, student $0.0115)
- judge rubric version: 2

| metric | value |
|---|---|
| checks_understanding | 67% (4/6) |
| no_dumping | 33% (2/6) |
| cites | 50% (3/6) |
| follows_plan | 100% (6/6) |
| dialogue_completion | 100% (6/6) |
| nodes_per_turn | 2.71 |
| tool_calls_per_turn | 1.12 |
| tokens_per_turn | 10946 |
| cost_per_turn_usd | 0.00101 |
| judge_errors | 0 |
| student_errors | 0 |

| dialogue | end | learner turns | checks_understanding | no_dumping | cites | follows_plan |
|---|---|---|---|---|---|---|
| beginner/etags/r1 | max_turns | 6 | FAIL | FAIL | pass | pass |
| beginner/etags/r2 | max_turns | 6 | pass | FAIL | FAIL | pass |
| confused/etags/r1 | max_turns | 6 | pass | pass | pass | pass |
| confused/etags/r2 | max_turns | 6 | FAIL | FAIL | FAIL | pass |
| advanced/etags/r1 | max_turns | 6 | pass | FAIL | FAIL | pass |
| advanced/etags/r2 | max_turns | 6 | pass | pass | pass | pass |

Transcripts: `results/tutor_transcripts/`.
