import sqlite3

from acki_kg import cli, setup_cmd
from acki_kg.config import Settings


def make_settings(tmp_path):
    return Settings(db_path=tmp_path / "home" / "acki.db")


def run(settings, which=lambda name: "/bin/claude", **kw):
    lines = []
    rc = setup_cmd.run_setup(settings, which=which, out=lines.append, **kw)
    return rc, "\n".join(lines)


def test_setup_creates_db_dir_and_schema(tmp_path):
    s = make_settings(tmp_path)
    rc, text = run(s)
    assert rc == 0
    assert s.db_path.is_file()
    con = sqlite3.connect(s.db_path)
    tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    con.close()
    assert tables
    assert "acki-mcp" in text and "plugin" in text.lower()


def test_setup_warns_when_claude_missing_but_returns_zero(tmp_path):
    rc, text = run(make_settings(tmp_path), which=lambda name: None)
    assert rc == 0
    assert "claude" in text.lower() and "warning" in text.lower()


def test_setup_idempotent(tmp_path):
    s = make_settings(tmp_path)
    assert run(s)[0] == 0
    assert run(s)[0] == 0


def test_setup_returns_1_when_fts5_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_cmd, "fts5_available", lambda: False)
    s = make_settings(tmp_path)
    rc, text = run(s)
    assert rc == 1
    assert "FTS5" in text
    assert not s.db_path.exists()


def test_cli_setup_subcommand(tmp_path, monkeypatch, capsys):
    db = tmp_path / "h" / "acki.db"
    monkeypatch.setenv("ACKI_DB_PATH", str(db))
    assert cli.main(["setup"]) == 0
    assert db.is_file()
    assert "acki-mcp" in capsys.readouterr().out


def test_setup_names_only_the_supported_plugin_route(tmp_path):
    _, text = run(make_settings(tmp_path))
    assert "claude --plugin-dir <path-to-repo>/plugin" in text
    assert "marketplace" not in text.lower()
    assert "claude mcp add acki-kg -- acki-mcp" in text
