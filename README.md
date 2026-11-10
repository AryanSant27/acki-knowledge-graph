# acki-knowledge-graph

`acki_kg` builds a local SQLite knowledge graph (decisions, facts, constraints and their relations) from your Claude Code session transcripts, and serves it back to Claude Code over a read-only MCP server.

## Install

```
pip install -e .
acki setup
```

`acki setup` creates the database directory and schema, checks that the `claude` CLI and SQLite FTS5 are available, and prints plugin instructions. It is safe to run repeatedly.

## Install the Claude Code plugin

The `plugin/` folder is a Claude Code plugin named `acki-kg`: a `SessionEnd` hook (`acki enqueue`) and a stdio MCP server (`acki-mcp`). Try it with `claude --plugin-dir <path-to-repo>/plugin`, or install it from a marketplace/directory you control. Both `acki` and `acki-mcp` must be on PATH (they are console scripts installed by `pip install`). To register only the MCP server: `claude mcp add acki-kg -- acki-mcp`.

Plugin format sources: structure copied from working plugins in the local Claude Code plugin cache and marketplace (`hooks.json` with `hooks.<Event>[].hooks[] {type: "command", command, timeout}`, `.mcp.json` with `mcpServers`). `SessionEnd` itself was not present in any local example, so it follows the same schema as the other events; this has not been exercised in a live Claude Code session.

## How ingestion works

- The hook only **enqueues**: it reads the hook JSON from stdin, records the session, never calls an LLM and prints nothing.
- Nothing runs unprompted. Only an explicit `acki ingest` drains the queue (`acki ingest <session_id>` for one session, `acki ingest --all` to also backfill never-seen transcripts). Extraction uses `claude -p`; those runs set `ACKI_INTERNAL=1` so the hook ignores them.
- `acki status` shows the queue, last run, record counts and review backlog.

## Review

`acki review` is a terminal queue for the current project: approve, reject or inspect candidate records. Records start unreviewed. Auto-approval is off by default; with `ACKI_REVIEW_ENABLED=1`, `acki ingest` runs a review pass that auto-approves only records meeting the confidence threshold.

## Settings (environment variables)

| Variable | Meaning | Default |
| --- | --- | --- |
| `ACKI_DB_PATH` | SQLite database file | `~/.acki/acki.db` |
| `ACKI_REVIEW_ENABLED` | run the auto-approve pass after ingest | `false` |
| `ACKI_AUTO_APPROVE_THRESHOLD` | confidence needed to auto-approve | `0.85` |
| `ACKI_EXTRACTOR_MODEL` | model passed to `claude -p` | `haiku` |
| `ACKI_REVIEW_MAX_PER_PASS` | max records auto-reviewed per pass | `50` |
| `ACKI_CLAUDE_PROJECTS_DIR` | where Claude Code keeps transcripts | `~/.claude/projects` |

## Privacy

Everything is stored locally. Transcript text leaves your machine only through `claude -p` (Anthropic), after secrets are masked. Core has no publish path: nothing is published anywhere.

## Human-gate rules

Auto-approval is opt-in and threshold-gated, review is an explicit terminal action, and the MCP server is read-only.
