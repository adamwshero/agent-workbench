"""workbench.toml decides which account a run acts in and which tools act for real, so nothing in it is guessed."""

from pathlib import Path

import pytest

from workbench.errors import SettingsError
from workbench.settings import CallerCommand, CallerFolder, ToolSwitch, load_settings, require_skills


def _write(tmp_path: Path, session_prefix: str, opt_in_tools: str) -> Path:
    path = tmp_path / "workbench.toml"
    path.write_text(
        'aws_profile = "acme-dev"\n'
        'aws_region = "us-east-1"\n'
        f'session_prefix = "{session_prefix}"\n'
        f"opt_in_tools = {opt_in_tools}\n"
        "[skills]\n"
        'bucket = "acme-skills"\n'
        f'local_dir = "{tmp_path}"\n',
        encoding="utf-8",
    )
    return path


def test_valid_settings_load(tmp_path: Path) -> None:
    settings = load_settings(_write(tmp_path, "dev-test", "[]"))

    assert (settings.session_prefix, settings.opt_in_tools) == ("dev-test", ())
    assert settings.skills is not None and (settings.skills.bucket, settings.skills.local_dir) == ("acme-skills", tmp_path)


def test_missing_file_says_how_to_create_it(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="workbench.example.toml"):
        load_settings(tmp_path / "workbench.toml")


def test_session_prefix_outside_the_session_id_alphabet_is_refused(tmp_path: Path) -> None:
    """The harness rejects session ids with other characters, so every run would fail once it reached AWS."""
    with pytest.raises(SettingsError, match="session_prefix"):
        load_settings(_write(tmp_path, "dev jo", "[]"))


def test_opt_in_tools_must_be_listed_explicitly(tmp_path: Path) -> None:
    """Running a tool for real is a choice each developer writes down; there is no implicit default."""
    path = _write(tmp_path, "dev-test", "[]")
    path.write_text(path.read_text(encoding="utf-8").replace("opt_in_tools = []\n", ""), encoding="utf-8")

    with pytest.raises(SettingsError, match="opt_in_tools"):
        load_settings(path)


def test_opted_in_tools_are_loaded(tmp_path: Path) -> None:
    settings = load_settings(_write(tmp_path, "dev-test", '["@gateway/search___query"]'))

    assert settings.opt_in_tools == ("@gateway/search___query",)


def test_a_switchs_name_and_tool_are_loaded(tmp_path: Path) -> None:
    """The page shows the name, and passes the tool to the run."""
    path = _write(tmp_path, "dev-test", '["@gateway/search___query"]')
    with path.open("a", encoding="utf-8") as f:
        f.write('[tool_switches]\n"Release notes" = "@gateway/notes___add"\n')

    assert load_settings(path).tool_switches == (ToolSwitch(name="Release notes", tool="@gateway/notes___add"),)


@pytest.mark.parametrize("table, message", [
    ('Search = "@gateway/search___query"', "is in opt_in_tools, which every run allows"),
    ("Search = true", "Search must be a non-empty string"),
])
def test_a_switch_that_would_mislead_is_refused(tmp_path: Path, table: str, message: str) -> None:
    """A switch for a tool every run allows would look off while the tool acts for real."""
    path = _write(tmp_path, "dev-test", '["@gateway/search___query"]')
    with path.open("a", encoding="utf-8") as f:
        f.write(f"[tool_switches]\n{table}\n")

    with pytest.raises(SettingsError, match=message):
        load_settings(path)


def _with_callers(tmp_path: Path, table: str) -> Path:
    path = _write(tmp_path, "dev-test", "[]")
    with path.open("a", encoding="utf-8") as f:
        f.write(f"[callers]\n{table}\n")
    return path


def test_callers_are_a_folder_or_a_command(tmp_path: Path) -> None:
    """Callers can be defined in anything. The jobs folder is the tester's own, so it need not exist before the first job."""
    rest = 'jobs_dir = "~/no-jobs-yet"\nmay_call = ["@gateway/search___query"]'

    folder = load_settings(_with_callers(tmp_path, f'dir = "{tmp_path}"\n{rest}')).callers
    command = load_settings(_with_callers(tmp_path, f'command = ["yq", "-o=json", ".", "my callers.yaml"]\n{rest}')).callers

    assert folder is not None and command is not None
    assert folder.source == CallerFolder(tmp_path) and folder.source.label() == f"the folder {tmp_path}"
    assert command.source == CallerCommand(("yq", "-o=json", ".", "my callers.yaml"))
    assert command.source.label() == "the command yq -o=json . 'my callers.yaml'"
    assert (folder.jobs_dir, folder.may_call) == (Path.home() / "no-jobs-yet", ("@gateway/search___query",))


@pytest.mark.parametrize("table, message", [
    ('jobs_dir = "jobs"\nmay_call = []', "needs either dir, .* or command"),
    ('dir = "."\ncommand = ["cat", "callers.json"]\njobs_dir = "jobs"\nmay_call = []', "needs either dir, .* or command"),
    ('command = "cat callers.json"\njobs_dir = "jobs"\nmay_call = []', "command in .* must be a list, the program first"),
    ('command = []\njobs_dir = "jobs"\nmay_call = []', "command in .* must be a list"),
    ('dir = "gone"\njobs_dir = "jobs"\nmay_call = []', "dir gone is not a directory"),
    ('dir = "."\nmay_call = []', "jobs_dir must be a non-empty string"),
    ('dir = "."\njobs_dir = "jobs"', "may_call must be a list of tool names; use .* for none"),
])
def test_a_callers_table_that_would_be_guessed_at_is_refused(tmp_path: Path, table: str, message: str) -> None:
    """Two places would be two sources of truth. A command as one string would need a shell to split it. Without may_call,
    a caller's tools would be left out and nobody would know what to write."""
    with pytest.raises(SettingsError, match=message):
        load_settings(_with_callers(tmp_path, table))


def test_the_skills_table_needs_its_bucket(tmp_path: Path) -> None:
    """Local skills reach the harness only through this bucket, so a run must never guess it."""
    path = _write(tmp_path, "dev-test", "[]")
    path.write_text(path.read_text(encoding="utf-8").replace('bucket = "acme-skills"\n', ""), encoding="utf-8")

    with pytest.raises(SettingsError, match="bucket"):
        load_settings(path)


def test_a_skills_folder_that_is_not_there_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, "dev-test", "[]")
    path.write_text(path.read_text(encoding="utf-8").replace(f'"{tmp_path}"', f'"{tmp_path}/gone"'), encoding="utf-8")

    with pytest.raises(SettingsError, match="local_dir .*gone is not a directory"):
        load_settings(path)


def test_a_profile_and_a_region_are_enough_to_message_a_harness(tmp_path: Path) -> None:
    """Without a skills bucket the workbench still loads; only a run that would upload to it is refused, saying what
    to add."""
    path = tmp_path / "workbench.toml"
    path.write_text('aws_profile = "acme-dev"\naws_region = "us-west-2"\nsession_prefix = "dev-jo"\nopt_in_tools = []\n',
                    encoding="utf-8")

    settings = load_settings(path)

    assert (settings.aws_profile, settings.aws_region, settings.skills) == ("acme-dev", "us-west-2", None)
    assert (settings.tool_switches, settings.callers) == ((), None)
    with pytest.raises(SettingsError, match=r"\[skills\] table"):
        require_skills(settings)
