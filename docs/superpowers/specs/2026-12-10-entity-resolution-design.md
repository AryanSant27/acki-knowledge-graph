# ACKI Knowledge Graph: Entity Resolution Design

**Date:** 2026-12-10
**Status:** Draft for approval
**Parent design:** `docs/superpowers/specs/2026-11-10-knowledge-graph-design.md`, which deferred fuzzy matching of entities (§13). Its trust and HITL rules (§7) are binding here.
**Builds on:** duel ingestion (`2026-12-10-duel-ingest-design.md`), for the shared extraction path.

Notation: **[Decided]** = the user decided it. **[Call]** = my call, open to correction.

---

## 1. Intent and why

Entities are matched by exact title, ignoring case and spacing. "Auth Service" and "authentication service" become two unconnected nodes. A question about one misses everything attached to the other, and supersession detection, which needs two decisions to share an entity, silently fails.

The extractor causes much of this: it reads only the new transcript, so it cannot reuse a name it has never seen.

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. The extractor is told which entities already exist and can say a mention refers to one. [Decided: layer 1]
- G2. Confirmed alternative names are remembered and merge automatically afterwards. [Decided: layer 2]
- G3. A human can confirm or reject a proposed match, merge two entities by hand, and undo a merge.
- G4. After a merge, retrieval behaves as if there were one entity.

**Non-goals**
- A second pass that searches for similar pairs after ingest (layer 3). Build it only if duplicates persist in real use. [Decided]
- Resolution for any type other than `Entity`.
- Rewriting an entity's description from newer conversations.
- Matching across projects.
- Embeddings or a vector store.

**Anti-goals**
- Two different components merged without a human deciding.
- A merge that destroys information or cannot be undone.

## 3. Approaches considered

| Option | Verdict |
|---|---|
| A. Offer known entities in the extraction prompt, human confirms | **Chosen**: no extra LLM calls, catches most renamings |
| B. String similarity (edit distance, token overlap) | Rejected as the matcher: "auth service" and "OAuth service" look alike, "DB" and "database" do not. Used only to choose what to offer |
| C. Embedding similarity | Rejected: new dependency and infrastructure, against the parent design |
| D. Let the model merge directly | Rejected: a wrong merge mixes two histories with no one noticing |

## 4. Behaviour

### 4.1 The matching rule

```
new Entity mention
 ├─ title or confirmed alias matches ──► attach to that entity (automatic, as today)
 ├─ model says it is a known one ──────► create it, and record a proposed match
 │                                          ├─ human confirms ─► merge, save alias
 │                                          └─ human rejects ──► stays separate, never re-proposed
 └─ otherwise ─────────────────────────► new entity
```

### 4.2 Offering known entities
- For each chunk, select up to 50 canonical, non-rejected entities of the project: first those whose name or alias shares a word with the chunk, then the most recently updated. [Call: 50]
- Entities flagged `needs_human` are never sent.
- They are passed as one line of escaped JSON, labelled untrusted data, with short ids (`k1`, `k2`, …), names, aliases and the first 120 characters of the description.
- `ExtractedRecord` gains an optional `same_as`. It counts only on an `Entity` record and only when it names an offered id. Anything else is ignored, without rejecting the output.
- The record's quote must still validate against the transcript. Offered entities are context and cannot be quoted.

### 4.3 Merging
- A merge sets `merged_into` on one entity, pointing at the surviving one. No node, edge or source is moved or deleted.
- Everything that reads the graph resolves an entity to its survivor and treats the edges of all merged entities as the survivor's.
- The survivor defaults to the older entity. [Call]
- The merged entity's name becomes an alias of the survivor.
- Chains resolve to the end. A merge that would make a loop is refused.
- Unmerge clears the pointer and removes the alias that merge added. Because nothing moved, the graph is as before.
- Only a `human:` actor can merge or unmerge. Both are written to the event log.

### 4.4 Reviewing
- `acki review` gains a third phase after relationships: it shows both names, descriptions and source quotes, with `a` merge, `r` keep separate, `s` skip, `q` quit.
- The viewer shows a proposed match in the side panel with the same two decisions, calling the same function in `review_actions.py`.
- `acki entities list` shows entities with their aliases. `acki entities merge <id> <id>` and `acki entities unmerge <id>` work without a proposal.
- `acki status` shows the number of proposed matches.

## 5. Data (schema version 6)

Additive only; no existing table is rebuilt.

| Change | Purpose |
|---|---|
| `nodes.merged_into TEXT NULL` | Points at the surviving entity |
| `entity_aliases(project_id, alias_key, alias, node_id, created_by, created_at)`, unique on `(project_id, alias_key)` | Confirmed other names. `alias_key` uses the existing `normalize_for_match` |
| `entity_matches(id, project_id, node_id, target_id, status, session_id, quote, created_at, decided_at)`, unique on the pair | Proposed, confirmed and rejected matches |

A separate table is used because adding a `SAME_AS` edge type would mean rebuilding `edges` to change its type constraint. [Call]

## 6. What changes

| Module | Change |
|---|---|
| `store.py`, `schema.sql` | Migration, alias lookup in `find_node` for entities, resolve-to-survivor, merge and unmerge |
| `prompts.py`, `extractor.py` | Known-entities block, `same_as` |
| `pipeline.py` | Select entities per chunk, record proposals |
| `retrieval.py` | Search, related records and task context resolve merged entities |
| `store.decisions_sharing_entity` | Compare survivors, so merged entities count as shared |
| `viewer/api.py`, `app.js` | Hide merged nodes, redraw their edges to the survivor, show proposals |
| `review_actions.py`, `reviewloop.py`, `cli.py` | Decisions and commands above |

Existing duplicates are not changed by the upgrade. They can be merged with `acki entities merge`.

## 7. Edge cases
- Two ingests propose the same pair: one row.
- A proposal whose entity was since rejected or merged is dropped from the queue.
- An alias that equals another entity's title: refused, with a message naming that entity.
- A merge leaves a self-relationship (both ends resolve to the survivor): it is hidden, not deleted.
- The model proposes a match for an entity that already matched by title or alias: ignored.

## 8. Acceptance criteria
1. With "Auth Service" stored, a later session mentioning "authentication service" and a fake model returning `same_as` produces two entities and one proposed match.
2. Confirming it makes search for either name return one entity carrying the relationships of both.
3. A third session using "authentication service" attaches to the survivor with no proposal and no review.
4. Rejecting a proposal keeps both, and the pair is not proposed again.
5. Unmerge restores the previous retrieval results exactly.
6. A non-human actor cannot merge.
7. A `same_as` naming an unknown id, another project's entity or a non-entity record is ignored.
8. A flagged entity never appears in a prompt.
9. Two decisions affecting two merged entities are compared by the supersession pass.
10. A version 5 database upgrades with all data intact, and the existing tests pass.

## 9. Risks
- **The model over-matches.** Contained by human confirmation. If most proposals are rejected, tighten the prompt.
- **The model under-matches**, or the right entity is not among the 50 offered. Duplicates remain and can be merged by hand. This is the signal for layer 3.
- **A reader that forgets to resolve merged entities** shows duplicates again. Resolution lives in the store, and each reader gets a test.
- **Vague references** ("that thing from yesterday") stay unresolved when the transcript gives no clue.

## 10. How we will know it works
Before building, count near-duplicate entities after ingesting several real sessions. After, count again, and track the share of proposals confirmed. Today the database holds one ingested session, so there is no baseline yet.

## 11. Left to the builder
- How words are matched when choosing entities to offer.
- Where resolve-to-survivor sits so no reader can bypass it.
- Viewer presentation of a proposal.
