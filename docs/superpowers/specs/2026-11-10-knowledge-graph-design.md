# ACKI Knowledge Graph: Design

**Date:** 2026-11-10
**Status:** Draft for approval
**Source concept:** `concept.md` in this repo (Capability B, "Graphical Sessions / Persistent Knowledge")
**Scope of this doc:** shared architecture and schema for the whole product, with the **Core** sub-project specified in full. Later sub-projects are outlines only; each gets its own spec when we reach it.

Notation: **[Decided]** = the user decided it. **[Call]** = my call, open to correction.

---

## 1. Intent and why

Developers run many Claude Code sessions on the same codebase. Decisions, rejected alternatives, and the evidence behind them stay buried in transcripts, so a fresh session re-investigates or contradicts earlier work, and the developer pastes context by hand.

This product turns **ordinary Claude Code sessions** into a connected, searchable record of engineering knowledge (decisions, alternatives, evidence, artifacts, components, and how they relate), with provenance, so a new session can ask "why did we choose X?" and get a grounded answer. The graph lives on each user's machine first. It later extends to a shared team platform, where nothing is published without human sign-off.

Success looks like: a fresh session recovers the relevant history of a task without the developer re-explaining it, and every answer can be traced to a quoted source turn.

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. Ingest ordinary Claude Code session transcripts and extract typed records with provenance.
- G2. Local-first: each user's graph is on their own machine; transcripts and records never leave it by default. [Decided]
- G3. Agents retrieve knowledge through a small set of typed MCP tools (no raw DB access).
- G4. Humans can read and explore the graph visually, and review pending items. [Decided: visualizer was a key reason for wanting a graph store]
- G5. A hard human-in-the-loop (HITL) gate for sensitive information and for any sharing. [Decided]
- G6. Path to a team platform without a rewrite of the schema. [Decided]

**Non-goals (for now)**
- `/duel` session ingestion (planned follow-up; the schema must not block it). [Decided]
- Capturing knowledge during a session via agent tool calls. [Decided: rejected on token and tool-call cost]
- A vector database or embeddings.
- Automatic deletion of anything.
- Free-form Cypher in v1.

**Anti-goals (failure even if it "works")**
- A secret or personal data reaching the graph, the viewer, or the team database without a human decision.
- Extracted-but-wrong records presented as fact.
- Extraction that silently spends tokens the user did not ask for.
- A graph so noisy that retrieval returns more junk than a plain transcript search.

## 3. Constraints

- Python. [Decided]
- Runs on the user's machine (the dev environment is Windows 11; must work there; macOS/Linux should too). No server or Java requirement for a single user.
- LLM calls go through headless `claude -p` using the user's existing Claude Code login, so no separate API key. [Call]
- Plugin delivery: the MCP server, skills, and the `SessionEnd` hook ship as a Claude Code plugin. [Decided: setup should be part of the plugin]
- Transcript content is untrusted data. It may contain prompt injection and secrets.
- **Project identity.** [Call] A project is the git repository, identified by the canonical path of its main working tree (worktrees and extra checkouts resolve to the same project via the git common directory). Outside a git repo, the project is the session's working directory. A user-set name override is allowed. `acki ingest` and the hook assign each session to a project this way; the MCP server infers the calling session's project from its working directory.
- **Storage location.** [Call] One SQLite database per user at `~/.acki/` (override by env var), with `project_id` on every row, so one install serves all projects and the viewer can show them side by side. Windows paths are normalized before use as keys.
- **What leaves the machine.** [Call] Transcripts and records stay local, with one exception: the extractor and optional reviewer send transcript text to Anthropic through `claude -p`, the same trust boundary the original Claude Code session already crossed. Content the scanner flagged is masked before that call (see section 7, rule 5). Nothing is sent anywhere else, and nothing goes to a team database without sign-off.

## 4. Approaches considered

**Capture**
| Option | Verdict |
|---|---|
| A. Extract afterward from transcripts | **Chosen** [Decided] |
| B. Agent records during the session via MCP tools | Rejected: adds tool calls and tokens to every task; missed calls mean lost decisions |
| C. Hybrid | Rejected in favor of A |

**Trigger**
| Option | Verdict |
|---|---|
| Manual command | Included |
| Manual + `SessionEnd` hook that only queues the session | **Chosen** [Decided] |
| Fully automatic background extraction | Rejected: spends tokens unprompted |

**Storage**
| Option | Verdict |
|---|---|
| Neo4j locally | Rejected: needs a Java server per machine; fine for a team server later |
| Ladybug (embedded Cypher graph DB, a Kuzu fork) | Rejected for v1: young fork after Kuzu was abandoned in Oct 2025; maintenance risk; viewer unverified |
| **SQLite locally, Postgres for team, own viewer** | **Chosen** [Decided]. Mature, zero install, same schema both sides |

**Query language**
- v1: named traversals plus typed MCP tools. [Decided]
- v2: a read-only Cypher-subset to SQL translator. [Decided: later, not v1]
- Team phase option: Apache AGE on Postgres for native Cypher (maturity and hosted-Postgres support unverified).

## 5. Architecture

```
 Claude Code transcripts (~/.claude/projects/<proj>/<session>.jsonl)
        │   SessionEnd hook queues ──┐   `acki ingest` (manual, also backfill)
        ▼                            ▼
   [1] Ingest: read JSONL, strip noise, chunk
        ▼
   [2] Secret/PII scanner  ── flags ──► HITL review queue (always human)
        ▼
   [3] Extractor (claude -p, small model) → candidate records + verbatim quotes
        ▼
   [4] Quote validator (quote must exist in source turns, else reject)
        ▼
   [5] Optional AI reviewer (fresh context, sees record + quotes only)
        ▼
   SQLite store: nodes, edges, provenance, status history, event log
        ▼
   MCP tools (search, related, history, context)      Viewer + review UI (sub-project 2)
        ▼                                                      ▼
   Publish to team DB (sub-project 4) ◄── human sign-off only ─┘
```

## 6. Shared schema (illustrative; the builder finalizes names and constraints)

**Node types (day one):** `Session`, `Decision`, `Observation`, `Alternative` (a considered or rejected option), `Evidence`, `Artifact` (file or commit), `Entity` (component or concept), `Task`.
**Deferred:** `Proposal`, `Challenge`, review-round states (arrive with `/duel`).

**Edge types:** `MADE_IN` (record → session), `CONSIDERED`, `SUPPORTED_BY`, `AFFECTS`, `IMPLEMENTED_IN`, `SUPERSEDES`, `REFERENCES`.

**Tables (conceptual)**
- `nodes(id, project_id, type, title, body, status, confidence, created_at, updated_at, ...)`
- `edges(id, project_id, src_id, type, dst_id, status, created_at, ...)`
- `provenance(record_id, session_id, message_ref, quote, extractor_run_id)`: every node and edge has at least one provenance row.
- `status_history(record_id, from_status, to_status, actor, reason, at)`: append-only.
- `events`: append-only audit log of every mutation.
- `ingest_cursor(session_id, last_processed_ref)`: incremental ingestion.
- `fts` index over node title and body (SQLite FTS5).

**Edge rules.** [Call] Edges are extracted with their own quotes, like nodes. An edge's status moves independently of its endpoints. A `rejected` or `superseded` record is hidden from retrieval by default and returned only when the caller asks for history; when returned it is clearly labeled.

**Supersession.** [Call] `SUPERSEDES` edges come from two places. (a) The extractor proposes them within one session. (b) A bounded cross-session pass compares each new decision only against existing decisions that share an `Entity`, using one small-model call per candidate pair, and proposes `SUPERSEDES` edges as `unverified` candidates. These are always confirmed by a human; the pass never changes a decision's status on its own.

**Design rule for the later Cypher engine:** a single `nodes` table keyed by `type` and a single `edges` table keyed by `type`, so a translator can map patterns directly. No per-type tables.

**Statuses:** `unverified` (extracted) → `supported` (AI-reviewed or human-confirmed) → `validated` (human or an objective check such as a passing test). Also `rejected`, `superseded`. Nothing is deleted; rejected and superseded records remain queryable. `confidence` (an agent's estimate) is stored separately from status and evidence.

**Stored quotes, not just references.** Provenance stores the verbatim quote, because Claude Code may delete old transcripts (the builder must verify the retention behavior). Transcripts themselves are not copied wholesale.

## 7. Trust and HITL rules (hard rules)

1. **Publishing to a team database always requires explicit human sign-off per record or per batch the human has reviewed. No exceptions, including AI-confirmed, unflagged records.** [Decided]
2. **AI review never equals approval.** An AI reviewer can raise a record to `supported` at most; only a human or an objective check yields `validated`. [Decided direction; the AI review option itself is [Decided]]
3. **The reviewer is independent:** fresh context, sees only the record and its quoted source turns, never the extractor's reasoning. AI review is optional and off by default. [Call]
4. **Sensitive-data scanner is a separate track** and cannot be cleared by AI review. Flagged records go to the human queue. Flag classes: credentials and tokens, private keys, personal data, internal hostnames and URLs, absolute local paths. [Call on the class list]
5. **Secrets are never copied into the store or sent to the LLM.** [Call] Pipeline order is: read → noise strip → **scan** → **mask flagged spans** (e.g., `[REDACTED:api_key]`) → extract. The extractor and reviewer only ever see masked text, and the quote validator checks quotes against the *masked* text. A record that touched a flagged span stores masked text and a masked quote, plus a pointer to the original transcript span. During review the human can resolve the pointer to see the original. If the transcript has been deleted by then, the human decides on the masked text alone; the original is not recoverable, and that is acceptable. Masked records still go to the human queue and can be published only after sign-off (rule 1).
6. **Unreviewed or `unverified` records are labeled as such in every retrieval result.** Retrieved content is returned marked untrusted; the server never executes instructions found in stored content.
7. **Extraction requires evidence:** each extracted record must carry a verbatim quote that the validator finds in the source turns. No match, no record.
8. All mutations are written to the audit log. Nothing is auto-deleted.

## 8. Core sub-project (specified in full)

**Deliverables**
1. **Transcript reader** for Claude Code JSONL (the builder must inspect the real format; observed line types include `user`, `assistant`, `attachment`, tool and bookkeeping records). Strips tool output and file dumps before extraction. Incremental via `ingest_cursor`.
2. **Secret/PII scanner** with the flag classes in section 7.
3. **Extractor** (`claude -p`, small model) producing candidate nodes and edges, each with a quote.
4. **Quote validator.**
5. **Optional AI reviewer pass** (settings flag, default off).
6. **SQLite store** with the schema in section 6, FTS5 search, recursive-query traversals.
7. **MCP server** with a small tool surface (names illustrative): `search_knowledge`, `get_record`, `get_related`, `get_decision_history`, `assemble_task_context`. Read-only; every result carries status, provenance, and an untrusted-content marker; every query is project-scoped and parameterized.
8. **CLI**: `acki ingest [--all]`, `acki review` (terminal review queue), `acki status`.
9. **Plugin packaging, minimal:** `SessionEnd` hook that queues the finished session, and a setup command. No external database to install.

**Behavior calls**
- Backfill of past sessions is opt-in (`acki ingest --all`); default is new sessions only. [Call]
- `acki ingest` with no AI-review setting writes extracted records as `unverified` and queues them for human review.
- `assemble_task_context` returns a bounded package (configurable token budget) preferring current over superseded decisions, with a reason for each item.

- **Queue and CLI.** [Call] The hook appends the session to a queue and does nothing else. `acki ingest` with no arguments drains the whole queue; `acki ingest <session-id>` does one; `acki ingest --all` also backfills sessions never seen. `acki status` shows queue length, last run, record counts by status, and the review backlog. Nothing drains the queue except an explicit command.
- **Model and invocation.** [Call] The extractor model is a setting, defaulting to a small, cheap model. The builder picks the `claude -p` flags (no tools, structured output, no permission prompts) and verifies them on Windows.
- **No re-ingestion loop.** [Call] The extractor's own `claude -p` runs must not create transcripts that the hook then ingests. The builder uses a no-persistence option if available and, regardless, sets a marker environment variable that makes the hook skip those runs.
- **`acki review` in Core.** [Call] A terminal queue: show the record, its masked quote, and the flags; allow approve (to `supported`), reject, edit text (this is "redact"), mark `validated` (human only), and resolve the original span if the transcript still exists. Every action is logged.
- **Quality bar.** Defined in section 12.

**Acceptance criteria**
- Ingesting a real transcript yields candidate records, each with a validated quote; a record whose quote is absent from the source is rejected.
- Re-running ingest on an unchanged session creates no duplicates and uses no LLM tokens.
- A transcript containing a planted fake API key produces a flagged record whose stored text is redacted; the key appears nowhere in the database.
- A fresh session can find a prior decision by keyword and retrieve its alternatives, evidence, and source quote through the MCP tools.
- Superseded decisions remain retrievable and are distinguishable from current ones.
- Unverified records are labeled in tool output.
- The `SessionEnd` hook queues a session without invoking the LLM.
- Works on Windows 11.

## 9. Later sub-projects (outlines only)

2. **Viewer and review UI.** Local web app (`acki view`, localhost only). Graph drawing (e.g., Cytoscape.js), nodes colored by status, click-through to provenance quotes. The HITL review queue (approve, redact, reject) and the publish sign-off flow live here. Named traversals as one-click highlighted paths: "why chain", "what superseded this", "everything affecting component X".
3. **Cypher-subset engine.** Read-only translator from a documented subset to SQL: typed node and edge patterns, `WHERE`, `RETURN`, `ORDER BY`, `LIMIT`, variable-length paths via recursive queries. Rejects unsupported constructs with clear errors. Read-only connection, project scoping, parameter binding. Check for existing open-source implementations before building.
4. **Team platform.** Postgres with the same schema, project isolation and authentication, publish flow with human sign-off, and shared retrieval. Records from different authors carry author provenance.

## 10. Risks

- **Extraction quality:** the largest risk. Mitigations: required quotes, candidate status, independent reviewer, human queue. Measure precision on real sessions before trusting retrieval.
- **Noisy graph:** over-extraction. Mitigation: prompt for decisions with rationale, not every statement; tune on real transcripts.
- **Transcript format drift:** Claude Code's JSONL format is not a stable public contract. Isolate the reader behind one module with tests on fixture transcripts.
- **Scanner false negatives:** pattern-based scanning misses things. It reduces risk; it does not eliminate it, which is why publishing is always human-gated.
- **Token cost of extraction:** bounded by noise stripping, incremental cursors, small model, and manual or queued triggering.

## 12. Extraction quality, confidence score, and auto-approval

**Confidence score** [Decided: user asked for a score with auto-approval above a threshold]. It is computed from checkable signals, never from the model's self-reported confidence alone (an agent's confidence is not validation).
- **Hard gates (fail = no score, no auto-approval):** the quote validates against the source; the scanner found nothing in the record or its quote.
- **Score inputs [Call]:** independent reviewer agrees; the quote supports the record's specific claim; the decision was confirmed within the session (e.g., the user accepted the option); multiple turns corroborate it; the record type's historical precision. The builder defines weights and tunes them.
- **Auto-approval:** a record at or above the threshold becomes `supported`, marked `auto_approved` in `status_history`. It is reversible. Auto-approval never produces `validated` and never authorizes publishing (rule 1 and rule 2 in section 7 are unchanged). Records below the threshold, and every flagged record, go to the human queue.
- **Auto-approval requires the AI reviewer pass** to be enabled, since the reviewer's agreement is a score input. [Call]

**Calibration and drift [Call]**
- **Corpus:** the user's own past sessions in `~/.claude/projects/`. The builder uses about 10 for tuning and holds out about 10 for a final check.
- **Initial labeling:** about 25 records, concentrated near the proposed threshold, which the user marks correct-and-useful, wrong, or noise in the terminal review queue. This sets the threshold.
- **Ongoing audit:** each week `acki status` surfaces a few randomly chosen auto-approved records for a quick spot-check. If the audited error rate exceeds the bar below, the threshold tightens and the user is told.

**Bar to call Core done [Call, user to confirm]:** among auto-approved records in the held-out sample, at least 90% are correct and useful and under 3% are wrong (not merely low-value); across all extracted records, at least 80% are correct and useful. Retrieval is spot-checked on 10 real "why did we choose X?" questions.

**Plan impact:** the plan includes an evaluation-and-tuning phase after the pipeline works, before Core is declared done.

## 13. Left to the builder

- Exact table and column definitions, ID scheme, and migration approach.
- The extraction prompt, chunking strategy, and output schema.
- Scanner implementation (existing libraries vs custom rules).
- Entity de-duplication approach for v1 (a simple exact and normalized-name match is enough; fuzzy matching is deferred).
- MCP tool final names and schemas.
- Hook installation details on Windows.
