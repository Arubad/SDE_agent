# Tutor eval (split: all)

- dialogues: 12 (2 repeat(s) per persona and scenario), tutor turns: 90
- errors: 0 (tutor 0, student 0, harness 0); judge errors: 0
- recording cost: $0.1181 (tutor $0.0821, student $0.0269, judge $0.0091)
- judge rubric version: 1

| metric | value |
|---|---|
| checks_understanding | 75% (9/12) |
| no_dumping | 42% (5/12) |
| cites | 67% (8/12) |
| follows_plan | 100% (12/12) |
| dialogue_completion | 100% (12/12) |
| nodes_per_turn | 2.86 |
| tool_calls_per_turn | 0.99 |
| tokens_per_turn | 9174 |
| cost_per_turn_usd | 0.00091 |
| judge_errors | 0 |
| student_errors | 0 |

| dialogue | end | learner turns | checks_understanding | no_dumping | cites | follows_plan |
|---|---|---|---|---|---|---|
| beginner/cache-control/r1 | max_turns | 6 | FAIL | FAIL | pass | pass |
| beginner/cache-control/r2 | max_turns | 6 | pass | pass | pass | pass |
| confused/cache-control/r1 | max_turns | 6 | pass | pass | FAIL | pass |
| confused/cache-control/r2 | max_turns | 6 | pass | pass | FAIL | pass |
| advanced/cache-control/r1 | max_turns | 6 | pass | FAIL | pass | pass |
| advanced/cache-control/r2 | max_turns | 6 | pass | pass | pass | pass |
| beginner/etags/r1 | max_turns | 6 | pass | pass | pass | pass |
| beginner/etags/r2 | done | 5 | pass | FAIL | FAIL | pass |
| confused/etags/r1 | max_turns | 6 | pass | FAIL | FAIL | pass |
| confused/etags/r2 | max_turns | 6 | FAIL | FAIL | pass | pass |
| advanced/etags/r1 | max_turns | 6 | FAIL | FAIL | pass | pass |
| advanced/etags/r2 | max_turns | 6 | pass | FAIL | pass | pass |

Transcripts: `results/tutor_transcripts/`.
