"""Messaging a harness must never run with the harness's own tool settings, and a reply must continue the harness's own
session."""

import io
import json
from pathlib import Path
from typing import Any

import botocore.session
import pytest
from botocore.validate import ParamValidator

from workbench import commands, harness_direct, runs
from workbench.commands import RunOptions, SkillSource, ask_again, ask_caller, ask_harness, reply_job, run_caller
from workbench.errors import CallerError, HarnessError, RunHistoryError, ThreadError
from workbench.harness_direct import (Harness, HarnessSettings, RunTools, allowed_tools, covers, find_harness, outcome, request,
                                      run_tools, tool_plan)
from workbench.settings import CallerFolder, CallerSettings, Settings
from workbench.skill_sources import S3Skills

ARN = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/assistant-AbC123"
HARNESS = {"harnessId": "assistant-AbC123", "harnessName": "assistant", "arn": ARN, "status": "READY"}
SKILL_URI = "s3://acme-skills/main/skills/release-notes/"
SKILLS_ONLY = RunTools(always=("skills",), caller=(), opted_in=(), left_out=())


def _stream(text: str, stop: str) -> list[dict[str, Any]]:
    return [{"messageStart": {"role": "assistant"}}, {"contentBlockStart": {"contentBlockIndex": 0, "start": {}}},
            {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": text}}},
            {"contentBlockStop": {"contentBlockIndex": 0}}, {"messageStop": {"stopReason": stop}}]


def _call(name: str, sent: tuple[str, ...], block: int) -> list[dict[str, Any]]:
    """A tool call in a message, its input split into parts as the harness streams it."""
    return [{"contentBlockStart": {"contentBlockIndex": block, "start": {"toolUse": {"toolUseId": f"t{block}", "name": name}}}},
            *({"contentBlockDelta": {"contentBlockIndex": block, "delta": {"toolUse": {"input": part}}}} for part in sent),
            {"contentBlockStop": {"contentBlockIndex": block}}]


ASSISTANT: dict[str, Any] = {"messageStart": {"role": "assistant"}}
STOPPED_ON_A_CALL: dict[str, Any] = {"messageStop": {"stopReason": "tool_use"}}
TOOL_RESULT: list[dict[str, Any]] = [
    {"messageStart": {"role": "user"}},
    {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolResult": {"toolUseId": "t0"}}}},
    {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolResult": [{"text": "2 changes"}]}}},
    {"contentBlockStop": {"contentBlockIndex": 0}}, {"messageStop": {"stopReason": "tool_result"}}]


class Control:
    """bedrock-agentcore-control, answering for one harness that allows every tool on two gateways."""

    def get_paginator(self, name: str) -> "Control":
        return self

    def paginate(self) -> list[dict[str, Any]]:
        return [{"harnesses": [HARNESS]}]

    def get_harness(self, harnessId: str) -> dict[str, Any]:
        return {"harness": {**HARNESS, "allowedTools": ["*"], "skills": [{"s3": {"uri": SKILL_URI}}],
                            "tools": [{"type": "agentcore_gateway", "name": "gateway"}, {"type": "agentcore_gateway", "name": "search_gateway"}],
                            "model": {"bedrockModelConfig": {"modelId": "us.anthropic.claude-opus-5"}}}}


class Data:
    """bedrock-agentcore, recording each InvokeHarness request and answering with a finished turn, and S3, answering
    that every object asked for is there."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        return {}

    def invoke_harness(self, **fields: Any) -> dict[str, Any]:
        self.requests.append(fields)
        return {"stream": iter(_stream(f"answer {len(self.requests)}", "end_turn"))}


class Session:
    def __init__(self, data: Data) -> None:
        self.data = data

    def client(self, name: str, config: Any) -> Any:
        return Control() if name == "bedrock-agentcore-control" else self.data


def _settings() -> Settings:
    return Settings(aws_profile="acme-dev", aws_region="us-east-1", session_prefix="dev-jo", opt_in_tools=(), tool_switches=(),
                    callers=None, skills=None)


def _calling(folder: Path) -> Settings:
    """Settings whose callers are defined in this folder, with their jobs, and may call one tool for real."""
    return _settings()._replace(callers=CallerSettings(source=CallerFolder(folder), jobs_dir=folder, may_call=("@gateway/notes___add",)))


def _options(run_id: str, parent: str | None, skills: SkillSource | None) -> RunOptions:
    return RunOptions(run_id=run_id, parent=parent, opt_in_flag=(), skills=skills, rerun_of=None)


@pytest.fixture
def data(monkeypatch: pytest.MonkeyPatch) -> Data:
    """Everything a run does in AWS, stubbed: no profile, no network."""
    recorded = Data()
    monkeypatch.setattr(commands, "_use_aws_profile", lambda settings: None)
    monkeypatch.setattr(commands.boto3, "Session", lambda **kwargs: Session(recorded))
    monkeypatch.setattr(commands, "_identity", lambda settings, session: "arn:aws:sts::111122223333:assumed-role/dev/jo")
    return recorded


CALLER = """
harness = "assistant"
prompt = "Write the notes for $version."
slack_channel = "#notes"
[request]
allowedTools = ["@gateway/notes___add", "@gateway/notes___delete", "@submit_notes"]
timeoutSeconds = 300
[request.model.bedrockModelConfig]
modelId = "us.anthropic.claude-opus-5"
additionalParams = {additionalModelRequestFields = {output_config = {effort = "high"}}}
[[request.systemPrompt]]
text = "You write release notes."
[[request.tools]]
type = "inline_function"
name = "submit_notes"
config = {inlineFunction = {description = "Hand in the notes.", inputSchema = {type = "object"}}}
"""


@pytest.fixture
def callers(tmp_path: Path) -> Path:
    folder = tmp_path / "callers"
    (folder / "release-notes").mkdir(parents=True)
    (folder / "release-notes.toml").write_text(CALLER, encoding="utf-8")
    (folder / "release-notes" / "patch.json").write_text('{"version": "2.3.1"}', encoding="utf-8")
    return folder


def _refused_by_the_api(sent: dict[str, Any]) -> str:
    """What boto3's own model of InvokeHarness finds wrong with a request; empty for one the API accepts."""
    shape = botocore.session.Session().get_service_model("bedrock-agentcore").operation_model("InvokeHarness").input_shape
    return ParamValidator().validate(sent, shape).generate_report()


def test_a_run_never_takes_the_harness_tool_allowance(tmp_path: Path, data: Data) -> None:
    """A harness allows every tool unless it is set up otherwise, which can include writes to real systems. A dev run
    sends its own list instead: the skills tool, then only what you opted in to."""
    run_dir = ask_harness(_settings(), "assistant", "What changed overnight?", tmp_path, _options("ask-1", None, None), io.StringIO())

    sent = data.requests[0]
    assert sent["allowedTools"] == ["skills"]
    assert sent["harnessArn"] == ARN and "systemPrompt" not in sent and "skills" not in sent
    assert sent["messages"] == [{"role": "user", "content": [{"text": "What changed overnight?"}]}]
    assert sent["runtimeSessionId"].startswith("dev-jo-")
    meta = runs.read_meta(run_dir)
    assert (meta["harness"]["name"], meta["outcome"]) == ("assistant", "completed")
    plan = next(event for event in runs.run_events(run_dir) if event["kind"] == "tool_plan")
    assert plan["always"] == ["skills"] and plan["opted_in"] == []
    assert plan["dropped"] == ["* (the harness's own allowance, on gateway, search_gateway)"]


def test_a_reply_continues_the_same_harness_session(tmp_path: Path, data: Data) -> None:
    """The harness keeps the conversation in its session, as AWS documents; nothing is replayed."""
    ask_harness(_settings(), "assistant", "Turn one: remember 7f3a.", tmp_path, _options("ask-1", None, None), io.StringIO())

    reply_job(_settings(), tmp_path, "What did I ask you to remember?", _options("ask-2", "ask-1", None), io.StringIO())

    first, second = data.requests
    assert second["runtimeSessionId"] == first["runtimeSessionId"]
    assert second["messages"] == [{"role": "user", "content": [{"text": "What did I ask you to remember?"}]}]
    assert runs.read_meta(tmp_path / "ask-2")["parent"] == "ask-1"


def test_run_again_sends_the_first_message_in_a_new_session_and_refuses_a_reply(tmp_path: Path, data: Data) -> None:
    ask_harness(_settings(), "assistant", "Turn one.", tmp_path, _options("ask-1", None, None), io.StringIO())
    reply_job(_settings(), tmp_path, "Turn two.", _options("ask-2", "ask-1", None), io.StringIO())

    ask_again(_settings(), tmp_path, "ask-1", _options("ask-3", None, None), io.StringIO())

    assert data.requests[2]["messages"][0]["content"][0]["text"] == "Turn one."
    assert data.requests[2]["runtimeSessionId"] != data.requests[0]["runtimeSessionId"]
    assert runs.read_meta(tmp_path / "ask-3")["rerun_of"] == "ask-1"
    with pytest.raises(ThreadError, match="first turn"):
        ask_again(_settings(), tmp_path, "ask-2", _options("ask-4", None, None), io.StringIO())


@pytest.mark.parametrize("allowed, tool, included", [
    ("@gateway/notes___add", "@gateway/notes___add", True),
    ("@gateway/notes___add", "@gateway/notes___add_all", False),
    ("*", "@gateway/notes___add", True),
    ("*", "@gateway/*", True),
    ("@gateway/*", "@gateway/*", True),
    ("@gateway/*", "@gateway/notes___add", True),
    ("@gateway", "@gateway/notes___add", True),
    ("@gateway", "@gateway_admin/notes___add", False),
    ("@gateway/get_*", "@gateway/get_notes", True),
    ("@gateway/get_*", "@gateway/delete_notes", False),
    ("@gateway/get_*", "@gateway/*", False),
    ("@gateway/get_*", "@gateway", False),
    ("@gateway/get_notes", "@gateway/get_*", False),
    ("@gateway/get_*", "@gateway/get_[ab]", False),
    ("@gate*", "@gateway/notes___add", False),
    ("@*/status", "@gateway/status", True),
    ("@gateway/get.notes", "@gateway/get_notes", False),
    ("shell", "@shell", False),
])
def test_what_you_allow_never_stretches_to_what_you_did_not(allowed: str, tool: str, included: bool) -> None:
    """The tool acts for real in a live system. A caller can name a whole gateway or a pattern, and reading one name as
    including that would allow tools nobody looked at."""
    assert covers(allowed, tool) is included


def test_a_callers_definition_allows_no_tool_by_itself() -> None:
    """It is your service's definition, with the tools it writes to production with, and pointing at it is not a choice to
    run them. Its inline functions run nothing. Your own opt-ins are in every run, so none of those is called left out."""
    named = ["@gateway/notes___add", "@gateway/notes___delete", "@gateway/search___query", "skills", "@submit_notes", "@gateway/notes___add"]

    tools = run_tools(["submit_notes"], named, ("@gateway/notes___add", "@gateway/other"), ("@gateway/search___*",))

    assert tools == RunTools(always=("skills", "@submit_notes"), caller=("@gateway/notes___add",), opted_in=("@gateway/search___*",),
                             left_out=("@gateway/notes___delete",))
    assert allowed_tools(tools) == ["skills", "@submit_notes", "@gateway/notes___add", "@gateway/search___*"]


@pytest.mark.parametrize("named, always", [
    (None, ("skills", "@submit_notes")), (["*"], ("skills", "@submit_notes")), (["@submit_notes"], ("skills", "@submit_notes")),
    (["@gateway/notes___add"], ("skills",)), ([], ("skills",)),
])
def test_an_inline_function_is_there_when_production_has_it(named: list[str] | None, always: tuple[str, ...]) -> None:
    """A caller whose allowed tools leave its function out never gets a result in production. Adding it here would hide
    that."""
    assert run_tools(["submit_notes"], named, (), ()).always == always


def test_the_allowed_list_names_each_tool_once_and_is_never_empty() -> None:
    """An empty list might read as "no override"; the skills tool keeps it explicit."""
    assert allowed_tools(run_tools([], [], (), ())) == ["skills"]
    assert allowed_tools(run_tools([], ["@g/a"], ("*",), ("@g/b", "skills", "@g/a"))) == ["skills", "@g/a", "@g/b"]


def test_the_tool_plan_says_who_allowed_each_tool() -> None:
    """A run that writes to a real system must show what let it. A pattern the run still allows is not reported as
    removed."""
    harness = HarnessSettings(harness=Harness(id="a", name="a", arn=ARN, status="READY"), skills=(), tools=("gateway",),
                              allowed_tools=("*", "@builtin"), model_id=None)

    plan = tool_plan(harness, RunTools(always=("skills",), caller=("*",), opted_in=("@gateway/search___query",), left_out=("shell",)))

    assert plan == {"always": ["skills"], "caller": ["*"], "opted_in": ["@gateway/search___query"], "left_out": ["shell"],
                    "dropped": ["@builtin (the harness's own allowance, on gateway)"]}


def test_a_skills_override_replaces_the_whole_list() -> None:
    """None keeps the skills as they are, the caller's or else the harness's; a list, even an empty one, replaces them."""
    skills = [{"s3": {"uri": "s3://b/x/"}}, {"awsSkills": {"paths": ["a"]}}]
    named = {"skills": [{"path": "/skills/notes"}]}

    assert request(ARN, "s", "hi", SKILLS_ONLY, skills, named)["skills"] == skills
    assert request(ARN, "s", "hi", SKILLS_ONLY, [], named)["skills"] == []
    assert request(ARN, "s", "hi", SKILLS_ONLY, None, named)["skills"] == named["skills"]
    assert "skills" not in request(ARN, "s", "hi", SKILLS_ONLY, None, {})


def test_the_request_is_one_the_api_accepts(tmp_path: Path, data: Data) -> None:
    """Checked against boto3's own model of InvokeHarness, with a skill loaded from S3 in place of the harness's: a wrong
    field, a skill naming two sources, or a session id outside the API's limits would otherwise fail only in AWS."""
    ask_harness(_settings(), "assistant", "hi", tmp_path, _options("ask-1", None, S3Skills(bucket="acme-skills", path="v2")), io.StringIO())

    sent = data.requests[0]
    shape = botocore.session.Session().get_service_model("bedrock-agentcore").operation_model("InvokeHarness").input_shape
    assert _refused_by_the_api(sent) == ""
    assert sent["skills"] == [{"s3": {"uri": "s3://acme-skills/v2/release-notes/"}}]
    session = shape.members["runtimeSessionId"].metadata
    assert session["min"] <= len(sent["runtimeSessionId"]) <= session["max"]


@pytest.mark.parametrize("stream, expected", [
    (_stream("All clear.", "end_turn"), {"outcome": "completed", "result": {"text": "All clear."}}),
    (_stream("", "end_turn"), "NoAnswer"),
    (_stream("Checking", "tool_use"), "NoAnswer"),
    (_stream("Half an ans", "max_tokens"), "NoAnswer"),
    ([{"messageStart": {}}, {"internalServerException": {"message": "boom"}}], "internalServerException"),
])
def test_the_answer_is_the_last_message_when_it_ended_on_its_own(stream: list[dict[str, Any]], expected: Any) -> None:
    result = outcome(iter(stream), [])

    if isinstance(expected, dict):
        assert result == expected
    else:
        assert result["outcome"] == "failed" and result["error_type"] == expected


def test_a_call_to_the_callers_function_is_its_result() -> None:
    """The harness hands the call back and stops, so its input is all your service gets. The agent's earlier tool calls
    use the same block numbers, and are not it."""
    stream = [ASSISTANT, *_call("search___query", ('{"q": 1}',), 0), STOPPED_ON_A_CALL, *TOOL_RESULT,
              *_stream("Done.", "tool_use")[:-1], *_call("submit_notes", ('{"notes": ', '["Faster"]}'), 1), STOPPED_ON_A_CALL]

    assert outcome(iter(stream), ["submit_notes"]) == {
        "outcome": "completed", "result": {"text": "Done.", "calls": [{"function": "submit_notes", "input": {"notes": ["Faster"]}}]}}
    assert outcome(iter(stream), [])["error_type"] == "NoAnswer"  # nobody's function: the run stopped halfway


def test_a_call_is_not_lost_to_the_tool_the_harness_ran_beside_it() -> None:
    """One message can call a harness tool and your function. The harness then streams its own tool's result, and stops
    again on the call it left to you."""
    stream = [ASSISTANT, *_call("search___query", ("{}",), 0), *_call("submit_notes", (), 1), *TOOL_RESULT, STOPPED_ON_A_CALL]

    assert outcome(iter(stream), ["submit_notes"])["result"]["calls"] == [{"function": "submit_notes", "input": {}}]


@pytest.mark.parametrize("stream, expected", [
    (_stream("Here are the notes.", "end_turn"), {"outcome": "completed", "result": {"text": "Here are the notes."}, "not_called": ["submit_notes"]}),
    ([ASSISTANT, *_call("submit_notes", ('{"notes": ',), 0), STOPPED_ON_A_CALL], "BadCall"),
    ([ASSISTANT, *_call("submit_notes", ('{"notes": ',), 0), {"messageStop": {"stopReason": "max_tokens"}}], "NoAnswer"),
    ([ASSISTANT, *_call("submit_notes", ("{}",), 0), {"messageStop": {"stopReason": "hook_stopped"}}], "NoAnswer"),
])
def test_a_run_whose_function_was_not_called_says_so(stream: list[dict[str, Any]], expected: Any) -> None:
    """Your service waits for that call, so a run that only answers in text, or is cut off inside the call, would leave it
    with nothing. The run must not look like one that worked."""
    result = outcome(iter(stream), ["submit_notes"])

    assert result == expected if isinstance(expected, dict) else (result["outcome"], result["error_type"]) == ("failed", expected)


def test_a_harness_is_named_by_name_id_or_arn_and_must_be_ready() -> None:
    ready = Harness(id="assistant-AbC123", name="assistant", arn=ARN, status="READY")
    creating = Harness(id="new-1", name="new", arn="arn:x:harness/new-1", status="CREATING")

    assert {find_harness([ready], ref).id for ref in ("assistant", "assistant-AbC123", ARN)} == {"assistant-AbC123"}
    with pytest.raises(HarnessError, match="the harnesses are: assistant"):
        find_harness([ready], "missing")
    with pytest.raises(HarnessError, match="CREATING"):
        find_harness([creating], "new")


def test_the_harness_skills_are_kept_in_the_apis_own_shape() -> None:
    """A skill the run does not replace is sent back exactly as GetHarness gave it."""
    class AwsSkills(Control):
        def get_harness(self, harnessId: str) -> dict[str, Any]:
            return {"harness": {**HARNESS, "skills": [{"awsSkills": {"paths": ["p"]}}]}}

    settings = harness_direct.harness_settings(AwsSkills(), Harness(id="assistant-AbC123", name="assistant", arn=ARN, status="READY"))

    assert settings.skills == ({"awsSkills": {"paths": ["p"]}},) and settings.allowed_tools == ()
    assert json.dumps(settings.skills)


def test_only_the_newest_turn_of_a_session_can_be_replied_to(tmp_path: Path, data: Data) -> None:
    """The session already holds every later turn: a reply to turn one would be answered after turn two, while its
    run says it followed turn one."""
    ask_harness(_settings(), "assistant", "Turn one.", tmp_path, _options("ask-1", None, None), io.StringIO())
    reply_job(_settings(), tmp_path, "Turn two.", _options("ask-2", "ask-1", None), io.StringIO())

    with pytest.raises(ThreadError, match="already holds ask-2; reply to ask-2 instead"):
        reply_job(_settings(), tmp_path, "Back to turn one.", _options("ask-3", "ask-1", None), io.StringIO())
    assert len(data.requests) == 2


def test_a_newer_run_in_another_session_does_not_block_a_reply(tmp_path: Path, data: Data) -> None:
    """Each session keeps its own conversation; a run started later in a new session changes nothing in this one."""
    ask_harness(_settings(), "assistant", "Session A, turn one.", tmp_path, _options("ask-1", None, None), io.StringIO())
    ask_harness(_settings(), "assistant", "Session B, turn one.", tmp_path, _options("ask-2", None, None), io.StringIO())

    reply_job(_settings(), tmp_path, "Session A, turn two.", _options("ask-3", "ask-1", None), io.StringIO())

    assert data.requests[2]["runtimeSessionId"] == data.requests[0]["runtimeSessionId"]


def test_a_run_with_no_answer_cannot_be_replied_to(tmp_path: Path, data: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reply to a turn that was cut off would continue from an answer nobody saw."""
    monkeypatch.setattr(data, "invoke_harness", lambda **fields: {"stream": iter(_stream("Half an ans", "max_tokens"))})
    ask_harness(_settings(), "assistant", "Turn one.", tmp_path, _options("ask-1", None, None), io.StringIO())

    with pytest.raises(ThreadError, match="ask-1 did not complete with an answer"):
        reply_job(_settings(), tmp_path, "And then?", _options("ask-2", "ask-1", None), io.StringIO())
    assert not (tmp_path / "ask-2").exists()


def test_a_missing_run_can_be_neither_run_again_nor_replied_to(tmp_path: Path, data: Data) -> None:
    with pytest.raises(RunHistoryError, match="no run gone"):
        ask_again(_settings(), tmp_path, "gone", _options("ask-2", None, None), io.StringIO())
    with pytest.raises(RunHistoryError, match="no run gone"):
        reply_job(_settings(), tmp_path, "hi", _options("ask-2", "gone", None), io.StringIO())
    assert data.requests == []


def test_a_run_that_breaks_is_recorded_before_the_error_is_raised(tmp_path: Path, data: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    """The page and `workbench reply` read the outcome from runs/, so a run must never be left without one."""
    def refused(**fields: Any) -> dict[str, Any]:
        raise HarnessError("not today")

    monkeypatch.setattr(data, "invoke_harness", refused)

    with pytest.raises(HarnessError, match="not today"):
        ask_harness(_settings(), "assistant", "hi", tmp_path, _options("ask-1", None, None), io.StringIO())

    assert runs.read_meta(tmp_path / "ask-1")["outcome"] == "error"
    assert runs.run_events(tmp_path / "ask-1")[-1]["error"] == "not today"


def test_a_callers_run_sends_what_it_defines_but_its_tools(tmp_path: Path, data: Data, callers: Path) -> None:
    """Everything your service sends goes too, or the run would test something else. Its tools are the exception: the
    caller names one that deletes notes, and only the one in may_call may act. The run keeps the definition as it was,
    since that changes between runs."""
    settings = _calling(callers)._replace(opt_in_tools=("@gateway/search___query",))
    out = io.StringIO()

    run_dir = run_caller(settings, "release-notes", "patch", tmp_path, _options("run-1", None, None), out)

    sent = data.requests[0]
    assert _refused_by_the_api(sent) == ""
    assert sent["harnessArn"] == ARN and sent["messages"] == [{"role": "user", "content": [{"text": "Write the notes for 2.3.1."}]}]
    assert sent["allowedTools"] == ["skills", "@submit_notes", "@gateway/notes___add", "@gateway/search___query"]
    assert sent["systemPrompt"] == [{"text": "You write release notes."}] and sent["timeoutSeconds"] == 300
    assert sent["model"]["bedrockModelConfig"]["modelId"] == "us.anthropic.claude-opus-5"
    assert sent["model"]["bedrockModelConfig"]["additionalParams"]["additionalModelRequestFields"]["output_config"] == {"effort": "high"}
    assert [tool["name"] for tool in sent["tools"]] == ["submit_notes"]
    meta, job = runs.read_meta(run_dir), runs.read_job(run_dir)
    assert (meta["caller"], meta["job"], meta["outcome"]) == ("release-notes", "patch", "completed")
    assert (job["prompt"], job["fields"]) == ("Write the notes for 2.3.1.", {"version": "2.3.1"})
    assert job["caller"]["request"]["systemPrompt"] == [{"text": "You write release notes."}]
    assert "not sent from here: slack_channel" in out.getvalue() and "@gateway/notes___delete" in out.getvalue()


def test_a_caller_whose_message_your_code_builds_takes_one_you_type(tmp_path: Path, data: Data, callers: Path) -> None:
    """Sent as it is: a $ in it, as in a log line, is not a field. Run again sends the same message through the caller as
    it is defined by then."""
    path = callers / "release-notes.toml"
    path.write_text(CALLER.replace('prompt = "Write the notes for $version."\n', ""), encoding="utf-8")

    ask_caller(_calling(callers), "release-notes", "Why did $version cost $5?", tmp_path, _options("run-1", None, None), io.StringIO())
    path.write_text(path.read_text(encoding="utf-8").replace("You write release notes.", "You explain costs."), encoding="utf-8")
    ask_again(_calling(callers), tmp_path, "run-1", _options("run-2", None, None), io.StringIO())

    first, second = data.requests
    assert first["messages"][0]["content"] == second["messages"][0]["content"] == [{"text": "Why did $version cost $5?"}]
    assert (first["systemPrompt"], second["systemPrompt"]) == ([{"text": "You write release notes."}], [{"text": "You explain costs."}])
    assert (runs.read_meta(tmp_path / "run-2")["caller"], runs.read_meta(tmp_path / "run-2")["job"]) == ("release-notes", None)


def test_a_skill_source_stands_in_for_the_callers_own_skills(tmp_path: Path, data: Data, callers: Path) -> None:
    """A caller that names skills runs without its harness's, so replacing the harness's would test skills this caller
    never loads."""
    with (callers / "release-notes.toml").open("a", encoding="utf-8") as f:
        f.write('[[request.skills]]\ns3 = {uri = "s3://acme-skills/main/skills/changelog/"}\n')

    run_caller(_calling(callers), "release-notes", "patch", tmp_path, _options("run-1", None, None), io.StringIO())
    run_caller(_calling(callers), "release-notes", "patch", tmp_path,
               _options("run-2", None, S3Skills(bucket="acme-skills", path="v2")), io.StringIO())

    assert [sent["skills"] for sent in data.requests] == [
        [{"s3": {"uri": "s3://acme-skills/main/skills/changelog/"}}], [{"s3": {"uri": "s3://acme-skills/v2/changelog/"}}]]
    listed = next(event for event in runs.run_events(tmp_path / "run-1") if event["kind"] == "skill_sources")
    assert listed["named_by"] == "release-notes" and listed["skills"][0]["location"] == "s3://acme-skills/main/skills/changelog/"


def test_a_run_that_handed_back_a_call_takes_no_reply(tmp_path: Path, data: Data, callers: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AWS refuses the next message until the call has a result, which only your service can make."""
    handed_back = [ASSISTANT, *_call("submit_notes", ("{}",), 0), STOPPED_ON_A_CALL]
    monkeypatch.setattr(data, "invoke_harness", lambda **fields: {"stream": iter(handed_back)})
    run_caller(_calling(callers), "release-notes", "patch", tmp_path, _options("run-1", None, None), io.StringIO())

    with pytest.raises(ThreadError, match="ended by calling submit_notes, .* run it again instead"):
        reply_job(_calling(callers), tmp_path, "And?", _options("run-2", "run-1", None), io.StringIO())
    assert not (tmp_path / "run-2").exists()


def test_a_reply_sends_its_callers_settings_again(tmp_path: Path, data: Data, callers: Path) -> None:
    """AWS applies them to one call, so without them turn two would answer with the harness's own prompt and model, and
    nothing would say so."""
    run_caller(_calling(callers), "release-notes", "patch", tmp_path, _options("run-1", None, None), io.StringIO())
    path = callers / "release-notes.toml"
    path.write_text(CALLER.replace("You write release notes.", "You write short release notes."), encoding="utf-8")

    reply_job(_calling(callers), tmp_path, "Shorter still?", _options("run-2", "run-1", None), io.StringIO())

    first, second = data.requests
    assert second["runtimeSessionId"] == first["runtimeSessionId"]
    assert second["messages"][0]["content"] == [{"text": "Shorter still?"}]
    assert (second["model"], second["allowedTools"]) == (first["model"], first["allowedTools"])
    assert second["systemPrompt"] == [{"text": "You write short release notes."}]


def test_run_again_tries_the_caller_as_it_is_now_on_the_same_job(tmp_path: Path, data: Data, callers: Path) -> None:
    """Edit the prompt, run again, compare: the job's fields must be the first run's, even if its file has changed."""
    run_caller(_calling(callers), "release-notes", "patch", tmp_path, _options("run-1", None, None), io.StringIO())
    (callers / "release-notes.toml").write_text(CALLER.replace("Write the notes", "List the changes"), encoding="utf-8")
    (callers / "release-notes" / "patch.json").write_text('{"version": "9"}', encoding="utf-8")

    ask_again(_calling(callers), tmp_path, "run-1", _options("run-2", None, None), io.StringIO())

    assert data.requests[1]["messages"][0]["content"] == [{"text": "List the changes for 2.3.1."}]
    assert data.requests[1]["runtimeSessionId"] != data.requests[0]["runtimeSessionId"]
    assert runs.read_meta(tmp_path / "run-2")["rerun_of"] == "run-1"


def test_a_conversation_is_never_continued_as_something_else(tmp_path: Path, data: Data, callers: Path) -> None:
    """Without its caller, a reply would fall back to the harness's own prompt. With a caller moved to another harness, it
    would give this harness tools that were allowed for that one."""
    run_caller(_calling(callers), "release-notes", "patch", tmp_path, _options("run-1", None, None), io.StringIO())
    path = callers / "release-notes.toml"

    path.write_text(CALLER.replace('harness = "assistant"', 'harness = "sandbox"'), encoding="utf-8")
    with pytest.raises(ThreadError, match="now names harness sandbox, and this conversation is with assistant"):
        reply_job(_calling(callers), tmp_path, "And?", _options("run-2", "run-1", None), io.StringIO())
    path.unlink()
    with pytest.raises(CallerError, match="no caller 'release-notes'"):
        reply_job(_calling(callers), tmp_path, "And?", _options("run-2", "run-1", None), io.StringIO())
    with pytest.raises(CallerError, match="no caller 'release-notes'"):
        ask_again(_calling(callers), tmp_path, "run-1", _options("run-2", None, None), io.StringIO())
    assert len(data.requests) == 1


def test_a_reply_never_reaches_a_namesake_in_another_account(tmp_path: Path, data: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dev and prod accounts often hold a harness of the same name. The other one never saw the first turn, and would
    answer without it."""
    ask_harness(_settings(), "assistant", "Turn one.", tmp_path, _options("ask-1", None, None), io.StringIO())
    elsewhere = {**HARNESS, "arn": ARN.replace("111122223333", "444455556666")}
    monkeypatch.setattr(Control, "paginate", lambda self: [{"harnesses": [elsewhere]}])

    with pytest.raises(HarnessError, match="no harness .*111122223333"):
        reply_job(_settings(), tmp_path, "And?", _options("ask-2", "ask-1", None), io.StringIO())
    assert len(data.requests) == 1
