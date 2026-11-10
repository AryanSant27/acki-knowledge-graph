"""``acki setup``: prepare the local database and print plugin/MCP install instructions."""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Callable

from .config import Settings
from .store import Store


def fts5_available() -> bool:
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()


def run_setup(
    settings: Settings,
    *,
    which: Callable[[str], str | None] = shutil.which,
    out: Callable[[str], None] = print,
) -> int:
    if not fts5_available():
        out("ERROR: this Python's sqlite3 build lacks FTS5, which acki requires. "
            "Use a Python build with SQLite FTS5 enabled.")
        return 1
    db = Path(settings.db_path)
    db.parent.mkdir(parents=True, exist_ok=True)
    Store(db).close()
    out(f"database ready: {db}")
    if which("claude") is None:
        out("WARNING: `claude` was not found on PATH. `acki ingest` needs the Claude Code CLI "
            "(it extracts via `claude -p`). Install Claude Code and make sure it is on PATH.")
    else:
        out("claude CLI found on PATH.")
    out("")
    out("Install the Claude Code plugin (SessionEnd hook + MCP server) from the repo's plugin/ folder:")
    out("  claude --plugin-dir <path-to-repo>/plugin        (try it for one session)")
    out("  or add the repo as a plugin marketplace/directory source and install `acki-kg`.")
    out("The hook only queues sessions. Run `acki ingest` yourself to extract knowledge.")
    out("")
    out("Alternatively register the MCP server directly:")
    out("  claude mcp add acki-kg -- acki-mcp")
    return 0
