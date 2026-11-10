from acki_kg.config import Settings


def test_defaults(monkeypatch):
    monkeypatch.delenv("ACKI_DB_PATH", raising=False)
    monkeypatch.delenv("ACKI_REVIEW_ENABLED", raising=False)
    s = Settings()
    assert s.review_enabled is False
    assert s.db_path.name == "acki.db"


def test_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("ACKI_DB_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("ACKI_REVIEW_ENABLED", "true")
    s = Settings()
    assert s.db_path == tmp_path / "x.db"
    assert s.review_enabled is True
