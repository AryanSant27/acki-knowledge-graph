import subprocess

import pytest

from acki_kg.llm import ClaudeCliClient, LlmError


def _client(runner):
    return ClaudeCliClient(runner=runner, executable="claude")


def test_cli_client_sets_internal_env_and_passes_prompt():
    seen = {}

    def runner(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"result":"hi"}', stderr="")

    out = _client(runner).complete("PROMPT", system="SYS", model="haiku")
    assert out == "hi"
    assert seen["env"]["ACKI_INTERNAL"] == "1"
    assert seen["input"] == "PROMPT"
    assert seen["encoding"] == "utf-8" and seen["timeout"] == 300
    for flag in ("-p", "--no-session-persistence", "--tools", "--system-prompt", "--model"):
        assert flag in seen["cmd"]


def test_nonzero_exit_raises_llm_error():
    def runner(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")

    with pytest.raises(LlmError, match="boom"):
        _client(runner).complete("p", system="s", model="m")


def test_timeout_raises_llm_error():
    def runner(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(LlmError, match="timed out"):
        _client(runner).complete("p", system="s", model="m")


def _ok(cmd, **kw):
    return subprocess.CompletedProcess(cmd, 0, stdout='{"result":"ok"}', stderr="")


def test_output_format_in_command():
    seen = {}

    def runner(cmd, **kw):
        seen["cmd"] = cmd
        return _ok(cmd)

    _client(runner).complete("p", system="s", model="m")
    assert "--output-format" in seen["cmd"]


def test_claude_not_found_raises_llm_error(monkeypatch):
    monkeypatch.setattr("acki_kg.llm.shutil.which", lambda name: None)
    with pytest.raises(LlmError, match="not found"):
        ClaudeCliClient(runner=_ok).complete("p", system="s", model="m")


def test_is_error_result_raises_llm_error():
    def runner(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout='{"is_error": true, "result": "bad"}', stderr="")

    with pytest.raises(LlmError, match="bad"):
        _client(runner).complete("p", system="s", model="m")


def test_cmd_shim_keeps_special_args_off_argv():
    seen = {}

    def runner(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return _ok(cmd)

    system = 'line1\nsay "hi" <a> | b %PATH% & c'
    c = ClaudeCliClient(runner=runner, executable=r"C:\npm\claude.CMD")
    c.complete("USER PROMPT", system=system, model="haiku")
    assert "--system-prompt" not in seen["cmd"]
    for a in seen["cmd"]:
        assert not any(ch in a for ch in '\n"<>|%&'), a
    assert system in seen["input"] and "USER PROMPT" in seen["input"]
    assert seen["input"].index(system) < seen["input"].index("USER PROMPT")


def test_exe_keeps_system_prompt_arg():
    seen = {}

    def runner(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return _ok(cmd)

    ClaudeCliClient(runner=runner, executable=r"C:\bin\claude.exe").complete("P", system="S", model="m")
    assert "--system-prompt" in seen["cmd"] and seen["input"] == "P"
