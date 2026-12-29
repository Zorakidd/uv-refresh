"""Real git in temp folders; 'uv' and 'gh' are faked."""

import errno
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from uv_refresh import cli

REAL_RUN = cli.run


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def make_project(root: Path, name: str = "demo") -> Path:
    remote = root / f".{name}.git"
    git(root, "init", "--quiet", "--bare", "-b", "main", str(remote))
    project = root / name
    git(root, "clone", "--quiet", str(remote), str(project))
    git(project, "config", "user.email", "test@example.invalid")
    git(project, "config", "user.name", "Test")
    git(project, "config", "core.autocrlf", "false")
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (project / "uv.lock").write_text("old\n")
    git(project, "add", ".")
    git(project, "commit", "--quiet", "-m", "init")
    git(project, "push", "--quiet", "-u", "origin", "main")
    return project


class Fake:
    def __init__(self):
        self.new_lock = "new\n"
        self.visibility = "PRIVATE"
        self.public_url = ""  # this one is public whatever 'visibility' says
        self.failing: str | None = None  # "lock", "sync" or "pytest"
        self.python: list[str] = []  # runs the project's python for real
        self.calls: list[list[str]] = []

    def __call__(self, cmd, cwd, env=None, timeout=300):
        if cmd[0] == "git":
            return REAL_RUN(cmd, cwd, env, timeout)
        self.calls.append(cmd)
        if self.python and cmd[:4] == ["uv", "run", "--no-sync", "python"]:
            return REAL_RUN([*self.python, *cmd[4:]], cwd, env, timeout)
        step = "pytest" if "pytest" in cmd else cmd[1]
        code, out, err = 0, "", ""
        if cmd[0] == "gh":
            out = "PUBLIC" if self.public_url in cmd else self.visibility
        elif step == "lock":
            (cwd / "uv.lock").write_text(self.new_lock)
            err = "Updated thing v1 -> v2\n"
        if step == self.failing:
            code, err = 1, "boom"
        return subprocess.CompletedProcess(cmd, code, out, err)


@pytest.fixture
def fake(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(cli, "run", fake)
    monkeypatch.setattr(shutil, "which", lambda name: name)
    return fake


def remote_head(project: Path) -> str:
    return git(project, "ls-remote", "origin", "main").split()[0]


def head(project: Path) -> str:
    return git(project, "rev-parse", "HEAD")


def update(project: Path, push: bool = True) -> cli.Result:
    return cli.update(project, push=push, timeout=60)


def test_private_repo_is_committed_and_pushed(tmp_path, fake):
    project = make_project(tmp_path)
    result = update(project)
    assert result.status == "updated"
    assert result.changes == ["Updated thing v1 -> v2"]
    assert git(project, "log", "-1", "--format=%s") == "uv.lock updated"
    assert git(project, "show", "--name-only", "--format=", "HEAD") == "uv.lock"
    assert remote_head(project) == head(project)
    assert not git(project, "status", "--porcelain")
    assert not list((project / ".git").glob("uv-refresh-env-*"))


@pytest.mark.parametrize("visibility", ["PUBLIC", "INTERNAL", ""])
def test_anything_not_private_stays_local(tmp_path, fake, visibility):
    project = make_project(tmp_path)
    fake.visibility = visibility
    before = remote_head(project)
    assert "not private" in update(project).detail
    assert remote_head(project) == before != head(project)


def test_only_the_push_target_counts_as_private(tmp_path, fake):
    project = make_project(tmp_path)
    git(project, "remote", "add", "upstream", "https://example.invalid/private.git")
    fake.public_url = git(project, "remote", "get-url", "origin")
    before = remote_head(project)
    assert "not private" in update(project).detail
    assert remote_head(project) == before


def test_every_push_url_has_to_be_private(tmp_path, fake):
    project = make_project(tmp_path)
    fake.public_url = "https://example.invalid/public.git"
    for url in (git(project, "remote", "get-url", "origin"), fake.public_url):
        git(project, "remote", "set-url", "--add", "--push", "origin", url)
    before = remote_head(project)
    assert "not private" in update(project).detail
    assert remote_head(project) == before


def test_older_unpushed_commits_are_not_published(tmp_path, fake):
    project = make_project(tmp_path)
    before = remote_head(project)
    git(project, "commit", "--quiet", "--allow-empty", "-m", "wip")
    assert "1 older unpushed" in update(project).detail
    assert remote_head(project) == before


def test_failed_push_is_reported_until_it_is_pushed(tmp_path, fake, capsys):
    project = make_project(tmp_path)
    hook = project / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert cli.main([str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "demo: failed" in out and "committed, push failed" in out
    assert git(project, "log", "-1", "--format=%s") == "uv.lock updated"
    hook.unlink()
    assert cli.main([str(tmp_path)]) == 0
    assert "demo: unchanged -- 1 unpushed commit(s)" in capsys.readouterr().out


def test_no_push(tmp_path, fake):
    project = make_project(tmp_path)
    before = remote_head(project)
    update(project, push=False)
    assert remote_head(project) == before


def test_unchanged_lock_makes_no_commit(tmp_path, fake):
    project = make_project(tmp_path)
    fake.new_lock = "old\n"
    before = head(project)
    assert update(project).status == "unchanged"
    assert head(project) == before


@pytest.mark.parametrize("step", ["lock", "sync", "pytest"])
def test_failure_restores_the_lock(tmp_path, fake, step):
    project = make_project(tmp_path)
    (project / "tests").mkdir()
    fake.failing = step
    before = head(project)
    if step == "lock":
        with pytest.raises(cli.Failed, match="boom"):
            update(project)
    else:
        result = update(project)
        assert result.status == "failed" and "boom" in result.detail
        assert result.changes == ["Updated thing v1 -> v2"]
    assert head(project) == before
    assert (project / "uv.lock").read_text() == "old\n"


def test_broken_pytest_is_a_failure(tmp_path, fake):
    project = make_project(tmp_path)
    (project / "tests").mkdir()
    (project / "pytest.py").write_text("raise ImportError('pluggy is too new')\n")
    git(project, "add", ".")
    git(project, "commit", "--quiet", "-m", "stand-in for a broken pytest")
    git(project, "push", "--quiet")
    fake.python = [sys.executable, "-B"]
    before = head(project)
    result = update(project)
    assert result.status == "failed" and "pluggy is too new" in result.detail
    assert head(project) == before
    assert (project / "uv.lock").read_text() == "old\n"


def test_missing_pytest_is_no_failure(tmp_path, fake):
    project = make_project(tmp_path)
    (project / "tests").mkdir()
    fake.python = [sys.executable, "-S"]  # no site-packages
    result = update(project)
    assert result.status == "updated" and "pytest is not a dependency" in result.detail


def test_failed_pytest_lookup_is_a_failure(tmp_path, fake):
    project = make_project(tmp_path)
    (project / "tests").mkdir()
    fake.python = [sys.executable, "--no-such-option"]
    result = update(project)
    assert result.status == "failed" and "can't look for pytest" in result.detail


def test_interrupt_restores_the_lock(tmp_path, fake, monkeypatch):
    project = make_project(tmp_path)

    def interrupt(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "verify", interrupt)
    with pytest.raises(KeyboardInterrupt):
        update(project)
    assert (project / "uv.lock").read_text() == "old\n"


def test_dirty_project_is_left_alone(tmp_path, fake):
    project = make_project(tmp_path)
    (project / "uv.lock").write_text("mine\n")
    assert update(project).detail == "uncommitted changes"
    assert (project / "uv.lock").read_text() == "mine\n"
    assert not fake.calls


def test_untracked_lock_is_skipped(tmp_path, fake):
    project = make_project(tmp_path)
    git(project, "rm", "--quiet", "--cached", "uv.lock")
    git(project, "commit", "--quiet", "-m", "untrack")
    assert update(project).detail == "uv.lock is not tracked by git"


# starts a child that writes to a file for 20 seconds
PARENT = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", '''
import time
for _ in range(200):
    with open("beat", "a") as file:
        file.write("x")
    time.sleep(0.1)
'''])
"""


@pytest.mark.parametrize("stop", ["timeout", "interrupt"])
def test_run_stops_the_whole_process_tree(tmp_path, monkeypatch, stop):
    real_wait = subprocess.Popen.wait

    def interrupted_wait(self, timeout=None):
        if timeout is not None:
            time.sleep(timeout)
            raise KeyboardInterrupt
        return real_wait(self)

    cmd = [sys.executable, "-c", PARENT + "time.sleep(20)"]
    started = time.monotonic()
    if stop == "timeout":
        assert cli.run(cmd, tmp_path, timeout=3).returncode == 124
    else:
        monkeypatch.setattr(subprocess.Popen, "wait", interrupted_wait)
        with pytest.raises(KeyboardInterrupt):
            cli.run(cmd, tmp_path, timeout=3)
    assert time.monotonic() - started < 12
    time.sleep(0.5)
    beats = (tmp_path / "beat").stat().st_size
    time.sleep(1)
    assert (tmp_path / "beat").stat().st_size == beats


def test_run_does_not_wait_for_a_process_left_behind(tmp_path):
    started = time.monotonic()
    done = cli.run([sys.executable, "-c", PARENT + "print('done')"], tmp_path, timeout=15)
    assert (done.returncode, done.stdout) == (0, "done\n")
    assert time.monotonic() - started < 12


def test_conflicting_extras_are_not_installed_together(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nconflicts = [[{ extra = "a" }, { extra = "b" }]]\n')
    assert cli._sync_options(tmp_path) == ["--locked"]


def test_find_projects_skips_hidden_and_too_deep(tmp_path):
    for name in ("a", "a/b", "a/b/c", ".hidden", "node_modules"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
        (tmp_path / name / "uv.lock").touch()
    assert cli.find_projects(tmp_path) == [tmp_path / "a", tmp_path / "a" / "b"]


def test_find_projects_passes_over_a_locked_folder(tmp_path, monkeypatch):
    for name in ("a", "locked", "z"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "uv.lock").touch()
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if Path(path).parent.name == "locked":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    found = cli.find_projects(tmp_path)
    assert tmp_path / "a" in found and tmp_path / "z" in found


def test_main_reports_a_failure_and_goes_on(tmp_path, fake, capsys, monkeypatch):
    make_project(tmp_path, "one")
    make_project(tmp_path, "two")
    fake.failing = "sync"
    monkeypatch.setenv(cli.ROOT_VARIABLE, str(tmp_path))
    assert cli.main([]) == 1
    out = capsys.readouterr().out
    assert "one: failed" in out and "two: failed" in out and "2 failed" in out


@pytest.mark.parametrize("missing", ["git", "uv"])
def test_main_needs_git_and_uv(tmp_path, fake, capsys, monkeypatch, missing):
    make_project(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name: None if name == missing else name)
    with pytest.raises(SystemExit) as stopped:
        cli.main([str(tmp_path)])
    assert stopped.value.code == 2
    assert f"{missing} is not on PATH" in capsys.readouterr().err


def test_repo_git_refuses_is_a_failure(tmp_path, fake, capsys, monkeypatch):
    make_project(tmp_path)
    # either of them may allow every folder
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    assert cli.main([str(tmp_path)]) == 1
    assert "dubious ownership" in capsys.readouterr().out


def test_folder_without_git_is_skipped(tmp_path, fake, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "plain").mkdir()
    assert update(tmp_path / "plain").detail == "not a git repository"


def test_dry_run_changes_nothing(tmp_path, fake, capsys):
    project = make_project(tmp_path)
    assert cli.main([str(tmp_path), "--dry-run"]) == 0
    assert "demo: would update" in capsys.readouterr().out
    assert (project / "uv.lock").read_text() == "old\n"
    assert not fake.calls


def test_old_lock_comes_back_after_a_commit_that_had_to_be_killed(tmp_path, fake, monkeypatch):
    project = make_project(tmp_path)

    def killed_commit(cmd, cwd, env=None, timeout=300):
        if cmd[:2] == ["git", "commit"]:
            (project / ".git" / "index.lock").touch()  # what git leaves behind then
            return subprocess.CompletedProcess(cmd, 124, "", "timed out after 300s")
        return fake(cmd, cwd, env, timeout)

    monkeypatch.setattr(cli, "run", killed_commit)
    with pytest.raises(cli.Failed, match="git commit: timed out"):
        update(project)
    assert (project / "uv.lock").read_text() == "old\n"


def test_environment_an_earlier_run_left_is_removed(tmp_path, fake):
    project = make_project(tmp_path)
    left = project / ".git" / "uv-refresh-env-old"
    (left / "venv").mkdir(parents=True)
    (left / "venv" / "python.exe").touch()
    assert update(project).status == "updated"
    assert not list((project / ".git").glob("uv-refresh-env-*"))


def test_removing_goes_on_after_a_file_in_use(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "env"
    folder.mkdir()
    for name in ("a", "used", "z"):
        (folder / name).touch()
    unlink = os.unlink

    def refuse_used(path, **options):
        if Path(path).name == "used":
            raise PermissionError(errno.EACCES, "in use", str(path))
        unlink(path, **options)

    monkeypatch.setattr(os, "unlink", refuse_used)
    cli._remove_tree(folder)
    assert [path.name for path in folder.iterdir()] == ["used"]
    assert "in use" in capsys.readouterr().err
