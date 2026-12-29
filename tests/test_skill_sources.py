"""Local skills reach the harness only through the bucket, so the run must upload exactly the harness's skills and
point it at those copies, leaving every other skill as deployed."""

import os
from pathlib import Path
from typing import Any

import pytest

from botocore.exceptions import ClientError

from conftest import SKILL, git
from workbench.errors import SkillSourceError, WorkbenchError
from workbench.events import render
from workbench.git_skills import clone_tag, git_tags
from workbench.skill_sources import (S3Skills, changes_vs_deployed, describe_choice, listed_git, listed_s3, listed_skills,
                                     local_skills_at, local_skills_on_disk, repository_skills, s3_path, s3_skills, skill_name,
                                     skills_choice, upload, upload_prefix, with_uploaded_skills)

SKILLS_REPO = "https://gitlab.com/acme/platform/agent-skills.git"


def _git_skill(name: str) -> dict[str, Any]:
    return {"git": {"url": SKILLS_REPO, "path": f"plugins/skills/{name}", "auth": {"credentialArn": "arn:x", "username": "u"}}}


ENTRY: dict[str, Any] = {"name": "assistant", "skills": [_git_skill("release-notes"), _git_skill("code-style")]}


def _skill_folder(root: Path, name: str, files: dict[str, str]) -> None:
    for relative, text in {"SKILL.md": f"---\nname: {name}\n---\n", **files}.items():
        path = root / name / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class RecordingS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:
        self.objects[f"{Bucket}/{Key}"] = Body


def test_skill_name_is_the_last_path_segment() -> None:
    assert skill_name(_git_skill("release-notes")) == "release-notes"
    assert skill_name({"s3": {"uri": "s3://b/workbench/x/code-style/"}}) == "code-style"


def test_only_the_harness_skills_in_the_folder_are_taken(tmp_path: Path) -> None:
    """A folder of many skills must not change which skills the harness loads."""
    _skill_folder(tmp_path, "release-notes", {"references/format.md": "format"})
    _skill_folder(tmp_path, "unrelated", {})

    found = local_skills_on_disk(ENTRY, tmp_path)

    assert [skill.name for skill in found] == ["release-notes"]
    assert [relative for relative, _ in found[0].files] == ["SKILL.md", "references/format.md"]


def test_a_folder_with_none_of_the_harness_skills_is_refused(tmp_path: Path) -> None:
    """Otherwise the run would silently use only deployed skills while the developer thinks theirs is loaded."""
    _skill_folder(tmp_path, "unrelated", {})

    with pytest.raises(SkillSourceError, match="none of assistant's skills"):
        local_skills_on_disk(ENTRY, tmp_path)


def test_a_harness_without_skills_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SkillSourceError, match="loads no skills"):
        local_skills_on_disk({"name": "bare"}, tmp_path)


def test_hidden_files_and_caches_are_not_uploaded(tmp_path: Path) -> None:
    _skill_folder(tmp_path, "release-notes", {".DS_Store": "x", "scripts/__pycache__/a.pyc": "x", "scripts/old.pyc": "x",
                                             "scripts/run.py": "x"})

    found = local_skills_on_disk(ENTRY, tmp_path)

    assert [relative for relative, _ in found[0].files] == ["SKILL.md", "scripts/run.py"]


def test_upload_keys_mirror_the_folder_under_the_run_prefix(tmp_path: Path) -> None:
    """The harness reads the skill from this URI, and a lifecycle rule can expire everything under workbench/."""
    _skill_folder(tmp_path, "release-notes", {"references/format.md": "format"})
    s3 = RecordingS3()
    prefix = upload_prefix("dev-test", "run-1")

    uris = upload(local_skills_on_disk(ENTRY, tmp_path), s3, "acme-bucket", prefix)

    assert prefix == "workbench/dev-test/run-1"
    assert uris == {"release-notes": "s3://acme-bucket/workbench/dev-test/run-1/release-notes/"}
    assert sorted(s3.objects) == ["acme-bucket/workbench/dev-test/run-1/release-notes/SKILL.md",
                                  "acme-bucket/workbench/dev-test/run-1/release-notes/references/format.md"]


def test_uploaded_skills_replace_only_their_own_source() -> None:
    entry = with_uploaded_skills(ENTRY, {"release-notes": "s3://acme-bucket/workbench/dev-test/run-1/release-notes/"})

    assert entry["skills"][0] == {"s3": {"uri": "s3://acme-bucket/workbench/dev-test/run-1/release-notes/"}}
    assert entry["skills"][1] == _git_skill("code-style")
    assert ENTRY["skills"][0] == _git_skill("release-notes")


def test_the_run_output_says_where_each_skill_came_from(tmp_path: Path) -> None:
    _skill_folder(tmp_path, "release-notes", {"references/format.md": "format"})
    local = local_skills_on_disk(ENTRY, tmp_path)
    changes = {"release-notes": {"base": "origin/main", "base_commit": "a" * 40, "added": ["notes.md"],
                                "modified": ["references/format.md"], "removed": [], "diff": "..."}}
    skills = listed_skills(ENTRY, local, {"release-notes": "s3://b/workbench/p/r/release-notes/"}, changes)

    text = render({"t": 0.0, "kind": "skill_sources", "named_by": None, "skills_dir": "/plugins/skills",
                   "checkout": "/plugins at feat/x (v2.1.2-3-gabc)", "skills": skills})

    assert "from /plugins/skills (/plugins at feat/x (v2.1.2-3-gabc))" in text
    assert f"release-notes: local, 2 files, {local[0].size} bytes, s3://b/workbench/p/r/release-notes/" in text
    assert "vs origin/main aaaaaaaaaaaa: 1 modified, 1 added, 0 removed" in text
    assert "modified references/format.md" in text and "added notes.md" in text
    assert "code-style: deployed, agent-skills default branch: plugins/skills/code-style" in text


def test_a_run_without_a_folder_says_its_skills_are_the_deployed_ones() -> None:
    """Otherwise a developer cannot tell a run on the deployed skills from a run on their edits."""
    text = render({"t": 0.0, "kind": "skill_sources", "named_by": None, "skills_dir": None, "checkout": None,
                   "skills": listed_skills(ENTRY, [], {}, {})})

    assert "skills for this run: as deployed" in text
    assert "release-notes: deployed, agent-skills default branch: plugins/skills/release-notes" in text
    assert "code-style: deployed" in text


def test_every_kind_of_source_a_harness_accepts_is_listed_by_name() -> None:
    """Every run lists its skills, so a source a local folder cannot replace must still be listed, not stop the run. The
    page shows the label: a developer testing a change has to see which bucket or repository it is tested against."""
    entry = {"name": "other", "skills": [
        {"s3": {"uri": "s3://config/skills/deploy/"}},
        {"path": "/opt/skills/lint"},
        {"awsSkills": {"paths": ["aws/bedrock"]}},
        {"git": {"url": "https://gitlab.com/g/one-skill.git"}},
    ]}

    assert [(skill["name"], skill["label"], skill["location"]) for skill in listed_skills(entry, [], {}, {})] == [
        ("deploy", "S3: config", "s3://config/skills/deploy/"),
        ("lint", "Harness folder: /opt/skills", "/opt/skills/lint"),
        ("awsSkills", "AWS skills", "AWS skills: aws/bedrock"),
        ("one-skill", "Git: one-skill", "one-skill default branch"),
    ]


def test_a_harness_without_skills_lists_none() -> None:
    assert listed_skills({"name": "bare"}, [], {}, {}) == []
    assert "the harness loads no skills" in render({"t": 0.0, "kind": "skill_sources", "named_by": None, "skills_dir": None, "checkout": None, "skills": []})


def test_a_branch_is_read_from_its_commit_and_the_checkout_is_untouched(plugins: Path) -> None:
    """Picking a branch must test that branch, and must never disturb uncommitted work in the checkout."""
    git(plugins, "switch", "-q", "-c", "feat/format")
    (plugins / "skills/release-notes/references/format.md").write_text("format v2\n", encoding="utf-8")
    git(plugins, "commit", "-q", "-am", "format v2")
    git(plugins, "switch", "-q", "main")
    (plugins / "skills/release-notes/references/format.md").write_text("work in progress\n", encoding="utf-8")

    choice = skills_choice(plugins / "skills", "feat/format")
    found = local_skills_at(ENTRY, choice)

    assert dict(found[0].files)["references/format.md"] == b"format v2\n"
    assert dict(local_skills_on_disk(ENTRY, plugins / "skills")[0].files)["references/format.md"] == b"work in progress\n"
    assert git(plugins, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(plugins, "status", "--porcelain") == "M skills/release-notes/references/format.md"
    assert describe_choice(choice) == f"{plugins} at feat/format ({choice.commit[:12]})"


def test_a_ref_that_git_would_read_as_an_option_is_refused(plugins: Path) -> None:
    with pytest.raises(WorkbenchError, match="not a branch or commit name"):
        skills_choice(plugins / "skills", "--output=/tmp/x")
    with pytest.raises(WorkbenchError, match="not a branch or commit"):
        skills_choice(plugins / "skills", "no-such-branch")


def test_a_symlink_in_a_branch_skill_is_refused(plugins: Path) -> None:
    """On disk the link would be followed; from git the harness would get the link's target text instead."""
    git(plugins, "switch", "-q", "-c", "feat/link")
    (plugins / "skills/release-notes/linked.md").symlink_to("references/format.md")
    git(plugins, "add", "-A")
    git(plugins, "commit", "-q", "-m", "link")

    with pytest.raises(WorkbenchError, match="is a symlink"):
        local_skills_at(ENTRY, skills_choice(plugins / "skills", "feat/link"))


def test_a_branch_needs_the_folder_to_be_in_git(tmp_path: Path) -> None:
    _skill_folder(tmp_path, "release-notes", {})

    with pytest.raises(SkillSourceError, match="not in a git repository"):
        skills_choice(tmp_path, "main")


def _deployed_entry(plugins: Path, *names: str) -> dict[str, Any]:
    """An entry whose skills are deployed from the clone's origin, as the harness names them."""
    url = git(plugins, "config", "--get", "remote.origin.url")
    return {"name": "assistant", "skills": [{"git": {"url": url, "path": f"skills/{name}"}} for name in names]}


def test_changes_count_uncommitted_edits_against_origins_default_branch(plugins: Path) -> None:
    """The run must record exactly what it tested, which on a working copy includes edits not yet committed."""
    (plugins / "skills/release-notes/references/format.md").write_text("format edited\n", encoding="utf-8")
    (plugins / "skills/release-notes/notes.md").write_text("new\n", encoding="utf-8")
    entry = _deployed_entry(plugins, "release-notes")
    choice = skills_choice(plugins / "skills", None)

    changes = changes_vs_deployed(entry, local_skills_on_disk(entry, plugins / "skills"), choice)["release-notes"]

    assert (changes["base"], changes["base_commit"]) == ("origin/main", git(plugins, "rev-parse", "origin/main"))
    assert (changes["added"], changes["modified"], changes["removed"]) == (["notes.md"], ["references/format.md"], [])
    assert "-format v1" in changes["diff"] and "+format edited" in changes["diff"]
    assert "working copy:references/format.md" in changes["diff"]


def test_a_branch_is_compared_as_committed(plugins: Path) -> None:
    git(plugins, "switch", "-q", "-c", "feat/format")
    (plugins / "skills/release-notes/references/format.md").unlink()
    (plugins / "skills/release-notes/SKILL.md").write_bytes(b"\xff\xfe not text")
    git(plugins, "commit", "-q", "-am", "binary and removed")
    git(plugins, "switch", "-q", "main")
    entry = _deployed_entry(plugins, "release-notes")
    choice = skills_choice(plugins / "skills", "feat/format")

    changes = changes_vs_deployed(entry, local_skills_at(entry, choice), choice)["release-notes"]

    assert (changes["modified"], changes["removed"]) == (["SKILL.md"], ["references/format.md"])
    assert changes["diff"] == "Binary file SKILL.md differs\n"


def test_a_new_skill_is_listed_by_file_not_dumped_as_a_diff(plugins: Path) -> None:
    folder = plugins / "skills/runbook"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: runbook\n---\n" + "step\n" * 200, encoding="utf-8")
    entry = _deployed_entry(plugins, "runbook")

    changes = changes_vs_deployed(entry, local_skills_on_disk(entry, plugins / "skills"),
                                   skills_choice(plugins / "skills", None))["runbook"]

    assert (changes["added"], changes["modified"], changes["diff"]) == (["SKILL.md"], [], "")


def test_without_a_deployed_base_the_reason_is_recorded_and_the_run_goes_on(plugins: Path, tmp_path: Path) -> None:
    """The comparison only explains the run, so a missing base must never stop it."""
    entry = _deployed_entry(plugins, "release-notes")
    local = local_skills_on_disk(entry, plugins / "skills")
    choice = skills_choice(plugins / "skills", None)

    other = changes_vs_deployed(ENTRY, local_skills_on_disk(ENTRY, plugins / "skills"), choice)["release-notes"]
    git(plugins, "remote", "set-head", "origin", "--delete")
    no_head = changes_vs_deployed(entry, local, choice)["release-notes"]
    _skill_folder(tmp_path / "loose", "release-notes", {})
    loose = changes_vs_deployed(entry, local_skills_on_disk(entry, tmp_path / "loose"),
                                 skills_choice(tmp_path / "loose", None))["release-notes"]

    assert other["base"] is None and "is not the repository the deployed release-notes is read from" in other["reason"]
    assert no_head["base"] is None and "remote set-head origin --auto" in no_head["reason"]
    assert loose["base"] is None and "not in a git repository" in loose["reason"]


def test_a_dangling_origin_head_is_recorded_not_raised(plugins: Path) -> None:
    entry = _deployed_entry(plugins, "release-notes")
    git(plugins, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/gone")

    changes = changes_vs_deployed(entry, local_skills_on_disk(entry, plugins / "skills"),
                                   skills_choice(plugins / "skills", None))["release-notes"]

    assert changes["base"] is None and "origin/gone does not resolve" in changes["reason"]


def _tag(plugins: Path, tag: str, files: dict[str, str], annotated: bool) -> Path:
    """Commit files in the clone, tag the commit and push it, as a release of the skills repository would be."""
    for relative, text in files.items():
        path = plugins / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(plugins, "add", "-A")
    git(plugins, "commit", "-q", "--allow-empty", "-m", tag)
    git(plugins, "tag", *(["-a", "-m", tag] if annotated else []), tag)
    git(plugins, "push", "-q", "origin", "main", tag)
    return plugins.parent / "origin.git"


def test_a_repositorys_skills_are_read_at_a_tag_wherever_it_keeps_them(plugins: Path, tmp_path: Path) -> None:
    """Skills not in the repository keep their deployed source, as with a local folder; nothing is checked out."""
    origin = _tag(plugins, "v1.0.0", {"skills/release-notes/references/format.md": "format v2\n"}, annotated=False)

    commit = clone_tag(str(origin), "v1.0.0", tmp_path / "bare.git")
    skills = repository_skills(ENTRY, tmp_path / "bare.git", commit, "plugins at v1.0.0")

    assert [(skill.name, [name for name, _ in skill.files]) for skill in skills] == [("release-notes", ["SKILL.md", "references/format.md"])]
    assert dict(skills[0].files)["references/format.md"] == b"format v2\n"
    assert not (tmp_path / "bare.git" / "skills").exists()
    listed = listed_git(ENTRY, "plugins at v1.0.0", skills, {"release-notes": "s3://b/workbench/x/release-notes/"})
    assert [(skill["source"], skill.get("label")) for skill in listed] == [("git", None), ("deployed", "Git: agent-skills")]


def test_an_annotated_tag_is_resolved_to_its_commit(plugins: Path, tmp_path: Path) -> None:
    """ls-remote names an annotated tag's own object; the run must record the commit it actually read."""
    origin = _tag(plugins, "v2.0.0", {"skills/release-notes/notes.md": "x"}, annotated=True)

    commit = clone_tag(str(origin), "v2.0.0", tmp_path / "bare.git")

    assert commit == git(plugins, "rev-parse", "v2.0.0^{commit}")
    assert commit != git(plugins, "rev-parse", "v2.0.0")


def test_tags_are_listed_newest_version_first(plugins: Path) -> None:
    """As text, v2.10.0 would sort below v2.9.0 and the newest release would sit in the middle of the list."""
    _tag(plugins, "v2.9.0", {"a.md": "1"}, annotated=False)
    origin = _tag(plugins, "v2.10.0", {"a.md": "2"}, annotated=True)

    assert [tag.name for tag in git_tags(str(origin))] == ["v2.10.0", "v2.9.0"]


def test_two_folders_for_one_skill_are_refused_naming_both(plugins: Path, tmp_path: Path) -> None:
    """Taking either would test a skill the developer did not mean, without saying which."""
    origin = _tag(plugins, "v1.1.0", {"extra/skills/release-notes/SKILL.md": SKILL}, annotated=False)
    commit = clone_tag(str(origin), "v1.1.0", tmp_path / "bare.git")

    with pytest.raises(SkillSourceError, match="release-notes in 2 places: extra/skills/release-notes, skills/release-notes"):
        repository_skills(ENTRY, tmp_path / "bare.git", commit, "plugins at v1.1.0")


def test_a_link_in_a_skill_is_refused_not_followed(plugins: Path, tmp_path: Path) -> None:
    """Anyone who can push to the repository shapes it; a link must never pull this laptop's files into an upload."""
    os.symlink("/etc/hosts", plugins / "skills" / "release-notes" / "hosts")
    origin = _tag(plugins, "v1.2.0", {}, annotated=False)
    commit = clone_tag(str(origin), "v1.2.0", tmp_path / "bare.git")

    with pytest.raises(SkillSourceError, match="symlink"):
        repository_skills(ENTRY, tmp_path / "bare.git", commit, "plugins at v1.2.0")


def test_a_repository_holding_none_of_the_harness_skills_is_refused(plugins: Path, tmp_path: Path) -> None:
    """Otherwise the run would test only the deployed skills while the page named the repository."""
    entry = {"name": "other", "skills": [_git_skill("absent")]}
    origin = _tag(plugins, "v1.3.0", {}, annotated=False)
    commit = clone_tag(str(origin), "v1.3.0", tmp_path / "bare.git")

    with pytest.raises(SkillSourceError, match="none of other's skills"):
        repository_skills(entry, tmp_path / "bare.git", commit, "plugins at v1.3.0")


class SkillsBucket:
    """S3 answering for the objects it holds, as head_object does, or refusing a bucket you may not read."""

    def __init__(self, keys: set[str], refused: bool) -> None:
        self.keys = keys
        self.refused = refused

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if self.refused:
            raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadObject")
        if f"{Bucket}/{Key}" not in self.keys:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {}


def test_an_s3_path_loads_the_skills_it_holds_and_leaves_the_rest_deployed() -> None:
    bucket = SkillsBucket({"acme-test/tags/v2.3.0/skills/release-notes/SKILL.md"}, refused=False)

    uris = s3_skills(ENTRY, bucket, S3Skills(bucket="acme-test", path="tags/v2.3.0/skills"))

    assert uris == {"release-notes": "s3://acme-test/tags/v2.3.0/skills/release-notes/"}
    assert [(skill["source"], skill.get("label")) for skill in listed_s3(ENTRY, uris)] == [("s3", None), ("deployed", "Git: agent-skills")]
    assert with_uploaded_skills(ENTRY, uris)["skills"][0]["s3"] == {"uri": "s3://acme-test/tags/v2.3.0/skills/release-notes/"}


def test_an_s3_path_holding_none_or_unreadable_is_refused() -> None:
    """A path that holds none would run the deployed skills unseen; a refusal to read must not look like 'none'."""
    with pytest.raises(SkillSourceError, match="none of assistant's skills"):
        s3_skills(ENTRY, SkillsBucket(set(), refused=False), S3Skills(bucket="acme-test", path="skills"))
    with pytest.raises(SkillSourceError, match="cannot read s3://acme-test/skills/release-notes/SKILL.md"):
        s3_skills(ENTRY, SkillsBucket(set(), refused=True), S3Skills(bucket="acme-test", path="skills"))


@pytest.mark.parametrize("text, parsed", [("s3://acme-test/tags/v2.3.0/skills/", S3Skills(bucket="acme-test", path="tags/v2.3.0/skills")),
                                          ("s3://acme-test", S3Skills(bucket="acme-test", path=""))])
def test_an_s3_path_is_parsed_into_its_bucket_and_path(text: str, parsed: S3Skills) -> None:
    assert s3_path(text) == parsed


@pytest.mark.parametrize("text", ["acme-test/skills", "s3://Acme_Test/skills", "s3://acme-test/../other", "s3://acme-test/skills?x=1"])
def test_an_s3_path_that_is_not_one_is_refused(text: str) -> None:
    with pytest.raises(SkillSourceError, match="is not an S3 path"):
        s3_path(text)


def test_the_terminal_names_where_each_skill_came_from() -> None:
    git_text = render({"t": 0, "kind": "skill_sources", "named_by": None, "skills_dir": None, "ref": "v2.3.0", "git": "git@gitlab.com:g/p.git",
                       "checkout": "git@gitlab.com:g/p.git at v2.3.0 (0a1b2c3d4e5f)",
                       "skills": [{"name": "release-notes", "source": "git", "where": "git@gitlab.com:g/p.git at v2.3.0",
                                   "uri": "s3://b/workbench/x/release-notes/", "files": 2, "bytes": 30}]})
    s3_text = render({"t": 0, "kind": "skill_sources", "named_by": None, "skills_dir": None, "ref": None, "s3": "s3://b/skills", "checkout": "s3://b/skills",
                      "skills": [{"name": "release-notes", "source": "s3", "location": "s3://b/skills/release-notes/"}]})

    assert git_text == ("=== skills for this run, from git@gitlab.com:g/p.git at v2.3.0 (0a1b2c3d4e5f) ===\n"
                        "release-notes: git@gitlab.com:g/p.git at v2.3.0, 2 files, 30 bytes, s3://b/workbench/x/release-notes/\n")
    assert s3_text == "=== skills for this run, from s3://b/skills ===\nrelease-notes: s3, s3://b/skills/release-notes/\n"
