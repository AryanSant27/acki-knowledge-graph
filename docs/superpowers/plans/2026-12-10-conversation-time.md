# Conversation Time (Ordering Fix) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Decisions are ordered by when they were said, not when they were ingested, so supersession always points from the later decision to the earlier one.

**Architecture:** Each provenance row gains `said_at`, taken from the transcript turn or duel event. A record's time is its earliest `said_at`, falling back to `created_at`. Supersession direction and decision history use it.

**Tech Stack:** Python >=3.12, SQLite, pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-10-knowledge-history-design.md` §4.1 only.

**The bug, reproduced 2026-12-10:** ingesting a conversation from 18 Nov and then one from 3 Nov proposes `'Use Redis' SUPERSEDES 'Switch to write-through caching'`, and history lists the newer one first.

## Global Constraints

- Branch `fix/conversation-time`, from `docs/entity-resolution-design` (which contains `feat/duel-ingest`).
- Tests: `PYTHONPATH=src python -m pytest -q`. `test_relationship_approve_reject_skip_quit` is already flaky on `main`; rerun it alone if it fails.
- Schema change is additive: one nullable column. No data is deleted.
- Timestamps are stored as UTC, `datetime.isoformat(timespec="microseconds")`, the format `created_at` already uses, so they compare as strings.
- An unparseable or missing timestamp is stored as NULL, never guessed.
- When either side's conversation time is unknown, supersession keeps today's behaviour (the newly ingested decision is the newer one).
- Filling old rows makes no LLM calls.

## Review Focus

1. Mixed timestamp formats (`Z`, `+00:00`, `+05:30`, no zone, junk) order correctly or become NULL (Task 1).
2. A version 5 database upgrades once, keeps every row, and survives two processes opening it (Task 1).
3. Reversed ingest gives the same direction as in-order ingest (Task 3).

---

### Task 1: Store `said_at`

**Files:**
- Modify: `src/acki_kg/types.py`, `src/acki_kg/schema.sql`, `src/acki_kg/store.py`
- Test: `tests/test_conversation_time.py` (new); change the schema-version assertions from `5` to `6` in `tests/test_store.py` and `tests/test_store_viewer.py`

**Interfaces:**
- Produces:
  - `types.to_utc(ts: str | None) -> str | None`
  - `Provenance(session_id, turn_uuid, quote, extractor_run_id=None, said_at=None)`
  - `Store.record_time(record_id: str) -> tuple[str, bool]`: (time, is_conversation_time)

- [ ] **Step 1: Failing tests** — `tests/test_conversation_time.py`:

```python
import sqlite3

import pytest

from acki_kg.store import Store
from acki_kg.types import Provenance, to_utc


@pytest.mark.parametrize("raw, expected", [
    ("2026-11-03T10:00:00Z", "2026-11-03T10:00:00.000000+00:00"),
    ("2026-11-03T15:30:00+05:30", "2026-11-03T10:00:00.000000+00:00"),
    ("2026-11-03T10:00:00", "2026-11-03T10:00:00.000000+00:00"),
    ("yesterday", None), ("", None), (None, None),
])
def test_to_utc(raw, expected):
    assert to_utc(raw) == expected


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "kg.db") as s:
        yield s


def prov(said_at, turn="t1"):
    return Provenance("s1", turn, "we chose redis for caching", None, said_at)


def test_record_time_is_the_earliest_source(store):
    nid = store.add_node("p", "Decision", "Redis", "b", provenance=[prov("2026-11-10T00:00:00.000000+00:00")])
    store.add_provenance(nid, [prov("2026-11-03T00:00:00.000000+00:00", "t2")])
    assert store.record_time(nid) == ("2026-11-03T00:00:00.000000+00:00", True)
    assert store.provenance_for(nid)[0].said_at == "2026-11-10T00:00:00.000000+00:00"


def test_record_without_time_falls_back_to_created_at(store):
    nid = store.add_node("p", "Decision", "Redis", "b", provenance=[prov(None)])
    assert store.record_time(nid) == (store.get_node(nid).created_at, False)


def test_version_5_database_upgrades_and_keeps_rows(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as s:
        nid = s.add_node("p", "Decision", "Redis", "b", provenance=[prov(None)])
    raw = sqlite3.connect(path)
    raw.executescript("ALTER TABLE provenance DROP COLUMN said_at; UPDATE schema_version SET version = 5;")
    raw.close()
    for _ in range(2):
        with Store(path) as s:
            assert s.provenance_for(nid)[0].said_at is None
            assert s._conn.execute("SELECT version FROM schema_version").fetchall() == [(6,)]
```

- [ ] **Step 2: Run** `PYTHONPATH=src python -m pytest -q tests/test_conversation_time.py`. Expected: FAIL, `cannot import name 'to_utc'`.

- [ ] **Step 3: Implement.** `types.py`:

```python
from datetime import datetime, timezone


def to_utc(ts: str | None) -> str | None:
    """An ISO timestamp as UTC in the store's format, or None. A missing zone means UTC."""
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(ts)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return None
```

Add `said_at: str | None = None` as the last field of `Provenance`.

`schema.sql`: add `said_at TEXT` as the last column of `CREATE TABLE IF NOT EXISTS provenance`, and update the header comment to version 6.

`store.py`: set `SCHEMA_VERSION = 6`. In `_ensure_schema`, after the `labels.source` block and following the same locking pattern:

```python
        has_prov = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provenance'"
        ).fetchone()
        if has_prov and not self._provenance_has_said_at():
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._provenance_has_said_at():
                    self._conn.execute("ALTER TABLE provenance ADD COLUMN said_at TEXT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
```

```python
    def _provenance_has_said_at(self) -> bool:
        return "said_at" in {r[1] for r in self._conn.execute("PRAGMA table_info(provenance)")}
```

Update the two queries:

```python
    def _insert_provenance(self, record_id: str, provenance: list[Provenance]) -> None:
        self._conn.executemany(
            "INSERT INTO provenance(record_id, session_id, turn_uuid, quote, extractor_run_id, said_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(record_id, p.session_id, p.turn_uuid, p.quote, p.extractor_run_id, p.said_at) for p in provenance],
        )
```

In `provenance_for`, select `session_id, turn_uuid, quote, extractor_run_id, said_at`. Add:

```python
    def record_time(self, record_id: str) -> tuple[str, bool]:
        """(when the record was first said, True), or (when it was ingested, False) if unknown."""
        said = self._conn.execute(
            "SELECT MIN(said_at) FROM provenance WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        if said:
            return said, True
        node = self.get_node(record_id)
        return (node.created_at if node else ""), False
```

- [ ] **Step 4: Run** the whole suite. Expected: pass.
- [ ] **Step 5: Commit** — `feat: provenance records when something was said`

---

### Task 2: Fill `said_at` at ingest

**Files:**
- Modify: `src/acki_kg/pipeline.py`, `src/acki_kg/duel.py`
- Test: `tests/test_conversation_time.py`

**Interfaces:**
- Consumes: `to_utc`, `Provenance.said_at`.
- Produces: `DuelMessage.said_at: str | None = None`, `Duel.opened_at: str | None`, `Duel.closed_at: str | None`.

- [ ] **Step 1: Failing tests** (append)

```python
from acki_kg.config import Settings
from acki_kg.duel import ingest_duel, read_duel
from acki_kg.pipeline import ingest_session
from acki_kg.project import Project
from duel_helpers import write_duel
from test_pipeline import GOOD, FakeLlm, base_lines, write_transcript


def all_times(store):
    return [r[0] for r in store._conn.execute("SELECT said_at FROM provenance")]


def test_session_ingest_records_turn_time(tmp_path, store):
    path = write_transcript(tmp_path / "sess-0001.jsonl", base_lines())
    ingest_session(store, FakeLlm([GOOD]), Settings(db_path=tmp_path / "kg.db"),
                   transcript_path=path, project=Project("p", tmp_path, "t"))
    assert all_times(store) and set(all_times(store)) == {"2026-11-10T10:00:00.000000+00:00"}


def test_duel_ingest_records_event_time(tmp_path, store):
    duel = read_duel(write_duel(tmp_path / "d"))
    ingest_duel(store, FakeLlm(), Settings(db_path=tmp_path / "kg.db"),
                duel=duel, project=Project("p", tmp_path, "t"))
    assert all_times(store) and set(all_times(store)) == {"2026-12-01T10:00:00.000000+00:00"}
```

- [ ] **Step 2: Run** — expected FAIL (all NULL).

- [ ] **Step 3: Implement.** `pipeline._extract`, before the chunk loop:

```python
    said = {t.uuid: to_utc(t.timestamp) for t in masked_turns}
```

and pass `said.get(r.turn_uuid)` / `said.get(e.turn_uuid)` as the fifth argument of the two `Provenance(...)` calls. In `_session_seed`:

```python
    return Provenance(session_id, first.uuid or session_id, text[:SESSION_QUOTE_CHARS], run_id,
                      to_utc(first.timestamp)), flagged
```

`duel.py`: add `said_at: str | None = None` to `DuelMessage`, and `opened_at: str | None = None`, `closed_at: str | None = None` at the end of `Duel`. In `read_duel`, take `at = to_utc(str(ev.get("occurred_at") or ""))` per event, store it on the message, and keep it for `room.opened` and `room.closed`. In `_turns`, set `timestamp` to the brief's `duel.opened_at or ""` and each message's `m.said_at or ""`. In `ingest_duel`:

```python
    conclusion_at = duel.closed_at if c.event_id == duel.closed_event_id else duel.opened_at
```

and use it in the conclusion's `Provenance`; use `duel.opened_at` in the Session node's.

- [ ] **Step 4: Run** the whole suite — pass.
- [ ] **Step 5: Commit** — `feat: ingest records conversation time`

---

### Task 3: Order by conversation time

**Files:**
- Modify: `src/acki_kg/supersession.py`, `src/acki_kg/retrieval.py`
- Test: `tests/test_conversation_time.py`

- [ ] **Step 1: Failing tests** (append)

```python
import json

from acki_kg.retrieval import Retrieval

NOV_3, NOV_18 = "2026-11-03T10:00:00Z", "2026-11-18T10:00:00Z"


def decide(store, tmp_path, sid, when, title):
    text = f"We decided: {title} for the caching layer."
    path = tmp_path / f"{sid}.jsonl"
    path.write_text(json.dumps({
        "type": "assistant", "uuid": f"{sid}-a", "sessionId": sid, "cwd": str(tmp_path), "timestamp": when,
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}) + "\n", encoding="utf-8")

    class Llm:
        def complete(self, prompt, *, system, model):
            if "supersede" in system:
                return '{"supersedes": true, "reason": "same cache"}'
            base = {"quote": text, "turn_uuid": f"{sid}-a"}
            return json.dumps({"records": [
                {"local_id": "d", "type": "Decision", "title": title, "body": title, "confidence": 0.9, **base},
                {"local_id": "e", "type": "Entity", "title": "caching layer", "body": "c", "confidence": 0.9, **base},
            ], "edges": [{"src_local_id": "d", "type": "AFFECTS", "dst_local_id": "e", **base}]})

    ingest_session(store, Llm(), Settings(db_path=tmp_path / "kg.db"), transcript_path=path,
                   project=Project("p", tmp_path, "t"))


@pytest.mark.parametrize("order", [("old", "new"), ("new", "old")])
def test_supersession_points_from_later_to_earlier_in_any_ingest_order(tmp_path, store, order):
    talks = {"old": (NOV_3, "Use Redis"), "new": (NOV_18, "Switch to write-through caching")}
    for sid in order:
        decide(store, tmp_path, sid, *talks[sid])
    ids = {n.title: n.id for n in store.list_nodes("p") if n.type == "Decision"}
    newer, older = ids["Switch to write-through caching"], ids["Use Redis"]
    assert store.find_edge("p", newer, "SUPERSEDES", older)
    assert not store.find_edge("p", older, "SUPERSEDES", newer)
    history = [v.title for v in Retrieval(store).get_decision_history("p", newer)]
    assert history == ["Use Redis", "Switch to write-through caching"]
```

- [ ] **Step 2: Run** — expected: the `("new", "old")` case FAILS, the other passes.

- [ ] **Step 3: Implement.** In `find_supersession_candidates`, replace everything from `judged += 1` to the end of the loop with:

```python
        judged += 1
        newer, older = new, old
        new_at, new_known = store.record_time(new.id)
        old_at, old_known = store.record_time(old.id)
        if new_known and old_known and old_at > new_at:
            newer, older = old, new  # ingested out of order: what was said later is the newer one
        newer_prov = store.provenance_for(newer.id)
        prompt = render_prompt(newer, [p.quote for p in newer_prov], older,
                               [p.quote for p in store.provenance_for(older.id)])
        if _judge(client, prompt, settings.extractor_model):
            created.append(store.add_edge(
                project_id, newer.id, "SUPERSEDES", older.id, provenance=newer_prov,
                status="unverified", actor="system",
            ))
```

Remove the now-unused `new_prov` line.

In `get_decision_history`, replace the sort:

```python
        # conversation time (ingest time if unknown); chain depth breaks ties (superseder after superseded)
        ordered = sorted(found.values(), key=lambda n: (self._store.record_time(n.id)[0], depths[n.id], n.id))
```

- [ ] **Step 4: Run** the whole suite — pass.
- [ ] **Step 5: Commit** — `fix: supersession and history follow conversation time, not ingest time`

---

### Task 4: Oldest first, and fill existing rows

**Files:**
- Modify: `src/acki_kg/cli.py`, `src/acki_kg/store.py`
- Test: `tests/test_conversation_time.py`

**Interfaces:**
- Produces: `Store.turns_without_time() -> list[tuple[str, str]]` (session_id, turn_uuid); `Store.set_said_at(session_id: str, turn_uuid: str, said_at: str) -> int`.

- [ ] **Step 1: Failing tests** (append)

```python
from acki_kg import cli
from test_cli import env, open_store, write_session  # noqa: F401 - env is a fixture


def test_ingest_fills_missing_times_without_an_llm(env, monkeypatch):
    write_session(env.projects / "x", "s1", env.work)
    with open_store(env) as s:
        s.add_node(env.pid, "Decision", "Redis", "b",
                   provenance=[Provenance("s1", "s1-a1", "we chose redis for caching")])
    monkeypatch.setattr(cli, "make_client", lambda s: pytest.fail("no LLM needed"))
    assert cli.main(["ingest"]) == 0
    with open_store(env) as s:
        assert s.turns_without_time() == []


def test_queued_sessions_run_oldest_first(env, monkeypatch, capsys):
    for sid, when in (("aaa", "2026-11-18T10:00:00Z"), ("bbb", "2026-11-03T10:00:00Z")):
        path = write_session(env.projects / "x", sid, env.work)
        path.write_text(path.read_text(encoding="utf-8").replace("2026-11-10T10:00:00Z", when), encoding="utf-8")

    class Empty:
        def complete(self, prompt, *, system, model):
            return '{"records": [], "edges": []}'

    monkeypatch.setattr(cli, "make_client", lambda s: Empty())
    assert cli.main(["ingest", "--all"]) == 0
    out = capsys.readouterr().out
    assert out.index("bbb: ok") < out.index("aaa: ok")
```

- [ ] **Step 2: Run** — expected FAIL.

- [ ] **Step 3: Implement.** `store.py`:

```python
    def turns_without_time(self) -> list[tuple[str, str]]:
        return [(r[0], r[1]) for r in self._conn.execute(
            "SELECT DISTINCT session_id, turn_uuid FROM provenance WHERE said_at IS NULL")]

    def set_said_at(self, session_id: str, turn_uuid: str, said_at: str) -> int:
        """Fill an unknown conversation time. Never overwrites one."""
        with self.transaction():
            return self._conn.execute(
                "UPDATE provenance SET said_at = ? WHERE session_id = ? AND turn_uuid = ? AND said_at IS NULL",
                (said_at, session_id, turn_uuid),
            ).rowcount
```

`cli.py`:

```python
def _fill_conversation_times(store: Store, settings: Settings) -> int:
    """Date rows ingested before times were recorded, from transcripts and duels that still exist."""
    from .duel import DuelError, read_duel
    from .reader import read_transcript
    from .reviewloop import find_transcript

    wanted: dict[str, set[str]] = {}
    for sid, turn in store.turns_without_time():
        wanted.setdefault(sid, set()).add(turn)
    filled = 0
    for sid, turns in wanted.items():
        times: dict[str, str | None] = {}
        try:
            if is_duel_session(sid):
                duel = read_duel(Path(settings.duel_sessions_dir) / sid.removeprefix(DUEL_SESSION_PREFIX))
                times = {m.event_id: m.said_at for m in duel.messages}
                times[duel.topic_event_id] = duel.opened_at
                if duel.closed_event_id:
                    times[duel.closed_event_id] = duel.closed_at
            else:
                path = find_transcript(store, sid, Path(settings.claude_projects_dir))
                if path is not None:
                    times = {t.uuid: to_utc(t.timestamp) for t in read_transcript(path).turns}
        except (OSError, DuelError) as exc:
            log.warning("could not date records of %s (%s)", sid, type(exc).__name__)
            continue
        for turn in turns:
            if times.get(turn):
                filled += store.set_said_at(sid, turn, times[turn])
    return filled


def _started_at(store: Store, session_id: str) -> str:
    """First timestamp of a queued session; sessions without one sort last."""
    from .reader import read_session_meta

    q = store.queued_session(session_id)
    try:
        return to_utc(read_session_meta(Path(q.transcript_path)).first_ts) or "9999"
    except OSError:
        return "9999"
```

In `_cmd_ingest`: call `_fill_conversation_times(store, settings)` first inside the `with` block; after `ids = [q.session_id for q in store.pending_sessions()]` add `ids.sort(key=lambda s: _started_at(store, s))`. In `_waiting_duels`, before returning: `waiting.sort(key=lambda d: d.opened_at or "9999")`.

Import `to_utc` and `is_duel_session` from `.types`.

- [ ] **Step 4: Run** the whole suite — pass.
- [ ] **Step 5: Commit** — `fix: ingest oldest first and date existing records`

---

### Task 5: Show the date

**Files:**
- Modify: `src/acki_kg/mcp_server.py`, `src/acki_kg/viewer/api.py`, `src/acki_kg/viewer/static/app.js`, `src/acki_kg/reviewloop.py`, `README.md`
- Test: `tests/test_mcp_server.py`

- [ ] **Step 1:** In `tests/test_mcp_server.py`, update the exact provenance assertion to expect `"said_at": None`. Run it — FAIL.
- [ ] **Step 2:** Add `"said_at": p.said_at` to the provenance dict in `mcp_server._record` and in `viewer/api.py`'s quote list. In `app.js` `quotes()`, change the meta text to:

```javascript
el("div", { cls: "meta", text: (q.said_at ? q.said_at.slice(0, 10) : "date unknown") + ", session " + q.session_id + ", turn " + q.turn_uuid })
```

In `reviewloop._render` and `_render_edge`, append `, said {p.said_at[:10] if p.said_at else 'date unknown'}` inside the bracket after the turn id.

- [ ] **Step 3:** In `README.md`, under "How ingestion works", add: `Decisions are ordered by when they were said, not when they were ingested.`
- [ ] **Step 4: Run** the whole suite — pass. Open `acki view` and check a source quote shows a date.
- [ ] **Step 5: Commit** — `feat: show when each source was said`
