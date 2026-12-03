# Judge calibration

Rubric version 2. Verdicts are a single judge sample.

12 transcripts graded, 12 with a cached judge verdict.
Graded by: Claude Fable 5.2 (high effort) (12).
These grades are not all by a human: where a model graded, the kappas measure how far two models agree, not how far the judge agrees with a person.

| criterion | n | agreement | kappa |
|---|---|---|---|
| checks_understanding | 12 | 100% | 1.00 |
| no_dumping | 12 | 75% | 0.53 |
| cites | 12 | 75% | 0.40 |
| follows_plan | 12 | 100% | n/a |

kappa is n/a only when expected agreement is 1: both raters gave the same single answer on every transcript. When one rater gave the same answer on every transcript and the other did not, kappa is 0.00 whatever the agreement.
A kappa from a rater who never varied is uninformative: read that criterion's agreement instead.

