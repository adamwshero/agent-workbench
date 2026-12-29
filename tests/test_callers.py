"""A caller decides which harness a run reaches, what it is told and which tools it asks for. Its definition is your
service's own, read where it is, so a mistake must stop the run and say where, never run as something else."""

import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from workbench import callers
from workbench.callers import (Job, fill_prompt, functions, job_names, load_caller, load_job, prompt_fields, read_definitions,
                               recorded)
from workbench.errors import CallerError, SettingsError
from workbench.settings import CallerCommand, CallerFolder, CallerSettings, Settings

EXAMPLES = Path(__file__).parent.parent / "callers.example"
NOTES: dict[str, Any] = {
    "harness": "assistant",
    "prompt": "Notes for $version",
    "request": {"systemPrompt": [{"text": "You write notes."}], "maxIterations": 5},
}
NOTES_TOML = """
harness = "assistant"
prompt = "Notes for $version"
[request]
maxIterations = 5
[[request.systemPrompt]]
text = "You write notes."
"""


def _settings(source: CallerFolder | CallerCommand, jobs_dir: Path) -> Settings:
    return Settings(aws_profile="acme-dev", aws_region="eu-west-1", session_prefix="dev-jo", opt_in_tools=(), tool_switches=(),
                    callers=CallerSettings(source=source, jobs_dir=jobs_dir, may_call=()), skills=None)


def _folder(folder: Path) -> Settings:
    return _settings(CallerFolder(folder), folder)


def _program(code: str) -> Settings:
    """A command that runs this Python."""
    return _settings(CallerCommand((sys.executable, "-c", code)), Path("no-jobs"))


def test_a_caller_reads_the_same_wherever_it_is_defined(tmp_path: Path) -> None:
    """A company keeps its callers in its own form. A TOML file, a JSON file and any program's output are one format, so
    moving them changes no run."""
    (tmp_path / "from-toml.toml").write_text(NOTES_TOML, encoding="utf-8")
    (tmp_path / "from-json.json").write_text(json.dumps(NOTES), encoding="utf-8")
    printed = read_definitions(_program(f"print({json.dumps(json.dumps({'from-command': NOTES}))})"))
    found = {**read_definitions(_folder(tmp_path)), **printed}

    read = [load_caller(found, name)._replace(name="notes") for name in ("from-toml", "from-json", "from-command")]

    assert read[0] == read[1] == read[2]
    assert (read[0].harness, read[0].prompt, read[0].request, read[0].unused) == ("assistant", "Notes for $version", NOTES["request"], ())


@pytest.fixture
def typed_ahead() -> Iterator[None]:
    """An answer waiting on this process's own input, for a program that would ask."""
    read, write = os.pipe()
    os.write(write, b"yes")
    os.close(write)
    before = os.dup(0)
    os.dup2(read, 0)
    yield
    os.dup2(before, 0)
    os.close(before)
    os.close(read)


def test_a_command_reads_the_account_the_page_shows_and_can_ask_nothing(monkeypatch: pytest.MonkeyPatch, typed_ahead: None) -> None:
    """Callers often live in the harness's own account, so another profile's would be the wrong ones. A program that waits
    for an answer would hang the page, and a shell would read more into an argument than workbench.toml says."""
    monkeypatch.setenv("AWS_PROFILE", "someone-else")
    settings = _program("import json, os, sys; print(json.dumps({'seen': [os.environ['AWS_PROFILE'], os.environ['AWS_REGION'], "
                        "sys.stdin.read(), sys.argv[1]]}))")
    assert settings.callers is not None and isinstance(settings.callers.source, CallerCommand)
    command = CallerCommand((*settings.callers.source.command, "$HOME; exit 1"))

    found = read_definitions(_settings(command, Path("no-jobs")))

    assert found["seen"] == ["acme-dev", "eu-west-1", "", "$HOME; exit 1"]


@pytest.mark.parametrize("code, message", [
    ("import sys; sys.stderr.write('\\x1b[31mError: \\x1b[0mOutput \"callers\" not found'); sys.exit(1)",
     r'^the command .* exited 1\nError: Output "callers" not found$'),
    ("print('Reading state...'); print('{}')", "must print your callers as JSON and nothing else"),
    ("print('[]')", "printed a JSON list, not one object with each caller under its name"),
    ("import time; time.sleep(30)", "did not finish in 0.2 seconds"),
])
def test_a_command_that_gives_no_callers_says_why(monkeypatch: pytest.MonkeyPatch, code: str, message: str) -> None:
    """The command is someone else's program: its own error is what tells a person to log in, or to fix a path."""
    monkeypatch.setattr(callers, "COMMAND_SECONDS", 0.2 if "sleep" in code else 60)

    with pytest.raises(CallerError, match=f"(?s){message}"):
        read_definitions(_program(code))


def test_a_program_that_is_not_there_is_named() -> None:
    with pytest.raises(CallerError, match="cannot run the command no-such-program --json: "):
        read_definitions(_settings(CallerCommand(("no-such-program", "--json")), Path("no-jobs")))


def test_no_callers_table_says_how_to_point_at_yours(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match=r"no \[callers\] table: point dir .* or command"):
        read_definitions(_folder(tmp_path)._replace(callers=None))


def test_a_caller_that_sets_only_what_it_must_keeps_the_rest_of_the_harness() -> None:
    """A parameter that is not sent is the harness's own; sending an empty one would replace it with nothing. With no
    prompt, your code builds the message, so there is nothing for a job to fill."""
    caller = load_caller({"notes": {"harness": "assistant"}}, "notes")

    assert (caller.harness, caller.prompt, caller.request, functions(caller), prompt_fields(caller)) == ("assistant", None, {}, [], [])
    with pytest.raises(CallerError, match="has no prompt for job patch to fill; type the message"):
        fill_prompt(caller, Job(name="patch", fields={}))


FUNCTION = {"type": "inline_function", "name": "submit", "config": {"inlineFunction": {"description": "d", "inputSchema": {"type": "object"}}}}


@pytest.mark.parametrize("change, message", [
    ({"harness": None}, "harness must be a harness's name, id or ARN"),
    ({"prompt": " "}, "prompt must be text; leave it out"),
    ({"prompt": "Budget $5"}, r"write \$\$ for a dollar sign"),
    ({"request": "You write notes."}, "request must be an object of InvokeHarness parameters"),
    ({"request": {"systemprompt": [{"text": "You write notes."}]}}, "InvokeHarness has no systemprompt; .* systemPrompt, model"),
    ({"request": {"systemPrompt": "You write notes."}}, "request.systemPrompt: Invalid type"),
    ({"request": {"systemPrompt": [{"txt": "You write notes."}]}}, 'request.systemPrompt: Unknown parameter in .*"txt", must be one of: text'),
    ({"request": {"model": {"bedrockModelConfig": {}}}}, 'request.model: Missing required parameter .*"modelId"'),
    ({"request": {"tools": [{"type": "inline_function", "config": FUNCTION["config"]}]}}, "each inline_function in request.tools needs a name"),
    ({"request": {"tools": [FUNCTION, {"type": "agentcore_browser", "name": "submit"}]}}, "more than one tool named submit"),
])
def test_a_definition_with_a_mistake_is_refused_and_named(change: dict[str, Any], message: str) -> None:
    """A misspelled systemPrompt above all: the run would go ahead with the harness's own, and look fine. A tool that
    shares an inline function's name would be allowed along with it."""
    with pytest.raises(CallerError, match=message) as refused:
        load_caller({"notes": {**NOTES, **change}}, "notes")
    assert "caller notes" in str(refused.value)


def test_a_null_is_a_key_that_is_not_there() -> None:
    """Terraform prints an optional attribute nobody set as null, at any depth. boto3 refuses one, and sending it would
    not mean the same. A schema is a document of its own, where null can be a value."""
    schema = {"type": "object", "properties": {"owner": {"enum": ["me", None], "default": None}}, "default": None}
    function = {"type": "inline_function", "name": "submit", "config": {"inlineFunction": {"description": "d", "inputSchema": schema}, "remoteMcp": None}}
    model = {"bedrockModelConfig": {"modelId": "m", "temperature": None}, "openAiModelConfig": None}

    caller = load_caller({"notes": {"harness": "assistant", "prompt": None, "slack_channel": None,
                                    "request": {"model": model, "tools": [function], "skills": None, "qualifier": None}}}, "notes")

    assert (caller.prompt, caller.unused) == (None, ())
    assert caller.request == {"model": {"bedrockModelConfig": {"modelId": "m"}}, "tools": [
        {"type": "inline_function", "name": "submit", "config": {"inlineFunction": {"description": "d", "inputSchema": schema}}}]}
    assert load_caller({"notes": {"harness": "assistant", "request": None}}, "notes").request == {}


def test_what_a_run_does_not_send_is_named() -> None:
    """Your code keeps more in a definition than a harness takes, so that is no mistake. But a run that leaves out the
    endpoint or the user your service sends is not quite your service's run, and must not pass for it."""
    caller = load_caller({"notes": {**NOTES, "slack_channel": "#notes",
                                    "request": {**NOTES["request"], "qualifier": "prod", "actorId": "notes-bot"}}}, "notes")

    assert caller.unused == ("request.qualifier", "request.actorId", "slack_channel")
    assert caller.request == NOTES["request"]


def test_an_mcp_servers_keys_are_never_shown_or_saved() -> None:
    """InvokeHarness takes an MCP server's key as a plain header, and some servers take it in any part of the URL."""
    server = {"url": "https://jo:user-secret@mcp.example.com/s/path-secret/mcp?key=url-secret", "headers": {"Authorization": "Bearer header-secret"}}
    tool = {"type": "remote_mcp", "name": "search", "config": {"remoteMcp": server}}
    caller = load_caller({"notes": {**NOTES, "request": {"tools": [tool, FUNCTION]}}}, "notes")
    wrong = {**tool, "config": {"remoteMcp": {**server, "headers": {"Authorization": {"Bearer": "header-secret"}}}}}

    with pytest.raises(CallerError, match="request.tools: Invalid type for parameter .*headers.Authorization") as refused:
        load_caller({"notes": {**NOTES, "request": {"tools": [wrong]}}}, "notes")

    saved = json.dumps(recorded(caller))
    assert "secret" not in saved and "https://mcp.example.com/" in saved and "Authorization" in saved and "submit" in saved
    assert "secret" not in str(refused.value)
    assert caller.request["tools"][0] == tool  # what is sent keeps them


def test_a_job_fills_the_prompt_with_text_as_it_is_and_the_rest_as_json(tmp_path: Path) -> None:
    """Python's own text for a list or True would reach the model as something no job says. Braces, as in a prompt's
    JSON example, are left alone."""
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "patch.json").write_text(
        json.dumps({"version": "2.3.1", "draft": True, "changes": ["Más rápido"], "unused": 1}), encoding="utf-8")
    caller = load_caller({"notes": {**NOTES, "prompt": 'Notes for ${version}, {"draft": $draft}: $changes. Budget $$5.'}}, "notes")

    message = fill_prompt(caller, load_job(tmp_path, caller, "patch"))

    assert message == 'Notes for 2.3.1, {"draft": true}: ["Más rápido"]. Budget $5.'


@pytest.mark.parametrize("job, message", [
    ("{}", "job patch has no version, which the prompt of caller notes needs"),
    ('{"Version": "2"}', "has no version"),
    ("[1]", "job patch of caller notes is a list, not a JSON object"),
    ("{", "cannot read .*patch.json"),
])
def test_a_job_that_cannot_fill_the_prompt_is_refused(tmp_path: Path, job: str, message: str) -> None:
    """A prompt sent with $version still in it would spend a run on a question nobody asked."""
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "patch.json").write_text(job, encoding="utf-8")
    caller = load_caller({"notes": NOTES}, "notes")

    with pytest.raises(CallerError, match=message):
        fill_prompt(caller, load_job(tmp_path, caller, "patch"))


def test_a_job_that_leaves_no_message_is_refused() -> None:
    with pytest.raises(CallerError, match="no message"):
        fill_prompt(load_caller({"notes": {**NOTES, "prompt": "$version"}}, "notes"), Job(name="patch", fields={"version": " "}))


@pytest.mark.parametrize("name", ["../secret", "notes/../../secret", "", ".hidden", "gone"])
def test_a_name_never_reaches_a_file_outside_the_folder(tmp_path: Path, name: str) -> None:
    """The names come from the page's requests, and the files' text goes to a model."""
    folder = tmp_path / "callers"
    (folder / "notes").mkdir(parents=True)
    (folder / "notes.toml").write_text(NOTES_TOML, encoding="utf-8")
    for hidden in (tmp_path / "secret.toml", folder / ".hidden.toml"):
        hidden.write_text(NOTES_TOML, encoding="utf-8")
    for hidden in (folder / "secret.json", tmp_path / "secret.json", folder / "notes" / ".hidden.json"):
        hidden.write_text("{}", encoding="utf-8")
    found = read_definitions(_folder(folder))

    with pytest.raises(CallerError, match="the callers are: notes, secret$"):
        load_caller(found, name)
    with pytest.raises(CallerError, match="its jobs are: none"):
        load_job(folder, load_caller(found, "notes"), name)


@pytest.mark.parametrize("name", ["my notes", "../notes", "team/notes", "-notes"])
def test_a_name_a_command_prints_is_held_to_the_same_rule(name: str) -> None:
    """The name becomes a folder of jobs and part of a run's id, and a command can print any text."""
    with pytest.raises(CallerError, match="rename "):
        load_caller({name: NOTES}, name)


def test_one_broken_file_does_not_hide_the_others(tmp_path: Path) -> None:
    """Two files for one caller are refused too: picking one would run a definition you may have meant to delete."""
    (tmp_path / "notes.toml").write_text(NOTES_TOML, encoding="utf-8")
    (tmp_path / "broken.toml").write_text("harness = ", encoding="utf-8")
    (tmp_path / "twice.toml").write_text(NOTES_TOML, encoding="utf-8")
    (tmp_path / "twice.json").write_text(json.dumps(NOTES), encoding="utf-8")
    (tmp_path / "README.md").write_text("ours", encoding="utf-8")
    found = read_definitions(_folder(tmp_path))

    assert sorted(found) == ["broken", "notes", "twice"] and load_caller(found, "notes").harness == "assistant"
    with pytest.raises(CallerError, match="cannot read .*broken.toml"):
        load_caller(found, "broken")
    with pytest.raises(CallerError, match="has both twice.json and twice.toml; keep one"):
        load_caller(found, "twice")


def test_every_example_can_run() -> None:
    """The first caller anyone writes is a copy of one of these."""
    found = read_definitions(_folder(EXAMPLES))

    assert found
    for name in found:
        caller = load_caller(found, name)
        jobs = job_names(EXAMPLES, caller)
        assert caller.unused == () and jobs
        assert all("$" not in fill_prompt(caller, load_job(EXAMPLES, caller, job)) for job in jobs)


def test_a_profile_only_your_shell_names_does_not_stop_callers_from_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    """workbench.toml names the profile a run uses, so an AWS_PROFILE you no longer have must not break reading callers."""
    callers._invoke_harness.cache_clear()
    monkeypatch.setenv("AWS_PROFILE", "no-longer-there")
    assert load_caller({"notes": NOTES}, "notes").harness == "assistant"
