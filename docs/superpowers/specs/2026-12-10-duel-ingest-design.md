# ACKI Knowledge Graph: Duel Ingestion Design

**Date:** 2026-12-10
**Status:** Draft for approval
**Parent design:** `docs/superpowers/specs/2026-11-10-knowledge-graph-design.md` (this is the "`/duel` session ingestion" follow-up it lists as a non-goal). The parent's trust and HITL rules (§7) are binding here.
**Other side:** `acki-collab-mcp`, whose local session record is defined in its private-relay spec §4.3 and `contract/events.v1.json`.

Notation: **[Decided]** = the user decided it. **[Call]** = my call, open to correction.

---

## 1. Intent and why

A `/duel` ends with a written resolution saved on each user's machine, and nothing reads it. The conclusion two agents worked out is lost to every later session, which is the opposite of the concept document's thesis.

This feature makes `acki ingest` read those saved duels, so that a later session asking "why did we choose Redis?" finds the conclusion, the options argued against, the objections and the source messages.

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. An agreed duel produces a Decision, linked to the alternatives, evidence and components discussed, each traceable to a quoted message.
- G2. Every other ending is recorded as an open question, never as a Decision. [Decided: all outcomes, labelled]
- G3. The conclusion is taken from the saved resolution without an LLM; the LLM only extracts the supporting material. [Decided: hybrid]
- G4. No code dependency between the two repos. The files and the event contract are the whole interface.

**Non-goals**
- `Proposal` and `Challenge` node types, or review-round states. Unadopted proposals become `Alternative`, objections become `Observation`. [Decided]
- Schema migration of any kind.
- Ingesting a duel while it is still running.
- Publishing or sharing duel records.
- Removing overlap between a duel and the ordinary transcript of the forked session (see §9).

**Anti-goals**
- An unagreed position stored as a Decision.
- Agent agreement presented as human approval or validation.
- A secret from either participant reaching the database or the LLM unmasked.

## 3. Approaches considered

| Option | Verdict |
|---|---|
| A. Hybrid: map the resolution directly, LLM extracts the rest | **Chosen** [Decided] |
| B. Direct field mapping only | Rejected: misses everything said only in message text |
| C. Treat the duel as an ordinary transcript | Rejected: the model can miss or reword the actual conclusion |

## 4. Flow

```
 ~/.collab/sessions/<room_id>/events.ndjson      (written by the collab gateway)
        │  acki ingest
        ▼
 duel reader: validate events, resolve project, require a finished room
        ▼
 scan + mask  (same scanner, whole messages, before anything else)
        ▼
 ┌─ conclusion mapper (no LLM): Decision or open-question Task, plus Session node
 └─ extractor (claude -p): Alternative / Observation / Evidence / Entity / Artifact
        ▼
 quote validator → one write transaction → existing review queue, viewer, MCP tools
```

New module `acki_kg/duel.py` (reader and mapper). The write phase in `pipeline.py` is shared, not copied. [Call]

## 5. Behaviour

### 5.1 Finding duels
- Directory: `~/.collab/sessions/`, override `ACKI_DUEL_SESSIONS_DIR`. A missing directory is not an error.
- `acki ingest` with no arguments processes the session queue and then every finished duel not yet ingested. `acki ingest --duel <room_id>` does one. Nothing runs unprompted. [Call]
- A duel is **finished** if it has a `room.closed` event or the gateway's `lost` marker file. Others are skipped, since they may still be running.
- Ingested duels are remembered in `ingest_cursor` under `duel:<room_id>`; running again creates nothing and makes no LLM call.
- `acki status` shows the number of duels waiting.

### 5.2 Which project
Events carry no project today. **Change in `acki-collab-mcp`:** the gateway adds `workspace` (its working directory) to the payload of `room.opened` and `room.joined`. The v1 contract already allows extra payload keys, so the schema version is unchanged.

- The reader resolves the project from the `workspace` recorded by this machine's participant, using `resolve_project`.
- A duel with no `workspace` (recorded before this change) is skipped with a message. `acki ingest --duel <room_id>` assigns it to the project of the current directory. [Call]
- The builder must verify that Claude Code starts the gateway in the project directory. If it does not, the gateway needs another source for it, such as an environment variable.

### 5.3 The conclusion (no LLM)

| How the duel ended | Record | Title |
|---|---|---|
| `agreed`, `peer_acknowledged` true, no dissent | `Decision` | first line of the resolution text, at most 120 characters |
| `concluded` (peer never acknowledged) | `Task` | `Open question: <topic>` |
| `disagreed`, `needs_human`, `abandoned`, or any dissent | `Task` | `Open question: <topic>` |
| Room lost, no resolution | `Task` | `Open question: <topic>` |

- Body: resolution text, basis, outcome, who concluded, both participant labels, any dissent.
- Status is always `unverified`, so it lands in the human review queue.
- Provenance: `session_id = duel:<room_id>`, `turn_uuid` = the event id, quote = the masked resolution text (or the topic if there is none). The minimum quote length does not apply, because the text is copied, not extracted.
- One `Session` node per duel, titled `duel:<room_id>`, with `MADE_IN` edges to it.
- If the resolution is `undecryptable`, the duel is skipped and reported.

### 5.4 Supporting material (LLM)
- The brief and each message become one turn, identified by its event id, prefixed with the speaker label and message kind.
- The structured fields (`claims`, `asks`, `evidence_refs`) are appended to their message's text, so they can be quoted. [Call]
- A duel-specific prompt gives the extractor the conclusion as a fixed record it may link to (`local_id: "conclusion"`), and asks for: `Alternative` (proposals not adopted), `Observation` (objections and findings), `Evidence`, `Entity`, `Artifact`, and the edges between them.
- `Decision` records returned by the LLM are dropped. Only §5.3 creates one.
- Every record needs a quote that validates against its message, as today.
- If extraction fails, nothing from that duel is written and it stays pending.
- An agreed Decision goes through the existing supersession pass, which only proposes links.

## 6. Trust and safety
- Duel messages are untrusted data, partly written by another person's agent. They get the same delimiter neutralising and scan-then-mask order as transcripts. Flagged records go to the human queue.
- Duel records are **never auto-approved**, whatever the threshold. Two agents agreeing is not a review. The `duel:` session prefix identifies them. [Call]
- No message in a duel counts as "confirmed in session", since no turn in it is from the user.
- `room_id` is validated before it is used in a path, and the reader does not follow links out of the sessions directory. Oversized files and malformed lines are rejected and reported, without stopping other duels.
- The terminal review's `o` (show original) points to the duel's `transcript.md`.

## 7. Edge cases
- Both participants on one machine sharing a sessions directory: one record, ingested once.
- Each participant on their own machine: each builds the same records in their own database.
- A room closed by the peer that this side never polled has no `room.closed` event, so it counts as unfinished. `acki ingest --duel <room_id>` ingests it as an open question.
- An agreed Decision whose title matches an existing one merges evidence into it and re-queues it, as today.

## 8. Acceptance criteria
1. An agreed duel yields one `unverified` Decision whose quote is the resolution text, linked to a Session node.
2. Each of the other endings yields an open-question Task and no Decision, including when the fake LLM returns a Decision.
3. A fresh session finds the Decision by keyword through `search_knowledge` and reaches an Alternative from it through `get_related_records`.
4. A planted fake API key in a message appears nowhere in the database or in any prompt.
5. A second `acki ingest` creates nothing and makes no LLM call.
6. With auto-approval enabled and the threshold at 0, duel records stay `unverified`.
7. A duel without `workspace` is skipped, and `--duel` assigns it to the current project.
8. A real record produced by the gateway ingests successfully (fixture copied into this repo's tests).
9. The existing tests in both repos pass.

## 9. Risks
- **Overlap with the fork's own transcript.** The forked session is also an ordinary Claude Code session and may be queued by the hook, yielding near-duplicate records from the same discussion. Title matching merges some. Measure on real use before building anything.
- **Thin conclusions.** A resolution such as "use redis" makes a poor title and body. The `duel` skill could ask agents to write a self-contained sentence. [Call: one-line addition to the skill]
- **Contract drift.** The two repos share only files. The fixture test (criterion 8) is the guard.

## 10. Work by repo
- `acki-knowledge-graph`: `duel.py`, shared write phase in `pipeline.py`, duel prompt, `ingest` and `status` in the CLI, auto-approval exclusion, review `o` message, README.
- `acki-collab-mcp`: `workspace` in two event payloads, contract description, one line in the skill.

## 11. Left to the builder
- How to share the write phase between the two ingest paths.
- How the reader tells which participant is "this machine" when both join and open events are present in a shared directory.
- Size limits for a duel record.
