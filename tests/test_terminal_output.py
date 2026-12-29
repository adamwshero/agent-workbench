"""People and agents read and search the CLI's text, so a change to it must be deliberate.

golden_terminal.json holds a recorded request and stream, and the exact text the CLI prints for them. The renderers
must still produce it, character for character.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from workbench.events import render
from workbench.harness_view import request_fields, show_stream

FIXTURE = json.loads((Path(__file__).parent / "golden_terminal.json").read_text(encoding="utf-8"))
GOLDEN: dict[str, str] = FIXTURE["golden"]


def _rendered(kind: str, fields: dict[str, Any]) -> str:
    return render({"t": 0.0, "kind": kind, **fields})


def test_harness_call() -> None:
    session = f"dev-test-{FIXTURE['request']['runtimeSessionId']}"
    assert _rendered("harness_call", request_fields(FIXTURE["request"], session)) == GOLDEN["harness_call"]


def test_stream() -> None:
    events: list[dict[str, Any]] = []
    list(show_stream(iter(FIXTURE["events"]), lambda kind, fields: events.append({"t": 0.0, "kind": kind, **fields})))
    assert "".join(render(event) for event in events) == GOLDEN["stream"]


@pytest.mark.parametrize(("outcome", "text"), [
    ({"outcome": "completed", "result": {"text": "All clear."}}, "\n=== outcome: completed ===\n"),
    ({"outcome": "failed", "error_type": "NoAnswer", "reason": "boom"}, "\n=== outcome: failed: NoAnswer: boom ===\n"),
    ({"outcome": "completed", "result": {"text": "", "calls": [{"function": "submit", "input": {"ok": True}}]}},
     '\n=== outcome: completed ===\nsubmit was called with:\n{\n  "ok": true\n}\n'),
    ({"outcome": "completed", "result": {"text": "Done."}, "not_called": ["submit"]},
     "\n=== outcome: completed ===\nit never called submit, which the caller defines\n"),
])
def test_outcome(outcome: dict[str, Any], text: str) -> None:
    assert _rendered("outcome", {"outcome": outcome}) == text


def test_tool_plan() -> None:
    """The one place a run says which tools could act for real, and what it took away from the harness."""
    plan = {"always": ["skills"], "caller": [], "opted_in": ["@gateway/search___query"], "left_out": [], "dropped": ["* (the harness's own allowance, on gateway)"]}

    assert _rendered("tool_plan", plan) == ("=== tools for this run ===\n"
                                            "always allowed: ['skills']\n"
                                            "opted in, run in AWS for real: ['@gateway/search___query']\n"
                                            "removed from this run: [\"* (the harness's own allowance, on gateway)\"]\n")


def test_a_caller_and_its_tools_are_named() -> None:
    """A caller can name tools that write, so its tools are told apart from the ones you opted in to, and one that is left
    out is not missed: the run is not quite what your service does."""
    started = {"run_id": "r1", "run_dir": "runs/r1", "identity": "arn", "opt_in_flag": [], "caller": "release-notes", "unused": []}

    assert _rendered("run_started", {**started, "job": "patch"}).endswith("AWS identity arn\ncaller release-notes, job patch\n")
    assert _rendered("run_started", {**started, "job": None}).endswith("caller release-notes\n")
    assert _rendered("run_started", {**started, "job": None, "unused": ["slack_channel", "request.qualifier"]}).endswith(
        "defined for the caller, and not sent from here: slack_channel, request.qualifier\n")
    plan = _rendered("tool_plan", {"always": ["skills"], "caller": ["@g/add"], "opted_in": [], "left_out": ["@g/delete"], "dropped": []})
    assert "named by the caller and in may_call, run in AWS for real: ['@g/add']\n" in plan
    assert "named by the caller, left out since may_call does not list them: ['@g/delete']\n" in plan


def test_skills_say_whether_the_caller_or_the_harness_names_them() -> None:
    """Both load from where they are deployed; which list it is decides whose skills the run tested."""
    event = {"skills_dir": None, "checkout": None, "skills": [{"name": "notes", "source": "deployed", "location": "s3://b/notes/"}]}

    assert _rendered("skill_sources", {**event, "named_by": None}) == "=== skills for this run: as deployed ===\nnotes: deployed, s3://b/notes/\n"
    assert _rendered("skill_sources", {**event, "named_by": "release-notes"}) == (
        "=== skills for this run: the caller's own ===\nnotes: the caller's own, s3://b/notes/\n")
