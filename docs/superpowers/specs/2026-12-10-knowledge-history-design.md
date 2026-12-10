# ACKI Knowledge Graph: Knowledge History and Trust Levels Design

**Date:** 2026-12-10
**Status:** Draft for approval
**Parent design:** `docs/superpowers/specs/2026-11-10-knowledge-graph-design.md`. Its trust and HITL rules (§7) are binding here.
**Companion:** `2026-12-10-entity-resolution-design.md`. History is only useful if the conversations attach to the same entity.

Notation: **[Suggested]** = from the review feedback the user shared. **[Call]** = my call, open to correction.

---

## 1. Intent and why

> Conversation 1: We selected Redis for caching.
> Conversation 2: Redis caused an invalidation problem.
> Conversation 3: We switched to a different caching strategy.

The graph should show this as a story: what was decided, what went wrong, what replaced it, when, and who confirmed each step. [Suggested]

## 2. What exists and what is missing

| Wanted | Today | Gap |
|---|---|---|
| Raw extracted claims | Status `unverified`, each with a quote | None |
| Verified claims | Optional AI review sets `supported` | Shares a status with human approval |
| Approved knowledge | Human approval sets `supported`; `validated` is human or objective check | Same |
| Relationships between entities | Typed edges with their own sources and status | None, apart from duplicate entities (companion spec) |
| History of knowledge | Old decisions are kept as `superseded`; history, status log and sources cannot be deleted | No record of **when** something was said, **why** it changed, or earlier descriptions |

Specific problems:
1. **No conversation time.** Provenance has no timestamp, and a record's `created_at` is when it was ingested. `acki ingest --all` queues transcripts by file name, which is random with respect to time. An old conversation ingested last can be proposed as superseding a newer decision, and decision history can display in the wrong order.
2. **No reason for a change.** `SUPERSEDES` links Redis to its replacement, but not to the invalidation problem that caused the switch.
3. **New descriptions are dropped.** When a record merges with an existing one, only the new quote is kept.
4. **"Who vouched for this" is hidden.** AI-approved and human-approved records both read `supported`.

## 3. Goals and non-goals

**Goals**
- G1. Order everything by when it was said.
- G2. Show whether a record is unchecked, AI-checked or human-approved.
- G3. Keep every description a record has had.
- G4. Link a superseded decision to what caused the change.

**Non-goals**
- "As of date X" queries over the whole graph.
- Detecting contradictions between observations.
- A change to the set of statuses.

## 4. Design, in build order

### 4.1 Conversation time (first, because it fixes a bug)
- Add `said_at` to provenance, from the transcript turn's timestamp or the duel event's `occurred_at`.
- A record's time is the earliest `said_at` among its sources.
- Decision history orders by that time. The supersession pass treats the **later-said** decision as the newer one, whatever order they were ingested in.
- `acki ingest` processes queued sessions oldest first.
- Existing rows are filled from transcripts that still exist. The rest stay empty, fall back to `created_at`, and are shown as "date unknown".

### 4.2 Trust level
Derived from the status log, so nothing is migrated. [Call]

| Level | Meaning |
|---|---|
| Extracted | `unverified` |
| AI-checked | `supported`, last set by the AI reviewer |
| Human-approved | `supported`, last set by a human |
| Validated | `validated` |

Shown in MCP results, `acki review` and the viewer. `rejected` and `superseded` are unchanged.

### 4.3 Description history
- New table `record_versions(id, node_id, body, said_at, session_id, quote, status, created_at, decided_at)`.
- When a merge brings a different description, it is stored as a proposed version. The current description does not change until a human accepts it. [Call]
- Accepting makes it current and keeps the previous one as an older version. Versions are never deleted.

### 4.4 Why it changed
- New table `supersession_reasons(edge_id, node_id)` linking a `SUPERSEDES` relationship to the observations or evidence that caused it. [Call: a table, because a new edge type means rebuilding `edges`]
- The supersession pass is also given observations about the shared entity, and may name which ones motivated the change. Only offered ids count.
- It is confirmed or rejected together with the supersession.

## 5. The example, afterwards

```
Redis for caching                      said 3 Nov    superseded      human-approved
   │ replaced by, because of:
   │   "Redis caused an invalidation problem"        said 10 Nov
   ▼
Different caching strategy             said 18 Nov   current         extracted
```

(Dates are illustrative.)

## 6. Acceptance criteria
1. Ingesting the three conversations in reverse order yields the same history, oldest first, with the supersession pointing from the new strategy to Redis.
2. `get_decision_history` returns the old decision, the new one, their dates and the reason.
3. The old decision remains searchable under history and is never overwritten.
4. An AI-approved and a human-approved record are reported differently.
5. A merge with a new description leaves the current text unchanged and creates one proposed version; accepting it keeps the old text in history.
6. An existing database upgrades with all data intact, and the existing tests pass.

## 7. Risks
- **More to review.** Proposed descriptions add to the queue. If it becomes noise, only propose them for entities and decisions.
- **Wrong reason attached.** Contained by human confirmation.
- **Missing dates** for conversations whose transcripts are gone.

## 8. Suggested order across both specs
1. Conversation time (§4.1): small, and fixes wrong ordering today.
2. Entity resolution.
3. Trust level (§4.2).
4. Reasons (§4.4), then description history (§4.3).
