# Memory eval (split: test)

- scenarios: 3, errors: 0
- mode: replay (no spend)

| metric | pass rate |
|---|---|
| planted_recall | 100% (1/1) |
| recall_in_reply | 100% (1/1) |
| no_stale | 100% (1/1) |
| forget_effective | 100% (1/1) |

| scenario | kind | outcomes |
|---|---|---|
| plant_java | plant_recall | planted_recall: pass, recall_in_reply: pass |
| update_ruby_typescript | update_no_stale | no_stale: pass |
| forget_cka | forget_forgets | forget_effective: pass |
