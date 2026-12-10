"""SQLite store for the acki knowledge graph.

Concurrency model: one ``Store`` (one sqlite3 connection) per thread. The
connection runs in autocommit mode (``isolation_level=None``). Each public
mutating method is atomic: outside ``transaction()`` it opens its own
``BEGIN IMMEDIATE`` and commits; inside ``transaction()`` it joins the open
transaction (no nested BEGIN).

FTS query sanitization: user text is reduced to word tokens (``\\w+``), each
token is double-quoted as an FTS5 string literal and the tokens are joined
with ``OR``; results are ranked by bm25. Punctuation, quotes and FTS operators
in the input therefore can never raise.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from acki_kg.quotes import normalize_for_match
from acki_kg.scanner import scan
from acki_kg.types import EDGE_TYPES, NODE_TYPES, STATUSES, EdgeType, NodeType, Provenance, Status

SCHEMA_VERSION = 7
HIDDEN_STATUSES: tuple[str, ...] = ("rejected", "superseded")
PRIVILEGED_ACTOR_PREFIXES: tuple[str, ...] = ("human:", "check:")
LABELS: tuple[str, ...] = ("correct", "wrong", "noise")
HUMAN_ACTOR_PREFIX = "human:"
# Event kinds that count as a human review decision (with a human: actor). A text edit
# (``edit_text``) is deliberately NOT a decision: an edited-but-undecided node stays queued ...
HUMAN_REVIEW_KINDS: tuple[str] = ("set_status",)
# ... and event kinds that mean a node needs (fresh) attention after such a decision.
ATTENTION_KINDS: tuple[str, str] = ("needs_human", "add_provenance")

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class NodeRow:
    id: str
    project_id: str
    type: str
    title: str
    body: str
    status: str
    confidence: float | None
    needs_human: bool
    confirmed_in_session: bool
    corroborating_turns: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class EdgeRow:
    id: str
    project_id: str
    src_id: str
    type: str
    dst_id: str
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ProjectRow:
    project_id: str
    name: str
    root: str | None
    last_seen: str


@dataclass(frozen=True)
class ProjectCounts:
    pending_records: int
    pending_relationships: int
    total_nodes: int


@dataclass(frozen=True)
class QueuedSession:
    session_id: str
    project_id: str
    transcript_path: str
    state: str
    enqueued_at: str


@dataclass(frozen=True)
class MatchRow:
    """A proposal that two entities are the same thing."""

    id: str
    project_id: str
    node_id: str
    target_id: str
    status: str
    session_id: str
    quote: str


_MATCH_COLS = "id, project_id, node_id, target_id, status, session_id, quote"


@dataclass(frozen=True)
class StatusChange:
    record_id: str
    from_status: str | None
    to_status: str
    actor: str
    reason: str
    at: str


_NODE_COLS = (
    "n.id, n.project_id, n.type, n.title, n.body, n.status, n.confidence, n.needs_human, "
    "n.confirmed_in_session, n.corroborating_turns, n.created_at, n.updated_at"
)
_EDGE_COLS = "id, project_id, src_id, type, dst_id, status, created_at, updated_at"
_EDGE_COLS_E = "e.id, e.project_id, e.src_id, e.type, e.dst_id, e.status, e.created_at, e.updated_at"
_CHUNK = 400  # stay well under the SQLite bound-variable limit


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _node_row(r: tuple[Any, ...]) -> NodeRow:
    return NodeRow(
        id=r[0], project_id=r[1], type=r[2], title=r[3], body=r[4], status=r[5],
        confidence=r[6], needs_human=bool(r[7]), confirmed_in_session=bool(r[8]),
        corroborating_turns=int(r[9]), created_at=r[10], updated_at=r[11],
    )


def _edge_row(r: tuple[Any, ...]) -> EdgeRow:
    return EdgeRow(*r)


def fts_query(text: str) -> str | None:
    """Turn arbitrary user text into a safe FTS5 MATCH expression (or None if no tokens)."""
    tokens = _TOKEN_RE.findall(text or "")
    if not tokens:
        return None
    seen: dict[str, None] = {}
    for t in tokens:
        seen.setdefault(t.lower(), None)
    return " OR ".join(f'"{t}"' for t in seen)


def _require_privilege(to_status: str, actor: str) -> None:
    if to_status == "validated" and not actor.startswith(PRIVILEGED_ACTOR_PREFIXES):
        raise PermissionError(f"only human: or check: actors may set 'validated' (got {actor!r})")
    if to_status == "superseded" and not actor.startswith(HUMAN_ACTOR_PREFIX):
        raise PermissionError(f"only human: actors may set 'superseded' (got {actor!r})")


def _require_status(status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")


def _check_fts5() -> None:
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
    except sqlite3.OperationalError as exc:
        raise RuntimeError(
            "this Python's sqlite3 build lacks FTS5, which acki_kg requires; "
            "use a Python/SQLite build compiled with SQLITE_ENABLE_FTS5"
        ) from exc
    finally:
        probe.close()


class Store:
    def __init__(self, path: Path | str) -> None:
        _check_fts5()
        self._savepoint_seq = 0
        self._conn = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False, timeout=5.0
        )
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._ensure_schema()

    # ---- lifecycle -------------------------------------------------------

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _ensure_schema(self) -> None:
        exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
        ).fetchone()
        if exists:
            row = self._conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            if row[0] is not None and row[0] >= SCHEMA_VERSION:
                return
        has_labels = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='labels'"
        ).fetchone()
        if has_labels and not self._labels_has_source():
            # v4: labels.source. ALTER is not idempotent in SQL, and another process may be
            # upgrading the same file right now, so the check is repeated under the write lock.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._labels_has_source():
                    self._conn.execute(
                        "ALTER TABLE labels ADD COLUMN source TEXT NOT NULL DEFAULT 'sample' "
                        "CHECK (source IN ('sample','audit'))"
                    )
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
        has_provenance = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provenance'"
        ).fetchone()
        if has_provenance and not self._provenance_has_said_at():
            # v6: provenance.said_at, added the same way as labels.source above.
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
        has_nodes = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
        ).fetchone()
        if has_nodes and not self._nodes_has_merged_into():
            # v7: nodes.merged_into, which the views in schema.sql need.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._nodes_has_merged_into():
                    self._conn.execute("ALTER TABLE nodes ADD COLUMN merged_into TEXT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
        # schema.sql is idempotent (IF NOT EXISTS everywhere), so re-running it on an
        # older database adds the objects introduced since that version.
        sql = resources.files("acki_kg").joinpath("schema.sql").read_text(encoding="utf-8")
        self._conn.executescript(
            "BEGIN IMMEDIATE;\n"
            + sql
            + "\nDELETE FROM schema_version;"
            + f"\nINSERT INTO schema_version(version) VALUES ({SCHEMA_VERSION});\nCOMMIT;"
        )

    def _labels_has_source(self) -> bool:
        return "source" in {r[1] for r in self._conn.execute("PRAGMA table_info(labels)")}

    def _provenance_has_said_at(self) -> bool:
        return "said_at" in {r[1] for r in self._conn.execute("PRAGMA table_info(provenance)")}

    def _nodes_has_merged_into(self) -> bool:
        return "merged_into" in {r[1] for r in self._conn.execute("PRAGMA table_info(nodes)")}

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """BEGIN IMMEDIATE ... COMMIT/ROLLBACK.

        Nested use (including every public mutating method called inside an outer
        transaction) runs in a SAVEPOINT, so a failure rolls back only the inner
        work and the outer transaction can still commit.
        """
        if self._conn.in_transaction:
            self._savepoint_seq += 1
            name = f"sp_{self._savepoint_seq}"  # fixed identifier we generate, never user input
            self._conn.execute(f"SAVEPOINT {name}")
            try:
                yield
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute(f"ROLLBACK TO {name}")
                    self._conn.execute(f"RELEASE {name}")
                raise
            else:
                self._conn.execute(f"RELEASE {name}")
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:  # SQLite may already have rolled back on some errors
                self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def _log(self, kind: str, record_id: str, actor: str, detail: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO events(kind, record_id, actor, at, detail) VALUES (?, ?, ?, ?, ?)",
            (kind, record_id, actor, _now(), json.dumps(detail, sort_keys=True)),
        )

    def _insert_provenance(self, record_id: str, provenance: list[Provenance]) -> None:
        self._conn.executemany(
            "INSERT INTO provenance(record_id, session_id, turn_uuid, quote, extractor_run_id, said_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(record_id, p.session_id, p.turn_uuid, p.quote, p.extractor_run_id, p.said_at) for p in provenance],
        )

    @staticmethod
    def _validate_provenance(provenance: list[Provenance]) -> None:
        if not provenance:
            raise ValueError("every record needs at least one provenance entry")
        for p in provenance:
            if not isinstance(p, Provenance):
                raise ValueError(f"provenance entries must be Provenance, got {type(p).__name__}")
            for field in ("session_id", "turn_uuid", "quote"):
                value = getattr(p, field)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"provenance.{field} must be a non-empty string")
            if p.extractor_run_id is not None and not isinstance(p.extractor_run_id, str):
                raise ValueError("provenance.extractor_run_id must be a string or None")

    # ---- nodes and edges -------------------------------------------------

    def add_node(
        self,
        project_id: str,
        type: NodeType,
        title: str,
        body: str,
        *,
        provenance: list[Provenance],
        status: Status = "unverified",
        confidence: float | None = None,
        needs_human: bool = False,
        actor: str = "system",
    ) -> str:
        self._validate_provenance(provenance)
        if type not in NODE_TYPES:
            raise ValueError(f"unknown node type {type!r}")
        _require_status(status)
        _require_privilege(status, actor)
        if confidence is not None and not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        node_id = "n_" + uuid4().hex
        now = _now()
        with self.transaction():
            self._conn.execute(
                "INSERT INTO nodes(id, project_id, type, title, body, status, confidence, needs_human, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (node_id, project_id, type, title, body, status, confidence, int(needs_human), now, now),
            )
            self._insert_provenance(node_id, provenance)
            self._conn.execute(
                "INSERT INTO status_history(record_id, from_status, to_status, actor, reason, at) "
                "VALUES (?, NULL, ?, ?, 'created', ?)",
                (node_id, status, actor, now),
            )
            self._log("add_node", node_id, actor, {
                "project_id": project_id, "type": type, "title": title, "status": status,
                "confidence": confidence, "needs_human": needs_human, "provenance": len(provenance),
            })
        return node_id

    def add_edge(
        self,
        project_id: str,
        src_id: str,
        type: EdgeType,
        dst_id: str,
        *,
        provenance: list[Provenance],
        status: Status = "unverified",
        actor: str = "system",
    ) -> str:
        self._validate_provenance(provenance)
        if type not in EDGE_TYPES:
            raise ValueError(f"unknown edge type {type!r}")
        _require_status(status)
        _require_privilege(status, actor)
        edge_id = "e_" + uuid4().hex
        now = _now()
        with self.transaction():
            for end in (src_id, dst_id):
                row = self._conn.execute("SELECT project_id FROM nodes WHERE id = ?", (end,)).fetchone()
                if row is None:
                    raise ValueError(f"edge endpoint {end!r} does not exist")
                if row[0] != project_id:
                    raise ValueError(f"edge endpoint {end!r} belongs to another project")
            self._conn.execute(
                "INSERT INTO edges(id, project_id, src_id, type, dst_id, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (edge_id, project_id, src_id, type, dst_id, status, now, now),
            )
            self._insert_provenance(edge_id, provenance)
            self._conn.execute(
                "INSERT INTO status_history(record_id, from_status, to_status, actor, reason, at) "
                "VALUES (?, NULL, ?, ?, 'created', ?)",
                (edge_id, status, actor, now),
            )
            self._log("add_edge", edge_id, actor, {
                "project_id": project_id, "src_id": src_id, "type": type, "dst_id": dst_id,
                "status": status, "provenance": len(provenance),
            })
        return edge_id

    def set_status(self, record_id: str, to_status: Status, *, actor: str, reason: str) -> None:
        _require_status(to_status)
        _require_privilege(to_status, actor)
        if record_id.startswith("n_"):
            table = "nodes"
        elif record_id.startswith("e_"):
            table = "edges"
        else:
            raise ValueError(f"record id {record_id!r} is neither a node (n_) nor an edge (e_)")
        now = _now()
        with self.transaction():
            # table is one of two fixed identifiers chosen above, never user input.
            row = self._conn.execute(f"SELECT status FROM {table} WHERE id = ?", (record_id,)).fetchone()
            if row is None:
                raise ValueError(f"record {record_id!r} does not exist")
            from_status = row[0]
            self._conn.execute(
                f"UPDATE {table} SET status = ?, updated_at = ? WHERE id = ?", (to_status, now, record_id)
            )
            self._conn.execute(
                "INSERT INTO status_history(record_id, from_status, to_status, actor, reason, at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (record_id, from_status, to_status, actor, reason, now),
            )
            self._log("set_status", record_id, actor, {"from": from_status, "to": to_status, "reason": reason})

    def set_signals(
        self, node_id: str, confirmed: bool, corroborating: int, *, actor: str = "system"
    ) -> None:
        if corroborating < 0:
            raise ValueError("corroborating must be >= 0")
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE nodes SET confirmed_in_session = ?, corroborating_turns = ?, updated_at = ? WHERE id = ?",
                (int(confirmed), int(corroborating), _now(), node_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"node {node_id!r} does not exist")
            self._log("set_signals", node_id, actor, {"confirmed": bool(confirmed), "corroborating": int(corroborating)})

    def set_confidence(self, node_id: str, confidence: float, *, actor: str = "system") -> None:
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE nodes SET confidence = ?, updated_at = ? WHERE id = ?", (confidence, _now(), node_id)
            )
            if cur.rowcount == 0:
                raise ValueError(f"node {node_id!r} does not exist")
            self._log("set_confidence", node_id, actor, {"confidence": confidence})

    def get_node(self, node_id: str) -> NodeRow | None:
        r = self._conn.execute(f"SELECT {_NODE_COLS} FROM nodes n WHERE n.id = ?", (node_id,)).fetchone()
        return _node_row(r) if r else None

    def get_edges(self, node_id: str, *, direction: Literal["out", "in", "both"] = "both") -> list[EdgeRow]:
        if direction == "out":
            where, params = "src_id = ?", (node_id,)
        elif direction == "in":
            where, params = "dst_id = ?", (node_id,)
        elif direction == "both":
            where, params = "src_id = ? OR dst_id = ?", (node_id, node_id)
        else:
            raise ValueError(f"bad direction {direction!r}")
        rows = self._conn.execute(
            f"SELECT {_EDGE_COLS} FROM graph_edges WHERE {where} ORDER BY created_at, id", params
        ).fetchall()
        return [_edge_row(r) for r in rows]

    def provenance_for(self, record_id: str) -> list[Provenance]:
        rows = self._conn.execute(
            "SELECT session_id, turn_uuid, quote, extractor_run_id, said_at FROM provenance "
            "WHERE record_id = ? ORDER BY id",
            (record_id,),
        ).fetchall()
        return [Provenance(*r) for r in rows]

    def record_time(self, record_id: str) -> tuple[str, bool]:
        """(when the record was first said, True), or (when it was ingested, False) if unknown."""
        said = self._conn.execute(
            "SELECT MIN(said_at) FROM provenance WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        if said:
            return said, True
        node = self.get_node(record_id)
        return (node.created_at if node else ""), False

    def turns_without_time(self) -> list[tuple[str, str]]:
        """(session_id, turn_uuid) of sources whose conversation time is unknown."""
        return [(r[0], r[1]) for r in self._conn.execute(
            "SELECT DISTINCT session_id, turn_uuid FROM provenance WHERE said_at IS NULL")]

    def set_said_at(self, session_id: str, turn_uuid: str, said_at: str) -> int:
        """Fill an unknown conversation time. Never overwrites one."""
        with self.transaction():
            return self._conn.execute(
                "UPDATE provenance SET said_at = ? WHERE session_id = ? AND turn_uuid = ? AND said_at IS NULL",
                (said_at, session_id, turn_uuid),
            ).rowcount

    # ---- entity merges ---------------------------------------------------

    def _merged_into(self, node_id: str) -> str | None:
        row = self._conn.execute("SELECT merged_into FROM nodes WHERE id = ?", (node_id,)).fetchone()
        return row[0] if row else None

    def canonical_id(self, node_id: str) -> str:
        """The id ``node_id`` resolves to after merges (itself if not merged or unknown)."""
        seen = {node_id}
        while (parent := self._merged_into(node_id)) is not None and parent not in seen:
            node_id = parent
            seen.add(node_id)
        return node_id

    def group_ids(self, node_id: str) -> list[str]:
        """The surviving entity first, then everything merged into it, directly or through another."""
        found = [self.canonical_id(node_id)]
        for current in found:  # grows while walking
            found += [r[0] for r in self._conn.execute(
                "SELECT id FROM nodes WHERE merged_into = ? ORDER BY seq", (current,)) if r[0] not in found]
        return found

    def aliases(self, node_id: str) -> list[str]:
        """Other names: titles of the merged members, without repeats or the survivor's own title."""
        nodes = [self.get_node(i) for i in self.group_ids(node_id)]
        seen: set[str] = set()
        out: list[str] = []
        for i, node in enumerate(n for n in nodes if n is not None):
            key = normalize_for_match(node.title)
            if key not in seen and i > 0:
                out.append(node.title)
            seen.add(key)
        return out

    def _entity(self, project_id: str, node_id: str) -> NodeRow:
        node = self.get_node(node_id)
        if node is None or node.project_id != project_id:
            raise ValueError("entity not found")
        if node.type != "Entity":
            raise ValueError("only entities can be merged")
        return node

    def merge_entities(self, project_id: str, a_id: str, b_id: str, *, actor: str) -> tuple[str, str]:
        """Make two entities one. The older survives. Returns (survivor_id, merged_id)."""
        if not actor.startswith(HUMAN_ACTOR_PREFIX):
            raise PermissionError(f"only human: actors may merge entities (got {actor!r})")
        with self.transaction():
            self._entity(project_id, a_id)
            self._entity(project_id, b_id)
            a, b = self.canonical_id(a_id), self.canonical_id(b_id)
            if a == b:
                raise ValueError("already the same entity")
            if "rejected" in (self._entity(project_id, a).status, self._entity(project_id, b).status):
                raise ValueError("a rejected entity cannot be merged")
            survivor, merged = [r[0] for r in self._conn.execute(
                "SELECT id FROM nodes WHERE id IN (?, ?) ORDER BY seq", (a, b))]
            gone = self.get_node(merged)
            unreviewed_flag = (gone is not None and gone.needs_human
                               and bool(self.review_queue(project_id, only_id=merged)))
            self._conn.execute("UPDATE nodes SET merged_into = ?, updated_at = ? WHERE id = ?",
                               (survivor, _now(), merged))
            if unreviewed_flag:  # the merged record leaves the queue, so the survivor carries the flag
                self.mark_needs_human(survivor, reason="merged with a flagged entity", actor=actor)
            self._log("merge", merged, actor, {"into": survivor})
            self._log("merge", survivor, actor, {"absorbed": merged})
        return survivor, merged

    def unmerge_entity(self, project_id: str, node_id: str, *, actor: str) -> str:
        """Undo the merge of ``node_id``. Returns the entity it had been merged into."""
        if not actor.startswith(HUMAN_ACTOR_PREFIX):
            raise PermissionError(f"only human: actors may unmerge entities (got {actor!r})")
        with self.transaction():
            self._entity(project_id, node_id)
            parent = self._merged_into(node_id)
            if parent is None:
                raise ValueError("this entity is not merged into another one")
            now = _now()
            self._conn.execute("UPDATE nodes SET merged_into = NULL, updated_at = ? WHERE id = ?", (now, node_id))
            # a human just said they differ, so the same pair is never proposed again
            self._conn.execute(
                "UPDATE entity_matches SET status = 'rejected', decided_at = ? WHERE status = 'confirmed' "
                "AND ((node_id = ? AND target_id = ?) OR (node_id = ? AND target_id = ?))",
                (now, node_id, parent, parent, node_id),
            )
            self._log("unmerge", node_id, actor, {"from": parent})
        return parent

    def propose_match(
        self, project_id: str, node_id: str, target_id: str, *, session_id: str, quote: str
    ) -> str | None:
        """Record that two entities may be one. None if the pair was ever proposed, either way round."""
        with self.transaction():
            self._entity(project_id, node_id)
            self._entity(project_id, target_id)
            if node_id == target_id or self._conn.execute(
                "SELECT 1 FROM entity_matches WHERE (node_id = ? AND target_id = ?) "
                "OR (node_id = ? AND target_id = ?)", (node_id, target_id, target_id, node_id),
            ).fetchone():
                return None
            match_id = "m_" + uuid4().hex
            self._conn.execute(
                "INSERT INTO entity_matches(id, project_id, node_id, target_id, session_id, quote, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (match_id, project_id, node_id, target_id, session_id, quote, _now()),
            )
            self._log("propose_match", node_id, "system", {"match": match_id, "target": target_id})
        return match_id

    def pending_matches(self, project_id: str) -> list[MatchRow]:
        """Proposals still worth deciding, with the target resolved to its survivor."""
        rows = self._conn.execute(
            f"SELECT {_MATCH_COLS} FROM entity_matches WHERE project_id = ? AND status = 'proposed' "
            "ORDER BY created_at, rowid", (project_id,),
        ).fetchall()
        out: list[MatchRow] = []
        for r in rows:
            row = MatchRow(*r)
            target = self.canonical_id(row.target_id)
            ends = [self.get_node(row.node_id), self.get_node(target)]
            if (self._merged_into(row.node_id) is not None or target == row.node_id
                    or any(n is None or n.status == "rejected" for n in ends)):
                continue
            out.append(replace(row, target_id=target))
        return out

    def get_match(self, match_id: str) -> MatchRow | None:
        r = self._conn.execute(f"SELECT {_MATCH_COLS} FROM entity_matches WHERE id = ?", (match_id,)).fetchone()
        return MatchRow(*r) if r else None

    def set_match_status(self, match_id: str, status: str, *, actor: str) -> None:
        if not actor.startswith(HUMAN_ACTOR_PREFIX):
            raise PermissionError(f"only human: actors may decide a match (got {actor!r})")
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE entity_matches SET status = ?, decided_at = ? WHERE id = ?", (status, _now(), match_id)
            )
            if cur.rowcount == 0:
                raise ValueError(f"match {match_id!r} does not exist")
            self._log("decide_match", match_id, actor, {"status": status})

    def find_node(self, project_id: str, type: NodeType, title: str) -> NodeRow | None:
        """Oldest node of this project and type whose title matches case/whitespace/Unicode-insensitively.

        Any status matches (a rejected or superseded node stays the dedupe target, so
        re-extraction does not resurrect it as a fresh candidate).
        """
        key = normalize_for_match(title)
        rows = self._conn.execute(
            f"SELECT {_NODE_COLS} FROM nodes n WHERE n.project_id = ? AND n.type = ? ORDER BY n.seq",
            (project_id, type),
        ).fetchall()
        for r in rows:
            if normalize_for_match(r[3]) == key:
                node = _node_row(r)
                # a merged entity's name is an alias: the survivor is the record
                return self.get_node(self.canonical_id(node.id)) if type == "Entity" else node
        return None

    def find_edge(self, project_id: str, src_id: str, type: EdgeType, dst_id: str) -> EdgeRow | None:
        """The relationship as stored, or else one that means the same after merges, so that a
        re-extraction adds evidence to it and does not bring back a decided relationship as new."""
        for table in ("edges", "graph_edges"):  # fixed identifiers
            r = self._conn.execute(
                f"SELECT {_EDGE_COLS} FROM {table} WHERE project_id = ? AND src_id = ? AND type = ? AND dst_id = ? "
                "ORDER BY created_at, id LIMIT 1",
                (project_id, src_id, type, dst_id),
            ).fetchone()
            if r:
                return _edge_row(r)
        return None

    def add_provenance(self, record_id: str, provenance: list[Provenance], *, actor: str = "system") -> int:
        """Append evidence to an existing node or edge. Exact duplicate rows are skipped.

        Returns the number of rows added.
        """
        self._validate_provenance(provenance)
        with self.transaction():
            exists = self._conn.execute(
                "SELECT 1 FROM nodes WHERE id = ? UNION ALL SELECT 1 FROM edges WHERE id = ?",
                (record_id, record_id),
            ).fetchone()
            if not exists:
                raise ValueError(f"record {record_id!r} does not exist")
            have = set(
                self._conn.execute(
                    "SELECT session_id, turn_uuid, quote, extractor_run_id FROM provenance WHERE record_id = ?",
                    (record_id,),
                ).fetchall()
            )
            new: list[Provenance] = []
            for p in provenance:
                key = (p.session_id, p.turn_uuid, p.quote, p.extractor_run_id)
                if key not in have:
                    have.add(key)
                    new.append(p)
            if new:
                self._insert_provenance(record_id, new)
                self._log("add_provenance", record_id, actor, {"provenance": len(new)})
        return len(new)

    def mark_needs_human(self, node_id: str, *, reason: str, actor: str = "system") -> None:
        """Route a node to the human queue. There is deliberately no way to clear the flag here."""
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE nodes SET needs_human = 1, updated_at = ? WHERE id = ?", (_now(), node_id)
            )
            if cur.rowcount == 0:
                raise ValueError(f"node {node_id!r} does not exist")
            self._log("needs_human", node_id, actor, {"reason": reason})

    def status_history_for(self, record_id: str) -> list[StatusChange]:
        rows = self._conn.execute(
            "SELECT record_id, from_status, to_status, actor, reason, at FROM status_history "
            "WHERE record_id = ? ORDER BY id",
            (record_id,),
        ).fetchall()
        return [StatusChange(*r) for r in rows]

    # ---- retrieval -------------------------------------------------------

    def search_fts(
        self, project_id: str, query: str, *, include_history: bool = False, limit: int = 10
    ) -> list[NodeRow]:
        match = fts_query(query)
        if match is None or limit <= 0:
            return []
        # a hit on a merged entity counts for its survivor, which is what the filters apply to
        sql = (
            f"SELECT {_NODE_COLS} FROM nodes_fts JOIN nodes m ON m.seq = nodes_fts.rowid "
            "JOIN canonical_nodes c ON c.id = m.id JOIN nodes n ON n.id = c.root "
            "WHERE nodes_fts MATCH ? AND n.project_id = ?"
        )
        params: list[Any] = [match, project_id]
        if not include_history:
            sql += " AND n.status NOT IN (?, ?)"
            params += list(HIDDEN_STATUSES)
        sql += " ORDER BY bm25(nodes_fts), n.seq"
        found: dict[str, NodeRow] = {}
        for r in self._conn.execute(sql, params):
            found.setdefault(r[0], _node_row(r))  # best-ranked hit of each record
            if len(found) >= limit:
                break
        return list(found.values())

    def traverse(
        self,
        project_id: str,
        start_id: str,
        *,
        edge_types: list[EdgeType] | None = None,
        max_depth: int = 3,
    ) -> list[tuple[NodeRow, int]]:
        """Undirected walk from start_id over edges of this project.

        Returns each reachable node (excluding the start) once with its minimum
        hop distance, ordered by depth. Cycle-safe: depth is bounded and UNION
        de-duplicates (node, depth) pairs. Statuses are not filtered; callers
        label or filter by NodeRow.status.
        """
        if max_depth < 1:
            return []
        type_filter = ""
        params: list[Any] = [start_id, int(max_depth), project_id]
        if edge_types is not None:
            for t in edge_types:
                if t not in EDGE_TYPES:
                    raise ValueError(f"unknown edge type {t!r}")
            if not edge_types:
                return []
            type_filter = " AND e.type IN (" + ",".join("?" * len(edge_types)) + ")"
            params += list(edge_types)
        params += [project_id, start_id]
        sql = (
            "WITH RECURSIVE walk(id, depth) AS ("
            " SELECT ?, 0"
            " UNION"
            " SELECT CASE WHEN e.src_id = w.id THEN e.dst_id ELSE e.src_id END, w.depth + 1"
            " FROM walk w JOIN graph_edges e ON (e.src_id = w.id OR e.dst_id = w.id)"
            " WHERE w.depth < ? AND e.project_id = ?" + type_filter +
            ") "
            f"SELECT {_NODE_COLS}, MIN(walk.depth) AS d FROM walk JOIN nodes n ON n.id = walk.id"
            " WHERE n.project_id = ? AND n.id != ?"
            " GROUP BY n.id ORDER BY d, n.seq"
        )
        return [(_node_row(r[:12]), int(r[12])) for r in self._conn.execute(sql, params).fetchall()]

    # ---- ingest queue and cursor ----------------------------------------

    def enqueue_session(
        self, project_id: str, session_id: str, transcript_path: str, *, actor: str = "system"
    ) -> None:
        """Idempotent. A session already pending with the same path is left alone;
        a 'done' session is put back to 'pending' (its cursor keeps incremental ingest cheap)."""
        with self.transaction():
            cur = self._conn.execute(
                "INSERT INTO session_queue(session_id, project_id, transcript_path, state, enqueued_at) "
                "VALUES (?, ?, ?, 'pending', ?) "
                "ON CONFLICT(session_id) DO UPDATE SET state = 'pending', done_at = NULL, "
                "project_id = excluded.project_id, transcript_path = excluded.transcript_path "
                "WHERE session_queue.state != 'pending' "
                "OR session_queue.transcript_path != excluded.transcript_path "
                "OR session_queue.project_id != excluded.project_id",
                (session_id, project_id, str(transcript_path), _now()),
            )
            if cur.rowcount:
                self._log("enqueue", session_id, actor, {"project_id": project_id, "transcript_path": str(transcript_path)})

    def pending_sessions(self) -> list[QueuedSession]:
        rows = self._conn.execute(
            "SELECT session_id, project_id, transcript_path, state, enqueued_at FROM session_queue "
            "WHERE state = 'pending' ORDER BY enqueued_at, rowid"
        ).fetchall()
        return [QueuedSession(*r) for r in rows]

    def queued_session(self, session_id: str) -> QueuedSession | None:
        r = self._conn.execute(
            "SELECT session_id, project_id, transcript_path, state, enqueued_at FROM session_queue "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return QueuedSession(*r) if r else None

    def drop_session(self, session_id: str, *, reason: str, actor: str = "system") -> None:
        """Terminal state for a queued session that can never be ingested (e.g. its transcript is gone):
        marked done and logged as a ``session_dropped`` event."""
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE session_queue SET state = 'done', done_at = ? WHERE session_id = ?",
                (_now(), session_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"session {session_id!r} is not in the queue")
            self._log("session_dropped", session_id, actor, {"reason": reason})

    def mark_session_done(self, session_id: str, *, actor: str = "system") -> None:
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE session_queue SET state = 'done', done_at = ? WHERE session_id = ? AND state != 'done'",
                (_now(), session_id),
            )
            if cur.rowcount:
                self._log("session_done", session_id, actor, {})

    def get_cursor(self, session_id: str) -> int:
        row = self._conn.execute("SELECT line_no FROM ingest_cursor WHERE session_id = ?", (session_id,)).fetchone()
        return int(row[0]) if row else 0

    def set_cursor(self, session_id: str, line_no: int) -> None:
        # Not written to events: it is ingest bookkeeping, not a change to graph records.
        self._conn.execute(
            "INSERT INTO ingest_cursor(session_id, line_no) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET line_no = excluded.line_no",
            (session_id, int(line_no)),
        )

    # ---- review ----------------------------------------------------------

    def review_queue(self, project_id: str, *, only_id: str | None = None) -> list[NodeRow]:
        """Non-rejected nodes of the project that are flagged (needs_human) or unverified, and that a
        HUMAN has not acted on since they last needed attention.

        A human review decision is an event with an actor starting ``human:`` of kind ``set_status``
        (approve/reject/validate/any status change; set_status writes its status_history row and this
        event atomically). It removes the node from the queue while ``needs_human`` stays set. A text
        edit (``edit_text``) is not a decision, so an edited node stays queued until decided. New
        attention (a ``needs_human`` mark or merged ``add_provenance`` evidence) recorded after the
        last human decision puts the node back. AI/system actors never remove a node. Event ids are
        monotonic, so "after" is exact.

        ``Session`` nodes are bookkeeping stubs, not knowledge to review: they are excluded unless
        flagged (``needs_human``), because flagged items always go to the human queue.
        """
        kinds = ", ".join("?" * len(HUMAN_REVIEW_KINDS))
        rows = self._conn.execute(
            f"SELECT {_NODE_COLS} FROM nodes n WHERE n.project_id = ? AND n.status != 'rejected' AND n.merged_into IS NULL "
            "AND (n.needs_human = 1 OR n.status = 'unverified') "
            "AND (n.type != 'Session' OR n.needs_human = 1) "
            + ("AND n.id = ? " if only_id is not None else "")
            + "AND NOT EXISTS (SELECT 1 FROM events h WHERE h.record_id = n.id "
            f"  AND substr(h.actor, 1, ?) = ? AND h.kind IN ({kinds}) "
            "  AND h.id > COALESCE((SELECT MAX(a.id) FROM events a WHERE a.record_id = n.id "
            "    AND a.kind IN (?, ?)), 0)) "
            "ORDER BY n.needs_human DESC, n.seq",
            (project_id, *([only_id] if only_id is not None else []), len(HUMAN_ACTOR_PREFIX), HUMAN_ACTOR_PREFIX,
             *HUMAN_REVIEW_KINDS, *ATTENTION_KINDS),
        ).fetchall()
        return [_node_row(r) for r in rows]

    # ---- viewer reads (project-scoped, parameterized) -------------------------------------------

    def get_edge(self, edge_id: str) -> EdgeRow | None:
        row = self._conn.execute(f"SELECT {_EDGE_COLS} FROM graph_edges WHERE id = ?", (edge_id,)).fetchone()
        return _edge_row(row) if row else None

    def pending_edges(self, project_id: str, *, only_id: str | None = None) -> list[EdgeRow]:
        """Reviewable relationships awaiting a decision: status ``unverified``, not the structural
        ``MADE_IN`` type, and neither end ``rejected``. The single definition used by page and terminal."""
        rows = self._conn.execute(
            f"SELECT {_EDGE_COLS_E} FROM graph_edges e JOIN nodes s ON s.id = e.src_id "
            "JOIN nodes d ON d.id = e.dst_id WHERE e.project_id = ? AND e.status = 'unverified' "
            "AND e.type != 'MADE_IN' AND s.status != 'rejected' AND d.status != 'rejected' "
            + ("AND e.id = ? " if only_id is not None else "")
            + "ORDER BY e.created_at, e.id",
            (project_id, *([only_id] if only_id is not None else [])),
        ).fetchall()
        return [_edge_row(r) for r in rows]

    def is_pending_node(self, project_id: str, node_id: str) -> bool:
        return bool(self.review_queue(project_id, only_id=node_id))

    def is_pending_edge(self, project_id: str, edge_id: str) -> bool:
        return bool(self.pending_edges(project_id, only_id=edge_id))

    def upsert_project(self, project_id: str, name: str, root: str | None) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO projects(project_id, name, root, last_seen) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(project_id) DO UPDATE SET name = excluded.name, root = excluded.root, "
                "last_seen = excluded.last_seen",
                (project_id, name, root, _now()),
            )

    def list_projects(self) -> list[ProjectRow]:
        rows = self._conn.execute(
            "SELECT project_id, name, root, last_seen FROM projects ORDER BY last_seen DESC, project_id"
        ).fetchall()
        return [ProjectRow(*r) for r in rows]

    def latest_active_project_id(self) -> str | None:
        row = self._conn.execute("SELECT project_id FROM nodes ORDER BY updated_at DESC, seq DESC LIMIT 1").fetchone()
        return row[0] if row else None

    def project_ids_with_nodes(self) -> list[str]:
        return [r[0] for r in self._conn.execute("SELECT DISTINCT project_id FROM nodes ORDER BY project_id")]

    def project_counts(self, project_id: str) -> ProjectCounts:
        total = self._conn.execute("SELECT COUNT(*) FROM nodes WHERE project_id = ?", (project_id,)).fetchone()[0]
        return ProjectCounts(len(self.review_queue(project_id)), len(self.pending_edges(project_id)), int(total))

    def list_nodes(
        self, project_id: str, *, statuses: Collection[str] | None = None, limit: int | None = None
    ) -> list[NodeRow]:
        sql = f"SELECT {_NODE_COLS} FROM nodes n WHERE n.project_id = ? AND n.merged_into IS NULL"
        params: list[Any] = [project_id]
        if statuses is not None:
            if not statuses:
                return []
            sql += f" AND n.status IN ({', '.join('?' * len(statuses))})"
            params.extend(statuses)
        sql += " ORDER BY n.updated_at DESC, n.seq DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [_node_row(r) for r in self._conn.execute(sql, params).fetchall()]

    def list_edges_among(
        self, project_id: str, node_ids: Collection[str], *, statuses: Collection[str] | None = None
    ) -> list[EdgeRow]:
        """Edges of the project whose BOTH ends are in ``node_ids`` (the id list is chunked)."""
        wanted = set(node_ids)
        if not wanted or (statuses is not None and not statuses):
            return []
        ids = sorted(wanted)
        out: dict[str, EdgeRow] = {}
        for i in range(0, len(ids), _CHUNK):
            chunk = ids[i : i + _CHUNK]
            sql = f"SELECT {_EDGE_COLS} FROM graph_edges WHERE project_id = ? AND src_id IN ({', '.join('?' * len(chunk))})"
            params: list[Any] = [project_id, *chunk]
            if statuses is not None:
                sql += f" AND status IN ({', '.join('?' * len(statuses))})"
                params.extend(statuses)
            for r in self._conn.execute(sql, params).fetchall():
                row = _edge_row(r)
                if row.dst_id in wanted:
                    out[row.id] = row
        return sorted(out.values(), key=lambda e: (e.created_at, e.id))

    def neighbour_ids(
        self, project_id: str, node_ids: Collection[str], *, include_history: bool = False
    ) -> set[str]:
        """Nodes one hop from ``node_ids`` over non-rejected edges (the input ids themselves excluded).
        Rejected/superseded neighbour nodes are left out unless ``include_history``."""
        start = set(node_ids)
        if not start:
            return set()
        ids = sorted(start)
        found: set[str] = set()
        for i in range(0, len(ids), _CHUNK):
            chunk = ids[i : i + _CHUNK]
            marks = ", ".join("?" * len(chunk))
            rows = self._conn.execute(
                f"SELECT src_id, dst_id FROM graph_edges WHERE project_id = ? AND status != 'rejected' "
                f"AND (src_id IN ({marks}) OR dst_id IN ({marks}))",
                [project_id, *chunk, *chunk],
            ).fetchall()
            for src, dst in rows:
                found.update(x for x in (src, dst) if x not in start)
        if include_history:
            return self._existing_in_project(project_id, found)
        hidden = ", ".join("?" * len(HIDDEN_STATUSES))
        return self._existing_in_project(project_id, found, f"AND status NOT IN ({hidden})", list(HIDDEN_STATUSES))

    def _existing_in_project(
        self, project_id: str, ids: Collection[str], extra_sql: str = "", extra_params: list[Any] | None = None
    ) -> set[str]:
        out: set[str] = set()
        listed = sorted(ids)
        for i in range(0, len(listed), _CHUNK):
            chunk = listed[i : i + _CHUNK]
            rows = self._conn.execute(
                f"SELECT id FROM nodes WHERE project_id = ? AND id IN ({', '.join('?' * len(chunk))}) {extra_sql}",
                [project_id, *chunk, *(extra_params or [])],
            ).fetchall()
            out.update(r[0] for r in rows)
        return out

    def update_node_text(
        self, node_id: str, title: str, body: str, *, actor: str, project_id: str | None = None
    ) -> None:
        """Human edit of a node's title/body (the "redact" action). Only ``human:`` actors.

        The new text must be non-empty and scanner-clean (secrets are never written to the DB).
        When project_id is given, a node of another project is treated as missing. FTS is kept
        in sync by the nodes_fts_au trigger. Status and needs_human are left unchanged.
        """
        if not actor.startswith(HUMAN_ACTOR_PREFIX):
            raise PermissionError(f"only human: actors may edit node text (got {actor!r})")
        if not title.strip() or not body.strip():
            raise ValueError("title and body must be non-empty")
        if scan(title) or scan(body):
            raise ValueError("new text still contains flagged (secret/PII) content; refused")
        with self.transaction():
            sql = "SELECT title, body FROM nodes WHERE id = ?"
            params: list[Any] = [node_id]
            if project_id is not None:
                sql += " AND project_id = ?"
                params.append(project_id)
            row = self._conn.execute(sql, params).fetchone()
            if row is None:
                raise ValueError(f"node {node_id!r} does not exist in this project")
            self._conn.execute(
                "UPDATE nodes SET title = ?, body = ?, updated_at = ? WHERE id = ?",
                (title, body, _now(), node_id),
            )
            self._log("edit_text", node_id, actor, {
                "old_title": row[0], "old_body": row[1], "new_title": title, "new_body": body,
            })

    def log_review_action(
        self, record_id: str, action: str, *, actor: str, detail: dict[str, Any] | None = None
    ) -> None:
        """Audit a review-loop action that changes no record (skip, view original, quit).

        Logged as kind ``review_action``, which never removes a node from the review queue.
        """
        with self.transaction():
            exists = self._conn.execute(
                "SELECT 1 FROM nodes WHERE id = ? UNION ALL SELECT 1 FROM edges WHERE id = ?",
                (record_id, record_id),
            ).fetchone()
            if not exists:
                raise ValueError(f"record {record_id!r} does not exist")
            self._log("review_action", record_id, actor, {"action": action, **(detail or {})})

    def node_counts_by_status(self, project_id: str) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) FROM nodes WHERE project_id = ? GROUP BY status ORDER BY status",
            (project_id,),
        ).fetchall()
        return {s: int(c) for s, c in rows}

    def decisions_sharing_entity(self, project_id: str, decision_id: str) -> list[NodeRow]:
        """Other non-rejected Decisions of this project that AFFECT an Entity the given Decision AFFECTS.

        Most recently created first. Rejected AFFECTS edges do not count as sharing.
        """
        rows = self._conn.execute(
            f"SELECT DISTINCT {_NODE_COLS}, n.seq FROM nodes n "
            "JOIN graph_edges e2 ON e2.src_id = n.id AND e2.type = 'AFFECTS' AND e2.status != 'rejected' "
            "JOIN graph_edges e1 ON e1.dst_id = e2.dst_id AND e1.type = 'AFFECTS' AND e1.status != 'rejected' "
            "WHERE e1.src_id = ? AND e1.project_id = ? AND e2.project_id = ? "
            "AND n.project_id = ? AND n.type = 'Decision' AND n.status != 'rejected' AND n.id != ? "
            "AND n.merged_into IS NULL "
            "ORDER BY n.seq DESC",
            (decision_id, project_id, project_id, project_id, decision_id),
        ).fetchall()
        return [_node_row(r[:-1]) for r in rows]

    def record_label(
        self, record_id: str, label: Literal["correct", "wrong", "noise"], *, actor: str = "system",
        source: Literal["sample", "audit"] = "sample",
    ) -> None:
        """Record (or replace) a human label. ``source`` is where the record came from: a
        non-random, near-threshold 'sample' or the random weekly 'audit'."""
        if label not in LABELS:
            raise ValueError(f"unknown label {label!r}")
        if source not in ("sample", "audit"):
            raise ValueError(f"unknown label source {source!r}")
        with self.transaction():
            exists = self._conn.execute(
                "SELECT 1 FROM nodes WHERE id = ? UNION ALL SELECT 1 FROM edges WHERE id = ?",
                (record_id, record_id),
            ).fetchone()
            if not exists:
                raise ValueError(f"record {record_id!r} does not exist")
            self._conn.execute(
                "INSERT INTO labels(record_id, label, at, source) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(record_id) DO UPDATE SET label = excluded.label, at = excluded.at, "
                "source = excluded.source",
                (record_id, label, _now(), source),
            )
            self._log("label", record_id, actor, {"label": label, "source": source})

    def label_counts_by_type(self, project_id: str) -> dict[str, tuple[int, int]]:
        """Per node type in the project: (labeled 'correct' count, total labeled count). Node labels only."""
        rows = self._conn.execute(
            "SELECT n.type, SUM(CASE WHEN l.label = 'correct' THEN 1 ELSE 0 END), COUNT(*) "
            "FROM labels l JOIN nodes n ON n.id = l.record_id WHERE n.project_id = ? GROUP BY n.type",
            (project_id,),
        ).fetchall()
        return {t: (int(c), int(total)) for t, c, total in rows}

    def labeled_nodes(
        self, project_id: str, *, source: Literal["sample", "audit"] | None = None
    ) -> list[tuple[NodeRow, str]]:
        """(node, label) for every labeled node of the project (optionally only labels of one
        ``source``), oldest node first."""
        rows = self._conn.execute(
            f"SELECT {_NODE_COLS}, l.label FROM labels l JOIN nodes n ON n.id = l.record_id "
            "WHERE n.project_id = ? AND (? IS NULL OR l.source = ?) ORDER BY n.seq",
            (project_id, source, source),
        ).fetchall()
        return [(_node_row(r[:-1]), r[-1]) for r in rows]

    def unlabeled_scored_nodes(self, project_id: str) -> list[NodeRow]:
        """Nodes of the project with a computed confidence and no label, oldest first."""
        rows = self._conn.execute(
            f"SELECT {_NODE_COLS} FROM nodes n WHERE n.project_id = ? AND n.confidence IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM labels l WHERE l.record_id = n.id) ORDER BY n.seq",
            (project_id,),
        ).fetchall()
        return [_node_row(r) for r in rows]

    def auto_approved_node_ids(self, project_id: str) -> set[str]:
        """Ids of project nodes whose status_history shows a transition to ``supported`` by
        ``auto:reviewer`` with a reason starting ``auto_approved:``. History is append-only, so a
        node stays auto-approved here even if a human changed its status later."""
        rows = self._conn.execute(
            "SELECT DISTINCT n.id FROM nodes n JOIN status_history h ON h.record_id = n.id "
            "WHERE n.project_id = ? AND h.to_status = 'supported' AND h.actor = 'auto:reviewer' "
            "AND substr(h.reason, 1, 14) = 'auto_approved:'",
            (project_id,),
        ).fetchall()
        return {r[0] for r in rows}

    def get_review_fingerprint(self, node_id: str) -> str | None:
        row = self._conn.execute("SELECT fingerprint FROM review_log WHERE record_id = ?", (node_id,)).fetchone()
        return row[0] if row else None

    def record_review(self, node_id: str, fingerprint: str, *, actor: str = "system") -> None:
        with self.transaction():
            if self._conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node_id,)).fetchone() is None:
                raise ValueError(f"node {node_id!r} does not exist")
            self._conn.execute(
                "INSERT INTO review_log(record_id, fingerprint, at) VALUES (?, ?, ?) "
                "ON CONFLICT(record_id) DO UPDATE SET fingerprint = excluded.fingerprint, at = excluded.at",
                (node_id, fingerprint, _now()),
            )
            self._log("review", node_id, actor, {"fingerprint": fingerprint})

    # ---- settings overrides ---------------------------------------------

    def get_override(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM settings_override WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_override(self, key: str, value: str, *, actor: str = "system") -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO settings_override(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._log("override", key, actor, {"value": value})
