"""Message an AgentCore harness directly: only the harness and your AWS session take part.

The harness answers with its own model, system prompt and skills, unless a caller replaces them (see callers), but never
with its own tool settings. A harness allows every tool on its gateways unless it is set up otherwise, which would let a
dev run write to real systems. So every call names its allowed tools: the skills tool, which reads only the harness's
skills, the tools you opted in to, and the ones a caller names that you let callers call. A caller's definition is your
service's, so on its own it allows nothing here. The list is never empty, so it can never be read as "the harness's own".

A reply continues the run's harness session: the harness keeps the conversation, as AWS documents for a session id.
"""

import json
import re
from collections.abc import Iterable
from typing import Any, NamedTuple

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from workbench.errors import HarnessError

SKILLS_TOOL = "skills"  # the harness's built-in tool that reads its skills
READ_TIMEOUT_SECONDS = 900  # how long a call may stream nothing before it fails
COMPLETED_STOPS = ("end_turn", "stop_sequence")  # a turn that ended on its own, not on a tool call or a limit
WILDCARDS = re.compile(r"[*?\[]")


class Harness(NamedTuple):
    """A harness, as ListHarnesses names it."""

    id: str
    name: str
    arn: str
    status: str


class HarnessSettings(NamedTuple):
    """What a harness runs with, as GetHarness reports it.

    skills: its skill sources, in the API's own shape: each names one of git, s3, path or awsSkills.
    tools: the names of its tool entries, such as its gateways.
    allowed_tools: its own allowed tools, which a run never uses.
    model_id: its model, when it names a Bedrock one.
    """

    harness: Harness
    skills: tuple[dict[str, Any], ...]
    tools: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    model_id: str | None


class RunTools(NamedTuple):
    """One run's tools, by who allowed them.

    always: the skills tool, and the caller's inline functions. The harness runs nothing for a function: it hands the
      call back.
    caller: the tools the caller names that you let callers call.
    opted_in: the tools you opted in to, for every run or for this one.
    left_out: the tools the caller names that you do not let callers call.
    """

    always: tuple[str, ...]
    caller: tuple[str, ...]
    opted_in: tuple[str, ...]
    left_out: tuple[str, ...]


def list_harnesses(control: Any) -> list[Harness]:
    """Every harness in the account and region, by name."""
    try:
        pages = control.get_paginator("list_harnesses").paginate()
        listed = [summary for page in pages for summary in page.get("harnesses") or []]
    except (ClientError, BotoCoreError) as e:
        raise HarnessError(f"cannot list the AgentCore harnesses: {e}") from e
    return sorted((Harness(id=item["harnessId"], name=item["harnessName"], arn=item["arn"], status=item.get("status") or "")
                   for item in listed), key=lambda harness: harness.name)


def find_harness(harnesses: list[Harness], ref: str) -> Harness:
    """The harness ref names: its name, its id or its ARN."""
    matches = [harness for harness in harnesses if ref in (harness.name, harness.id, harness.arn)]
    if not matches:
        names = ", ".join(harness.name for harness in harnesses) or "none"
        raise HarnessError(f"no harness {ref!r} in this account and region; the harnesses are: {names}")
    if matches[0].status != "READY":
        raise HarnessError(f"harness {matches[0].name} is {matches[0].status}, not READY")
    return matches[0]


def harness_settings(control: Any, harness: Harness) -> HarnessSettings:
    try:
        found = control.get_harness(harnessId=harness.id)["harness"]
    except (ClientError, BotoCoreError) as e:
        raise HarnessError(f"cannot read harness {harness.name}: {e}") from e
    model = (found.get("model") or {}).get("bedrockModelConfig") or {}
    return HarnessSettings(
        harness=harness,
        skills=tuple(found.get("skills") or ()),
        tools=tuple(tool.get("name") or tool.get("type") or "unnamed" for tool in found.get("tools") or []),
        allowed_tools=tuple(found.get("allowedTools") or ()),
        model_id=model.get("modelId"),
    )


def harness_client(session: Any) -> Any:
    """The data-plane client. One call streams for minutes, and is made once: a retry could send the message to the
    session twice."""
    return session.client("bedrock-agentcore", config=Config(read_timeout=READ_TIMEOUT_SECONDS, connect_timeout=10,
                                                             retries={"mode": "standard", "max_attempts": 1}))


def covers(allowed: str, tool: str) -> bool:
    """Whether a tool you allow includes the tool a caller names, as the harness reads its allowed tools: * is every
    tool, @gateway is each of that gateway's, and * inside a name is any part of it.

    A caller can name a pattern too. What it would match is not known here, so only the same pattern, or *, includes it.
    """
    if allowed in ("*", tool):
        return True
    if WILDCARDS.search(tool):
        return False
    if allowed.startswith("@") and "/" not in allowed and tool.startswith(f"{allowed}/"):
        return True
    return re.fullmatch("[^/]*".join(re.escape(part) for part in allowed.split("*")), tool) is not None


def run_tools(functions: list[str], named: list[str] | None, may_call: tuple[str, ...], opt_in_tools: tuple[str, ...]
              ) -> RunTools:
    """Sort a run's tools. functions are the caller's inline functions, and named is its allowedTools, None when it leaves
    them to the harness. A function is allowed unless the caller's own list leaves it out, as in production."""
    handed_back = [f"@{name}" for name in functions]
    always = (SKILLS_TOOL, *(tool for tool in handed_back if named is None or any(covers(entry, tool) for entry in named)))
    rest = [tool for tool in dict.fromkeys(named or ()) if tool not in always]
    let = tuple(tool for tool in rest if any(covers(entry, tool) for entry in may_call))
    return RunTools(
        always=always,
        caller=let,
        opted_in=tuple(tool for tool in dict.fromkeys(opt_in_tools) if tool not in always and tool not in let),
        left_out=tuple(tool for tool in rest if tool not in let and not any(covers(entry, tool) for entry in opt_in_tools)),
    )


def allowed_tools(tools: RunTools) -> list[str]:
    """The list a run sends. Never empty."""
    return [*tools.always, *tools.caller, *tools.opted_in]


def tool_plan(settings: HarnessSettings, tools: RunTools) -> dict[str, list[str]]:
    """The run's tools as a tool_plan event, with the harness's own allowance they replace."""
    return {**{part: list(names) for part, names in tools._asdict().items()},
            "dropped": [f"{pattern} (the harness's own allowance, on {', '.join(settings.tools) or 'no tools'})"
                        for pattern in settings.allowed_tools if pattern not in allowed_tools(tools)]}


def request(harness_arn: str, session_id: str, message: str, tools: RunTools, skills: list[dict[str, Any]] | None,
            caller_request: dict[str, Any]) -> dict[str, Any]:
    """An InvokeHarness request for one user message, put together here and nowhere else, so nothing a caller defines
    can take the place of the run's own tools. skills replaces the whole list, the caller's or else the harness's; None
    keeps it."""
    return {**caller_request,
            "harnessArn": harness_arn,
            "runtimeSessionId": session_id,
            "messages": [{"role": "user", "content": [{"text": message}]}],
            "allowedTools": allowed_tools(tools),
            **({"skills": skills} if skills is not None else {})}


def outcome(stream: Iterable[dict[str, Any]], functions: list[str]) -> dict[str, Any]:
    """The run's outcome from the harness's stream: the agent's last message as the answer, completed when that message
    ended on its own. An exception in the stream, a turn cut off by a limit, or no text, fails it.

    A last message that calls one of the caller's inline functions is completed too, and the call's input is the result:
    the harness hands the call back and waits. A run that ended without calling one says so, since your code may count on
    that call. The results of the tools a harness runs itself come back in the stream as user messages, which end none of
    this."""
    texts: list[str] = []
    calls: dict[int, tuple[str, list[str]]] = {}  # the message's tool calls by content block, whose numbers restart with each
    stop = None
    for event in stream:
        if "messageStart" in event:
            if event["messageStart"].get("role") != "user":
                texts, calls = [], {}
        elif "contentBlockStart" in event:
            block = event["contentBlockStart"]
            started = block["start"].get("toolUse")
            if started:
                calls[block["contentBlockIndex"]] = (started["name"], [])
        elif "contentBlockDelta" in event:
            block = event["contentBlockDelta"]
            delta = block["delta"]
            if delta.get("text"):
                texts.append(delta["text"])
            elif "toolUse" in delta and block["contentBlockIndex"] in calls:
                calls[block["contentBlockIndex"]][1].append(delta["toolUse"].get("input", ""))
        elif "messageStop" in event:
            stop = event["messageStop"].get("stopReason")
        else:
            failure = next((key for key in event if key.endswith("Exception")), None)
            if failure is not None:
                detail = event[failure]
                return {"outcome": "failed", "error_type": failure,
                        "reason": str(detail.get("message") if isinstance(detail, dict) else detail)}
    answer = "".join(texts).strip()
    handed_back = [(name, "".join(parts)) for name, parts in calls.values() if name in functions]
    if stop == "tool_use" and handed_back:
        return _handed_back(answer, handed_back)
    if stop not in COMPLETED_STOPS or not answer:
        return {"outcome": "failed", "error_type": "NoAnswer",
                "reason": f"the harness's last message stopped on {stop!r} with {len(answer)} characters of text"}
    return {"outcome": "completed", "result": {"text": answer}, **({"not_called": functions} if functions else {})}


def _handed_back(answer: str, calls: list[tuple[str, str]]) -> dict[str, Any]:
    """A run that ended by calling the caller's inline functions: each call's input, with any text before it."""
    try:
        return {"outcome": "completed", "result": {
            "text": answer, "calls": [{"function": name, "input": json.loads(sent or "{}")} for name, sent in calls]}}
    except ValueError as e:
        return {"outcome": "failed", "error_type": "BadCall",
                "reason": f"the input for {', '.join(name for name, _ in calls)} is not JSON: {e}"}


def run_subject(meta: dict[str, Any]) -> str:
    """What a new run id names for a run that follows this one: its caller, or else its harness."""
    return label(str(meta.get("caller") or meta["harness"]["ref"]))


def label(ref: str) -> str:
    """A harness ref as a run id's middle part: its last path segment, with only the characters a folder name keeps."""
    return re.sub(r"[^a-zA-Z0-9_-]", "-", ref.rsplit("/", 1)[-1])
