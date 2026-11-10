from dataclasses import dataclass
from typing import Literal, get_args

NodeType = Literal["decision", "convention", "constraint", "fact", "pitfall", "task", "question", "entity"]
EdgeType = Literal["supersedes", "depends_on", "relates_to", "contradicts", "derived_from"]
Status = Literal["active", "superseded", "pending_review", "rejected"]

NODE_TYPES: tuple[str, ...] = get_args(NodeType)
EDGE_TYPES: tuple[str, ...] = get_args(EdgeType)
STATUSES: tuple[str, ...] = get_args(Status)


@dataclass(frozen=True)
class Turn:
    uuid: str
    session_id: str
    role: Literal["user", "assistant"]
    text: str
    timestamp: str
    cwd: str
    line_no: int


@dataclass(frozen=True)
class Provenance:
    session_id: str
    turn_uuid: str
    quote: str
    extractor_run_id: str | None = None
