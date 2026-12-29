"use strict";

// Every piece of run data is untrusted text (model output, tool inputs, skill files).
// It is only ever put on the page with textContent, never as HTML.

const TOKEN = new URLSearchParams(location.hash.slice(1)).get("token") || "";
const GENERATED_ID = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z-(.+)-[0-9a-f]{6}$/;  // runs.new_run_id's shape
const ERROR_LINES_SHOWN = 6;  // a longer error output is folded under its last line
const SIDEBAR_HIDDEN_KEY = "workbench.sidebarHidden";
const PLATFORM_KEY = "workbench.platform";
const RECENT_FOLDED_KEY = "workbench.recentRunsFolded";
const HARNESS_KEY = "workbench.harness";  // the harness picked last, kept for the next visit
const CALLER_KEY = "workbench.caller";  // the caller picked last, or "" for none, kept for the next visit
const PROFILE_KEY = "workbench.awsProfile";  // the AWS profile picked last, sent again when the page opens
const AGENTCORE_KEY = "workbench.agentcore";  // whether the Bedrock AgentCore platform is on, kept for the next visit
const RUNS_FOLDED = 5;  // threads Recent Runs lists until Show More
const COMPACT = new Intl.NumberFormat([], {notation: "compact", maximumFractionDigits: 1});
const $ = (id) => document.getElementById(id);

let catalog = null;
let harnessList = [];   // the account's harnesses, read with your AWS session
let pickedHarness = localStorage.getItem(HARNESS_KEY);
let setup = {opt_in_tools: [], tool_switches: []};  // the tools Run setup offers, as last read
let setupError = "";  // why they could not be read, which would stop a run too
let setupRead = null;  // both, as text, to tell when something changed
let callerList = {source: null, error: null, callers: []};  // your callers, and where they are defined, as last read
let callersAsked = 0;  // counts the reads asked for, so an older one's answer cannot replace a newer one's
let catalogAsked = 0;  // the same for the list of runs
let callersReading = false;  // whether the page waits for one that can take seconds
let awsAccount = null;    // the account the picked AWS profile signs in to, or null with no session
let active = null;      // {runId, turn} while a run streams
let lastTurn = null;    // the newest turn in the thread, which a reply continues
let viewing = null;     // the run whose thread is on the page, highlighted in Runs
const expanded = new Set();  // first runs whose replies Runs shows
let showAll = false;  // whether Recent Runs lists every thread
let platform = "aws";  // the sidebar tab: its controls, and the runs Recent Runs lists
let versions = null;    // the skills folder's working copy and branches, as last read
let versionsError = "";  // why they could not be read
let versionsTimer = null;
let repositories = [];  // the git repositories added for their skills, as last listed
const repositoryTags = new Map();  // an added repository's tags, by its URL, as last listed
let gitError = "";  // why listing the repository's tags, or adding a repository, failed
const S3_KEY = "workbench.s3";  // the S3 bucket and path typed last, kept for the next visit on this port
const SKILLS_KIND_KEY = "workbench.skillsSource";  // as deployed, Git, S3 or Local, kept between visits
const COPIED_MS = 2000;  // how long the Copy button says Copied
const NAMES_SHOWN = 3;  // how many of a caller's unsent keys are named on the page; the rest are counted
const OR_FIRST = "or pick the first Skill Source";
const AS_DEPLOYED = "as deployed";  // skills that load as the harness itself loads them
const CALLERS_OWN = "the caller's own";  // skills a caller names in place of its harness's

function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "title") node.title = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else throw new Error(`el(): unsupported property ${key}`);
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(method, path, body) {
  const response = await fetch(path, {
    method,
    headers: {"X-Workbench-Token": TOKEN, "Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `${method} ${path} answered ${response.status}`);
  return data;
}

async function stream(runId, onEvent) {
  const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/events`, {headers: {"X-Workbench-Token": TOKEN}});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || `events for ${runId} answered ${response.status}`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const {value, done} = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, {stream: true});
    let newline;
    while ((newline = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, newline);
      buffer = buffer.slice(newline + 1);
      if (line.trim()) onEvent(JSON.parse(line));
    }
  }
}

function notice(text, kind) {
  const box = $("notice");
  box.className = `notice ${kind || ""}`;
  box.textContent = text;
  box.hidden = !text;
}

// When a run started: its meta's start time, or else the time its generated id begins with. A run whose id you
// chose, such as my-check-4, has only the first.
function startedAt(meta) {
  if (meta.started) return new Date(meta.started);
  const match = GENERATED_ID.exec(meta.run_id || "");
  return match ? new Date(Date.UTC(+match[1], +match[2] - 1, +match[3], +match[4], +match[5], +match[6])) : null;
}

function startKey(meta) {
  const date = startedAt(meta);
  return date ? date.getTime() : 0;
}

// A row says only the time for a run from today and only the day for an older one; its tooltip has both.
function runTime(meta) {
  const date = startedAt(meta);
  if (!date) return "";
  return date.toDateString() === new Date().toDateString() ?
    date.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}) : date.toLocaleDateString([], {month: "short", day: "numeric"});
}

function fullTime(meta) {
  const date = startedAt(meta);
  return date ? `started ${date.toLocaleString([], {dateStyle: "medium", timeStyle: "short"})}` : "";
}

// How long a run took, to the minute once it ran a minute or more: a row has little room.
function runLength(meta) {
  const seconds = runSeconds(meta);
  if (seconds === null) return "";
  return seconds < 60 ? `${Math.round(seconds)}s` : `${Math.round(seconds / 60)}m`;
}

function runSeconds(meta) {
  const date = startedAt(meta);
  return date && meta.finished ? (new Date(meta.finished) - date) / 1000 : null;
}

// The harness a run messaged: its meta's, or for a run that never wrote one, the name in its generated id.
function harnessOf(meta) {
  const match = GENERATED_ID.exec(meta.run_id || "");
  return (meta.harness && meta.harness.name) || (match ? match[7] : "");
}

// The skills a run loaded, as the page last read them: its caller's own, or else its harness's. Undefined when the page
// does not know them; the server then decides.
function skillsOf(meta) {
  const caller = meta && meta.caller ? callerList.callers.find(({name}) => name === meta.caller) : undefined;
  const harness = meta && meta.harness ? harnessList.find((item) => item.id === meta.harness.id) : undefined;
  return ownSkills(caller) || (harness ? harness.skills : undefined);
}

// The skills a caller names in place of its harness's, or null when it leaves them alone.
function ownSkills(caller) {
  return (caller && caller.skills) || null;
}

// The sidebar tab a run is listed under. Every run so far is an AgentCore harness run, on AWS; a run on another
// platform will have to record its platform in its meta.
function platformOf(meta) {
  return meta.platform || "aws";
}

// What Runs calls a run: the id you gave it, or else its caller's job, or its message's first line (see ui._run_title),
// or else its harness.
function displayTitle(meta) {
  if (meta.run_id && !GENERATED_ID.test(meta.run_id)) return meta.run_id;
  if (meta.outcome === "did not start") return "Did not start";
  return meta.job || meta.title || harnessOf(meta) || meta.run_id;
}

function duration(seconds) {
  if (seconds === undefined || seconds === null) return "";
  const s = Math.round(seconds);
  return s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
}

// ---- catalog, pickers and history ----

async function loadCatalog() {
  const asked = ++catalogAsked;
  const fresh = await api("GET", "/api/catalog");
  if (asked !== catalogAsked) return;  // from before a run ended, it would keep Run and Reply off
  catalog = fresh;
  fillSkills();
  renderHistory();
  setBusy(active !== null || Boolean(catalog.active));
}

// Git and Local upload to the [skills] bucket, so they cannot be picked without one.
function fillSkills() {
  const uploads = Boolean(catalog.skills.bucket);
  for (const choice of $("skills-source").options) choice.disabled = !uploads && ["git", "local"].includes(choice.value);
  if ($("skills-source").selectedOptions[0].disabled) $("skills-source").value = "deployed";
  $("uploads-hint").hidden = uploads;
  const input = $("skills-dir");
  if (!input.value && catalog.skills.local_dir) input.value = catalog.skills.local_dir;
  nameSources();
}

// A skill source by name, as the picker, the folded setup and a run all show it: the bucket, project or folder it is.
function s3Name(uri) {
  return `S3: ${uri.replace(/^s3:\/\//, "").replace(/\/$/, "")}`;
}

function gitName(url) {
  return `Git: ${url.replace(/^.*[/:]/, "").replace(/\.git$/, "")}`;
}

// The folder with its parent, since a skills folder is often named just skills.
function localName(folder) {
  return `Local: ${folder.split("/").filter(Boolean).slice(-2).join("/")}`;
}

// Where these skills load from when a run changes nothing, which can be more than one source, and who says so.
function deployedName(skills, owner) {
  return `${[...new Set(skills.map(({label}) => label))].join(", ")} (${owner})`;
}

// A choice in the picker by name, or what it still needs. skills are unknown until the harness is read.
function sourceName(kind, skills, owner) {
  const url = $("git-project").value;
  const {bucket, uri} = s3Location();
  const folder = $("skills-dir").value.trim();
  if (kind === "git") return url ? gitName(url) : "Git: add a project…";
  if (kind === "s3") return bucket ? s3Name(uri) : "S3: enter a bucket…";
  if (kind === "local") return folder ? localName(folder) : "Local: enter a folder…";
  return skills && skills.length ? deployedName(skills, owner) : "As deployed";
}

function nameSources() {
  for (const choice of $("skills-source").options) {
    choice.text = choice.disabled ? `${choice.value === "git" ? "Git" : "Local"}: needs a [skills] bucket in workbench.toml` :
      sourceName(choice.value, setupSkills(), skillsOwner());
  }
}

async function loadRepositories() {
  try {
    repositories = (await api("GET", "/api/skills/git")).repositories;
  } catch (failure) {
    gitError = failure.message;
  }
  const select = $("git-project");
  const chosen = select.value;
  select.replaceChildren(...repositories.map((url) => el("option", {text: url})));
  if (repositories.includes(chosen)) select.value = chosen;
  // With nothing saved yet there is nothing to pick: the field to add one is shown in the list's place.
  $("git-project-field").hidden = !repositories.length;
  $("add-git-toggle").hidden = !repositories.length;
  showAddRepository(!repositories.length);
}

// A repository's tags are listed with git once, when it is first chosen; a failed listing is shown under it and is
// tried again the next time the repository is chosen.
async function showRepository() {
  const url = $("git-project").value;
  $("remove-git").hidden = !url;
  $("git-tag-field").hidden = !url;
  if (url && !repositoryTags.has(url)) {
    gitError = "";
    try {
      repositoryTags.set(url, (await api("GET", `/api/skills/git/tags?url=${encodeURIComponent(url)}`)).tags);
    } catch (failure) {
      gitError = failure.message;
    }
  }
  renderGitTags();
}

function renderGitTags() {
  const select = $("git-tag");
  const chosen = select.value;
  const tags = repositoryTags.get($("git-project").value) || [];
  select.replaceChildren(...tags.map((tag) => el("option", {text: tag.name, title: `ls-remote ${tag.commit}`})));
  if (tags.some((tag) => tag.name === chosen)) select.value = chosen;
  showSkillsNote();
}

// Whether a harness loads skills, as the page last read them. A harness the page does not know is left to the server,
// which refuses a skills choice for a harness that loads none.
function loadsSkills(skills) {
  return !Array.isArray(skills) || skills.length > 0;
}

// The skills a run would load: the picked caller's own, or else its harness's.
function setupSkills() {
  const harness = targetHarness();
  return ownSkills(pickedCaller()) || (harness ? harness.skills : undefined);
}

function skillsOwner() {
  return ownSkills(pickedCaller()) ? CALLERS_OWN : AS_DEPLOYED;
}

// Where the harness's skills load from, as the run request names it: one source, or none to load them as deployed,
// and none for a harness that loads no skills. A source missing a part is refused here rather than run as deployed.
function skillsSource(skills) {
  const none = {skills_dir: null, skills_ref: null, skills_git: null, skills_tag: null, skills_s3: null};
  const kind = $("skills-source").value;
  if (kind === "deployed" || !loadsSkills(skills)) return none;
  if (kind === "local") return {...none, skills_dir: skillsDir(), skills_ref: skillsRef()};
  if (kind === "git") {
    const url = $("git-project").value;
    if (!url) throw new Error(`Add a Git project first, ${OR_FIRST}.`);
    if (!$("git-tag").value) throw new Error(`Pick a tag of ${url}.`);
    return {...none, skills_git: url, skills_tag: $("git-tag").value};
  }
  const {bucket, uri} = s3Location();
  if (!bucket) throw new Error(`Enter the bucket to load the skills from, ${OR_FIRST}.`);
  return {...none, skills_s3: uri};
}

function s3Location() {
  const bucket = $("s3-bucket").value.trim();
  const path = $("s3-path").value.trim().replace(/^\/+|\/+$/g, "");
  return {bucket, path, uri: `s3://${bucket}${path ? `/${path}` : ""}`};
}

async function addRepository() {
  const text = $("add-git-url").value.trim();
  if (!text) return;
  $("add-git").disabled = true;
  gitError = "";
  showHint("skills-note", "Checking that your git reaches it…", false);
  try {
    const {url} = await api("POST", "/api/skills/git", {url: text});
    await loadRepositories();
    $("git-project").value = url;
    $("add-git-url").value = "";
    showAddRepository(false);
    await showRepository();
  } catch (failure) {
    gitError = failure.message;
    showSkillsNote();
  } finally {
    $("add-git").disabled = false;
  }
}

function restoreS3() {
  const saved = JSON.parse(localStorage.getItem(S3_KEY) || "{}");
  $("s3-bucket").value = typeof saved.bucket === "string" ? saved.bucket : "";
  $("s3-path").value = typeof saved.path === "string" ? saved.path : "";
}

function showAddRepository(shown) {
  $("add-git-row").hidden = !shown;
  $("add-git-toggle").setAttribute("aria-expanded", String(shown));
}

// The chosen source's fields, or for a harness that loads no skills, a note in their place.
function showSkillsSource() {
  const kind = $("skills-source").value;
  const target = ownSkills(pickedCaller()) ? pickedCaller().name : (targetHarness() || {name: "This harness"}).name;
  const applies = loadsSkills(setupSkills());
  $("skills-field").hidden = $("skills-notes").hidden = !applies;
  $("skills-none").hidden = applies;
  $("skills-none").textContent = `${target} loads no skills, so Skill Source does not apply to it.`;
  for (const [id, source] of [["s3-detail", "s3"], ["git-detail", "git"], ["git-version", "git"], ["skills-detail", "local"], ["local-version", "local"]]) {
    $(id).hidden = !applies || kind !== source;
  }
  if (kind === "local") refreshVersions(); else $("skills-version-field").hidden = true;
  showSkillsNote();
  if (kind === "git") showRepository();  // its tags can take seconds, and then the note again
}

// What the chosen source does with the harness's skills, or as deployed, where each loads from. An error takes its place.
function showSkillsNote() {
  const kind = $("skills-source").value;
  const url = $("git-project").value;
  const {bucket, uri} = s3Location();
  const whose = ownSkills(pickedCaller()) ? "caller" : "harness";
  const note = kind === "local" ?
    `The ${whose}'s skills found in this folder are uploaded for this run; the rest load from where the ${whose} has them.` :
    kind === "git" ? (url ? `The ${whose}'s skills that ${url} holds at ${$("git-tag").value || "the tag you pick"} are uploaded for this run; the rest load from where the ${whose} has them.` :
      `Add a Git project to load the ${whose}'s skills from a repository at a tag.`) :
    kind === "s3" ? (bucket ? `The ${whose}'s skills found in ${uri} load from there, if the harness's role can read that bucket; the rest load from where the ${whose} has them.` :
      "Enter the bucket that holds the skill folders, and the path to them in it.") :
    `Each skill loads from where the ${whose} has it.`;
  nameSources();
  $("skills-source").title = note;
  const refused = kind === "git" && gitError;
  const untagged = kind === "git" && url && repositoryTags.has(url) && !repositoryTags.get(url).length;
  showHint("skills-note", refused || (untagged ? "This repository has no tags." : kind === "deployed" ?
    (setupSkills() || []).map(({name, location}) => `${name} from ${location}`).join("\n") : note), Boolean(refused));
}

// The folder's branches change outside the page (a git switch in the IDE), so they are read again whenever the
// window regains focus, the folder changes, or a run ends.
async function refreshVersions() {
  const folder = $("skills-dir").value.trim();
  if ($("skills-source").value !== "local" || !folder) { versions = null; versionsError = ""; renderVersions(); return; }
  let fresh = null;
  let error = "";
  try {
    fresh = await api("GET", `/api/skills/versions?dir=${encodeURIComponent(folder)}`);
  } catch (failure) {
    error = failure.message;
  }
  // Rebuilding the select would close it under the pointer, so it is rebuilt only when something changed.
  const changed = JSON.stringify(fresh) !== JSON.stringify(versions) || error !== versionsError;
  versions = fresh;
  versionsError = error;
  if (changed) renderVersions();
}

function renderVersions() {
  const select = $("skills-version");
  const chosen = select.value;
  const hint = $("skills-checkout");
  hint.classList.remove("error");
  if (!versions || !versions.repo) {
    $("skills-version-field").hidden = true;
    select.replaceChildren();
    hint.textContent = versionsError || (versions ? "Not in a git repository: the run reads the files on disk." : "");
    hint.classList.toggle("error", Boolean(versionsError));
    return;
  }
  const copy = versions.working_copy;
  const branchOption = (branch) => el("option", {text: `${branch.name} · ${branch.date}`, title: `${branch.name} at ${branch.commit}`});
  const group = (label, kind) => {
    const branches = versions.branches.filter((branch) => branch.kind === kind);
    if (!branches.length) return null;
    const node = el("optgroup", {}, ...branches.map(branchOption));
    node.label = label;
    branches.forEach((branch, i) => { node.children[i].value = branch.name; });
    return node;
  };
  const working = el("option", {text: `Working copy: ${copy.branch}${copy.dirty ? " (uncommitted changes)" : ""}`});
  working.value = "";
  const options = [working, group("Local branches", "local"), group("origin, as last fetched", "origin")].filter(Boolean);
  const gone = chosen && !versions.branches.some((branch) => branch.name === chosen);
  if (gone) {
    // Keep the choice rather than quietly running something else; the run is refused until another is picked.
    const missing = el("option", {text: `${chosen} (no longer exists)`});
    missing.value = chosen;
    missing.dataset.missing = "true";
    options.unshift(missing);
  }
  select.replaceChildren(...options);
  select.value = chosen || "";
  $("skills-version-field").hidden = false;
  if (gone) {
    hint.textContent = `Branch ${chosen} no longer exists in ${versions.repo}: pick another version.`;
    hint.classList.add("error");
  } else {
    hint.textContent = select.value ? `Reads ${select.value} from git; your checkout is not touched.` :
      `${versions.repo} at ${copy.branch} (${copy.described})${copy.dirty ? " with uncommitted changes" : ""}`;
  }
}

function skillsDir() {
  if ($("skills-source").value !== "local") return null;
  const folder = $("skills-dir").value.trim();
  if (!folder) throw new Error(`Enter the folder to load the skills from, ${OR_FIRST}.`);
  return folder;
}

function skillsRef() {
  if ($("skills-source").value !== "local") return null;
  const option = $("skills-version").selectedOptions[0];
  if (option && option.dataset.missing) throw new Error(`Branch ${option.value} no longer exists: pick another version.`);
  return $("skills-version").value || null;
}

// The AWS profiles in your AWS config and credentials files, and the one every read and run uses. The profile picked
// last is sent again, since the server starts from aws_profile in workbench.toml, unless a run is going under another.
async function loadProfile() {
  let found = await api("GET", "/api/aws/profile");
  const saved = localStorage.getItem(PROFILE_KEY);
  if (saved && saved !== found.profile && found.profiles.includes(saved) && !catalog.active) {
    found = await api("POST", "/api/aws/profile", {profile: saved});
  }
  showProfile(found);
}

// The account sits beside the picker: opt-in tools act in whichever account it signs in to.
function showProfile(found) {
  const select = $("aws-profile");
  const missing = found.profiles.includes(found.profile) ? [] : [option(found.profile, `${found.profile} (not in your AWS files)`, false)];
  select.replaceChildren(...missing, ...found.profiles.map((name) => option(name, name, false)));
  select.value = found.profile;
  const note = $("aws-identity");
  const parts = found.identity ? found.identity.arn.split(":").pop().split("/") : [];
  // IAM Identity Center wraps the permission set's name in its own; the tooltip has the whole ARN.
  const role = (parts[1] || parts[0] || "").replace(/^AWSReservedSSO_(.+)_[0-9a-f]{16}$/, "$1");
  // A profile in your AWS files with no session: once you sign in, a reload reads the session again.
  note.textContent = found.identity ? `Account ${found.identity.account} · ${role} · ${found.region}` :
    found.profiles.includes(found.profile) ? `${found.identity_error}, then reload this page` : found.identity_error;
  note.title = found.identity ? found.identity.arn : "";
  note.classList.toggle("warn", !found.identity);
  awsAccount = found.identity ? found.identity.account : null;
}

// Every read and run uses the picked profile from now on, so the harnesses are read again under it.
async function pickProfile() {
  const select = $("aws-profile");
  notice("");
  select.disabled = true;
  try {
    let found;
    try {
      found = await api("POST", "/api/aws/profile", {profile: select.value});
    } catch (error) {
      showFailure(error);
      found = await api("GET", "/api/aws/profile");
    }
    localStorage.setItem(PROFILE_KEY, found.profile);
    showProfile(found);
    await Promise.all([loadHarnesses().catch(showFailure), loadCallers("POST", "/api/callers/read")]);
  } finally {
    select.disabled = active !== null;
  }
}

// An <option> whose value differs from its text; el() sets text only.
function option(value, text, disabled) {
  const node = el("option", {text});
  node.value = value;
  node.disabled = disabled;
  return node;
}

// ---- callers and tools: what you define elsewhere, and can change while the page is open ----

// Read again whenever the window regains focus, as the skills folder is, so what Run setup shows is what a run will use.
async function loadSetup() {
  let fresh = setup;
  let error = "";
  try { fresh = await api("GET", "/api/setup"); } catch (failure) { error = failure.message; }
  const read = JSON.stringify([fresh, error]);
  if (read === setupRead) return;
  [setup, setupError, setupRead] = [fresh, error, read];
  fillSwitches();
  showTarget();
}

// Your callers, read where they are defined. A command that prints them can take seconds, so it runs only when the page
// opens, when the AWS profile changes and on Read again. The rest is read whenever the window regains focus.
async function loadCallers(method, path) {
  const asked = ++callersAsked;
  callersReading = method === "POST";
  showTarget();
  let fresh;
  try { fresh = await api(method, path); } catch (failure) { fresh = {error: failure.message}; }
  if (asked !== callersAsked) return;
  callersReading = false;
  callerList = {source: undefined, error: null, callers: [], ...fresh};
  showTarget();
}

// Fill a picker, keeping a choice that is still there. Rebuilding one closes it under the pointer, so only a change does.
function fillPicker(select, choices, chosen) {
  const wanted = JSON.stringify(choices);
  if (select.dataset.choices !== wanted) {
    select.replaceChildren(...choices.map(([value, text]) => option(value, text, false)));
    select.dataset.choices = wanted;
  }
  select.value = choices.some(([value]) => value === chosen) ? chosen : choices[0][0];
}

function namesHarness(caller, harness) {
  return Boolean(harness) && [harness.id, harness.name, harness.arn].includes(caller.harness);
}

// The picked harness's callers. One that cannot be read is listed with every harness, since it cannot say which is its.
function fillCallers(harness) {
  const here = callerList.callers.filter((caller) => caller.error || namesHarness(caller, harness));
  fillPicker($("caller"), [["", "None: message the harness directly"],
    ...here.map(({name, error}) => [name, error ? `${name} (cannot run)` : name])], localStorage.getItem(CALLER_KEY));
}

function fillJobs(caller) {
  const jobs = caller && !caller.error ? caller.jobs : [];
  fillPicker($("job"), jobs.length ? jobs.map(({name}) => [name, name]) : [["", "No jobs yet"]], $("job").value);
  $("job").disabled = !jobs.length;
}

// One switch for each tool in [tool_switches], off until you turn it on. One that is rebuilt stays as you left it.
function fillSwitches() {
  const on = switchedOn();
  $("tool-switches").replaceChildren(...setup.tool_switches.map(({name, tool}) => {
    const input = el("input", {onchange: showTarget});
    input.type = "checkbox";
    input.value = tool;
    input.checked = on.includes(tool);
    return el("label", {class: "toggle", title: `On: the run may call ${tool} for real.`},
      el("span", {text: name}), input, el("span", {class: "switch"}));
  }));
}

function switchedOn() {
  return [...$("tool-switches").querySelectorAll("input:checked")].map((input) => input.value);
}

function pickedCaller() {
  return callerList.callers.find(({name}) => name === $("caller").value);
}

function pickedJob() {
  const caller = pickedCaller();
  return caller && !caller.error ? caller.jobs.find(({name}) => name === $("job").value) : undefined;
}

// Under Caller, what it runs with, or why it cannot run, and where the callers come from. Under Caller Job, what the job
// lacks. Then the job's message.
function showCaller(caller, harness) {
  const problem = caller ? caller.error : callerList.error === setupError ? "" : callerList.error;  // the tools' line has it
  $("caller-note").title = caller && !caller.error ? caller.unused.join("\n") : "";
  showHint("caller-note", problem || (caller ? callerRunsWith(caller) : otherCallers(harness)), Boolean(problem));
  $("callers-from").textContent = callersReading ? "Reading your callers…" : callersFrom();
  $("connect-callers").hidden = callersReading || !callerList.connect;
  $("connect-request").textContent = callerList.connect || "";
  $("read-callers").hidden = callersReading || !callerList.kept;
  const job = pickedJob();
  const none = caller && !caller.error && caller.has_prompt && !caller.jobs.length;
  showHint("job-note", job ? job.error || "" : none ? `Save one as ${callerList.jobs_dir}/${caller.name}/<job>.json: a JSON object` +
    (caller.fields.length ? ` with ${caller.fields.join(", ")}.` : ", {} here, since the prompt has no fields.") : "", Boolean(job && job.error));
  $("job-message").value = (job && job.message) || "";
  $("job-message-field").hidden = !agentCoreOn() || !$("job-message").value;
}

function callersFrom() {
  const {source, kept, at} = callerList;
  if (!source) return "";  // not read yet, or none connected
  return kept ? `Read at ${new Date(at).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})} from ${source}` :
    `Read from ${source}`;
}

async function copyConnectRequest() {
  const button = $("copy-request");
  try {
    await navigator.clipboard.writeText($("connect-request").textContent);
    $("copy-problem").textContent = "";
    button.textContent = "Copied";
    setTimeout(() => { button.textContent = "Copy"; }, COPIED_MS);
  } catch (error) {
    $("copy-problem").textContent = `Your browser did not copy it (${error.message}). Select the text and copy it yourself.`;
  }
}

function callerRunsWith(caller) {
  return [`${caller.name} runs with ${caller.system_prompt_chars === null ? "the harness's system prompt" :
    `its own system prompt (${caller.system_prompt_chars} characters)`} and ${caller.model_id === null ? "the harness's model" : caller.model_id}.`,
    caller.functions.length ? `Its result comes from a call to ${caller.functions.join(" or ")}.` : "",
    caller.unused.length ? `Defined for it, and not sent from here: ${fewNames(caller.unused)}.` : ""].filter(Boolean).join(" ");
}

function fewNames(names) {
  const more = names.length - NAMES_SHOWN;
  return more > 1 ? `${names.slice(0, NAMES_SHOWN).join(", ")} and ${more} more` : names.join(", ");
}

// With no caller picked: the callers this harness's list leaves out, so none goes missing without a word.
function otherCallers(harness) {
  if (!harness || callersReading) return "";
  const ready = harnessList.filter(({status}) => status === "READY");
  const good = callerList.callers.filter(({error}) => !error);
  const lost = good.filter((caller) => !ready.some((one) => namesHarness(caller, one))).map((caller) => `${caller.name} (${caller.harness})`);
  const others = good.filter((caller) => !namesHarness(caller, harness)).length - lost.length;
  return [others ? `${others} more ${others === 1 ? "caller uses another harness" : "callers use other harnesses"}.` : "",
    lost.length ? `Not listed, as the harness they name is not ready in this account and region: ${lost.join(", ")}.` : ""].filter(Boolean).join(" ");
}

function showHint(id, text, isError) {
  $(id).textContent = text;
  $(id).classList.toggle("error", isError);
}

// Every tool the run may call for real: the caller's that may_call lists, the ones workbench.toml always allows, and the
// ones switched on. Then the tools the caller names that are left out, written as may_call would list them.
function showTools(caller) {
  const usable = caller && !caller.error ? caller : {tools: [], left_out: []};
  const tools = [...new Set([...usable.tools, ...setup.opt_in_tools, ...switchedOn()])];
  const note = $("tools-note");
  note.textContent = setupError || (tools.length ?
    `This run may call for real: ${tools.map((tool) => tool === "*" ? "every tool the harness has (*)" : tool).join(", ")}` :
    "This run may call the skills tool only.");
  note.classList.toggle("warn", Boolean(setupError) || tools.length > 0);
  const off = usable.left_out.filter((tool) => !tools.includes(tool));
  $("left-out").hidden = !agentCoreOn() || !off.length;
  $("left-out-count").textContent = `Left out: ${off.length} more ${off.length === 1 ? "tool" : "tools"} that ${usable.name} may call in production. ` +
    "To allow one here, add it to may_call in workbench.toml.";
  $("left-out-tools").textContent = off.map((tool) => JSON.stringify(tool)).join(",\n");
}

// The harness a run would reach: the one you picked, or else the first READY one.
function targetHarness() {
  const ready = harnessList.filter((harness) => harness.status === "READY");
  return ready.find((harness) => harness.id === pickedHarness) || ready[0];
}

// The account's harnesses, read live with your AWS session.
async function loadHarnesses() {
  const select = $("harness");
  if (awsAccount === null) {  // the line under AWS profile already says why, and how to sign in
    harnessList = [];
    select.replaceChildren(option("", "No AWS session for this profile", false));
    select.title = "";
    showTarget();
    return;
  }
  try {
    harnessList = (await api("GET", "/api/agentcore/harnesses")).harnesses;
  } catch (error) {
    harnessList = [];
    select.replaceChildren(option("", "Could not read the harnesses", false));
    select.title = error.message;
    showTarget();
    throw error;
  }
  select.replaceChildren(...harnessList.map((harness) => option(harness.id,
    harness.status === "READY" ? harness.name : `${harness.name} (${harness.status})`, harness.status !== "READY")));
  if (!harnessList.length) select.replaceChildren(option("", "No harnesses in this account and region", false));
  showTarget();
}

// What Run setup aims at: the picked harness, with a message of your own or through one of its callers. A caller with a
// prompt sends one of its jobs; for one without, you write the whole message.
function showTarget() {
  const on = agentCoreOn();
  const harness = targetHarness();
  if (harness) $("harness").value = harness.id;
  fillCallers(harness);
  const caller = pickedCaller();
  const fromJob = Boolean(caller && (caller.error || caller.has_prompt));
  fillJobs(caller);
  for (const id of ["harness-setup", "skill-setup", "tool-switches", "tools-note"]) $(id).hidden = !on;
  $("job-field").hidden = !on || !fromJob || Boolean(caller.error);
  $("message-field").hidden = !on || fromJob;
  $("message").placeholder = caller ? `The whole message for ${caller.name}. It has no prompt of its own, so your code builds the message in production; here, write or paste one.` :
    "What to ask the harness. It answers with its own model, prompt and skills; only the skills tool and the tools you opted in to are allowed.";
  showCaller(caller, harness);
  showTools(caller);
  $("run").disabled = active !== null || !runnable();
  if (catalog) showSkillsSource();
}

// Whether Run setup has what a run needs, apart from a run already going.
function runnable() {
  if (!agentCoreOn() || setupError || !targetHarness()) return false;
  const caller = pickedCaller();
  if (!caller) return true;
  const job = pickedJob();
  return !caller.error && (!caller.has_prompt || Boolean(job && !job.error));
}

// The first run of the thread a run belongs to. A reply whose parent is not listed starts its own thread.
function firstRunOf(meta, byId) {
  let run = meta;
  while (run.parent && byId.has(run.parent)) run = byId.get(run.parent);
  return run;
}

// Runs as threads, newest start first. A thread is its first run with its replies under it. The run on the page is
// highlighted; while its thread is folded, the thread's row is marked instead.
function renderHistory() {
  const byId = new Map(catalog.runs.map((meta) => [meta.run_id, meta]));
  const threads = new Map();
  for (const meta of catalog.runs.filter((run) => platformOf(run) === platform)) {  // newest first
    const first = firstRunOf(meta, byId);
    if (!threads.has(first.run_id)) threads.set(first.run_id, {first, replies: []});
    if (meta !== first) threads.get(first.run_id).replies.unshift(meta);
  }
  // By start time, since an id you chose says nothing of when it ran.
  const entries = [...threads.values()].sort((a, b) => startKey(b.first) - startKey(a.first));
  // The newest few, or all of them after Show More. The one on the page is always listed: when it is older than
  // the few, it follows them.
  const listed = showAll ? entries : entries.slice(0, RUNS_FOLDED);
  const open = entries.findIndex(({first, replies}) => [first, ...replies].some((meta) => meta.run_id === viewing));
  if (open >= listed.length) listed.push(entries[open]);
  const rows = listed.flatMap((thread) => threadRows(thread, byId));
  if (entries.length > RUNS_FOLDED) {
    rows.push(el("li", {class: "show-more"}, el("button", {class: "link-button", text: showAll ? "Show Less" : "Show More",
      title: showAll ? `List only the ${RUNS_FOLDED} newest` : `${entries.length - listed.length} more`,
      onclick: () => { showAll = !showAll; renderHistory(); }})));
  }
  if (!entries.length) rows.push(el("li", {class: "history-empty", text: `No ${platform.toUpperCase()} runs yet.`}));
  $("history").replaceChildren(...rows);
}

function threadRows({first, replies}, byId) {
  const open = expanded.has(first.run_id);
  const marked = !open && replies.some((reply) => reply.run_id === viewing);
  const rows = [runRow(first, first.caller || harnessOf(first), marked ? "holds-viewing" : "",
    foldToggle(first.run_id, replies.length, replies.length === 1 ? "reply" : "replies"))];
  if (open) for (const reply of replies) rows.push(runRow(reply, `turn ${turnNumber(reply, byId)}`, "is-reply", null));
  return rows;
}

function foldToggle(key, count, noun) {
  if (!count) return null;
  const open = expanded.has(key);
  const label = `${open ? "Hide" : "Show"} ${count} ${noun}`;
  const toggle = el("button", {class: "replies", text: `${open ? "▼" : "▶"} ${count}`, title: label, onclick: (event) => {
    event.stopPropagation();
    if (open) expanded.delete(key); else expanded.add(key);
    renderHistory();
  }});
  toggle.setAttribute("aria-expanded", String(open));
  toggle.setAttribute("aria-label", label);
  return toggle;
}

// One row: its title, then what it is (a caller, a harness, or a reply's turn), when it started and how long it took.
function runRow(meta, kind, extraClass, toggle) {
  const title = displayTitle(meta);
  const outcome = meta.outcome || "running";
  const row = el("li", {class: `run ${extraClass} ${meta.run_id === viewing ? "viewing" : ""}`,
    title: [meta.title && meta.title !== title ? meta.title : null, fullTime(meta), meta.run_id].filter(Boolean).join("\n"),
    onclick: () => openRun(meta.run_id).catch(showFailure)},
    el("span", {class: `dot outcome-${outcome.replace(/\s+/g, "-")}`, title: outcome}),
    el("span", {class: "run-main"},
      el("span", {class: "run-title", text: title}),
      el("span", {class: "run-sub"},
        el("span", {text: [kind, runTime(meta), runLength(meta)].filter(Boolean).join(" · ")}),
        attemptBadge(meta))),
    toggle,
  );
  if (meta.run_id === viewing) row.setAttribute("aria-current", "true");
  return row;
}

// A rerun's attempt number along its rerun_of chain; the first hop counts even when the original is no longer listed.
function attemptBadge(meta) {
  const byId = new Map(catalog.runs.map((run) => [run.run_id, run]));
  let attempt = 1;
  for (let run = meta; run && run.rerun_of; run = byId.get(run.rerun_of)) attempt += 1;
  return attempt > 1 ? el("span", {class: "attempt", text: `↻ ${attempt}`, title: `attempt ${attempt}: the same message or job, run again`}) : null;
}

function turnNumber(meta, byId) {
  let turn = 1;
  for (let run = meta; run.parent && byId.has(run.parent); run = byId.get(run.parent)) turn += 1;
  return turn;
}

// Marks the run on the page and shows its row in Runs: a reply's thread is expanded.
function setViewing(runId) {
  viewing = runId;
  showSetup(false);  // fold Run setup to the line that says what Run again and Reply will use for this run
  const byId = new Map(catalog.runs.map((meta) => [meta.run_id, meta]));
  const meta = byId.get(runId);
  if (meta) {
    const first = firstRunOf(meta, byId);
    if (first.run_id !== runId) expanded.add(first.run_id);
  }
  renderHistory();
  const row = $("history").querySelector('[aria-current="true"]');
  if (row) row.scrollIntoView({block: "nearest"});
}

function setBusy(busy) {
  $("run").disabled = busy || !runnable();
  for (const button of document.querySelectorAll("button.rerun")) button.disabled = busy;
  $("stop").hidden = !busy;
  $("reply").querySelector("button").disabled = busy;
  $("aws-profile").disabled = busy;
}

// ---- a turn: one run in the thread ----

function createTurn(runId, container) {
  const turn = {
    runId, tools: [], groups: {}, usage: {input: 0, cached: 0, output: 0}, seconds: null,
    finished: false, textItem: null, thinkingItem: null, sawFinish: false,
  };
  turn.job = el("div", {class: "job"});
  turn.chips = el("div", {class: "chips"});
  turn.avatar = el("span", {class: "agent-avatar", text: "a"});
  turn.who = el("span", {class: "agent-name", text: "agent"});
  turn.meta = el("span", {class: "turn-meta"});
  turn.status = el("span", {class: "status running", text: "running"});
  turn.summary = el("summary", {text: "Agent activity"});
  turn.activity = el("ol", {class: "activity"});
  turn.errors = el("div", {class: "errors"});
  const tabNames = [["answer", "Answer"], ["raw", "Raw events"]];
  turn.panels = {};
  const tabBar = el("div", {class: "tabs"});
  const panelBox = el("div", {class: "panels"});
  for (const [key, label] of tabNames) {
    const panel = el("div", {class: "panel"});
    panel.hidden = key !== "answer";
    turn.panels[key] = panel;
    panelBox.append(panel);
    tabBar.append(el("button", {class: key === "answer" ? "tab active" : "tab", text: label, onclick: (event) => {
      for (const button of tabBar.children) button.classList.remove("active");
      event.currentTarget.classList.add("active");
      for (const [name, other] of Object.entries(turn.panels)) other.hidden = name !== key;
    }}));
  }
  turn.panels.answer.append(el("p", {class: "muted", text: "Waiting for the result…"}));
  turn.rawList = el("pre", {class: "raw"});
  turn.panels.raw.append(turn.rawList);
  turn.rerunButton = el("button", {class: "rerun", text: "Run again",
    title: "Run this again in a new session, with the Skill Source and tools in Run setup. A caller is read again.",
    onclick: () => runAgain(runId).catch((error) => { showFailure(error); setBusy(false); })});
  turn.rerunButton.hidden = true;  // shown once the run's message is known, on a first turn only
  turn.root = el("section", {class: "turn"},
    turn.job,
    el("div", {class: "agent"},
      el("div", {class: "agent-head"}, turn.avatar, turn.who, turn.status, turn.meta, turn.rerunButton),
      turn.chips,
      el("details", {class: "activity-box"}, turn.summary, turn.activity),
      turn.errors, tabBar, panelBox));
  container.append(turn.root);
  lastTurn = turn;
  return turn;
}

function chip(turn, text, kind, title) {
  turn.chips.append(el("span", {class: `chip ${kind || ""}`, text, title: title || ""}));
}

function activity(turn, group, label, detail) {
  const item = el("li", {class: `item group-${group}`},
    el("span", {class: "item-group", text: group}), el("span", {class: "item-label", text: label}));
  if (detail) item.append(el("details", {}, el("summary", {text: "details"}), el("pre", {text: detail})));
  turn.activity.append(item);
  return item;
}

function toolGroup(name) {
  if (name === "skills") return "skills";
  return name.includes("___") ? name.split("___")[0] : "result";
}

// The tool calls go on the activity's fold; how long the turn took and its tokens go in its header.
function updateSummary(turn) {
  const calls = turn.tools.length;
  const groups = Object.entries(turn.groups).sort((a, b) => b[1] - a[1]).map(([group, n]) => `${n} ${group}`).join(" · ");
  turn.summary.textContent = `Agent activity: ${calls} tool call${calls === 1 ? "" : "s"}${groups ? ` (${groups})` : ""}`;
  const parts = [];
  if (turn.seconds !== null) parts.push(duration(turn.seconds));
  if (turn.usage.output) {
    parts.push(`${COMPACT.format(turn.usage.input)} tokens in (${COMPACT.format(turn.usage.cached)} cached) · ` +
      `${COMPACT.format(turn.usage.output)} out`);
    turn.meta.title = `${turn.usage.input.toLocaleString()} tokens in (${turn.usage.cached.toLocaleString()} cached), ` +
      `${turn.usage.output.toLocaleString()} out`;
  }
  turn.meta.textContent = parts.join(" · ");
}

function showError(turn, title, detail) {
  const lines = (detail || "").trim().split("\n").filter((line) => line.trim());
  const box = el("div", {class: "error-box"}, el("strong", {text: title}));
  if (lines.length > ERROR_LINES_SHOWN) {
    box.append(el("div", {class: "error-last", text: lines[lines.length - 1]}),
      el("details", {}, el("summary", {text: `Output (${lines.length} lines)`}), el("pre", {text: detail})));
  } else if (detail) {
    box.append(el("pre", {text: detail}));
  }
  turn.errors.append(box);
}

function finish(turn, status) {
  turn.finished = true;
  turn.status.className = `status ${status}`;
  turn.status.textContent = status;
}

function onEvent(turn, event) {
  turn.rawList.append(JSON.stringify(event) + "\n");
  switch (event.kind) {
    case "job":
      if (harnessOf(event.meta)) {
        turn.who.textContent = harnessOf(event.meta);
        turn.avatar.textContent = harnessOf(event.meta).charAt(0);
      }
      renderJob(turn, event.job, event.meta);
      turn.rerunButton.hidden = Boolean(event.meta.parent);
      break;
    case "run_started":
      chip(turn, event.run_id, "mono", `saved in ${event.run_dir}`);
      if (event.rerun_of) chip(turn, `↻ again: ${event.rerun_of}`, "mono", "This run sends that run's message or job again");
      if (event.unused && event.unused.length) chip(turn, `not sent: ${fewNames(event.unused)}`, "warn", `Defined for the caller, and not sent from here:\n${event.unused.join("\n")}`);
      break;
    case "skill_sources": {
      const folder = event.skills_dir ? [`folder ${event.skills_dir}`, event.checkout || "not in a git checkout"] : [];
      const lines = event.skills.flatMap((skill) => skill.source === "local" ?
        [`${skill.name}: local, ${skill.files} files, ${skill.bytes} bytes, ${skill.uri}`, ...changeLines(skill.changes)] :
        skill.source === "git" ? [`${skill.name}: ${skill.where}, ${skill.files} files, ${skill.bytes} bytes, ${skill.uri}`] :
        skill.source === "s3" ? [`${skill.name}: s3, ${skill.location}`] :
        [`${skill.name}: ${event.named_by ? CALLERS_OWN : AS_DEPLOYED}, ${skill.location}`]);
      const sources = [...new Set(event.skills.map((skill) => loadedFrom(skill, event)))];
      const named = (source) => event.skills.filter((skill) => loadedFrom(skill, event) === source).map(({name}) => name).join(", ");
      chip(turn, sources.length ? `skills: ${sources.map((source) => `${named(source)} (${source})`).join(" · ")}` : "skills: none",
        event.skills.some((skill) => ["local", "git", "s3"].includes(skill.source)) ? "warn" : "", [...folder, ...lines].join("\n"));
      const item = activity(turn, "skills", event.skills_dir ? `skills from ${event.skills_dir}${event.ref ? ` at ${event.ref}` : ""}` :
        event.git || event.s3 ? `skills from ${event.checkout}` : sources.length ? `skills from ${deployedName(event.skills, event.named_by ? CALLERS_OWN : AS_DEPLOYED)}` : "skills: none",
        [...folder, ...lines].join("\n") || "the harness loads no skills");
      for (const skill of event.skills) {
        if (skill.changes && skill.changes.diff) {
          item.append(el("details", {}, el("summary", {text: `${skill.name}: diff vs ${skill.changes.base}`}), diffBlock(skill.changes.diff)));
        }
      }
      break;
    }
    case "tool_plan":
      if (event.dropped.length) chip(turn, `removed: ${event.dropped.map(shortTool).join(", ")}`, "warn", event.dropped.join("\n"));
      if (event.caller && event.caller.length) chip(turn, `real, for its caller: ${event.caller.map(shortTool).join(", ")}`, "danger", event.caller.join("\n"));
      if (event.left_out && event.left_out.length) chip(turn, `left out: ${event.left_out.length} its caller names`, "warn", event.left_out.join("\n"));
      if (event.opted_in.length) chip(turn, `real: ${event.opted_in.map(shortTool).join(", ")}`, "danger", event.opted_in.join("\n"));
      break;
    case "harness_call":
      chip(turn, `${event.model_id || "the harness's model"} · ${event.effort || "default effort"}`, "", `session ${event.session_id}`);
      if (event.system_prompt_digest) chip(turn, `prompt ${event.system_prompt_digest}`, "mono", "sha256 of the system prompt sent");
      activity(turn, "harness", `harness call ${event.session_id}`,
        `allowed tools: ${(event.allowed_tools || []).join(", ")}\nskills: ${event.skills ? event.skills.join(", ") : "the harness's own"}`);
      break;
    case "message_start": turn.textItem = null; turn.thinkingItem = null; break;
    case "thinking":
      // The harness may stream reasoning with no text; a row appears only once there is some.
      if (!event.text) break;
      if (!turn.thinkingItem) turn.thinkingItem = streamedRow(turn, "thinking");
      appendStreamed(turn.thinkingItem, event.text);
      break;
    case "text":
      if (!turn.textItem) turn.textItem = streamedRow(turn, "text");
      appendStreamed(turn.textItem, event.text);
      break;
    case "tool_call": {
      const group = toolGroup(event.name);
      turn.groups[group] = (turn.groups[group] || 0) + 1;
      turn.tools.push({name: event.name, item: activity(turn, group, event.name, null)});
      turn.textItem = null; turn.thinkingItem = null;
      break;
    }
    case "tool_input": {
      const pending = turn.tools.find((tool) => tool.name === event.name && !tool.done);
      if (pending) {
        pending.done = true;
        pending.item.querySelector(".item-label").after(el("span", {class: "item-input", text: inputSummary(event.input)}));
        pending.item.append(el("details", {}, el("summary", {text: "input"}), el("pre", {text: prettyJson(event.input)})));
      }
      break;
    }
    case "usage": {
      const usage = event.usage || {};
      const cached = (usage.cacheReadInputTokens || 0) + (usage.cacheWriteInputTokens || 0);
      turn.usage.input += (usage.inputTokens || 0) + cached;
      turn.usage.cached += cached;
      turn.usage.output += usage.outputTokens || 0;
      break;
    }
    case "stream_other": activity(turn, "event", event.name, JSON.stringify(event.data, null, 2)); break;
    case "outcome":
      turn.outcome = event.outcome;
      renderAnswer(turn, event.outcome);
      finish(turn, event.outcome.outcome);
      break;
    case "run_error": showError(turn, `Run stopped: ${event.error_type}`, event.error); finish(turn, "error"); break;
    case "run_finished": turn.seconds = event.seconds; turn.sawFinish = true; break;
    case "process_exit":
      turn.exitCode = event.exit_code;
      if (event.exit_code !== 0) {
        showError(turn, event.exit_code === null ? "The run process ended" : `The run process exited with ${event.exit_code}`, event.output_tail);
        if (!turn.sawFinish) finish(turn, turn.stopRequested ? "stopped" : "failed");
      }
      if (!turn.finished) finish(turn, "done");
      break;
    case "history_end":
      if (!turn.sawFinish && !turn.finished) {
        showError(turn, "This run has no recorded end", event.output_tail || "");
        finish(turn, (event.meta && event.meta.outcome) || "unknown");
      }
      break;
    case "stream_error": showError(turn, "Could not read the run", event.error); break;
    default: break;
  }
  updateSummary(turn);
}

// The input field that best says what a tool call asked for, in the order they are tried.
const INPUT_KEYS = ["query", "expr", "skill_name", "project", "project_path", "file_path", "path", "uid", "key",
  "namespace", "name", "id", "summary"];

function inputSummary(text) {
  let data;
  try { data = JSON.parse(text); } catch { return String(text).slice(0, 140); }
  if (!data || typeof data !== "object") return String(data).slice(0, 140);
  const key = INPUT_KEYS.find((name) => typeof data[name] === "string" && data[name]);
  const entry = key ? [key, data[key]] : Object.entries(data).find(([, value]) => typeof value === "string" && value);
  return entry ? `${entry[0]}: ${entry[1]}`.slice(0, 160) : "";
}

function streamedRow(turn, group) {
  const item = activity(turn, group, "", " ");
  return {label: item.querySelector(".item-label"), pre: item.querySelector("pre"), text: ""};
}

function appendStreamed(row, text) {
  row.text += text;
  row.pre.textContent = row.text;
  const preview = row.text.replace(/\s+/g, " ").trim();
  row.label.textContent = preview.length > 140 ? `${preview.slice(0, 140)}…` : preview;
}

// What a skill ran with; a local one, against its deployed version.
// Where a run loaded a skill from, by name, and for one from a folder, how it differs from the deployed version.
function loadedFrom(skill, event) {
  if (skill.source === "git") return `${gitName(event.git)} ${event.ref}`;
  if (skill.source === "s3") return s3Name(event.s3);
  if (skill.source !== "local") return `${skill.label}, ${event.named_by ? CALLERS_OWN : AS_DEPLOYED}`;
  const folder = `${localName(event.skills_dir)}${event.ref ? ` ${event.ref}` : ""}`;
  const changes = skill.changes;
  if (!changes.base) return `${folder}, no deployed base`;
  const count = changes.added.length + changes.modified.length + changes.removed.length;
  return `${folder}, ${count ? `${count} changed vs` : "same as"} ${changes.base}`;
}

function changeLines(changes) {
  if (!changes.base) return [`  no deployed version to compare with: ${changes.reason}`];
  return [`  vs ${changes.base} ${changes.base_commit.slice(0, 12)}: ${changes.modified.length} modified, ` +
    `${changes.added.length} added, ${changes.removed.length} removed`,
    ...["modified", "added", "removed"].flatMap((kind) => changes[kind].map((path) => `    ${kind} ${path}`))];
}

// A unified diff, one span per line so additions and removals can be tinted. Every line is set as text.
function diffBlock(text) {
  const pre = el("pre", {class: "diff"});
  for (const line of text.replace(/\n$/, "").split("\n")) {
    const kind = /^(\+\+\+|---) /.test(line) ? "file" : line.startsWith("@@") ? "hunk" :
      line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
    pre.append(el("span", {class: kind, text: `${line}\n`}));
  }
  return pre;
}

function shortTool(tool) {
  return tool.replace(/^@[^/]+\//, "").replace(/^@/, "");
}

function prettyJson(text) {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

// ---- the message and the answer ----

// Reply needs an answer to continue from. After a call to one of the caller's functions, the session waits for your code.
function canReply(turn) {
  return Boolean(turn && turn.outcome && turn.outcome.outcome === "completed" && !turn.outcome.result.calls);
}

function renderJob(turn, job, meta) {
  const who = meta.job ? `${meta.caller} · ${meta.job}` : meta.caller ? `You, through ${meta.caller}` : "You";
  turn.job.append(el("div", {class: "bubble user"}, el("span", {class: "who", text: who}),
    el("div", {class: "body", text: job.prompt})));
}

// The agent's text, then what it called the caller's functions with, which is how such a caller gets its result.
function renderAnswer(turn, outcome) {
  if (outcome.outcome === "failed") {
    turn.panels.answer.replaceChildren(
      el("div", {class: "error-box"}, el("strong", {text: `Failed: ${outcome.error_type}`}), el("pre", {text: outcome.reason || ""})));
    return;
  }
  const {text, calls} = outcome.result;
  turn.panels.answer.replaceChildren(
    ...(text ? [el("div", {class: "answer", text})] : []),
    ...(calls || []).flatMap((call) => [el("p", {class: "muted", text: `Called ${call.function} with:`}), el("pre", {text: JSON.stringify(call.input, null, 2)})]),
    ...(calls ? [el("p", {class: "hint", text: "The session now waits for your code to return this call's result, so it takes no reply."})] : []),
    ...(outcome.not_called ? [el("p", {class: "note warn", text: `It ended without calling ${outcome.not_called.join(", ")}, which the caller defines.`})] : []));
}

// ---- actions ----

async function follow(runId, container) {
  const turn = createTurn(runId, container);
  active = {runId, turn};
  setViewing(runId);
  setBusy(true);
  $("reply").hidden = true;
  try {
    await stream(runId, (event) => {
      onEvent(turn, event);
      // The run is listed once its meta is written, which the job event shows.
      if (event.kind === "job") loadCatalog().then(() => setViewing(runId)).catch(showFailure);
    });
  } finally {
    active = null;
    await loadCatalog();
    $("reply").hidden = !canReply(turn);
    if ($("skills-source").value === "local") refreshVersions();
  }
}

async function openRun(runId) {
  if (active) { notice("A run is going; open past runs when it ends.", "warn"); return; }
  notice("");
  setViewing(runId);
  $("thread").replaceChildren();
  await replayChain(runId, $("thread"));
  $("reply").hidden = !canReply(lastTurn);
}

// The thread up to and including lastId, oldest turn first, replayed from each run's events.
async function replayChain(lastId, container) {
  const byId = Object.fromEntries(catalog.runs.map((run) => [run.run_id, run]));
  const chain = [];
  for (let id = lastId; id && byId[id]; id = byId[id].parent) chain.unshift(id);
  if (lastId && !chain.length) chain.push(lastId);
  for (const id of chain) await replayInto(id, container);
}

async function replayInto(runId, container) {
  const turn = createTurn(runId, container);
  await stream(runId, (event) => onEvent(turn, event));
}

// After a reload, the server may still be running a run: show the turns before it, then follow it.
async function resume(runId) {
  const meta = catalog.runs.find((run) => run.run_id === runId);
  $("thread").replaceChildren();
  await replayChain(meta ? meta.parent : null, $("thread"));
  await follow(runId, $("thread"));
}

// A first turn again, in a new session, with the Skill Source and tools in Run setup.
async function runAgain(runId) {
  if (active) { notice("A run is going; run again when it ends.", "warn"); return; }
  notice("");
  const meta = catalog.runs.find((run) => run.run_id === runId);
  const {run_id} = await api("POST", `/api/runs/${encodeURIComponent(runId)}/rerun`,
    {...skillsSource(skillsOf(meta)), opt_in_tools: switchedOn()});
  $("thread").replaceChildren();
  await follow(run_id, $("thread"));
}

// ---- agent platforms: each has its own switch; Harness, Caller, Message and the tools belong to Bedrock AgentCore ----

function agentCoreOn() {
  return $("platform-agentcore").checked;
}

function showAgentPlatform() {
  const on = agentCoreOn();
  $("platform-hint").hidden = on;
  localStorage.setItem(AGENTCORE_KEY, on ? "" : "off");
  showTarget();
}

function showFailure(error) {
  notice(error.message || String(error), "error");
}

// The sidebar can be hidden to give a run the whole width; the choice is kept for the next visit.
function showSidebar(shown) {
  document.body.classList.toggle("sidebar-hidden", !shown);
  const toggle = $("sidebar-toggle");
  toggle.title = shown ? "Hide sidebar" : "Show sidebar";
  toggle.setAttribute("aria-label", toggle.title);
  toggle.setAttribute("aria-expanded", String(shown));
  localStorage.setItem(SIDEBAR_HIDDEN_KEY, shown ? "" : "hidden");
}

// A sidebar tab shows its platform's controls and lists its runs; the tab is kept for the next visit.
function showPlatform(name) {
  platform = name;
  for (const tab of document.querySelectorAll(".platform-tab")) {
    const selected = tab.dataset.platform === name;
    tab.setAttribute("aria-selected", String(selected));
    $(tab.getAttribute("aria-controls")).hidden = !selected;
  }
  localStorage.setItem(PLATFORM_KEY, name);
  if (catalog) renderHistory();
}

// ---- Run setup: the selected cloud's inputs, on the page to the right of the sidebar ----

function showSetup(open) {
  $("setup-body").hidden = !open;
  $("setup-toggle").setAttribute("aria-expanded", String(open));
  $("setup-summary").textContent = open ? "" : setupSummary();
}

// One line for the folded setup, shown while a run is open: what Run again and Reply take from the setup, the AWS
// profile, the skills and the tools switched on. The harness or caller comes from the run itself.
function setupSummary() {
  if (platform !== "aws") return "No agents connected yet";
  const open = viewing ? (catalog.runs.find((run) => run.run_id === viewing) || {run_id: viewing}) : null;
  const on = switchedOn();
  const tools = setup.tool_switches.filter(({tool}) => on.includes(tool)).map(({name}) => name);
  return `Run again and Reply use: profile ${$("aws-profile").value} · skills ${summarySkills(open)}${tools.length ? ` · tools on: ${tools.join(", ")}` : ""}`;
}

function summarySkills(open) {
  const skills = open ? skillsOf(open) : setupSkills();
  if (open && !loadsSkills(skills)) return `none, ${harnessOf(open)} loads no skills`;
  const kind = $("skills-source").value;
  if (kind === "deployed" && !(skills && skills.length)) return "as deployed";
  const version = {git: $("git-tag").value, local: $("skills-version").value || "working copy"}[kind];
  const caller = open ? callerList.callers.find(({name}) => name === open.caller) : pickedCaller();
  return `from ${sourceName(kind, skills, ownSkills(caller) ? CALLERS_OWN : AS_DEPLOYED)}${version ? ` ${version}` : ""}`;
}

// New run: the page is cleared and the selected cloud's setup opens.
function newRun() {
  if (active) { notice("A run is going; start a new one when it ends.", "warn"); return; }
  notice("");
  $("thread").replaceChildren();
  $("reply").hidden = true;
  viewing = null;
  if (catalog) renderHistory();
  showSetup(true);
  $("main-scroll").scrollTo(0, 0);
}

// The arrow beside Recent Runs folds the list away and keeps the panel; the choice is kept for the next visit.
function showRecentRuns(shown) {
  $("history").hidden = !shown;
  const toggle = $("runs-fold");
  toggle.title = shown ? "Collapse Recent Runs" : "Expand Recent Runs";
  toggle.setAttribute("aria-expanded", String(shown));
  localStorage.setItem(RECENT_FOLDED_KEY, shown ? "" : "folded");
}

function wire() {
  $("runs-fold").addEventListener("click", () => showRecentRuns($("history").hidden));
  $("platform-agentcore").addEventListener("change", showAgentPlatform);
  $("sidebar-toggle").addEventListener("click", () => showSidebar(document.body.classList.contains("sidebar-hidden")));
  for (const tab of document.querySelectorAll(".platform-tab")) {
    tab.addEventListener("click", () => { showPlatform(tab.dataset.platform); showSetup(true); });
  }
  $("new-run").addEventListener("click", newRun);
  $("setup-toggle").addEventListener("click", () => showSetup($("setup-body").hidden));
  $("reply-text").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !(event.metaKey || event.ctrlKey)) return;
    event.preventDefault();
    if (!$("reply").querySelector("button").disabled) $("reply").requestSubmit();
  });
  $("aws-profile").addEventListener("change", () => { pickProfile().catch(showFailure); });
  $("harness").addEventListener("change", () => {
    pickedHarness = $("harness").value;
    localStorage.setItem(HARNESS_KEY, pickedHarness);
    showTarget();
  });
  $("caller").addEventListener("change", () => {
    localStorage.setItem(CALLER_KEY, $("caller").value);
    showTarget();
  });
  $("read-callers").addEventListener("click", () => loadCallers("POST", "/api/callers/read"));
  $("copy-request").addEventListener("click", copyConnectRequest);
  $("job").addEventListener("change", showTarget);
  $("skills-source").addEventListener("change", () => {
    localStorage.setItem(SKILLS_KIND_KEY, $("skills-source").value);
    showSkillsSource();
  });
  $("skills-dir").addEventListener("input", () => {
    nameSources();
    clearTimeout(versionsTimer);
    versionsTimer = setTimeout(refreshVersions, 400);
  });
  $("skills-version").addEventListener("change", renderVersions);
  window.addEventListener("focus", () => {
    loadSetup();
    if (!callersReading) loadCallers("GET", "/api/callers");
    if ($("skills-source").value === "local") refreshVersions();
  });
  $("git-project").addEventListener("change", () => { gitError = ""; showRepository(); });
  $("git-tag").addEventListener("change", showSkillsNote);
  $("add-git-toggle").addEventListener("click", () => {
    showAddRepository($("add-git-row").hidden);
    if (!$("add-git-row").hidden) $("add-git-url").focus();
  });
  $("add-git").addEventListener("click", addRepository);
  $("add-git-url").addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); addRepository(); }
  });
  $("remove-git").addEventListener("click", async () => {
    const url = $("git-project").value;
    try {
      await api("POST", "/api/skills/git/remove", {url});
      repositoryTags.delete(url);
      await loadRepositories();
      await showRepository();
    } catch (failure) { showFailure(failure); }
  });
  for (const id of ["s3-bucket", "s3-path"]) {
    $(id).addEventListener("input", () => { localStorage.setItem(S3_KEY, JSON.stringify(s3Location())); showSkillsNote(); });
  }
  $("run").addEventListener("click", async () => {
    notice("");
    try {
      const choices = {...skillsSource(setupSkills()), opt_in_tools: switchedOn()};
      const caller = pickedCaller();
      const {run_id} = !caller ? await api("POST", "/api/asks", {harness: $("harness").value, text: $("message").value, ...choices}) :
        caller.has_prompt ? await api("POST", "/api/runs", {caller: caller.name, job: $("job").value, ...choices}) :
        await api("POST", "/api/callers/asks", {caller: caller.name, text: $("message").value, ...choices});
      $("thread").replaceChildren();
      await follow(run_id, $("thread"));
    } catch (error) { showFailure(error); setBusy(false); }
  });
  $("stop").addEventListener("click", async () => {
    if (!active) return;
    active.turn.stopRequested = true;
    try {
      await api("POST", `/api/runs/${encodeURIComponent(active.runId)}/stop`);
      notice("Stopped the local process. The harness session keeps running in AWS until it times out.", "warn");
    } catch (error) { showFailure(error); }
  });
  $("reply").addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = $("reply-text").value.trim();
    if (!text || !lastTurn) return;
    notice("");
    try {
      const thread = catalog.runs.find((run) => run.run_id === lastTurn.runId) || {run_id: lastTurn.runId};
      const {run_id} = await api("POST", `/api/runs/${encodeURIComponent(lastTurn.runId)}/reply`,
        {text, ...skillsSource(skillsOf(thread)), opt_in_tools: switchedOn()});
      $("reply-text").value = "";
      await follow(run_id, $("thread"));
    } catch (error) { showFailure(error); setBusy(false); }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  showSidebar(localStorage.getItem(SIDEBAR_HIDDEN_KEY) !== "hidden");
  const saved = localStorage.getItem(PLATFORM_KEY);
  const tabs = [...document.querySelectorAll(".platform-tab")].map((tab) => tab.dataset.platform);
  showPlatform(tabs.includes(saved) ? saved : "aws");
  showRecentRuns(localStorage.getItem(RECENT_FOLDED_KEY) !== "folded");
  if (!TOKEN) { notice("This page needs the URL the server printed, with its #token.", "error"); return; }
  wire();
  restoreS3();
  const kind = localStorage.getItem(SKILLS_KIND_KEY);
  // S3 with no bucket was never finished, and would only stop the next run.
  const finished = kind !== "s3" || Boolean(s3Location().bucket);
  if (finished && [...$("skills-source").options].some((option) => option.value === kind)) $("skills-source").value = kind;
  $("platform-agentcore").checked = localStorage.getItem(AGENTCORE_KEY) !== "off";
  showAgentPlatform();
  Promise.all([loadCatalog(), loadSetup()]).then(() => loadProfile().catch(showFailure))
    .then(() => {
      loadCallers("POST", "/api/callers/read");  // not waited for: nothing else on the page needs them
      return Promise.all([loadRepositories(), loadHarnesses().catch(showFailure)]);
    }).then(() => {
    showTarget();
    return catalog.active ? resume(catalog.active) : null;
  }).catch(showFailure);
});
