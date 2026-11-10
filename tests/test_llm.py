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
