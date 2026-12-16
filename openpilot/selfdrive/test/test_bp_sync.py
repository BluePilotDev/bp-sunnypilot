"""BluePilot: the upstream sync job's decisions (.github/bp_sync.py, ford-op/bp-sunnypilot#76), run against throwaway git repos."""
import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / ".github" / "bp_sync.py"
spec = importlib.util.spec_from_file_location("bp_sync", SCRIPT)
assert spec and spec.loader
bp_sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bp_sync)

PIN_OLD, PIN_UP, PIN_OURS, TARGET = ("1" * 40), ("2" * 40), ("3" * 40), ("4" * 40)
PERSON = {"GIT_COMMITTER_NAME": "a maintainer", "GIT_COMMITTER_EMAIL": "someone@example.com"}


class Repo:
  """A bare repo built with plumbing only: every commit is a tree of small files plus the opendbc_repo gitlink."""
  def __init__(self, path: str):
    self.git = bp_sync.Git(path)
    subprocess.run(["git", "init", "-q", "--bare", path], check=True)

  def commit(self, parents: list[str], files: dict[str, str], pin: str, committer: dict | None = None) -> str:
    with tempfile.TemporaryDirectory() as tmp:
      env = {**os.environ, "GIT_INDEX_FILE": os.path.join(tmp, "index"), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             **(committer or {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})}
      if parents:
        self.git("read-tree", parents[0], env=env)
      for name, text in files.items():
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.git.cwd, input=text, text=True,
                              check=True, stdout=subprocess.PIPE).stdout.strip()
        self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
      self.git("update-index", "--add", "--cacheinfo", f"160000,{pin},opendbc_repo", env=env)
      tree = self.git("write-tree", env=env)
      return self.git("commit-tree", tree, *[a for p in parents for a in ("-p", p)], "-m", "c", env=env)


class TestPlan(unittest.TestCase):
  """bp-sunnypilot (I) and the mirror (U) both start from S; the job merges U into I."""
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.r = Repo(tmp.name)
    self.git = self.r.git
    self.s = self.r.commit([], {"shared.py": "a\n", "bp.py": "bp\n"}, PIN_OLD)

  def test_clean_sync_is_the_sync_pr_itself(self):
    i = self.r.commit([self.s], {"bp.py": "bp 2\n"}, PIN_OLD)
    u = self.r.commit([self.s], {"up.py": "up\n"}, PIN_OLD)
    pl = bp_sync.plan(self.git, i, u, None, None)
    self.assertEqual((pl.conflicts, pl.resolve, pl.commit, pl.hand), ([], False, "", False))

  def test_pin_only_conflict_is_resolved_by_the_job(self):
    i = self.r.commit([self.s], {"bp.py": "bp 2\n"}, PIN_OURS)
    u = self.r.commit([self.s], {"up.py": "up\n"}, PIN_UP)
    pl = bp_sync.plan(self.git, i, u, TARGET, None)
    self.assertTrue(pl.resolve)
    self.assertEqual(pl.conflicts, ["opendbc_repo"])
    self.assertEqual(self.git("rev-parse", f"{pl.commit}:opendbc_repo"), TARGET)
    self.assertEqual(self.git("rev-parse", f"{pl.commit}^1", f"{pl.commit}^2").split(), [i, u])
    self.assertEqual(self.git("log", "-1", "--format=%ce", pl.commit), bp_sync.BOT_EMAIL)

  def test_upstream_moving_the_pin_alone_is_resolved_too(self):
    # git takes upstream's pointer without a conflict, which would drop BluePilot's library
    i = self.r.commit([self.s], {"bp.py": "bp 2\n"}, PIN_OLD)
    u = self.r.commit([self.s], {"up.py": "up\n"}, PIN_UP)
    pl = bp_sync.plan(self.git, i, u, TARGET, None)
    self.assertTrue(pl.resolve)
    self.assertEqual(self.git("rev-parse", f"{pl.commit}:opendbc_repo"), TARGET)

  def test_pin_move_waits_while_bp_opendbc_lacks_the_pin(self):
    i = self.r.commit([self.s], {"bp.py": "bp 2\n"}, PIN_OURS)
    u = self.r.commit([self.s], {"up.py": "up\n"}, PIN_UP)
    pl = bp_sync.plan(self.git, i, u, None, None)
    self.assertEqual((pl.resolve, pl.commit), (False, ""))

  def test_real_conflict_is_left_to_a_person(self):
    i = self.r.commit([self.s], {"shared.py": "bp\n"}, PIN_OURS)
    u = self.r.commit([self.s], {"shared.py": "up\n"}, PIN_UP)
    pl = bp_sync.plan(self.git, i, u, TARGET, None)
    self.assertEqual(sorted(pl.conflicts), ["opendbc_repo", "shared.py"])
    self.assertEqual((pl.resolve, pl.commit), (False, ""))

  def _job_resolve(self):
    i = self.r.commit([self.s], {"bp.py": "bp 2\n"}, PIN_OURS)
    u1 = self.r.commit([self.s], {"up.py": "up\n"}, PIN_UP)
    return i, u1, bp_sync.plan(self.git, i, u1, TARGET, None).commit

  def test_open_resolve_with_nothing_new_is_left_as_is(self):
    i, u1, r1 = self._job_resolve()
    pl = bp_sync.plan(self.git, i, u1, TARGET, r1)
    self.assertEqual((pl.resolve, pl.commit, pl.hand), (True, r1, False))

  def test_update_while_open_rebuilds_the_job_branch_forward(self):
    i, u1, r1 = self._job_resolve()
    u2 = self.r.commit([u1], {"up.py": "up 2\n"}, PIN_UP)
    pl = bp_sync.plan(self.git, i, u2, TARGET, r1)
    self.assertTrue(pl.resolve)
    self.assertTrue(self.git.is_ancestor(r1, pl.commit))  # a fast-forward: no force push
    self.assertTrue(self.git.is_ancestor(u2, pl.commit))
    self.assertEqual(self.git("rev-parse", f"{pl.commit}:opendbc_repo"), TARGET)

  def test_stale_hand_resolve_is_never_rebuilt(self):
    i, u1, r1 = self._job_resolve()
    hand = self.r.commit([r1], {"bp.py": "fixed by hand\n"}, TARGET, committer=PERSON)
    u2 = self.r.commit([u1], {"up.py": "up 2\n"}, PIN_UP)
    u3 = self.r.commit([u2], {"up.py": "up 3\n"}, PIN_UP)
    pl = bp_sync.plan(self.git, i, u3, TARGET, hand)
    self.assertEqual((pl.hand, pl.behind, pl.resolve, pl.commit), (True, 2, False, ""))

  def test_hand_resolve_of_a_real_conflict_is_left_alone(self):
    i = self.r.commit([self.s], {"shared.py": "bp\n"}, PIN_OURS)
    u = self.r.commit([self.s], {"shared.py": "up\n"}, PIN_OURS)
    hand = self.r.commit([i, u], {"shared.py": "both\n"}, PIN_OURS, committer=PERSON)
    pl = bp_sync.plan(self.git, i, u, None, hand)
    self.assertEqual((pl.hand, pl.behind, pl.commit), (True, 0, ""))


class TestHold(unittest.TestCase):
  def review(self, first: str) -> str:
    return f"{bp_sync.MARK} {'a' * 40} {'b' * 40} -->\n{first}\n\n| | File |"

  def test_overlap_alone_does_not_hold(self):
    self.assertEqual(bp_sync.hold_reason(True, self.review("✅ Good to merge: independent changes.")), "")
    self.assertEqual(bp_sync.hold_reason(True, self.review("⚠️ Needs a look: `a.py`, check the key.")), "")

  def test_do_not_merge_holds(self):
    self.assertRegex(bp_sync.hold_reason(False, self.review("❌ Do not merge: `a.py` loses BluePilot's edit.")), "do not merge")

  def test_missing_review_holds_only_with_overlap(self):
    self.assertRegex(bp_sync.hold_reason(True, None), "missing")
    self.assertEqual(bp_sync.hold_reason(False, None), "")

  def test_a_review_without_a_verdict_counts_as_missing(self):
    self.assertRegex(bp_sync.hold_reason(True, self.review("**Do not merge**")), "missing")
    self.assertEqual(bp_sync.hold_reason(False, self.review("**Do not merge**")), "")


class TestRequest(unittest.TestCase):
  PR = {"baseRefName": "bp-sunnypilot", "headRefName": "sunnypilot-clean", "isCrossRepository": False, "state": "OPEN"}

  def test_a_maintainer_on_the_sync_or_resolve_pr(self):
    for perm in ("admin", "maintain", "write"):
      self.assertTrue(bp_sync.request_allowed("  @bluepilot-sync review\n", perm, self.PR))
    self.assertTrue(bp_sync.request_allowed("@bluepilot-sync review", "write", {**self.PR, "headRefName": "sync/resolve-bp-sunnypilot"}))

  def test_anyone_else_or_any_other_pr_does_nothing(self):
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review", "read", self.PR))
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review", "", self.PR))
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review please", "admin", self.PR))
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review", "admin", {**self.PR, "isCrossRepository": True}))
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review", "admin", {**self.PR, "headRefName": "feature"}))
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review", "admin", {**self.PR, "headRefName": "sync/resolve-1234abcd"}))
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review", "admin", {**self.PR, "baseRefName": "master"}))
    self.assertFalse(bp_sync.request_allowed("@bluepilot-sync review", "admin", {**self.PR, "state": "MERGED"}))


class TestBody(unittest.TestCase):
  def body(self, **kw) -> str:
    s = {"up": "a" * 40, "base": "b" * 40, "commits": ["aaaaaaa fix"], "total": 1, "ready": "yes", "upstream_opendbc": PIN_UP,
         "lateral": "| ✅ | bp-lateral | fine |", "conflicts": [], "target": "", "overlap": [], "firmware": [],
         "lib_old": "c" * 40, "lib_new": "c" * 40}
    return bp_sync.pr_body(bp_sync.Summary(**{**s, **kw}))

  def test_no_row_asks_for_a_drive(self):
    text = self.body(conflicts=["opendbc_repo"], target=TARGET, resolved=True, firmware=["opendbc/safety/modes/ford.h"], lib_new="d" * 40,
                     overlap=["selfdrive/controls/controlsd.py"], merge=True)
    self.assertRegex(text, "Ford safety")
    self.assertRegex(text, "Library")
    self.assertNotRegex(text.lower(), r"\bdrive")  # selfdrive/ paths are fine

  def test_the_sync_pr_points_at_its_resolve(self):
    self.assertRegex(self.body(resolve_pr="12"), "Resolved in #12")
    text = self.body(conflicts=["a.py"], resolve_pr="12", hand=True, behind=3)
    self.assertRegex(text, "Resolved in #12")
    self.assertRegex(text, "3 commits behind")
    self.assertNotIn("Resolved in", self.body(conflicts=["a.py"]))

  def test_a_real_conflict_says_where_to_resolve_it(self):
    self.assertRegex(self.body(conflicts=["a.py", "opendbc_repo"]), "`sync/resolve-bp-sunnypilot`")


if __name__ == "__main__":
  unittest.main()
