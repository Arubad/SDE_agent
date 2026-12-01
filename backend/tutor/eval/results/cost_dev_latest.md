# Cost eval (split: dev)

`on` = prompt cache and answer cache on, `off` = both off; consent off, one fixed script, hash embedder (only exact repeats hit the answer cache).

- configs: 2 (mode x session), harness errors: 0
- mode: replay (no spend; recorded cost $0.0116 over both modes)

| metric | off | on | delta (on vs off) |
|---|---|---|---|
| cost_per_completed_turn_usd | 0.00080 | 0.00060 | -24.5% |
| cost_usd | 0.0016 | 0.0012 | -24.5% |
| prompt_cache_hit_rate | 0.0% | 48.9% | n/a |
| answer_cache_hits | 0 | 0 | n/a |
| turns | 2 | 2 | +0.0% |
| completed | 2 | 2 | +0.0% |
| input_tokens | 12730 | 14 | -99.9% |
| cache_read_tokens | 0 | 6246 | n/a |
| cache_write_tokens | 0 | 6520 | n/a |
| output_tokens | 649 | 655 | +0.9% |

| config | counted turns | cost USD (all turns run) | answer-cache hits | error |
|---|---|---|---|---|
| on/tutor-lesson | 2 | 0.0047 | 0 |  |
| off/tutor-lesson | 2 | 0.0069 | 0 |  |

Script notes:

- `on/tutor-lesson`: scripted `skip` did not run (no card was pending)
- `on/tutor-lesson`: the approval card after `I would like to learn about Cache-Control today.` was auto-answered {"approved": false} and counted as a turn
- `off/tutor-lesson`: scripted `skip` did not run (no card was pending)
- `off/tutor-lesson`: the approval card after `I would like to learn about Cache-Control today.` was auto-answered {"approved": false} and counted as a turn
