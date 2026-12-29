"""A run's events: what happened, in order, for the terminal and for the run's history.

Every event is a JSON object, {"t": seconds since the run started, "kind": ..., ...}.
Each sink receives every event. terminal_sink prints the CLI's text. jsonl_sink
appends each event to the run's events.jsonl, which the UI and `workbench reply`
read back.
"""

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

Event = dict[str, Any]
Sink = Callable[[Event], None]
Emit = Callable[[str, dict[str, Any]], None]

SHOWN_CHARS = 400  # how much of a tool call's input, or of an unknown stream event, the terminal shows


def emitter(sinks: list[Sink], started: float) -> Emit:
    """Send each event to every sink, stamped with its time since `started` (a time.monotonic() value)."""

    def emit(kind: str, fields: dict[str, Any]) -> None:
        event = {"t": round(time.monotonic() - started, 3), "kind": kind, **fields}
        for sink in sinks:
            sink(event)

    return emit


def jsonl_sink(path: Path) -> Sink:
    """Append each event to a JSON-lines file."""

    def write(event: Event) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")

    return write


def terminal_sink(out: TextIO) -> Sink:
    """Print each event as the CLI's text."""

    def write(event: Event) -> None:
        text = render(event)
        if text:
            out.write(text)
            out.flush()

    return write


def read_events(path: Path) -> list[Event]:
    """The events a run wrote, in order."""
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def render(event: Event) -> str:
    """The terminal text for one event; empty for events the terminal does not show."""
    renderer = RENDERERS.get(event["kind"])
    return renderer(event) if renderer is not None else ""


def _run_started(e: Event) -> str:
    lines = [
        f"run {e['run_id']}, saved in {e['run_dir']}",
        f"AWS identity {e['identity']}",
    ]
    if e["caller"]:
        lines.append(f"caller {e['caller']}" + (f", job {e['job']}" if e["job"] else ""))
        if e["unused"]:
            lines.append(f"defined for the caller, and not sent from here: {', '.join(e['unused'])}")
    if e["opt_in_flag"]:
        lines.append(f"opted in for this run only: {e['opt_in_flag']}")
    return "\n".join(lines) + "\n"


def _tool_plan(e: Event) -> str:
    return "\n".join([
        "=== tools for this run ===",
        f"always allowed: {e['always']}",
        *([f"named by the caller and in may_call, run in AWS for real: {e['caller']}"] if e["caller"] else []),
        f"opted in, run in AWS for real: {e['opted_in']}",
        *([f"named by the caller, left out since may_call does not list them: {e['left_out']}"] if e["left_out"] else []),
        f"removed from this run: {e['dropped']}",
    ]) + "\n"


OWN = "the harness's own"  # what a request that leaves a field out runs with


def _harness_call(e: Event) -> str:
    return "\n".join([
        f"\n=== harness call, session {e['session_id']} ===",
        f"model {e['model_id'] or OWN}, effort {e['effort']}, timeout {e['timeout_seconds'] or OWN} s",
        (f"system prompt {e['system_prompt_chars']} chars, sha256 {e['system_prompt_digest']}"
         if e["system_prompt_digest"] is not None else f"system prompt {OWN}"),
        f"allowed tools {e['allowed_tools']}",
        f"skills {e['skills'] if e['skills'] is not None else OWN}",
        f"prompt {e['prompt_chars']} chars",
    ]) + "\n"


def _thinking(e: Event) -> str:
    return f"\n(thinking) {e['text']}" if e["first"] else e["text"]


def _tool_input(e: Event) -> str:
    text = e["input"]
    return f"   input: {text[:SHOWN_CHARS]}{'...' if len(text) > SHOWN_CHARS else ''}\n"


def _usage(e: Event) -> str:
    return f"usage {json.dumps(e['usage'])}, latency {e['latency_ms']} ms\n"


def _stream_other(e: Event) -> str:
    return f"\n! {e['name']}: {json.dumps(e['data'], default=str)[:SHOWN_CHARS]}\n"


CALLERS_OWN = "the caller's own"  # skills the caller's definition names in place of the harness's


def _skill_sources(e: Event) -> str:
    if e["skills_dir"] is not None:
        lines = [f"=== skills for this run, from {e['skills_dir']} ({e['checkout'] or 'not in a git checkout'}) ==="]
    elif e.get("git") or e.get("s3"):  # only a Git or S3 source has its field
        lines = [f"=== skills for this run, from {e['checkout']} ==="]
    else:
        lines = [f"=== skills for this run: {CALLERS_OWN if e['named_by'] else 'as deployed'} ==="]
    for skill in e["skills"]:
        if skill["source"] == "local":
            lines.append(f"{skill['name']}: local, {skill['files']} files, {skill['bytes']} bytes, {skill['uri']}")
            lines.extend(_changes_lines(skill["changes"]))
        elif skill["source"] == "git":
            lines.append(f"{skill['name']}: {skill['where']}, {skill['files']} files, {skill['bytes']} bytes, {skill['uri']}")
        elif skill["source"] == "s3":
            lines.append(f"{skill['name']}: s3, {skill['location']}")
        else:
            lines.append(f"{skill['name']}: {CALLERS_OWN if e['named_by'] else 'deployed'}, {skill['location']}")
    if not e["skills"]:
        lines.append("the harness loads no skills")
    return "\n".join(lines) + "\n"


def _changes_lines(changes: dict[str, Any]) -> list[str]:
    """What the run tested: the uploaded skill against its deployed version. The diff stays in events.jsonl."""
    if changes["base"] is None:
        return [f"  no deployed version to compare with: {changes['reason']}"]
    counts = f"{len(changes['modified'])} modified, {len(changes['added'])} added, {len(changes['removed'])} removed"
    return [f"  vs {changes['base']} {changes['base_commit'][:12]}: {counts}",
            *(f"    {kind} {path}" for kind in ("modified", "added", "removed") for path in changes[kind])]


def _outcome(e: Event) -> str:
    outcome = e["outcome"]
    failed = outcome["outcome"] == "failed"
    status = f"failed: {outcome.get('error_type')}: {outcome.get('reason')}" if failed else outcome["outcome"]
    calls = [] if failed else outcome["result"].get("calls", [])
    return "".join([
        f"\n=== outcome: {status} ===\n",
        *(f"{call['function']} was called with:\n{json.dumps(call['input'], indent=2, ensure_ascii=False)}\n" for call in calls),
        *([f"it never called {', '.join(outcome['not_called'])}, which the caller defines\n"] if outcome.get("not_called") else []),
    ])


RENDERERS: dict[str, Callable[[Event], str]] = {
    "run_started": _run_started,
    "tool_plan": _tool_plan,
    "skill_sources": _skill_sources,
    "harness_call": _harness_call,
    "message_start": lambda e: f"\n--- message {e['n']} ({e['role']}) ---\n",
    "tool_call": lambda e: f"\n-> tool call: {e['name']}\n",
    "block_start": lambda e: f"\n[{', '.join(e['types']) or 'content block'}]\n",
    "text": lambda e: e["text"],
    "thinking": _thinking,
    "thinking_end": lambda e: "\n",
    "tool_input": _tool_input,
    "stop": lambda e: f"\n--- stop: {e['reason']} ---\n",
    "usage": _usage,
    "stream_other": _stream_other,
    "outcome": _outcome,
    # run_error is not rendered: the CLI prints the error itself.
}
