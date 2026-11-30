# Memory eval (split: all)

- scenarios: 6, errors: 0
- mode: replay (no spend)

| metric | pass rate |
|---|---|
| planted_recall | 100% (2/2) |
| recall_in_reply | 100% (2/2) |
| no_stale | 100% (2/2) |
| forget_effective | 100% (2/2) |

| scenario | kind | outcomes |
|---|---|---|
| plant_go | plant_recall | planted_recall: pass, recall_in_reply: pass |
| plant_java | plant_recall | planted_recall: pass, recall_in_reply: pass |
| update_python_rust | update_no_stale | no_stale: pass |
| update_ruby_typescript | update_no_stale | no_stale: pass |
| forget_aws | forget_forgets | forget_effective: pass |
| forget_cka | forget_forgets | forget_effective: pass |
