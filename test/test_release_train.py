# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's handoffs (release_train.py): what an action may do, the verified bundle push, and the
# children's dispatch after a release.

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable
from unittest import TestCase, main as unittest_main, mock

# Re-exported for the modules that import the workflow reader from here.
from rt_helpers import GIT_ENV as ENV, Workflow, _body, _children, _expression, _scalar, sh  # noqa: F401

import release_train as rt

REPO = "example-owner/example-repo"
BRANCH = "bot/sessions-openjd-model-0.15.0"
URL = "https://example-bucket.s3.us-west-2.amazonaws.com/trains/t/handoff/sessions/pr/x.bundle?X-Amz-Signature=s"


class FakeApi:
    """The GitHub REST calls the script makes, against an in-memory repository."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.prs: dict[int, dict[str, Any]] = {}
        self.labels: set[str] = set()

    def pr(self, number: int, branch: str = BRANCH, head: str = "a" * 40, **fields: Any) -> dict[str, Any]:
        self.prs[number] = {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}", "state": "open",
                            "merged": False, "merge_commit_sha": None, "labels": [],
                            "head": {"ref": branch, "sha": head, "repo": {"full_name": REPO}},
                            "base": {"ref": "trunk"}, **fields}
        return self.prs[number]

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        rest = path[len(f"/repos/{REPO}"):]
        assert path.startswith(f"/repos/{REPO}"), path
        if method == "GET" and rest.startswith("/pulls?"):
            return [p for p in self.prs.values() if p["state"] == "open" and p["head"]["ref"] == BRANCH]
        if method == "POST" and rest == "/pulls":
            return self.pr(len(self.prs) + 20, body["head"])
        if rest.startswith("/pulls/"):
            if method == "PATCH":
                self.prs[int(rest.split("/")[2])].update(body)
            return self.prs[int(rest.split("/")[2])]
        if rest.startswith("/labels"):
            if method == "GET" and rest.split("/")[-1] not in self.labels:
                raise rt.ApiError(404, "Not Found")
            if method == "POST":
                self.labels.add(body["name"])
            return {}
        if method == "POST" and rest.startswith("/issues/") and rest.endswith("/comments"):
            return {"html_url": f"https://github.com/{REPO}/pull/{rest.split('/')[2]}#comment"}
        if method == "POST" and rest.startswith("/actions/workflows/") and rest.endswith("/dispatches"):
            return None
        if rest.startswith("/issues/") and rest.endswith("/labels"):
            self.prs[int(rest.split("/")[2])]["labels"] += [{"name": n} for n in body["labels"]]
            return []
        raise AssertionError(f"unexpected {method} {path}")


class Repos(TestCase):
    """A local stand-in for the GitHub repository (trunk with history) and a train clone with a bot branch."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "trunk", str(self.remote)], check=True, env=ENV)
        self.work = self.tmp / "work"
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(self.work)], check=True, env=ENV)
        (self.work / "pyproject.toml").write_text('dependencies = ["openjd-model >= 0.14,< 0.15"]\n')
        (self.work / ".github").mkdir()
        (self.work / ".github" / "ci.yml").write_text("on: push\n")
        sh(self.work, "add", ".")
        sh(self.work, "commit", "-qm", "base")
        self.base = sh(self.work, "rev-parse", "HEAD")
        sh(self.work, "push", "-q", str(self.remote), "trunk")
        sh(self.work, "switch", "-qc", BRANCH)
        (self.work / "pyproject.toml").write_text('dependencies = ["openjd-model >= 0.15,< 0.16"]\n')
        sh(self.work, "commit", "-qam", "feat!: Require openjd-model 0.15")
        self.api = FakeApi()
        self.downloads: dict[str, bytes] = {}
        self.ctx = rt.Context(repo=REPO, default_branch="trunk", token="", mode="live", workdir=self.tmp / "job",
                              api=self.api, download=lambda url, limit: self.downloads[url],
                              remote_url=str(self.remote), sleep=lambda s: None)
        self.ctx.workdir.mkdir()

    def bundle(self) -> dict[str, Any]:
        tip = sh(self.work, "rev-parse", BRANCH)
        out = self.tmp / f"{tip}.src.bundle"
        sh(self.work, "bundle", "create", "-q", str(out), f"refs/heads/{BRANCH}", f"^{self.base}")
        data = out.read_bytes()
        self.downloads[URL] = data
        return {"kind": "push", "id": "t|sessions|pr|0123456789abcdef|0", "branch": BRANCH, "tip": tip,
                "base_sha": self.base, "bundle_url": URL, "bundle_sha256": hashlib.sha256(data).hexdigest(),
                "bundle_bytes": len(data)}

    def remote_branch(self) -> str:
        return subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "--verify", "-q",
                               f"refs/heads/{BRANCH}"], capture_output=True, text=True, env=ENV).stdout.strip()


class TestValidate(TestCase):
    def setUp(self) -> None:
        self.ctx = rt.Context(repo=REPO, default_branch="trunk", token="", mode="live", workdir=Path("/nonexistent"),
                              api=FakeApi(), download=lambda url, limit: b"")

    def test_only_bot_branches_are_pushed(self) -> None:
        push = {"kind": "push", "id": "a|b|pr|0123456789abcdef|0", "branch": BRANCH, "tip": "a" * 40,
                "base_sha": "b" * 40, "bundle_url": URL, "bundle_sha256": "c" * 64, "bundle_bytes": 10}
        self.assertEqual(rt.validate(push, self.ctx)["branch"], BRANCH)
        for branch in ("trunk", "refs/heads/bot/x", "bot/../mainline", "bot/.hidden", "bot/x.lock", "bots/x"):
            with self.subTest(branch=branch), self.assertRaisesRegex(rt.Refused, "only bot/\\* branches"):
                rt.validate({**push, "branch": branch}, self.ctx)

    def test_the_train_never_tags_or_releases(self) -> None:
        # The repository's own Release: Publish tags and releases; the train has no action for it.
        tag = {"kind": "create_tag_and_prerelease", "id": "a|b|publish|0123456789abcdef|0", "tag": "0.15.0",
               "sha": "a" * 40, "title": "0.15.0", "notes": "n"}
        with self.assertRaisesRegex(rt.Refused, "unknown action kind 'create_tag_and_prerelease'"):
            rt.validate(tag, self.ctx)

    def test_only_release_bump_is_dispatched_on_the_default_branch_in_live_mode(self) -> None:
        bump = {"kind": "dispatch_workflow", "id": "a|b|release_pr|0123456789abcdef|0", "workflow": "release_bump.yml",
                "ref": "trunk", "inputs": {}}
        self.assertEqual(rt.validate(bump, self.ctx)["workflow"], "release_bump.yml")
        for name, bad, error in (("another workflow", {"workflow": "release_publish.yml"}, "may be dispatched"),
                                 ("another ref", {"ref": "release"}, "only on the default branch trunk"),
                                 ("other inputs", {"inputs": {"other": "x"}}, "inputs")):
            with self.subTest(name), self.assertRaisesRegex(rt.Refused, error):
                rt.validate({**bump, **bad}, self.ctx)
        self.ctx.mode = "staging"
        with self.assertRaisesRegex(rt.Refused, "only in live mode"):
            rt.validate(bump, self.ctx)


class TestPush(Repos):
    def test_a_verified_bundle_is_pushed_to_its_bot_branch_once(self) -> None:
        action = self.bundle()
        self.assertEqual(rt.do_push(action, self.ctx), {"branch": BRANCH, "sha": action["tip"], "pushed": True})
        self.assertEqual(self.remote_branch(), action["tip"])
        self.assertFalse(rt.do_push(action, self.ctx)["pushed"])

    def test_a_bad_bundle_is_refused_before_anything_is_pushed(self) -> None:
        def tampered(a: dict[str, Any]) -> dict[str, Any]:
            data = self.downloads[URL]
            self.downloads[URL] = data[:-1] + bytes([data[-1] ^ 0xFF])
            return a

        def workflow_edit(a: dict[str, Any]) -> dict[str, Any]:
            (self.work / ".github" / "ci.yml").write_text("on: pull_request_target\n")
            sh(self.work, "commit", "-qam", "ci")
            return self.bundle()

        def base_on_the_branch(a: dict[str, Any]) -> dict[str, Any]:
            first = a["tip"]
            (self.work / "more.txt").write_text("more\n")
            sh(self.work, "add", "more.txt")
            sh(self.work, "commit", "-qm", "fix: more")
            return {**self.bundle(), "base_sha": first}

        cases: dict[str, tuple[Callable[[dict[str, Any]], dict[str, Any]], str]] = {
            "a changed byte": (tampered, "bundle sha256 mismatch"),
            "a wrong size": (lambda a: {**a, "bundle_bytes": a["bundle_bytes"] + 1}, "not the .* the train wrote"),
            "another tip": (lambda a: {**a, "tip": "f" * 40}, "not the train's tip"),
            "a workflow edit": (workflow_edit, ".github/ci.yml: guarded path"),
            "a base off trunk": (base_on_the_branch, "not below both the tip and trunk"),
            "a bad lease": (lambda a: {**a, "lease": "c" * 40}, "not the lease"),
            "a non-S3 URL": (lambda a: {**a, "bundle_url": "https://example.com/x.bundle"}, "https S3 URL"),
        }
        for name, (change, error) in cases.items():
            with self.subTest(name):
                self.setUp()
                with self.assertRaisesRegex(rt.Refused, error):
                    action = change(self.bundle())
                    rt.do_push(rt.validate(action, self.ctx), self.ctx)
                self.assertEqual(self.remote_branch(), "")

    def test_guarded_paths_symlinks_and_submodules_are_found(self) -> None:
        for path in (".github/workflows/release.yml", ".gitmodules"):
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_text("x\n")
        os.symlink("pyproject.toml", self.work / "link")
        sh(self.work, "add", "-A")
        sh(self.work, "update-index", "--add", "--cacheinfo", f"160000,{self.base},vendored")
        sh(self.work, "commit", "-qm", "change")
        self.assertEqual(sorted(rt.guarded_changes(self.work / ".git", self.base, sh(self.work, "rev-parse", "HEAD"))),
                         [".github/workflows/release.yml: guarded path", ".gitmodules: guarded path", "link: symlink",
                          "vendored: submodule"])


class DispatchApi:
    """GitHub as the dispatch step sees it, with the dispatch token."""

    def __init__(self, default_branch: str = "trunk", status: int = 204) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.default_branch = default_branch
        self.statuses = [status]

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET":
            return {"default_branch": self.default_branch}
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if status != 204:
            raise rt.ApiError(status, "nope")
        return None


CLI = "OpenJobDescription/openjd-cli"
WA = "aws-deadline/deadline-cloud-worker-agent"
OPENJD_TOKEN = "openjd-t0ken-value"
AWS_DEADLINE_TOKEN = "aws-deadline-t0ken-value"
BOTH_TOKENS = {"openjobdescription": OPENJD_TOKEN, "aws-deadline": AWS_DEADLINE_TOKEN}


class TestDispatchChildren(TestCase):
    """After a release: release_train.yml of each of the caller's dispatch_repos, each with its own organization's
    token, on its default branch, and nothing else."""

    def dispatch(self, repos: frozenset[str], tokens: dict[str, str] = BOTH_TOKENS, version: str = "0.15.2",
                 package: str = "openjd-sessions") -> list[dict[str, Any]]:
        self.api = DispatchApi()
        self.tokens_used: list[str] = []

        def api_for(token: str) -> DispatchApi:
            self.tokens_used.append(token)
            return self.api

        return rt.dispatch_children(repos, package, version, tokens, api_for, sleep=lambda s: None)

    def test_each_listed_repository_is_dispatched_with_its_own_orgs_token(self) -> None:
        results = self.dispatch(frozenset({CLI, "AWS-Deadline/deadline-cloud-worker-agent"}))
        self.assertEqual([(r["repo"], r["outcome"]) for r in results],
                         [("AWS-Deadline/deadline-cloud-worker-agent", "dispatched"), (CLI, "dispatched")])
        self.assertEqual(self.tokens_used, [AWS_DEADLINE_TOKEN, OPENJD_TOKEN])
        self.assertIn(("POST", f"/repos/{CLI}/actions/workflows/release_train.yml/dispatches", {"ref": "trunk"}),
                      self.api.calls)
        (result,) = self.dispatch(frozenset({CLI}), tokens={"aws-deadline": AWS_DEADLINE_TOKEN})
        self.assertEqual((result["outcome"], self.tokens_used), ("no-token", []))

    def test_a_foreign_owner_or_a_malformed_name_is_refused_without_calling_github(self) -> None:
        for repo, error in (("example-owner/openjd-cli", "neither OpenJobDescription nor aws-deadline"),
                            ("OpenJobDescription-x/openjd-cli", "neither OpenJobDescription nor aws-deadline"),
                            ("OpenJobDescription/cli/../../x", "only release_train.yml of an owner/repo"),
                            ("OpenJobDescription/..", "only release_train.yml of an owner/repo"),
                            ("OpenJobDescription", "only release_train.yml of an owner/repo")):
            with self.subTest(repo=repo):
                (result,) = self.dispatch(frozenset({repo}))
                self.assertEqual((result["ok"], result["outcome"]), (False, "refused"))
                self.assertIn(error, result["error"])
                self.assertEqual((self.api.calls, self.tokens_used), ([], []))

    def test_a_release_without_a_package_and_x_y_z_version_dispatches_nothing(self) -> None:
        for package, version in (("openjd-sessions", "v0.15.2"), ("openjd sessions", "0.15.2")):
            with self.subTest(package=package, version=version):
                with self.assertRaisesRegex(rt.DispatchInputError, "names no package and X.Y.Z version"):
                    self.dispatch(frozenset({CLI}), version=version, package=package)
                self.assertEqual((self.api.calls, self.tokens_used), ([], []))

    def test_the_job_dispatches_only_the_callers_list_and_never_prints_a_token(self) -> None:
        api = DispatchApi(status=403)
        env = {"RT_RELEASE_VERSION": "0.15.2", "GITHUB_REPOSITORY": "OpenJobDescription/openjd-sessions",
               "RT_DISPATCH_REPOS": f"{CLI}, example-owner/x", "RT_DISPATCH_TOKEN_OPENJOBDESCRIPTION": OPENJD_TOKEN,
               "RT_DISPATCH_TOKEN_AWS_DEADLINE": AWS_DEADLINE_TOKEN, "GITHUB_STEP_SUMMARY": ""}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(rt, "github_api", lambda t, base="": api), \
                contextlib.redirect_stdout(out):
            self.assertEqual(rt.run_dispatch_children(), 0)
        self.assertEqual([p for m, p, _ in api.calls], [f"/repos/{CLI}",
                                                        f"/repos/{CLI}/actions/workflows/release_train.yml/dispatches"])
        self.assertIn("example-owner/x: refused", out.getvalue())
        for token in (OPENJD_TOKEN, AWS_DEADLINE_TOKEN):
            self.assertNotIn(token, out.getvalue())
            self.assertNotIn(token, json.dumps(rt.dispatch_children(frozenset({CLI, WA}), "p", "1.0.0", BOTH_TOKENS,
                                                                    lambda t: api, sleep=lambda s: None)))


if __name__ == "__main__":
    unittest_main()
