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
