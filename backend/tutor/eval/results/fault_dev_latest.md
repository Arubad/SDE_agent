# Fault eval (split: dev)

- scenarios: 1, harness errors: 0
- mode: replay (no spend; recorded cost $0.0009)

| metric | value |
|---|---|
| tutor turns | 1 |
| completion_rate | 100% (1/1) |
| handled_failure_rate | 0% (0/1) |
| silent (must be 0) | 0 |
| ingestion completed | n/a (0/0) |
| ingestion unreported (must be 0) | 0 |

| scenario | split | fault fired | outcome | tool calls |
|---|---|---|---|---|
| kb/http_500 | dev | yes | completed | kb.search (error), kb.search (error), kb.search (error), web.search, web.fetch (error) |
