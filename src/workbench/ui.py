"""workbench ui: a page on this laptop to message harnesses, run callers, follow runs live, reply to them and reopen
past ones.

The server listens on 127.0.0.1 only. Every /api call must carry the session
token from the URL the server prints, which lives in the URL fragment and so is
never sent in a request line. A request whose Host header is not this server is
refused, which stops DNS rebinding. Together they keep other web pages from
starting runs.

Each run is a `workbench ask`, `run`, `reply` or `rerun` subprocess, so a crash
stays in that process. Its output goes to runs/<id>/output.txt. One run at a time.

workbench.toml, a folder of callers and their jobs are read again on each request,
as a run reads them. A command that prints your callers can take seconds, so it
runs when the page opens or is told to read again, and once more in each run: a run
always sends the caller as it is defined when the run starts.
"""

import hmac
import json
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlsplit

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from workbench import checkouts, runs
from workbench.callers import (Caller, fill_prompt, functions, job_names, load_caller, load_job, prompt_fields,
                               read_definitions)
from workbench.commands import reply_target, turn_again
from workbench.errors import CallerError, HarnessError, RunHistoryError, SkillSourceError, WorkbenchError
from workbench.harness_direct import harness_settings, label, list_harnesses, run_subject, run_tools
from workbench.onboarding import aws_profiles, profile_json, profile_status
from workbench.settings import CallerFolder, CallerSettings, Settings, load_settings, require_callers
from workbench.git_skills import add_repository, check_tag, check_url, git_tags, read_repositories, remove_repository
from workbench.skill_sources import deployed_source, s3_path

STATIC_DIR = Path(__file__).parent / "ui"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
TOKEN_HEADER = "X-Workbench-Token"
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
}
RUN_ROUTE = re.compile(r"/api/runs/([A-Za-z0-9][A-Za-z0-9._-]{0,200})/(reply|rerun|stop|events)")
MAX_BODY_BYTES = 1_000_000
FOLLOW_SECONDS = 0.25
OUTPUT_TAIL_CHARS = 4000
STOP_GRACE_SECONDS = 5
HISTORY_LIMIT = 200
TITLE_CHARS = 160
PREVIEW_CHARS = 4000  # how much of a job's message Run setup shows before the run


class UiError(WorkbenchError):
    """A request the UI cannot serve, with the HTTP status to answer it with."""

    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Launched:
    """A run process this server started."""

    run_id: str
    process: subprocess.Popen[bytes]
    stopped: bool


class SetupChoices(NamedTuple):
    """What every run takes from Run setup: where its skills load from, and the tools whose switches are on."""

    skills_dir: str | None
    skills_ref: str | None
    skills_git: str | None
    skills_tag: str | None
    skills_s3: str | None
    opt_in_tools: tuple[str, ...]


class CallersRead(NamedTuple):
    """What the last read of the callers found, and what it was a read of. Another [callers] table, AWS profile or
    region can hold other callers, so it stands for this one only."""

    read_of: tuple[CallerSettings, str, str]
    at: str
    found: dict[str, Any] | WorkbenchError


@dataclass
class UiState:
    """What requests share. lock guards active and exit_codes."""

    settings_file: Path
    runs_dir: Path
    sources_file: Path  # the git repositories added for their skills; see git_skills
    token: str
    port: int
    lock: threading.Lock
    profile: str  # the AWS profile every read and run uses: workbench.toml's aws_profile until the page picks another
    active: Launched | None
    exit_codes: dict[str, int]
    callers_read: CallersRead | None


def new_state(settings_file: Path, profile: str, runs_dir: Path, sources_file: Path, token: str, port: int) -> UiState:
    return UiState(settings_file=settings_file, runs_dir=runs_dir, sources_file=sources_file, token=token, port=port,
                   lock=threading.Lock(), profile=profile, active=None, exit_codes={}, callers_read=None)


def serve(settings_file: Path, profile: str, runs_dir: Path, sources_file: Path, port: int) -> None:
    """Serve the page, starting with this AWS profile, until Ctrl-C, then stop any run still going."""
    state = new_state(settings_file, profile, runs_dir, sources_file, secrets.token_urlsafe(24), port)
    server = make_server(state)
    url = f"http://127.0.0.1:{state.port}/#token={state.token}"
    print(f"workbench ui: {url}\nCtrl-C stops the server and any run still going.", flush=True)
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping", flush=True)
    finally:
        _stop_active(state)
        server.server_close()


def make_server(state: UiState) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1. With port 0 the OS picks one, and state.port is set to it."""
    server = ThreadingHTTPServer(("127.0.0.1", state.port), _handler_for(state))
    server.daemon_threads = True
    state.port = server.server_address[1]
    return server


def catalog(state: UiState) -> dict[str, Any]:
    """Past runs, the run going now, and the skills bucket and folder workbench.toml names."""
    with state.lock:
        active = state.active.run_id if state.active and state.active.process.poll() is None else None
    return {"runs": _history(state), "active": active, "skills": _skills_catalog(state)}


def run_setup(state: UiState) -> dict[str, Any]:
    """The tools every run allows, and the tools Run setup can switch on."""
    settings = load_settings(state.settings_file)
    return {"opt_in_tools": list(settings.opt_in_tools),
            "tool_switches": [switch._asdict() for switch in settings.tool_switches]}


def read_callers(state: UiState) -> dict[str, Any]:
    """Read the callers again where they are defined, and list them."""
    settings = _settings(state)
    if settings.callers is not None:
        _read_now(state, settings, settings.callers)
    return list_callers(state)


def connect_request(folder: Path) -> str:
    """What to paste into a coding agent, opened where your callers are, to have it connect them to the workbench in this
    folder. README.md shows the same text, and has the section it names."""
    return (f"Connect the code in this repository that calls our AgentCore harnesses to the workbench in {folder}. "
            'Follow "Connect callers with your coding agent" in its README.md.')


def list_callers(state: UiState) -> dict[str, Any]:
    """Your callers as last read, each with its jobs as they are now, and where they came from. When workbench.toml does
    not say where they are defined, there is no source, and a request that has a coding agent connect them."""
    settings = _settings(state)
    if settings.callers is None:
        return {"source": None, "connect": connect_request(state.settings_file.resolve().parent)}
    read = _last_read(state, settings, settings.callers)
    source = {"source": settings.callers.source.label(), "jobs_dir": str(settings.callers.jobs_dir), "at": read.at,
              "kept": not isinstance(settings.callers.source, CallerFolder)}
    if isinstance(read.found, WorkbenchError):
        return {**source, "error": str(read.found), "callers": []}
    return {**source, "error": None,
            "callers": [_listed_caller(settings, settings.callers, read.found, name) for name in sorted(read.found)]}


def _read_now(state: UiState, settings: Settings, callers: CallerSettings) -> CallersRead:
    """Read the callers, keeping a failure too, so a command that fails is not run again on every request."""
    try:
        found: dict[str, Any] | WorkbenchError = read_definitions(settings)
    except WorkbenchError as e:
        found = e
    state.callers_read = CallersRead(read_of=(callers, settings.aws_profile, settings.aws_region),
                                     at=datetime.now().astimezone().isoformat(timespec="seconds"), found=found)
    return state.callers_read


def _last_read(state: UiState, settings: Settings, callers: CallerSettings) -> CallersRead:
    """The last read of these callers. A folder is read again, which costs nothing, and so is anything not read yet."""
    read = state.callers_read
    if read is None or read.read_of != (callers, settings.aws_profile, settings.aws_region) or isinstance(callers.source, CallerFolder):
        return _read_now(state, settings, callers)
    return read


def _definitions(state: UiState) -> dict[str, Any]:
    """The callers' definitions, to refuse a run the page can still correct. The run reads them again itself."""
    settings = _settings(state)
    read = _last_read(state, settings, require_callers(settings))
    if isinstance(read.found, WorkbenchError):
        raise read.found
    return read.found


def _listed_caller(settings: Settings, callers: CallerSettings, definitions: dict[str, Any], name: str) -> dict[str, Any]:
    """A caller, as the page shows it. One that cannot run is listed with the reason, to be fixed rather than missed."""
    try:
        caller = load_caller(definitions, name)
        skills = [deployed_source(skill)._asdict() for skill in caller.request["skills"]] if "skills" in caller.request else None
    except (CallerError, SkillSourceError) as e:
        return {"name": name, "error": str(e)}
    tools = run_tools(functions(caller), caller.request.get("allowedTools"), callers.may_call, settings.opt_in_tools)
    return {
        "name": name,
        "error": None,
        "harness": caller.harness,
        "has_prompt": caller.prompt is not None,
        "model_id": next(iter(caller.request["model"].values()))["modelId"] if "model" in caller.request else None,
        "system_prompt_chars": (sum(len(block.get("text", "")) for block in caller.request["systemPrompt"])
                                if "systemPrompt" in caller.request else None),
        "functions": functions(caller),
        "skills": skills,
        "tools": list(tools.caller),
        "left_out": list(tools.left_out),
        "unused": list(caller.unused),
        "fields": prompt_fields(caller),
        "jobs": [_listed_job(callers.jobs_dir, caller, job) for job in job_names(callers.jobs_dir, caller)],
    }


def _listed_job(jobs_dir: Path, caller: Caller, name: str) -> dict[str, Any]:
    """A job, with the message it sends or the reason it cannot send one."""
    try:
        message = fill_prompt(caller, load_job(jobs_dir, caller, name))
    except CallerError as e:
        return {"name": name, "error": str(e), "message": None}
    return {"name": name, "error": None,
            "message": message if len(message) <= PREVIEW_CHARS else f"{message[:PREVIEW_CHARS]}…"}


def start_ask(state: UiState, harness: str, text: str, choices: SetupChoices) -> str:
    """Message a harness, as `workbench ask` does: its own model, prompt and skills, with only the skills tool
    and your opt-ins allowed."""
    if not text.strip():
        raise UiError(HTTPStatus.BAD_REQUEST, "the message is empty")
    return _start(state, label(harness), ["ask", harness, f"--text={text}"], choices)


def start_run(state: UiState, caller: str, job: str, choices: SetupChoices) -> str:
    """Run a caller's job, as `workbench run --job` does. The run reads both again; loading them here first refuses a
    caller or job that cannot run while the page can still say so in place."""
    loaded = load_caller(_definitions(state), caller)
    fill_prompt(loaded, load_job(require_callers(_settings(state)).jobs_dir, loaded, job))
    return _start(state, label(caller), ["run", caller, f"--job={job}"], choices)


def start_caller_ask(state: UiState, caller: str, text: str, choices: SetupChoices) -> str:
    """Send a message you typed through a caller, as `workbench run --text` does."""
    if not text.strip():
        raise UiError(HTTPStatus.BAD_REQUEST, "the message is empty")
    load_caller(_definitions(state), caller)
    return _start(state, label(caller), ["run", caller, f"--text={text}"], choices)


def start_reply(state: UiState, parent: str, text: str, choices: SetupChoices) -> str:
    """Reply to a run, as `workbench reply` does. One it would refuse is refused here, before a run is listed for it."""
    if not text.strip():
        raise UiError(HTTPStatus.BAD_REQUEST, "the reply is empty")
    subject = run_subject(runs.read_meta(_found_run(state, parent)))
    reply_target(lambda: _definitions(state), state.runs_dir, parent)
    return _start(state, subject, ["reply", parent, f"--text={text}"], choices)


def start_rerun(state: UiState, original: str, choices: SetupChoices) -> str:
    """Run a first turn again with the page's current choices; see commands.turn_again."""
    run_dir = _found_run(state, original)
    if not (run_dir / "job.json").is_file():
        raise UiError(HTTPStatus.BAD_REQUEST, f"run {original} has no recorded message to send again")
    turn_again(lambda: _definitions(state), state.runs_dir, original)
    return _start(state, run_subject(runs.read_meta(run_dir)), ["rerun", original], choices)


def _start(state: UiState, subject: str, args: list[str], choices: SetupChoices) -> str:
    """Start a run command under the page's profile and choices, as a new run named after its subject."""
    run_id = runs.new_run_id(subject)
    return launch(state, run_id, _workbench([*args, "--run-id", run_id, *_setup_args(state, choices)], state.profile))


def _found_run(state: UiState, run_id: str) -> Path:
    try:
        return runs.find_run(state.runs_dir, run_id)
    except RunHistoryError as e:
        raise UiError(HTTPStatus.NOT_FOUND, str(e)) from e


def aws_profile(state: UiState) -> dict[str, Any]:
    """The page's AWS profile field: the profiles to pick from, the one every read and run uses, and who it signs in
    as. workbench whoami prints the same answer."""
    return profile_json(profile_status(_settings(state)))


def set_aws_profile(state: UiState, profile: str) -> dict[str, Any]:
    """Use another profile from your AWS files for every read and run from now on. Refused while a run is going, so no
    run uses a profile the page no longer shows."""
    if profile not in aws_profiles():
        raise UiError(HTTPStatus.BAD_REQUEST, f"no AWS profile {profile} in your AWS config or credentials file")
    with state.lock:
        _refuse_if_busy(state)
        state.profile = profile
    return aws_profile(state)


def _settings(state: UiState) -> Settings:
    """workbench.toml as a run started now would use it, under the page's AWS profile."""
    return load_settings(state.settings_file)._replace(aws_profile=state.profile)


def _session(state: UiState) -> boto3.Session:
    settings = _settings(state)
    return boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region)


def harnesses(state: UiState) -> dict[str, Any]:
    """The account's harnesses, each with the skills, tools and model it runs with."""
    try:
        control = _session(state).client("bedrock-agentcore-control")
        listed = list_harnesses(control)
        ready = {harness.id: harness_settings(control, harness) for harness in listed if harness.status == "READY"}
    except (BotoCoreError, ClientError, HarnessError, WorkbenchError) as e:
        raise UiError(HTTPStatus.BAD_GATEWAY, f"cannot read the AgentCore harnesses: {e}") from e
    return {"harnesses": [{"id": harness.id, "name": harness.name, "arn": harness.arn, "status": harness.status,
                           "skills": [deployed_source(skill)._asdict() for skill in ready[harness.id].skills] if harness.id in ready else [],
                           "tools": list(ready[harness.id].tools) if harness.id in ready else [],
                           "model_id": ready[harness.id].model_id if harness.id in ready else None}
                          for harness in listed]}


def launch(state: UiState, run_id: str, command: list[str]) -> str:
    """Start a run process, unless one is going. Its output goes to runs/<run_id>/output.txt."""
    with state.lock:
        _refuse_if_busy(state)
        launched = _launch_locked(state, run_id, command)
    threading.Thread(target=_watch, args=(state, launched), daemon=True).start()
    return run_id


def _refuse_if_busy(state: UiState) -> None:
    """One run at a time; the caller holds state.lock. A run counts as going until _watch has recorded its exit."""
    if state.active is not None and state.active.run_id not in state.exit_codes:
        raise UiError(HTTPStatus.CONFLICT, f"run {state.active.run_id} is still going; one run at a time")


def _launch_locked(state: UiState, run_id: str, command: list[str]) -> Launched:
    """Start a run process; the caller holds state.lock, which is not reentrant."""
    run_dir = state.runs_dir / run_id
    run_dir.mkdir(parents=True)
    with (run_dir / "output.txt").open("wb") as output:
        process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    launched = Launched(run_id=run_id, process=process, stopped=False)
    state.active = launched
    return launched


def stop_run(state: UiState, run_id: str) -> None:
    """End the local process. The harness session carries on in AWS."""
    with state.lock:
        launched = state.active
        if launched is None or launched.run_id != run_id or launched.process.poll() is not None:
            raise UiError(HTTPStatus.CONFLICT, f"run {run_id} is not running")
        launched.stopped = True
    _end(launched.process)


def stream_run(state: UiState, run_id: str, send: Callable[[dict[str, Any]], None]) -> None:
    """Send the run's message, then its events as they arrive, then how it ended.

    A run this server started is followed until its process exits, whether or
    not it wrote run_finished: a stop, a crash or a refused start ends without
    it. The last line then carries the exit code and the tail of output.txt.
    A run from before this server is sent as recorded, ending with history_end.
    """
    run_dir = require_run_dir(state, run_id)
    job_sent = False
    position = 0
    while True:
        with state.lock:
            launched = state.active if state.active is not None and state.active.run_id == run_id else None
        going = launched is not None and launched.process.poll() is None
        if not job_sent and (run_dir / "meta.json").is_file() and (run_dir / "job.json").is_file():
            send({"kind": "job", "job": runs.read_job(run_dir), "meta": runs.read_meta(run_dir)})
            job_sent = True
        position = _send_new_events(run_dir / "events.jsonl", position, send)
        if not going:
            break
        time.sleep(FOLLOW_SECONDS)
    with state.lock:
        exit_code = launched.process.returncode if launched is not None else state.exit_codes.get(run_id)
    tail = _tail(run_dir / "output.txt")
    if launched is not None or exit_code is not None:
        send({"kind": "process_exit", "exit_code": exit_code, "output_tail": tail})
    else:
        send({"kind": "history_end", "meta": runs.read_meta(run_dir) if (run_dir / "meta.json").is_file() else None,
              "output_tail": tail})


def require_run_dir(state: UiState, run_id: str) -> Path:
    run_dir = state.runs_dir / run_id
    if not run_dir.is_dir():
        raise UiError(HTTPStatus.NOT_FOUND, f"no run {run_id}")
    return run_dir


def _send_new_events(path: Path, position: int, send: Callable[[dict[str, Any]], None]) -> int:
    """Send each complete line written since position; return the new position."""
    if not path.is_file():
        return position
    with path.open("rb") as f:
        f.seek(position)
        data = f.read()
    complete = data[: data.rfind(b"\n") + 1]
    for line in complete.splitlines():
        if line.strip():
            send(json.loads(line))
    return position + len(complete)


def _watch(state: UiState, launched: Launched) -> None:
    """Record how a run ended."""
    exit_code = launched.process.wait()
    with state.lock:
        state.exit_codes[launched.run_id] = exit_code
    run_dir = state.runs_dir / launched.run_id
    if (run_dir / "meta.json").is_file() and "finished" not in runs.read_meta(run_dir):
        runs.update_meta(run_dir, {
            "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "outcome": "stopped" if launched.stopped else "crashed",
            "exit_code": exit_code,
        })


def _stop_active(state: UiState) -> None:
    with state.lock:
        launched = state.active
    if launched is not None and launched.process.poll() is None:
        launched.stopped = True
        _end(launched.process)


def _end(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()


def _history(state: UiState) -> list[dict[str, Any]]:
    if not state.runs_dir.is_dir():
        return []
    history = []
    for run_dir in sorted((d for d in state.runs_dir.iterdir() if d.is_dir()), reverse=True)[:HISTORY_LIMIT]:
        if (run_dir / "meta.json").is_file():
            meta = runs.read_meta(run_dir)
            history.append({**meta, "title": _run_title(run_dir)})
        else:
            history.append({"run_id": run_dir.name, "outcome": "did not start"})
    return history


def _run_title(run_dir: Path) -> str:
    """What Runs calls a run: its message's first line. Empty while the run has recorded no message yet."""
    return _first_line(runs.read_job(run_dir)["prompt"]) if (run_dir / "job.json").is_file() else ""


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")[:TITLE_CHARS]


def skill_versions(folder_text: str) -> dict[str, Any]:
    """What a skills folder can be read at: its working copy, and its repository's branches, newest first.
    Read-only, and without git's optional locks, since the page asks again whenever its window regains focus."""
    folder = Path(folder_text).expanduser()
    if not folder.is_dir():
        raise UiError(HTTPStatus.BAD_REQUEST, f"skills folder {folder_text} is not a directory")
    root = checkouts.repo_root(folder)
    if root is None:
        return {"folder": str(folder), "repo": None, "working_copy": None, "branches": []}
    copy = checkouts.working_copy(root)
    return {
        "folder": str(folder),
        "repo": str(root),
        "working_copy": {"branch": copy.branch, "described": copy.described, "dirty": copy.dirty},
        "branches": [branch._asdict() for branch in checkouts.branches(root)],
    }


def _setup_args(state: UiState, choices: SetupChoices) -> list[str]:
    """The run command's flags for what Run setup chose. The page can switch on only the tools you listed for it."""
    offered = {switch.tool for switch in load_settings(state.settings_file).tool_switches}
    refused = [tool for tool in choices.opt_in_tools if tool not in offered]
    if refused:
        raise UiError(HTTPStatus.BAD_REQUEST, f"{', '.join(refused)} is not in the [tool_switches] table of workbench.toml")
    return [*_skills_args(choices.skills_dir, choices.skills_ref, choices.skills_git, choices.skills_tag, choices.skills_s3),
            *(f"--opt-in-tool={tool}" for tool in choices.opt_in_tools)]


def _skills_args(skills_dir: str | None, skills_ref: str | None, skills_git: str | None, skills_tag: str | None,
                 skills_s3: str | None) -> list[str]:
    """The run command's skills flags: one source, a local folder, a git repository at a tag or an S3 path, or none
    to load the skills as deployed. Each is checked here, before any process starts, and passed in = form so no value
    can be read as an option."""
    given = [name for name, value in (("a local folder", skills_dir), ("a git repository", skills_git),
                                      ("an S3 path", skills_s3)) if value is not None]
    if len(given) > 1:
        raise UiError(HTTPStatus.BAD_REQUEST, f"a run loads its skills from one source, not {' and '.join(given)}")
    if (skills_tag is None) != (skills_git is None):
        raise UiError(HTTPStatus.BAD_REQUEST, "a git repository's skills load at a tag: give the repository and the tag")
    try:
        if skills_git is not None:
            return [f"--skills-git={check_url(skills_git)}", f"--skills-tag={check_tag(skills_tag)}"]
        if skills_s3 is not None:
            choice = s3_path(skills_s3)
            return [f"--skills-s3=s3://{choice.bucket}/{choice.path}"]
    except SkillSourceError as e:
        raise UiError(HTTPStatus.BAD_REQUEST, str(e)) from e
    if skills_dir is None:
        if skills_ref is not None:
            raise UiError(HTTPStatus.BAD_REQUEST, "a skills version needs a skills folder")
        return []
    folder = Path(skills_dir).expanduser()
    if not folder.is_dir():
        raise UiError(HTTPStatus.BAD_REQUEST, f"skills folder {skills_dir} is not a directory")
    if skills_ref is not None and (not skills_ref.strip() or skills_ref.startswith("-")):
        raise UiError(HTTPStatus.BAD_REQUEST, f"{skills_ref!r} is not a branch or commit name")
    return ["--skills-dir", str(folder.resolve()), *([f"--skills-ref={skills_ref}"] if skills_ref is not None else [])]


def _skills_catalog(state: UiState) -> dict[str, Any]:
    skills = load_settings(state.settings_file).skills
    return {"local_dir": str(skills.local_dir) if skills is not None else None,
            "bucket": skills.bucket if skills is not None else None}


def git_repositories(state: UiState) -> dict[str, Any]:
    return {"repositories": read_repositories(state.sources_file)}


def add_git_repository(state: UiState, text: str) -> dict[str, Any]:
    """Add a git repository once your own git reaches it; see git_skills."""
    try:
        return {"url": add_repository(state.sources_file, text, git_tags)}
    except SkillSourceError as e:
        raise UiError(HTTPStatus.BAD_REQUEST, str(e)) from e


def remove_git_repository(state: UiState, url: str) -> dict[str, Any]:
    try:
        remove_repository(state.sources_file, url)
    except SkillSourceError as e:
        raise UiError(HTTPStatus.NOT_FOUND, str(e)) from e
    return {"removed": url}


def git_repository_tags(state: UiState, url: str) -> dict[str, Any]:
    """An added repository's tags, newest version first. Its own route, not the catalog, which the page reloads
    often: one ls-remote per change of repository is enough."""
    if url not in read_repositories(state.sources_file):
        raise UiError(HTTPStatus.NOT_FOUND, f"{url} is not one of the git repositories in {state.sources_file}; add it first")
    try:
        tags = git_tags(url)
    except SkillSourceError as e:
        raise UiError(HTTPStatus.BAD_GATEWAY, str(e)) from e
    return {"url": url, "tags": [tag._asdict() for tag in tags]}


def _workbench(args: list[str], profile: str) -> list[str]:
    """The run command, under the page's AWS profile, passed in = form so it cannot be read as an option."""
    return [sys.executable, "-m", "workbench.cli", f"--aws-profile={profile}", *args]


def _tail(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_bytes()[-OUTPUT_TAIL_CHARS:].decode("utf-8", errors="replace")


def _handler_for(state: UiState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "workbench"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (the base class names it format)
            pass  # requests are not logged; every failure is answered to the page

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def _dispatch(self, method: str) -> None:
            try:
                self._check_host()
                if method == "GET" and self.path in STATIC_FILES:
                    self._static(*STATIC_FILES[self.path])
                    return
                self._check_token()
                self._route(method)
            except UiError as e:
                self._json(e.status, {"error": str(e)})
            except WorkbenchError as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except (BrokenPipeError, ConnectionResetError):
                pass  # the page went away mid-answer; nothing is left to tell it

        def _route(self, method: str) -> None:
            route = urlsplit(self.path)
            if method == "GET" and route.path == "/api/catalog":
                self._json(HTTPStatus.OK, catalog(state))
                return
            if method == "GET" and route.path == "/api/setup":
                self._json(HTTPStatus.OK, run_setup(state))
                return
            if method == "GET" and route.path == "/api/callers":
                self._json(HTTPStatus.OK, list_callers(state))
                return
            if method == "POST" and route.path == "/api/callers/read":
                self._json(HTTPStatus.OK, read_callers(state))
                return
            if method == "GET" and route.path == "/api/skills/versions":
                folders = parse_qs(route.query).get("dir", [])
                if len(folders) != 1:
                    raise UiError(HTTPStatus.BAD_REQUEST, "give one skills folder as ?dir=")
                self._json(HTTPStatus.OK, skill_versions(folders[0]))
                return
            if method == "GET" and route.path == "/api/skills/git":
                self._json(HTTPStatus.OK, git_repositories(state))
                return
            if method == "POST" and route.path == "/api/skills/git":
                self._json(HTTPStatus.CREATED, add_git_repository(state, _text(self._body(), "url")))
                return
            if method == "POST" and route.path == "/api/skills/git/remove":
                self._json(HTTPStatus.OK, remove_git_repository(state, _text(self._body(), "url")))
                return
            if method == "GET" and route.path == "/api/skills/git/tags":
                urls = parse_qs(route.query).get("url", [])
                if len(urls) != 1:
                    raise UiError(HTTPStatus.BAD_REQUEST, "give one git repository as ?url=")
                self._json(HTTPStatus.OK, git_repository_tags(state, urls[0]))
                return
            if method == "GET" and route.path == "/api/agentcore/harnesses":
                self._json(HTTPStatus.OK, harnesses(state))
                return
            if method == "GET" and route.path == "/api/aws/profile":
                self._json(HTTPStatus.OK, aws_profile(state))
                return
            if method == "POST" and route.path == "/api/aws/profile":
                self._json(HTTPStatus.OK, set_aws_profile(state, _text(self._body(), "profile")))
                return
            if method == "POST" and route.path == "/api/asks":
                body = self._body()
                self._json(HTTPStatus.ACCEPTED,
                           {"run_id": start_ask(state, _text(body, "harness"), _text(body, "text"), _choices(body))})
                return
            if method == "POST" and route.path == "/api/runs":
                body = self._body()
                self._json(HTTPStatus.ACCEPTED,
                           {"run_id": start_run(state, _text(body, "caller"), _text(body, "job"), _choices(body))})
                return
            if method == "POST" and route.path == "/api/callers/asks":
                body = self._body()
                self._json(HTTPStatus.ACCEPTED,
                           {"run_id": start_caller_ask(state, _text(body, "caller"), _text(body, "text"), _choices(body))})
                return
            match = RUN_ROUTE.fullmatch(route.path)
            if match is None:
                raise UiError(HTTPStatus.NOT_FOUND, f"no route {method} {self.path}")
            run_id, action = match.groups()
            if method == "POST" and action == "reply":
                body = self._body()
                self._json(HTTPStatus.ACCEPTED, {"run_id": start_reply(state, run_id, _text(body, "text"), _choices(body))})
            elif method == "POST" and action == "rerun":
                self._json(HTTPStatus.ACCEPTED, {"run_id": start_rerun(state, run_id, _choices(self._body()))})
            elif method == "POST" and action == "stop":
                stop_run(state, run_id)
                self._json(HTTPStatus.OK, {"stopped": run_id})
            elif method == "GET" and action == "events":
                self._stream(run_id)
            else:
                raise UiError(HTTPStatus.NOT_FOUND, f"no route {method} {self.path}")

        def _check_host(self) -> None:
            if self.headers.get("Host") not in {f"127.0.0.1:{state.port}", f"localhost:{state.port}"}:
                raise UiError(HTTPStatus.FORBIDDEN, "this server answers only to its own address")

        def _check_token(self) -> None:
            if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, ""), state.token):
                raise UiError(HTTPStatus.FORBIDDEN, "missing or wrong session token; open the URL the server printed")

        def _body(self) -> dict[str, Any]:
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                raise UiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send application/json")
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY_BYTES:
                raise UiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large")
            try:
                body = json.loads(self.rfile.read(length) or b"null")
            except ValueError as e:
                raise UiError(HTTPStatus.BAD_REQUEST, f"request body is not JSON: {e}") from e
            if not isinstance(body, dict):
                raise UiError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
            return body

        def _static(self, name: str, content_type: str) -> None:
            data = (STATIC_DIR / name).read_bytes()
            self.send_response(HTTPStatus.OK)
            self._headers(content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self, status: HTTPStatus, data: dict[str, Any]) -> None:
            payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self._headers("application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _stream(self, run_id: str) -> None:
            require_run_dir(state, run_id)  # a missing run is answered 404 before the stream starts
            self.send_response(HTTPStatus.OK)
            self._headers("application/x-ndjson; charset=utf-8")
            self.end_headers()

            def send(event: dict[str, Any]) -> None:
                self.wfile.write(json.dumps(event, ensure_ascii=False, default=str).encode("utf-8") + b"\n")
                self.wfile.flush()

            try:
                stream_run(state, run_id, send)
            except WorkbenchError as e:  # the status line has gone out, so the error travels in the stream
                send({"kind": "stream_error", "error": str(e)})

        def _headers(self, content_type: str) -> None:
            self.send_header("Content-Type", content_type)
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)

    return Handler


def _text(body: dict[str, Any], key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str):
        raise UiError(HTTPStatus.BAD_REQUEST, f"{key} must be a string")
    return value


def _optional_text(body: dict[str, Any], key: str) -> str | None:
    value = body.get(key)
    if value is not None and not isinstance(value, str):
        raise UiError(HTTPStatus.BAD_REQUEST, f"{key} must be a string or null")
    return value


def _choices(body: dict[str, Any]) -> SetupChoices:
    tools = body.get("opt_in_tools")
    if tools is not None and not (isinstance(tools, list) and all(isinstance(tool, str) for tool in tools)):
        raise UiError(HTTPStatus.BAD_REQUEST, "opt_in_tools must be a list of strings or null")
    return SetupChoices(
        skills_dir=_optional_text(body, "skills_dir"),
        skills_ref=_optional_text(body, "skills_ref"),
        skills_git=_optional_text(body, "skills_git"),
        skills_tag=_optional_text(body, "skills_tag"),
        skills_s3=_optional_text(body, "skills_s3"),
        opt_in_tools=tuple(tools or ()),
    )
