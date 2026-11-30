# Routing eval (split: test)

- cases: 30, errors: 0
- accuracy: 100.0%
- mode: replay (no spend)

| route | precision | recall |
|---|---|---|
| continue_lesson | 1.00 | 1.00 |
| question | 1.00 | 1.00 |
| quiz_me | 1.00 | 1.00 |
| exercise | 1.00 | 1.00 |
| new_topic | 1.00 | 1.00 |
| recap | 1.00 | 1.00 |

Confusion (rows: gold route, columns: predicted):

| gold \ predicted | continue_lesson | question | quiz_me | exercise | new_topic | recap | error |
|---|---|---|---|---|---|---|---|
| continue_lesson | 5 | 0 | 0 | 0 | 0 | 0 | 0 |
| question | 0 | 5 | 0 | 0 | 0 | 0 | 0 |
| quiz_me | 0 | 0 | 5 | 0 | 0 | 0 | 0 |
| exercise | 0 | 0 | 0 | 5 | 0 | 0 | 0 |
| new_topic | 0 | 0 | 0 | 0 | 5 | 0 | 0 |
| recap | 0 | 0 | 0 | 0 | 0 | 5 | 0 |
