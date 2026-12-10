"""Choosing which existing entities the extractor is told about, so it can reuse their names."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .store import Store

MAX_OFFERED = 50
_WORD = re.compile(r"\w{3,}", re.UNICODE)


@dataclass(frozen=True)
class KnownEntity:
    node_id: str
    title: str
    body: str
    aliases: tuple[str, ...]


def load_known(store: Store, project_id: str) -> list[KnownEntity]:
    """Surviving entities that may be shown to the model, most recently updated first."""
    known: list[KnownEntity] = []
    for node in store.list_nodes(project_id):
        if node.type != "Entity" or node.status == "rejected":
            continue
        group = [store.get_node(i) for i in store.group_ids(node.id)]
        if any(member is not None and member.needs_human for member in group):
            continue  # flagged content is never sent anywhere
        known.append(KnownEntity(node.id, node.title, node.body, tuple(store.aliases(node.id))))
    return known


def _words(text: str) -> set[str]:
    return {w.casefold() for w in _WORD.findall(text)}


def select_known(known: list[KnownEntity], text: str, limit: int = MAX_OFFERED) -> list[KnownEntity]:
    """Those sharing a word with ``text`` first, then the rest in the order given."""
    wanted = _words(text)
    shares = [bool(wanted & _words(" ".join((e.title, *e.aliases)))) for e in known]
    ordered = [e for e, hit in zip(known, shares) if hit] + [e for e, hit in zip(known, shares) if not hit]
    return ordered[:limit]
