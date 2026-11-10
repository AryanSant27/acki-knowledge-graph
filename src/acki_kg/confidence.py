"""Confidence from checkable signals, and the only path to AI auto-approval (-> 'supported').

Weights sum to 1.0. Reviewer verdicts are strongest; a human confirmation in the session comes
next; corroboration (saturating at 3 turns) and per-type historical precision are small.
agrees+supports alone = 0.65 (+0.025 at default precision) < 0.85; adding confirmed_in_session
gives 0.85 + the precision term, which clears the default threshold; all signals = 1.0.
The model's self-reported extraction confidence is deliberately NOT an input.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .config import Settings
from .llm import LlmClient
from .review import review_candidate
from .store import Store

W_AGREES = 0.35
W_SUPPORTS = 0.30
W_CONFIRMED = 0.20
W_CORROBORATION = 0.10
W_TYPE_PRECISION = 0.05
CORROBORATION_SATURATION = 3
MIN_LABELS_FOR_PRECISION = 5
DEFAULT_TYPE_PRECISION = 0.5
AUTO_ACTOR = "auto:reviewer"


@dataclass(frozen=True)
class Signals:
    quote_valid: bool
    flagged: bool
    reviewer_agrees: bool
    supports_claim: bool
    confirmed_in_session: bool
    corroborating_turns: int
    type_precision: float


def compute_confidence(s: Signals) -> float | None:
    if not s.quote_valid or s.flagged:
        return None
    corr = min(max(s.corroborating_turns, 0), CORROBORATION_SATURATION) / CORROBORATION_SATURATION
    precision = min(max(s.type_precision, 0.0), 1.0)
    score = (
        W_AGREES * s.reviewer_agrees
        + W_SUPPORTS * s.supports_claim
        + W_CONFIRMED * s.confirmed_in_session
        + W_CORROBORATION * corr
        + W_TYPE_PRECISION * precision
    )
    return min(1.0, max(0.0, score))


def effective_threshold(store: Store, settings: Settings) -> float:
    """max(configured threshold, stored override); a malformed override is ignored."""
    threshold = settings.auto_approve_threshold
    raw = store.get_override("auto_approve_threshold")
    if raw is not None:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return threshold
        if math.isfinite(val):
            threshold = max(threshold, val)
    return threshold


def apply_auto_approval(store: Store, settings: Settings, node_id: str, score: float | None) -> bool:
    if not settings.review_enabled or score is None:
        return False
    node = store.get_node(node_id)
    if node is None or node.needs_human or node.status != "unverified":
        return False
    if score < effective_threshold(store, settings):
        return False
    with store.transaction():
        store.set_confidence(node_id, score, actor=AUTO_ACTOR)
        store.set_status(node_id, "supported", actor=AUTO_ACTOR, reason=f"auto_approved: score {score:.3f}")
    return True


def _type_precision(counts: dict[str, tuple[int, int]], node_type: str) -> float:
    correct, total = counts.get(node_type, (0, 0))
    return correct / total if total >= MIN_LABELS_FOR_PRECISION else DEFAULT_TYPE_PRECISION


def run_review_pass(store: Store, client: LlmClient, settings: Settings, project_id: str) -> int:
    if not settings.review_enabled:
        return 0
    counts = store.label_counts_by_type(project_id)
    approved = 0
    for node in store.review_queue(project_id):
        if node.status != "unverified" or node.needs_human or node.type == "Session":
            continue
        prov = store.provenance_for(node.id)
        quote = prov[0].quote if prov else ""
        verdict = review_candidate(
            client, title=node.title, body=node.body, quote=quote, model=settings.extractor_model
        )
        score = compute_confidence(Signals(
            quote_valid=bool(quote.strip()), flagged=node.needs_human,
            reviewer_agrees=verdict.agrees, supports_claim=verdict.supports_claim,
            confirmed_in_session=node.confirmed_in_session,
            corroborating_turns=node.corroborating_turns,
            type_precision=_type_precision(counts, node.type),
        ))
        if apply_auto_approval(store, settings, node.id, score):
            approved += 1
    return approved
