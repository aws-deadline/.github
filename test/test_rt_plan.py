# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The plan job of the release train (rt_plan.py) on a real git checkout: the bump commit it bundles for the write
# job, and the weekly path of a schedule run.

from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main

from rt_helpers import commit, init_repo, sh

import release_train as rt
import rt_plan
from rt_weekly import RepoState
from test_rt_bump import SESSIONS_PYPROJECT, Sources

REPO = "OpenJobDescription/openjd-sessions-for-python"
PSR = ('\n[tool.semantic_release]\nmajor_on_zero = false\n\n[tool.semantic_release.commit_parser_options]\n'
       'minor_tags = []\npatch_tags = ["chore", "feat", "fix", "perf", "refactor"]\n')
PARENTS = "openjd-model=OpenJobDescription/openjd-model-for-python"
WEDNESDAY = datetime(2026, 12, 2, 6, 17, tzinfo=timezone.utc)


class Api:
    def __init__(self, open_prs: list[dict[str, Any]] | None = None) -> None:
        self.open_prs = open_prs or []
        self.calls: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        assert method == "GET", (method, path)
        self.calls.append(path)
        if path.startswith(f"/repos/{REPO}/pulls?"):
            return self.open_prs
        raise AssertionError(path)


class TestPlanJob(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = init_repo(self.tmp / "repo", "mainline")
        commit(self.repo, {"pyproject.toml": SESSIONS_PYPROJECT + PSR, "CHANGELOG.md": "## 0.17.0 (2026-11-20)\n"},
               "init", date="2026-11-20T00:00:00+00:00")
        sh(self.repo, "tag", "0.17.0")
        self.out = self.tmp / "out"

    def run_plan(self, route: str = "bump", sources: Sources | None = None, api: Api | None = None,
                 schedule: str = "", mode: str = "live",
                 ancestors: dict[str, RepoState | None] | None = None) -> rt_plan.PlanResult:
        return rt_plan.plan_job(
            route=route, mode=mode, repo=REPO, repo_dir=self.repo, parents_text=PARENTS, schedule=schedule,
            weekly_enabled="", now=WEDNESDAY, api=api or Api(),
            sources=sources or Sources(pypi={"openjd-model": "0.19.0"}),
            ancestor_state=lambda parent: (ancestors or {}).get(parent.package), out_dir=self.out,
            remote_head=lambda branch: "", fetch_branch=lambda branch: None, today="2026-12-02")

    def test_a_bump_bundles_one_bot_commit_that_the_write_job_accepts(self) -> None:
        got = self.run_plan()
        self.assertEqual((got.status, got.kind), ("write", "bump"))
        plan = rt.parse_plan((self.out / "plan.json").read_text())
        self.assertEqual((plan["action"], plan["branch"], plan["lease"]), ("create", "bot/rt-bump", ""))
        self.assertEqual(plan["title"], "feat!: Require openjd-model 0.19")
        clone = init_repo(self.tmp / "clone")
        sh(clone, "fetch", "--quiet", str(self.repo), "refs/tags/0.17.0")
        sh(clone, "fetch", "--quiet", str(self.out / "branch.bundle"), "refs/heads/bot/rt-bump:refs/heads/x")
        self.assertEqual(sh(clone, "rev-parse", "x"), plan["tip"])
        self.assertEqual(sh(clone, "log", "-1", "--format=%an <%ae>%n%s", "x"),
                         f"github-actions[bot] <{rt.BOT_EMAIL}>\nfeat!: Require openjd-model 0.19")
        self.assertIn(f"Signed-off-by: github-actions[bot] <{rt.BOT_EMAIL}>", sh(clone, "log", "-1", "--format=%B", "x"))
        self.assertEqual(sh(clone, "diff", "--name-only", f"{plan['base_sha']}", "x"), "pyproject.toml")
        self.assertEqual(got.plan_sha256, rt._sha256_file(self.out / "plan.json"))

    def test_a_waiting_bump_writes_nothing(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.19.0", "openjd-cli": "0.10.0"},
                          requires={("openjd-cli", "0.10.0"): ["openjd-model >= 0.18,< 0.19"]})
        got = rt_plan.plan_job(
            route="bump", mode="live", repo=REPO, repo_dir=self.repo,
            parents_text=f"{PARENTS} openjd-cli=OpenJobDescription/openjd-cli?order", schedule="", weekly_enabled="",
            now=WEDNESDAY, api=Api(), sources=sources, ancestor_state=lambda p: None, out_dir=self.out,
            remote_head=lambda b: "", fetch_branch=lambda b: None, today="2026-12-02")
        self.assertEqual(got.status, "waiting")
        self.assertIn("openjd-cli 0.10.0 requires openjd-model<0.19,>=0.18", got.message)
        self.assertFalse((self.out / "plan.json").exists())

    def test_the_weekly_release_defers_to_a_releasable_ancestor(self) -> None:
        commit(self.repo, {"src.py": "x"}, "fix: a bug (#3)", date="2026-11-25T00:00:00+00:00")
        busy = RepoState(releasable=True, last_tag_date=None, open_bot_pr=False, oldest_releasable=None)
        got = self.run_plan(sources=Sources(pypi={"openjd-model": "0.18.1"}), schedule="17 6 * * *",
                            ancestors={"openjd-model": busy})
        self.assertEqual(got.status, "noop")
        self.assertIn("ancestor openjd-model has releasable commits", got.message)

    def test_a_release_is_handed_to_release_bump_and_nothing_is_written(self) -> None:
        # A merged bump's release is Release: Bump's (the release-bump job); the plan job never writes a release.
        commit(self.repo, {"src.py": "x"}, "fix: a bug (#3)")
        got = self.run_plan(route="release", api=Api([{"number": 9, "head": {"ref": "bot/release-0.17.1"}}]))
        self.assertEqual((got.status, got.kind), ("release-bump", "release"))
        self.assertFalse(self.out.exists())

    def test_the_plan_job_plans_nothing_but_a_bump_or_a_release(self) -> None:
        for route in ("publish", "fix", ""):
            with self.subTest(route=route):
                got = self.run_plan(route=route)
                self.assertEqual(got.status, "problem")
                self.assertIn(f"does not plan a {route!r} route", got.message)
                self.assertFalse(self.out.exists())

    def test_a_weekly_release_is_handed_to_the_repositorys_own_release_bump(self) -> None:
        commit(self.repo, {"src.py": "x"}, "fix: a bug (#3)", date="2026-11-25T00:00:00+00:00")
        got = self.run_plan(sources=Sources(pypi={"openjd-model": "0.18.1"}), schedule="17 6 * * *",
                            ancestors={"openjd-model": RepoState(False, None, False, None)})
        self.assertEqual(got.status, "release-bump")
        self.assertFalse(self.out.exists() and any(self.out.iterdir()))

    def test_an_open_bump_pr_with_the_same_pins_is_left_alone(self) -> None:
        planned = SESSIONS_PYPROJECT.replace("0.18,< 0.19", "0.19,< 0.20") + PSR
        pr = {"number": 7, "state": "open", "labels": [], "head": {"ref": "bot/rt-bump", "sha": "c" * 40,
                                                                   "repo": {"full_name": REPO}}}
        got = rt_plan.plan_job(
            route="bump", mode="live", repo=REPO, repo_dir=self.repo, parents_text=PARENTS, schedule="",
            weekly_enabled="", now=WEDNESDAY, api=Api([pr]), sources=Sources(pypi={"openjd-model": "0.19.0"}),
            ancestor_state=lambda p: None, out_dir=self.out, remote_head=lambda b: "c" * 40,
            fetch_branch=lambda b: "c" * 40, today="2026-12-02",
            read_at=lambda sha, rel: planned if rel == "pyproject.toml" else None, pr_commits=lambda n: [])
        self.assertEqual(got.status, "noop")
        self.assertIn("already holds these pins", got.message)


if __name__ == "__main__":
    unittest_main()
