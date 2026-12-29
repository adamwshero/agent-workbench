"""Setup must leave a new developer with a working workbench.toml and a list of exactly what is still missing,
each with its fix, without touching anything that already exists."""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from botocore.exceptions import NoCredentialsError

from workbench import onboarding
from workbench.errors import SettingsError
from workbench.settings import CallerCommand, CallerFolder, CallerSettings, Settings, load_settings

EXAMPLE = Path(__file__).parents[1] / "workbench.example.toml"


def test_init_fills_in_the_developer_and_their_only_profile(tmp_path: Path) -> None:
    target = tmp_path / "workbench.toml"

    lines = onboarding.init_settings(EXAMPLE, target, "jane.doe", ["harness-dev"])
    written = tomllib.loads(target.read_text(encoding="utf-8"))

    assert written["session_prefix"] == "dev-jane-doe"
    assert written["aws_profile"] == "harness-dev"
    assert "# Put in front of every harness session id" in target.read_text(encoding="utf-8")
    assert lines[0] == f"wrote {target}:"
    assert load_settings(target).skills is None


def test_init_never_overwrites_workbench_toml(tmp_path: Path) -> None:
    target = tmp_path / "workbench.toml"
    target.write_text("mine", encoding="utf-8")

    with pytest.raises(SettingsError, match="already exists"):
        onboarding.init_settings(EXAMPLE, target, "jane", ["harness-dev"])
    assert target.read_text(encoding="utf-8") == "mine"


def test_init_says_how_to_get_a_profile_when_there_is_none(tmp_path: Path) -> None:
    target = tmp_path / "workbench.toml"

    lines = onboarding.init_settings(EXAMPLE, target, "jane", [])

    assert any("aws configure sso" in line for line in lines)
    assert tomllib.loads(target.read_text(encoding="utf-8"))["aws_profile"] == "default"


def test_init_picks_no_profile_when_there_are_several_to_choose_from(tmp_path: Path) -> None:
    """Each profile is another AWS account or role: a guess would message, and could act in, the wrong one."""
    target = tmp_path / "workbench.toml"

    lines = onboarding.init_settings(EXAMPLE, target, "jane", ["prod-admin", "sandbox"])

    assert tomllib.loads(target.read_text(encoding="utf-8"))["aws_profile"] == "default"
    assert any("set aws_profile" in line and "prod-admin, sandbox" in line for line in lines)


def test_init_keeps_the_default_profile_when_you_have_one(tmp_path: Path) -> None:
    target = tmp_path / "workbench.toml"

    lines = onboarding.init_settings(EXAMPLE, target, "jane", ["default", "sandbox"])

    assert tomllib.loads(target.read_text(encoding="utf-8"))["aws_profile"] == "default"
    assert any("you also have sandbox" in line for line in lines)


def test_doctor_without_settings_points_at_make_setup(tmp_path: Path) -> None:
    checks = onboarding.doctor(tmp_path / "workbench.toml")

    assert [check for check in checks if check.label == "workbench.toml"][0].status == "fail"
    assert "make setup" in str([check.fix for check in checks])
    assert checks[-1].status == "skip"


@pytest.mark.parametrize("output, status", [("aws-cli/1.32.5 Python/3.11.6", "fail"), ("aws-cli/2.15.30 Python/3.11.6", "ok")])
def test_a_tool_is_judged_by_its_major_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, output: str,
                                               status: str) -> None:
    """1.32.5 holds the text 2. too, so only the parsed major version may decide."""
    monkeypatch.setattr(onboarding.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(onboarding.subprocess, "run",
                        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=output, stderr=""))

    assert onboarding._tool("aws", ["--version"], 2, tmp_path).status == status


def test_an_expired_session_points_at_make_login(monkeypatch: pytest.MonkeyPatch) -> None:
    class Expired:
        def __init__(self, **kwargs: str) -> None:
            pass

        def client(self, name: str) -> "Expired":
            return self

        def get_caller_identity(self) -> dict[str, str]:
            raise NoCredentialsError()

    monkeypatch.setattr(onboarding.boto3, "Session", Expired)
    settings = Settings(aws_profile="harness-dev", aws_region="us-east-1", session_prefix="dev-jane", opt_in_tools=(), tool_switches=(),
                        callers=None, skills=None)

    check = onboarding._sso(settings)

    assert check.status == "fail" and check.fix is not None and check.fix.startswith("make login")


def test_a_profile_your_aws_files_lack_is_not_called_an_expired_session(aws_files: tuple[str, str]) -> None:
    """Logging in would not fix a wrong name; the profiles there are to choose from would."""
    settings = Settings(aws_profile="typo", aws_region="us-east-1", session_prefix="dev-jane", opt_in_tools=(), tool_switches=(),
                        callers=None, skills=None)

    check = onboarding._sso(settings)

    assert check.status == "fail" and check.fix is not None
    assert "alpha, beta, default" in check.fix and "login" not in check.fix


def test_checks_render_one_line_each_with_their_fix() -> None:
    text = onboarding.render_checks([onboarding.Check("ok", "Python 3.12.8", None),
                                     onboarding.Check("fail", "aws is not on PATH", "install aws 2.x")])

    assert text == "✓ Python 3.12.8\n✗ aws is not on PATH → install aws 2.x\n"


def _settings(tmp_path: Path) -> Path:
    """A workbench.toml with a profile and a region only, so doctor gets past loading it."""
    path = tmp_path / "workbench.toml"
    path.write_text('aws_profile = "acme-dev"\naws_region = "us-west-2"\nsession_prefix = "dev-jo"\nopt_in_tools = []\n',
                    encoding="utf-8")
    return path


@pytest.mark.parametrize("files, status, said", [
    ({"notes": 'harness = "assistant"', "triage": 'harness = "assistant"'}, "ok", "notes, triage"),
    ({"notes": 'harness = "assistant"', "triage": "prompt = 'x'"}, "warn", "1 of 2 callers"),
    ({}, "warn", "none"),
])
def test_doctor_reads_your_callers_as_a_run_would(tmp_path: Path, files: dict[str, str], status: str, said: str) -> None:
    """Pointing at your callers is one line in workbench.toml, and this is where you learn whether it is right."""
    for name, text in files.items():
        (tmp_path / f"{name}.toml").write_text(text, encoding="utf-8")
    settings = Settings(aws_profile="p", aws_region="us-east-1", session_prefix="dev-jo", opt_in_tools=(), tool_switches=(),
                        callers=CallerSettings(source=CallerFolder(tmp_path), jobs_dir=tmp_path, may_call=()), skills=None)

    check = onboarding._callers_readable(settings)

    assert check.status == status and str(tmp_path) in check.label and said in check.label
    assert status == "ok" or check.fix


def test_doctor_passes_on_why_your_callers_command_failed() -> None:
    source = CallerCommand((sys.executable, "-c", "import sys; sys.exit('log in first')"))
    settings = Settings(aws_profile="p", aws_region="us-east-1", session_prefix="dev-jo", opt_in_tools=(), tool_switches=(),
                        callers=CallerSettings(source=source, jobs_dir=Path("jobs"), may_call=()), skills=None)

    check = onboarding._callers_readable(settings)

    assert check.status == "fail" and check.fix is not None and check.fix.endswith("log in first")


def test_doctor_skips_what_cannot_pass_rather_than_failing_it_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a session, listing the harnesses would fail for the same reason; it is skipped, with one fix shown."""
    def never(settings: Settings) -> onboarding.Check:
        raise AssertionError("an AWS check ran without a session")

    monkeypatch.setattr(onboarding, "_tool", lambda name, args, major, cwd: onboarding.Check("ok", name, None))
    monkeypatch.setattr(onboarding, "_sso", lambda settings: onboarding.Check("fail", "session", "make login"))
    monkeypatch.setattr(onboarding, "_harnesses_listable", never)

    checks = onboarding.doctor(_settings(tmp_path))

    assert [check.status for check in checks if check.label == "the AgentCore harnesses"] == ["skip"]


def test_login_with_a_good_session_never_starts_a_browser_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """make ui logs in on every start, so a session that is still good must not open a browser."""
    monkeypatch.setattr(onboarding, "_identity", lambda settings: "arn:aws:sts::1:assumed-role/dev/jane")
    monkeypatch.setattr(onboarding.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("login ran")))

    assert onboarding.login(load_settings(_settings(tmp_path))) == "arn:aws:sts::1:assumed-role/dev/jane"


def test_a_failed_browser_login_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(onboarding, "_identity", lambda settings: None)
    monkeypatch.setattr(onboarding.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 255))

    with pytest.raises(SettingsError, match="exited 255"):
        onboarding.login(load_settings(_settings(tmp_path)))


def test_doctor_with_only_a_profile_and_a_region_checks_only_what_they_need(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing skills bucket limits a feature; it must not fail a setup that can already message a harness."""
    monkeypatch.setattr(onboarding, "_tool", lambda name, args, major, cwd: onboarding.Check("ok", name, None))
    monkeypatch.setattr(onboarding, "_sso", lambda settings: onboarding.Check("ok", "session", None))
    monkeypatch.setattr(onboarding, "_harnesses_listable", lambda settings: onboarding.Check("ok", "harnesses: assistant", None))

    checks = {check.label: check.status for check in onboarding.doctor(_settings(tmp_path))}

    assert checks["workbench.toml loads"] == "ok" and checks["harnesses: assistant"] == "ok"
    assert checks["Git and Local skills"] == "skip" and "fail" not in checks.values()
