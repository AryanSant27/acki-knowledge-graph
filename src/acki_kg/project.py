import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Project:
    project_id: str
    root: Path
    name: str


def normalize_path(p: str | Path) -> str:
    s = os.path.normcase(os.path.normpath(str(p)))
    return s.replace("\\", "/").rstrip("/") or "/"


def _git_root(cwd: Path) -> Path | None:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip()
    if r.returncode != 0 or not out:
        return None
    common = Path(out)
    # A bare repo or a non-".git" git dir falls back to cwd (returns None).
    return common.parent if common.name == ".git" else None


def resolve_project(cwd: str | Path, override: str | None = None) -> Project:
    cwd_p = Path(cwd)
    root = _git_root(cwd_p) if cwd_p.is_dir() else None
    if root is None:
        root = cwd_p
    pid = "p_" + hashlib.sha256(normalize_path(root).encode("utf-8")).hexdigest()[:16]
    return Project(project_id=pid, root=root, name=override or root.name)
