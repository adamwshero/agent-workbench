"""Report a harness run as events while it streams, and mark its sessions as dev runs.

The workbench wraps the harness client: each stream event passes through unchanged and in order, and is also reported
as a workbench event. The dev prefix goes in front of the session id.
"""

import hashlib
from collections.abc import Iterable, Iterator
from types import SimpleNamespace
from typing import Any

from workbench.errors import SessionIdError
from workbench.events import Emit

MAX_SESSION_ID = 100  # InvokeHarness rejects a longer runtimeSessionId.


def harness_proxy(client: Any, session_prefix: str, emit: Emit) -> SimpleNamespace:
    """Wrap a boto3 bedrock-agentcore client's invoke_harness. The same session id always gets the same prefix."""

    def invoke_harness(**request: Any) -> dict[str, Any]:
        session_id = f"{session_prefix}-{request['runtimeSessionId']}"
        if len(session_id) > MAX_SESSION_ID:
            raise SessionIdError(
                f"session id {session_id} has {len(session_id)} characters and the harness allows {MAX_SESSION_ID}; "
                "shorten session_prefix"
            )
        emit("harness_call", request_fields(request, session_id))
        response = client.invoke_harness(**{**request, "runtimeSessionId": session_id})
        return {**response, "stream": show_stream(response["stream"], emit)}

    return SimpleNamespace(invoke_harness=invoke_harness)


def request_fields(request: dict[str, Any], session_id: str) -> dict[str, Any]:
    """What the harness is being asked to run with. A field the request leaves out, such as the system prompt, model or
    skills, is None: the harness uses its own."""
    system_prompt = "".join(block.get("text", "") for block in request.get("systemPrompt", []))
    model = next(iter(request.get("model", {}).values()), {})
    effort = model.get("additionalParams", {}).get("additionalModelRequestFields", {}).get("output_config", {}).get("effort")
    return {
        "session_id": session_id,
        "model_id": model.get("modelId"),
        "effort": effort,
        "timeout_seconds": request.get("timeoutSeconds"),
        "system_prompt_chars": len(system_prompt) if "systemPrompt" in request else None,
        "system_prompt_digest": system_prompt_digest(system_prompt) if "systemPrompt" in request else None,
        "allowed_tools": request.get("allowedTools"),
        "skills": [_skill_name(skill) for skill in request["skills"]] if "skills" in request else None,
        "prompt_chars": sum(len(block.get("text", "")) for message in request["messages"] for block in message["content"]),
    }


def system_prompt_digest(system_prompt: str) -> str:
    """A short digest that shows whether two runs sent the same system prompt."""
    return hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()[:12]


def show_stream(stream: Iterable[dict[str, Any]], emit: Emit) -> Iterator[dict[str, Any]]:
    """Yield every harness event unchanged, reporting it first."""
    message_no = 0
    tool_names: dict[tuple[int, int], str] = {}
    tool_inputs: dict[tuple[int, int], list[str]] = {}
    thinking: set[tuple[int, int]] = set()
    for event in stream:
        if "messageStart" in event:
            message_no += 1
            emit("message_start", {"n": message_no, "role": event["messageStart"].get("role")})
        elif "contentBlockStart" in event:
            block = event["contentBlockStart"]
            start = block.get("start", {})
            key = (message_no, block.get("contentBlockIndex"))
            if "toolUse" in start:
                tool_names[key] = start["toolUse"].get("name")
                tool_inputs[key] = []
                emit("tool_call", {"name": tool_names[key], "tool_use_id": start["toolUse"].get("toolUseId")})
            else:
                emit("block_start", {"types": list(start)})
        elif "contentBlockDelta" in event:
            block = event["contentBlockDelta"]
            delta = block.get("delta", {})
            key = (message_no, block.get("contentBlockIndex"))
            if "text" in delta:
                emit("text", {"text": delta["text"]})
            elif "toolUse" in delta and key in tool_inputs:
                tool_inputs[key].append(delta["toolUse"].get("input", ""))
            elif "reasoningContent" in delta:
                emit("thinking", {"text": delta["reasoningContent"].get("text", ""), "first": key not in thinking})
                thinking.add(key)
        elif "contentBlockStop" in event:
            key = (message_no, event["contentBlockStop"].get("contentBlockIndex"))
            if key in tool_inputs:
                emit("tool_input", {"name": tool_names.pop(key), "input": "".join(tool_inputs.pop(key))})
            elif key in thinking:
                emit("thinking_end", {})
        elif "messageStop" in event:
            emit("stop", {"reason": event["messageStop"].get("stopReason")})
        elif "metadata" in event:
            metadata = event["metadata"]
            emit("usage", {"usage": metadata.get("usage"), "latency_ms": metadata.get("metrics", {}).get("latencyMs")})
        else:
            name = next(iter(event), "event")
            emit("stream_other", {"name": name, "data": event[name]})
        yield event


def _skill_name(skill: dict[str, Any]) -> str:
    source = skill.get("git", {}).get("path") or skill.get("s3", {}).get("uri") or skill.get("path") or str(skill)
    return str(source).rstrip("/").rsplit("/", 1)[-1]
