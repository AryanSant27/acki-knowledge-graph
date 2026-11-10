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

    * labeled: number of labeled nodes.
    * precision_all: correct / labeled (None when nothing is labeled).
    * precision_auto_approved / wrong_rate_auto_approved: correct / wrong over labeled nodes that
      were auto-approved (status_history: to 'supported' by auto:reviewer, reason 'auto_approved:...';
      still counted if a human changed the status later); None when there are none.
    * suggested_threshold: the LOWEST t among the distinct confidence scores of labeled nodes
      (ascending) such that, among labeled nodes with confidence >= t, there are at least 5, the
      correct fraction is >= 0.90 and the wrong fraction is < 0.03. None if no t qualifies.
      Labeled nodes with NULL confidence take no part in this search.
    """
    labeled = store.labeled_nodes(project_id)
    total = len(labeled)
    auto_ids = store.auto_approved_node_ids(project_id)
    auto = [(n, lab) for n, lab in labeled if n.id in auto_ids]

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
        precision_auto_approved=frac(auto, "correct"),
        wrong_rate_auto_approved=frac(auto, "wrong"),
        suggested_threshold=suggested,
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


def tighten_threshold(store: Store, settings: Settings, project_id: str) -> float | None:
    """Raise the stored auto-approve threshold override when the audit says auto-approval is too loose.

    Looks at labeled auto-approved nodes: if there are at least 5 and their wrong-rate exceeds
    0.03, writes override ``auto_approve_threshold`` = min(effective + 0.05, 1.0) rounded to 2
    decimals (actor "system") and returns it. Otherwise (including when the threshold is already
    1.0) returns None and writes nothing. It never lowers the threshold.
    """
    labeled = store.labeled_nodes(project_id)
    auto_ids = store.auto_approved_node_ids(project_id)
    audited = [lab for n, lab in labeled if n.id in auto_ids]
    if len(audited) < MIN_AT_THRESHOLD:
        return None
    if sum(1 for lab in audited if lab == "wrong") / len(audited) <= MAX_WRONG_RATE:
        return None
    current = effective_threshold(store, settings)
    new = min(round(current + TIGHTEN_STEP, 2), 1.0)
    if new <= current:
        return None
    store.set_override("auto_approve_threshold", str(new), actor="system")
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
) -> int:
    """Interactive labeling over ``nodes``; returns how many were labeled."""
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
                store.record_label(current.id, label, actor=ACTOR)  # type: ignore[arg-type]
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
