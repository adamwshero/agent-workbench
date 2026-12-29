"""workbench: message Amazon Bedrock AgentCore harnesses from your laptop, with skills you are still editing."""

import argparse
import getpass
import json
import sys
from pathlib import Path

from workbench import runs
from workbench.commands import RunOptions, SkillSource, ask_again, ask_caller, ask_harness, reply_job, run_caller
from workbench.harness_direct import label, run_subject
from workbench.errors import SkillSourceError, WorkbenchError
from workbench.onboarding import (aws_profiles, doctor, init_settings, login, profile_json, profile_status, render_checks,
                                  render_profile)
from workbench.settings import load_settings
from workbench.git_skills import check_tag, check_url
from workbench.skill_sources import GitSkills, s3_path, skills_choice
from workbench.ui import serve

SETTINGS_FILE = Path("workbench.toml")
EXAMPLE_SETTINGS = Path("workbench.example.toml")
RUNS_DIR = Path("runs")
SOURCES_FILE = Path("skill-sources.json")
AWS_PROFILE_HELP = ("a profile from your AWS config or credentials file to use instead of aws_profile in workbench.toml, "
                    "for this command only; the UI passes the profile picked in the page")
OPT_IN_HELP = "run this tool for real in this run only, on top of opt_in_tools in workbench.toml; repeatable"
RUN_ID_HELP = "id for the new run's directory under runs/ (the UI sets it); a new id is made when absent"
SKILLS_DIR_HELP = ("folder holding skill folders (each with SKILL.md); the harness's skills found there are uploaded "
                   "and loaded from the skills bucket for this run, e.g. your skills repository's checkout")
SKILLS_REF_HELP = ("branch or commit to read --skills-dir at, from git's objects, so your checkout is untouched; "
                   "without it the folder's files on disk are used, uncommitted edits included")
SKILLS_GIT_HELP = ("a git repository's ssh or https clone URL, on any host your git reaches: the harness's skills it "
                   "holds at --skills-tag are uploaded and loaded instead of as deployed")
SKILLS_TAG_HELP = "the tag of --skills-git to read the skills at, e.g. v2.3.0"
SKILLS_S3_HELP = ("an S3 path, s3://<bucket>/<path>, holding skill folders: the harness's skills there load from it "
                  "directly instead of as deployed, if the harness's role can read the bucket")


def main() -> int:
    """Parse the command line and run one command. Returns the process exit code."""
    parser = argparse.ArgumentParser(prog="workbench", description=__doc__)
    parser.add_argument("--aws-profile", help=AWS_PROFILE_HELP)
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("init", help="write workbench.toml from the example, filling in your name and AWS profile")
    commands.add_parser("doctor", help="check every prerequisite a run needs, and name the fix for each one missing")
    commands.add_parser("login", help="log in to AWS SSO for aws_profile, unless its session is still good")
    whoami = commands.add_parser("whoami", help="print the AWS profile in force and who it signs in as, or the command "
                                                "that starts a session; exits 1 with no session, and never logs in")
    whoami.add_argument("--json", action="store_true",
                        help="print the answer the page gets, with every profile in your AWS config and credentials files")

    run_flags = argparse.ArgumentParser(add_help=False)
    run_flags.add_argument("--opt-in-tool", action="append", default=[], metavar="TOOL", help=OPT_IN_HELP)
    run_flags.add_argument("--run-id", help=RUN_ID_HELP)
    run_flags.add_argument("--skills-dir", type=Path, help=SKILLS_DIR_HELP)
    run_flags.add_argument("--skills-ref", help=SKILLS_REF_HELP)
    run_flags.add_argument("--skills-git", metavar="URL", help=SKILLS_GIT_HELP)
    run_flags.add_argument("--skills-tag", metavar="TAG", help=SKILLS_TAG_HELP)
    run_flags.add_argument("--skills-s3", metavar="S3_PATH", help=SKILLS_S3_HELP)

    ask = commands.add_parser("ask", parents=[run_flags], help="message an AgentCore harness, with its own model, prompt and "
                                                               "skills; only the skills tool and your opt-ins are allowed")
    ask.add_argument("harness", help="the harness's name, id or ARN, e.g. my_harness")
    ask.add_argument("--text", required=True, help="the message")

    run = commands.add_parser("run", parents=[run_flags], help="run a caller, read from where the [callers] table of "
                                                               "workbench.toml says yours are defined; of the tools it "
                                                               "names, only those in may_call run for real")
    run.add_argument("caller", help="the caller's name, as it is defined")
    sent = run.add_mutually_exclusive_group(required=True)
    sent.add_argument("--job", help="the saved input that fills the caller's prompt: <jobs_dir>/<caller>/<job>.json without .json")
    sent.add_argument("--text", help="the whole message, sent as it is, for a caller whose message your own code builds")

    reply = commands.add_parser("reply", parents=[run_flags], help="continue a run with a follow-up message, in its harness session")
    reply.add_argument("parent", metavar="RUN_ID", help="the run to reply to: a directory name under runs/")
    reply.add_argument("--text", required=True, help="the follow-up message")

    again = commands.add_parser("rerun", parents=[run_flags], help="run a first turn again, in a new session, with these skills and "
                                                                   "opt-ins; a caller is read again")
    again.add_argument("original", metavar="RUN_ID", help="the run to repeat: a directory name under runs/")

    ui = commands.add_parser("ui", help="open the workbench in your browser, served from this laptop only")
    ui.add_argument("--port", type=int, required=True, help="local port to serve on, e.g. 8765")

    args = parser.parse_args()
    if args.aws_profile is not None and args.command in ("init", "doctor"):
        parser.error(f"--aws-profile does not apply to {args.command}, which uses aws_profile in {SETTINGS_FILE}")
    try:
        if args.command == "init":
            print("\n".join(init_settings(EXAMPLE_SETTINGS, SETTINGS_FILE, getpass.getuser(), aws_profiles())))
            return 0
        if args.command == "doctor":
            checks = doctor(SETTINGS_FILE)
            print(render_checks(checks), end="")
            return 1 if any(check.status == "fail" for check in checks) else 0
        settings = load_settings(SETTINGS_FILE)
        if args.aws_profile is not None:
            settings = settings._replace(aws_profile=args.aws_profile)
        if args.command == "login":
            print(f"logged in as {login(settings)}")
        elif args.command == "whoami":
            status = profile_status(settings)
            if args.json:
                print(json.dumps(profile_json(status), indent=2))
            else:
                print(render_profile(status), end="")
            return 0 if status.identity is not None else 1
        elif args.command == "ask":
            ask_harness(settings, args.harness, args.text, RUNS_DIR, _options(args, label(args.harness), None), sys.stdout)
        elif args.command == "run" and args.job is not None:
            run_caller(settings, args.caller, args.job, RUNS_DIR, _options(args, label(args.caller), None), sys.stdout)
        elif args.command == "run":
            ask_caller(settings, args.caller, args.text, RUNS_DIR, _options(args, label(args.caller), None), sys.stdout)
        elif args.command == "reply":
            subject = run_subject(runs.read_meta(runs.find_run(RUNS_DIR, args.parent)))
            reply_job(settings, RUNS_DIR, args.text, _options(args, subject, args.parent), sys.stdout)
        elif args.command == "rerun":
            subject = run_subject(runs.read_meta(runs.find_run(RUNS_DIR, args.original)))
            ask_again(settings, RUNS_DIR, args.original, _options(args, subject, None), sys.stdout)
        else:
            serve(SETTINGS_FILE, settings.aws_profile, RUNS_DIR, SOURCES_FILE, args.port)
    except WorkbenchError as e:
        print(f"workbench: {e}", file=sys.stderr)
        return 1
    return 0


def _options(args: argparse.Namespace, subject: str, parent: str | None) -> RunOptions:
    """A run command's flags. Without --run-id, the new run's id names its subject."""
    return RunOptions(run_id=args.run_id or runs.new_run_id(subject), parent=parent, opt_in_flag=tuple(args.opt_in_tool),
                      skills=_skills(args), rerun_of=None)


def _skills(args: argparse.Namespace) -> SkillSource | None:
    """Where the run's skills load from instead of as deployed: a local folder, at a branch or commit if --skills-ref
    names one; a git repository at a tag; or an S3 path. At most one; None loads them as deployed."""
    given = [flag for flag, value in (("--skills-dir", args.skills_dir), ("--skills-git", args.skills_git),
                                      ("--skills-s3", args.skills_s3)) if value is not None]
    if len(given) > 1:
        raise SkillSourceError(f"{' and '.join(given)} each choose where the skills load from: give one")
    if args.skills_ref is not None and args.skills_dir is None:
        raise SkillSourceError("--skills-ref needs --skills-dir: the folder whose branch or commit to read")
    if (args.skills_tag is not None) != (args.skills_git is not None):
        raise SkillSourceError("--skills-git and --skills-tag go together: a repository's skills load at a tag")
    if args.skills_dir is not None:
        return skills_choice(args.skills_dir.expanduser().resolve(), args.skills_ref)
    if args.skills_git is not None:
        return GitSkills(url=check_url(args.skills_git), tag=check_tag(args.skills_tag))
    if args.skills_s3 is not None:
        return s3_path(args.skills_s3)
    return None

if __name__ == "__main__":
    sys.exit(main())
