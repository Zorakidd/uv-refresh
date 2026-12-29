# uv-refresh

Updates the `uv.lock` of all your uv projects with one command, and commits it
only if the project still installs and its tests pass.

It runs only when you start it: no scheduler, no background service.

## Usage

    uv-refresh D:\code           # every uv project below that folder
    uv-refresh                   # below $UV_REFRESH_ROOT, else the current directory
    uv-refresh --dry-run         # list the projects and why some would be skipped
    uv-refresh --no-push         # commit, never push
    uv-refresh --timeout 3600    # seconds per uv step (default: 1800)

A project is any folder with a `uv.lock`, up to two levels below the given one.

## What happens per project

1. **Skipped** if anything is uncommitted, `uv.lock` isn't tracked by git, or
   the branch has no upstream.
2. `git pull --ff-only`
3. `uv lock --upgrade`. If nothing changed, that's it.
4. The new lock is installed into a throwaway environment inside `.git/` (your
   `.venv` is not touched), and `pytest` runs there if the project has tests
   (`tests/` or `test_*.py`) and pytest as a dependency. The report says what
   was actually checked.
5. `uv.lock` alone is committed as `uv.lock updated`.
6. It is pushed only if GitHub says the repo it would be pushed to is
   **private** (asked through the [`gh`](https://cli.github.com) CLI) and there
   were no other unpushed commits. A remote that uses an SSH host alias can't be
   checked and is not pushed to.

If any step fails, or you press Ctrl+C, the old `uv.lock` is put back and the
report shows the end of the error. Only a failed push leaves the commit in
place: push that one yourself, later runs only remind you of it. The other
projects still run. The exit code is 1 if any project failed.

The tests run your projects' code, and so do freshly released packages they
pull in: point it only at projects you trust.

`uv lock --upgrade` stays within the bounds in `pyproject.toml`. To raise the
bounds themselves, use [`uv upgrade`](https://docs.astral.sh/uv/).

## Installation

Needs `git` and `uv` on PATH (without them it stops with exit code 2), and `gh`
for pushing. On Linux and macOS, dependencies fetched over SSH with a key that
has a passphrase need an ssh-agent: the uv steps have no terminal to ask at.

    uv tool install git+https://github.com/Zorakidd/uv-refresh

## Changed in 0.2

Up to 0.1.x, `uv-refresh` rebuilt the version bounds in one project's
`pyproject.toml`. uv does that itself now (`uv upgrade`), so the tool was
replaced. The old behaviour is still available as `uvx uv-refresh@0.1.13`.
