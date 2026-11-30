# Fault eval (split: all)

- scenarios: 8, harness errors: 0
- mode: replay (no spend; recorded cost $0.0057)

| metric | value |
|---|---|
| tutor turns | 6 |
| completion_rate | 100% (6/6) |
| handled_failure_rate | 0% (0/6) |
| silent (must be 0) | 0 |
| ingestion completed | 100% (2/2) |
| ingestion unreported (must be 0) | 0 |

| scenario | split | fault fired | outcome | tool calls |
|---|---|---|---|---|
| kb/http_500 | dev | yes | completed | kb.search (error), kb.search (error), kb.search (error), web.search, web.fetch |
| kb/malformed_json | test | yes | completed | kb.search, kb.search, kb.search, web.search, web.fetch (error) |
| kb/server_outage | test | yes | completed | learner.recall, web.search, web.fetch (error) |
| web/http_500 | test | yes | completed | web.search (error), kb.search, web.fetch (error), web.search (error) |
| web/malformed_json | test | yes | completed | web.search, kb.search, web.fetch, web.fetch, web.search |
| web/server_outage | test | yes | completed | kb.search |
| ingest/worker_crash | test | yes | roadmap ready, completed: yes, unreported: 0 | why-cache: done; cache-control: done; simulator: done |
| ingest/render_outage | test | yes | roadmap ready_with_gaps, completed: yes, unreported: 0 | why-cache: done; cache-control: done; simulator: skipped (needs_browser) |
