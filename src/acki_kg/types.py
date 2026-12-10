from dataclasses import dataclass
from typing import Literal, get_args

NodeType = Literal["Session", "Decision", "Observation", "Alternative", "Evidence", "Artifact", "Entity", "Task"]
EdgeType = Literal["MADE_IN", "CONSIDERED", "SUPPORTED_BY", "AFFECTS", "IMPLEMENTED_IN", "SUPERSEDES", "REFERENCES"]
Status = Literal["unverified", "supported", "validated", "rejected", "superseded"]

NODE_TYPES: tuple[str, ...] = get_args(NodeType)
EDGE_TYPES: tuple[str, ...] = get_args(EdgeType)
STATUSES: tuple[str, ...] = get_args(Status)

# Provenance session id of a record taken from a /duel: "duel:<room_id>".
DUEL_SESSION_PREFIX = "duel:"


def is_duel_session(session_id: str) -> bool:
    return session_id.startswith(DUEL_SESSION_PREFIX)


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
