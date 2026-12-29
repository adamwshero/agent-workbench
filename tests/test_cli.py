"""The page starts every run through this command line, and agents use it directly, so each flag must reach the run it
was given for, and a flag that cannot apply must be refused rather than ignored."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import UnauthorizedSSOTokenError

from workbench import cli, onboarding, runs
from workbench.commands import RunOptions
from workbench.settings import Settings
from workbench.skill_sources import S3Skills

SETTINGS = Settings(aws_profile="p", aws_region="us-east-1", session_prefix="dev-test", opt_in_tools=(), tool_switches=(), callers=None, skills=None)


def test_aws_profile_replaces_workbench_tomls_for_one_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page starts each run with the profile it shows, whatever aws_profile workbench.toml names."""
    used: list[str] = []
    monkeypatch.setattr(cli, "load_settings", lambda path: SETTINGS)
    monkeypatch.setattr(cli, "login", lambda settings: used.append(settings.aws_profile) or "arn")
    monkeypatch.setattr(sys, "argv", ["workbench", "--aws-profile", "other", "login"])

    assert cli.main() == 0 and used == ["other"]


def test_aws_profile_is_refused_where_it_would_be_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """init and doctor read aws_profile from workbench.toml themselves: taking the flag would check another
    profile than the one asked for."""
    monkeypatch.setattr(cli, "doctor", lambda path: pytest.fail("doctor ran"))
    monkeypatch.setattr(sys, "argv", ["workbench", "--aws-profile", "other", "doctor"])

    with pytest.raises(SystemExit) as refused:
        cli.main()

    assert refused.value.code == 2


class SignedIn:
    """boto3 under a profile with a live session."""

    def __init__(self, profile_name: str, region_name: str) -> None:
        self.profile = profile_name

    def client(self, name: str) -> "SignedIn":
        return self

    def get_caller_identity(self) -> dict[str, str]:
        return {"Account": "111111111111", "Arn": f"arn:aws:sts::111111111111:assumed-role/Dev/{self.profile}"}


class NoSession(SignedIn):
    """boto3 under an SSO profile whose session expired."""

    def get_caller_identity(self) -> dict[str, str]:
        raise UnauthorizedSSOTokenError()


def _never(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("no process may start")


def test_whoami_gives_an_agent_the_pages_answer_for_any_profile(monkeypatch: pytest.MonkeyPatch,
                                                                capsys: pytest.CaptureFixture[str],
                                                                aws_files: tuple[str, str]) -> None:
    """Agents use the command line, not the page: whoami gives them what the AWS profile field shows, for any profile,
    and exits 0 only when a run under it can start. Signing in opens a browser, which only a person may start."""
    monkeypatch.setattr(cli, "load_settings", lambda path: SETTINGS)
    monkeypatch.setattr(onboarding.boto3, "Session", SignedIn)
    monkeypatch.setattr(onboarding.subprocess, "run", _never)
    monkeypatch.setattr(sys, "argv", ["workbench", "--aws-profile", "beta", "whoami", "--json"])

    code = cli.main()

    out = capsys.readouterr().out
    answer = json.loads(out)
    assert code == 0 and answer["profile"] == "beta" and answer["profiles"] == ["alpha", "beta", "default"]
    assert answer["identity"] == {"account": "111111111111", "arn": "arn:aws:sts::111111111111:assumed-role/Dev/beta"}
    assert aws_files[1] not in out


def test_whoami_exits_1_with_no_session_and_names_the_login_command(monkeypatch: pytest.MonkeyPatch,
                                                                    capsys: pytest.CaptureFixture[str],
                                                                    aws_files: tuple[str, str]) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda path: SETTINGS)
    monkeypatch.setattr(onboarding.boto3, "Session", NoSession)
    monkeypatch.setattr(onboarding.subprocess, "run", _never)
    monkeypatch.setattr(sys, "argv", ["workbench", "whoami"])

    code = cli.main()

    assert code == 1 and "run aws sso login --profile p" in capsys.readouterr().out


def test_whoami_names_a_profile_missing_from_your_aws_files(monkeypatch: pytest.MonkeyPatch,
                                                            capsys: pytest.CaptureFixture[str],
                                                            aws_files: tuple[str, str]) -> None:
    """A typo is not an expired session: logging in would not fix it."""
    monkeypatch.setattr(cli, "load_settings", lambda path: SETTINGS)
    monkeypatch.setattr(sys, "argv", ["workbench", "--aws-profile", "nope", "whoami"])

    code = cli.main()

    out = capsys.readouterr().out
    assert code == 1 and "no profile nope in your AWS config or credentials file" in out and "sso login" not in out


def test_each_run_command_passes_its_flags_to_the_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A flag that is parsed but dropped would run something other than what was asked, and say it worked."""
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(cli, "load_settings", lambda path: SETTINGS)
    monkeypatch.setattr(cli, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(cli, "ask_harness", lambda settings, ref, text, runs_dir, options, out: calls.append(("ask", ref, text, options)))
    monkeypatch.setattr(cli, "run_caller",
                        lambda settings, caller, job, runs_dir, options, out: calls.append(("run", caller, job, options)))
    monkeypatch.setattr(cli, "ask_caller",
                        lambda settings, caller, text, runs_dir, options, out: calls.append(("ask caller", caller, text, options)))
    monkeypatch.setattr(cli, "reply_job",
                        lambda settings, runs_dir, text, options, out: calls.append(("reply", text, options)))
    monkeypatch.setattr(cli, "ask_again",
                        lambda settings, runs_dir, original, options, out: calls.append(("rerun", original, options)))
    runs.create_run(tmp_path, "ask-1", {"parent": None, "harness": {"ref": "assistant", "session": "s"}}, {"prompt": "hi"})
    flags = ["--opt-in-tool", "@gateway/search___query", "--run-id", "new-1", "--skills-s3", "s3://acme-skills/v2"]

    for command in (["ask", "assistant", "--text", "hi"], ["run", "release-notes", "--job", "patch"],
                    ["run", "release-notes", "--text", "Notes for $5"],
                    ["reply", "ask-1", "--text", "and now?"], ["rerun", "ask-1"]):
        monkeypatch.setattr(sys, "argv", ["workbench", *command, *flags])
        assert cli.main() == 0

    options = RunOptions(run_id="new-1", parent=None, opt_in_flag=("@gateway/search___query",),
                         skills=S3Skills(bucket="acme-skills", path="v2"), rerun_of=None)
    assert calls == [("ask", "assistant", "hi", options), ("run", "release-notes", "patch", options),
                     ("ask caller", "release-notes", "Notes for $5", options),
                     ("reply", "and now?", options._replace(parent="ask-1")), ("rerun", "ask-1", options)]


@pytest.mark.parametrize("flags", [[], ["--job", "patch", "--text", "hi"]])
def test_a_callers_run_sends_either_a_job_or_your_text(monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    """With both, one would be dropped without a word."""
    monkeypatch.setattr(cli, "load_settings", lambda path: pytest.fail("a run started"))
    monkeypatch.setattr(sys, "argv", ["workbench", "run", "release-notes", *flags])

    with pytest.raises(SystemExit) as refused:
        cli.main()

    assert refused.value.code == 2


def test_a_new_run_is_named_after_its_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The run id is what a person looks for under runs/ and passes to reply."""
    ids: list[str] = []
    monkeypatch.setattr(cli, "load_settings", lambda path: SETTINGS)
    monkeypatch.setattr(cli, "ask_harness", lambda settings, ref, text, runs_dir, options, out: ids.append(options.run_id))
    monkeypatch.setattr(sys, "argv", ["workbench", "ask", "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/assistant-AbC123",
                                      "--text", "hi"])

    assert cli.main() == 0
    assert "-assistant-AbC123-" in ids[0]


@pytest.mark.parametrize("flags, message", [
    (["--skills-dir", ".", "--skills-s3", "s3://acme-skills"], "--skills-dir and --skills-s3 each choose"),
    (["--skills-ref", "main"], "--skills-ref needs --skills-dir"),
    (["--skills-git", "git@gitlab.com:acme/skills.git"], "go together"),
])
def test_skill_flags_that_do_not_name_one_source_are_refused(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                                                             flags: list[str], message: str) -> None:
    """Running one of two sources, or none, would test skills nobody chose."""
    monkeypatch.setattr(cli, "load_settings", lambda path: SETTINGS)
    monkeypatch.setattr(cli, "ask_harness", _never)
    monkeypatch.setattr(sys, "argv", ["workbench", "ask", "assistant", "--text", "hi", *flags])

    assert cli.main() == 1
    assert message in capsys.readouterr().err
