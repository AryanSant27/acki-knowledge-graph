"""Evaluation, calibration and the weekly audit (spec section 12).

Human labels ("correct" = correct and useful, "wrong", "noise" = not wrong but low value) are the
source of truth about extraction quality. Nothing here calls an LLM or reads a transcript; it only
reads and writes masked, stored data through Store methods (all project-scoped).
"""
from __future__ import annotations

import math
import random
from collections.abc import Callable
from dataclasses import dataclass

from .config import Settings
from .confidence import effective_threshold
from .store import NodeRow, Store

ACTOR = "human:cli"
NEAR_BAND = 0.1
MIN_AT_THRESHOLD = 5
TARGET_PRECISION = 0.90
MAX_WRONG_RATE = 0.03
TIGHTEN_STEP = 0.05
_EPS = 1e-9


@dataclass(frozen=True)
class EvalReport:
    labeled: int
    precision_all: float | None
    precision_auto_approved: float | None
    wrong_rate_auto_approved: float | None
    suggested_threshold: float | None
    n_audit_labeled: int
    precision_auto_approved_pooled: float | None
    wrong_rate_auto_approved_pooled: float | None


def _spread(items: list[NodeRow], k: int) -> list[NodeRow]:
    """k items evenly spaced over a list (already sorted); all of them when k >= len."""
    if k <= 0:
        return []
    if k >= len(items):
        return list(items)
    return [items[(i * len(items)) // k] for i in range(k)]


def sample_for_labeling(store: Store, project_id: str, *, n: int = 25, threshold: float) -> list[NodeRow]:
    """Deterministic stratified sample of at most ``n`` unlabeled, scored nodes.

    Half of n (rounded up) comes from nodes whose confidence is within +/-0.1 of ``threshold``;
    the remaining slots are spread evenly over the other nodes sorted by score descending (slots
    the near band cannot fill also go to the spread). Labeled nodes and nodes with NULL
    confidence are excluded. The result is ordered by confidence descending.
    """
    if n <= 0:
        return []
    cands = sorted(store.unlabeled_scored_nodes(project_id), key=lambda x: (-(x.confidence or 0.0), x.id))
    near = [c for c in cands if abs((c.confidence or 0.0) - threshold) <= NEAR_BAND + _EPS]
    rest = [c for c in cands if abs((c.confidence or 0.0) - threshold) > NEAR_BAND + _EPS]
    picked_near = _spread(near, math.ceil(n / 2))
    picked_rest = _spread(rest, n - len(picked_near))
    chosen = picked_near + picked_rest
    if len(chosen) < n:  # the rest was too small: top up from unpicked near nodes
        taken = {c.id for c in chosen}
        chosen += [c for c in near if c.id not in taken][: n - len(chosen)]
    return sorted(chosen, key=lambda x: (-(x.confidence or 0.0), x.id))


def evaluation_report(store: Store, project_id: str) -> EvalReport:
    """Precision numbers over this project's labeled nodes.

    Each label has a source: 'sample' (stratified, concentrated near the threshold, so BIASED)
    or 'audit' (random auto-approved nodes, so an UNBIASED estimate of auto-approval quality).

    * labeled: number of labeled nodes (all sources).
    * precision_all: correct / labeled over all labels (BIASED, sample-influenced; None if none).
    * n_audit_labeled: labeled auto-approved nodes whose label came from the audit.
    * precision_auto_approved / wrong_rate_auto_approved (UNBIASED): correct / wrong over
      audit-origin labels of auto-approved nodes (status_history: to 'supported' by auto:reviewer,
      reason 'auto_approved:...'; still counted if a human changed the status later). None when
      there are none.
    * precision_auto_approved_pooled / wrong_rate_auto_approved_pooled (BIASED): the same over
      labels of ANY source on auto-approved nodes; shown for comparison only.
    * suggested_threshold (a calibration-by-sample search, uses ALL labels): the LOWEST t among
      the distinct confidence scores of labeled nodes (ascending) such that, among labeled nodes
      with confidence >= t, there are at least 5, the correct fraction is >= 0.90 and the wrong
      fraction is < 0.03. None if no t qualifies. Labeled NULL-confidence nodes take no part.
    """
    labeled = store.labeled_nodes(project_id)
    total = len(labeled)
    auto_ids = store.auto_approved_node_ids(project_id)
    auto_all = [(n, lab) for n, lab in labeled if n.id in auto_ids]
    auto_audit = [(n, lab) for n, lab in store.labeled_nodes(project_id, source="audit") if n.id in auto_ids]

    def frac(rows: list[tuple[NodeRow, str]], label: str) -> float | None:
        return sum(1 for _, lab in rows if lab == label) / len(rows) if rows else None

    scored = [(n.confidence, lab) for n, lab in labeled if n.confidence is not None]
    suggested: float | None = None
    for t in sorted({c for c, _ in scored}):
        above = [lab for c, lab in scored if c >= t]
        if len(above) < MIN_AT_THRESHOLD:
            break  # higher t only shrinks the set
        correct = sum(1 for lab in above if lab == "correct") / len(above)
        wrong = sum(1 for lab in above if lab == "wrong") / len(above)
        if correct >= TARGET_PRECISION and wrong < MAX_WRONG_RATE:
            suggested = t
            break
    return EvalReport(
        labeled=total,
        precision_all=frac(labeled, "correct"),
        precision_auto_approved=frac(auto_audit, "correct"),
        wrong_rate_auto_approved=frac(auto_audit, "wrong"),
        suggested_threshold=suggested,
        n_audit_labeled=len(auto_audit),
        precision_auto_approved_pooled=frac(auto_all, "correct"),
        wrong_rate_auto_approved_pooled=frac(auto_all, "wrong"),
    )


def audit_sample(
    store: Store, project_id: str, *, n: int = 5, rng: random.Random | None = None
) -> list[NodeRow]:
    """Up to ``n`` randomly chosen auto-approved nodes of the project that are not yet labeled."""
    rng = rng or random.Random()
    auto_ids = store.auto_approved_node_ids(project_id)
    labeled_ids = {node.id for node, _ in store.labeled_nodes(project_id)}
    pool = [x for x in store.unlabeled_scored_nodes(project_id) if x.id in auto_ids and x.id not in labeled_ids]
    # auto-approved nodes always carry a score; also cover any that somehow do not:
    have = {x.id for x in pool}
    for node_id in sorted(auto_ids - labeled_ids - have):
        node = store.get_node(node_id)
        if node is not None and node.project_id == project_id:
            pool.append(node)
    return rng.sample(pool, min(n, len(pool))) if n > 0 else []


SEEN_KEY = "tighten_audit_labels_seen"


def _qualifying_audit(store: Store, project_id: str, threshold: float) -> list[str]:
    """Labels ('correct'/'wrong'/'noise') of audit-origin labeled auto-approved nodes whose
    computed confidence is >= threshold (i.e. that would still be auto-approved at it)."""
    auto_ids = store.auto_approved_node_ids(project_id)
    return [lab for n, lab in store.labeled_nodes(project_id, source="audit")
            if n.id in auto_ids and n.confidence is not None and n.confidence >= threshold - _EPS]


def _seen(store: Store, project_id: str) -> int:
    try:
        return max(0, int(store.get_override(f"{SEEN_KEY}:{project_id}") or 0))
    except ValueError:
        return 0


def tighten_demanded(store: Store, settings: Settings, project_id: str) -> bool:
    """True when fresh, unbiased audit evidence says auto-approval is too loose (see tighten_threshold)."""
    labels = _qualifying_audit(store, project_id, effective_threshold(store, settings))
    if len(labels) < MIN_AT_THRESHOLD or len(labels) - _seen(store, project_id) < MIN_AT_THRESHOLD:
        return False
    return sum(1 for lab in labels if lab == "wrong") / len(labels) > MAX_WRONG_RATE


def tighten_threshold(store: Store, settings: Settings, project_id: str) -> float | None:
    """Raise the stored auto-approve threshold override when the AUDIT says auto-approval is too loose.

    Evidence is audit-origin labels (random auto-approved nodes) ONLY, restricted to nodes whose
    computed confidence is >= the current effective threshold (nodes that would no longer be
    auto-approved are not evidence against it). It acts only if at least 5 such labels exist, at
    least 5 of them are NEW since the last tightening (mark stored via set_override under
    ``tighten_audit_labels_seen:<project>``), and their wrong-rate exceeds 0.03. Then it writes
    override ``auto_approve_threshold`` = min(effective + 0.05, 1.0) rounded to 2 decimals (actor
    "system"), updates the mark to the number of audit labels qualifying at the NEW threshold,
    and returns the new value. Otherwise (including when already at 1.0) returns None and writes
    nothing. It never lowers the threshold.
    """
    if not tighten_demanded(store, settings, project_id):
        return None
    current = effective_threshold(store, settings)
    new = min(round(current + TIGHTEN_STEP, 2), 1.0)
    if new <= current:
        return None
    store.set_override("auto_approve_threshold", str(new), actor="system")
    store.set_override(f"{SEEN_KEY}:{project_id}", str(len(_qualifying_audit(store, project_id, new))),
                       actor="system")
    return new


# ---- terminal helpers used by the CLI -------------------------------------------

HELP = "labels: [c]orrect  [w]rong  [n]oise (not wrong, low value)  [s]kip  [q]uit"


def render_node(node: NodeRow, index: int | None = None, total: int | None = None) -> str:
    """Masked id/type/score/title/body only (what is stored)."""
    score = "-" if node.confidence is None else f"{node.confidence:.2f}"
    pos = f"[{index}/{total}] " if index is not None else ""
    return f"--- {pos}{node.type} {node.id}  score: {score}  status: {node.status}\ntitle: {node.title}\nbody:  {node.body}"


def label_loop(
    store: Store,
    project_id: str,
    nodes: list[NodeRow],
    *,
    ask: Callable[[str], str],
    show: Callable[[str], None],
    audit_ids: set[str] | None = None,
) -> int:
    """Interactive labeling over ``nodes``; returns how many were labeled. Nodes whose id is in
    ``audit_ids`` are recorded with source 'audit', all others with source 'sample'."""
    if not nodes:
        show("nothing to label")
        return 0
    show(f"{len(nodes)} record(s) to label. {HELP}")
    done = 0
    for i, node in enumerate(nodes, 1):
        current = store.get_node(node.id)
        if current is None or current.project_id != project_id:
            continue
        show(render_node(current, i, len(nodes)))
        while True:
            try:
                choice = ask("label [c/w/n/s/q]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                show("labeling stopped")
                return done
            if choice in ("c", "w", "n"):
                label = {"c": "correct", "w": "wrong", "n": "noise"}[choice]
                src = "audit" if current.id in (audit_ids or ()) else "sample"
                store.record_label(current.id, label, actor=ACTOR, source=src)  # type: ignore[arg-type]
                done += 1
                break
            if choice == "s":
                break
            if choice == "q":
                show("labeling stopped")
                return done
            show(HELP)
    show(f"labeled {done} record(s)")
    return done
