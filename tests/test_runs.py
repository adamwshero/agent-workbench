"""Run history is what replies and the UI read back, so it must hold exactly what the run used and did."""

import json
import re
import time
from pathlib import Path

import pytest

from workbench import runs
from workbench.errors import RunHistoryError
from workbench.events import emitter, jsonl_sink, read_events


def test_run_ids_sort_by_time_and_name_the_harness() -> None:
    assert re.fullmatch(r"\d{8}T\d{6}Z-my_assistant-[0-9a-f]{6}", runs.new_run_id("my_assistant"))


def test_a_run_keeps_its_message_and_meta(tmp_path: Path) -> None:
    run_dir = runs.create_run(tmp_path, "r1", {"parent": None}, {"prompt": "hi"})

    runs.update_meta(run_dir, {"outcome": "completed"})

    assert runs.read_meta(run_dir) == {"run_id": "r1", "parent": None, "outcome": "completed"}
    assert runs.read_job(run_dir) == {"prompt": "hi"}


def test_events_are_read_back_in_order_with_their_time(tmp_path: Path) -> None:
    emit = emitter([jsonl_sink(tmp_path / "events.jsonl")], time.monotonic())

    emit("text", {"text": "a"})
    emit("stop", {"reason": "end_turn"})

    events = read_events(tmp_path / "events.jsonl")
    assert [(e["kind"], e.get("text"), e.get("reason")) for e in events] == [("text", "a", None), ("stop", None, "end_turn")]
    assert all(isinstance(e["t"], float) for e in events)


def test_missing_run_is_named(tmp_path: Path) -> None:
    with pytest.raises(RunHistoryError, match="no run nope"):
        runs.find_run(tmp_path, "nope")


def test_unreadable_meta_is_an_error_not_an_empty_run(tmp_path: Path) -> None:
    (tmp_path / "r1").mkdir()
    (tmp_path / "r1" / "meta.json").write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")

    with pytest.raises(RunHistoryError, match="not a JSON object"):
        runs.read_meta(tmp_path / "r1")
