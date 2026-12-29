"""The version picker must offer exactly the branches a run could read, and changes are shown against origin's
default branch, whatever it is called."""

import os
import subprocess
from pathlib import Path

from conftest import git
from workbench import checkouts


def test_branches_list_local_and_origin_newest_first_without_origin_head(plugins: Path) -> None:
    """The version picker offers every branch a run could read; origin/HEAD is only another name for one."""
    git(plugins, "switch", "-q", "-c", "feat/new")
    subprocess.run(["git", "-C", str(plugins), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "newest"], check=True, capture_output=True,
                   env={**os.environ, "GIT_COMMITTER_DATE": "2031-01-01T00:00:00"})

    listed = checkouts.branches(plugins)

    assert [(branch.name, branch.kind) for branch in listed] == [("feat/new", "local"), ("main", "local"), ("origin/main", "origin")]


def test_origin_default_branch_is_read_from_origin_head(plugins: Path) -> None:
    """A local skill's changes are shown against what origin's default branch holds."""
    assert checkouts.origin_default_branch(plugins) == "origin/main"
    git(plugins, "remote", "set-head", "origin", "--delete")
    assert checkouts.origin_default_branch(plugins) is None


def test_the_working_copy_reports_uncommitted_changes(plugins: Path) -> None:
    (plugins / "skills/release-notes/SKILL.md").write_text("edited\n", encoding="utf-8")

    copy = checkouts.working_copy(plugins)

    assert (copy.branch, copy.dirty) == ("main", True)
