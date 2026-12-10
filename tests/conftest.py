import pytest


@pytest.fixture(autouse=True)
def _no_real_duels(tmp_path, monkeypatch):
    """No test may read the developer's own ~/.collab/sessions."""
    monkeypatch.setenv("ACKI_DUEL_SESSIONS_DIR", str(tmp_path / "duels"))
