import subprocess

from acki_kg.project import normalize_path, resolve_project


def git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def make_repo(path):
    path.mkdir()
    git(path, "init")
    (path / "f.txt").write_text("x")
    git(path, "add", ".")
    git(path, "commit", "-m", "init")
    return path


def test_normalize_path_windows_forms():
    assert normalize_path("C:\\Repo\\") == normalize_path("c:/repo")


def test_project_id_stable_and_prefixed(tmp_path):
    a = resolve_project(tmp_path)
    b = resolve_project(tmp_path)
    assert a.project_id.startswith("p_")
    assert a == b


def test_non_git_dir_uses_cwd(tmp_path):
    p = resolve_project(tmp_path)
    assert normalize_path(p.root) == normalize_path(tmp_path)
    assert p.name == tmp_path.name


def test_git_subdir_resolves_to_repo_root(tmp_path):
    repo = make_repo(tmp_path / "repo")
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    p = resolve_project(sub)
    assert normalize_path(p.root) == normalize_path(repo)
    assert p.project_id == resolve_project(repo).project_id


def test_worktree_resolves_to_main_repo(tmp_path):
    repo = make_repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", str(wt), "-b", "other")
    assert resolve_project(wt).project_id == resolve_project(repo).project_id


def test_override_name_changes_name_not_id(tmp_path):
    a = resolve_project(tmp_path)
    b = resolve_project(tmp_path, override="custom")
    assert b.name == "custom"
    assert b.project_id == a.project_id
