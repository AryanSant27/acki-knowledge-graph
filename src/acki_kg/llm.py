"""LLM access behind a protocol. Production uses headless `claude -p` (user's Claude Code login)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from subprocess import CompletedProcess
from typing import Protocol


class LlmError(Exception):
    pass


class LlmClient(Protocol):
    def complete(self, prompt: str, *, system: str, model: str) -> str: ...


class ClaudeCliClient:
    """Runs `claude -p` headless: prompt on stdin, no tools, no session persistence.

    Flags (verified against `claude --help`, v2.1.319):
      -p                        headless print mode
      --model <model>           model alias/name
      --system-prompt <s>       replaces the default system prompt
      --tools ""                disables all built-in tools
      --no-session-persistence  do not save the session to disk
      --output-format json      single machine-readable result object

    Windows shim handling: `claude` often resolves to an npm `claude.CMD`/`.BAT` shim, so the
    subprocess goes through cmd.exe, which mangles multi-line args containing quotes, < > | %.
    For such shims we omit --system-prompt and send "system + separator + user prompt"
    together on stdin, so no special-character argument reaches argv. `.exe` behavior is
    unchanged (system prompt via --system-prompt, user prompt on stdin).
    """

    def __init__(
        self,
        *,
        runner: Callable[..., CompletedProcess] = subprocess.run,
        timeout: float = 300,
        executable: str | None = None,
    ) -> None:
        self._runner = runner
        self._timeout = timeout
        self._executable = executable

    def _find(self) -> str:
        exe = self._executable or shutil.which("claude")
        if not exe:
            raise LlmError("`claude` executable not found on PATH; install Claude Code and log in")
        return exe

    def complete(self, prompt: str, *, system: str, model: str) -> str:
        exe = self._find()
        cmd = [exe, "-p", "--model", model]
        stdin = prompt
        if exe.lower().endswith((".cmd", ".bat")):
            sep = "\n\n=== END OF INSTRUCTIONS; INPUT FOLLOWS ===\n\n"
            stdin = system + sep + prompt
        else:
            cmd += ["--system-prompt", system]
        cmd += ["--tools", "", "--no-session-persistence", "--output-format", "json"]
        env = {**os.environ, "ACKI_INTERNAL": "1"}
        try:
            proc = self._runner(
                cmd, input=stdin, env=env, capture_output=True, text=True,
                encoding="utf-8", timeout=self._timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise LlmError(f"claude -p timed out after {self._timeout}s") from e
        except OSError as e:
            raise LlmError(f"failed to run claude: {e}") from e
        if proc.returncode != 0:
            raise LlmError(f"claude -p exited {proc.returncode}: {(proc.stderr or '').strip()[:500]}")
        out = proc.stdout or ""
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return out
        if isinstance(data, dict) and "result" in data:
            if data.get("is_error"):
                raise LlmError(f"claude -p reported an error: {str(data['result'])[:500]}")
            return str(data["result"])
        return out
