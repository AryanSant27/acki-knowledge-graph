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


def test_hooks_json_sets_no_timeout():
    # Plugin hook timeouts cannot raise the SessionEnd budget, so a timeout key would mislead.
    hooks = _load("hooks/hooks.json")["hooks"]
    assert all("timeout" not in h for e in hooks["SessionEnd"] for h in e["hooks"])


README = PLUGIN.parent / "README.md"


def test_readme_install_text_is_accurate():
    text = README.read_text(encoding="utf-8")
    assert "--plugin-dir" in text
    assert "marketplace" not in text.lower()
    assert "plugin cache" not in text.lower()
    assert "claude plugin validate" in text
    assert "1.5 s" in text and "acki ingest --all" in text


def test_readme_documents_every_review_action():
    text = README.read_text(encoding="utf-8")
    review = text[text.index("## Review"):text.index("## Evaluation")]
    for key in ("`a`", "`r`", "`e`", "`v`", "`o`", "`s`", "`q`"):
        assert key in review, key


def test_readme_privacy_says_scanner_is_best_effort():
    text = README.read_text(encoding="utf-8")
    privacy = text[text.index("## Privacy"):text.index("## Human-gate")]
    assert "best-effort" in privacy
    for form in (r"C:\Users\<name>", "/home/<name>", "/Users/<name>"):
        assert form in privacy, form
