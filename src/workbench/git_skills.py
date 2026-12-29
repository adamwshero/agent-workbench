"""Git repositories whose skills a run can load at a tag, on any host your own git reaches: GitLab, GitHub, Bitbucket
or another.

A repository is named by its clone URL, ssh or https, and kept in skill-sources.json beside workbench.toml only once
`git ls-remote` reaches it with your credentials. Every git call runs with prompts off and a time limit, so a missing
credential fails instead of waiting for an answer nobody can give. A run's tag is cloned bare and shallow, and resolved
to its commit once; skill_sources.repository_skills reads the skills from git's objects.

Only ssh and https URLs are accepted where a URL comes in (check_url): git's ext:: transport runs commands, and file://
or a local path would read this laptop. The functions that take a URL afterwards trust it, so tests can point them at
a local repository.
"""

import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from workbench.errors import SkillSourceError

SSH_URL = re.compile(r"git@[A-Za-z0-9.-]+:[A-Za-z0-9._~/-]+|ssh://(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._~/-]+")
HTTPS_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._~/-]+")
SHORT_URL = re.compile(r"(?:https://)?(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/(?P<path>[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+)")
NO_HOST = re.compile(r"[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+")  # group/project, as GitLab names a project
TAG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+-]{0,200}")
LIST_SECONDS = 60
CLONE_SECONDS = 300

Reach = Callable[[str], Any]  # a clone URL to proof that your git reaches it; git_tags in use


class GitTag(NamedTuple):
    name: str
    commit: str  # what ls-remote names: an annotated tag's own object, so a run resolves the commit itself


def check_url(text: str) -> str:
    """A clone URL your git may be pointed at: ssh, or https ending in .git. A project's web page, https://host/path,
    or host/path alone, becomes its ssh clone URL, the one your git keys reach without a password prompt."""
    url = text.strip().rstrip("/").split("/-/")[0]  # a GitLab page under the project, such as /-/tree/main
    if NO_HOST.fullmatch(url) and "." not in url.split("/")[0]:
        raise SkillSourceError(f"{text!r} names no host: give it as gitlab.com/{url}, or paste the project's clone URL")
    short = SHORT_URL.fullmatch(url) if not url.endswith(".git") or not url.startswith("https://") else None
    if short is not None:
        path = short["path"] if short["path"].endswith(".git") else f"{short['path']}.git"
        url = f"git@{short['host']}:{path}"
    if not (SSH_URL.fullmatch(url) or HTTPS_URL.fullmatch(url)) or ".." in url.split("/"):
        raise SkillSourceError(f"{text!r} is not an ssh or https clone URL, such as git@gitlab.com:group/project.git")
    return url


def check_tag(tag: str) -> str:
    if not TAG_NAME.fullmatch(tag):
        raise SkillSourceError(f"{tag!r} is not a tag name")
    return tag


def git_tags(url: str) -> list[GitTag]:
    """The repository's tags, newest version first: v2.10.0 before v2.9.0, as versions sort, not as text."""
    answer = _git(["ls-remote", "--tags", "--refs", url], LIST_SECONDS, f"cannot reach {url}")
    tags = []
    for line in answer.splitlines():
        commit, _, ref = line.partition("\t")
        tags.append(GitTag(name=ref.removeprefix("refs/tags/"), commit=commit))
    return sorted(tags, key=lambda tag: (_version_key(tag.name), tag.name), reverse=True)


def clone_tag(url: str, tag: str, into: Path) -> str:
    """Clone the repository bare, one commit deep, at the tag, and return the commit the tag names."""
    _git(["clone", "--quiet", "--bare", "--depth", "1", "--branch", check_tag(tag), "--", url, str(into)], CLONE_SECONDS,
         f"cannot clone {url} at {tag}")
    return _git(["-C", str(into), "rev-parse", "--verify", "--end-of-options", f"{tag}^{{commit}}"], LIST_SECONDS,
                f"{url} has no commit at {tag}").strip()


def read_repositories(file: Path) -> list[str]:
    """The repositories added so far, in the order they were added; none before the first is added."""
    if not file.is_file():
        return []
    try:
        repositories = json.loads(file.read_text(encoding="utf-8"))["git"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SkillSourceError(f"cannot read the git repositories in {file}: {e}; fix or delete the file") from e
    if not isinstance(repositories, list) or not all(isinstance(url, str) for url in repositories):
        raise SkillSourceError(f"{file} lists its git repositories as something other than URLs; fix or delete the file")
    return repositories


def add_repository(file: Path, text: str, reach: Reach) -> str:
    """Add a repository once your git reaches it, under its checked clone URL."""
    url = check_url(text)
    reach(url)
    repositories = read_repositories(file)
    if url not in repositories:
        _write_repositories(file, [*repositories, url])
    return url


def remove_repository(file: Path, url: str) -> None:
    repositories = read_repositories(file)
    if url not in repositories:
        raise SkillSourceError(f"{url} is not one of the git repositories in {file}")
    _write_repositories(file, [known for known in repositories if known != url])


def _git(args: list[str], seconds: int, failure: str) -> str:
    try:
        result = subprocess.run(["git", *args], capture_output=True, text=True, check=False, timeout=seconds, env=_quiet_env())
    except subprocess.TimeoutExpired as e:
        raise SkillSourceError(f"{failure}: git {args[0]} took more than {seconds}s") from e
    if result.returncode != 0:
        raise SkillSourceError(f"{failure}: {_said(result.stderr or result.stdout)}")
    return result.stdout


def _said(output: str) -> str:
    """What git and the host said, on one line, without the host's banner rules and empty remote: lines."""
    lines = (line.removeprefix("remote:").strip() for line in output.splitlines())
    return " ".join(line for line in lines if line.strip("=-"))


def _quiet_env() -> dict[str, str]:
    """Your environment with every git and ssh prompt off: a missing credential fails instead of waiting.

    GIT_SSH_COMMAND outranks GIT_SSH and core.sshCommand, so it is set only to your own ssh command with BatchMode
    added: from GIT_SSH_COMMAND, else core.sshCommand, else plain ssh. With GIT_SSH set, a program git runs as ssh,
    nothing is added to it; the time limit on every git call still ends a prompt.
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    if env.get("GIT_SSH_COMMAND") or not env.get("GIT_SSH"):
        env["GIT_SSH_COMMAND"] = f"{env.get('GIT_SSH_COMMAND') or _configured_ssh_command() or 'ssh'} -o BatchMode=yes"
    return env


def _configured_ssh_command() -> str | None:
    """core.sshCommand as git would read it for these calls, or None when it is not set."""
    result = subprocess.run(["git", "config", "--get", "core.sshCommand"], capture_output=True, text=True, check=False,
                            timeout=LIST_SECONDS)
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        raise SkillSourceError(f"git config --get core.sshCommand failed: {_said(result.stderr or result.stdout)}")
    return result.stdout.strip() or None


def _version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.findall(r"\d+", tag))


def _write_repositories(file: Path, repositories: list[str]) -> None:
    """Write through a temporary file and rename it, so a reader never sees a half-written list."""
    partial = file.with_name(f".{file.name}.partial")
    partial.write_text(json.dumps({"git": repositories}, indent=2) + "\n", encoding="utf-8")
    os.replace(partial, file)
