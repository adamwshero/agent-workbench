"""Getting a laptop ready: write workbench.toml, check every prerequisite, and log in to AWS SSO.

`make setup` runs init, then doctor; `make ui` runs login before the UI. init only writes a
workbench.toml that does not exist yet, and doctor only reads: no checkout and nothing in AWS changes.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

import boto3
import botocore.session
from botocore.exceptions import BotoCoreError, ClientError, ProfileNotFound

from workbench import checkouts
from workbench.callers import load_caller, read_definitions
from workbench.errors import CallerError, SettingsError, WorkbenchError
from workbench.harness_direct import list_harnesses
from workbench.settings import SESSION_PREFIX, Settings, load_settings, require_callers, require_skills


class Check(NamedTuple):
    """One prerequisite: ok, fail (runs cannot work), warn (a feature is limited), skip, or note."""

    status: str
    label: str
    fix: str | None


class SignedIn(NamedTuple):
    account: str
    arn: str


class ProfileStatus(NamedTuple):
    """The profiles in your AWS files, the one in force, and who it signs in as, or why it cannot. The page's AWS
    profile field and workbench whoami both show this, so the two cannot disagree."""

    profiles: list[str]
    profile: str
    region: str
    identity: SignedIn | None
    identity_error: str | None


def aws_profiles() -> list[str]:
    """The profile names in your AWS config and credentials files, read as boto3 reads them, so AWS_CONFIG_FILE and
    AWS_SHARED_CREDENTIALS_FILE are honoured. Names only: nothing else in those files is passed on."""
    return sorted(botocore.session.Session().available_profiles)


def profile_status(settings: Settings) -> ProfileStatus:
    """Who settings' aws_profile signs in as. It never starts a login: a profile with no session gets the command
    that starts one."""
    profile = settings.aws_profile
    identity: SignedIn | None = None
    problem: str | None = None
    try:
        found = boto3.Session(profile_name=profile, region_name=settings.aws_region).client("sts").get_caller_identity()
        identity = SignedIn(account=found["Account"], arn=found["Arn"])
    except ProfileNotFound:
        problem = f"no profile {profile} in your AWS config or credentials file"
    except (BotoCoreError, ClientError) as e:
        problem = f"no AWS session for {profile} ({e}); for an SSO profile, run aws sso login --profile {profile}"
    return ProfileStatus(profiles=aws_profiles(), profile=profile, region=settings.aws_region, identity=identity,
                         identity_error=problem)


def profile_json(status: ProfileStatus) -> dict[str, Any]:
    return {**status._asdict(), "identity": status.identity._asdict() if status.identity is not None else None}


def render_profile(status: ProfileStatus) -> str:
    """whoami's answer for a person: the profile, and who it signs in as or what to do."""
    head = f"profile {status.profile}, region {status.region}\n"
    if status.identity is None:
        return f"{head}{status.identity_error}\n"
    return f"{head}signed in to {status.identity.account} as {status.identity.arn}\n"


def init_settings(example: Path, target: Path, user: str, profiles: list[str]) -> list[str]:
    """Write target from the example, filling in what can be found; return what was chosen, one line each.

    session_prefix becomes dev-<user>. aws_profile keeps the example's when your AWS files have it, or becomes the only
    profile they have. With several to pick from, none is picked for you: a wrong guess would be another account.
    """
    if target.exists():
        raise SettingsError(f"{target} already exists; edit it, or delete it and run make setup again")
    text = example.read_text(encoding="utf-8")
    lines = []

    prefix = ("dev-" + re.sub(r"[^a-zA-Z0-9_-]", "-", user))[:24]
    if not SESSION_PREFIX.fullmatch(prefix):
        raise SettingsError(f"cannot make a session_prefix from user name {user!r}; set one in {target} yourself")
    text = _set(text, "session_prefix", prefix)
    lines.append(f"session_prefix = {prefix}")

    example_profile = _value(text, "aws_profile")
    if not profiles:
        lines.append(f"aws_profile = {example_profile}, but your AWS config has no profiles: add one with "
                     f"aws configure sso, then set aws_profile in {target}")
    elif example_profile in profiles or len(profiles) == 1:
        profile = example_profile if example_profile in profiles else profiles[0]
        text = _set(text, "aws_profile", profile)
        others = f" (you also have {', '.join(p for p in profiles if p != profile)})" if len(profiles) > 1 else ""
        lines.append(f"aws_profile = {profile}{others}")
    else:
        lines.append(f"aws_profile = {example_profile}, which your AWS config does not have: set aws_profile in {target} "
                     f"to the one for your harness's account: {', '.join(profiles)}")

    target.write_text(text, encoding="utf-8")
    return [f"wrote {target}:", *(f"  {line}" for line in lines)]


def doctor(settings_file: Path) -> list[Check]:
    """Check every prerequisite a run needs, in the order they are needed, naming the fix for each one missing."""
    checks = [_python(), _tool("aws", ["--version"], 2, Path.cwd())]
    try:
        settings = load_settings(settings_file)
    except SettingsError as e:
        return [*checks, Check("fail", "workbench.toml", str(e)),
                Check("skip", "the AWS session and the AgentCore harnesses", "checked once workbench.toml loads")]
    checks.append(Check("ok", "workbench.toml loads", None))
    identity = _sso(settings)
    checks.append(identity)
    checks.append(_harnesses_listable(settings) if identity.status == "ok"
                  else Check("skip", "the AgentCore harnesses", "checked once the AWS check above passes"))
    checks.append(_callers_readable(settings) if settings.callers is not None
                  else Check("skip", "your callers", "workbench.toml has no [callers] table"))
    checks.append(_deployed_base(settings) if settings.skills is not None
                  else Check("skip", "Git and Local skills", "workbench.toml has no [skills] table"))
    checks.append(Check("note", "checked only by a run: invoking the harness, uploads to the skills bucket", None))
    return checks


def _harnesses_listable(settings: Settings) -> Check:
    """The harnesses the page offers to message, read as a run would, with your profile."""
    try:
        client = boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region).client(
            "bedrock-agentcore-control")
        harnesses = list_harnesses(client)
    except (BotoCoreError, WorkbenchError) as e:
        return Check("fail", "listing the AgentCore harnesses", f"your role needs bedrock-agentcore:ListHarnesses ({e})")
    names = ", ".join(harness.name for harness in harnesses) or "none"
    return Check("ok" if harnesses else "warn", f"AgentCore harnesses in {settings.aws_region}: {names}",
                 None if harnesses else "create a harness, or set aws_region to where yours are")


def _callers_readable(settings: Settings) -> Check:
    """Your callers, read where they are defined, as a run would."""
    source = require_callers(settings).source.label()
    try:
        definitions = read_definitions(settings)
    except CallerError as e:
        return Check("fail", f"callers from {source}", str(e))
    problems = [problem for problem in (_caller_problem(definitions, name) for name in sorted(definitions)) if problem]
    if problems:
        return Check("warn", f"{len(problems)} of {len(definitions)} callers from {source} cannot run", "; ".join(problems))
    return Check("ok" if definitions else "warn", f"callers from {source}: {', '.join(sorted(definitions)) or 'none'}",
                 None if definitions else "nothing is defined there")


def _caller_problem(definitions: dict[str, Any], name: str) -> str | None:
    try:
        load_caller(definitions, name)
    except CallerError as e:
        return str(e)
    return None


def render_checks(checks: list[Check]) -> str:
    marks = {"ok": "✓", "fail": "✗", "warn": "!", "skip": "-", "note": "·"}
    return "".join(f"{marks[check.status]} {check.label}{f' → {check.fix}' if check.fix else ''}\n" for check in checks)


def login(settings: Settings) -> str:
    """Log in to AWS SSO for aws_profile unless its session is still good; return the identity it signs in as."""
    identity = _identity(settings)
    if identity is not None:
        return identity
    try:
        result = subprocess.run(["aws", "sso", "login", "--profile", settings.aws_profile], check=False)
    except FileNotFoundError as e:
        raise SettingsError("the AWS CLI is not on PATH; install AWS CLI v2") from e
    if result.returncode != 0:
        raise SettingsError(f"aws sso login --profile {settings.aws_profile} exited {result.returncode}")
    identity = _identity(settings)
    if identity is None:
        raise SettingsError(f"aws sso login finished, but profile {settings.aws_profile} still has no session")
    return identity


def _python() -> Check:
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info >= (3, 12):
        return Check("ok", f"Python {version}", None)
    return Check("fail", f"Python {version}", "install Python 3.12, then make setup PYTHON=python3.12")


def _tool(name: str, args: list[str], major: int, cwd: Path) -> Check:
    """A tool on PATH at the major version the workbench is used with, as it runs in cwd."""
    if shutil.which(name) is None:
        return Check("fail", f"{name} is not on PATH", f"install {name} {major}.x")
    result = subprocess.run([name, *args], cwd=cwd, capture_output=True, text=True, check=False)
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout + result.stderr)
    if found is None:
        return Check("fail", f"{name} printed no version", f"install {name} {major}.x")
    if int(found.group(1)) != major:
        return Check("fail", f"{name} {found.group(0)}", f"install {name} {major}.x")
    return Check("ok", f"{name} {found.group(0)}", None)


def _sso(settings: Settings) -> Check:
    try:
        account = (boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region)
                   .client("sts").get_caller_identity()["Account"])
    except ProfileNotFound:
        offered = aws_profiles()
        return Check("fail", f"no AWS profile {settings.aws_profile} in your AWS config",
                     f"set aws_profile to the one for your harness's account: {', '.join(offered)}" if offered
                     else "add a profile for your harness's account with aws configure sso, then set aws_profile")
    except (BotoCoreError, ClientError) as e:
        return Check("fail", f"AWS SSO session for {settings.aws_profile}", f"make login ({e})")
    return Check("ok", f"AWS SSO session for {settings.aws_profile} in {account}", None)


def _deployed_base(settings: Settings) -> Check:
    local_dir = require_skills(settings).local_dir
    root = checkouts.repo_root(local_dir)
    if root is None:
        return Check("warn", f"{local_dir} is not in a git checkout",
                     "Local folder runs work, but cannot show their changes against the deployed skills")
    deployed = checkouts.origin_default_branch(root)
    if deployed is None:
        return Check("warn", f"{root} has no origin/HEAD", f"git -C {root} remote set-head origin --auto")
    return Check("ok", f"local skills compare against {deployed} in {root}", None)


def _identity(settings: Settings) -> str | None:
    try:
        return (boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region)
                .client("sts").get_caller_identity()["Arn"])
    except (BotoCoreError, ClientError):  # no session yet, or it expired: login starts one
        return None


def _value(text: str, key: str) -> str:
    match = re.search(rf'^\s*{key}\s*=\s*"([^"]*)"', text, re.MULTILINE)
    if match is None:
        raise SettingsError(f"the example settings have no {key}")
    return match.group(1)


def _set(text: str, key: str, value: str) -> str:
    """Replace one key's string value, keeping the example's comments and layout."""
    updated, count = re.subn(rf'^(\s*{key}\s*=\s*)"[^"]*"', lambda m: f'{m.group(1)}"{value}"', text, flags=re.MULTILINE)
    if count != 1:
        raise SettingsError(f"the example settings have {count} {key} lines, not one")
    return updated
