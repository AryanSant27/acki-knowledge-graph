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


import pytest
from pydantic import ValidationError


@pytest.mark.parametrize("bad", ["nan", "NaN", "-1", "2", "inf", "-inf", "1.0001", "-0.01"])
def test_auto_approve_threshold_rejects_bad_env_values(monkeypatch, bad):
    monkeypatch.setenv("ACKI_AUTO_APPROVE_THRESHOLD", bad)
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("bad", [float("nan"), -1.0, 2.0, float("inf"), float("-inf")])
def test_auto_approve_threshold_rejects_bad_direct_values(bad):
    with pytest.raises(ValidationError):
        Settings(auto_approve_threshold=bad)


@pytest.mark.parametrize("ok", ["0", "1", "0.5"])
def test_auto_approve_threshold_accepts_unit_interval(monkeypatch, ok):
    monkeypatch.setenv("ACKI_AUTO_APPROVE_THRESHOLD", ok)
    assert Settings().auto_approve_threshold == float(ok)
