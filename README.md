# agent-workbench

Designed to allow humans and agents to test skills used in plugins or agentic workflows before they get release for general use. Choose which caller you want to test, then choose a skill it should use, and send your test messages to get the response. Message any Amazon Bedrock AgentCore harness from your laptop, with your own AWS session, from a local page or the command line. Edit a skill or a prompt, run the harness with it seconds later, and see every tool call, the answer and the token use. Nothing is deployed, and the harness itself is never changed. Support for GCP Agent Platform is planned.

![The page after a run: the job sent, the harness's outcome, time and tokens, the tools and skills it used, and its answer. The sidebar lists recent runs.](docs/images/run.png)

## Contents

- [How it works](#how-it-works)
- [Getting started](#getting-started)
  - [workbench.toml](#workbenchtoml)
- [Use the page](#use-the-page)
- [Use the command line](#use-the-command-line)
- [Callers](#callers)
  - [Connect callers with your coding agent](#connect-callers-with-your-coding-agent)
  - [What a caller holds](#what-a-caller-holds)
  - [Jobs](#jobs)
- [Skills](#skills)
- [Run history](#run-history)
- [Safety](#safety)
- [For agents](#for-agents)
- [Limits](#limits)
- [Roadmap](#roadmap)
- [Tests](#tests)

## How it works

Every InvokeHarness call may replace the harness's own settings, such as its allowed tools, skills, system prompt and model, for that call only. The workbench uses that for everything it changes:

| Part | In a workbench run |
|---|---|
| Harness | The deployed one, in your AWS account. Every event streams to you |
| System prompt and model | The harness's own, unless a [caller](#callers) replaces them for its runs |
| Callers | Read from where your own code defines them, each time a run starts. The workbench keeps no copy |
| Tools | The skills tool, plus the tools you opt in to and the ones of a caller's that you list. The harness's own allowance is never used |
| Skills | As deployed, or for this run only from an S3 path, a Git repository's tag or a folder on your laptop |
| Conversation | Kept by the harness, in its session. A reply sends only your new message |
| History | Saved on your laptop, in `runs/` |

**Which harness a run reaches** takes three choices: the AWS profile decides the account, `aws_region` in `workbench.toml` the region, and the harness you name is looked up there.

- **Several harnesses in one account:** the page lists them all.
- **Several accounts:** give each its own AWS profile, and switch between them in the page or with `--aws-profile`. One account shows at a time.
- **Several regions:** every profile uses the one `aws_region`. To use another region, change it and reload the page.

## Getting started

You need:

- Python 3.12 or later, AWS CLI v2, and `git` for Git skill sources and local branches.
- An AgentCore harness in your AWS account.
- An AWS profile for that account in your AWS files, from `aws configure sso` for example. Credentials in environment variables are refused, because they would override the profile the page shows.

The profile's role needs:

| For | Permissions |
|---|---|
| Listing and reading harnesses | `bedrock-agentcore:ListHarnesses`, `bedrock-agentcore:GetHarness` |
| Messaging one | `bedrock-agentcore:InvokeHarness` and `bedrock-agentcore:InvokeAgentRuntime`, which AWS's [permission reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonbedrockagentcore.html) lists for the InvokeHarness operation |
| Skills from an S3 path | `s3:GetObject` on the path, and `s3:ListBucket` on its bucket, without which a missing skill is reported as unreadable |
| Skills from Git or a local folder | `s3:PutObject` on `workbench/*` in your skills bucket |

The harness reads its skills with its own execution role, so that role must be able to read whichever bucket they load from.

Then, from this repo:

```bash
make setup   # creates .venv, writes workbench.toml if it is missing, then runs make doctor
make ui      # logs in to AWS SSO if your session expired, then opens the workbench
```

`make setup` writes `workbench.toml` from `workbench.example.toml`:

- `session_prefix` becomes `dev-<your user name>`.
- `aws_profile` stays `default` if you have that profile, or becomes your only profile. With several others to choose from, it names them and leaves the choice to you.

It never overwrites an existing `workbench.toml`. It uses `python3.12`; name another version with `make setup PYTHON=python3.14`.

`make doctor` checks everything a run needs, in order, and names the fix for each failure: Python and the AWS CLI, that `workbench.toml` loads, your AWS session, that your role can list the harnesses in your region, with a `[callers]` table that your callers can be read and, with a `[skills]` table, whether local skills can be compared with the deployed ones. Only a run checks invoking the harness and uploading to the skills bucket.

`make ui` serves the workbench on localhost, at `http://127.0.0.1:8765`. It prints the full URL, with a session token, and opens it in your browser. The page needs that token, which changes each time the server starts, so use the URL it prints. Ctrl-C stops the server and any run that is going. `make ui PORT=8790` uses another port.

Commands run outside `make` must run from the repo root, where the workbench reads `./workbench.toml`.

### workbench.toml

| Key | Holds |
|---|---|
| `aws_profile` | The AWS profile runs start with. The page lists your others |
| `aws_region` | The region your harnesses are in |
| `session_prefix` | Put in front of every harness session id, so your runs stand apart in the harness logs: up to 24 letters, digits, `-` and `_` |
| `opt_in_tools` | Tools besides the skills tool that every run may call for real; `[]` for none |
| `[tool_switches]` | Optional: tools the page can switch on for a run, one per line as `"<name of the switch>" = "<tool>"`. A tool in `opt_in_tools` is always on, so it cannot be here too |
| `[callers]` `dir` or `command` | Where your [callers](#callers) are defined: a folder, or a program that prints them. The table is optional: without it, you message harnesses directly. With it, this and the next two are required |
| `[callers]` `jobs_dir` | The folder of your saved inputs for them. It need not exist yet |
| `[callers]` `may_call` | The tools their runs may call for real, when the caller has them too; `[]` for none |
| `[skills]` `bucket` | The bucket Git and Local skills are uploaded to, which the harness's role must be able to read. The table is optional: without it, the page offers the skills as deployed or from an S3 path, and says what Git and Local need |
| `[skills]` `local_dir` | The skills folder the page offers for Local |

The page and every run read this file afresh, so reload the page after a change. Only `aws_profile` is read once, when the page starts, because you pick the profile in the page.

Git ignores `workbench.toml`, `callers/`, `jobs/`, `runs/` and `skill-sources.json`, the list of Git repositories you add in the page.

## Use the page

The sidebar has a tab for each cloud provider, with **New run** and that provider's **Recent Runs**. **AWS** holds everything today; **GCP** has no agents connected yet. A cloud's setup opens on the page to the right, as **Run setup**. Opening a run folds it to one line that says what Run again and Reply will use; click that line to change it. **Stop** sits on that line while a run is going. The page remembers your profile, harness, caller, skill source and layout.

AWS's Run setup holds the fields below. Harness, Caller and Caller Job are in its **Harness setup** box, and Skill Source is in **Skill setup**. Message and **Run** are to the right of them, or under them in a narrow window.

![Run setup: an AWS profile with its account and role, a harness, a caller and its job, and skills from a local folder with uncommitted changes.](docs/images/run-setup.png)

- **AWS profile:** the profile every read and run in AWS uses, picked from the profiles in your AWS config and credentials files (`~/.aws/config` and `~/.aws/credentials`, or wherever `AWS_CONFIG_FILE` and `AWS_SHARED_CREDENTIALS_FILE` point). The line beside it shows the account and role it signs in as (through IAM Identity Center, the permission set), because opt-in tools act in that account. A profile with no session shows the `aws sso login` command to run, then a reload picks up the new session; the page never logs in for you. The profile cannot change while a run is going.
- **Bedrock AgentCore:** the agent platform the run goes to. The tool switches, both boxes and Message belong to it, so they show only while it is on.
- **Tool switches:** one for each tool in `[tool_switches]`, off whenever the page opens. Run, Reply and Run again use them as they are set. The line under them names every tool the run may call for real, wherever it is allowed. For a caller, the tools it has in production and the run leaves out are listed too.
- **Harness:** the account's harnesses, read live with the picked profile. One that is not READY is listed but cannot be picked.
- **Caller:** *None* messages the harness with its own settings. Below it are the callers that name the picked harness, and any that cannot be read, with the reason. Until you connect some, the box has a request to paste into your [coding agent](#connect-callers-with-your-coding-agent), which connects them. After that, the lines at the bottom of the box say what the picked one runs with, what of it is not sent, and where your callers were read from. See [Callers](#callers).
- **Caller Job:** your saved inputs for a caller that has a prompt. Message then shows the text the picked job sends, which you change where the prompt or the job is saved.
- **Skill Source:** where the harness's skills, or the ones a caller names instead, load from for the run. Each choice is named by the bucket, project or folder it loads from, and so are the skills in a run. A harness that loads no skills shows a note in its place. See [Skills](#skills).
  - **As deployed** (the default): the sources the harness itself loads from, such as `S3: acme-skills (as deployed)`, with each skill's exact location under it. For a caller that names its own skills, this reads `(the caller's own)`.
  - **Git**, such as `Git: agent-skills`: **Project** is a repository you added with **Add a Git project**, and **Tag** lists its tags, newest version first. A repository is kept only once `git ls-remote` reaches it with your credentials. With no project picked, Run is refused rather than run as deployed.
  - **S3**, such as `S3: acme-skills/v2`: **Bucket** and **Path**, a prefix holding skill folders. With no bucket, Run is refused.
  - **Local**, such as `Local: my-skills/skills`: **Path** is a folder on your laptop, and **Version** which copy of it to use. *Working copy* reads the files on disk, uncommitted edits included. Any local or origin branch is read from git instead, so your checkout and its edits are never touched. The list is read again whenever the window regains focus, so it follows a `git switch` in your editor. A branch that disappears stays selected and is flagged, and runs are refused until you pick another.
- **Message:** what to ask the harness, with no caller or with one that has no prompt of its own.

A run shows:

- **Your message** or the caller's job, and the harness's name, outcome, time taken and tokens.
- **Chips** for the run id, each skill and where it loaded from, the tools removed or left out, the ones it may call for real, and what of the caller was not sent.
- **Agent activity**, folded into counts per tool. Open it to follow the harness's text, thinking and tool calls live, each call with its input. A local skill lists its changed files and their diff there.
- **Answer**, the text of the harness's last message and what it called a caller's inline function with, and **Raw events**.

![Agent activity, opened: the changed line of a local skill against its deployed version, then the harness's thinking, its two tool calls, and its text.](docs/images/agent-activity.png)

Under a run that finished with a text answer, **Reply** continues the conversation in the same harness session. **Run again**, on a conversation's first turn, sends it again in a new session, with the Skill Source and tool switches now in Run setup: edit a skill or a caller's prompt, save, and click it. Recent Runs marks such a run with a `↻ 2` badge. It lists the 5 newest conversations, each with its replies folded under it, until **Show More**. A run is named by its caller's job or its message's first line, or by the id you gave it with `--run-id`.

## Use the command line

```bash
.venv/bin/workbench ask my_harness --text "What does the release-notes skill check first?"
.venv/bin/workbench run release-notes --job patch-release
.venv/bin/workbench run alert-triage --text "Disk full on db-1"
.venv/bin/workbench reply <run-id> --text "And if there is no changelog?"
.venv/bin/workbench rerun <run-id> --skills-dir ~/my-skills/skills
```

- **`ask`** takes a harness's name, id or ARN, and sends your message in a new session. It prints what the run may call, where each skill loads from, the streamed events and the outcome.
- **`run`** sends one of a [caller's](#callers) jobs, or your own message with `--text`, with the caller's settings in a new session.
- **`reply`** continues a run in its harness session. Only the session's newest turn can be replied to, and only if it finished with a text answer.
- **`rerun`** sends a first turn's message, or its caller's job, again in a new session. A reply cannot be run again: its session already holds its turn, and a new session would not hold the turns before it.
- **`whoami`** prints the profile and the account and role it signs in as, or the command that starts a session. It exits 1 with no session, and never logs in. `--json` adds every profile in your AWS files.

`ask`, `run`, `reply` and `rerun` take one skill source (see [Skills](#skills)), `--run-id` to name the run, and `--opt-in-tool`, which can be given more than once and adds to `opt_in_tools` for that run only:

```bash
.venv/bin/workbench ask my_harness --text "What shipped last week?" --opt-in-tool @gateway/search___query
```

`--aws-profile`, before the command, uses another profile for that command only. `init` and `doctor` refuse it, because they check `workbench.toml`'s own profile.

```bash
.venv/bin/workbench --aws-profile other-account ask my_harness --text "What changed overnight?"
```

## Callers

A caller is what your own code sends a harness with each message: which harness, and the system prompt, model, tools, skills and limits for the call. A harness can have any number of them, and AWS keeps no list, so tell the workbench where yours are defined. It reads them there each time a run starts, and keeps no copy that could fall behind.

Point `[callers]` in `workbench.toml` at **a folder** when each caller is a TOML or JSON file, named after the caller:

```toml
[callers]
dir = "~/our-service/callers"
jobs_dir = "jobs"
may_call = []
```

Or at **a command** when they are defined any other way. It prints them all as one JSON object, with each caller under its name:

| Your callers are in | `command`, in place of `dir` |
|---|---|
| One JSON file | `["cat", "/path/to/callers.json"]` |
| YAML | `["yq", "-o=json", ".", "/path/to/callers.yaml"]` |
| Terraform | `["terraform", "-chdir=/path/to/infra", "output", "-json", "callers"]`, for an output named `callers` |
| An S3 object | `["aws", "s3", "cp", "s3://acme-config/callers.json", "-"]` |
| Code or a database | a small program that prints them, such as `["node", "/path/to/print-callers.js"]`, which [your coding agent can write](#connect-callers-with-your-coding-agent) |

- **The command runs under the AWS profile and region in use,** from the folder the workbench runs in. No shell reads it, so write each argument on its own and each path in full: `~` and `*` mean nothing here. Its own error is shown when it fails.
- **The page runs it** when it opens, when you change the AWS profile and on **Read again**, since it can take seconds. A folder is read whenever the window regains focus.
- **Where you point decides which version you test.** Files your service also reads let you try an edit before you deploy it. `terraform output` prints what was last applied.

### Connect callers with your coding agent

When your own code puts the requests together, your coding agent can write the program that prints them. Open the agent in the repository that calls your harnesses and paste this. The page shows it with your folder filled in, ready to copy, until you have callers connected:

```text
Connect the code in this repository that calls our AgentCore harnesses to the workbench in /path/to/workbench. Follow "Connect callers with your coding agent" in its README.md.
```

It adds a script to that repository and a `[callers]` table to `workbench.toml`. Read the script before you open the page: it runs on your laptop, under your AWS profile, every time your callers are read. It reads your repositories as they are on your laptop, so pull first to see what others have merged.

The agent's steps:

1. **Find every caller.** Search for `InvokeHarness`, `invoke_harness` and `InvokeHarnessCommand`, then for everything that goes through that code, because one function can serve many callers. They may be defined in another repository, such as one for Terraform: read them there, and ask where it is if you cannot find it. Leave out a caller your code itself skips, such as a retired one.
2. **Find what else that code does on the way to the call.** The script may read what it needs, but it must change nothing and send nothing: no database writes, files, messages or jobs, and no call to a harness or a model.
3. **Take each request from the code that builds it.** Never write out a prompt, model or tool list again, because a copy falls behind. Import the function that builds the request. When the request is built inside the call, run that code with the AWS client replaced by a stand-in that keeps the request and sends nothing. Replace whatever step 2 found in the same way. If you cannot be sure that nothing with an effect is left, stop and ask.
4. **Print the callers** in the form under [What a caller holds](#what-a-caller-holds), with nothing else on standard output. Leave out `messages` and the session id, which belong to a single call. Print a `prompt` only for a caller whose whole message is always one field of its input, or a template filled with its fields, so that its saved inputs can be run. Leave it out when code builds the message, even for some inputs only: the message is then typed for each run.
5. **Point the workbench at the script** in `workbench.toml`, with full paths. All three keys are required. `jobs_dir` can name a folder that does not exist yet. Leave `may_call` empty, because which tools run for real is for a person to decide:

   ```toml
   [callers]
   command = ["python3", "/path/to/our-service/scripts/print_callers.py"]
   jobs_dir = "jobs"
   may_call = []
   ```

6. **Check it.** `make doctor`, run in the workbench's folder, names every caller it read and any mistake in one. Compare the names with step 1, and check that running the script changed nothing.
7. **Report** which callers you left out and why, what you replaced in step 3, and every value you had to pick because the code takes it from its input or environment, such as a stage or a model chosen by message length. Name the callers your script lists by hand, too: a new one beside them will not show up by itself.

### What a caller holds

```json
{
  "release-notes": {
    "harness": "my_harness",
    "prompt": "Write the release notes for $version from these changes: $changes",
    "request": {
      "systemPrompt": [{"text": "You write release notes for the people who use a product."}],
      "allowedTools": ["@gateway/changelog___read"]
    }
  }
}
```

| Key | Holds |
|---|---|
| `harness` | The harness's name, id or ARN. A name is looked up in the account and region of the run, so one definition can serve a test account and a production one. An ARN ties the caller to one |
| `prompt` | Optional: the message, when it is a template. `$version` or `${version}` becomes the job's `version` field; write `$$` for a dollar sign. Leave it out when your code builds the message, and write one for each run instead |
| `request` | Optional: [InvokeHarness parameters](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeHarness.html), named as AWS names them, so your service can pass the same ones on. A run sends `systemPrompt`, `model`, `tools`, `skills`, `maxIterations`, `maxTokens` and `timeoutSeconds` as they are, and `allowedTools` as described below |

If your definitions look different, have the command turn them into this. For a file of agents with an `instructions` text, for example:

```toml
command = ["jq", "map_values({harness: .agent, request: {systemPrompt: [{text: .instructions}]}})", "/path/to/agents.json"]
```

- **A `null` counts as not set,** which is how Terraform prints an optional attribute.
- **A mistake stops the run and is named.** A misspelled `systemPrompt` would otherwise run with the harness's own, and look fine.
- **What a run does not send is named too:** `qualifier`, `actorId` and `runtimeUserId` in `request`, and any key of your own, such as `slack_channel`.
- **Its tools are left out until you list them.** `allowedTools` names what the caller calls in production, which can write to real systems. A run calls only the ones `may_call` covers: `@gateway/search___query` is one tool, `@gateway/get_*` the ones that start that way, `@gateway` all of that gateway's and `*` every tool. The page shows the ones left out, ready to copy.
- **Its inline functions stay in.** With one, such as `submit_notes`, an agent hands its result to your code as data. The harness runs nothing for it and ends the run with the call, and the answer shows what it was called with. A run that never calls it says so.
- **Its skills take the place of the harness's,** and are what a [Skill Source](#skills) then replaces.

### Jobs

A job is a saved input for a caller's prompt, so you can edit the prompt and try the same cases again. It is a JSON object with the prompt's fields, in `<jobs_dir>/<caller>/<job>.json`. To try one, copy the example, set its `harness` to one of yours, and set `dir` and `jobs_dir` both to `"callers"`:

```bash
cp -R callers.example callers
```

- **A job's text goes into the prompt as it is,** and any other value as JSON. A field the prompt needs and the job lacks stops the run. A job may hold more fields than the prompt uses.
- **To save whole messages,** for a caller whose code builds them, make its `prompt` `$message` and put each message in a job's `message` field.
- **Run again** uses the caller as it is defined now with the first run's fields or message, even if the job's file has changed.
- **A reply sends the caller's settings again,** since they hold for one call. It is refused once the caller is gone or names another harness.

## Skills

A run loads the harness's skills, or the ones its [caller](#callers) names instead, as deployed or from one other source:

| Source | In the page | On the command line | Uploads |
|---|---|---|---|
| As deployed | the first choice, marked *(as deployed)* | no skills flag | nothing |
| S3 path | S3 | `--skills-s3 s3://<bucket>/<path>` | nothing: the harness reads the path |
| Git repository at a tag | Git | `--skills-git <clone URL> --skills-tag <tag>` | to your skills bucket |
| Folder on your laptop | Local | `--skills-dir <folder>`, with `--skills-ref <branch or commit>` to read it from git | to your skills bucket |

- **Only those skills are taken,** matched by name: a skill is a folder of that name holding `SKILL.md`. A skill the source does not hold keeps its deployed source.
- **A source holding none of them is refused,** so a run never silently uses the deployed skills while you think yours are loaded.
- **Every run lists each skill and where it loaded from,** and `meta.json` records the source.

**S3 path.** Each of those skills found as `<path>/<skill>/SKILL.md`, checked with your AWS session, loads from there directly. The check shows the files exist, not that the harness's execution role may read the bucket.

**Git repository.** The run clones the repository bare, one commit deep, at the tag, with your own git credentials, and records the commit the tag names. It finds each skill's folder wherever the repository keeps it, and reads it from git's objects, never from a checkout. Only ssh and https URLs are accepted: git's `ext::` transport runs commands, and `file://` or a local path would read your laptop. Every git call runs with prompts off and a time limit, so a missing credential fails instead of waiting. A skill found in two folders is refused, naming both, as is a symlink or submodule in a skill, which could otherwise pull a file from your laptop into the upload.

**Local folder.** The harness cannot read your laptop, so each skill's folder is uploaded. With `--skills-ref` the folder is read at that commit, and your checkout is untouched.

- Hidden files, `__pycache__` and `.pyc` files are not uploaded. A skill over 500 files or 10 MB is refused.
- The run records what it tested: each uploaded skill is compared with its deployed version, the skill's git path on origin's default branch (`origin/HEAD`) as your clone last fetched it. Added and removed files are listed, and modified text files get a diff. Without a base, such as a harness that loads the skill from S3 or a folder outside git, it records why and the run goes on.

**Uploads** go to the `[skills]` bucket, under `workbench/<session_prefix>/<run id>/<skill>/`. The workbench never deletes them, so give the bucket a lifecycle rule that expires `workbench/`.

## Run history

Every run is saved in `runs/<run-id>/`, which git ignores:

| File | Holds |
|---|---|
| `meta.json` | The harness (name, id, ARN, model and session), the caller and job, the run it replies to or repeats, opt-in tools, the skill source, start and end, outcome |
| `job.json` | The message the run sent. For a caller's run, also the job's fields and the caller as it was defined then, with only the host of an MCP server's URL and none of its header values, since either can hold a key |
| `events.jsonl` | Everything the run did, one JSON event per line |
| `output.txt` | For a run started from the page, the text the command line would have printed |

## Safety

- **A run never uses the harness's own allowed tools.** A harness allows every tool unless it is set up otherwise, which can include tools that write to real systems. Every call sends its own list instead: the skills tool, the tools of a caller's that `may_call` lists, and the tools you opted in to, in `opt_in_tools`, with a switch in the page or with `--opt-in-tool`. All but the skills tool act for real, in the account the page shows. The page names them before a run, and the run says who allowed each and which allowance it replaced. For callers from a `command`, the page shows what it read at the time it gives, and the run reads them again, so the run's own list is the one that counts.
- **A caller's definition allows no tool by itself.** It names the tools your service uses in production, so a run leaves out every one that `may_call` does not list. Its inline functions are the exception, because a harness runs nothing for them.
- **`command` runs a program on your laptop** when the page opens, when you change the AWS profile, on **Read again**, and when a caller's run starts. It comes only from your `workbench.toml`: no page request can set it, and no shell reads it. A script that gets your callers by running your own code does everything that code does, unless the script replaces it.
- **The page is for your laptop only.** The server listens on `127.0.0.1`. Every call needs the session token from the URL it prints, and a request for any other host name is refused, so other web pages cannot start runs. Everything a run returns is shown as text, never as HTML.
- **Your AWS files stay on your laptop.** The page gets only the profile names in them, never keys or other settings, and picking a profile never starts a login.
- **Uploaded skills are readable by the harness,** so keep secrets out of a skill folder.
- **Run history is plain text on your disk.** `runs/` holds every message, tool input and answer.

## For agents

Agents drive the workbench from the command line; nothing needs the page.

- **Check the session first** with `workbench whoami --json`. Exit 0 means runs can start, and `identity` names the account. Exit 1 means there is no session, and `identity_error` names the command a person must run.
- **Never start a sign-in.** `workbench login`, `make login`, `make ui` and `aws sso login` open a browser. Ask a person to run the command instead.
- **Connect callers** by following [these steps](#connect-callers-with-your-coding-agent).
- **Run a caller** with `workbench run <caller> --job <job>`, or `--text` in place of `--job` for one without a prompt. A wrong name is answered with the ones there are.
- **A run with no session costs nothing.** It stops at its identity check, before the run is recorded or any model is called.
- **Read a run back** from `runs/<run-id>/`. Give the run an id with `--run-id` to know where to look.

## Limits

- Only a caller can replace the harness's system prompt, model, tools and limits for a run. Every run reaches the harness's default endpoint, even when a caller names another in `qualifier`.
- What your code does around a caller's call is not part of a run: not what builds the message, and not what uses the answer.
- A run that ends with a call to an inline function cannot be replied to, because the session waits for a result that only your code can give.
- A reply relies on the harness session. One the harness has let expire answers without the earlier turns, and the harness does not say so.
- One run at a time from the page. **Stop** ends only the local process; the harness session keeps running in AWS until it times out.
- Only the AWS profile follows the page's pick. `aws_region`, `[callers]`, the `[skills]` bucket and `opt_in_tools` stay as `workbench.toml` sets them, so runs in two regions need an edit between them.
- A harness or caller that loads any skill from `awsSkills`, or from the root of a git repository, runs only with its skills as deployed.

## Roadmap

**Agents on Google Cloud.** Support for Google Cloud's Agent Platform, which Google now calls the [Gemini platform](https://docs.cloud.google.com/gemini/platform/overview), is on the roadmap. Until then, the workbench reaches only Amazon Bedrock AgentCore, and the page's **GCP** tab has no agents to run.

## Tests

```bash
make test
```

The tests need `git`, and neither AWS credentials nor network access.
