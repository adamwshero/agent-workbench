"""Run a harness with skills from somewhere other than where it loads them itself: an S3 path, a git repository at a
tag, or a folder on this laptop.

S3: the harness reads S3 with its execution role, so each of its skills that the path holds, as <path>/<skill>/ with a
SKILL.md, loads straight from there, with nothing uploaded.

Git and a local folder: the harness cannot read this laptop, and its git skill source reads only a repository's
default branch. So each skill the harness loads whose folder the source holds, with SKILL.md, is uploaded to the
skills bucket under workbench/<session prefix>/<run id>/<name>/, and that s3 copy replaces the harness's source for
the run. The workbench never deletes an upload: a lifecycle rule on the bucket can expire workbench/.

A local folder is read as it is on disk, or at a branch or commit of the git repository holding it; a branch is read
from git's objects, so the checkout and any uncommitted edits in it are never touched. A repository's skills at a tag
are read from git's objects in a bare clone (see git_skills), never from a checkout, so a link in the repository
cannot pull a file from this laptop into an upload; each is the folder named for the skill that holds SKILL.md,
wherever the repository keeps it. Either way each skill's bytes are read once, and those bytes are what the run
uploads.

With every source, skills it does not hold keep their deployed source, the one the harness itself names, and a source
holding none of the harness's skills is refused.
"""

import difflib
import posixpath
import re
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from workbench import checkouts
from workbench.errors import CheckoutError, SkillSourceError

UPLOAD_ROOT = "workbench"
S3_URI = re.compile(r"s3://(?P<bucket>[a-z0-9][a-z0-9.-]{1,61}[a-z0-9])(?:/(?P<path>[A-Za-z0-9._~/-]*))?")
SKILL_FILE = "SKILL.md"
MAX_FILES = 500
MAX_BYTES = 10_000_000
SKIPPED_NAMES = frozenset({"__pycache__"})
SKIPPED_SUFFIXES = frozenset({".pyc"})


class LocalSkill(NamedTuple):
    """A skill to upload: its name, where it was read, and its files' bytes by path inside the skill folder."""

    name: str
    read_from: str
    files: tuple[tuple[str, bytes], ...]
    size: int


class GitSkills(NamedTuple):
    """A run's git repository, by its clone URL, and the tag to read the skills at."""

    url: str
    tag: str


class DeployedSkill(NamedTuple):
    """A skill as the harness itself loads it."""

    name: str
    label: str  # the bucket, repository or folder it loads from, as the page shows it: "S3: acme-skills"
    location: str  # exactly where in there


class S3Skills(NamedTuple):
    """A run's S3 bucket and the path in it that holds skill folders; the path may be empty, for the bucket's root."""

    bucket: str
    path: str


class SkillsChoice(NamedTuple):
    """A run's skills folder, and the commit to read it at; commit is None for the files on disk."""

    folder: Path
    root: Path | None  # the git repository holding the folder
    ref: str | None  # the branch or commit name given for the run
    commit: str | None  # the full sha that ref named when the run started


def skills_choice(folder: Path, ref: str | None) -> SkillsChoice:
    """Check a run's skills folder, and resolve the branch or commit to read it at, once, for the whole run."""
    if not folder.is_dir():
        raise SkillSourceError(f"skills folder {folder} is not a directory")
    root = checkouts.repo_root(folder)
    if ref is None:
        return SkillsChoice(folder=folder, root=root, ref=None, commit=None)
    if root is None:
        raise SkillSourceError(f"skills folder {folder} is not in a git repository, so it has no branch {ref}")
    return SkillsChoice(folder=folder, root=root, ref=ref, commit=checkouts.resolve(root, ref))


def describe_choice(choice: SkillsChoice) -> str | None:
    """What the run read its skills from: the repository at the commit, its working copy, or None outside git."""
    if choice.commit is not None and choice.root is not None:
        return f"{choice.root} at {choice.ref} ({choice.commit[:12]})"
    return checkouts.describe(choice.root) if choice.root is not None else None


def skill_name(source: dict[str, Any]) -> str:
    """A skill's name: the last segment of its git path, s3 URI or filesystem path."""
    location = (source.get("git") or {}).get("path") or (source.get("s3") or {}).get("uri") or source.get("path")
    if not isinstance(location, str) or not location.strip("/"):
        raise SkillSourceError(f"cannot tell the name of skill source {source}")
    return _last_segment(location)


def deployed_source(source: dict[str, Any]) -> DeployedSkill:
    """A deployed skill's name and where the harness loads it from, for the page and the run's skills list.

    Unlike skill_name, it names every kind of source a harness accepts, so listing a harness's skills never
    stops a run that would otherwise go. A git source names no branch, so the harness reads the
    repository's default branch.
    """
    git = source.get("git")
    if git:
        repo = _last_segment(git["url"]).removesuffix(".git")
        path = (git.get("path") or "").strip("/")
        return DeployedSkill(name=_last_segment(path) if path else repo, label=f"Git: {repo}",
                             location=f"{repo} default branch: {path}" if path else f"{repo} default branch")
    s3 = source.get("s3")
    if s3:
        bucket = s3["uri"].removeprefix("s3://").split("/", 1)[0]
        return DeployedSkill(name=_last_segment(s3["uri"]), label=f"S3: {bucket}", location=s3["uri"])
    if source.get("path"):
        folder = posixpath.dirname(source["path"].rstrip("/")) or source["path"]
        return DeployedSkill(name=_last_segment(source["path"]), label=f"Harness folder: {folder}", location=source["path"])
    if source.get("awsSkills") is not None:
        paths = source["awsSkills"].get("paths") or []
        return DeployedSkill(name="awsSkills", label="AWS skills",
                             location=f"AWS skills: {', '.join(paths)}" if paths else "AWS skills")
    raise SkillSourceError(f"skill source {source} names no git, s3, path or awsSkills location")


def listed_skills(entry: dict[str, Any], local: list[LocalSkill], uris: dict[str, str],
                  changes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Each skill the harness loads and where this run loads it from: the uploaded copy of a local folder, with
    its changes against the deployed version, or its deployed source."""
    sizes = {skill.name: skill for skill in local}
    listed = []
    for skill in map(deployed_source, entry.get("skills") or []):
        name = skill.name
        if name in uris:
            listed.append({"name": name, "source": "local", "uri": uris[name], "files": len(sizes[name].files),
                           "bytes": sizes[name].size, "changes": changes[name]})
        else:
            listed.append({"source": "deployed", **skill._asdict()})
    return listed


def changes_vs_deployed(entry: dict[str, Any], local: list[LocalSkill], choice: SkillsChoice) -> dict[str, dict[str, Any]]:
    """For each uploaded skill, how its bytes differ from the deployed version, so the run records what it tested.

    The deployed version is the skill's git path in the harness, on origin's default branch, as this clone last
    fetched it; the workbench never fetches, and the base commit is recorded so a stale clone shows. When there
    is no such base (outside git, another repository, no origin/HEAD) the reason is recorded instead, and the
    run goes on. Only modified text files get a diff; added and removed files are listed by name.
    """
    sources = {skill_name(source): source for source in entry.get("skills") or []}
    no_base = _no_base_reason(choice)
    base = None if no_base or choice.root is None else checkouts.origin_default_branch(choice.root)
    if not no_base and base is None:
        no_base = f"{choice.root} has no origin/HEAD; run git -C {choice.root} remote set-head origin --auto"
    base_commit = None
    if base is not None and choice.root is not None:
        try:
            base_commit = checkouts.resolve(choice.root, base)
        except CheckoutError as e:  # a dangling origin/HEAD; recorded, since the comparison only explains the run
            no_base = f"{base} does not resolve in {choice.root}: {e}"
    changes = {}
    for skill in local:
        git = sources[skill.name].get("git") or {}
        if no_base or base is None or base_commit is None or choice.root is None:
            changes[skill.name] = {"base": None, "reason": no_base}
        elif not git.get("path") or _repository(git["url"]) != _repository(checkouts.origin_url(choice.root) or ""):
            changes[skill.name] = {"base": None, "reason": f"{choice.root} is not the repository the deployed "
                                                          f"{skill.name} is read from ({git.get('url') or 'not git'})"}
        else:
            changes[skill.name] = _changes(skill, base, base_commit, choice.root, git["path"].strip("/"),
                                           choice.ref or "working copy")
    return changes


def local_skills_on_disk(entry: dict[str, Any], folder: Path) -> list[LocalSkill]:
    """The harness's skills that the folder holds on disk, uncommitted edits included. A folder holding none of
    them is refused, since the run would silently use only deployed skills."""
    names = _skill_names(entry)
    if not folder.is_dir():
        raise SkillSourceError(f"skills folder {folder} is not a directory")
    found = [_skill(name, str(folder / name), _read_folder(name, folder / name))
             for name in names if (folder / name / "SKILL.md").is_file()]
    return _required(entry, names, found, str(folder))


def local_skills_at(entry: dict[str, Any], choice: SkillsChoice) -> list[LocalSkill]:
    """The harness's skills that the folder held at the chosen commit, read from git's objects."""
    if choice.root is None or choice.commit is None:
        raise SkillSourceError(f"skills folder {choice.folder} has no commit to read")
    names = _skill_names(entry)
    relative = choice.folder.resolve().relative_to(choice.root.resolve()).as_posix()
    found = []
    for name in names:
        files = checkouts.files_at(choice.root, choice.commit, name if relative == "." else f"{relative}/{name}")
        kept = {path: data for path, data in files.items() if _kept(PurePosixPath(path))}
        if "SKILL.md" in kept:
            found.append(_skill(name, f"{choice.folder / name} at {choice.ref}", kept))
    return _required(entry, names, found, f"{choice.folder} at {choice.ref} ({choice.commit[:12]})")


def upload_prefix(session_prefix: str, run_id: str) -> str:
    return f"{UPLOAD_ROOT}/{session_prefix}/{run_id}"


def upload(skills: list[LocalSkill], s3_client: Any, bucket: str, prefix: str) -> dict[str, str]:
    """Upload each skill folder and return each skill's s3 URI. s3_client is a boto3 S3 client."""
    uris = {}
    for skill in skills:
        for relative, data in skill.files:
            key = f"{prefix}/{skill.name}/{relative}"
            try:
                s3_client.put_object(Bucket=bucket, Key=key, Body=data)
            except (ClientError, BotoCoreError) as e:
                raise SkillSourceError(f"uploading {skill.read_from}/{relative} to s3://{bucket}/{key} failed: {e}") from e
        uris[skill.name] = f"s3://{bucket}/{prefix}/{skill.name}/"
    return uris


def with_uploaded_skills(entry: dict[str, Any], uris: dict[str, str]) -> dict[str, Any]:
    """The entry with each uploaded skill's source replaced by its s3 copy; the rest stay as deployed."""
    skills = [
        {"s3": {"uri": uris[skill_name(source)]}} if skill_name(source) in uris else source
        for source in entry["skills"]
    ]
    return {**entry, "skills": skills}


def s3_path(text: str) -> S3Skills:
    """An S3 path holding skill folders, s3://<bucket>/<path>; the path may be empty, for the bucket's root."""
    match = S3_URI.fullmatch(text.strip())
    if match is None or ".." in (match["path"] or "").split("/"):
        raise SkillSourceError(f"{text!r} is not an S3 path such as s3://my-bucket/skills")
    return S3Skills(bucket=match["bucket"], path=(match["path"] or "").strip("/"))


def repository_skills(entry: dict[str, Any], root: Path, commit: str, where: str) -> list[LocalSkill]:
    """The harness's skills that a repository holds at a commit, read from git's objects. Each is the folder named for
    the skill that holds SKILL.md, wherever it sits. Two such folders for one skill are refused, naming both, as is a
    repository holding none of the harness's skills, and a link or submodule in a skill (see checkouts.files_at).
    Skills the repository does not hold keep their deployed source."""
    names = _skill_names(entry)
    paths = [PurePosixPath(path) for path in checkouts.paths_at(root, commit)]
    found = []
    for name in names:
        folders = sorted({path.parent.as_posix() for path in paths if path.name == SKILL_FILE and path.parent.name == name})
        if len(folders) > 1:
            raise SkillSourceError(f"{where} holds skill {name} in {len(folders)} places: {', '.join(folders)}; load it "
                                   "from one of them with an S3 path or a Local folder")
        if folders:
            try:
                files = checkouts.files_at(root, commit, folders[0])
            except CheckoutError as e:
                raise SkillSourceError(f"skill {name} in {where}: {e}") from e
            kept = {path: data for path, data in files.items() if _kept(PurePosixPath(path))}
            found.append(_skill(name, f"{where}: {folders[0]}", kept))
    return _required(entry, names, found, where)


def s3_skills(entry: dict[str, Any], s3: Any, choice: S3Skills) -> dict[str, str]:
    """The URI of each of the harness's skills that the S3 path holds as <path>/<skill>/ with a SKILL.md. Skills it does
    not hold keep their deployed source, and a path holding none of them is refused. The check uses your AWS session:
    it shows the files exist, not that the harness's execution role may read that bucket."""
    names = _skill_names(entry)
    prefix = f"{choice.path}/" if choice.path else ""
    uris = {}
    for name in names:
        key = f"{prefix}{name}/{SKILL_FILE}"
        try:
            s3.head_object(Bucket=choice.bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                continue
            raise SkillSourceError(f"cannot read s3://{choice.bucket}/{key}: {e}") from e
        except BotoCoreError as e:
            raise SkillSourceError(f"cannot read s3://{choice.bucket}/{key}: {e}") from e
        uris[name] = f"s3://{choice.bucket}/{prefix}{name}/"
    if not uris:
        raise SkillSourceError(f"none of {entry.get('name')}'s skills {names} is a folder with {SKILL_FILE} in "
                               f"s3://{choice.bucket}/{prefix}")
    return uris


def listed_git(entry: dict[str, Any], where: str, local: list[LocalSkill], uris: dict[str, str]) -> list[dict[str, Any]]:
    """Each skill the harness loads and where this run loads it from: the upload of the repository's copy at the tag,
    or its deployed source."""
    sizes = {skill.name: skill for skill in local}
    listed = []
    for skill in map(deployed_source, entry.get("skills") or []):
        name = skill.name
        listed.append({"name": name, "source": "git", "where": where, "uri": uris[name], "files": len(sizes[name].files),
                       "bytes": sizes[name].size} if name in uris else {"source": "deployed", **skill._asdict()})
    return listed


def listed_s3(entry: dict[str, Any], uris: dict[str, str]) -> list[dict[str, Any]]:
    """Each skill the harness loads and where this run loads it from: the S3 path, or its deployed source."""
    return [{"name": skill.name, "source": "s3", "location": uris[skill.name]} if skill.name in uris else
            {"source": "deployed", **skill._asdict()}
            for skill in map(deployed_source, entry.get("skills") or [])]


def _no_base_reason(choice: SkillsChoice) -> str | None:
    if choice.root is None:
        return f"{choice.folder} is not in a git repository"
    if checkouts.origin_url(choice.root) is None:
        return f"{choice.root} has no origin"
    return None


def _changes(skill: LocalSkill, base: str, base_commit: str, root: Path, deployed_path: str, label: str) -> dict[str, Any]:
    try:
        deployed = {path: data for path, data in checkouts.files_at(root, base_commit, deployed_path).items()
                    if _kept(PurePosixPath(path))}
    except CheckoutError as e:  # recorded as the reason; the deployed version only explains the run
        return {"base": None, "reason": str(e)}
    uploaded = dict(skill.files)
    modified = sorted(path for path in uploaded.keys() & deployed.keys() if uploaded[path] != deployed[path])
    return {
        "base": base,
        "base_commit": base_commit,
        "added": sorted(uploaded.keys() - deployed.keys()),
        "modified": modified,
        "removed": sorted(deployed.keys() - uploaded.keys()),
        "diff": "".join(_file_diff(path, deployed[path], uploaded[path], base, label) for path in modified),
    }


def _file_diff(path: str, before: bytes, after: bytes, base: str, label: str) -> str:
    try:
        old, new = before.decode("utf-8"), after.decode("utf-8")
    except UnicodeDecodeError:
        return f"Binary file {path} differs\n"
    lines = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                 fromfile=f"{base}:{path}", tofile=f"{label}:{path}")
    return "".join(line if line.endswith("\n") else line + "\n" for line in lines)


def _repository(url: str) -> str:
    """A git URL as host/path, so the https, ssh and scp-like forms of one repository compare equal."""
    text = url.strip().removesuffix("/").removesuffix(".git")
    if "://" in text:
        parts = urlsplit(text)
        return f"{parts.hostname or ''}/{parts.path.strip('/')}".lower()
    if "@" in text and ":" in text.split("@", 1)[1]:
        host, path = text.split("@", 1)[1].split(":", 1)
        return f"{host}/{path.strip('/')}".lower()
    return text.lower()


def _skill_names(entry: dict[str, Any]) -> list[str]:
    sources = entry.get("skills")
    if not sources:
        raise SkillSourceError(f"{entry.get('name')} loads no skills, so a skills folder would change nothing")
    return [skill_name(source) for source in sources]


def _required(entry: dict[str, Any], names: list[str], found: list[LocalSkill], where: str) -> list[LocalSkill]:
    if not found:
        raise SkillSourceError(f"none of {entry.get('name')}'s skills {names} is a folder with SKILL.md in {where}")
    return found


def _read_folder(name: str, folder: Path) -> dict[str, bytes]:
    """A skill folder's files on disk, checked against the limits before any is read."""
    paths = sorted(path for path in folder.rglob("*") if path.is_file() and _kept(path.relative_to(folder)))
    _check_limits(name, str(folder), len(paths), sum(path.stat().st_size for path in paths))
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in paths}


def _skill(name: str, read_from: str, files: dict[str, bytes]) -> LocalSkill:
    size = sum(len(data) for data in files.values())
    _check_limits(name, read_from, len(files), size)
    return LocalSkill(name=name, read_from=read_from, files=tuple(sorted(files.items())), size=size)


def _check_limits(name: str, where: str, count: int, size: int) -> None:
    if count > MAX_FILES or size > MAX_BYTES:
        raise SkillSourceError(f"skill {name} in {where} holds {count} files and {size} bytes; "
                               f"the limit is {MAX_FILES} files and {MAX_BYTES} bytes")


def _last_segment(location: str) -> str:
    return location.rstrip("/").rsplit("/", 1)[-1]


def _kept(relative: PurePath) -> bool:
    """Hidden files and folders, and Python caches, are not part of a skill."""
    if any(part.startswith(".") or part in SKIPPED_NAMES for part in relative.parts):
        return False
    return relative.suffix not in SKIPPED_SUFFIXES
