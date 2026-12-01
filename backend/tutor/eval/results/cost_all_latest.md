# Cost eval (split: all)

`on` = prompt cache and answer cache on, `off` = both off; consent off, one fixed script, hash embedder (only exact repeats hit the answer cache).

- configs: 18 (mode x session), harness errors: 0
- mode: replay (no spend; recorded cost $0.0236 over both modes)

| metric | off | on | delta (on vs off) |
|---|---|---|---|
| cost_per_completed_turn_usd | 0.00103 | 0.00054 | -48.0% |
| cost_usd | 0.0155 | 0.0081 | -48.0% |
| prompt_cache_hit_rate | 0.0% | 63.8% | n/a |
| answer_cache_hits | 0 | 3 | n/a |
| turns | 15 | 15 | +0.0% |
| completed | 15 | 15 | +0.0% |
| input_tokens | 109730 | 112 | -99.9% |
| cache_read_tokens | 0 | 55224 | n/a |
| cache_write_tokens | 0 | 31223 | n/a |
| output_tokens | 9057 | 6999 | -22.7% |

| config | counted turns | cost USD (all turns run) | answer-cache hits | error |
|---|---|---|---|---|
| on/tutor-lesson | 7 | 0.0047 | 0 |  |
| on/qa-1 | 1 | 0.0006 | 0 |  |
| on/qa-2 | 1 | 0.0006 | 0 |  |
| on/qa-3 | 1 | 0.0006 | 0 |  |
| on/qa-4 | 1 | 0.0006 | 0 |  |
| on/qa-5 | 1 | 0.0001 | 1 |  |
| on/qa-6 | 1 | 0.0006 | 0 |  |
| on/qa-7 | 1 | 0.0001 | 1 |  |
| on/qa-8 | 1 | 0.0001 | 1 |  |
| off/tutor-lesson | 7 | 0.0069 | 0 |  |
| off/qa-1 | 1 | 0.0011 | 0 |  |
| off/qa-2 | 1 | 0.0011 | 0 |  |
| off/qa-3 | 1 | 0.0011 | 0 |  |
| off/qa-4 | 1 | 0.0011 | 0 |  |
| off/qa-5 | 1 | 0.0011 | 0 |  |
| off/qa-6 | 1 | 0.0010 | 0 |  |
| off/qa-7 | 1 | 0.0011 | 0 |  |
| off/qa-8 | 1 | 0.0011 | 0 |  |

Script notes:

- `on/tutor-lesson`: scripted `skip` did not run (no card was pending)
- `on/tutor-lesson`: the approval card after `I would like to learn about Cache-Control today.` was auto-answered {"approved": false} and counted as a turn
- `off/tutor-lesson`: scripted `skip` did not run (no card was pending)
- `off/tutor-lesson`: the approval card after `I would like to learn about Cache-Control today.` was auto-answered {"approved": false} and counted as a turn
