"""The real uv and git, against PyPI."""

import shutil
import subprocess

import pytest
from test_cli import git, make_project

from uv_refresh import cli

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("uv") is None, reason="needs the uv CLI on PATH"),
]


def test_real_update(tmp_path):
    project = make_project(tmp_path)
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.11"\n'
        'dependencies = ["iniconfig>=1"]\n[dependency-groups]\ndev = ["pytest>=7"]\n'
    )
    (project / ".gitignore").write_text("__pycache__/\n")
    (project / "tests").mkdir()
    (project / "tests" / "test_it.py").write_text("def test_it():\n    import iniconfig\n")
    (project / "uv.lock").unlink()  # the placeholder isn't a lock uv can read
    subprocess.run(
        ["uv", "lock", "--quiet", "--exclude-newer", "2024-01-01T00:00:00Z"], cwd=project, check=True
    )
    git(project, "add", ".")
    git(project, "commit", "--quiet", "-m", "setup")

    result = cli.update(project, push=False, timeout=600)

    assert result.status == "updated"
    assert result.detail.startswith("tests pass")
    assert any("iniconfig" in line for line in result.changes)
    assert git(project, "log", "-1", "--format=%s") == "uv.lock updated"
    assert not git(project, "status", "--porcelain")
    assert not (project / ".venv").exists()
