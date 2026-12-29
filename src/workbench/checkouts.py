"""Facts about the git checkouts a run reads skills from.

Reads here never take git's optional locks and never change a checkout: the UI
refreshes them whenever its window regains focus, while an IDE may be working in
the same checkout.
"""

import subprocess
from pathlib import Path
from typing import NamedTuple

from workbench.errors import CheckoutError

# ls-tree modes that are not plain files: a symlink and a submodule
LINK_MODE = "120000"
SUBMODULE_MODE = "160000"


class WorkingCopy(NamedTuple):
    """The checked-out branch, its nearest tag or commit, and whether there are uncommitted changes."""

    branch: str
    described: str
    dirty: bool


class Branch(NamedTuple):
    """A branch a run can read skills from: local, or origin's as last fetched."""

    name: str
    kind: str  # "local" or "origin"
    commit: str
    date: str


def working_copy(path: Path) -> WorkingCopy:
    return WorkingCopy(
        branch=_git(path, ["rev-parse", "--abbrev-ref", "HEAD"]),
        described=_git(path, ["describe", "--tags", "--always"]),
        dirty=bool(_git(path, ["status", "--porcelain"])),
    )


def describe(path: Path) -> str:
    """Branch, commit, nearest tag and uncommitted state, so the output says what ran."""
    copy = working_copy(path)
    return f"{path} at {copy.branch} ({copy.described}){' with uncommitted changes' if copy.dirty else ''}"


def branches(root: Path) -> list[Branch]:
    """Local and origin branches, most recent commit first. origin/HEAD only names another branch, so it is left out."""
    listed = _git(root, ["for-each-ref", "--sort=-committerdate",
                         "--format=%(refname)%09%(refname:short)%09%(objectname:short)%09%(committerdate:short)",
                         "refs/heads", "refs/remotes/origin"])
    found = []
    for line in listed.splitlines():
        full, short, commit, date = line.split("\t")
        if full != "refs/remotes/origin/HEAD":
            found.append(Branch(name=short, kind="local" if full.startswith("refs/heads/") else "origin",
                                commit=commit, date=date))
    return found


def resolve(root: Path, ref: str) -> str:
    """The full sha of the commit a ref names. A ref starting with - is refused, since git would read it as an option."""
    if not ref.strip() or ref.startswith("-"):
        raise CheckoutError(f"{ref!r} is not a branch or commit name")
    result = _run_git(root, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"])
    if result.returncode != 0:
        raise CheckoutError(f"{ref} is not a branch or commit in {root}")
    return result.stdout.strip()


def origin_default_branch(root: Path) -> str | None:
    """The branch origin/HEAD points at, e.g. origin/main, or None when the clone has no origin/HEAD."""
    result = _run_git(root, ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"])
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        raise CheckoutError(f"git symbolic-ref refs/remotes/origin/HEAD in {root} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def origin_url(root: Path) -> str | None:
    result = _run_git(root, ["config", "--get", "remote.origin.url"])
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        raise CheckoutError(f"git config remote.origin.url in {root} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def files_at(root: Path, commit: str, folder: str) -> dict[str, bytes]:
    """Every file under folder (a path from the repository root) at a commit, by its path inside folder.

    Read from git's objects, so the working tree is never touched. A symlink or submodule is refused: the
    harness would get a link target or nothing where the folder on disk holds a file.
    """
    listed = _run_git_bytes(root, ["ls-tree", "-r", "-z", "--end-of-options", commit, "--", f"{folder}/"])
    entries = []
    for record in listed.split(b"\0"):
        if not record:
            continue
        header, path = record.decode("utf-8").split("\t", 1)
        mode, kind, sha = header.split(" ")
        if mode in (LINK_MODE, SUBMODULE_MODE) or kind != "blob":
            raise CheckoutError(f"{path} at {commit[:12]} is a {'symlink' if mode == LINK_MODE else 'submodule'}; "
                                "skills read from a branch must hold plain files")
        entries.append((path.removeprefix(f"{folder}/"), sha))
    blobs = _blobs(root, [sha for _, sha in entries])
    return {relative: blobs[sha] for relative, sha in entries}


def paths_at(root: Path, commit: str) -> list[str]:
    """Every file's path at a commit, from the repository root, read from git's objects."""
    listed = _run_git_bytes(root, ["ls-tree", "-r", "-z", "--name-only", "--end-of-options", commit])
    return [path.decode("utf-8") for path in listed.split(b"\0") if path]


def repo_root(path: Path) -> Path | None:
    """The git repository a folder is in, or None when it is in none."""
    result = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                            check=False)
    return Path(result.stdout.strip()) if result.returncode == 0 else None


def _git(path: Path, args: list[str]) -> str:
    result = _run_git(path, args)
    if result.returncode != 0:
        raise CheckoutError(f"git {' '.join(args)} in {path} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _run_git(path: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "--no-optional-locks", "-C", str(path), *args], capture_output=True, text=True,
                          check=False)


def _run_git_bytes(path: Path, args: list[str]) -> bytes:
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(path), *args], capture_output=True, check=False)
    if result.returncode != 0:
        raise CheckoutError(f"git {' '.join(args)} in {path} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def _blobs(root: Path, shas: list[str]) -> dict[str, bytes]:
    """The contents of blobs, read in one `git cat-file --batch`."""
    if not shas:
        return {}
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "cat-file", "--batch"],
                            input=("\n".join(shas) + "\n").encode(), capture_output=True, check=False)
    if result.returncode != 0:
        raise CheckoutError(f"git cat-file --batch in {root} failed: {result.stderr.decode(errors='replace').strip()}")
    data, position, blobs = result.stdout, 0, {}
    for sha in shas:
        end = data.index(b"\n", position)
        header = data[position:end].decode().split(" ")
        if len(header) != 3:
            raise CheckoutError(f"git cat-file in {root} could not read {sha}: {' '.join(header)}")
        size = int(header[2])
        blobs[sha] = data[end + 1:end + 1 + size]
        position = end + 1 + size + 1
    return blobs
