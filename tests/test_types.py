from acki_kg.types import EDGE_TYPES, NODE_TYPES, STATUSES


def test_node_types():
    assert NODE_TYPES == ("Session", "Decision", "Observation", "Alternative", "Evidence", "Artifact", "Entity", "Task")


def test_edge_types():
    assert EDGE_TYPES == ("MADE_IN", "CONSIDERED", "SUPPORTED_BY", "AFFECTS", "IMPLEMENTED_IN", "SUPERSEDES", "REFERENCES")


def test_statuses():
    assert STATUSES == ("unverified", "supported", "validated", "rejected", "superseded")
