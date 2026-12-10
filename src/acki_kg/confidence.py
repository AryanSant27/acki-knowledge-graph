"""Confidence from checkable signals, and the only path to AI auto-approval (-> 'supported').

Weights sum to 1.0. Reviewer verdicts are strongest; a human confirmation in the session comes
next; corroboration (saturating at 3 turns) and per-type historical precision are small.
agrees+supports alone = 0.65 (+0.025 at default precision) < 0.85; adding confirmed_in_session
gives 0.85 + the precision term (exactly 0.85 at precision 0.0; scores are rounded to 6 decimals
to avoid float dust), which clears the default threshold; all signals = 1.0.
Every scored node's score is stored in nodes.confidence; the extractor's value is never stored.
The model's self-reported extraction confidence is deliberately NOT an input.
"""
from __future__ import annotations

import hashlib
import logging
import math
from dataclasses import dataclass

from .config import Settings
from .llm import LlmClient
from .review import review_candidate
from .store import Store
from .types import is_duel_session

W_AGREES = 0.35
W_SUPPORTS = 0.30
W_CONFIRMED = 0.20
W_CORROBORATION = 0.10
W_TYPE_PRECISION = 0.05
CORROBORATION_SATURATION = 3
MIN_LABELS_FOR_PRECISION = 5
DEFAULT_TYPE_PRECISION = 0.5
AUTO_ACTOR = "auto:reviewer"
MAX_CONSECUTIVE_OUTAGES = 3

log = logging.getLogger(__name__)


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
    return round(min(1.0, max(0.0, score)), 6)


def _unit(val: object) -> float | None:
    """``val`` as a finite float within [0, 1], else None."""
    try:
        f = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and 0.0 <= f <= 1.0 else None


def effective_threshold(store: Store, settings: Settings) -> float:
    """max(configured threshold, stored override).

    A malformed, non-finite or out-of-range override is ignored. A configured threshold that is
    not a finite number in [0, 1] (only possible if validation was bypassed) yields 1.0, the
    strictest value; apply_auto_approval refuses to approve anything in that case.
    """
    base = _unit(settings.auto_approve_threshold)
    threshold = 1.0 if base is None else base
    raw = store.get_override("auto_approve_threshold")
    if raw is not None:
        val = _unit(raw)
        if val is not None:
            threshold = max(threshold, val)
    return threshold


def apply_auto_approval(store: Store, settings: Settings, node_id: str, score: float | None) -> bool:
    if not settings.review_enabled or score is None:
        return False
    if _unit(settings.auto_approve_threshold) is None or _unit(score) is None:
        return False  # fail closed on a bad threshold or a non-finite/out-of-range score
    node = store.get_node(node_id)
    if node is None or node.needs_human or node.status != "unverified":
        return False
    if any(is_duel_session(p.session_id) for p in store.provenance_for(node_id)):
        return False  # two agents agreeing is not a review
    if not score >= effective_threshold(store, settings):
        return False
    with store.transaction():
        store.set_confidence(node_id, score, actor=AUTO_ACTOR)
        store.set_status(node_id, "supported", actor=AUTO_ACTOR, reason=f"auto_approved: score {score:.3f}")
    return True


def _type_precision(counts: dict[str, tuple[int, int]], node_type: str) -> float:
    correct, total = counts.get(node_type, (0, 0))
    return correct / total if total >= MIN_LABELS_FOR_PRECISION else DEFAULT_TYPE_PRECISION


def _fingerprint(store: Store, node) -> str:
    """Hash of everything the reviewer's verdict depends on: title, body, all quotes, stored signals."""
    parts = [node.title, node.body, *(p.quote for p in store.provenance_for(node.id)),
             str(int(node.confirmed_in_session)), str(node.corroborating_turns)]
    return hashlib.sha256(chr(31).join(parts).encode("utf-8")).hexdigest()


def run_review_pass(store: Store, client: LlmClient, settings: Settings, project_id: str) -> int:
    if not settings.review_enabled:
        return 0
    counts = store.label_counts_by_type(project_id)
    approved = 0
    reviewed = 0
    outages = 0
    for node in store.review_queue(project_id):  # oldest first
        if node.status != "unverified" or node.needs_human or node.type == "Session":
            continue
        fp = _fingerprint(store, node)
        if store.get_review_fingerprint(node.id) == fp:
            continue  # evidence unchanged since the last review: never re-ask
        if reviewed >= settings.review_max_per_pass:
            break
        reviewed += 1
        prov = store.provenance_for(node.id)
        quote = prov[0].quote if prov else ""
        verdict = review_candidate(
            client, title=node.title, body=node.body, quote=quote, model=settings.extractor_model
        )
        if verdict is None:
            # Reviewer unreachable: not a "no". Store neither a score nor a fingerprint, so the
            # node is reviewed again on a later pass.
            outages += 1
            log.warning("reviewer unavailable for %s; skipped, will retry on a later pass", node.id)
            if outages >= MAX_CONSECUTIVE_OUTAGES:
                log.warning("stopping review pass after %d consecutive reviewer failures", outages)
                break
            continue
        outages = 0
        score = compute_confidence(Signals(
            quote_valid=bool(quote.strip()), flagged=node.needs_human,
            reviewer_agrees=verdict.agrees, supports_claim=verdict.supports_claim,
            confirmed_in_session=node.confirmed_in_session,
            corroborating_turns=node.corroborating_turns,
            type_precision=_type_precision(counts, node.type),
        ))
        with store.transaction():
            if score is not None:
                store.set_confidence(node.id, score, actor=AUTO_ACTOR)
            store.record_review(node.id, fp, actor=AUTO_ACTOR)
        if apply_auto_approval(store, settings, node.id, score):
            approved += 1
    return approved
