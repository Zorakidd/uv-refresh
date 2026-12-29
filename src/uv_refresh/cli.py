"""uv-refresh
==========

Updates the uv.lock of every uv project below a folder and commits it, but
only if the updated lock still installs and the project's tests pass.

It runs only when you start it. Per project:

  1. skip it if anything is uncommitted, or uv.lock isn't tracked
  2. git pull --ff-only
  3. uv lock --upgrade (stop here if nothing changed)
  4. install into a throwaway environment and run pytest there -- the
     project's own .venv is never touched
  5. commit uv.lock alone; push only to a private GitHub repo that had no
     other unpushed commits
  6. on any failure before the commit (Ctrl+C included) put the old uv.lock back
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__

COMMIT_MESSAGE = "uv.lock updated"
ROOT_VARIABLE = "UV_REFRESH_ROOT"
_SEARCH_DEPTH = 2  # root itself, root/*, root/*/*
_SKIP_DIRS = {"node_modules", "target", "dist", "build", "venv"}
_GIT_TIMEOUT = 300
_SCRATCH_PREFIX = "uv-refresh-env-"
# only looks for it: a pytest that is there but broken has to fail the test run
_NO_PYTEST = 3
_FIND_PYTEST = f"import importlib.util as u, sys; sys.exit(0 if u.find_spec('pytest') else {_NO_PYTEST})"


class Failed(Exception):
    """One project can't be updated; the message says why."""


@dataclass
class Result:
    project: Path
    status: str  # updated | unchanged | skipped | failed | would update
    detail: str = ""
    changes: list[str] = field(default_factory=list)


def run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: float = _GIT_TIMEOUT):
    """Never raises for a command that fails, hangs or is missing."""
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    # an activated venv would only make uv warn about it
    environment.pop("VIRTUAL_ENV", None)
    # files, not pipes: a process left behind keeps a pipe open, and reading it would block past the timeout
    with _output_file() as out, _output_file() as err:
        try:
            process = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                # lets _kill_tree reach everything below uv; git stays on the terminal, where ssh may
                # have to ask for a passphrase
                start_new_session=cmd[0] != "git",
            )
        except OSError as error:
            return subprocess.CompletedProcess(cmd, 127, "", str(error))
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout:.0f}s")
        except BaseException:
            _kill_tree(process)
            raise
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(cmd, process.returncode, out.read(), err.read())


def _output_file():
    return tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")


def _kill_tree(process: subprocess.Popen) -> None:
    with contextlib.suppress(OSError):
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
        elif os.getpgid(process.pid) == process.pid:
            os.killpg(process.pid, signal.SIGKILL)
    process.kill()
    process.wait()


def git(project: Path, *args: str) -> str:
    done = run(["git", *args], project)
    if done.returncode:
        raise Failed(f"git {args[0]}: {tail(done)}")
    return done.stdout.strip()


def tail(done: subprocess.CompletedProcess, lines: int = 8) -> str:
    text = f"{done.stdout}\n{done.stderr}".strip()
    return "\n".join(text.splitlines()[-lines:])


def find_projects(root: Path) -> list[Path]:
    found: list[Path] = []

    def visit(folder: Path, depth: int) -> None:
        # not Path.is_file: before Python 3.14 it raises if the folder is off limits
        if os.path.isfile(folder / "uv.lock"):
            found.append(folder)
        if depth == _SEARCH_DEPTH:
            return
        try:
            children = sorted(p for p in folder.iterdir() if p.is_dir())
        except OSError:
            return
        for child in children:
            if not child.name.startswith(".") and child.name not in _SKIP_DIRS:
                visit(child, depth + 1)

    visit(root, 0)
    return found


def skip_reason(project: Path) -> str | None:
    done = run(["git", "rev-parse", "--is-inside-work-tree"], project, {"LC_ALL": "C"})
    if "not a git repository" in done.stderr:
        return "not a git repository"
    if done.returncode:
        raise Failed(f"git rev-parse: {tail(done)}")
    if run(["git", "ls-files", "--error-unmatch", "uv.lock"], project).returncode:
        return "uv.lock is not tracked by git"
    if git(project, "status", "--porcelain"):
        return "uncommitted changes"
    if run(["git", "rev-parse", "--abbrev-ref", "@{upstream}"], project).returncode:
        return "branch has no upstream"
    return None


def push_urls(project: Path) -> list[str]:
    """Where a plain 'git push' sends the current branch."""
    branch = git(project, "symbolic-ref", "HEAD")
    remote = git(project, "for-each-ref", "--format=%(push:remotename)", branch)
    return git(project, "remote", "get-url", "--push", "--all", remote).splitlines()


def is_private(project: Path) -> bool:
    """Anything but a clear 'PRIVATE' counts as public: a wrong push can't be taken back."""
    try:
        urls = push_urls(project)
    except Failed:
        return False
    # without a URL gh picks a remote itself, and not always the one git pushes to
    for url in urls:
        done = run(["gh", "repo", "view", url, "--json", "visibility", "--jq", ".visibility"], project)
        if done.returncode or done.stdout.strip() != "PRIVATE":
            return False
    return bool(urls)


def _sync_options(project: Path) -> list[str]:
    try:
        config = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise Failed(f"can't read pyproject.toml: {error}") from error
    options = ["--locked"]
    # extras/groups declared as conflicting can't be installed together
    if not config.get("tool", {}).get("uv", {}).get("conflicts"):
        options += ["--all-extras", "--all-groups"]
    if "workspace" in config.get("tool", {}).get("uv", {}):
        options.append("--all-packages")
    return options


def _has_tests(project: Path) -> bool:
    if (project / "tests").is_dir():
        return True
    return any(project.glob("test_*.py"))


def _remove_tree(path: Path) -> None:
    """Goes on after an error, so that only what a leftover process still uses stays behind."""
    errors: list[BaseException] = []

    def make_writable(function, name, error):
        if function in (os.unlink, os.rmdir):
            try:
                os.chmod(name, stat.S_IWRITE)
                return function(name)
            except OSError as again:
                error = again
        errors.append(error[1] if isinstance(error, tuple) else error)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=make_writable)
    else:
        shutil.rmtree(path, onerror=make_writable)
    if errors:
        print(f"  could not remove {path}: {errors[0]}", file=sys.stderr)


def verify(project: Path, timeout: float) -> str:
    """Installs the new lock and runs the tests; returns what was checked."""
    options = _sync_options(project)
    # inside .git: invisible to git status, and on the project's own drive
    git_dir = Path(git(project, "rev-parse", "--absolute-git-dir"))
    # an earlier run can't remove its own while a process its tests left behind still uses it
    for old in git_dir.glob(f"{_SCRATCH_PREFIX}*"):
        _remove_tree(old)
    scratch = Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX, dir=git_dir))
    env = {"UV_PROJECT_ENVIRONMENT": str(scratch / "venv")}
    try:
        done = run(["uv", "sync", *options], project, env, timeout)
        if done.returncode:
            raise Failed(f"does not install:\n{tail(done)}")
        if not _has_tests(project):
            return "installs, no tests"
        python = ["uv", "run", "--no-sync", "python"]
        done = run([*python, "-c", _FIND_PYTEST], project, env, timeout)
        if done.returncode == _NO_PYTEST:
            return "installs, tests not run (pytest is not a dependency)"
        if done.returncode:
            raise Failed(f"can't look for pytest:\n{tail(done)}")
        done = run([*python, "-m", "pytest", "-q", "-p", "no:cacheprovider"], project, env, timeout)
        if done.returncode == 5:  # pytest: no tests collected
            return "installs, no tests"
        if done.returncode:
            raise Failed(f"tests fail:\n{tail(done, 15)}")
        return "tests pass"
    finally:
        _remove_tree(scratch)


def _put_back(lock: Path, old: bytes) -> None:
    if run(["git", "checkout", "--quiet", "--", lock.name], lock.parent).returncode:
        # a git that had to be killed leaves its index.lock, and no checkout works while that is there
        try:
            lock.write_bytes(old)
        except OSError as error:
            print(f"  could not put {lock} back: {error}", file=sys.stderr)


def update(project: Path, *, push: bool, timeout: float) -> Result:
    reason = skip_reason(project)
    if reason:
        return Result(project, "skipped", reason)
    git(project, "pull", "--ff-only", "--quiet")
    # commits that were waiting before this run are not ours to publish
    waiting = int(git(project, "rev-list", "--count", "@{upstream}..HEAD"))
    lock = project / "uv.lock"
    try:
        old = lock.read_bytes()
    except OSError as error:
        raise Failed(f"can't read uv.lock: {error}") from error

    committed = False
    try:
        done = run(["uv", "lock", "--upgrade", "--color", "never"], project, timeout=timeout)
        if done.returncode:
            raise Failed(f"uv lock --upgrade:\n{tail(done)}")
        if not git(project, "status", "--porcelain", "--", "uv.lock"):
            return Result(project, "unchanged", f"{waiting} unpushed commit(s)" if waiting else "")
        changes = [
            line.strip()
            for line in done.stderr.splitlines()
            if line.startswith(("Updated ", "Added ", "Removed "))
        ]
        try:
            checked = verify(project, timeout)
        except Failed as error:
            # the package list is what tells you which update broke it
            return Result(project, "failed", str(error), changes)
        git(project, "commit", "--quiet", "-m", COMMIT_MESSAGE, "--", "uv.lock")
        committed = True
    finally:
        if not committed:
            _put_back(lock, old)

    status = "updated"
    if not push:
        where = "committed, not pushed (--no-push)"
    elif waiting:
        where = f"committed, not pushed ({waiting} older unpushed commit(s))"
    elif not is_private(project):
        where = "committed, not pushed (repo is not private)"
    else:
        pushed = run(["git", "push", "--quiet"], project)
        where = "pushed"
        if pushed.returncode:
            status, where = "failed", f"committed, push failed: {tail(pushed, 2)}"
    return Result(project, status, f"{checked}; {where}", changes)


def report(result: Result, root: Path) -> None:
    name = result.project.relative_to(root).as_posix()
    if name == ".":
        name = root.name
    head, *rest = result.detail.splitlines() or [""]
    print(f"{name}: {result.status}" + (f" -- {head}" if head else ""))
    for line in [*rest, *result.changes]:
        print(f"    {line}")


def positive_seconds(text: str) -> float:
    value = float(text)
    if not 0 < value <= 86400:
        raise argparse.ArgumentTypeError("must be between 0 and 86400")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="uv-refresh",
        description="Update, test and commit the uv.lock of every uv project below a folder.",
    )
    parser.add_argument(
        "root",
        nargs="?",
        help=f"folder to search (default: ${ROOT_VARIABLE}, else the current directory)",
    )
    parser.add_argument("--dry-run", action="store_true", help="only list the projects, change nothing")
    parser.add_argument("--no-push", action="store_true", help="commit, but never push")
    parser.add_argument(
        "--timeout", type=positive_seconds, default=1800, help="seconds per uv step (default: 1800)"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace", line_buffering=True)

    for tool in ("git", "uv"):
        if not shutil.which(tool):
            parser.error(f"{tool} is not on PATH")
    root = Path(args.root or os.environ.get(ROOT_VARIABLE) or ".").resolve()
    if not root.is_dir():
        parser.error(f"not a folder: {root}")
    projects = find_projects(root)
    if not projects:
        print(f"No uv.lock found below {root}")
        return 0
    print(f"{len(projects)} project(s) below {root}")

    results: list[Result] = []
    try:
        for project in projects:
            try:
                if args.dry_run:
                    reason = skip_reason(project)
                    status = "skipped" if reason else "would update"
                    result = Result(project, status, reason or "")
                else:
                    result = update(project, push=not args.no_push, timeout=args.timeout)
            except Failed as error:
                result = Result(project, "failed", str(error))
            results.append(result)
            report(result, root)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130

    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    print("\n" + ", ".join(f"{number} {status}" for status, number in counts.items()))
    return 1 if "failed" in counts else 0


if __name__ == "__main__":
    sys.exit(main())
