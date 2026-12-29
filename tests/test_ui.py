"""The UI server can start paid runs, so only its own page may drive it, and it must report every way a run ends."""

import http.client
import json
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from botocore.exceptions import UnauthorizedSSOTokenError

from workbench import ui
from workbench.errors import SkillSourceError
from workbench.git_skills import GitTag

TOKEN = "test-token"
ASK = {"harness": "assistant-Ab1", "text": "What changed overnight?"}
ANSWERED = [{"t": 1, "kind": "outcome", "outcome": {"outcome": "completed", "result": {"text": "Nothing much."}}}]
SETTINGS = """aws_profile = "p"
aws_region = "us-east-1"
session_prefix = "dev-test"
opt_in_tools = ["@gateway/search___query"]
[tool_switches]
"Release notes" = "@gateway/notes___add"
"""
QUICK = [sys.executable, "-c", "pass"]
SLOW = [sys.executable, "-c", "import time; time.sleep(30)"]


def _new_state(folder: Path, settings: str) -> ui.UiState:
    (folder / "workbench.toml").write_text(settings, encoding="utf-8")
    return ui.new_state(folder / "workbench.toml", "p", folder / "runs", folder / "skill-sources.json", TOKEN, 0)


@pytest.fixture
def state(tmp_path: Path) -> Iterator[ui.UiState]:
    state = _new_state(tmp_path, f'{SETTINGS}[skills]\nbucket = "acme-skills"\nlocal_dir = "{tmp_path}"\n')
    server = ui.make_server(state)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)  # looks for shutdown every 10 ms
    thread.start()
    yield state
    server.shutdown()
    server.server_close()
    if state.active is not None and state.active.process.poll() is None:
        state.active.process.kill()


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The run commands the server would start, recorded in place of starting them."""
    recorded: list[list[str]] = []
    monkeypatch.setattr(ui, "launch", lambda state, run_id, command: recorded.append(command) or run_id)
    return recorded


def _request(state: ui.UiState, method: str, path: str, body: dict[str, Any] | None, headers: dict[str, str]
             ) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", state.port, timeout=20)
    connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    response = connection.getresponse()
    return response.status, response.read()


def _api(state: ui.UiState, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, Any]:
    status, data = _request(state, method, path, body, {
        "Host": f"127.0.0.1:{state.port}", "X-Workbench-Token": TOKEN, "Content-Type": "application/json",
    })
    return status, data


def _lines(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def test_the_page_loads_without_a_token(state: ui.UiState) -> None:
    status, data = _request(state, "GET", "/", None, {"Host": f"127.0.0.1:{state.port}"})

    assert status == 200
    assert b"<script src=\"/app.js\"" in data


def test_api_without_the_token_is_refused(state: ui.UiState) -> None:
    """Another page in the browser can reach localhost, but cannot know the token in the URL fragment."""
    status, _ = _request(state, "GET", "/api/catalog", None, {"Host": f"127.0.0.1:{state.port}"})

    assert status == 403


def test_a_foreign_host_is_refused_even_with_the_token(state: ui.UiState) -> None:
    """A DNS-rebinding page arrives with its own Host name."""
    status, _ = _request(state, "GET", "/api/catalog", None, {"Host": "evil.example", "X-Workbench-Token": TOKEN})

    assert status == 403


def _recorded_run(state: ui.UiState, run_id: str, events: list[dict[str, Any]]) -> Path:
    run_dir = state.runs_dir / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "meta.json").write_text(json.dumps({"run_id": run_id, "harness": {"ref": "assistant", "session": "s"}}), encoding="utf-8")
    (run_dir / "job.json").write_text(json.dumps({"prompt": "What changed?"}), encoding="utf-8")
    (run_dir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return run_dir


def test_runs_are_named_by_what_each_was_asked_so_they_can_be_told_apart(state: ui.UiState) -> None:
    """Named by their harness, ten runs of one harness would look the same."""
    for run_id, prompt in (("a-first", "\n  Summarize the release.\nKeep it short."), ("b-reply", "Shorter still?")):
        (_recorded_run(state, run_id, []) / "job.json").write_text(json.dumps({"prompt": prompt}), encoding="utf-8")
    (_recorded_run(state, "c-starting", []) / "job.json").unlink()

    _, data = _api(state, "GET", "/api/catalog", None)
    titles = {run["run_id"]: run["title"] for run in json.loads(data)["runs"]}

    assert titles == {"a-first": "Summarize the release.", "b-reply": "Shorter still?", "c-starting": ""}


def test_a_past_run_is_replayed_with_its_message(state: ui.UiState) -> None:
    _recorded_run(state, "r1", [{"t": 0.1, "kind": "text", "text": "hi <script>"}])

    status, data = _api(state, "GET", "/api/runs/r1/events", None)
    lines = _lines(data)

    assert status == 200
    assert [line["kind"] for line in lines] == ["job", "text", "history_end"]
    assert lines[0]["job"] == {"prompt": "What changed?"}


def test_a_missing_run_is_404_before_any_stream(state: ui.UiState) -> None:
    status, _ = _api(state, "GET", "/api/runs/nope/events", None)

    assert status == 404


LIVE_RUN = """
import json, pathlib, sys, time
run = pathlib.Path(sys.argv[1])
(run / "meta.json").write_text(json.dumps({"run_id": run.name}))
(run / "job.json").write_text(json.dumps({"prompt": "What changed?"}))
with (run / "events.jsonl").open("a") as f:
    for n in range(3):
        f.write(json.dumps({"t": n, "kind": "text", "text": str(n)}) + "\\n"); f.flush(); time.sleep(0.3)
print("about to fail")
sys.exit(3)
"""


def test_a_live_run_is_followed_until_its_process_exits(state: ui.UiState) -> None:
    """A crash writes no run_finished; the stream must still end, with the exit code and output."""
    run_dir = state.runs_dir / "live"
    ui.launch(state, "live", [sys.executable, "-c", LIVE_RUN, str(run_dir)])

    status, data = _api(state, "GET", "/api/runs/live/events", None)
    lines = _lines(data)

    assert status == 200
    assert [line["kind"] for line in lines] == ["job", "text", "text", "text", "process_exit"]
    assert lines[-1]["exit_code"] == 3
    assert "about to fail" in lines[-1]["output_tail"]


def test_one_run_at_a_time(state: ui.UiState) -> None:
    ui.launch(state, "first", SLOW)

    status, data = _api(state, "POST", "/api/asks", ASK)

    assert status == 409
    assert "first" in json.loads(data)["error"]


def test_stop_ends_the_process(state: ui.UiState) -> None:
    ui.launch(state, "long", SLOW)

    status, _ = _api(state, "POST", "/api/runs/long/stop", None)

    assert status == 200
    assert state.active is not None and state.active.process.wait(10) is not None
    assert state.active.stopped


def test_a_skills_folder_reaches_the_run_command(state: ui.UiState, commands: list[list[str]], tmp_path: Path) -> None:
    status, _ = _api(state, "POST", "/api/asks", {**ASK, "skills_dir": str(tmp_path)})

    assert status == 202
    assert commands[0][commands[0].index("--skills-dir") + 1] == str(tmp_path.resolve())


def test_a_missing_skills_folder_is_refused(state: ui.UiState) -> None:
    status, _ = _api(state, "POST", "/api/asks", {**ASK, "skills_dir": "/no/such/folder"})

    assert status == 400
    assert state.active is None


def test_catalog_offers_the_configured_skills_folder(state: ui.UiState, tmp_path: Path) -> None:
    _, data = _api(state, "GET", "/api/catalog", None)

    assert json.loads(data)["skills"]["local_dir"] == str(tmp_path)


def test_a_skills_version_reaches_the_run_command(state: ui.UiState, commands: list[list[str]], tmp_path: Path) -> None:
    """The = form keeps git from ever seeing the ref as an option, and the run resolves it once."""
    status, _ = _api(state, "POST", "/api/asks", {**ASK, "skills_dir": str(tmp_path), "skills_ref": "feat/format"})

    assert status == 202
    assert "--skills-ref=feat/format" in commands[0]


@pytest.mark.parametrize("skills_dir, skills_ref", [(None, "feat/format"), ("<tmp>", "--output=/tmp/x"), ("<tmp>", " ")])
def test_a_bad_skills_version_is_refused_before_any_run(state: ui.UiState, tmp_path: Path, skills_dir: str | None,
                                                        skills_ref: str) -> None:
    status, _ = _api(state, "POST", "/api/asks", {**ASK, "skills_dir": str(tmp_path) if skills_dir else None, "skills_ref": skills_ref})

    assert status == 400
    assert state.active is None


def test_versions_list_the_folders_branches(state: ui.UiState, plugins: Path) -> None:
    """The page offers these as the Version choices, and asks again whenever its window regains focus."""
    status, data = _api(state, "GET", f"/api/skills/versions?dir={quote(str(plugins / 'skills'))}", None)
    versions = json.loads(data)

    assert status == 200
    assert versions["repo"] == str(plugins.resolve())
    assert versions["working_copy"] == {"branch": "main", "described": versions["working_copy"]["described"], "dirty": False}
    assert [branch["name"] for branch in versions["branches"]] == ["main", "origin/main"]


def test_versions_of_a_folder_outside_git_offer_only_its_files(state: ui.UiState, tmp_path: Path) -> None:
    status, data = _api(state, "GET", f"/api/skills/versions?dir={quote(str(tmp_path))}", None)

    assert status == 200
    assert json.loads(data)["repo"] is None


def test_versions_of_a_missing_folder_are_refused(state: ui.UiState) -> None:
    status, _ = _api(state, "GET", "/api/skills/versions?dir=/no/such/folder", None)

    assert status == 400


def test_run_again_launches_a_rerun_with_the_pages_settings(state: ui.UiState, commands: list[list[str]], tmp_path: Path) -> None:
    """The attempt takes the Skill Source in Run setup now, and the run's own message."""
    _recorded_run(state, "r1", [])

    status, data = _api(state, "POST", "/api/runs/r1/rerun", {"skills_dir": str(tmp_path), "skills_ref": "feat/format"})

    assert status == 202
    command = commands[0]
    assert command[command.index("rerun") + 1] == "r1"
    assert command[command.index("--run-id") + 1] == json.loads(data)["run_id"]
    assert "--skills-ref=feat/format" in command


def test_a_reply_launches_a_reply_to_that_run(state: ui.UiState, commands: list[list[str]]) -> None:
    _recorded_run(state, "r1", ANSWERED)

    status, data = _api(state, "POST", "/api/runs/r1/reply", {"text": "And the week before?"})
    empty, _ = _api(state, "POST", "/api/runs/r1/reply", {"text": " "})
    missing, _ = _api(state, "POST", "/api/runs/nope/reply", {"text": "hi"})

    assert (status, empty, missing) == (202, 400, 404)
    assert commands[0][4:7] == ["reply", "r1", "--text=And the week before?"] and len(commands) == 1
    assert "-assistant-" in json.loads(data)["run_id"]


def test_a_run_without_its_message_cannot_be_run_again(state: ui.UiState) -> None:
    (_recorded_run(state, "r1", []) / "job.json").unlink()

    assert _api(state, "POST", "/api/runs/r1/rerun", {})[0] == 400
    assert _api(state, "POST", "/api/runs/nope/rerun", {})[0] == 404
    assert state.active is None


def test_nothing_starts_until_the_last_runs_exit_is_recorded(state: ui.UiState) -> None:
    """Between a process exiting and its exit being recorded, its run still has no outcome in runs/."""
    done = subprocess.Popen(QUICK)
    done.wait()
    state.active = ui.Launched(run_id="done", process=done, stopped=False)

    status, _ = _api(state, "POST", "/api/asks", ASK)

    assert status == 409


@pytest.mark.parametrize("stopped, outcome", [(True, "stopped"), (False, "crashed")])
def test_a_run_that_ended_without_saying_how_gets_an_outcome(state: ui.UiState, stopped: bool, outcome: str) -> None:
    """A stopped or killed process writes no outcome of its own; without one, Recent Runs would show it running forever."""
    run_dir = _recorded_run(state, "r1", [])

    ui._watch(state, ui.Launched(run_id="r1", process=subprocess.Popen(QUICK), stopped=stopped))

    assert json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))["outcome"] == outcome
    assert state.exit_codes == {"r1": 0}


SKILLS = "git@gitlab.com:acme/platform/agent-skills.git"


def _tags(url: str) -> list[GitTag]:
    """git ls-remote as it answers for the one repository this laptop reaches."""
    if url != SKILLS:
        raise SkillSourceError(f"cannot reach {url}: Repository not found")
    return [GitTag(name="v2.4.0", commit="a1b2c3"), GitTag(name="v2.3.0", commit="0a1b2c3d4e5f")]


def test_a_repository_is_kept_only_once_git_reaches_it(state: ui.UiState, monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo would otherwise sit in the list and fail every run that picked it."""
    monkeypatch.setattr(ui, "git_tags", _tags)

    added = _api(state, "POST", "/api/skills/git", {"url": "gitlab.com/acme/platform/agent-skills"})
    unreachable = _api(state, "POST", "/api/skills/git", {"url": "git@gitlab.com:acme/platform/nope.git"})
    command = _api(state, "POST", "/api/skills/git", {"url": "ext::sh -c id"})
    _, listed = _api(state, "GET", "/api/skills/git", None)

    assert (added[0], unreachable[0], command[0]) == (201, 400, 400)
    assert "Repository not found" in json.loads(unreachable[1])["error"]
    assert json.loads(listed) == {"repositories": [SKILLS]}


def test_an_added_repositorys_tags_are_listed(state: ui.UiState, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui, "git_tags", _tags)
    _api(state, "POST", "/api/skills/git", {"url": SKILLS})

    status, data = _api(state, "GET", f"/api/skills/git/tags?url={quote(SKILLS, safe='')}", None)
    not_added = _api(state, "GET", "/api/skills/git/tags?url=git%40gitlab.com%3Aother%2Frepo.git", None)[0]

    assert status == 200
    assert [tag["name"] for tag in json.loads(data)["tags"]] == ["v2.4.0", "v2.3.0"]
    assert not_added == 404


@pytest.mark.parametrize("source, flags", [
    ({"skills_git": SKILLS, "skills_tag": "v2.3.0"}, [f"--skills-git={SKILLS}", "--skills-tag=v2.3.0"]),
    ({"skills_s3": "s3://acme-test/tags/v2.3.0/skills/"}, ["--skills-s3=s3://acme-test/tags/v2.3.0/skills"]),
    ({}, []),
])
def test_one_skills_source_reaches_the_run_command(state: ui.UiState, commands: list[list[str]],
                                                   source: dict[str, str], flags: list[str]) -> None:
    """The source decides which skills a paid run tests, so it must arrive as given and in = form; none is deployed."""
    status, _ = _api(state, "POST", "/api/asks", {**ASK, "skills_dir": None, "skills_ref": None, **source})

    assert status == 202
    assert [arg for arg in commands[0] if arg.startswith("--skills")] == flags


@pytest.mark.parametrize("source", [
    {"skills_git": SKILLS, "skills_tag": None},
    {"skills_git": None, "skills_tag": "v2.3.0"},
    {"skills_git": SKILLS, "skills_tag": "v2.3.0", "skills_s3": "s3://acme-test/skills"},
    {"skills_git": "ext::sh -c id", "skills_tag": "v1"},
    {"skills_git": SKILLS, "skills_tag": "--upload-pack=x"},
    {"skills_s3": "acme-test/skills"},
])
def test_a_source_that_is_incomplete_doubled_or_unsafe_never_starts_a_run(state: ui.UiState, commands: list[list[str]],
                                                                         source: dict[str, str | None]) -> None:
    status, _ = _api(state, "POST", "/api/asks", {**ASK, "skills_dir": None, "skills_ref": None, **source})

    assert status == 400
    assert commands == []


def test_a_server_with_no_skills_bucket_offers_none(tmp_path: Path) -> None:
    """Git and Local skills are uploaded to the bucket, so without one the page must be able to leave them out."""
    bare = _new_state(tmp_path, SETTINGS)

    assert ui.catalog(bare) == {"runs": [], "active": None, "skills": {"local_dir": None, "bucket": None}}


class Harnesses:
    """boto3, as the page server reads the account's harnesses."""

    def __init__(self, **kwargs: Any) -> None:
        pass

    def client(self, name: str) -> Any:
        return self

    def get_paginator(self, name: str) -> "Harnesses":
        return self

    def paginate(self) -> list[dict[str, Any]]:
        return [{"harnesses": [
            {"harnessId": "draft-1", "harnessName": "draft", "arn": "arn:aws:bedrock-agentcore:us-east-1:1:harness/draft-1", "status": "CREATING"},
            {"harnessId": "assistant-Ab1", "harnessName": "assistant", "arn": "arn:aws:bedrock-agentcore:us-east-1:1:harness/assistant-Ab1", "status": "READY"}]}]

    def get_harness(self, harnessId: str) -> dict[str, Any]:
        return {"harness": {"skills": [{"s3": {"uri": "s3://b/skills/release-notes/"}}],
                            "tools": [{"name": "gateway"}], "allowedTools": ["*"]}}


def test_the_page_lists_the_accounts_harnesses(state: ui.UiState, monkeypatch: pytest.MonkeyPatch) -> None:
    """A harness not READY is listed but not read, since it cannot be messaged. Each skill comes with the source it loads
    from, which Skill Source names, so nobody runs as deployed without seeing what that is."""
    monkeypatch.setattr(ui.boto3, "Session", Harnesses)

    status, data = _api(state, "GET", "/api/agentcore/harnesses", None)

    assert status == 200
    assert [(h["name"], h["status"], h["skills"], h["tools"]) for h in json.loads(data)["harnesses"]] == [
        ("assistant", "READY", [{"name": "release-notes", "label": "S3: b", "location": "s3://b/skills/release-notes/"}], ["gateway"]),
        ("draft", "CREATING", [], [])]


def test_a_message_to_a_harness_starts_workbench_ask(state: ui.UiState, commands: list[list[str]]) -> None:
    status, data = _api(state, "POST", "/api/asks", {**ASK, "skills_s3": "s3://acme-skills/tags/v2.6.0/skills"})
    empty, _ = _api(state, "POST", "/api/asks", {**ASK, "text": "  "})

    assert status == 202 and empty == 400
    command = commands[0]
    assert command[3] == "--aws-profile=p"
    assert command[4:7] == ["ask", "assistant-Ab1", "--text=What changed overnight?"]
    assert "--skills-s3=s3://acme-skills/tags/v2.6.0/skills" in command
    assert json.loads(data)["run_id"].split("-", 1)[1].startswith("assistant-Ab1")


NOTES: dict[str, Any] = {
    "harness": "assistant",
    "prompt": "Write the notes for $version.",
    "request": {"allowedTools": ["@gateway/notes___list", "@gateway/notes___delete"]},
}
RUN = {"caller": "release-notes", "job": "patch"}
MAY_CALL = 'may_call = ["@gateway/notes___list"]\n'


@pytest.fixture
def callers(state: ui.UiState, tmp_path: Path) -> Path:
    """A folder of callers with one in it, and jobs for it: one that can run and one that lacks a field."""
    folder, jobs = tmp_path / "callers", tmp_path / "jobs" / "release-notes"
    folder.mkdir()
    jobs.mkdir(parents=True)
    (folder / "release-notes.json").write_text(json.dumps(NOTES), encoding="utf-8")
    (jobs / "patch.json").write_text('{"version": "2.3.1"}', encoding="utf-8")
    (jobs / "unfinished.json").write_text("{}", encoding="utf-8")
    state.settings_file.write_text(f'{SETTINGS}[callers]\ndir = "{folder}"\njobs_dir = "{tmp_path / "jobs"}"\n{MAY_CALL}', encoding="utf-8")
    return folder


@pytest.fixture
def printed(state: ui.UiState, callers: Path, tmp_path: Path) -> Path:
    """The same caller, printed by a command in place of the folder. It adds a line to a file each time it runs, and
    prints what callers.json holds, or fails when that is gone. Returns callers.json."""
    source = tmp_path / "callers.json"
    source.write_text(json.dumps({"release-notes": NOTES}), encoding="utf-8")
    code = f"open({str(tmp_path / 'ran')!r}, 'a').write('ran\\n'); print(open({str(source)!r}).read())"
    state.settings_file.write_text(f"{SETTINGS}[callers]\ncommand = {json.dumps([sys.executable, '-c', code])}\n"
                                   f'jobs_dir = "{tmp_path / "jobs"}"\n{MAY_CALL}', encoding="utf-8")
    return source


def _times_run(source: Path) -> int:
    return len((source.parent / "ran").read_text(encoding="utf-8").splitlines())


def test_run_setup_shows_what_each_job_sends_before_it_is_sent(state: ui.UiState, callers: Path) -> None:
    """The tools too, since they act for real, and the ones left out, since the run is then not quite your service's. One
    broken file must not hide the callers that work."""
    (callers / "broken.toml").write_text("harness = ", encoding="utf-8")
    (callers / "chat.json").write_text(json.dumps({"harness": "assistant", "slack_channel": "#chat"}), encoding="utf-8")

    status, data = _api(state, "GET", "/api/callers", None)
    setup = json.loads(_api(state, "GET", "/api/setup", None)[1])

    listed = json.loads(data)
    broken, chat, notes = listed["callers"]
    assert status == 200 and (listed["source"], listed["kept"], listed["error"]) == (f"the folder {callers}", False, None)
    assert setup == {"opt_in_tools": ["@gateway/search___query"], "tool_switches": [{"name": "Release notes", "tool": "@gateway/notes___add"}]}
    assert broken["name"] == "broken" and "cannot read" in broken["error"]
    assert (notes["harness"], notes["tools"], notes["left_out"]) == ("assistant", ["@gateway/notes___list"], ["@gateway/notes___delete"])
    assert (notes["has_prompt"], notes["fields"], notes["system_prompt_chars"], notes["model_id"], notes["skills"]) == (True, ["version"], None, None, None)
    assert notes["jobs"][0] == {"name": "patch", "error": None, "message": "Write the notes for 2.3.1."}
    assert notes["jobs"][1]["message"] is None and "has no version" in notes["jobs"][1]["error"]
    assert (chat["has_prompt"], chat["jobs"], chat["unused"]) == (False, [], ["slack_channel"])


def test_the_page_learns_what_a_caller_replaces_without_its_text_or_keys(state: ui.UiState, callers: Path) -> None:
    """The names of its model, function and skills say what is tested. The rest stays where it is defined."""
    own = {"systemPrompt": [{"text": "Be secret-ly brief."}], "model": {"bedrockModelConfig": {"modelId": "m-1"}},
           "skills": [{"s3": {"uri": "s3://acme-skills/changelog/"}}],
           "tools": [{"type": "inline_function", "name": "submit", "config": {"inlineFunction": {"description": "d", "inputSchema": {}}}},
                     {"type": "remote_mcp", "name": "s", "config": {"remoteMcp": {"url": "https://x?k=secret", "headers": {"k": "secret"}}}}]}
    (callers / "release-notes.json").write_text(json.dumps({**NOTES, "request": own}), encoding="utf-8")

    data = _api(state, "GET", "/api/callers", None)[1]

    notes = json.loads(data)["callers"][0]
    assert (notes["model_id"], notes["system_prompt_chars"], notes["functions"]) == ("m-1", 19, ["submit"])
    assert notes["skills"] == [{"name": "changelog", "label": "S3: acme-skills", "location": "s3://acme-skills/changelog/"}]
    assert b"secret" not in data


def test_run_setup_never_shows_other_tools_than_a_run_would_use(state: ui.UiState, callers: Path) -> None:
    """Each run reads these files itself, so a page showing them as they were when it opened could promise a run without
    a tool that then acts for real."""
    before = json.loads(_api(state, "GET", "/api/callers", None)[1])
    settings = state.settings_file.read_text(encoding="utf-8")
    state.settings_file.write_text(settings.replace("search___query", "search___delete").replace("notes___list", "notes___publish"),
                                   encoding="utf-8")
    (callers / "release-notes.json").write_text(json.dumps(NOTES).replace("notes___list", "notes___publish"), encoding="utf-8")

    after = json.loads(_api(state, "GET", "/api/callers", None)[1])

    assert before["callers"][0]["tools"] == ["@gateway/notes___list"] and after["callers"][0]["tools"] == ["@gateway/notes___publish"]
    assert json.loads(_api(state, "GET", "/api/setup", None)[1])["opt_in_tools"] == ["@gateway/search___delete"]


def test_an_edited_caller_file_shows_without_asking(state: ui.UiState, callers: Path) -> None:
    """You edit it in your editor and come back to the page. A run would use the edit, so the page must show it."""
    _api(state, "GET", "/api/callers", None)
    (callers / "release-notes.json").write_text(json.dumps(NOTES).replace("Write the notes", "List the changes"), encoding="utf-8")

    listed = json.loads(_api(state, "GET", "/api/callers", None)[1])

    assert listed["callers"][0]["jobs"][0]["message"] == "List the changes for 2.3.1."


def test_a_command_runs_only_when_asked_and_jobs_are_always_read(state: ui.UiState, printed: Path) -> None:
    """The page asks for its callers whenever its window regains focus, and a command can take seconds and reach a cloud.
    A job is a file you are editing right now."""
    first = json.loads(_api(state, "POST", "/api/callers/read", None)[1])
    printed.write_text(json.dumps({"release-notes": NOTES, "triage": {"harness": "assistant"}}), encoding="utf-8")
    (printed.parent / "jobs" / "release-notes" / "minor.json").write_text('{"version": "2.4"}', encoding="utf-8")

    kept = json.loads(_api(state, "GET", "/api/callers", None)[1])
    ran = _times_run(printed)
    again = json.loads(_api(state, "POST", "/api/callers/read", None)[1])

    assert first["kept"] and [caller["name"] for caller in kept["callers"]] == ["release-notes"] and ran == 1
    assert [job["name"] for job in kept["callers"][0]["jobs"]] == ["minor", "patch", "unfinished"]
    assert [caller["name"] for caller in again["callers"]] == ["release-notes", "triage"] and _times_run(printed) == 2


def test_another_account_or_table_is_never_shown_the_last_ones_callers(state: ui.UiState, printed: Path) -> None:
    """The command may answer for the profile it runs under, so what it said for one account is not true of another."""
    _api(state, "GET", "/api/callers", None)
    _api(state, "GET", "/api/callers", None)
    once = _times_run(printed)
    state.profile = "other"
    _api(state, "GET", "/api/callers", None)
    state.settings_file.write_text(state.settings_file.read_text(encoding="utf-8").replace("us-east-1", "eu-west-1"), encoding="utf-8")
    _api(state, "GET", "/api/callers", None)

    assert (once, _times_run(printed)) == (1, 3)


def test_a_failed_command_is_told_once_and_starts_no_run(state: ui.UiState, printed: Path, commands: list[list[str]]) -> None:
    """Its error stays on the page until you read again, and the callers of an earlier read are not offered in its place."""
    _api(state, "POST", "/api/callers/read", None)
    printed.unlink()

    failed = json.loads(_api(state, "POST", "/api/callers/read", None)[1])
    kept = json.loads(_api(state, "GET", "/api/callers", None)[1])
    status, _ = _api(state, "POST", "/api/runs", RUN)

    assert failed["callers"] == kept["callers"] == [] and "No such file" in failed["error"] and failed["error"] == kept["error"]
    assert (status, commands, _times_run(printed)) == (400, [], 2)


def test_the_page_never_chooses_the_command(state: ui.UiState, printed: Path) -> None:
    """It runs a program on this laptop, so only workbench.toml may name it."""
    _api(state, "POST", "/api/callers/read", {"command": ["touch", str(printed.parent / "touched")]})

    assert not (printed.parent / "touched").exists() and _times_run(printed) == 1
    assert _request(state, "POST", "/api/callers/read", None, {"Host": f"127.0.0.1:{state.port}"})[0] == 403
    assert _times_run(printed) == 1


def test_without_a_callers_table_the_page_has_a_request_for_a_coding_agent(state: ui.UiState) -> None:
    """The agent opens in another repository, so the request has to give this folder in full."""
    listed = json.loads(_api(state, "GET", "/api/callers", None)[1])

    assert listed == {"source": None, "connect": ui.connect_request(state.settings_file.resolve().parent)}
    assert json.loads(_api(state, "POST", "/api/callers/read", None)[1]) == listed
    assert Path(re.findall(r"the workbench in (\S+)\. ", listed["connect"])[0]).is_absolute()


def test_the_readme_has_the_same_request_and_the_section_it_names() -> None:
    """An agent sent to a section that has been renamed would be left to guess the rules that keep it from changing anything."""
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    request = ui.connect_request(Path("/path/to/workbench"))

    assert f"```text\n{request}\n```" in readme
    assert f"\n### {re.findall(r'\"([^\"]+)\"', request)[0]}\n" in readme


def test_a_callers_job_starts_workbench_run(state: ui.UiState, callers: Path, commands: list[list[str]]) -> None:
    status, data = _api(state, "POST", "/api/runs", {**RUN, "skills_s3": "s3://acme-skills/v2"})

    assert status == 202
    assert commands[0][4:7] == ["run", "release-notes", "--job=patch"]
    assert "--skills-s3=s3://acme-skills/v2" in commands[0]
    assert "-release-notes-" in json.loads(data)["run_id"]


def test_a_message_through_a_caller_starts_workbench_run(state: ui.UiState, callers: Path, commands: list[list[str]]) -> None:
    """In = form, so a message that begins with a dash is not read as an option."""
    status, data = _api(state, "POST", "/api/callers/asks", {"caller": "release-notes", "text": "--job is a flag"})
    refused = [_api(state, "POST", "/api/callers/asks", body)[0] for body in ({"caller": "release-notes", "text": " "}, {"caller": "gone", "text": "hi"})]

    assert (status, refused, len(commands)) == (202, [400, 400], 1)
    assert commands[0][4:7] == ["run", "release-notes", "--text=--job is a flag"]
    assert "-release-notes-" in json.loads(data)["run_id"]


@pytest.mark.parametrize("body", [
    {**RUN, "caller": "../release-notes"}, {**RUN, "caller": "--help"}, {**RUN, "job": "../release-notes/patch"},
    {**RUN, "job": "unfinished"}, {"caller": "release-notes"},
])
def test_a_caller_or_job_that_cannot_run_starts_nothing(state: ui.UiState, callers: Path, commands: list[list[str]],
                                                        body: dict[str, str]) -> None:
    """Refused here, the page still shows the choice to correct; a started run would only fail."""
    status, _ = _api(state, "POST", "/api/runs", body)

    assert status == 400 and commands == []


def test_starting_a_run_does_not_run_the_command_twice(state: ui.UiState, printed: Path, commands: list[list[str]]) -> None:
    """The run reads your callers itself. Reading them here too would double a wait of seconds."""
    _api(state, "POST", "/api/callers/read", None)

    status, _ = _api(state, "POST", "/api/runs", RUN)

    assert (status, len(commands), _times_run(printed)) == (202, 1, 1)


def test_a_switched_on_tool_reaches_every_kind_of_run(state: ui.UiState, callers: Path, commands: list[list[str]]) -> None:
    """The switch says the tool is on, so a reply or a rerun without it would test something else."""
    _recorded_run(state, "r1", ANSWERED)
    on = {"opt_in_tools": ["@gateway/notes___add"]}

    for path, body in (("/api/asks", ASK), ("/api/runs", RUN), ("/api/runs/r1/reply", {"text": "And?"}), ("/api/runs/r1/rerun", {})):
        assert _api(state, "POST", path, {**body, **on})[0] == 202
        assert _api(state, "POST", path, {**body, "opt_in_tools": []})[0] == 202

    assert [[arg for arg in command if "opt-in" in arg] for command in commands] == [["--opt-in-tool=@gateway/notes___add"], []] * 4


@pytest.mark.parametrize("tools", [["@gateway/notes___delete"], ["*"], ["@gateway/notes___add", "*"], "@gateway/notes___add", [1]])
def test_the_page_can_switch_on_only_the_tools_you_listed(state: ui.UiState, commands: list[list[str]], tools: Any) -> None:
    """A tool acts for real, so writing it into workbench.toml stays the one way to let the page offer it."""
    status, _ = _api(state, "POST", "/api/asks", {**ASK, "opt_in_tools": tools})

    assert status == 400 and commands == []


def test_a_reply_or_rerun_its_command_would_refuse_starts_nothing(state: ui.UiState, commands: list[list[str]]) -> None:
    """Refused after it starts, a reply is listed as a run that did not start and its text is gone from the page."""
    call = {"t": 0, "kind": "harness_call"}
    _recorded_run(state, "a-first", [call, *ANSWERED])
    _recorded_run(state, "b-later", [call])

    older, data = _api(state, "POST", "/api/runs/a-first/reply", {"text": "And?"})
    unanswered, _ = _api(state, "POST", "/api/runs/b-later/reply", {"text": "And?"})
    meta = state.runs_dir / "b-later" / "meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text(encoding="utf-8")), "caller": "gone", "job": "patch"}), encoding="utf-8")
    gone, _ = _api(state, "POST", "/api/runs/b-later/rerun", {})

    assert (older, unanswered, gone) == (400, 400, 400) and commands == []
    assert "reply to b-later instead" in json.loads(data)["error"]


class SignedIn:
    """boto3 under a profile with a live session."""

    def __init__(self, **kwargs: Any) -> None:
        pass

    def client(self, name: str) -> "SignedIn":
        return self

    def get_caller_identity(self) -> dict[str, str]:
        return {"Account": "111111111111", "Arn": "arn:aws:sts::111111111111:assumed-role/Dev/me"}


class NoSession(SignedIn):
    """boto3 under an SSO profile whose session expired."""

    def get_caller_identity(self) -> dict[str, str]:
        raise UnauthorizedSSOTokenError()


def _never(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("no process may start")


def test_the_profiles_come_from_your_aws_files_and_nothing_else_in_them_leaves(
        state: ui.UiState, aws_files: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """The page lists every profile boto3 can use, so you pick one instead of writing it into workbench.toml; the
    credentials file they come from holds keys, which must never reach the page."""
    monkeypatch.setattr(ui.boto3, "Session", SignedIn)

    status, data = _api(state, "GET", "/api/aws/profile", None)

    found = json.loads(data)
    assert status == 200 and found["profiles"] == ["alpha", "beta", "default"] and found["profile"] == "p"
    assert found["identity"] == {"account": "111111111111", "arn": "arn:aws:sts::111111111111:assumed-role/Dev/me"}
    key_id, secret = aws_files
    assert key_id.encode() not in data and secret.encode() not in data


def test_a_picked_profile_is_the_one_every_run_signs_in_with(state: ui.UiState, aws_files: tuple[str, str],
                                                            commands: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    """The account beside the picker is the one opt-in tools act in, so every run the page starts must sign in with the
    profile it shows, not workbench.toml's."""
    monkeypatch.setattr(ui.boto3, "Session", SignedIn)
    _recorded_run(state, "r1", ANSWERED)

    picked, data = _api(state, "POST", "/api/aws/profile", {"profile": "beta"})
    _api(state, "POST", "/api/asks", ASK)
    _api(state, "POST", "/api/runs/r1/reply", {"text": "And before that?"})
    _api(state, "POST", "/api/runs/r1/rerun", {})

    assert picked == 200 and json.loads(data)["profile"] == "beta"
    assert [command[3:5] for command in commands] == [["--aws-profile=beta", "ask"], ["--aws-profile=beta", "reply"],
                                                      ["--aws-profile=beta", "rerun"]]


def test_a_profile_outside_your_aws_files_is_refused(state: ui.UiState, aws_files: tuple[str, str]) -> None:
    """Only a profile boto3 can find may reach a run command."""
    status, _ = _api(state, "POST", "/api/aws/profile", {"profile": "--help"})

    assert status == 400 and state.profile == "p"


def test_the_profile_cannot_change_while_a_run_is_going(state: ui.UiState, aws_files: tuple[str, str]) -> None:
    """A run keeps the profile it started under, so the page cannot switch it and then show an account the run is not
    using."""
    ui.launch(state, "long", SLOW)

    status, _ = _api(state, "POST", "/api/aws/profile", {"profile": "beta"})

    assert status == 409 and state.profile == "p"


def test_a_profile_with_no_session_gets_the_login_command_but_no_login(state: ui.UiState, aws_files: tuple[str, str],
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Logging in opens a browser, which only you may start."""
    monkeypatch.setattr(ui.boto3, "Session", NoSession)
    monkeypatch.setattr(ui.subprocess, "Popen", _never)
    monkeypatch.setattr(ui.subprocess, "run", _never)

    status, data = _api(state, "GET", "/api/aws/profile", None)

    found = json.loads(data)
    assert status == 200 and found["identity"] is None
    assert "aws sso login --profile p" in found["identity_error"]
