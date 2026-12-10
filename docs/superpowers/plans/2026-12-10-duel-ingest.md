# Duel Ingestion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `acki ingest` reads finished `/duel` records and adds them to the knowledge graph: agreed duels as Decisions, everything else as open questions, with supporting records extracted by the LLM.

**Architecture:** The collab gateway adds its working directory to two local events. In the knowledge graph, a new `duel.py` reads the event file, maps the resolution to one record without an LLM, and reuses the pipeline's mask → extract → validate → write path for the rest.

**Tech Stack:** Python >=3.12, SQLite, pydantic, pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-10-duel-ingest-design.md`. Trust rules: section 7 of `2026-11-10-knowledge-graph-design.md`.

## Global Constraints

- Two repos: `E:\Agent Collaboration\acki-knowledge-graph` (KG) and `E:\Agent Collaboration\acki-collab-mcp` (collab). Neither imports the other.
- No schema migration. No new node or edge types.
- A `Decision` is created only when `outcome == "agreed"`, `peer_acknowledged is True` and `dissent` is empty, and only from the resolution, never from LLM output.
- Every duel record is `unverified` and can never be auto-approved.
- Scan and mask before anything reaches the database or the LLM.
- Duel session id is `duel:<room_id>`. `room_id` must match `^[A-Za-z0-9_-]{1,64}$`.
- KG tests: `PYTHONPATH=src python -m pytest -q` (579 passing today). Collab tests: `.venv/Scripts/python -m pytest -q` (131 passing today).
- Tests must never read the real `~/.collab/sessions`.
- Branches: KG `feat/duel-ingest` (from `docs/duel-ingest-design`); collab `feat/duel-workspace` (from `feat/private-relay`).

## Review Focus

1. A resolution with `peer_acknowledged=false`, dissent, or an LLM that returns its own Decision must never yield a Decision (Tasks 3, 5).
2. A secret in the topic, a message, a structured field or the resolution reaches neither the database nor a prompt (Task 5).
3. Malformed, oversized or foreign files in the sessions directory fail one duel, not the run (Tasks 2, 7).
4. Running ingest twice, or after a failed extraction, never duplicates or half-writes (Tasks 5, 7).

---

### Task 1: Gateway records the workspace (collab repo)

**Files:**
- Modify: `src/collab_gateway/recorder.py`, `src/collab_gateway/server.py`, `src/collab_gateway/__main__.py`, `contract/events.v1.json` (description only), `skill/duel/SKILL.md`, `README.md`
- Test: `tests/gateway/test_recording.py`, `tests/test_skill_files.py`

**Interfaces:**
- Produces: `payload.workspace: str` on `room.opened` and `room.joined` events written for *this machine's own* open or join. Events about the peer never carry it.

- [ ] **Step 1: Write the failing test** (append to `tests/gateway/test_recording.py`)

```python
async def test_own_open_and_join_record_workspace_and_hub_never_sees_it(tmp_path):
    app = make_app(tmp_path)
    spy = SpyTransport(app)
    a = GatewayTools(HubClient("http://hub", transport=spy), GatewayState(str(tmp_path / "a.json")),
                     "alice", sessions_dir=str(tmp_path / "a-sessions"), workspace="/work/alice-secret-dir")
    b = GatewayTools(HubClient("http://hub", transport=spy), GatewayState(str(tmp_path / "b.json")),
                     "bob", sessions_dir=str(tmp_path / "b-sessions"), workspace="/work/bob")
    o = await a.open_room("cache?", "brief")
    await b.join_room(o["invite"])
    await b.send_message("hi", kind="statement")
    await a.wait_for_reply(timeout=1)

    def events(name):
        path = tmp_path / f"{name}-sessions" / o["room_id"] / "events.ndjson"
        return {e["type"]: e["payload"] for e in map(json.loads, path.read_text(encoding="utf-8").splitlines())}

    assert events("a")["room.opened"]["workspace"] == "/work/alice-secret-dir"
    assert "workspace" not in events("a")["room.joined"]  # that event is about the peer
    assert events("b")["room.joined"]["workspace"] == "/work/bob"
    assert "alice-secret-dir" not in str(spy.__dict__)
```

Before running, open `tests/gateway/test_tools.py` and check how `SpyTransport` stores captured requests; replace the last assertion with one over that attribute.

- [ ] **Step 2: Run it** — `.venv/Scripts/python -m pytest tests/gateway/test_recording.py -q`. Expected: FAIL, `unexpected keyword argument 'workspace'`.

- [ ] **Step 3: Implement**

`recorder.py`:

```python
    def record_opened(self, topic: str, brief: str, actor: str | None,
                      workspace: str | None = None) -> None:
        payload = {"topic": topic, "brief": brief}
        if workspace:
            payload["workspace"] = workspace
        self._append("room.opened", actor, payload, None)

    def record_joined(self, actor: str | None, workspace: str | None = None) -> None:
        self._append("room.joined", actor, {"workspace": workspace} if workspace else {}, None)
```

`server.py`:

```python
    def __init__(self, client: HubClient, state: GatewayState, label: str,
                 sessions_dir: str | None = None, workspace: str | None = None):
        self.client, self.state, self.label = client, state, label
        self.sessions_dir = sessions_dir  # None disables local recording
        self.workspace = workspace  # recorded locally only, never sent to the hub
```

In `open_room`: `rec.record_opened(topic, brief, self.label, self.workspace)`.
In `join_room`: `rec.record_opened(topic or "[undecryptable]", brief or "", None, self.workspace)` and `rec.record_joined(self.label, self.workspace)`.
Leave the `record_joined(label)` call in `wait_for_reply` unchanged.

`__main__.py`, add to the `GatewayTools(...)` call:

```python
                         workspace=os.environ.get("COLLAB_WORKSPACE") or os.getcwd()
```

- [ ] **Step 4: Skill, contract, README.** In `tests/test_skill_files.py` add `"self-contained sentence"` to the needle list. In `SKILL.md` rule 6, append: `Write the resolution as a self-contained sentence that names the choice ("Use Redis for the shared cache"), because it is saved as a record that is read without this conversation.` In `events.v1.json`, extend `description` with: `room.opened and room.joined payloads may carry 'workspace', the recording machine's project directory.` In `README.md`, add `COLLAB_WORKSPACE` to the gateway env list.

- [ ] **Step 5: Run** `.venv/Scripts/python -m pytest -q`. Expected: all pass.

- [ ] **Step 6: Commit** — `git commit -am "feat: record the local workspace in duel events"`

---

### Task 2: Duel reader (KG repo)

**Files:**
- Create: `src/acki_kg/duel.py`, `tests/test_duel_reader.py`, `tests/conftest.py`, `tests/duel_helpers.py`
- Modify: `src/acki_kg/config.py`

**Interfaces:**
- Produces:
  - `Settings.duel_sessions_dir: Path` (env `ACKI_DUEL_SESSIONS_DIR`)
  - `class DuelError(Exception)`
  - `DuelMessage(event_id: str, author: str, kind: str, text: str)`
  - `Duel(room_id, topic, topic_event_id, brief, messages: tuple[DuelMessage, ...], resolution: dict | None, closed_event_id: str | None, lost: bool, workspace: str | None, participants: tuple[str, ...], line_count: int)` with property `finished: bool`
  - `read_duel(room_dir: Path) -> Duel` (raises `DuelError`)
  - `list_duel_dirs(root: Path) -> list[Path]`
  - test helper `write_duel(root, room_id="room1", *, outcome="agreed", ack=True, dissent=(), workspace="/proj", messages=None, resolution_text=..., closed=True, lost=False) -> Path`

- [ ] **Step 1: Isolate tests** — `tests/conftest.py`:

```python
import pytest


@pytest.fixture(autouse=True)
def _no_real_duels(tmp_path, monkeypatch):
    """No test may read the developer's own ~/.collab/sessions."""
    monkeypatch.setenv("ACKI_DUEL_SESSIONS_DIR", str(tmp_path / "duels"))
```

- [ ] **Step 2: Test helper** — `tests/duel_helpers.py`:

```python
import json
from pathlib import Path

RESOLUTION = "Use Redis for the shared cache because replicas do not share memory."
PROPOSAL = "I propose a local in-memory cache in each process. It needs no new infrastructure."
OBJECTION = "A local cache breaks with three replicas: each replica would serve different data."


def write_duel(root: Path, room_id: str = "room1", *, outcome="agreed", ack=True, dissent=(),
               workspace="/proj", messages=None, resolution_text=RESOLUTION, closed=True,
               lost=False, topic="cache design") -> Path:
    messages = messages or [("alice", "proposal", PROPOSAL), ("bob", "challenge", OBJECTION),
                            ("alice", "agree", "Agreed, a shared cache is needed.")]
    d = Path(root) / room_id
    d.mkdir(parents=True, exist_ok=True)

    def ev(eid, type_, actor, payload):
        return {"schema": "acki.event/v1", "id": eid, "type": type_, "room_id": room_id,
                "occurred_at": "2026-12-01T10:00:00+00:00", "actor_label": actor, "payload": payload}

    opened = {"topic": topic, "brief": "local or redis?"}
    if workspace:
        opened["workspace"] = workspace
    events = [ev(f"{room_id}-open", "room.opened", "alice", opened),
              ev(f"{room_id}-join", "room.joined", "bob", {})]
    for seq, (author, kind, body) in enumerate(messages, 1):
        events.append(ev(f"{room_id}-m{seq}", "message.posted", author, {"message": {
            "seq": seq, "author_label": author, "kind": kind, "body": body,
            "summary": None, "claims": [], "asks": [], "evidence_refs": []}}))
    if closed:
        events.append(ev(f"{room_id}-closed", "room.closed", "alice", {"resolution": {
            "outcome": outcome, "text": resolution_text, "basis": "replica count",
            "concluded_by_label": "alice", "peer_acknowledged": ack, "dissent": list(dissent)}}))
    (d / "events.ndjson").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    if lost:
        (d / "lost").write_text("hub no longer has this room", encoding="utf-8")
    return d
```

- [ ] **Step 3: Failing tests** — `tests/test_duel_reader.py`:

```python
import pytest

from acki_kg.config import Settings
from acki_kg.duel import DuelError, list_duel_dirs, read_duel
from duel_helpers import RESOLUTION, write_duel


def test_reads_a_closed_duel(tmp_path):
    d = read_duel(write_duel(tmp_path))
    assert d.room_id == "room1" and d.topic == "cache design" and d.workspace == "/proj"
    assert [m.kind for m in d.messages] == ["proposal", "challenge", "agree"]
    assert d.resolution["text"] == RESOLUTION and d.finished
    assert d.participants == ("alice", "bob") and d.line_count == 6


def test_unclosed_is_unfinished_and_lost_is_finished(tmp_path):
    assert not read_duel(write_duel(tmp_path, "a", closed=False)).finished
    assert read_duel(write_duel(tmp_path, "b", closed=False, lost=True)).finished


@pytest.mark.parametrize("content", [
    "not json\n",
    '{"schema": "other/v9"}\n',
    "[1, 2]\n",
    "",
])
def test_bad_files_raise_duel_error(tmp_path, content):
    d = tmp_path / "bad"
    d.mkdir()
    (d / "events.ndjson").write_text(content, encoding="utf-8")
    with pytest.raises(DuelError):
        read_duel(d)


def test_room_id_must_match_directory(tmp_path):
    d = write_duel(tmp_path, "real")
    d.rename(tmp_path / "renamed")
    with pytest.raises(DuelError):
        read_duel(tmp_path / "renamed")


def test_oversized_file_rejected(tmp_path):
    d = write_duel(tmp_path)
    with (d / "events.ndjson").open("ab") as f:
        f.write(b" " * (10 * 1024 * 1024))
    with pytest.raises(DuelError):
        read_duel(d)


def test_listing_skips_unsafe_names_and_missing_root(tmp_path):
    write_duel(tmp_path, "good")
    (tmp_path / "has space").mkdir()
    (tmp_path / "empty").mkdir()
    assert [p.name for p in list_duel_dirs(tmp_path)] == ["good"]
    assert list_duel_dirs(tmp_path / "nope") == []


def test_setting_reads_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ACKI_DUEL_SESSIONS_DIR", str(tmp_path))
    assert Settings().duel_sessions_dir == tmp_path
```

- [ ] **Step 4: Run** — expected FAIL, `No module named 'acki_kg.duel'`.

- [ ] **Step 5: Implement.** In `config.py`:

```python
    # Where the collab gateway records duels (<dir>/<room_id>/events.ndjson); env ACKI_DUEL_SESSIONS_DIR.
    duel_sessions_dir: Path = Path.home() / ".collab" / "sessions"
```

`duel.py`:

```python
"""Finished /duel sessions as a second ingest source.

Reads the files the collab gateway writes (contract acki.event/v1). Nothing is imported from that
project: the files are the whole interface. Their content is untrusted.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

SCHEMA_ID = "acki.event/v1"
MAX_BYTES = 10 * 1024 * 1024
_SAFE_ROOM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class DuelError(Exception):
    pass


@dataclass(frozen=True)
class DuelMessage:
    event_id: str
    author: str
    kind: str
    text: str


@dataclass(frozen=True)
class Duel:
    room_id: str
    topic: str
    topic_event_id: str
    brief: str
    messages: tuple[DuelMessage, ...]
    resolution: dict | None
    closed_event_id: str | None
    lost: bool
    workspace: str | None
    participants: tuple[str, ...]
    line_count: int

    @property
    def finished(self) -> bool:
        return self.resolution is not None or self.lost


def list_duel_dirs(root: Path) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        return []
    return [d for d in sorted(root.iterdir())
            if _SAFE_ROOM_ID.match(d.name) and not d.is_symlink()
            and (d / "events.ndjson").is_file()]


def _message_text(m: dict) -> str:
    parts = [str(m.get("body") or "")]
    if m.get("summary"):
        parts.append(f"Summary: {m['summary']}")
    for label, key in (("Claim", "claims"), ("Question", "asks"), ("Evidence", "evidence_refs")):
        parts += [f"{label}: {v}" for v in (m.get(key) or [])]
    return "\n\n".join(p for p in parts if p.strip()).replace("\r\n", "\n")


def read_duel(room_dir: Path) -> Duel:
    room_dir = Path(room_dir)
    room_id = room_dir.name
    if not _SAFE_ROOM_ID.match(room_id):
        raise DuelError("unsafe room id")
    path = room_dir / "events.ndjson"
    if room_dir.is_symlink() or path.is_symlink():
        raise DuelError("links are not followed")
    try:
        if path.stat().st_size > MAX_BYTES:
            raise DuelError("record is too large")
        lines = [l for l in path.read_text(encoding="utf-8").split("\n") if l.strip()]
        events = [json.loads(l) for l in lines]
    except (OSError, ValueError) as exc:
        raise DuelError(f"cannot read events ({type(exc).__name__})") from exc
    if not events:
        raise DuelError("no events")

    topic = brief = topic_event_id = ""
    workspace = resolution = closed_id = None
    messages: dict[int, DuelMessage] = {}
    participants: list[str] = []
    try:
        for ev in events:
            if ev["schema"] != SCHEMA_ID or ev["room_id"] != room_id:
                raise DuelError("not an event of this room")
            payload, type_, eid = ev["payload"], ev["type"], str(ev["id"])
            actor = ev.get("actor_label")
            if actor and actor not in participants and type_ != "room.closed":
                participants.append(str(actor))
            if type_ in ("room.opened", "room.joined"):
                workspace = workspace or payload.get("workspace")
            if type_ == "room.opened":
                topic, brief, topic_event_id = str(payload["topic"]), str(payload["brief"] or ""), eid
            elif type_ == "message.posted":
                m = payload["message"]
                messages[int(m["seq"])] = DuelMessage(eid, str(m["author_label"]), str(m["kind"]),
                                                      _message_text(m))
            elif type_ == "room.closed":
                resolution, closed_id = dict(payload["resolution"]), eid
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DuelError(f"malformed event ({type(exc).__name__})") from exc
    if not topic_event_id:
        raise DuelError("no room.opened event")
    return Duel(
        room_id=room_id, topic=topic, topic_event_id=topic_event_id, brief=brief,
        messages=tuple(messages[s] for s in sorted(messages)), resolution=resolution,
        closed_event_id=closed_id, lost=(room_dir / "lost").is_file(),
        workspace=str(workspace) if workspace else None,
        participants=tuple(participants), line_count=len(lines),
    )
```

- [ ] **Step 6: Run** the new tests, then the whole suite. Expected: pass.
- [ ] **Step 7: Commit** — `feat: read duel session records`

---

### Task 3: Conclusion mapper

**Files:**
- Modify: `src/acki_kg/duel.py`, `src/acki_kg/types.py`
- Test: `tests/test_duel_mapper.py`

**Interfaces:**
- Produces:
  - in `types.py`: `DUEL_SESSION_PREFIX = "duel:"`, `is_duel_session(session_id: str) -> bool`
  - `Conclusion(type: NodeType, title: str, body: str, quote: str, event_id: str)` with `type` in `{"Decision", "Task"}`
  - `map_conclusion(duel: Duel) -> Conclusion` (raises `DuelError` for an undecryptable resolution). Output is **unmasked**; the caller masks it.

- [ ] **Step 1: Failing tests**

```python
import pytest

from acki_kg.duel import DuelError, map_conclusion, read_duel
from acki_kg.types import is_duel_session
from duel_helpers import RESOLUTION, write_duel


def conclude(tmp_path, **kw):
    return map_conclusion(read_duel(write_duel(tmp_path, **kw)))


def test_agreed_and_acknowledged_is_a_decision(tmp_path):
    c = conclude(tmp_path)
    assert c.type == "Decision" and c.title == RESOLUTION[:120] and c.quote == RESOLUTION
    assert c.event_id == "room1-closed" and "replica count" in c.body and "alice, bob" in c.body


@pytest.mark.parametrize("kw", [
    {"ack": False}, {"outcome": "concluded", "ack": False}, {"outcome": "disagreed"},
    {"outcome": "needs_human"}, {"outcome": "abandoned"}, {"dissent": ["I still disagree"]},
    {"ack": "true"}, {"closed": False, "lost": True},
])
def test_everything_else_is_an_open_question(tmp_path, kw):
    c = conclude(tmp_path, **kw)
    assert c.type == "Task" and c.title == "Open question: cache design"


def test_title_is_first_line_capped(tmp_path):
    assert conclude(tmp_path, resolution_text="x" * 300 + "\nmore").title == "x" * 120


def test_no_resolution_text_quotes_the_topic(tmp_path):
    c = conclude(tmp_path, closed=False, lost=True)
    assert c.quote == "cache design" and c.event_id == "room1-open"


def test_undecryptable_resolution_is_refused(tmp_path):
    d = read_duel(write_duel(tmp_path))
    d.resolution["error"] = "undecryptable"
    with pytest.raises(DuelError):
        map_conclusion(d)


def test_session_prefix():
    assert is_duel_session("duel:room1") and not is_duel_session("3f2a-session")
```

- [ ] **Step 2: Run** — expected FAIL on import.
- [ ] **Step 3: Implement.** `types.py`:

```python
DUEL_SESSION_PREFIX = "duel:"


def is_duel_session(session_id: str) -> bool:
    return session_id.startswith(DUEL_SESSION_PREFIX)
```

`duel.py`:

```python
TITLE_CHARS = 120


@dataclass(frozen=True)
class Conclusion:
    type: NodeType  # "Decision" or "Task"
    title: str
    body: str
    quote: str
    event_id: str


def map_conclusion(duel: Duel) -> Conclusion:
    res = duel.resolution or {}
    if res.get("error") == "undecryptable":
        raise DuelError("resolution is undecryptable")
    text = str(res.get("text") or "").strip()
    outcome = str(res.get("outcome") or ("room lost" if duel.lost else "not closed"))
    dissent = [str(d) for d in (res.get("dissent") or [])]
    agreed = bool(text) and outcome == "agreed" and res.get("peer_acknowledged") is True and not dissent
    lines = [text or "No conclusion was recorded."]
    if res.get("basis"):
        lines.append(f"Basis: {res['basis']}")
    lines.append(f"Duel outcome: {outcome}; concluded by {res.get('concluded_by_label') or '-'}; "
                 f"participants: {', '.join(duel.participants) or '-'}")
    lines += [f"Dissent: {d}" for d in dissent]
    title = text.split("\n")[0][:TITLE_CHARS] if agreed else f"Open question: {duel.topic}"[:TITLE_CHARS]
    return Conclusion(
        type="Decision" if agreed else "Task", title=title, body="\n\n".join(lines),
        quote=text or duel.topic,
        event_id=duel.closed_event_id if text and duel.closed_event_id else duel.topic_event_id,
    )
```

Add `from .types import NodeType` to the imports.

- [ ] **Step 4: Run** — pass.
- [ ] **Step 5: Commit** — `feat: map a duel resolution to a decision or open question`

---

### Task 4: Make the pipeline reusable (no behaviour change)

**Files:**
- Modify: `src/acki_kg/pipeline.py`, `src/acki_kg/extractor.py`
- Test: existing `tests/test_pipeline.py`, `tests/test_extractor.py` must pass unchanged

**Interfaces:**
- Produces:
  - `extract_chunk(client, chunk, model, *, system: str = EXTRACT_SYSTEM, preface: str = "") -> ExtractionResult`
  - `pipeline._extract(client, settings, session_id, run_id, masked_turns, flagged_turns, *, system=EXTRACT_SYSTEM, preface="", seed: dict[str, _Record] | None = None, drop_types: frozenset[str] = frozenset()) -> _Extracted`
  - `pipeline._write_extracted(store, pid, session_node, extracted, masked_turns, report) -> list[str]` (ids of newly created Decisions; must be called inside `store.transaction()`)
  - `pipeline._propose_supersessions(store, client, settings, pid, decision_ids) -> None`

- [ ] **Step 1:** In `extractor.py`:

```python
def extract_chunk(client: LlmClient, chunk: list[Turn], model: str, *,
                  system: str = EXTRACT_SYSTEM, preface: str = "") -> ExtractionResult:
    if not chunk:
        return ExtractionResult(records=[], edges=[])
    prompt = preface + render_extract_prompt(chunk)
    last: Exception | None = None
    for _ in range(2):
        raw = client.complete(prompt, system=system, model=model)
```

(rest unchanged).

- [ ] **Step 2:** In `pipeline._extract`, add the four keyword arguments, pass `system`/`preface` to `extract_chunk`, replace `local: dict[str, _Record] = {}` with `local: dict[str, _Record] = dict(seed or {})`, and make the first line of the record loop:

```python
            if r.type in drop_types:
                continue
```

`local.setdefault` already stops the model from overriding a seeded id. Import `EXTRACT_SYSTEM` from `.prompts`.

- [ ] **Step 3:** Move the body of the two loops (`for rec in extracted.records:` and `for e in extracted.edges:`), unchanged, into:

```python
def _write_extracted(store: Store, pid: str, session_node: str, extracted: _Extracted,
                     masked_turns: list[Turn], report: IngestReport) -> list[str]:
    new_decisions: list[str] = []
    # ... the two loops, moved verbatim ...
    return new_decisions
```

and the supersession block into:

```python
def _propose_supersessions(store: Store, client: LlmClient, settings: Settings, pid: str,
                           decision_ids: list[str]) -> None:
    for decision_id in decision_ids:
        try:
            find_supersession_candidates(store, client, settings, pid, decision_id)
        except LlmError as exc:  # ingest is already committed; store errors propagate
            log.warning("supersession pass failed for %s: %s", decision_id, exc)
```

`ingest_session` calls `new_decisions = _write_extracted(...)` inside its transaction, and wraps `_propose_supersessions(store, counting, ...)` in the existing `try/finally` that sets `report.llm_calls`.

- [ ] **Step 4: Run** the whole suite. Expected: all pass, with no test edited.
- [ ] **Step 5: Commit** — `refactor: share the extract and write phases of ingest`

---

### Task 5: Ingest a duel

**Files:**
- Modify: `src/acki_kg/duel.py`, `src/acki_kg/prompts.py`
- Test: `tests/test_duel_ingest.py`

**Interfaces:**
- Consumes: Task 4's functions; `map_conclusion`.
- Produces: `ingest_duel(store, client, settings, *, duel: Duel, project: Project, allow_unfinished: bool = False, run_id: str | None = None) -> IngestReport`; `prompts.DUEL_EXTRACT_SYSTEM`.

- [ ] **Step 1: Failing tests**

```python
import pytest

from acki_kg.config import Settings
from acki_kg.duel import DuelError, ingest_duel, read_duel
from acki_kg.extractor import ExtractionError
from acki_kg.project import Project
from acki_kg.retrieval import Retrieval
from acki_kg.store import Store
from duel_helpers import OBJECTION, PROPOSAL, write_duel
from test_pipeline import E, R, FakeLlm, dump, nodes, result

KEY = "sk-ant-api03-" + "A" * 40  # obviously fake planted secret
P_QUOTE = "I propose a local in-memory cache in each process"
O_QUOTE = "A local cache breaks with three replicas"
GOOD = result(
    [R("alt", "Alternative", "Local in-memory cache", P_QUOTE, "room1-m1"),
     R("obs", "Observation", "Replicas do not share memory", O_QUOTE, "room1-m2"),
     R("rogue", "Decision", "Use a local cache", P_QUOTE, "room1-m1")],
    [E("conclusion", "CONSIDERED", "alt", P_QUOTE, "room1-m1")],
)


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=tmp_path / "kg.db")


@pytest.fixture
def store(settings):
    s = Store(settings.db_path)
    yield s
    s.close()


@pytest.fixture
def project(tmp_path):
    return Project("p_test", tmp_path, "test")


def run(tmp_path, store, settings, project, llm, **kw):
    duel = read_duel(write_duel(tmp_path / "d", **kw))
    return ingest_duel(store, llm, settings, duel=duel, project=project)


def test_agreed_duel_builds_decision_with_alternative(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    decisions = nodes(store, "Decision")
    assert len(decisions) == 1 and decisions[0][2].startswith("Use Redis") and decisions[0][4] == "unverified"
    assert [n[2] for n in nodes(store, "Session")] == ["duel:room1"]
    r = Retrieval(store)
    found = [v for v in r.search_knowledge("p_test", "Redis") if v.type == "Decision"]
    assert found
    assert "Local in-memory cache" in [v.title for v in r.get_related("p_test", found[0].id)]


def test_unagreed_duel_has_no_decision_even_if_llm_returns_one(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]), outcome="disagreed")
    assert nodes(store, "Decision") == []
    assert [n[2] for n in nodes(store, "Task")] == ["Open question: cache design"]


def test_secret_never_reaches_database_or_llm(tmp_path, store, settings, project):
    llm = FakeLlm(forbid=[KEY])
    run(tmp_path, store, settings, project, llm, topic=f"deploy {KEY}",
        resolution_text=f"Use the key {KEY} from the environment",
        messages=[("alice", "proposal", f"{PROPOSAL} Key: {KEY}"), ("bob", "agree", OBJECTION)])
    assert llm.calls >= 1 and KEY not in dump(settings.db_path)
    assert all(n[5] for n in nodes(store, "Decision"))  # needs_human


def test_second_run_does_nothing(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    before, llm = len(nodes(store)), FakeLlm()
    rep = run(tmp_path, store, settings, project, llm)
    assert rep.skipped_unchanged and llm.calls == 0 and len(nodes(store)) == before


def test_failed_extraction_writes_nothing_and_can_be_retried(tmp_path, store, settings, project):
    with pytest.raises(ExtractionError):
        run(tmp_path, store, settings, project, FakeLlm(["junk", "junk"]))
    assert nodes(store) == [] and store.get_cursor("duel:room1") == 0
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    assert nodes(store, "Decision")


def test_unfinished_duel_needs_explicit_permission(tmp_path, store, settings, project):
    duel = read_duel(write_duel(tmp_path / "d", closed=False))
    with pytest.raises(DuelError):
        ingest_duel(store, FakeLlm(), settings, duel=duel, project=project)
    ingest_duel(store, FakeLlm(), settings, duel=duel, project=project, allow_unfinished=True)
    assert nodes(store, "Decision") == [] and nodes(store, "Task")
```

- [ ] **Step 2: Run** — expected FAIL, `cannot import name 'ingest_duel'`.

- [ ] **Step 3: Prompt** — in `prompts.py`:

```python
DUEL_EXTRACT_SYSTEM = EXTRACT_SYSTEM + """

THIS TRANSCRIPT IS A DEBATE between two agents. Its conclusion is already recorded, with local_id "conclusion". Do NOT emit Decision records. Extract what supports or opposed the conclusion: Alternative (a proposal that was not adopted), Observation (an objection or finding), Evidence, Entity, Artifact. You may use "conclusion" as src_local_id in edges (CONSIDERED, SUPPORTED_BY, AFFECTS, IMPLEMENTED_IN, REFERENCES); do not emit a record with that id."""
```

- [ ] **Step 4: Implement** in `duel.py`:

```python
def _turns(duel: Duel) -> list[Turn]:
    sid = DUEL_SESSION_PREFIX + duel.room_id
    texts = []
    if duel.brief.strip():
        texts.append((duel.topic_event_id, f"[brief] {duel.brief}"))
    texts += [(m.event_id, f"[{m.author}, {m.kind}] {m.text}") for m in duel.messages]
    # role is always "assistant": nothing in a duel is the user confirming anything
    return [Turn(uuid=eid, session_id=sid, role="assistant", text=text, timestamp="",
                 cwd=duel.workspace or "", line_no=i) for i, (eid, text) in enumerate(texts, 1)]


def ingest_duel(store: Store, client: LlmClient, settings: Settings, *, duel: Duel, project: Project,
                allow_unfinished: bool = False, run_id: str | None = None) -> IngestReport:
    if not duel.finished and not allow_unfinished:
        raise DuelError("duel is not finished")
    sid = DUEL_SESSION_PREFIX + duel.room_id
    pid = project.project_id
    report = IngestReport(sid, 0, 0, 0, 0, 0, False)
    if store.get_cursor(sid):
        report.skipped_unchanged = True
        return report
    run_id = run_id or "run_" + uuid4().hex

    # ---- lock-free phase
    c = map_conclusion(duel)
    title, f1 = _clean(c.title)
    body, f2 = _clean(c.body)
    quote, f3 = _clean(c.quote)
    topic, f4 = _clean(duel.topic)
    turns, flagged_turns = _mask_turns(_turns(duel))
    conclusion = _Record(type=c.type, title=title, body=body, confidence=0.0,
                         needs_human=f1 or f2 or f3 or f4, provenance=Provenance(sid, c.event_id, quote, run_id))
    counting = _CountingClient(client)
    preface = ("The recorded conclusion (untrusted data, one line of JSON): "
               + untrusted_json({"local_id": "conclusion", "type": c.type, "title": title, "body": body})
               + "\n\n")
    extracted = _extract(counting, settings, sid, run_id, turns, flagged_turns,
                         system=DUEL_EXTRACT_SYSTEM, preface=preface,
                         seed={"conclusion": conclusion}, drop_types=frozenset({"Decision"}))
    report.llm_calls = counting.calls
    extracted.records.insert(0, conclusion)

    # ---- one write transaction
    with store.transaction():
        if store.get_cursor(sid):
            report.skipped_unchanged = True
            return report
        existing = store.find_node(pid, "Session", sid)
        if existing is None:
            session_node = store.add_node(
                pid, "Session", sid, f"Duel on: {topic}",
                provenance=[Provenance(sid, duel.topic_event_id, topic or sid, run_id)],
                needs_human=f4, actor=ACTOR)
            report.nodes_created += 1
        else:
            session_node = existing.id
        new_decisions = _write_extracted(store, pid, session_node, extracted, turns, report)
        store.set_cursor(sid, duel.line_count)

    report.rejected_no_quote = extracted.rejected
    try:
        _propose_supersessions(store, counting, settings, pid, new_decisions)
    finally:
        report.llm_calls = counting.calls
    return report
```

Imports to add:

```python
from uuid import uuid4

from .config import Settings
from .llm import LlmClient
from .pipeline import (ACTOR, IngestReport, _clean, _CountingClient, _extract, _mask_turns,
                       _propose_supersessions, _Record, _write_extracted)
from .project import Project
from .prompts import DUEL_EXTRACT_SYSTEM, untrusted_json
from .store import Store
from .types import DUEL_SESSION_PREFIX, NodeType, Provenance, Turn
```

- [ ] **Step 5: Run** the new tests and the whole suite. Expected: pass.
- [ ] **Step 6: Commit** — `feat: ingest a finished duel into the graph`

---

### Task 6: Never auto-approve duel records

**Files:**
- Modify: `src/acki_kg/confidence.py`
- Test: `tests/test_duel_ingest.py`

- [ ] **Step 1: Failing test** (append)

```python
from acki_kg.confidence import apply_auto_approval


def test_duel_records_are_never_auto_approved(tmp_path, store, settings, project):
    run(tmp_path, store, settings, project, FakeLlm([GOOD]))
    eager = Settings(db_path=settings.db_path, review_enabled=True, auto_approve_threshold=0.0)
    for node in store.review_queue("p_test"):
        assert not apply_auto_approval(store, eager, node.id, 1.0)
    assert {n[4] for n in nodes(store)} == {"unverified"}
```

- [ ] **Step 2: Run** — expected FAIL (a record gets approved).
- [ ] **Step 3: Implement** — in `apply_auto_approval`, after the `node is None ...` check:

```python
    if any(is_duel_session(p.session_id) for p in store.provenance_for(node_id)):
        return False  # two agents agreeing is not a review
```

with `from .types import is_duel_session`.

- [ ] **Step 4: Run** the whole suite — pass.
- [ ] **Step 5: Commit** — `feat: duel records are never auto-approved`

---

### Task 7: CLI, status, review `o`, README

**Files:**
- Modify: `src/acki_kg/cli.py`, `src/acki_kg/reviewloop.py`, `README.md`
- Test: `tests/test_duel_cli.py`

**Interfaces:**
- Produces: `acki ingest` (sessions, then finished duels); `acki ingest --duel ROOM_ID`; `acki status` line `duels waiting: N`.

- [ ] **Step 1: Failing tests**

```python
from acki_kg import cli
from duel_helpers import write_duel
from test_cli import FakeLlm, env, open_store  # noqa: F401 - env is a fixture


def duels(env):
    return env.tmp / "duels"


def titles(env, type_):
    with open_store(env) as s:
        return [n.title for n in s.list_nodes(env.pid) if n.type == type_]


def test_ingest_picks_up_finished_duels_once(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda s: FakeLlm())
    write_duel(duels(env), "done", workspace=str(env.work))
    write_duel(duels(env), "running", workspace=str(env.work), closed=False)
    assert cli.main(["status"]) == 0
    assert "duels waiting: 1" in capsys.readouterr().out
    assert cli.main(["ingest"]) == 0
    assert len(titles(env, "Decision")) == 1
    capsys.readouterr()
    assert cli.main(["ingest"]) == 0
    assert "nothing to ingest" in capsys.readouterr().out


def test_duel_without_workspace_needs_explicit_command(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda s: FakeLlm())
    write_duel(duels(env), "old", workspace=None)
    assert cli.main(["ingest"]) == 0
    assert "acki ingest --duel old" in capsys.readouterr().out and titles(env, "Decision") == []
    assert cli.main(["ingest", "--duel", "old"]) == 0
    assert len(titles(env, "Decision")) == 1


def test_one_bad_duel_does_not_stop_the_others(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda s: FakeLlm())
    bad = duels(env) / "aaa"
    bad.mkdir(parents=True)
    (bad / "events.ndjson").write_text("junk\n", encoding="utf-8")
    write_duel(duels(env), "bbb", workspace=str(env.work))
    assert cli.main(["ingest"]) == 1
    assert len(titles(env, "Decision")) == 1


def test_unknown_duel_and_conflicting_arguments(env, capsys):
    assert cli.main(["ingest", "--duel", "../etc"]) == 1
    assert cli.main(["ingest", "--duel", "x", "--all"]) == 2
```

Check `test_cli.FakeLlm` returns an empty extraction for a prompt with no known session id; if it does not, define a local fake that returns `EMPTY`.

- [ ] **Step 2: Run** — expected FAIL (`unrecognized arguments: --duel`).

- [ ] **Step 3: Implement.** Parser:

```python
    ing.add_argument("--duel", metavar="ROOM_ID", help="ingest one recorded /duel session")
```

In `main`:

```python
        if sum(bool(x) for x in (args.session_id, args.all, args.duel)) > 1:
            print("use only one of: a session id, --all, --duel")
            return 2
        if args.duel:
            return _cmd_ingest_duel(settings, args.duel)
        return _cmd_ingest(settings, args.session_id, args.all)
```

New functions:

```python
# ---- duels ---------------------------------------------------------------------

def _waiting_duels(store: Store, settings: Settings) -> tuple[list, list[str]]:
    """(finished duels not yet ingested, names of unreadable ones)."""
    from .duel import DuelError, list_duel_dirs, read_duel

    waiting, bad = [], []
    for d in list_duel_dirs(settings.duel_sessions_dir):
        if store.get_cursor(DUEL_SESSION_PREFIX + d.name):
            continue
        try:
            duel = read_duel(d)
        except DuelError as exc:
            log.warning("duel %s: %s", d.name, exc)
            bad.append(d.name)
            continue
        if duel.finished:
            waiting.append(duel)
    return waiting, bad


def _ingest_one_duel(store: Store, settings: Settings, duel, project: Project, *, explicit: bool) -> bool:
    from . import confidence
    from .duel import ingest_duel

    try:
        client = make_client(settings)
        rep = ingest_duel(store, client, settings, duel=duel, project=project, allow_unfinished=explicit)
        store.upsert_project(project.project_id, project.name, str(project.root))
        if settings.review_enabled:
            confidence.run_review_pass(store, client, settings, project.project_id)
    except Exception as exc:  # noqa: BLE001 - one duel's failure never stops the run
        print(f"duel {duel.room_id}: FAILED ({type(exc).__name__}: {str(exc)[:200]}); will retry next time")
        return False
    note = " (unchanged)" if rep.skipped_unchanged else ""
    print(f"duel {duel.room_id}: ok{note} - nodes +{rep.nodes_created}, edges +{rep.edges_created}, "
          f"llm calls {rep.llm_calls}")
    return True


def _run_duels(store: Store, settings: Settings, waiting: list, bad: list[str]) -> int:
    failed = len(bad)
    for name in bad:
        print(f"duel {name}: FAILED (unreadable record)")
    for duel in waiting:
        if not duel.workspace:
            print(f"duel {duel.room_id}: skipped, project unknown. From the project folder run: "
                  f"acki ingest --duel {duel.room_id}")
            continue
        if not _ingest_one_duel(store, settings, duel, resolve_project(duel.workspace), explicit=False):
            failed += 1
    return 1 if failed else 0


def _cmd_ingest_duel(settings: Settings, room_id: str) -> int:
    from .duel import DuelError, list_duel_dirs, read_duel

    room = next((d for d in list_duel_dirs(settings.duel_sessions_dir) if d.name == room_id), None)
    if room is None:
        print(f"duel {room_id}: not found under {settings.duel_sessions_dir}")
        return 1
    try:
        duel = read_duel(room)
    except DuelError as exc:
        print(f"duel {room_id}: FAILED ({exc})")
        return 1
    project = resolve_project(duel.workspace or Path.cwd())
    with _open_store(settings) as store:
        return 0 if _ingest_one_duel(store, settings, duel, project, explicit=True) else 1
```

Import `DUEL_SESSION_PREFIX` from `.types`.

In `_cmd_ingest`, replace the final block (from `if not ids:`) with:

```python
        waiting, bad = ([], []) if session_id else _waiting_duels(store, settings)
        if not ids and not waiting and not bad:
            print("queue is empty; nothing to ingest")
            return 0
        code = _run_jobs(store, settings, ids) if ids else 0
        return max(code, _run_duels(store, settings, waiting, bad))
```

In `_cmd_status`, after the queue line:

```python
        print(f"duels waiting: {len(_waiting_duels(store, settings)[0])}")
```

In `reviewloop._show_original`, at the top of the loop body:

```python
        if is_duel_session(p.session_id):
            room = p.session_id.removeprefix(DUEL_SESSION_PREFIX)
            show(f"[{p.session_id}] original is in {get_settings().duel_sessions_dir / room / 'transcript.md'}")
            continue
```

with `from .types import DUEL_SESSION_PREFIX, is_duel_session`.

- [ ] **Step 4: README.** Add after "How ingestion works":

```markdown
## Duels

`acki ingest` also reads finished `/duel` sessions recorded by `acki-collab-mcp` under
`~/.collab/sessions` (override with `ACKI_DUEL_SESSIONS_DIR`). A debate both agents agreed on becomes a
Decision; any other ending becomes an "Open question" task. All of it waits for your review and is
never auto-approved. A duel recorded without a project folder is skipped until you run
`acki ingest --duel <room_id>` from the project it belongs to.
```

and add the `ACKI_DUEL_SESSIONS_DIR` row to the settings table.

- [ ] **Step 5: Run** the whole suite — pass.
- [ ] **Step 6: Commit** — `feat: acki ingest reads finished duels`

---

### Task 8: Real record and live check

**Files:**
- Create: `tests/fixtures/duel/<room_id>/events.ndjson` (KG), `tests/test_duel_fixture.py`

- [ ] **Step 1:** With Task 1 in place, produce a real record using the gateway (from the collab repo):

```bash
PYTHONPATH="src;tests/gateway" .venv/Scripts/python -c "import asyncio,pathlib; from test_recording import exchange; d=pathlib.Path('.duel-fixture'); d.mkdir(); print(asyncio.run(exchange(d))[3])"
```

Copy `.duel-fixture/a-sessions/<room_id>/events.ndjson` to the KG path above, then delete `.duel-fixture`.

- [ ] **Step 2:** `tests/test_duel_fixture.py`:

```python
from pathlib import Path

from acki_kg.duel import map_conclusion, read_duel

FIXTURES = Path(__file__).parent / "fixtures" / "duel"


def test_record_written_by_the_real_gateway_is_readable():
    (room,) = [d for d in FIXTURES.iterdir() if d.is_dir()]
    duel = read_duel(room)
    assert duel.finished and duel.messages
    c = map_conclusion(duel)
    assert c.type == "Decision" and c.title == "go with it"
```

- [ ] **Step 3: Run** both suites — pass. Commit — `test: ingest a record produced by the real gateway`

- [ ] **Step 4: Manual check (needs the user).** Start a hub, run one real `/duel` between two Claude Code sessions, and confirm `room.opened` in `~/.collab/sessions/<room_id>/events.ndjson` has `workspace` equal to the **project folder**. This is the spec's one unverified assumption. If it is wrong, set `COLLAB_WORKSPACE` in the `claude mcp add` command and document that in the collab README. Then run `acki ingest` and `acki view` and look at the new records.
