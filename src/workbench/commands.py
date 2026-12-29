"""The workbench's commands: message a harness, alone or through a caller, reply in the session, and run a first turn
again."""

import os
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple, TextIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from workbench import harness_direct, runs
from workbench.callers import Caller, Job, fill_prompt, functions, load_caller, load_job, read_definitions, recorded
from workbench.errors import SettingsError, ThreadError
from workbench.events import Emit, emitter, jsonl_sink, terminal_sink
from workbench.git_skills import clone_tag
from workbench.harness_view import harness_proxy
from workbench.settings import Settings, require_callers, require_skills
from workbench.skill_sources import (GitSkills, S3Skills, SkillsChoice, changes_vs_deployed, describe_choice, listed_git,
                                     listed_s3, listed_skills, local_skills_at, local_skills_on_disk, repository_skills,
                                     s3_skills, upload, upload_prefix, with_uploaded_skills)

# Credentials in the environment would win over aws_profile for every boto3 client in the process.
CREDENTIAL_VARIABLES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
AWS_RETRIES = Config(retries={"mode": "standard", "max_attempts": 3})

SkillSource = SkillsChoice | GitSkills | S3Skills  # a local folder, a git repository at a tag, or an S3 path
ReadCallers = Callable[[], dict[str, Any]]  # reads every caller's definition, called only when a run has a caller


class Turn(NamedTuple):
    """What a run sends."""

    message: str
    caller: Caller | None  # whose request parameters go with the message; None sends it to the harness alone
    job: Job | None  # the caller's job that filled the message; None for a message you typed, such as a reply


class RunOptions(NamedTuple):
    """Everything about a run besides its harness and message. All of it is recorded in the run's meta.json."""

    run_id: str
    parent: str | None  # the run this one replies to
    opt_in_flag: tuple[str, ...]  # tools opted in for this run only
    skills: SkillSource | None  # where the skills load from instead of as deployed; None loads them as deployed
    rerun_of: str | None  # the run whose message this one sends again


def ask_harness(settings: Settings, harness_ref: str, message: str, runs_dir: Path, options: RunOptions, out: TextIO
                ) -> Path:
    """Message an AgentCore harness, in a new session: its own model, system prompt and skills answer, with only the
    skills tool and your opt-ins allowed (see harness_direct). options.skills replaces the harness's skills that the
    source holds, for this run only. The run is saved in runs_dir/<options.run_id>/, whose path is returned."""
    return _ask(settings, harness_ref, Turn(message, None, None), uuid.uuid4().hex, runs_dir, options, out)


def run_caller(settings: Settings, caller_name: str, job_name: str, runs_dir: Path, options: RunOptions, out: TextIO) -> Path:
    """Run a caller with one of its jobs: message the harness it names, in a new session, as ask_harness does, with the
    parameters the caller sends (see callers)."""
    caller = load_caller(read_definitions(settings), caller_name)
    job = load_job(require_callers(settings).jobs_dir, caller, job_name)
    return _ask(settings, caller.harness, Turn(fill_prompt(caller, job), caller, job), uuid.uuid4().hex, runs_dir, options, out)


def ask_caller(settings: Settings, caller_name: str, message: str, runs_dir: Path, options: RunOptions, out: TextIO) -> Path:
    """Run a caller with a message you typed, sent as it is, for one whose message your own code builds."""
    caller = load_caller(read_definitions(settings), caller_name)
    return _ask(settings, caller.harness, Turn(message, caller, None), uuid.uuid4().hex, runs_dir, options, out)


def ask_again(settings: Settings, runs_dir: Path, original: str, options: RunOptions, out: TextIO) -> Path:
    """Run a first turn again, in a new session."""
    harness_ref, turn = turn_again(partial(read_definitions, settings), runs_dir, original)
    return _ask(settings, harness_ref, turn, uuid.uuid4().hex, runs_dir, options._replace(rerun_of=original), out)


def turn_again(read_callers: ReadCallers, runs_dir: Path, original: str) -> tuple[str, Turn]:
    """The harness and the turn that running a run again sends: your message as it was, or the caller's prompt as it is
    defined now, filled with the same job's fields, so an edited prompt is tried on the same input.

    A reply is refused: its session already holds its turn, so sending it there again would answer it twice, and a new
    session would not hold the turns before it."""
    run_dir = runs.find_run(runs_dir, original)
    meta = runs.read_meta(run_dir)
    if meta.get("parent"):
        raise ThreadError(f"run {original} is a reply in a harness session; run its first turn again instead")
    sent = runs.read_job(run_dir)
    if meta.get("caller") is None:
        return meta["harness"]["ref"], Turn(sent["prompt"], None, None)
    caller = load_caller(read_callers(), meta["caller"])
    if meta["job"] is None:
        return caller.harness, Turn(sent["prompt"], caller, None)
    job = Job(name=meta["job"], fields=sent["fields"])
    return caller.harness, Turn(fill_prompt(caller, job), caller, job)


def reply_job(settings: Settings, runs_dir: Path, question: str, options: RunOptions, out: TextIO) -> Path:
    """Continue a run, options.parent, with the user's next message, in the same harness session, which keeps the
    conversation. A session the harness has let expire starts again without the earlier turns, and the harness does not
    say so."""
    if options.parent is None:
        raise ThreadError("a reply needs the run it replies to")
    harness, caller = reply_target(partial(read_definitions, settings), runs_dir, options.parent)
    return _ask(settings, harness["arn"], Turn(question, caller, None), harness["session"], runs_dir, options, out)


def reply_target(read_callers: ReadCallers, runs_dir: Path, parent: str) -> tuple[dict[str, Any], Caller | None]:
    """The harness session a reply to this run continues, and the caller it goes through, as it is defined now.

    Only the session's newest turn can be replied to: the session already holds every later turn, so a reply to an
    earlier one would be answered with turns its run does not show. A caller that now names another harness is refused:
    its tools were allowed for that one, not for the one this conversation is with."""
    previous = runs.find_run(runs_dir, parent)
    meta = runs.read_meta(previous)
    harness = meta["harness"]
    turns = runs.harness_turns(runs_dir, harness["session"])
    if turns and turns[-1] != previous.name:
        raise ThreadError(f"run {previous.name} is not the newest turn in its harness session, which already holds "
                          f"{turns[-1]}; reply to {turns[-1]} instead")
    _check_answered(previous)
    if meta.get("caller") is None:
        return harness, None
    caller = load_caller(read_callers(), meta["caller"])
    before = runs.read_job(previous)["caller"]["harness"]
    if caller.harness != before:
        raise ThreadError(f"caller {caller.name} now names harness {caller.harness}, and this conversation is with "
                          f"{before}; start a new run instead")
    return harness, caller


def _check_answered(run_dir: Path) -> None:
    """Refuse a reply to a run that did not complete: it has no answer a reply could continue from. One that ended by
    calling a caller's inline function is refused too: its session takes nothing until that call gets a result."""
    outcomes = [e["outcome"] for e in runs.run_events(run_dir) if e["kind"] == "outcome"]
    if not outcomes or outcomes[-1]["outcome"] != "completed":
        raise ThreadError(f"run {run_dir.name} did not complete with an answer, so there is nothing to continue from")
    calls = outcomes[-1]["result"].get("calls", [])
    if calls:
        raise ThreadError(f"run {run_dir.name} ended by calling {', '.join(call['function'] for call in calls)}, and its "
                          "session takes no message until your code returns that call's result; run it again instead")


def _ask(settings: Settings, harness_ref: str, turn: Turn, session_id: str, runs_dir: Path, options: RunOptions,
         out: TextIO) -> Path:
    """Send one turn, and record the run and its events around it."""
    run_id, parent, opt_in_flag, skills, rerun_of = options
    _use_aws_profile(settings)
    session = boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region)
    identity = _identity(settings, session)
    run_settings = settings._replace(
        opt_in_tools=settings.opt_in_tools + tuple(t for t in opt_in_flag if t not in settings.opt_in_tools)
    )
    harness = {"ref": harness_ref, "session": session_id}
    names = {"caller": turn.caller.name if turn.caller is not None else None,
             "job": turn.job.name if turn.job is not None else None}
    run_dir = runs.create_run(runs_dir, run_id, {
        "parent": parent,
        "started": _now(),
        **names,
        "opt_in_tools": {"settings": list(settings.opt_in_tools), "flag": list(opt_in_flag)},
        "skills_dir": str(skills.folder) if isinstance(skills, SkillsChoice) else None,
        "skills_ref": skills.ref if isinstance(skills, SkillsChoice) else None,
        "skills_commit": skills.commit if isinstance(skills, SkillsChoice) else None,
        "skills_git": {**skills._asdict(), "commit": None} if isinstance(skills, GitSkills) else None,
        "skills_s3": skills._asdict() if isinstance(skills, S3Skills) else None,
        "rerun_of": rerun_of,
        "harness": harness,
    }, _sent(turn))
    started = time.monotonic()
    emit = emitter([terminal_sink(out), jsonl_sink(run_dir / "events.jsonl")], started)
    emit("run_started", {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "parent": parent,
        "rerun_of": rerun_of,
        **names,
        "unused": list(turn.caller.unused) if turn.caller is not None else [],
        "identity": identity,
        "opt_in_settings": list(settings.opt_in_tools),
        "opt_in_flag": list(opt_in_flag),
        "harness": harness,
    })
    try:
        outcome = _run_direct(run_settings, session, harness_ref, session_id, turn, run_dir, skills, emit)
    except Exception as e:  # recorded in the run's history, then raised unchanged
        runs.update_meta(run_dir, {"finished": _now(), "outcome": "error", "error": f"{type(e).__name__}: {e}"})
        emit("run_error", {"error_type": type(e).__name__, "error": str(e)})
        raise
    emit("outcome", {"outcome": outcome})
    runs.update_meta(run_dir, {
        "finished": _now(),
        "outcome": outcome["outcome"],
        "session_ids": [e["session_id"] for e in runs.run_events(run_dir) if e["kind"] == "harness_call"],
    })
    emit("run_finished", {"seconds": round(time.monotonic() - started, 1)})
    return run_dir


def _sent(turn: Turn) -> dict[str, Any]:
    """The run's job.json: the message, and for a caller's run the job's fields that filled it and the caller as it was
    defined, so a run says what it tested after the definition has changed."""
    return {"prompt": turn.message,
            **({"fields": turn.job.fields} if turn.job is not None else {}),
            **({"caller": recorded(turn.caller)} if turn.caller is not None else {})}


def _run_direct(settings: Settings, session: boto3.Session, harness_ref: str, session_id: str, turn: Turn, run_dir: Path,
                skills: SkillSource | None, emit: Emit) -> dict[str, Any]:
    """Find the harness, plan its tools, place its skills, then send the turn and read the answer from the stream."""
    control = session.client("bedrock-agentcore-control", config=AWS_RETRIES)
    harness = harness_direct.find_harness(harness_direct.list_harnesses(control), harness_ref)
    config = harness_direct.harness_settings(control, harness)
    runs.update_meta(run_dir, {"harness": {"ref": harness_ref, "session": session_id, "id": harness.id, "name": harness.name,
                                           "arn": harness.arn, "model_id": config.model_id}})
    caller_request = turn.caller.request if turn.caller is not None else {}
    handed_back = functions(turn.caller) if turn.caller is not None else []
    tools = harness_direct.run_tools(handed_back, caller_request.get("allowedTools") if turn.caller is not None else [],
                                     settings.callers.may_call if settings.callers is not None else (), settings.opt_in_tools)
    emit("tool_plan", harness_direct.tool_plan(config, tools))
    # A caller that names skills replaces the harness's, so its own are the ones a skill source stands in for.
    entry: dict[str, Any] = {"name": harness.name, "skills": list(caller_request.get("skills", config.skills)),
                             "named_by": turn.caller.name if turn.caller is not None and "skills" in caller_request else None}
    if isinstance(skills, SkillsChoice):
        entry = _with_local_skills(settings, session, entry, skills, run_dir, emit)
    elif isinstance(skills, GitSkills):
        entry = _with_git_skills(settings, session, entry, skills, run_dir, emit)
    elif isinstance(skills, S3Skills):
        entry = _with_s3_skills(session, entry, skills, emit)
    else:
        emit("skill_sources", {"skills_dir": None, "ref": None, "checkout": None, "named_by": entry["named_by"],
                               "skills": listed_skills(entry, [], {}, {})})
    client = harness_proxy(harness_direct.harness_client(session), settings.session_prefix, emit)
    fields = harness_direct.request(harness.arn, session_id, turn.message, tools,
                                    entry["skills"] if skills is not None else None, caller_request)
    return harness_direct.outcome(client.invoke_harness(**fields)["stream"], handed_back)


def _with_local_skills(settings: Settings, session: boto3.Session, entry: dict[str, Any], skills: SkillsChoice,
                       run_dir: Path, emit: Emit) -> dict[str, Any]:
    """Upload the harness's skills that the chosen folder holds, on disk or at its commit, and point this run's
    entry at the uploads."""
    local = local_skills_at(entry, skills) if skills.commit is not None else local_skills_on_disk(entry, skills.folder)
    uris = upload(local, session.client("s3", config=AWS_RETRIES), require_skills(settings).bucket,
                  upload_prefix(settings.session_prefix, run_dir.name))
    emit("skill_sources", {
        "skills_dir": str(skills.folder),
        "ref": skills.ref,
        "checkout": describe_choice(skills),
        "named_by": entry["named_by"],
        "skills": listed_skills(entry, local, uris, changes_vs_deployed(entry, local, skills)),
    })
    return with_uploaded_skills(entry, uris)


def _with_git_skills(settings: Settings, session: boto3.Session, entry: dict[str, Any], choice: GitSkills, run_dir: Path,
                     emit: Emit) -> dict[str, Any]:
    """Upload the harness's skills that the repository holds at the tag, and point this run's entry at the uploads. The
    tag is resolved to its commit once and recorded, so the run says exactly what it tested."""
    where = f"{choice.url} at {choice.tag}"
    with tempfile.TemporaryDirectory(prefix="workbench-git-") as tmp:
        repository = Path(tmp) / "repository.git"
        commit = clone_tag(choice.url, choice.tag, repository)
        runs.update_meta(run_dir, {"skills_git": {**choice._asdict(), "commit": commit}})
        local = repository_skills(entry, repository, commit, where)
    uris = upload(local, session.client("s3", config=AWS_RETRIES), require_skills(settings).bucket,
                  upload_prefix(settings.session_prefix, run_dir.name))
    emit("skill_sources", {"skills_dir": None, "ref": choice.tag, "checkout": f"{where} ({commit[:12]})", "git": choice.url,
                           "named_by": entry["named_by"], "skills": listed_git(entry, where, local, uris)})
    return with_uploaded_skills(entry, uris)


def _with_s3_skills(session: boto3.Session, entry: dict[str, Any], choice: S3Skills, emit: Emit) -> dict[str, Any]:
    """Point this run's entry at the harness's skills that the S3 path holds; nothing is uploaded."""
    uris = s3_skills(entry, session.client("s3", config=AWS_RETRIES), choice)
    where = f"s3://{choice.bucket}/{choice.path}".rstrip("/")
    emit("skill_sources", {"skills_dir": None, "ref": None, "checkout": where, "s3": where, "named_by": entry["named_by"],
                           "skills": listed_s3(entry, uris)})
    return with_uploaded_skills(entry, uris)


def _use_aws_profile(settings: Settings) -> None:
    """Point every boto3 client in the process at aws_profile."""
    conflicting = [name for name in CREDENTIAL_VARIABLES if name in os.environ]
    if conflicting:
        raise SettingsError(f"unset {', '.join(conflicting)}: they would override aws_profile {settings.aws_profile}")
    os.environ["AWS_PROFILE"] = settings.aws_profile
    os.environ["AWS_DEFAULT_REGION"] = settings.aws_region


def _identity(settings: Settings, session: boto3.Session) -> str:
    """The AWS identity the run acts as."""
    try:
        return session.client("sts", config=AWS_RETRIES).get_caller_identity()["Arn"]
    except (BotoCoreError, ClientError) as e:
        raise SettingsError(
            f"AWS credentials for profile {settings.aws_profile} failed ({e}); "
            f"run aws sso login --profile {settings.aws_profile}"
        ) from e


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
