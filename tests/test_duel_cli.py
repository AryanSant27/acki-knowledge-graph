from acki_kg import cli
from acki_kg.reviewloop import review_loop
from duel_helpers import write_duel
from test_cli import env, open_store  # noqa: F401 - env is a fixture
from test_pipeline import FakeLlm


def duels(env):
    return env.tmp / "duels"


def titles(env, type_):
    with open_store(env) as s:
        return [n.title for n in s.list_nodes(env.pid) if n.type == type_]


def test_ingest_picks_up_finished_duels_once(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda s: FakeLlm())
    write_duel(duels(env), "done", workspace=str(env.work))
    write_duel(duels(env), "running", workspace=str(env.work), closed=False)
    assert cli.main(["status"]) == 0
    assert "duels waiting: 1" in capsys.readouterr().out
    assert cli.main(["ingest"]) == 0
    assert len(titles(env, "Decision")) == 1
    capsys.readouterr()
    assert cli.main(["ingest"]) == 0
    assert "nothing to ingest" in capsys.readouterr().out


def test_duel_without_workspace_needs_explicit_command(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda s: FakeLlm())
    write_duel(duels(env), "old", workspace=None)
    assert cli.main(["ingest"]) == 0
    assert "acki ingest --duel old" in capsys.readouterr().out and titles(env, "Decision") == []
    assert cli.main(["ingest", "--duel", "old"]) == 0
    assert len(titles(env, "Decision")) == 1


def test_one_bad_duel_does_not_stop_the_others(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda s: FakeLlm())
    bad = duels(env) / "aaa"
    bad.mkdir(parents=True)
    (bad / "events.ndjson").write_text("junk\n", encoding="utf-8")
    write_duel(duels(env), "bbb", workspace=str(env.work))
    assert cli.main(["ingest"]) == 1
    assert len(titles(env, "Decision")) == 1


def test_unknown_duel_and_conflicting_arguments(env, capsys):
    assert cli.main(["ingest", "--duel", "../etc"]) == 1
    assert cli.main(["ingest", "--duel", "x", "--all"]) == 2


def test_review_original_points_to_the_duel_transcript(env, monkeypatch):
    monkeypatch.setattr(cli, "make_client", lambda s: FakeLlm())
    write_duel(duels(env), "done", workspace=str(env.work))
    assert cli.main(["ingest"]) == 0
    shown, answers = [], iter(["o", "q"])
    with open_store(env) as s:
        review_loop(s, env.pid, ask=lambda _: next(answers), show=shown.append)
    assert any("transcript.md" in line for line in shown)
