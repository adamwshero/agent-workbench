"""Run history: every run is a directory under runs/, read back by `workbench reply` and the UI.

runs/<run-id>/
  meta.json      the harness and its session, caller and job, parent run, opt-in tools, skill source, times, outcome
  job.json       the message the run sent, as {"prompt": ...}; for a caller's run, also the job's fields that filled it
                 and the caller as its file was
  events.jsonl   everything that happened, in order (see events.py)
"""

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from workbench.errors import RunHistoryError
from workbench.events import Event, read_events


def new_run_id(subject: str) -> str:
    """A sortable, unique run id naming the harness or caller, e.g. 20260117T234112Z-assistant-3f9a2c."""
    return f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{subject}-{uuid.uuid4().hex[:6]}"


def create_run(runs_dir: Path, run_id: str, meta: dict[str, Any], job: dict[str, Any]) -> Path:
    """Create the run's meta.json and job.json. The directory may already exist, holding only the
    UI's output.txt for the process; a directory that already holds a run is refused."""
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if (run_dir / "meta.json").exists():
        raise RunHistoryError(f"{run_dir} already holds a run")
    _write_json(run_dir / "meta.json", {"run_id": run_id, **meta})
    _write_json(run_dir / "job.json", job)
    return run_dir


def update_meta(run_dir: Path, fields: dict[str, Any]) -> None:
    """Merge fields into the run's meta.json."""
    _write_json(run_dir / "meta.json", {**read_meta(run_dir), **fields})


def read_meta(run_dir: Path) -> dict[str, Any]:
    return _read_json(run_dir / "meta.json")


def read_job(run_dir: Path) -> dict[str, Any]:
    return _read_json(run_dir / "job.json")


def run_events(run_dir: Path) -> list[Event]:
    path = run_dir / "events.jsonl"
    if not path.is_file():
        raise RunHistoryError(f"{run_dir} has no events.jsonl")
    return read_events(path)


def harness_turns(runs_dir: Path, session: str) -> list[str]:
    """The runs that reached a harness session, oldest first: each run whose meta.json names the session and whose
    events record a harness call. A run that stopped before calling the harness left the session as it was."""
    turns = []
    for meta_file in runs_dir.glob("*/meta.json"):
        meta = _read_json(meta_file)
        harness = meta.get("harness")
        if isinstance(harness, dict) and harness.get("session") == session and any(
                event["kind"] == "harness_call" for event in run_events(meta_file.parent)):
            turns.append((str(meta.get("started") or ""), meta_file.parent.name))
    return [run_id for _, run_id in sorted(turns)]


def find_run(runs_dir: Path, run_id: str) -> Path:
    run_dir = runs_dir / run_id
    if not (run_dir / "meta.json").is_file():
        raise RunHistoryError(f"no run {run_id} in {runs_dir}")
    return run_dir


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Write through a temporary file and rename it, so a reader never sees a half-written file."""
    partial = path.with_name(f".{path.name}.partial")
    partial.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(partial, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RunHistoryError(f"cannot read {path}: {e}") from e
    if not isinstance(data, dict):
        raise RunHistoryError(f"{path} holds a {type(data).__name__}, not a JSON object")
    return data
