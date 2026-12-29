"""workbench.toml: the AWS account to run against and, optionally, tool switches, your callers and the skills bucket.

aws_profile, aws_region, session_prefix and opt_in_tools are required, which is enough to message any AgentCore harness
the profile can reach. The optional [tool_switches] table lists tools the page can switch on for a run. The optional
[callers] table points at where your callers are defined. The optional [skills] table adds Git and Local skill sources,
whose skills are uploaded to its bucket.
"""

import re
import shlex
import tomllib
from pathlib import Path
from typing import NamedTuple

from workbench.errors import SettingsError

# Put in front of every harness session id, so dev runs stand apart from others in the harness logs. Session ids allow
# [a-zA-Z0-9_-] only, and 100 characters.
SESSION_PREFIX = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,23}")


class ToolSwitch(NamedTuple):
    """One line of the [tool_switches] table: a tool the page can switch on for a run, and what its switch is called."""

    name: str
    tool: str


class CallerFolder(NamedTuple):
    """A folder with one TOML or JSON file per caller."""

    dir: Path

    def label(self) -> str:
        return f"the folder {self.dir}"


class CallerCommand(NamedTuple):
    """A program, with its arguments, that prints every caller as one JSON object."""

    command: tuple[str, ...]

    def label(self) -> str:
        return f"the command {shlex.join(self.command)}"


class CallerSettings(NamedTuple):
    """The [callers] table.

    source: where the callers are defined, dir or command.
    jobs_dir: the folder with your saved inputs for them, <jobs_dir>/<caller>/<job>.json. It need not exist yet.
    may_call: the tools a caller's runs may call for real, when the caller names them.
    """

    source: CallerFolder | CallerCommand
    jobs_dir: Path
    may_call: tuple[str, ...]


class SkillUploads(NamedTuple):
    """The [skills] table.

    bucket: where a run's Git or Local skills are uploaded; the harness's role must be able to read it.
    local_dir: the skills folder the page offers for Local, e.g. your skills repository's checkout.
    """

    bucket: str
    local_dir: Path


class Settings(NamedTuple):
    """What runs, against which AWS account.

    aws_profile: the AWS CLI profile for the harness account.
    aws_region: the region of the harness.
    session_prefix: put in front of every harness session id, e.g. dev-<you>.
    opt_in_tools: tools besides the skills tool that every run may call for real.
    tool_switches: tools the page offers to switch on, off until you do.
    callers: where your callers are defined, or None when workbench.toml has no [callers] table.
    skills: the skills bucket and folder, or None when workbench.toml has no [skills] table.
    """

    aws_profile: str
    aws_region: str
    session_prefix: str
    opt_in_tools: tuple[str, ...]
    tool_switches: tuple[ToolSwitch, ...]
    callers: CallerSettings | None
    skills: SkillUploads | None


def load_settings(path: Path) -> Settings:
    """Read workbench.toml and check that every path it names exists."""
    if not path.is_file():
        raise SettingsError(f"{path} not found: make setup writes it from workbench.example.toml")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f"{path} is not valid TOML: {e}") from e

    session_prefix = _text(data, "session_prefix", path)
    if not SESSION_PREFIX.fullmatch(session_prefix):
        raise SettingsError(f"{path}: session_prefix {session_prefix!r} must match {SESSION_PREFIX.pattern}")

    always_on = _tools(data, "opt_in_tools", path)
    return Settings(
        aws_profile=_text(data, "aws_profile", path),
        aws_region=_text(data, "aws_region", path),
        session_prefix=session_prefix,
        opt_in_tools=always_on,
        tool_switches=_tool_switches(data, always_on, path),
        callers=_caller_settings(data, path),
        skills=_skill_uploads(data, path),
    )


def require_callers(settings: Settings) -> CallerSettings:
    """Where the callers are defined, for a run that has one."""
    if settings.callers is None:
        raise SettingsError("workbench.toml has no [callers] table: point dir at the folder your callers are defined in, or "
                            "command at a program that prints them")
    return settings.callers


def require_skills(settings: Settings) -> SkillUploads:
    """The skills bucket, for a run whose Git or Local skills are uploaded."""
    if settings.skills is None:
        raise SettingsError("workbench.toml has no [skills] table: Git and Local skills are uploaded to its bucket, "
                            "which the harness's role must be able to read; add it, or choose S3")
    return settings.skills


def _tool_switches(data: dict[str, object], always_on: tuple[str, ...], path: Path) -> tuple[ToolSwitch, ...]:
    """The [tool_switches] table. A tool every run allows is refused: its switch would look off while the tool is on."""
    if "tool_switches" not in data:
        return ()
    table = _table(data, "tool_switches", path)
    switches = tuple(ToolSwitch(name=name, tool=_text(table, name, path)) for name in table)
    both = [switch.tool for switch in switches if switch.tool in always_on]
    if both:
        raise SettingsError(f"{path}: {', '.join(both)} is in opt_in_tools, which every run allows, so its switch could "
                            "not turn it off; list it in opt_in_tools or [tool_switches], not both")
    return switches


def _caller_settings(data: dict[str, object], path: Path) -> CallerSettings | None:
    if "callers" not in data:
        return None
    callers = _table(data, "callers", path)
    if ("dir" in callers) == ("command" in callers):
        raise SettingsError(f"{path}: [callers] needs either dir, the folder your callers are defined in, or command, a "
                            "program that prints them")
    return CallerSettings(
        source=CallerFolder(_directory(callers, "dir", path)) if "dir" in callers else _caller_command(callers, path),
        jobs_dir=Path(_text(callers, "jobs_dir", path)).expanduser(),
        may_call=_tools(callers, "may_call", path),
    )


def _caller_command(callers: dict[str, object], path: Path) -> CallerCommand:
    command = callers["command"]
    if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
        raise SettingsError(f"{path}: command in [callers] must be a list, the program first and then each argument, such "
                            'as ["cat", "callers.json"]')
    return CallerCommand(tuple(command))


def _skill_uploads(data: dict[str, object], path: Path) -> SkillUploads | None:
    if "skills" not in data:
        return None
    skills = _table(data, "skills", path)
    return SkillUploads(bucket=_text(skills, "bucket", path), local_dir=_directory(skills, "local_dir", path))


def _table(data: dict[str, object], key: str, path: Path) -> dict[str, object]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise SettingsError(f"{path}: {key} must be a table, written [{key}]")
    return value


def _tools(data: dict[str, object], key: str, path: Path) -> tuple[str, ...]:
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(tool, str) and tool.strip() for tool in value):
        raise SettingsError(f"{path}: {key} must be a list of tool names; use [] for none")
    return tuple(tool.strip() for tool in value)


def _text(data: dict[str, object], key: str, path: Path) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{path}: {key} must be a non-empty string")
    return value.strip()


def _directory(data: dict[str, object], key: str, path: Path) -> Path:
    directory = Path(_text(data, key, path)).expanduser()
    if not directory.is_dir():
        raise SettingsError(f"{path}: {key} {directory} is not a directory")
    return directory
