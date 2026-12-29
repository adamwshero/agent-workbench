"""Callers: a harness, and what your code sends it with every message, read from where you define them.

The [callers] table of workbench.toml points at that place: a folder with one TOML or JSON file per caller, or a command
that prints them all as one JSON object, whatever they are written in. Nothing read is kept: the page reads them to list
them, and each run reads them again.

A caller holds:
  harness   the harness's name, id or ARN. A name is looked up in the account the run uses; an ARN ties it to one.
  prompt    optional: the message, with a $field wherever one of a job's fields goes. Without it, you type the message.
  request   optional: InvokeHarness parameters, named as AWS names them, so your code can send the same ones.
Any other key is your own code's business. It is not sent, and it is named rather than dropped in silence. A null, which
is how Terraform prints an optional attribute, is a key that is not there.

A job is a saved input for a caller: <jobs_dir>/<caller>/<job>.json, a JSON object with the fields that fill its prompt.
"""

import json
import os
import re
import subprocess
import tomllib
from functools import cache
from pathlib import Path
from string import Template
from typing import Any, NamedTuple

import botocore.session
from botocore.model import ListShape, Shape, StructureShape
from botocore.validate import ParamValidator

from workbench.errors import CallerError
from workbench.settings import CallerCommand, CallerFolder, Settings, require_callers

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # a caller's or a job's: one file name, so never a path
KEYS = ("harness", "prompt", "request")
# The InvokeHarness parameters a caller's runs send. The others name a session, a person or a deployed endpoint, which
# are your service's, not a test run's.
SENT = ("systemPrompt", "model", "tools", "skills", "allowedTools", "maxIterations", "maxTokens", "timeoutSeconds")
COMMAND_SECONDS = 120
SHOWN_LINES = 8  # how much of a failed command's own error is passed on
TERMINAL_CODES = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # colours, which some programs write to a pipe too
HIDDEN = "(not saved)"
HOST = re.compile(r"(https?://)(?:[^/?#]*@)?([^/?#@]+)")
ECHOED = re.compile(r", value: .*?(?=, (?:type: <class|valid min))", re.DOTALL)  # botocore repeats the wrong value


class Caller(NamedTuple):
    """One caller, checked.

    request: the InvokeHarness parameters to send, only those in SENT.
    unused: the keys it has that a run does not send, such as request.qualifier or slack_channel, AWS's own first.
    """

    name: str
    harness: str
    prompt: str | None
    request: dict[str, Any]
    unused: tuple[str, ...]


class Job(NamedTuple):
    """One of a caller's jobs: the fields that fill its prompt."""

    name: str
    fields: dict[str, Any]


def read_definitions(settings: Settings) -> dict[str, Any]:
    """Every caller by name, as it is defined right now and not yet checked. One whose file cannot be read is its
    CallerError, so the others can still be listed."""
    source = require_callers(settings).source
    return _from_folder(source) if isinstance(source, CallerFolder) else _from_command(source, settings)


def load_caller(definitions: dict[str, Any], name: str) -> Caller:
    """One caller out of read_definitions, checked. A mistake in it is refused: a run would otherwise go ahead as
    something else, and look fine."""
    if name not in definitions:
        raise CallerError(f"no caller {name!r}; the callers are: {', '.join(sorted(definitions)) or 'none'}")
    _check_name(name)
    data = definitions[name]
    if isinstance(data, CallerError):
        raise data
    if not isinstance(data, dict):
        raise CallerError(f"caller {name} is a {type(data).__name__}, not an object with harness, prompt and request")
    data = {key: value for key, value in data.items() if value is not None}
    harness = data.get("harness")
    if not isinstance(harness, str) or not harness.strip():
        raise CallerError(f"caller {name}: harness must be a harness's name, id or ARN")
    prompt = data.get("prompt")
    if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
        raise CallerError(f"caller {name}: prompt must be text; leave it out to type each message yourself")
    if prompt is not None and not Template(prompt).is_valid():
        raise CallerError(f"caller {name}: prompt has a $ that no field name follows; write $$ for a dollar sign")
    request = _checked_request(name, data.get("request", {}))
    return Caller(
        name=name,
        harness=harness.strip(),
        prompt=prompt.strip() if prompt is not None else None,
        request={key: value for key, value in request.items() if key in SENT},
        unused=(*(f"request.{key}" for key in request if key not in SENT), *(key for key in data if key not in KEYS)),
    )


def job_names(jobs_dir: Path, caller: Caller) -> list[str]:
    return sorted(path.stem for path in _files(jobs_dir / caller.name, (".json",)))


def load_job(jobs_dir: Path, caller: Caller, name: str) -> Job:
    """Read <jobs_dir>/<caller>/<name>.json."""
    names = job_names(jobs_dir, caller)
    if name not in names:
        raise CallerError(f"caller {caller.name} has no job {name!r} in {jobs_dir / caller.name}; its jobs are: "
                          f"{', '.join(names) or 'none'}")
    _check_name(name)
    fields = _read_file(jobs_dir / caller.name / f"{name}.json")
    if not isinstance(fields, dict):
        raise CallerError(f"job {name} of caller {caller.name} is a {type(fields).__name__}, not a JSON object")
    return Job(name=name, fields=fields)


def prompt_fields(caller: Caller) -> list[str]:
    """The fields the caller's prompt needs from every job."""
    return Template(caller.prompt).get_identifiers() if caller.prompt is not None else []


def fill_prompt(caller: Caller, job: Job) -> str:
    """The message a job sends: the caller's prompt with the job's fields in place, text as it is and anything else as
    JSON. A job may hold more fields than the prompt uses."""
    if caller.prompt is None:
        raise CallerError(f"caller {caller.name} has no prompt for job {job.name} to fill; type the message instead")
    missing = [field for field in prompt_fields(caller) if field not in job.fields]
    if missing:
        raise CallerError(f"job {job.name} has no {', '.join(missing)}, which the prompt of caller {caller.name} needs")
    message = Template(caller.prompt).substitute({
        field: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) for field, value in job.fields.items()
    })
    if not message.strip():
        raise CallerError(f"job {job.name} fills the prompt of caller {caller.name} with nothing, so there is no message")
    return message


def functions(caller: Caller) -> list[str]:
    """The names of the caller's inline functions. The harness runs nothing for one: it hands the call back and waits,
    so a caller uses one to get its result as data."""
    return [tool["name"] for tool in caller.request.get("tools", []) if tool["type"] == "inline_function"]


def recorded(caller: Caller) -> dict[str, Any]:
    """The caller as a run saves it: all of it but what can hold a key, an MCP server's headers and its URL past the
    host."""
    tools = caller.request.get("tools")
    return {**caller._asdict(), "request": {**caller.request, **({"tools": [_without_keys(tool) for tool in tools]} if tools else {})}}


def _from_folder(source: CallerFolder) -> dict[str, Any]:
    """The folder's files by caller name. Folders in it, such as one for the callers' jobs, are left alone."""
    definitions: dict[str, Any] = {}
    for path in _files(source.dir, (".json", ".toml")):
        if path.stem in definitions:
            definitions[path.stem] = CallerError(f"{source.dir} has both {path.stem}.json and {path.stem}.toml; keep one")
            continue
        try:
            definitions[path.stem] = _read_file(path)
        except CallerError as e:
            definitions[path.stem] = e
    return definitions


def _from_command(source: CallerCommand, settings: Settings) -> dict[str, Any]:
    """What the command prints, under the AWS profile and region in use, so it can read the callers of the account the
    page shows. It gets no terminal to ask anything on, and no shell reads its arguments."""
    shown = source.label()
    environment = {**os.environ, "AWS_PROFILE": settings.aws_profile, "AWS_REGION": settings.aws_region,
                   "AWS_DEFAULT_REGION": settings.aws_region}
    try:
        result = subprocess.run(source.command, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                timeout=COMMAND_SECONDS, check=False, env=environment)
    except subprocess.TimeoutExpired as e:
        raise CallerError(f"{shown} did not finish in {COMMAND_SECONDS} seconds") from e
    except (OSError, UnicodeDecodeError) as e:
        raise CallerError(f"cannot run {shown}: {e}") from e
    if result.returncode != 0:
        said = TERMINAL_CODES.sub("", result.stderr).strip().splitlines()[-SHOWN_LINES:]
        raise CallerError("\n".join([f"{shown} exited {result.returncode}", *said]))
    try:
        definitions = json.loads(result.stdout)
    except ValueError as e:
        raise CallerError(f"{shown} must print your callers as JSON and nothing else: {e}") from e
    if not isinstance(definitions, dict):
        raise CallerError(f"{shown} printed a JSON {type(definitions).__name__}, not one object with each caller under "
                          "its name")
    return definitions


def _files(folder: Path, suffixes: tuple[str, ...]) -> list[Path]:
    """The folder's files with these suffixes. Hidden files, such as an editor's, are left out."""
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir()
                  if path.suffix in suffixes and not path.name.startswith(".") and path.is_file())


def _read_file(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
        return json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except (OSError, ValueError) as e:
        raise CallerError(f"cannot read {path}: {e}") from e


def _check_name(name: str) -> None:
    if not NAME.fullmatch(name):
        raise CallerError(f"rename {name!r}: a caller's or job's name is up to 64 letters, digits, '.', '_' and '-', "
                          "starting with a letter or digit")


def _checked_request(name: str, request: Any) -> dict[str, Any]:
    """The caller's request, checked against AWS's own definition of InvokeHarness, so a mistake is named here and not
    by a run."""
    if not isinstance(request, dict):
        raise CallerError(f"caller {name}: request must be an object of InvokeHarness parameters")
    shape = _invoke_harness()
    request = _without_nulls(request, shape)
    unknown = [key for key in request if key not in shape.members]
    if unknown:
        raise CallerError(f"caller {name}: InvokeHarness has no {', '.join(unknown)}; a caller's request can hold "
                          f"{', '.join(SENT)}")
    problems = [f"request.{key}: {problem}" for key in SENT if key in request
                for problem in ECHOED.sub("", ParamValidator().validate(request[key], shape.members[key]).generate_report()).splitlines()]
    if problems:
        raise CallerError("\n".join([f"caller {name}: AWS would refuse its request", *problems]))
    _check_tools(name, request.get("tools", []))
    return request


def _without_nulls(value: Any, shape: Shape) -> Any:
    """A request without its nulls, which boto3 refuses. A JSON document in it, such as an inline function's schema, is
    sent as it is."""
    if getattr(shape, "is_document_type", False):
        return value
    if isinstance(value, dict) and isinstance(shape, StructureShape):
        return {key: _without_nulls(item, shape.members[key]) if key in shape.members else item
                for key, item in value.items() if item is not None}
    if isinstance(value, list) and isinstance(shape, ListShape):
        return [_without_nulls(item, shape.member) for item in value]
    return value


def _check_tools(name: str, tools: list[dict[str, Any]]) -> None:
    """A run allows an inline function by its name, so the name must be there and belong to nothing else."""
    if any(tool["type"] == "inline_function" and not tool.get("name") for tool in tools):
        raise CallerError(f"caller {name}: each inline_function in request.tools needs a name")
    names = [tool["name"] for tool in tools if tool.get("name")]
    twice = sorted({tool for tool in names if names.count(tool) > 1})
    if twice:
        raise CallerError(f"caller {name}: request.tools has more than one tool named {', '.join(twice)}")


def _without_keys(tool: dict[str, Any]) -> dict[str, Any]:
    server = (tool.get("config") or {}).get("remoteMcp")
    if server is None:
        return tool
    host = HOST.match(server["url"])
    shown = {**server, "url": f"{host[1]}{host[2]}/{HIDDEN}" if host else HIDDEN,
             **({"headers": {name: HIDDEN for name in server["headers"]}} if "headers" in server else {})}
    return {**tool, "config": {**tool["config"], "remoteMcp": shown}}


@cache
def _invoke_harness() -> StructureShape:
    """What InvokeHarness takes, from the definition boto3 itself sends requests by. No profile is needed for that, and a
    session that looks for one stops when your shell's AWS_PROFILE names one you do not have."""
    without_profile = botocore.session.Session(session_vars={"profile": (None, None, None, None)})
    return without_profile.get_service_model("bedrock-agentcore").operation_model("InvokeHarness").input_shape
