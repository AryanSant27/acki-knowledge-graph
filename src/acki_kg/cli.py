"""``acki`` command line: ingest, status, review, eval, enqueue, setup.

Import discipline: this module imports no LLM-related module at import time. ``enqueue`` (run by
the Claude Code ``SessionEnd`` hook) only appends to the queue and must never construct an LLM
client; the pipeline, reviewer and client are imported lazily inside ``ingest``. The LLM client is
obtained ONLY through the module-level ``make_client`` factory, and only when a session actually
needs ingesting. Nothing but an explicit ``acki ingest`` drains the queue.

Output hygiene: everything printed from the store is masked text; the unmasked original is shown
only by the review loop's explicit ``o`` action.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Settings, get_settings
from .project import Project, resolve_project
from .store import Store
from .types import DUEL_SESSION_PREFIX, is_duel_session, to_utc

if TYPE_CHECKING:  # pragma: no cover
    from .duel import Duel
    from .llm import LlmClient

log = logging.getLogger("acki_kg.cli")
ACTOR = "cli"
LAST_INGEST_AT = "last_ingest_at"
LAST_INGEST_SUMMARY = "last_ingest_summary"


def make_client(settings: Settings) -> LlmClient:
    """The only place the CLI builds an LLM client (tests replace this)."""
    from .llm import ClaudeCliClient

    return ClaudeCliClient()


def _open_store(settings: Settings) -> Store:
    path = Path(settings.db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(path)


# ---- enqueue -------------------------------------------------------------------

def _cmd_enqueue(settings: Settings) -> int:
    """SessionEnd hook entry point. Always exits 0: a hook must never break a Claude Code session."""
    if os.environ.get("ACKI_INTERNAL") == "1":
        return 0  # the extractor's own `claude -p` runs are never ingested
    try:
        # Claude Code sends UTF-8 JSON; Windows text stdin would decode it as cp1252 (mojibake paths).
        raw = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(raw) if raw.strip() else None
        if not isinstance(data, dict):
            raise ValueError("hook input is not a JSON object")
        fields = {}
        for key in ("session_id", "transcript_path", "cwd"):
            value = data.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"hook input lacks a non-empty string {key!r}")
            fields[key] = value
        project = resolve_project(fields["cwd"])
        with _open_store(settings) as store:
            store.enqueue_session(project.project_id, fields["session_id"], fields["transcript_path"], actor="hook")
    except Exception as exc:  # noqa: BLE001 - deliberately swallowed, logged to stderr only
        log.warning("acki enqueue: ignored hook input (%s: %s)", type(exc).__name__, exc)
    return 0


# ---- ingest --------------------------------------------------------------------

@dataclass
class _Job:
    session_id: str
    project: Project
    transcript_path: Path


class _CountingClient:
    def __init__(self, inner: LlmClient) -> None:
        self._inner = inner
        self.calls = 0

    def complete(self, prompt: str, *, system: str, model: str) -> str:
        self.calls += 1
        return self._inner.complete(prompt, system=system, model=model)


def _project_for_transcript(path: Path) -> tuple[str, Project]:
    from .reader import read_session_meta

    meta = read_session_meta(path)
    if not meta.cwd:
        raise ValueError(f"transcript {path} records no cwd; cannot resolve its project")
    return meta.session_id or path.stem, resolve_project(meta.cwd)


def _job_from_queue(store: Store, session_id: str) -> _Job:
    q = store.queued_session(session_id)
    assert q is not None
    path = Path(q.transcript_path)
    return _Job(q.session_id, Project(q.project_id, path.parent, q.project_id), path)


def _record_project(store: Store, job: _Job) -> None:
    """Remember the readable name and root of the session's project (id stays the queued one).

    The queue row carries only the project id; the transcript records the session's cwd, from which
    the real name and root come. A transcript without a usable cwd just leaves the id unnamed."""
    from .reader import read_session_meta

    try:
        meta = read_session_meta(job.transcript_path)
        real = resolve_project(meta.cwd) if meta.cwd else None
    except Exception as exc:  # noqa: BLE001 - naming a project must never fail an ingest
        log.warning("could not resolve project name for %s (%s)", job.session_id, type(exc).__name__)
        return
    if real is not None:
        store.upsert_project(job.project.project_id, real.name, str(real.root))


def _enqueue_found(store: Store, path: Path) -> str:
    sid, project = _project_for_transcript(path)
    store.enqueue_session(project.project_id, sid, str(path), actor=ACTOR)
    return sid


def _seen(store: Store, session_id: str) -> bool:
    return store.queued_session(session_id) is not None or store.get_cursor(session_id) != 0


def _backfill(store: Store, settings: Settings) -> int:
    """Queue every transcript under the Claude projects dir whose session was never seen. Returns count."""
    base = Path(settings.claude_projects_dir)
    if not base.is_dir():
        return 0
    added = 0
    for path in sorted(base.glob("*/*.jsonl")):
        if _seen(store, path.stem):
            continue
        try:
            sid, project = _project_for_transcript(path)
            if sid != path.stem and _seen(store, sid):
                continue
            store.enqueue_session(project.project_id, sid, str(path), actor=ACTOR)
        except Exception as exc:  # noqa: BLE001 - one unreadable transcript must not stop backfill
            log.warning("backfill: skipped %s (%s: %s)", path, type(exc).__name__, exc)
            print(f"  skipped {path.name}: {type(exc).__name__}")
            continue
        added += 1
    return added


def _fill_conversation_times(store: Store, settings: Settings) -> int:
    """Date sources ingested before times were recorded, from transcripts and duels that still exist."""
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
        except (OSError, ValueError, DuelError) as exc:
            log.warning("could not date records of %s (%s)", sid, type(exc).__name__)
            continue
        for turn in turns:
            if times.get(turn):
                filled += store.set_said_at(sid, turn, times[turn])
    return filled


def _started_at(store: Store, session_id: str) -> str:
    """First timestamp of a queued session; sessions without a readable one sort last."""
    from .reader import read_session_meta

    queued = store.queued_session(session_id)
    try:
        return to_utc(read_session_meta(Path(queued.transcript_path)).first_ts) or "9999"
    except (OSError, ValueError):
        return "9999"


def _cmd_ingest(settings: Settings, session_id: str | None, backfill_all: bool) -> int:
    with _open_store(settings) as store:
        _fill_conversation_times(store, settings)
        if session_id:
            q = store.queued_session(session_id)
            if q is None:
                from .reviewloop import search_claude_projects

                path = search_claude_projects(session_id, Path(settings.claude_projects_dir))
                if path is None:
                    print(f"session {session_id}: not queued and no transcript found under "
                          f"{settings.claude_projects_dir}")
                    return 1
                try:
                    session_id = _enqueue_found(store, path)
                except Exception as exc:  # noqa: BLE001
                    print(f"session {session_id}: FAILED to read transcript ({type(exc).__name__}: {exc})")
                    return 1
            ids = [session_id]
        else:
            if backfill_all:
                n = _backfill(store, settings)
                print(f"backfill: queued {n} session(s) never ingested")
            ids = [q.session_id for q in store.pending_sessions()]
            ids.sort(key=lambda sid: _started_at(store, sid))  # oldest conversation first

        waiting, bad = ([], []) if session_id else _waiting_duels(store, settings)
        if not ids and not waiting and not bad:
            print("queue is empty; nothing to ingest")
            return 0
        code = _run_jobs(store, settings, ids) if ids else 0
        return max(code, _run_duels(store, settings, waiting, bad))


def _run_jobs(store: Store, settings: Settings, ids: list[str]) -> int:
    from . import confidence
    from .pipeline import ingest_session

    from .reviewloop import search_claude_projects

    client: _CountingClient | None = None
    client_error: Exception | None = None  # make_client is attempted at most once per run
    ok = failed = dropped = nodes = edges = calls = 0
    for sid in ids:
        job = _job_from_queue(store, sid)
        if not job.transcript_path.is_file():
            found = search_claude_projects(job.session_id, Path(settings.claude_projects_dir))
            if found is None:
                # Claude Code prunes old transcripts: give the session a terminal state, not a failure.
                store.drop_session(job.session_id, reason="transcript_missing", actor=ACTOR)
                dropped += 1
                print(f"{sid}: dropped (transcript gone)")
                continue
            store.enqueue_session(job.project.project_id, job.session_id, str(found), actor=ACTOR)
            job.transcript_path = found
        _record_project(store, job)
        before = client.calls if client is not None else 0
        try:
            if client is None:
                if client_error is not None:
                    raise client_error
                try:
                    client = _CountingClient(make_client(settings))
                except Exception as exc:
                    client_error = exc
                    raise
                before = 0
            rep = ingest_session(store, client, settings, transcript_path=job.transcript_path, project=job.project)
            approved = 0
            if settings.review_enabled:
                approved = confidence.run_review_pass(store, client, settings, job.project.project_id)
            store.mark_session_done(job.session_id, actor=ACTOR)
        except Exception as exc:  # noqa: BLE001 - M1: one session's failure never stops the run
            failed += 1
            used = (client.calls - before) if client is not None else 0
            calls += used
            log.warning("ingest of %s failed: %s: %s", sid, type(exc).__name__, exc)
            print(f"{sid}: FAILED ({type(exc).__name__}: {str(exc)[:200]}); left queued")
            continue
        ok += 1
        used = client.calls - before
        calls += used
        nodes += rep.nodes_created
        edges += rep.edges_created
        extra = f", auto-approved {approved}" if settings.review_enabled else ""
        note = " (unchanged)" if rep.skipped_unchanged else ""
        print(f"{sid}: ok{note} - nodes +{rep.nodes_created}, edges +{rep.edges_created}, "
              f"rejected (no quote) {rep.rejected_no_quote}, flagged {rep.flagged_records}, "
              f"llm calls {used}{extra}")

    drop_note = f", {dropped} dropped (transcript gone)" if dropped else ""
    summary = f"{ok} ok, {failed} failed{drop_note}; nodes +{nodes}, edges +{edges}; llm calls {calls}"
    print(f"ingest: {summary}")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store.set_override(LAST_INGEST_AT, now, actor=ACTOR)
    store.set_override(LAST_INGEST_SUMMARY, summary, actor=ACTOR)
    return 1 if failed else 0


# ---- duels ---------------------------------------------------------------------

def _waiting_duels(store: Store, settings: Settings) -> tuple[list[Duel], list[str]]:
    """(finished duels not yet ingested, names of unreadable ones)."""
    from .duel import DuelError, list_duel_dirs, read_duel

    waiting: list[Duel] = []
    bad: list[str] = []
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
    waiting.sort(key=lambda d: d.opened_at or "9999")
    return waiting, bad


def _ingest_one_duel(store: Store, settings: Settings, duel: Duel, project: Project, *,
                     explicit: bool) -> bool:
    from . import confidence
    from .duel import ingest_duel

    try:
        client = make_client(settings)
        rep = ingest_duel(store, client, settings, duel=duel, project=project, allow_unfinished=explicit)
        store.upsert_project(project.project_id, project.name, str(project.root))
        if settings.review_enabled:
            confidence.run_review_pass(store, client, settings, project.project_id)
    except Exception as exc:  # noqa: BLE001 - one duel's failure never stops the run
        log.warning("ingest of duel %s failed: %s: %s", duel.room_id, type(exc).__name__, exc)
        print(f"duel {duel.room_id}: FAILED ({type(exc).__name__}: {str(exc)[:200]}); will retry next time")
        return False
    note = " (unchanged)" if rep.skipped_unchanged else ""
    print(f"duel {duel.room_id}: ok{note} - nodes +{rep.nodes_created}, edges +{rep.edges_created}, "
          f"llm calls {rep.llm_calls}")
    return True


def _run_duels(store: Store, settings: Settings, waiting: list[Duel], bad: list[str]) -> int:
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


# ---- status --------------------------------------------------------------------

def _cmd_status(settings: Settings) -> int:
    project = resolve_project(Path.cwd())
    with _open_store(settings) as store:
        pid = project.project_id
        store.upsert_project(pid, project.name, str(project.root))
        print(f"project: {project.name} ({pid})")
        print(f"queue: {len(store.pending_sessions())} pending session(s)")
        print(f"duels waiting: {len(_waiting_duels(store, settings)[0])}")
        at = store.get_override(LAST_INGEST_AT)
        if at is None:
            print("last ingest: never")
        else:
            print(f"last ingest: {at} - {store.get_override(LAST_INGEST_SUMMARY) or ''}")
        counts = store.node_counts_by_status(pid)
        total = sum(counts.values())
        detail = ", ".join(f"{s}: {c}" for s, c in counts.items()) or "none"
        print(f"records: {total} ({detail})")
        print(f"review backlog: {len(store.review_queue(pid))}")
        print(f"pending relationships: {len(store.pending_edges(pid))}")
        print(f"proposed matches: {len(store.pending_matches(pid))}")
        from .evaluation import audit_sample

        due = len(audit_sample(store, pid, n=5))
        if due > 0:
            print(f"{due} auto-approved records due for spot-check (run `acki eval label`)")
    return 0


# ---- entities ------------------------------------------------------------------

def _cmd_entities(settings: Settings, args: argparse.Namespace) -> int:
    from . import review_actions

    pid = resolve_project(Path.cwd()).project_id
    with _open_store(settings) as store:
        if args.entities_command == "list":
            found = [n for n in store.list_nodes(pid) if n.type == "Entity" and n.status != "rejected"]
            if not found:
                print("no entities in this project")
            for node in sorted(found, key=lambda n: n.title.casefold()):
                print(f"{node.id}  {node.title}")
                others = [store.get_node(i) for i in store.group_ids(node.id)[1:]]
                if others:
                    print("    also known as: " + ", ".join(f"{o.title} [{o.id}]" for o in others if o))
            return 0
        if args.entities_command == "merge":
            result = review_actions.merge(store, pid, args.first, args.second, actor="human:cli")
        else:
            result = review_actions.unmerge(store, pid, args.id, actor="human:cli")
        print(result.message)
        return 0 if result.ok else 1


# ---- review --------------------------------------------------------------------

def _cmd_review(settings: Settings) -> int:
    from .reviewloop import review_loop

    project = resolve_project(Path.cwd())
    with _open_store(settings) as store:
        review_loop(store, project.project_id, ask=input, show=print,
                    projects_dir=Path(settings.claude_projects_dir))
    return 0


# ---- eval ----------------------------------------------------------------------

def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def _cmd_eval(settings: Settings, args: argparse.Namespace) -> int:
    from . import evaluation
    from .confidence import effective_threshold

    project = resolve_project(Path.cwd())
    pid = project.project_id
    with _open_store(settings) as store:
        threshold = effective_threshold(store, settings)
        if args.eval_command == "sample":
            nodes = evaluation.sample_for_labeling(store, pid, n=args.n, threshold=threshold)
            print(f"{len(nodes)} record(s) sampled for labeling (threshold {threshold:.2f}); nothing was labeled")
            for i, node in enumerate(nodes, 1):
                print(evaluation.render_node(node, i, len(nodes)))
            return 0
        if args.eval_command == "label":
            nodes = evaluation.sample_for_labeling(store, pid, n=args.n, threshold=threshold)
            seen = {n.id for n in nodes}
            audit = [n for n in evaluation.audit_sample(store, pid, n=5) if n.id not in seen]
            evaluation.label_loop(store, pid, nodes + audit, ask=input, show=print,
                                  audit_ids={n.id for n in audit})
            return 0
        report = evaluation.evaluation_report(store, pid)
        print(f"labeled: {report.labeled}")
        print(f"precision (all labeled): {_fmt(report.precision_all)}")
        print(f"precision (auto-approved, audit; {report.n_audit_labeled} labeled): "
              f"{_fmt(report.precision_auto_approved)}")
        print(f"wrong rate (auto-approved, audit): {_fmt(report.wrong_rate_auto_approved)}")
        print(f"auto-approved incl. biased sample labels: precision "
              f"{_fmt(report.precision_auto_approved_pooled)}, wrong rate "
              f"{_fmt(report.wrong_rate_auto_approved_pooled)}")
        print(f"current threshold: {threshold:.2f}")
        print(f"suggested threshold: {_fmt(report.suggested_threshold)}")
        demanded = evaluation.tighten_demanded(store, settings, pid)
        new = evaluation.tighten_threshold(store, settings, pid)
        if new is not None:
            print(f"audited wrong rate is above 3%: raised auto-approve threshold to {new}")
        elif demanded:
            print("audit looks bad but the threshold is already at the maximum (1.0)")
    return 0


# ---- entry point ---------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="acki", description="Local knowledge graph from Claude Code sessions.")
    sub = p.add_subparsers(dest="command", required=True)
    ing = sub.add_parser("ingest", help="ingest queued sessions (or one session, or backfill with --all)")
    ing.add_argument("session_id", nargs="?", help="ingest only this session")
    ing.add_argument("--all", action="store_true", help="also backfill sessions never ingested")
    ing.add_argument("--duel", metavar="ROOM_ID", help="ingest one recorded /duel session")
    sub.add_parser("status", help="queue length, last run, record counts, review backlog")
    sub.add_parser("review", help="terminal review queue for the current project")
    ev = sub.add_parser("eval", help="sample, label and report extraction quality")
    evsub = ev.add_subparsers(dest="eval_command", required=True)
    for name, text in (("sample", "print a stratified sample of records to label (labels nothing)"),
                       ("label", "interactively label sampled and due-for-spot-check records")):
        sp = evsub.add_parser(name, help=text)
        sp.add_argument("--n", type=int, default=25, help="sample size (default 25)")
    evsub.add_parser("report", help="precision report; tightens the threshold if the audit demands it")
    ent = sub.add_parser("entities", help="list, merge and unmerge entities")
    entsub = ent.add_subparsers(dest="entities_command", required=True)
    entsub.add_parser("list", help="entities of this project and their other names")
    mg = entsub.add_parser("merge", help="say that two entities are the same thing")
    mg.add_argument("first")
    mg.add_argument("second")
    um = entsub.add_parser("unmerge", help="undo a merge")
    um.add_argument("id", help="the entity that was merged away")
    vw = sub.add_parser("view", help="open the local graph viewer in your browser")
    vw.add_argument("--port", type=int, default=None, help="port to listen on (default: a free one)")
    vw.add_argument("--no-open", action="store_true", help="do not open the browser")
    vw.add_argument("--idle-timeout", type=int, default=60, help="stop after N idle minutes (0 = never; default 60)")
    sub.add_parser("setup", help="create the database and print plugin install instructions")
    sub.add_parser("enqueue", help="SessionEnd hook: queue the session from hook JSON on stdin")
    return p


def main(argv: list[str] | None = None) -> int:
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    args = _parser().parse_args(argv)
    if args.command == "enqueue":
        if os.environ.get("ACKI_INTERNAL") == "1":
            return 0
        try:
            settings = get_settings()
        except Exception as exc:  # noqa: BLE001 - hook must never fail
            log.warning("acki enqueue: bad settings (%s)", exc)
            return 0
        return _cmd_enqueue(settings)
    settings = get_settings()
    if args.command == "view":
        from .viewer.server import run_view

        return run_view(settings, port=args.port, open_browser=not args.no_open, idle_timeout_min=args.idle_timeout)
    if args.command == "ingest":
        if sum(bool(x) for x in (args.session_id, args.all, args.duel)) > 1:
            print("use only one of: a session id, --all, --duel")
            return 2
        if args.duel:
            return _cmd_ingest_duel(settings, args.duel)
        return _cmd_ingest(settings, args.session_id, args.all)
    if args.command == "setup":
        from .setup_cmd import run_setup

        return run_setup(settings)
    if args.command == "status":
        return _cmd_status(settings)
    if args.command == "review":
        return _cmd_review(settings)
    if args.command == "entities":
        return _cmd_entities(settings, args)
    if args.command == "eval":
        return _cmd_eval(settings, args)
    return 2  # pragma: no cover - argparse rejects unknown commands


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
