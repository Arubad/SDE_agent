# Live check: the tutor on the Kubernetes roadmap (2026-12-01)

The owner's Kubernetes roadmap (`backend/tutor/tests/fixtures/roadmaps/kubernetes.txt`, pasted as-is) was ingested
from scratch on the compose stack and then used for scripted tutor and Q&A sessions through the HTTP API. This is the
first end-to-end run of the tutor on real content since Phases 4–6b; the earlier
[ingestion report](ingestion-report-kubernetes.md) covered ingestion only.

## Setup

- **Code:** `main` at `b08d68f` (Phase 6b merged). The API image was rebuilt and the compose database migrated to
  `0014` on startup.
- **Services:** the compose stack (Postgres, Qdrant, SearXNG, Playwright MCP) plus Phoenix (`--profile observability`).
- **Model:** Claude Haiku 5.5 via Foundry (`llm_provider: foundry`). Default settings, except where noted.
- **Learner:** a fresh learner, with personal-memory consent never answered (so no facts are stored).
- **Driver:** a script that posts turns, records every SSE frame and answers cards with fixed rules: skip the
  session-start card, approve a `replace_plan`, decline anything else, and answer quizzes as a mixed learner.

## Ingestion

| Step | Result |
|---|---|
| Parse | 4 stages, 19 skills, 9 resources in 22 s |
| Resolve | 2 of 9 resolved by search; the reviewer (the driver, standing in for the owner) pasted 7 URLs, reusing the ones from the 23 Nov run and the two kubernetes.io pages the roadmap names |
| Ingest | `ready` after 690 s: 10 of 10 resources done (Killercoda `linked_only`), 32 pages, 5 videos (5/5 transcripts, 5/5 creator chapters), 911 chunks |
| Summaries | 375 of 375 sections, not cut by the budget |
| Ingestion agent | 27 actions over a plan pass and 2 recovery rounds, $0.009. Proposed 2 kubernetes.io pages (resource limits, debugging pods), approved and ingested. Proposed 2 YouTube videos for the **Volumes** skill, which has no content; left pending for the owner |

Search was weaker than on 23 Nov (2 of 9 resolved, against most of them then): SearXNG's engines returned few
results, which `running-locally.md` already warns about.

## Tutor session (9 turns, 3 card answers)

| Turn | Route and tools | Cost | Time | Result |
|---|---|---|---|---|
| `start` | session-start card, then today's plan | $0 | 0 s | Plan: Containers vs. Pods, 45 min, with the course video, the Pods docs page and the roadmap video |
| "I'm new… used Docker… where should I start?" | `kb.search` | $0.0082 | 11.8 s | Good. Mapped Compose to Pods for this learner, 3 roadmap citations, ended with a check question |
| `continue` | `kb.search` | $0.0017 | 8.2 s | Good lesson step with a two-container manifest. **One `[1]` marker with no source** (finding 2) |
| "Pod vs container, why not schedule containers?" | `kb.search` | $0.0024 | 10.6 s | Good, 2 roadmap citations |
| `quiz` | stored questions | $0.0002 | 2 s | **Off topic: all 3 questions were about the `crun` README** (finding 1). Mastery stayed 0 |
| "What changed for sidecar containers recently?" | `kb.search`, `docs.mslearn.microsoft_docs_search` | $0.0037 | 13.8 s | Accurate in outline (native sidecars, default on since 1.29). **Markers [1]–[5] with no sources**, and the model itself added that earlier markers had no URLs and some claims came from memory (finding 2) |
| `research` "Helm charts" | 10 tool calls (search, 6 fetches, DeepWiki, MS Learn) | $0.0093 | 23.3 s | `create_roadmap` approval card with the raw payload (7 skills, 8 resources). Declined: "OK, nothing was created." The Approvals page shows it as `declined` |
| `recap` | session-start card | $0 | 0 s | Offered the previous session, an empty one from a first aborted run ("No conversation in this session.") (finding 4) |
| `plan` | planner | $0 | 0 s | Plan returned |

## Q&A sessions

- "What does the kube-scheduler do?", "How do I see why a pod is stuck in CrashLoopBackOff?": `kb.search` only, 2–3
  roadmap citations each, 7–11 s, $0.001–0.003.
- **Answer cache:** the first answer was stored (1 row). Asked again as the first question of a new Q&A session, it
  came back in 0.0 s for $0 with the same text. (A repeat inside the same session is not served from the cache, by
  design.)

## Memory, exports and tracing

- **Curator:** all 4 sessions ended with a summary and a title (for example "Kubernetes Pods vs. Containers"), $0.0012
  in all. No facts were stored, as consent was never given.
- **Exports:** `plan.ics` 200 (6 KB), `notes.zip` 200 (24 files), `GET /api/learner/export` 200 with sessions, the plan,
  progress and the one cached answer.
- **Phoenix:** 597 spans, covering every ingestion job, each `tutor_turn` and every graph node. The spans carry no
  `gen_ai.*` attributes (a Blueprint 02 gap).

## Cost

| Part | USD |
|---|---|
| Section summaries | 0.1185 |
| Tutor and Q&A turns (17 turns) | 0.0315 |
| Ingestion agent | 0.009 |
| Session curation | 0.0012 |
| Parse | not recorded, a few tenths of a cent |
| **Total** | **about $0.16** |

## Findings

1. **The quiz asks about the wrong documents (high).** The crawler followed GitHub links from kubernetes.io pages and
   ingested 9 READMEs (`containers/crun`, `d2iq-archive/marathon`, `grpc/grpc`, `GoogleContainerTools/distroless`,
   `cncf/foundation`, …) under the doc resource that linked them, so they inherit its skills.
   `assessor._stored_questions` then takes the first 3 stored questions ordered by `Document.url`, and
   `https://github.com/…` sorts before `https://kubernetes.io/…`. The first quiz on Containers vs. Pods asked what
   language crun is written in. Any skill whose resources link to GitHub hits this on its first quiz.
   **Fixed:** such READMEs no longer give stored questions (a `repo` resource's own README still does), and
   documents go by crawl depth before URL. On this roadmap's data the Pods quiz now opens with "What is a Pod in
   Kubernetes?" from the kubernetes.io Pods page.
2. **Citation markers without sources (medium).** In 2 of 4 tutor answers the text has `[n]` markers but the reply's
   source lists are empty. Only the loop's own citations become roadmap sources, so markers the model types itself
   (copying earlier turns), or numbers it gives to `docs.*` results (which are not `url_sources`), point at nothing.
   The learner sees references they cannot follow. Q&A answers were not affected.
   **Fixed:** markers the model typed are dropped from each model response, outside code, before the real ones are
   rendered (`toolloop.drop_typed_markers`). The tutor eval's own transcripts had the same bug, in 10 of 66 replies;
   after re-recording, 0 of 62.
3. **Off-topic READMEs in the index (low).** Besides the quiz, those READMEs are searchable as roadmap content. None
   appeared as a citation in this run.
4. **Recap offers an empty session (low).** A session with no turns becomes "the last session" for the recap card.
5. **The study calendar defaults to 19:00 UTC (low).** Without study settings, `plan.ics` schedules sessions at
   19:00 UTC (00:30 IST). Setting the study time and time zone (`PUT /api/roadmaps/{slug}/study-settings`) fixes it; the default is
   just not local.
6. **The Volumes skill has no content.** The roadmap names no resource for it. The agent's 2 proposed videos are
   pending.

What worked: ingestion end to end, a lesson tailored to the learner's Docker background, roadmap citations on
the answers that used them, approval cards with the raw payload and a durable record, the answer cache,
curation, all three exports, and tracing.
