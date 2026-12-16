#!/usr/bin/env python3
"""BluePilot: the nightly upstream sync (ford-op/bp-sunnypilot#6, #76; the flow: BluePilotDev/bluepilot#699).

U = sunnypilot master (fast-forwarded onto `sunnypilot-clean`), I = the `bp-sunnypilot` branch. The sync PR is always
`sunnypilot-clean` into `bp-sunnypilot`. When U moves its opendbc pin, `opendbc_repo` has to point at the ford-op/opendbc
`bp-opendbc` commit that has it: when nothing else conflicts the job builds that merge on `sync/resolve-bp-sunnypilot`
and opens a resolve PR. A real conflict waits for a maintainer, who pushes a resolve to the same branch; the job never
rebuilds or merges a branch that carries someone's commits. A PR the job may merge merges on green unless the review's
first line is "Do not merge" (or the review is missing and files overlap).
usage: bp_sync.py sync | request | review-prompt <prompt file> | finish [<review file>]   (env: see upstream-sync.yml)"""
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

REPO = os.environ.get("GITHUB_REPOSITORY", "ford-op/bp-sunnypilot")
UPSTREAM_URL = "https://github.com/sunnypilot/sunnypilot.git"
MIRROR, INTEGRATION, RESOLVE = "sunnypilot-clean", "bp-sunnypilot", "sync/resolve-bp-sunnypilot"
OPENDBC, OPENDBC_BRANCH, LIBRARY = "ford-op/opendbc", "bp-opendbc", "BluePilotDev/bluepilot-lateral"
# required checks, mirrored from branch protection (the App can't read protection; keep in sync if that list changes)
REQUIRED = ("build release", "static analysis", "unit tests", "process replay", "install smoke")
BOT_LOGIN = "bluepilot-sync[bot]"
BOT_EMAIL = "348581487+bluepilot-sync[bot]@users.noreply.github.com"
BOT = ["-c", f"user.name={BOT_LOGIN}", "-c", f"user.email={BOT_EMAIL}"]
GOOD, LOOK, STOP = "✅ Good to merge", "⚠️ Needs a look:", "❌ Do not merge:"  # the review's verdicts, as its first line starts
REQUEST = "@bluepilot-sync review"
HOLD, CONFLICT = "sync-hold", "sync-conflict"
MARK = "<!-- sync-review"


class Git:
  def __init__(self, cwd):
    self.cwd = Path(cwd)

  def __call__(self, *args: str, env: dict | None = None) -> str:
    return subprocess.run(["git", *args], cwd=self.cwd, check=True, stdout=subprocess.PIPE, text=True, env=env).stdout.strip()

  def ok(self, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=self.cwd, capture_output=True).returncode == 0

  def is_ancestor(self, a: str, b: str) -> bool:
    return self.ok("merge-base", "--is-ancestor", a, b)


def merge_tree(git: Git, ours: str, theirs: str) -> tuple[str, list[str]]:
  """The merged tree and the conflicted paths, without touching a work tree or index."""
  out = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs],
                       cwd=git.cwd, capture_output=True, text=True)
  lines = out.stdout.split("\n")
  # exit 1 means conflicts or an error; only a real result starts with the merged tree's ID
  if out.returncode not in (0, 1) or len(lines[0]) != 40:
    raise RuntimeError(f"merge-tree {ours} {theirs} failed: {out.stderr}")
  return lines[0], [line for line in lines[1:] if line]


def pin_moved(git: Git, integration: str, up: str) -> bool:
  """sunnypilot moved its opendbc pin since the merge base: opendbc_repo then needs the job's (or a person's) resolve."""
  base = git("merge-base", integration, up)
  return git("rev-parse", f"{up}:opendbc_repo") != git("rev-parse", f"{base}:opendbc_repo")


def hand_commits(git: Git, branch: str, integration: str, up: str) -> list[str]:
  """Commits on the resolve branch that neither bp-sunnypilot nor the mirror has and the job didn't make."""
  out = git("log", "--format=%H %ce", branch, "--not", integration, up)
  return [line.split()[0] for line in out.splitlines() if line.split()[1] != BOT_EMAIL]


@dataclass
class Plan:
  conflicts: list[str] = field(default_factory=list)  # merging U into I, opendbc_repo included
  resolve: bool = False  # the job resolves opendbc_repo on RESOLVE: commit is that branch's head
  commit: str = ""
  hand: bool = False  # RESOLVE carries someone's commits: the job leaves it alone
  behind: int = 0  # mirror commits a hand resolve doesn't have yet


def plan(git: Git, integration: str, up: str, target: str | None, branch: str | None) -> Plan:
  """Merge U into I. target: the bp-opendbc commit with sunnypilot's pin (None while bp-opendbc lacks it); branch: RESOLVE's head."""
  tree, conflicts = merge_tree(git, integration, up)
  if branch and hand_commits(git, branch, integration, up):
    return Plan(conflicts, hand=True, behind=int(git("rev-list", "--count", f"{branch}..{up}")))
  if not (target and pin_moved(git, integration, up) and set(conflicts) <= {"opendbc_repo"}):
    return Plan(conflicts)
  if branch and git.is_ancestor(integration, branch) and git.is_ancestor(up, branch):
    return Plan(conflicts, resolve=True, commit=branch)
  with tempfile.TemporaryDirectory() as tmp:
    env = {**os.environ, "GIT_INDEX_FILE": os.path.join(tmp, "index")}
    git("read-tree", tree, env=env)
    git("update-index", "--cacheinfo", f"160000,{target},opendbc_repo", env=env)
    tree = git("write-tree", env=env)
  # the previous resolve is an extra parent, so the branch only fast-forwards
  parents = ["-p", integration, "-p", up] + (["-p", branch] if branch else [])
  commit = git(*BOT, "commit-tree", tree, *parents, "-m", f"Merge sunnypilot master {up[:8]}; opendbc_repo to {OPENDBC} {target[:8]}",
               "-m", f"sunnypilot moved its opendbc pin. opendbc_repo moves to the {OPENDBC} {OPENDBC_BRANCH} commit that has it. "
               + "Built by the nightly sync job (ford-op/bp-sunnypilot#76).")
  return Plan(conflicts, resolve=True, commit=commit)


def first_line(text: str) -> str:
  """A review's first line, after the job's marker."""
  return next((line.strip() for line in text.splitlines() if line.strip() and not line.startswith(MARK)), "")


def hold_reason(overlap: bool, review: str | None) -> str:
  """Why a PR the job may merge waits for a person, or "" to merge on green. review: the review of the PR's current head and
  base, None when none was posted. A review without one of the three verdicts counts as missing."""
  line = first_line(review or "")
  if line.startswith(STOP):
    return "the review says do not merge"
  if overlap and not line.startswith((GOOD, LOOK)):
    return "the review of the files both sides changed is missing"
  return ""


def request_allowed(body: str, permission: str, pr: dict) -> bool:
  """A review request counts only as the exact comment, from someone with write access, on this repo's open sync or resolve PR."""
  return (body.strip() == REQUEST and permission in ("admin", "maintain", "write") and pr.get("state") == "OPEN"
          and pr.get("baseRefName") == INTEGRATION and pr.get("headRefName") in (MIRROR, RESOLVE)
          and pr.get("isCrossRepository") is False)


def overlap(git: Git, base: str, up: str, integration: str) -> list[str]:
  """Files both sides changed since the merge base (opendbc_repo is the job's to resolve)."""
  def changed(c: str) -> set[str]:
    return set(git("diff", "--no-renames", "--name-only", base, c).splitlines())
  return sorted((changed(up) & changed(integration)) - {"opendbc_repo"})


def review_inputs(git: Git, integration: str, up: str, resolved: str = "") -> dict:
  """What the review reads: the merge of U into I, and the resolve's result when the PR is a resolve."""
  base = git("merge-base", integration, up)
  conflicts = merge_tree(git, integration, up)[1]
  both = overlap(git, base, up, integration)
  return {"base": base, "up": up, "integration": integration, "resolved": resolved, "conflicts": conflicts,
          "overlap": both, "files": sorted(set(conflicts) | set(both))}


def files(paths: list[str]) -> str:
  return ", ".join(f"`{p}`" for p in paths)


def count(n: int) -> str:
  return "1 file" if n == 1 else f"{n} files"


@dataclass
class Summary:
  up: str
  base: str
  commits: list[str]  # "<short sha> <subject>", newest first, at most 200
  total: int
  ready: str  # "yes", "no" or "unknown": bp-opendbc contains sunnypilot's opendbc pin
  upstream_opendbc: str
  lateral: str  # the bp-lateral row
  conflicts: list[str]
  target: str  # the bp-opendbc commit with sunnypilot's pin that opendbc_repo moves to ("" = none found, or no move)
  overlap: list[str]
  firmware: list[str]  # panda safety sources (not tests) the opendbc_repo move changes
  lib_old: str  # the library pointer before and after the move
  lib_new: str
  resolved: bool = False  # the job resolved opendbc_repo on RESOLVE
  resolve_pr: str = ""  # the open resolve PR, on the sync PR's body
  hand: bool = False  # RESOLVE carries someone's commits
  behind: int = 0
  merge: bool = False  # the job merges this PR on green


def pr_body(s: Summary) -> str:
  pin = f"`{s.upstream_opendbc[:8]}`"
  rows = [{"yes": f"| ✅ | opendbc | {OPENDBC} `{OPENDBC_BRANCH}` contains sunnypilot's pin {pin} |",
           "no": f"| ❌ | opendbc | {OPENDBC} `{OPENDBC_BRANCH}` doesn't contain sunnypilot's pin {pin} yet: the job waits for the "
                 + f"{OPENDBC} sync that brings it in |"}.get(s.ready, "| ⚠️ | opendbc | unknown: the compare API failed (see the job log) |"),
          s.lateral]
  others = [c for c in s.conflicts if c != "opendbc_repo"]
  if others:
    rows.append(f"| ❌ | Conflicts | {count(len(others))}, listed below: resolve them by hand on `{RESOLVE}` (how: below) |")
  elif s.resolved and s.conflicts:
    rows.append("| ✅ | Conflicts | `opendbc_repo`, resolved by the job (see bp-lateral) |")
  elif s.conflicts:
    rows.append("| ⚠️ | Conflicts | `opendbc_repo` only: the job resolves it once the opendbc row is ✅ |")
  else:
    rows.append("| ✅ | Conflicts | none |")
  rows.append(f"| ⚠️ | Overlap | {count(len(s.overlap))} both sides changed, listed below: the review comment looks at each |"
              if s.overlap else "| ✅ | Overlap | none |")
  if s.resolved:
    if "opendbc/safety/modes/ford.h" in s.firmware:
      rows.append(f"| ⚠️ | Panda firmware | Ford safety changes ({files(s.firmware)}) |")
    elif s.firmware:
      rows.append(f"| ✅ | Panda firmware | upstream safety changes only ({files(s.firmware)}) |")
    else:
      rows.append("| ✅ | Panda firmware | unchanged |")
    rows.append(f"| ✅ | Library | unchanged at `{s.lib_old[:8]}` |" if s.lib_old == s.lib_new
                else f"| ⚠️ | Library | moves `{s.lib_old[:8]}` → `{s.lib_new[:8]}` |")
  top = []
  if s.resolve_pr:
    top.append(f"Resolved in #{s.resolve_pr}: merge that one (a merge commit); this PR closes as merged with it.")
  if s.hand:
    if s.behind:
      top.append(f"`{RESOLVE}` is a hand resolve {s.behind} commits behind `{MIRROR}`. The job leaves it alone and never merges "
                 + "it; it stays mergeable, and what it lacks comes in the next sync.")
    if not s.resolve_pr:
      top.append(f"`{RESOLVE}` carries someone's commits and has no open PR: open one into `{INTEGRATION}`, or delete the branch "
                 + "so the job can build the resolve.")
  if s.merge:
    top.append("The job merges this with a merge commit once the required checks pass, unless the review's first line is "
               + '"Do not merge" (or the review is missing and files both sides changed). Files both sides changed are listed and '
               + "reviewed; they don't hold the merge.")
  how = []
  if others:
    point = f"git update-index --cacheinfo 160000,{s.target},opendbc_repo" if s.target else \
      f"# point opendbc_repo at the {OPENDBC} {OPENDBC_BRANCH} commit that contains {s.upstream_opendbc[:8]}"
    how = ["", "### How to resolve", "```sh",
           f"git fetch origin && git checkout -B {RESOLVE} origin/{INTEGRATION}",
           f"git merge --no-ff origin/{MIRROR}  # with GIT_LFS_SKIP_SMUDGE=1", point,
           "# fix the conflicted files and git add them, then:", "git commit",
           f"git push origin {RESOLVE}  # then open a PR from it into {INTEGRATION}", "```"]
  more = [f"…and {s.total - len(s.commits)} more"] if s.total > len(s.commits) else []
  fence = "`" * max(3, 1 + max((len(run) for c in s.commits for run in re.findall("`+", c)), default=0))  # outgrows any backticks in them
  return "\n".join([
    f"❌ **Merge commit only: never squash or rebase, and don't delete `{MIRROR}`.** A squash or rebase leaves upstream's commits "
    + f"out of `{INTEGRATION}` (the sync merge check opens an issue if that happens).",
    "", *[line for t in top for line in (t, "")],
    f"Automated nightly sync of sunnypilot `master` into `{INTEGRATION}` (ford-op/bp-sunnypilot#76). "
    + f"Upstream `{s.base[:8]}..{s.up[:8]}`, {s.total} commits.",
    "", "| | Check | Result |", "|---|---|---|", *rows,
    *how,
    # in a code block: GitHub acts on neither "Fixes #N" nor @mentions in upstream's subjects there
    "", "### Upstream commits", f"{fence}text", *s.commits, *more, fence,
    *(["", "### Conflicts", *[f"- {c}" for c in s.conflicts]] if s.conflicts else []),
    *(["", "### Files both sides changed", *[f"- {f}" for f in s.overlap]] if s.overlap else []),
    "",
  ])


# --- the job: everything below talks to GitHub ---

def gh(*args: str, check: bool = True) -> str:
  return subprocess.run(["gh", *args], check=check, stdout=subprocess.PIPE, text=True).stdout.strip()


def gh_api(path: str, query: str) -> tuple[str, bool]:
  """(the answer, ok); a 404 is ("", True): the thing isn't there. Any other failure is ("", False), logged."""
  out = subprocess.run(["gh", "api", path, "-q", query], capture_output=True, text=True)
  if out.returncode == 0:
    return out.stdout.strip(), True
  if "HTTP 404" in out.stderr:
    return "", True
  print(out.stderr, file=sys.stderr)
  return "", False


def push_url() -> str:
  return f"https://x-access-token:{os.environ['GH_TOKEN']}@github.com/{REPO}.git"


def output(**values: object) -> None:
  """Step outputs, each with its own random delimiter: a value (a file name, say) can't end it and forge another output."""
  with open(os.environ.get("GITHUB_OUTPUT", "/dev/stdout"), "a") as f:
    for key, value in values.items():
      delimiter = secrets.token_hex(16)
      if delimiter in str(value):
        raise ValueError(f"output {key} holds its delimiter")
      f.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


def remote_branch(git: Git, branch: str) -> str | None:
  """Fetch a branch of this repo if it exists; its head."""
  ref = f"refs/heads/{branch}"
  # ls-remote matches the end of a ref name: only the exact name counts
  if not any(line.split("\t")[1] == ref for line in git("ls-remote", "origin", ref).splitlines()):
    return None
  git("fetch", "-q", "--no-tags", "origin", f"+{ref}:refs/remotes/origin/{branch}")
  return git("rev-parse", f"origin/{branch}")


def open_pr(head: str) -> str:
  """The open PR from this repo's own branch into the integration branch (never a fork's branch with the same name)."""
  return gh("pr", "list", "-R", REPO, "--head", head, "--base", INTEGRATION, "--state", "open", "--json", "number,isCrossRepository",
            "-q", "map(select(.isCrossRepository | not)) | .[0].number // empty")


def upsert_pr(head: str, title: str, body: str) -> str:
  pr = open_pr(head)
  if pr:
    gh("pr", "edit", pr, "-R", REPO, "--body", body)
    return pr
  return gh("pr", "create", "-R", REPO, "--head", head, "--base", INTEGRATION, "--title", title, "--body", body).rsplit("/", 1)[-1]


def set_label(pr: str, label: str, on: bool) -> None:
  """A PR that waits for a person carries the label and is assigned to SYNC_ASSIGNEES; the label goes when it no longer waits."""
  has = label in gh("pr", "view", pr, "-R", REPO, "--json", "labels", "-q", ".labels[].name").splitlines()
  if on and not has:
    gh("label", "create", label, "-R", REPO, "--force", "--color", "D93F0B",
       "--description", "A sync PR that waits for a maintainer (ford-op/bp-sunnypilot#76)")
    who = [a.strip() for a in os.environ.get("SYNC_ASSIGNEES", "").split(",") if a.strip()]
    gh("pr", "edit", pr, "-R", REPO, "--add-label", label, *[a for w in who for a in ("--add-assignee", w)])
  elif has and not on:
    gh("pr", "edit", pr, "-R", REPO, "--remove-label", label)


def marker(head: str, integration: str) -> str:
  """A review belongs to the PR's head AND the base it was read against."""
  return f"{MARK} {head} {integration} -->"


def bot_reviews(pr: str) -> list[dict]:
  """The App's own review comments: anyone can comment, and a forged one must neither stand in for a review nor block one."""
  out = gh("api", f"repos/{REPO}/issues/{pr}/comments", "--paginate", "-q", ".[] | @json")
  return [c for c in map(json.loads, out.splitlines()) if c["user"]["login"] == BOT_LOGIN and c["body"].startswith(MARK)]


def review_of(pr: str, head: str, integration: str) -> str | None:
  return next((c["body"] for c in bot_reviews(pr) if c["body"].startswith(marker(head, integration))), None)


def wait_checks(pr: str, head: str, minutes: int = 40) -> str:
  """"pass", "fail" or "timeout". Skipped counts as passed, as in branch protection; canceled as still pending."""
  for _ in range(minutes * 3):
    # only trust checks for the new head: right after a push the PR can still show the old one's
    if gh("pr", "view", pr, "-R", REPO, "--json", "headRefOid", "-q", ".headRefOid", check=False) == head:
      out = gh("pr", "checks", pr, "-R", REPO, "--json", "name,bucket,event", check=False)  # exits non-zero while pending
      checks = [c for c in json.loads(out or "[]") if c["name"] in REQUIRED and c["event"] == "pull_request"]
      if any(c["bucket"] == "fail" for c in checks):
        return "fail"
      # a name passes only when every run with it has: GitHub refuses the merge while either copy runs
      if all(any(c["name"] == n for c in checks) and all(c["bucket"] in ("pass", "skipping") for c in checks if c["name"] == n)
             for n in REQUIRED):
        return "pass"
    time.sleep(20)
  return "timeout"


def fast_forward_mirror(git: Git, up: str) -> bool:
  """Move the mirror to upstream, or open (or refresh) the "not a mirror" issue and say no. The job never force-pushes."""
  mirror = remote_branch(git, MIRROR)
  if mirror == up:
    return True
  if mirror and not git.is_ancestor(mirror, up):
    title = f"{MIRROR} is not a mirror"
    body = "\n".join([f"The nightly sync stopped: `{MIRROR}` is not a fast-forward of sunnypilot `master` ({up}).", "",
                      f"Commits on `{MIRROR}` that upstream doesn't have:", "```",
                      git("log", "--format=%h %ad %an | %s", "--date=short", f"{up}..{mirror}"), "```",
                      f"Fix `{MIRROR}` by hand (it may only ever equal upstream), then re-run the job. The job never force-pushes."])
    num = gh("issue", "list", "-R", REPO, "--state", "open", "--search", f'in:title "{title}"', "--json", "number,title",
             "-q", f"map(select(.title == {json.dumps(title)})) | .[0].number // empty")
    if num:
      gh("issue", "edit", num, "-R", REPO, "--body", body)
    else:
      gh("issue", "create", "-R", REPO, "--title", title, "--body", body)
    print(f"::error::{MIRROR} is not a fast-forward of upstream; see the issue")
    return False
  git("push", "-q", "--no-verify", push_url(), f"{up}:refs/heads/{MIRROR}")
  return True


def opendbc_target(git: Git, p: str, ours: str) -> str:
  """The bp-opendbc commit with sunnypilot's pin P: this repo's current pin when it already has P (never move it back), else the
  earliest bp-opendbc commit with P (the ford-op/opendbc sync merge, never bp-opendbc's head, so a sync carries no library
  bump). "" when bp-opendbc doesn't have it."""
  # ford-op/opendbc's history with trees but no file contents: enough for ancestry and the diffs below
  git("fetch", "-q", "--no-tags", "--filter=blob:none", f"https://github.com/{OPENDBC}.git", OPENDBC_BRANCH)
  if git.is_ancestor(p, ours):
    return ours
  target = ""
  for c in git("rev-list", "--first-parent", "FETCH_HEAD").splitlines():
    if not git.is_ancestor(p, c):
      break
    target = c
  return target


def lateral_row(odbc: str, what: str) -> str:
  """The bp-lateral row: the library an opendbc_repo commit carries, against the library's latest release (information only)."""
  lib, ok = gh_api(f"repos/{OPENDBC}/contents/opendbc/bluepilot_lateral?ref={odbc}", ".sha")
  if not ok:
    return f"| ⚠️ | bp-lateral | {what}; reading the library pointer failed (see the job log) |"
  if not lib:
    return f"| ❌ | bp-lateral | {what}, but `{odbc[:8]}` has no library at `opendbc/bluepilot_lateral` |"
  release, ok1 = gh_api(f"repos/{LIBRARY}/branches/release", ".commit.sha")
  tag, ok2 = gh_api(f"repos/{LIBRARY}/releases/latest", ".tag_name")
  if not (ok1 and ok2 and release):
    return f"| ⚠️ | bp-lateral | {what} (library `{lib[:8]}`); reading the latest release failed (see the job log) |"
  if lib == release:
    return f"| ✅ | bp-lateral | {what}, with the library at `{tag}`, the latest release |"
  return f"| ⚠️ | bp-lateral | {what}, but its library `{lib[:8]}` isn't the latest release `{tag}` (`{release[:8]}`): the release job's bump PR brings it |"


def sync() -> int:
  """The nightly run: fast-forward the mirror, keep the sync PR (and the job's resolve PR) current, ask for a review, and hand
  the PR the job may merge to the merge step."""
  git = Git(".")
  integration = remote_branch(git, INTEGRATION)
  assert integration
  git("fetch", "-q", "--no-tags", UPSTREAM_URL, "master")
  up = git("rev-parse", "FETCH_HEAD")
  if not fast_forward_mirror(git, up):
    return 1
  branch = remote_branch(git, RESOLVE)
  if branch and git.is_ancestor(branch, integration) and not open_pr(RESOLVE):
    gh("api", "-X", "DELETE", f"repos/{REPO}/git/refs/heads/{RESOLVE}")  # its PR merged, by the job or by hand
    print(f"deleted {RESOLVE}: {INTEGRATION} has it")
    branch = None
  if git.is_ancestor(up, integration):
    print(f"{INTEGRATION} already contains upstream {up}")
    return 0

  p, ours = git("rev-parse", f"{up}:opendbc_repo"), git("rev-parse", f"{integration}:opendbc_repo")
  status, ok = gh_api(f"repos/{OPENDBC}/compare/{p}...{OPENDBC_BRANCH}", ".status")  # a 404: ford-op/opendbc lacks the commit
  ready = "unknown" if not ok else "yes" if status in ("ahead", "identical") else "no"
  moved = pin_moved(git, integration, up)
  target = opendbc_target(git, p, ours) if moved and ready == "yes" else ""
  pl = plan(git, integration, up, target or None, branch)
  inputs = review_inputs(git, integration, up)
  if pl.resolve and pl.commit != branch:
    git("push", "-q", "--no-verify", push_url(), f"{pl.commit}:refs/heads/{RESOLVE}")  # a fast-forward: plan keeps the old head as a parent

  if pl.resolve:
    what = (f"`opendbc_repo` stays at `{target[:8]}`, which already has sunnypilot's pin `{p[:8]}`" if target == ours else
            f"`opendbc_repo` → `{target[:8]}`, the {OPENDBC} sync merge that brought in sunnypilot's pin `{p[:8]}`")
    lateral = lateral_row(target, what)
  elif "opendbc_repo" in pl.conflicts or moved:
    lateral = (f"| ❌ | bp-lateral | sunnypilot moved its opendbc pin to `{p[:8]}`: `opendbc_repo` has to point at the {OPENDBC} "
               + f"`{OPENDBC_BRANCH}` commit that contains it{f' (`{target[:8]}`)' if target else ''}, or BluePilot's library drops out |")
  else:
    lateral = lateral_row(ours, f"the merge keeps `opendbc_repo` at `{ours[:8]}`")

  firmware, lib_old, lib_new = [], "", ""
  if pl.resolve:
    firmware = [f for f in git("diff", "--name-only", ours, target, "--", "opendbc/safety").splitlines() if "/tests/" not in f]
    lib_old, lib_new = (git("rev-parse", f"{c}:opendbc/bluepilot_lateral") for c in (ours, target))
  sync_merges = not pl.hand and not pl.conflicts and not moved and ready == "yes" and not lateral.startswith("| ❌")
  summary = Summary(up=up, base=inputs["base"], commits=git("log", "-n", "200", "--format=%h %s", f"{integration}..{up}").splitlines(),
                    total=int(git("rev-list", "--count", f"{integration}..{up}")), ready=ready, upstream_opendbc=p, lateral=lateral,
                    conflicts=pl.conflicts, target=target, overlap=inputs["overlap"], firmware=firmware, lib_old=lib_old,
                    lib_new=lib_new, resolved=pl.resolve, hand=pl.hand, behind=pl.behind)

  resolve_pr = open_pr(RESOLVE) if branch or pl.resolve else ""
  if pl.resolve:
    resolve_pr = upsert_pr(RESOLVE, f"sync: sunnypilot master → {INTEGRATION} (opendbc_repo resolved)",
                           pr_body(replace(summary, merge=True)))
  elif pl.hand and resolve_pr and pl.behind:
    note = (f"<!-- sync-behind -->\nThis hand resolve is {pl.behind} commits behind `{MIRROR}` (`{up[:8]}`). The sync job leaves it "
            + "alone and never merges it: it stays mergeable (a merge commit), and what it lacks comes in the next sync.")
    old = [c["id"] for c in map(json.loads, gh("api", f"repos/{REPO}/issues/{resolve_pr}/comments", "--paginate", "-q", ".[] | @json").splitlines())
           if c["user"]["login"] == BOT_LOGIN and c["body"].startswith("<!-- sync-behind -->")]
    if old:
      gh("api", "-X", "PATCH", f"repos/{REPO}/issues/comments/{old[0]}", "-f", f"body={note}")
    else:
      gh("pr", "comment", resolve_pr, "-R", REPO, "--body", note)
  elif resolve_pr and not pl.hand and any(c != "opendbc_repo" for c in pl.conflicts):  # not on a failed API read
    gh("pr", "edit", resolve_pr, "-R", REPO, "--body",
       f"Superseded: the job can't resolve the latest sync on its own (the sync PR says why). Resolve it by hand on `{RESOLVE}` "
       + f"(merge `{MIRROR}` into it, fix the conflicts, push): the job then leaves the branch to you.")
    resolve_pr = ""
  sync_pr = upsert_pr(MIRROR, f"sync: sunnypilot master → {INTEGRATION}",
                      pr_body(replace(summary, resolve_pr=resolve_pr, merge=sync_merges)))
  set_label(sync_pr, CONFLICT, any(c != "opendbc_repo" for c in pl.conflicts))
  print(f"sync PR #{sync_pr}" + (f", resolve PR #{resolve_pr}" if resolve_pr else ""))

  # the PR the job may merge, and the one the review goes on
  if pl.resolve:
    on, head = resolve_pr, pl.commit
    output(pr=on, head=head, integration=integration, overlap="yes" if inputs["overlap"] else "")
  elif sync_merges:
    on, head = sync_pr, up
    output(pr=on, head=head, integration=integration, overlap="yes" if inputs["overlap"] else "")
  else:
    on, head = sync_pr, up
  if pl.hand and resolve_pr and branch:
    if not bot_reviews(resolve_pr):  # a hand resolve is reviewed once, when the job first sees its PR
      merged_up = git("merge-base", branch, up)  # the mirror commit it merged
      output(review=json.dumps({"on": resolve_pr, "head": branch, **review_inputs(git, integration, merged_up, resolved=branch)}))
  elif (pl.conflicts or inputs["overlap"] or moved) and review_of(on, head, integration) is None:
    output(review=json.dumps({"on": on, "head": head, **review_inputs(git, integration, up, resolved=pl.commit)}))
  return 0


def request() -> int:
  """`@bluepilot-sync review` on the sync PR or a resolve PR: react, and hand the review job the PR as it stands now (its head
  merged with the current base). Never merges anything. A comment from anyone else, or on another PR, does nothing."""
  event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
  comment, issue = event["comment"], event["issue"]
  if "pull_request" not in issue or comment["body"].strip() != REQUEST:
    print("not a review request")
    return 0
  num = str(issue["number"])
  permission, _ = gh_api(f"repos/{REPO}/collaborators/{comment['user']['login']}/permission", ".permission")
  view = json.loads(gh("pr", "view", num, "-R", REPO, "--json", "baseRefName,headRefName,isCrossRepository,state,headRefOid"))
  if not request_allowed(comment["body"], permission, view):
    print(f"ignored: #{num} isn't this repo's open sync or resolve PR, or {comment['user']['login']} can't write here")
    return 0
  gh("api", "-X", "POST", f"repos/{REPO}/issues/comments/{comment['id']}/reactions", "-f", "content=eyes")
  git = Git(".")
  integration, mirror = remote_branch(git, INTEGRATION), remote_branch(git, MIRROR)
  head = remote_branch(git, view["headRefName"])
  assert integration and mirror and head
  resolve = view["headRefName"] == RESOLVE
  up = git("merge-base", head, mirror) if resolve else head  # a resolve: the mirror commit it merged
  output(review=json.dumps({"on": num, "head": head, **review_inputs(git, integration, up, resolved=head if resolve else "")}))
  return 0


def review_prompt(path: str) -> str:
  """The review's prompt: the prompt file and the inputs the sync step handed over (REVIEW)."""
  r = json.loads(os.environ["REVIEW"])
  lines = [Path(path).read_text(), "", "## Inputs", f"- BASE: {r['base']}", f"- UPSTREAM: {r['up']}", f"- INTEGRATION: {r['integration']}"]
  if r["resolved"]:
    lines.append(f"- RESOLVED: {r['resolved']} (this PR is a resolve: review the resolved result)")
  lines += [f"- Files that conflict in the plain merge: {', '.join(r['conflicts']) or 'none'}",
            "- Files to review:", *[f"  - {f}" for f in r["files"] or ["opendbc_repo"]], ""]
  return "\n".join(lines)


def post(path: str) -> int:
  """Post the review job's text on the PR it was asked for, replacing the App's earlier review comments there."""
  r = json.loads(os.environ["REVIEW"])
  on, head, integration = str(r["on"]), str(r["head"]), str(r["integration"])
  if not (on.isdigit() and len(head) == 40 and len(integration) == 40):
    sys.exit("::error::malformed review inputs")
  text = Path(path).read_text().strip()
  if not text:
    sys.exit("::error::the review came back empty")
  old = bot_reviews(on)
  gh("pr", "comment", on, "-R", REPO, "--body", f"{marker(head, integration)}\n{text}")
  for c in old:
    gh("api", "-X", "DELETE", f"repos/{REPO}/issues/comments/{c['id']}")
  return 0


def merge() -> int:
  """Merge the PR the sync step picked on green, unless the review holds it (sync-hold). Deletes the resolve branch after."""
  pr, head, integration, has_overlap = os.environ["PR"], os.environ["HEAD"], os.environ["INTEGRATION"], os.environ["OVERLAP"] == "yes"
  view = json.loads(gh("pr", "view", pr, "-R", REPO, "--json", "headRefName,baseRefName,isCrossRepository,state"))
  if not (view["headRefName"] in (MIRROR, RESOLVE) and view["baseRefName"] == INTEGRATION and not view["isCrossRepository"]
          and view["state"] == "OPEN"):
    sys.exit(f"::error::#{pr} isn't this repo's open sync or resolve PR: {view}")
  why = hold_reason(has_overlap, review_of(pr, head, integration))
  set_label(pr, HOLD, bool(why))
  if why:
    print(f"::notice::#{pr} is held: {why}. Merge it by hand with a merge commit, or ask for a fresh review.")
    return 0
  result = wait_checks(pr, head)
  if result != "pass":
    print(f"::warning::#{pr} stays open: " + ("a required check failed" if result == "fail" else "the required checks didn't finish in 40 minutes"))
    return 0
  # the job's own message: GitHub's default would add co-authors. Only the head the table describes.
  gh("pr", "merge", pr, "-R", REPO, "--merge", "--match-head-commit", head, "--subject", f"Merge sunnypilot master into {INTEGRATION} (#{pr})",
     "--body", "Merged on green by the nightly sync job (ford-op/bp-sunnypilot#76).")
  if view["headRefName"] == RESOLVE:  # the mirror is never deleted
    gh("api", "-X", "DELETE", f"repos/{REPO}/git/refs/heads/{RESOLVE}")
  print(f"merged #{pr} at {head}")
  return 0


def main(argv: list[str]) -> int:
  if argv[1] == "review-prompt":
    print(review_prompt(argv[2]))
    return 0
  if argv[1] == "post":
    return post(argv[2])
  return {"sync": sync, "request": request, "merge": merge}[argv[1]]()


if __name__ == "__main__":
  sys.exit(main(sys.argv))
