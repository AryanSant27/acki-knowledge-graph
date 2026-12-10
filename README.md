# acki-knowledge-graph

`acki_kg` builds a local SQLite knowledge graph (decisions, facts, constraints and their relations) from your Claude Code session transcripts, and serves it back to Claude Code over a read-only MCP server.

## Install

```
pip install -e .
acki setup
```

`acki setup` creates the database directory and schema, checks that the `claude` CLI and SQLite FTS5 are available, and prints plugin instructions. It is safe to run repeatedly.

## Install the Claude Code plugin

The `plugin/` folder is a Claude Code plugin named `acki-kg`: a `SessionEnd` hook (`acki enqueue`) and a stdio MCP server (`acki-mcp`). The supported way to load it is `claude --plugin-dir <path-to-repo>/plugin` (the flag loads the plugin for that session, so pass it each time you start Claude Code). Both `acki` and `acki-mcp` must be on PATH (they are console scripts installed by `pip install`). Only if the plugin's own `.mcp.json` server does not load, register it directly: `claude mcp add acki-kg -- acki-mcp`.

The hook format was checked against the official Claude Code docs and `claude plugin validate plugin` passes, but this project's tests have not exercised the hook in a live Claude Code session.

Claude Code gives plugin `SessionEnd` hooks a 1.5 s budget, and a plugin cannot raise it, so `hooks.json` sets no `timeout`. `acki enqueue` took about 0.4 s warm on the development machine. Any session the hook misses can be recovered with `acki ingest --all`.

## How ingestion works

- The hook only **enqueues**: it reads the hook JSON from stdin, records the session, never calls an LLM and prints nothing.
- Nothing runs unprompted. Only an explicit `acki ingest` drains the queue (`acki ingest <session_id>` for one session, `acki ingest --all` to also backfill never-seen transcripts). Extraction uses `claude -p`; those runs set `ACKI_INTERNAL=1` so the hook ignores them.
- `acki status` shows the queue, last run, record counts and review backlog.
- Decisions are ordered by when they were said, not when they were ingested.

## Duels

`acki ingest` also reads finished `/duel` sessions recorded by `acki-collab-mcp` under
`~/.collab/sessions`. A debate both agents agreed on becomes a Decision; any other ending becomes an
"Open question" task. All of it waits for your review and is never auto-approved. A duel recorded
without a project folder is skipped until you run `acki ingest --duel <room_id>` from the project it
belongs to.

## Entities with several names

When a conversation calls a known component by a new name, ingest proposes that they are the same.
`acki review` (or the viewer) asks you; once you agree, either name finds the same record. You can
also do it by hand, and undo it, because a merge moves and deletes nothing:

```
acki entities list
acki entities merge <id> <id>
acki entities unmerge <id>
```

## Review

`acki review` walks the human review queue for the current project: records that are still `unverified`, plus records flagged by the secret scanner (`needs_human`), that you have not decided since they last needed attention. Session bookkeeping records are left out unless flagged. Each record is shown with masked text only. Actions:

- `a` approve: sets `supported`. Refused on a record you already marked `validated` (press `r` or `s` instead), so a validation is never downgraded.
- `r` reject: sets `rejected`, which hides the record from default search.
- `e` edit: change the title and/or body (blank keeps the current text). An edit whose new text is still flagged is refused. An edit is not a decision: the record stays on screen and in the queue until you approve, reject or validate it.
- `v` validate: sets `validated`, the highest status, which only a human can set.
- `o` original: shows the original, unmasked turn from the transcript if the file still exists. It is never stored; the view is logged.
- `s` skip: leaves the record undecided and in the queue.
- `q` quit: stops the review; the current record stays in the queue.

Records start unreviewed. Auto-approval is off by default; with `ACKI_REVIEW_ENABLED=1`, `acki ingest` runs a review pass that auto-approves only records meeting the confidence threshold. If the reviewer cannot be reached, the record is left unscored and retried on a later pass.

## Viewer

`acki view` opens a local web page that draws the graph of the current project. Pending records and
relationships are dashed; decided ones are solid; scanner-flagged records carry a marker. Click a
record or a relationship to read its masked source quotes, then approve, reject, edit or validate it,
or confirm a proposed supersession (which marks the older decision `superseded`). One-click
highlights show the why chain of a decision, its supersession history, and every decision affecting a
component. The page uses exactly the same rules as `acki review`.

```
acki view [--port N] [--no-open] [--idle-timeout MINUTES]
```

It prints a URL with a one-time token and opens it in your browser. The server listens on
`127.0.0.1` only, stops after 60 idle minutes (`--idle-timeout 0` disables that), and refuses any
request that does not carry the token cookie, the right `Host`, and (for actions) the page's
anti-forgery header. It makes no requests to other hosts: the graph library is vendored in the
package. Stored text is shown as plain text, never as HTML.

Browsers do not scope cookies by port, so the viewer names its cookie after its port (two viewers can
run side by side), but the browser will still send that cookie to any other web server you run on
`127.0.0.1` while the viewer is open. Stop the viewer when you are done with it (Ctrl+C, or it stops
itself when idle).

What it does not do: create records by hand, show the original unmasked transcript (use `acki review`
and press `o`), or publish anything. The browser page is checked by hand with
[docs/viewer-smoke-checklist.md](docs/viewer-smoke-checklist.md).

## Evaluation and calibration

Human labels (`correct`, `wrong`, `noise`) are the source of truth for extraction quality. All three commands use stored, masked text only and make no LLM calls.

- `acki eval sample [--n 25]` prints a deterministic sample of unlabeled, scored records (half near the auto-approve threshold, the rest spread across the score range). It labels nothing.
- `acki eval label [--n 25]` walks the sample, plus up to 5 randomly chosen auto-approved records due for a spot-check (the weekly audit), and records your label per record: `c` correct, `w` wrong, `n` noise, `s` skip, `q` quit. Each label remembers whether it came from the near-threshold sample or from the random audit.
- `acki eval report` prints precision over all labels (biased toward the near-threshold sample), the auto-approved precision and wrong rate computed from audit labels only (the unbiased numbers; the pooled sample+audit numbers are shown separately), and a suggested threshold (the lowest score at which at least 5 labeled records, from all labels, are at least 90% correct and under 3% wrong). Tightening uses audit labels only, on records scoring at or above the current threshold: when at least 5 such labels are new since the last tightening and more than 3% are wrong, it raises the stored `auto_approve_threshold` override by 0.05 (capped at 1.0). Re-running the report without new audit labels changes nothing, and the threshold is never lowered.

`acki status` shows "N auto-approved records due for spot-check" when there are auto-approved records you have not labeled yet.

## Settings (environment variables)

| Variable | Meaning | Default |
| --- | --- | --- |
| `ACKI_DB_PATH` | SQLite database file | `~/.acki/acki.db` |
| `ACKI_REVIEW_ENABLED` | run the auto-approve pass after ingest | `false` |
| `ACKI_AUTO_APPROVE_THRESHOLD` | confidence needed to auto-approve | `0.85` |
| `ACKI_EXTRACTOR_MODEL` | model passed to `claude -p` | `haiku` |
| `ACKI_REVIEW_MAX_PER_PASS` | max records auto-reviewed per pass | `50` |
| `ACKI_CLAUDE_PROJECTS_DIR` | where Claude Code keeps transcripts | `~/.claude/projects` |
| `ACKI_DUEL_SESSIONS_DIR` | where the collab gateway records duels | `~/.collab/sessions` |

## Privacy

Everything is stored locally. Transcript text leaves your machine only through `claude -p` (Anthropic), after secrets are masked. Core has no publish path: nothing is published anywhere.

The secret scanner is best-effort pattern matching, not a guarantee. It can miss unlabeled random tokens, passwords stated in prose, and paths containing spaces; whatever it misses is sent to `claude -p` and stored in the local database unmasked. The backstop is that nothing is published anywhere without human sign-off, and records with flagged content always go to the human review queue. "Absolute local paths" are flagged only in home-directory forms: `C:\Users\<name>` (either slash style), `/home/<name>` and `/Users/<name>` (including the git-bash `/c/Users/...` and WSL `/mnt/c/Users/...` spellings).

## Human-gate rules

Auto-approval is opt-in and threshold-gated, review is an explicit terminal action, and the MCP server is read-only.
