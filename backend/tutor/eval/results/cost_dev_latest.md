# Cost eval (split: dev)

`on` = prompt cache and answer cache on, `off` = both off; consent off, one fixed script, hash embedder (only exact repeats hit the answer cache).

- configs: 2 (mode x session), harness errors: 0
- mode: replay (no spend; recorded cost $0.0113 over both modes)

| metric | off | on | delta (on vs off) |
|---|---|---|---|
| cost_per_completed_turn_usd | 0.00081 | 0.00068 | -16.2% |
| cost_usd | 0.0016 | 0.0014 | -16.2% |
| prompt_cache_hit_rate | 0.0% | 47.3% | n/a |
| answer_cache_hits | 0 | 0 | n/a |
| turns | 2 | 2 | +0.0% |
| completed | 2 | 2 | +0.0% |
| input_tokens | 13029 | 14 | -99.9% |
| cache_read_tokens | 0 | 6497 | n/a |
| cache_write_tokens | 0 | 7211 | n/a |
| output_tokens | 636 | 782 | +23.0% |

| config | counted turns | cost USD (all turns run) | answer-cache hits | error |
|---|---|---|---|---|
| on/tutor-lesson | 2 | 0.0051 | 0 |  |
| off/tutor-lesson | 2 | 0.0062 | 0 |  |

Script notes:

- `on/tutor-lesson`: scripted `skip` did not run (no card was pending)
- `on/tutor-lesson`: the approval card after `I would like to learn about Cache-Control today.` was auto-answered {"approved": false} and counted as a turn
- `off/tutor-lesson`: scripted `skip` did not run (no card was pending)
- `off/tutor-lesson`: the approval card after `I would like to learn about Cache-Control today.` was auto-answered {"approved": false} and counted as a turn
