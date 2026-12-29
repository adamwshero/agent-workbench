"""The git URL a run clones is typed into the page, so only ssh and https reach git, and the saved list keeps only
repositories your git reached, each once."""

from pathlib import Path

import pytest

from workbench.errors import SkillSourceError
from workbench.git_skills import _quiet_env, add_repository, check_tag, check_url, read_repositories, remove_repository

SKILLS = "git@gitlab.com:acme/platform/agent-skills.git"


@pytest.mark.parametrize("text, url", [
    (SKILLS, SKILLS),
    ("gitlab.com/acme/platform/agent-skills", SKILLS),
    ("https://github.com/org/repo.git", "https://github.com/org/repo.git"),
    ("https://gitlab.com/acme/platform/agent-skills", SKILLS),
    ("https://gitlab.com/acme/platform/agent-skills/-/tree/main", SKILLS),
    ("ssh://git@bitbucket.org/workspace/repo.git", "ssh://git@bitbucket.org/workspace/repo.git"),
])
def test_ssh_and_https_urls_on_any_host_are_accepted(text: str, url: str) -> None:
    assert check_url(text) == url


@pytest.mark.parametrize("text", ["ext::sh -c touch% /tmp/pwned", "file:///etc", "/Users/someone/repo", "--upload-pack=x",
                                  "git@host:../../etc", "https://host", "http://gitlab.com/g/p.git"])
def test_urls_that_run_commands_or_read_this_laptop_are_refused(text: str) -> None:
    """ext:: runs a command, and file:// or a local path would read this laptop instead of a repository."""
    with pytest.raises(SkillSourceError, match="not an ssh or https clone URL"):
        check_url(text)


def test_an_option_like_tag_is_refused() -> None:
    with pytest.raises(SkillSourceError, match="not a tag name"):
        check_tag("--upload-pack=x")


def test_a_repository_is_kept_once_only_after_git_reaches_it(tmp_path: Path) -> None:
    file = tmp_path / "skill-sources.json"
    reached: list[str] = []

    add_repository(file, SKILLS, reached.append)
    add_repository(file, "gitlab.com/acme/platform/agent-skills", reached.append)
    kept = read_repositories(file)
    remove_repository(file, SKILLS)

    assert reached == [SKILLS, SKILLS]
    assert kept == [SKILLS]
    assert read_repositories(file) == []


def test_a_malformed_url_is_refused_before_git_is_asked(tmp_path: Path) -> None:
    reached: list[str] = []

    with pytest.raises(SkillSourceError, match="not an ssh or https clone URL"):
        add_repository(tmp_path / "skill-sources.json", "ext::sh -c id", reached.append)

    assert reached == []


def test_a_damaged_list_is_reported_not_treated_as_empty(tmp_path: Path) -> None:
    """Read as empty, it would quietly drop every repository the developer added."""
    file = tmp_path / "skill-sources.json"
    file.write_text('{"git": [1]}', encoding="utf-8")

    with pytest.raises(SkillSourceError, match="fix or delete the file"):
        read_repositories(file)


def test_a_project_path_without_its_host_says_how_to_give_it() -> None:
    """A GitLab path alone names no host, and a generic Git source has none to assume."""
    with pytest.raises(SkillSourceError, match="names no host: give it as gitlab.com/acme/platform/agent-skills"):
        check_url("acme/platform/agent-skills")


@pytest.fixture
def git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A global git config of the test's own, no system config, no repository around, and no ssh variables set."""
    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.chdir(tmp_path)
    return config


def test_your_configured_ssh_command_is_kept_with_prompts_off(git_config: Path) -> None:
    """GIT_SSH_COMMAND outranks core.sshCommand, so setting plain ssh would drop the key a developer configured there,
    and adding or listing a repository would fail with Permission denied although git works in their terminal."""
    git_config.write_text("[core]\n\tsshCommand = ssh -i ~/.ssh/work_ed25519\n", encoding="utf-8")

    assert _quiet_env()["GIT_SSH_COMMAND"] == "ssh -i ~/.ssh/work_ed25519 -o BatchMode=yes"


def test_ssh_prompts_are_off_by_default(git_config: Path) -> None:
    env = _quiet_env()

    assert env["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_an_ssh_program_in_git_ssh_is_left_to_run(git_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GIT_SSH_COMMAND would replace it, so nothing is set; the time limit on each git call still ends a prompt."""
    monkeypatch.setenv("GIT_SSH", "/usr/local/bin/my-ssh")

    assert "GIT_SSH_COMMAND" not in _quiet_env()


def test_your_git_ssh_command_gets_prompts_off(git_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/other")

    assert _quiet_env()["GIT_SSH_COMMAND"] == "ssh -i ~/.ssh/other -o BatchMode=yes"
