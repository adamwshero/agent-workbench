"""The harness view must report the run without changing what is read from its stream."""

from typing import Any

import pytest

from workbench.errors import SessionIdError
from workbench.events import render
from workbench.harness_view import harness_proxy, request_fields, show_stream

EVENTS: list[dict[str, Any]] = [
    {"messageStart": {"role": "assistant"}},
    {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "Reading the data."}}},
    {"contentBlockStart": {"contentBlockIndex": 1, "start": {"toolUse": {"toolUseId": "t1", "name": "submit_notes"}}}},
    {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"verdict": '}}}},
    {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '"ok"}'}}}},
    {"contentBlockStop": {"contentBlockIndex": 1}},
    {"messageStop": {"stopReason": "tool_use"}},
    {"metadata": {"usage": {"inputTokens": 10, "outputTokens": 5}, "metrics": {"latencyMs": 900}}},
]

REQUEST: dict[str, Any] = {
    "runtimeSessionId": "assistant-0123456789abcdef0123456789abcdef",
    "messages": [{"role": "user", "content": [{"text": "write it up"}]}],
    "systemPrompt": [{"text": "You write short reports."}],
}


def _collector() -> tuple[list[dict[str, Any]], Any]:
    events: list[dict[str, Any]] = []
    return events, lambda kind, fields: events.append({"kind": kind, **fields})


class RecordingClient:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def invoke_harness(self, **request: Any) -> dict[str, Any]:
        self.requests.append(request)
        return {"stream": iter(EVENTS)}


def test_the_stream_passes_through_unchanged_and_in_order() -> None:
    """The run's answer is read from these events after they are shown; the view must not alter them."""
    _, emit = _collector()
    assert list(show_stream(iter(EVENTS), emit)) == EVENTS


def test_events_carry_text_the_whole_tool_input_and_the_stop_reason() -> None:
    """The UI shows each tool call's full input, so it is reported whole, not cut to the terminal's width."""
    events, emit = _collector()

    list(show_stream(iter(EVENTS), emit))

    assert {"kind": "text", "text": "Reading the data."} in events
    assert {"kind": "tool_input", "name": "submit_notes", "input": '{"verdict": "ok"}'} in events
    assert {"kind": "stop", "reason": "tool_use"} in events


def test_every_call_in_a_session_gets_the_same_dev_prefix() -> None:
    """A reply sends the first turn's session id again; both calls must land in the same prefixed session."""
    client = RecordingClient()
    _, emit = _collector()
    proxy = harness_proxy(client, "dev-test", emit)

    for _ in range(2):
        list(proxy.invoke_harness(**REQUEST)["stream"])

    assert [r["runtimeSessionId"] for r in client.requests] == [f"dev-test-{REQUEST['runtimeSessionId']}"] * 2


def test_too_long_session_id_is_refused_before_calling_the_harness() -> None:
    client = RecordingClient()
    _, emit = _collector()
    proxy = harness_proxy(client, "dev-" + "x" * 60, emit)

    with pytest.raises(SessionIdError):
        proxy.invoke_harness(**REQUEST)
    assert client.requests == []


def test_prompt_digest_changes_when_the_system_prompt_changes() -> None:
    """The digest tells two prompts apart without printing either."""
    edited = {**REQUEST, "systemPrompt": [{"text": "You write long reports."}]}

    assert request_fields(REQUEST, "s")["system_prompt_digest"] != request_fields(edited, "s")["system_prompt_digest"]


def test_a_request_that_leaves_settings_to_the_harness_says_so() -> None:
    """A run sends no system prompt or model, and no skills unless you chose a source. Recording [] and the empty prompt's digest would claim it
    ran with none; it ran with the harness's own."""
    fields = request_fields({"messages": [{"role": "user", "content": [{"text": "hi"}]}], "allowedTools": ["skills"]}, "s")

    assert (fields["system_prompt_digest"], fields["skills"], fields["model_id"]) == (None, None, None)
    text = render({"t": 0.0, "kind": "harness_call", **fields})
    assert "system prompt the harness's own" in text and "skills the harness's own" in text
