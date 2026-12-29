"""Shared fixtures. Git tests run against a real bare origin and a clone of it, so origin/HEAD exists as in a
developer's clone, with any global or system git config shut out."""

import subprocess
from pathlib import Path

import pytest

SKILL = "---\nname: release-notes\n---\n"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                            check=True, capture_output=True, text=True)
    return result.stdout.strip()


@pytest.fixture
def plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clone whose origin's main holds skills/release-notes (SKILL.md and references/format.md)."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "skills/release-notes/references").mkdir(parents=True)
    (seed / "skills/release-notes/SKILL.md").write_text(SKILL, encoding="utf-8")
    (seed / "skills/release-notes/references/format.md").write_text("format v1\n", encoding="utf-8")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "main")
    git(seed, "push", "-q", str(origin), "main")
    clone = tmp_path / "plugins"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    return clone


@pytest.fixture
def aws_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Your AWS config and credentials files, as tmp files: CI has none, and a laptop's hold real profile names.
    Returns the fake access key id and secret in the credentials file, which must never be passed on."""
    key_id, secret = "AKIAFAKEFAKEFAKEFAKE", "fake/secret+key/that/never/leaves"
    config = tmp_path / "aws-config"
    config.write_text("[default]\nregion = us-east-1\n[profile alpha]\nsso_account_id = 111111111111\n", encoding="utf-8")
    credentials = tmp_path / "aws-credentials"
    credentials.write_text(f"[beta]\naws_access_key_id = {key_id}\naws_secret_access_key = {secret}\n", encoding="utf-8")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    return key_id, secret
