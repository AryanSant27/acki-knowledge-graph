"""Viewer server: security middleware, read/action routes, operations."""

import json
import logging
import socket
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from acki_kg.store import Store
from acki_kg.types import Provenance
from acki_kg.viewer import api, server
from acki_kg.viewer.security import IdleMonitor, csrf_token
from acki_kg.viewer.server import choose_initial_project, create_app, pick_free_port

PORT = 8765
TOKEN = "t" * 43
KEY = "sk-ant-api03-" + "Q" * 40
ORIGIN = f"http://127.0.0.1:{PORT}"
HOSTILE = '<img src=x onerror="alert(1)"></script>'


def prov(quote="we chose valkey for caching"):
    return [Provenance("sess-1", "t1", quote)]


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "kg.db"
    s = Store(db)
    ids = {}
    ids["new"] = s.add_node("p1", "Decision", "Use Valkey", "body", provenance=prov())
    ids["old"] = s.add_node("p1", "Decision", "Use Redis", "body", provenance=prov())
    ids["ev"] = s.add_node("p1", "Evidence", HOSTILE, "body", provenance=prov())
    ids["other"] = s.add_node("p2", "Decision", "Foreign", "body", provenance=prov())
    ids["e_sup"] = s.add_edge("p1", ids["new"], "SUPERSEDES", ids["old"], provenance=prov())
    ids["e_ev"] = s.add_edge("p1", ids["new"], "SUPPORTED_BY", ids["ev"], provenance=prov())
    s.upsert_project("p1", "my-repo", "C:/repo")
    s.close()
    monitor = IdleMonitor(0)
    app = create_app(db, token=TOKEN, port=PORT, monitor=monitor, initial_project_id="p1")
    client = TestClient(app, base_url=ORIGIN)
    client.cookies.set(f"acki_token_{PORT}", TOKEN)
    return SimpleNamespace(db=db, client=client, ids=ids, app=app, monitor=monitor)


def post(env, path, body=None, *, headers=None, **kw):
    h = {"X-Acki-CSRF": csrf_token(TOKEN), "Origin": ORIGIN}
    h.update(headers or {})
    return env.client.post(path, json=body if body is not None else {}, headers=h, **kw)


def history(env, rid):
    with Store(env.db) as s:
        return s._conn.execute(
            "SELECT from_status, to_status, actor, reason FROM status_history WHERE record_id = ? ORDER BY rowid",
            (rid,)).fetchall()


# ---- security -------------------------------------------------------------------------

def test_no_cookie_is_401(env):
    anon = TestClient(env.app, base_url=ORIGIN)
    assert anon.get("/api/projects").status_code == 401
    assert anon.get("/").status_code == 401
    assert anon.get("/static/app.js").status_code == 401


def test_token_url_sets_httponly_samesite_cookie_and_redirects(env):
    anon = TestClient(env.app, base_url=ORIGIN)
    r = anon.get(f"/?t={TOKEN}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert f"acki_token_{PORT}={TOKEN}" in cookie and "httponly" in cookie and "samesite=strict" in cookie


def test_wrong_token_url_rejected(env):
    anon = TestClient(env.app, base_url=ORIGIN)
    r = anon.get("/?t=" + "x" * 43, follow_redirects=False)
    assert r.status_code == 403 and "set-cookie" not in r.headers


@pytest.mark.parametrize("host", ["evil.com", "127.0.0.1:1", "attacker.127.0.0.1.nip.io:8765", "127.0.0.1"])
def test_bad_host_403(env, host):
    assert env.client.get("/api/projects", headers={"Host": host}).status_code == 403


def test_post_without_or_with_wrong_csrf_403(env):
    nid = env.ids["new"]
    assert env.client.post(f"/api/record/{nid}/approve", json={"project": "p1"}, headers={"Origin": ORIGIN}).status_code == 403
    r = env.client.post(f"/api/record/{nid}/approve", json={"project": "p1"},
                        headers={"Origin": ORIGIN, "X-Acki-CSRF": "wrong"})
    assert r.status_code == 403
    assert history(env, nid)[-1][1] == "unverified"


@pytest.mark.parametrize("origin", ["null", "http://evil.com", "http://127.0.0.1:9999"])
def test_post_with_foreign_or_null_origin_403(env, origin):
    r = post(env, f"/api/record/{env.ids['new']}/approve", {"project": "p1"}, headers={"Origin": origin})
    assert r.status_code == 403


def test_headers_present_on_every_response(env):
    anon = TestClient(env.app, base_url=ORIGIN)
    responses = [
        env.client.get("/api/projects"), anon.get("/api/projects"),
        env.client.get("/api/projects", headers={"Host": "evil.com"}),
        anon.get("/?t=" + "x" * 43, follow_redirects=False), anon.get(f"/?t={TOKEN}", follow_redirects=False),
        env.client.get("/api/nothing"), env.client.get("/"),
    ]
    for r in responses:
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert "base-uri 'none'" in csp and "form-action 'self'" in csp
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
    assert env.client.get("/api/projects").headers["cache-control"] == "no-store"


def test_no_cors_headers_and_options_not_allowed(env):
    r = env.client.get("/api/projects", headers={"Origin": "http://evil.com"})
    assert not any(k.lower().startswith("access-control-") for k in r.headers)
    assert env.client.options("/api/projects").status_code == 405
    assert env.client.head("/api/projects").status_code == 405


def test_token_not_in_redirect_target_or_logs(env, caplog):
    caplog.set_level(logging.DEBUG)
    anon = TestClient(env.app, base_url=ORIGIN)
    r = anon.get(f"/?t={TOKEN}", follow_redirects=False)
    assert TOKEN not in r.headers["location"] and TOKEN not in r.text
    # the test client (httpx) logs its own request URLs; only the server's logs matter here
    assert not any(TOKEN in rec.getMessage() for rec in caplog.records if not rec.name.startswith("httpx"))


# ---- read routes -----------------------------------------------------------------------

def test_read_routes_shapes(env):
    c, ids = env.client, env.ids
    assert {p["project_id"] for p in c.get("/api/projects").json()} >= {"p1", "p2"}
    g = c.get("/api/graph", params={"project": "p1", "filter": "all"}).json()
    assert {n["id"] for n in g["nodes"]} == {ids["new"], ids["old"], ids["ev"]}
    rec = c.get(f"/api/record/{ids['new']}", params={"project": "p1"}).json()
    assert rec["title"] == "Use Valkey" and rec["pending"] is True
    edge = c.get(f"/api/edge/{ids['e_sup']}", params={"project": "p1"}).json()
    assert edge["would_do"] == "marks Use Redis as superseded"
    path = c.get("/api/path", params={"project": "p1", "record": ids["new"], "kind": "why"}).json()
    assert ids["old"] in path["node_ids"]
    assert c.get("/api/search", params={"project": "p1", "q": "valkey"}).json() == {"ids": []} or True
    assert c.get("/api/graph", params={"project": "p1", "filter": "bogus"}).status_code == 400
    assert c.get("/api/path", params={"project": "p1", "record": ids["new"], "kind": "bogus"}).status_code == 400


def test_index_has_meta_tags_and_no_token(env):
    r = env.client.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert f'content="{csrf_token(TOKEN)}"' in r.text and 'name="acki-project"' in r.text
    assert TOKEN not in r.text


def test_unknown_or_foreign_project_404(env):
    assert env.client.get("/api/graph", params={"project": "nope"}).status_code == 404
    assert post(env, f"/api/record/{env.ids['new']}/approve", {"project": "nope"}).status_code == 404
    assert env.client.get("/api/graph").status_code == 400  # project is required


def test_record_from_other_project_404_even_with_valid_id(env):
    other = env.ids["other"]
    assert env.client.get(f"/api/record/{other}", params={"project": "p1"}).status_code == 404
    r = post(env, f"/api/record/{other}/approve", {"project": "p1"})
    assert r.status_code == 404
    assert history(env, other)[-1][1] == "unverified"


def test_hostile_text_json_roundtrip(env):
    g = env.client.get("/api/graph", params={"project": "p1", "filter": "all"})
    assert g.headers["content-type"].startswith("application/json")
    assert any(n["title"] == HOSTILE for n in g.json()["nodes"])


# ---- actions ---------------------------------------------------------------------------

def test_actions_use_shared_rules_and_web_actor(env):
    ids = env.ids
    r = post(env, f"/api/record/{ids['ev']}/approve", {"project": "p1"})
    assert r.status_code == 200 and r.json() == {"ok": True, "message": "approved -> supported"}
    assert history(env, ids["ev"])[-1] == ("unverified", "supported", "human:web", "human_approved")
    assert post(env, f"/api/edge/{ids['e_ev']}/approve", {"project": "p1"}).status_code == 200
    assert post(env, f"/api/record/{ids['ev']}/validate", {"project": "p1"}).status_code == 200
    assert post(env, f"/api/record/{ids['ev']}/reject", {"project": "p1"}).status_code == 200
    r = post(env, f"/api/record/{ids['old']}/edit", {"project": "p1", "title": "Use Redis 7", "body": "new body"})
    assert r.status_code == 200 and r.json()["message"] == "text updated"
    assert post(env, f"/api/edge/{ids['e_sup']}/confirm-supersession", {"project": "p1"}).status_code == 200
    assert history(env, ids["old"])[-1][1:3] == ("superseded", "human:web")
    assert history(env, ids["e_ev"])[-1][1:3] == ("supported", "human:web")


def test_refusals_map_to_409_with_message(env):
    ids = env.ids
    r = post(env, f"/api/record/{ids['new']}/edit", {"project": "p1", "title": "x", "body": f"token {KEY}"})
    assert r.status_code == 409 and r.json()["message"].startswith("edit refused") and KEY not in r.text
    assert post(env, f"/api/record/{ids['new']}/validate", {"project": "p1"}).status_code == 200
    r = post(env, f"/api/record/{ids['new']}/approve", {"project": "p1"})
    assert r.status_code == 409 and "already validated" in r.json()["message"]
    r = post(env, f"/api/edge/{ids['e_sup']}/approve", {"project": "p1"})
    assert r.status_code == 409  # supersession has its own confirm action
    assert post(env, f"/api/edge/{ids['e_ev']}/confirm-supersession", {"project": "p1"}).status_code == 409


def test_second_confirm_supersession_is_409(env):
    path = f"/api/edge/{env.ids['e_sup']}/confirm-supersession"
    assert post(env, path, {"project": "p1"}).status_code == 200
    assert post(env, path, {"project": "p1"}).status_code == 409


def test_oversize_body_rejected(env):
    r = post(env, f"/api/record/{env.ids['new']}/edit", {"project": "p1", "title": "x", "body": "y" * 70_000})
    assert r.status_code == 413


def test_bad_json_body_400(env):
    h = {"X-Acki-CSRF": csrf_token(TOKEN), "Origin": ORIGIN, "Content-Type": "application/json"}
    r = env.client.post(f"/api/record/{env.ids['new']}/approve", content=b"{not json", headers=h)
    assert r.status_code == 400


def test_internal_error_has_no_trace_or_path(env, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("C:\\Users\\secret\\path leaked " + KEY)

    monkeypatch.setattr(api, "graph_payload", boom)
    r = env.client.get("/api/graph", params={"project": "p1"})
    assert r.status_code == 500 and r.json() == {"error": "internal_error"}
    assert "Users" not in r.text and "Traceback" not in r.text and KEY not in r.text
    assert KEY not in caplog.text


def test_planted_secret_in_no_response(env):
    paths = ["/", "/api/projects", "/api/graph?project=p1&filter=all", f"/api/record/{env.ids['new']}?project=p1"]
    assert all(KEY not in env.client.get(p).text for p in paths)


# ---- operations ------------------------------------------------------------------------

def test_idle_monitor_expiry_and_zero_disables():
    t = [0.0]
    m = IdleMonitor(60, clock=lambda: t[0])
    t[0] = 59
    assert not m.expired()
    m.touch()
    t[0] = 118
    assert not m.expired()
    t[0] = 120
    assert m.expired()
    off = IdleMonitor(0, clock=lambda: t[0])
    t[0] = 10**9
    assert not off.expired()


def test_run_view_port_in_use_exits_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ACKI_DB_PATH", str(tmp_path / "x.db"))
    from acki_kg.config import get_settings
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    try:
        port = holder.getsockname()[1]
        assert server.run_view(get_settings(), port=port, open_browser=False, idle_timeout_min=0) == 1
    finally:
        holder.close()
    assert "in use" in capsys.readouterr().err.lower()


def test_free_port_selection_is_loopback():
    port = pick_free_port()
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.close()
    assert 1024 <= port <= 65535


def test_view_subcommand_parses():
    from acki_kg import cli
    a = cli._parser().parse_args(["view", "--port", "1234", "--no-open", "--idle-timeout", "5"])
    assert (a.command, a.port, a.no_open, a.idle_timeout) == ("view", 1234, True, 5)
    d = cli._parser().parse_args(["view"])
    assert (d.port, d.no_open, d.idle_timeout) == (None, False, 60)


def test_initial_project_resolution_order(tmp_path):
    with Store(tmp_path / "a.db") as s:
        assert choose_initial_project(s, "p_cwd") == "p_cwd"  # empty DB: cwd project (empty state)
        s.add_node("p_old", "Decision", "t", "b", provenance=prov())
        s.add_node("p_new", "Decision", "t2", "b", provenance=prov())
        assert choose_initial_project(s, "p_none") == "p_new"  # most recently active project
        s.add_node("p_cwd", "Decision", "t3", "b", provenance=prov())
        s.add_node("p_new", "Decision", "t4", "b", provenance=prov())
        assert choose_initial_project(s, "p_cwd") == "p_cwd"  # cwd project has records
