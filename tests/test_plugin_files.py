import json
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "plugin"


def _load(rel):
    return json.loads((PLUGIN / rel).read_text(encoding="utf-8"))


def test_manifest_is_valid_json_with_name():
    data = _load(".claude-plugin/plugin.json")
    assert data["name"] == "acki-kg"
    assert data["description"]


def test_hooks_json_has_sessionend_enqueue_command():
    hooks = _load("hooks/hooks.json")["hooks"]
    entries = hooks["SessionEnd"]
    cmds = [h for e in entries for h in e["hooks"]]
    assert cmds and all(h["type"] == "command" for h in cmds)
    assert any(h["command"].strip() == "acki enqueue" for h in cmds)


def test_mcp_json_points_to_acki_mcp():
    servers = _load(".mcp.json")["mcpServers"]
    assert any(s.get("command") == "acki-mcp" for s in servers.values())


def test_no_absolute_user_paths_in_plugin_files():
    files = [p for p in PLUGIN.rglob("*") if p.is_file()]
    assert len(files) >= 3
    for p in files:
        text = p.read_text(encoding="utf-8")
        for bad in ("C:\\Users","C:/Users", "/home/", "/Users/"):
            assert bad not in text, (p, bad)
