"""Guard: this step must not add migrations or third-party dependencies."""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARDED_PATHS = ("migrations", "requirements.txt", "pyproject.toml")


def test_no_schema_or_dependency_changes():
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", *GUARDED_PATHS],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == ""
