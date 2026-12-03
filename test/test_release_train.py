# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

SCRIPT_PATH = Path(__file__).parents[1] / ".github" / "scripts" / "release_train.py"
SPEC = importlib.util.spec_from_file_location("release_train", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
rt = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rt
SPEC.loader.exec_module(rt)

REPO = "example-owner/example-repo"
BRANCH = "bot/sessions-openjd-model-0.15.0"
URL = "https://example-bucket.s3.us-west-2.amazonaws.com/trains/t/handoff/sessions/pr/x.bundle?X-Amz-Signature=s"
ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x", "PATH": os.environ["PATH"], "HOME": os.devnull}


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=ENV).stdout.strip()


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
        prefix = f"/repos/{REPO}"
        assert path.startswith(prefix), path
        rest = path[len(prefix):]
        if method == "GET" and rest.startswith("/pulls?"):
            return [p for p in self.prs.values() if p["state"] == "open" and p["head"]["ref"] == BRANCH]
        if method == "POST" and rest == "/pulls":
            return self.pr(len(self.prs) + 20, body["head"])
        if rest.startswith("/pulls/"):
            number = int(rest.split("/")[2])
            if method == "PATCH":
                self.prs[number].update(body)
            return self.prs[number]
        if rest.startswith("/labels"):
            if method == "GET":
                if rest.split("/")[-1] not in self.labels:
                    raise rt.ApiError(404, "Not Found")
                return {}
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
        self.ctx = rt.Context(repo=REPO, default_branch="trunk", token="", mode="live",
                              workdir=self.tmp / "job", api=self.api,
                              download=lambda url, limit: self.downloads[url], remote_url=str(self.remote),
                              sleep=lambda s: None)
        self.ctx.workdir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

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

    def push(self, **fields: Any) -> dict[str, Any]:
        return {"kind": "push", "id": "a|b|pr|0123456789abcdef|0", "branch": BRANCH, "tip": "a" * 40,
                "base_sha": "b" * 40, "bundle_url": URL, "bundle_sha256": "c" * 64, "bundle_bytes": 10, **fields}

    def test_only_bot_branches_are_pushed(self) -> None:
        self.assertEqual(rt.validate(self.push(), self.ctx)["branch"], BRANCH)
        for branch in ("trunk", "mainline", "refs/heads/bot/x", "bot/../mainline", "bot/.hidden", "bot/x.lock",
                       "bot/", "bots/x", "bot/x y"):
            with self.subTest(branch=branch), self.assertRaisesRegex(rt.Refused, "only bot/\\* branches"):
                rt.validate(self.push(branch=branch), self.ctx)

    def test_a_bundle_url_must_be_https_s3(self) -> None:
        for url in ("http://example-bucket.s3.amazonaws.com/x", "https://example.com/x.bundle",
                    "https://s3.amazonaws.com.example.com/x", "file:///tmp/x.bundle"):
            with self.subTest(url=url), self.assertRaisesRegex(rt.Refused, "https S3 URL"):
                rt.validate(self.push(bundle_url=url), self.ctx)

    def test_shas_and_sizes_are_checked(self) -> None:
        with self.assertRaisesRegex(rt.Refused, "tip must be a 40-hex"):
            rt.validate(self.push(tip="main"), self.ctx)
        with self.assertRaisesRegex(rt.Refused, "bundle_sha256 must be 64 hex"):
            rt.validate(self.push(bundle_sha256="x"), self.ctx)
        with self.assertRaisesRegex(rt.Refused, "bundle_bytes must be between"):
            rt.validate(self.push(bundle_bytes=rt.MAX_BUNDLE_BYTES + 1), self.ctx)

    def test_a_pr_targets_the_default_branch_with_known_labels_only(self) -> None:
        pr = {"kind": "open_or_update_pr", "id": "a|b|pr|0123456789abcdef|1", "branch": BRANCH, "base": "trunk",
              "title": "feat!: x", "body": "b", "labels": ["agent-modified"]}
        self.assertEqual(rt.validate(pr, self.ctx)["base"], "trunk")
        with self.assertRaisesRegex(rt.Refused, "base must be the default branch trunk"):
            rt.validate({**pr, "base": "mainline"}, self.ctx)
        with self.assertRaisesRegex(rt.Refused, "labels must be among"):
            rt.validate({**pr, "labels": ["approved"]}, self.ctx)
        self.assertEqual(rt.validate({**pr, "labels": ["agent-modified", "needs-human"]}, self.ctx)["labels"],
                         ["agent-modified", "needs-human"])
        with self.assertRaisesRegex(rt.Refused, "one non-empty line"):
            rt.validate({**pr, "title": "a\nb"}, self.ctx)

    def test_the_train_never_tags_or_releases(self) -> None:
        # The repository's own Release: Publish tags and releases; the train has no action for it.
        tag = {"kind": "create_tag_and_prerelease", "id": "a|b|publish|0123456789abcdef|0", "tag": "0.15.0",
               "sha": "a" * 40, "title": "0.15.0", "notes": "n"}
        with self.assertRaisesRegex(rt.Refused, "unknown action kind 'create_tag_and_prerelease'"):
            rt.validate(tag, self.ctx)
        self.assertNotIn("create_tag_and_prerelease", rt.HANDLERS)

    def test_only_release_bump_is_dispatched_on_the_default_branch_in_live_mode(self) -> None:
        bump = {"kind": "dispatch_workflow", "id": "a|b|release_pr|0123456789abcdef|0", "workflow": "release_bump.yml",
                "ref": "trunk", "inputs": {}}
        self.assertEqual(rt.validate(bump, self.ctx)["workflow"], "release_bump.yml")
        self.assertEqual(rt.validate({**bump, "inputs": {"force_version_bump": "minor"}}, self.ctx)["ref"], "trunk")
        with self.assertRaisesRegex(rt.Refused, "may be dispatched"):
            rt.validate({**bump, "workflow": "release_publish.yml"}, self.ctx)
        with self.assertRaisesRegex(rt.Refused, "only on the default branch trunk"):
            rt.validate({**bump, "ref": "release"}, self.ctx)
        for inputs in ({"force_version_bump": "huge"}, {"other": "x"}, "minor"):
            with self.subTest(inputs=inputs), self.assertRaisesRegex(rt.Refused, "inputs"):
                rt.validate({**bump, "inputs": inputs}, self.ctx)
        for mode in ("", "staging", "Live"):
            self.ctx.mode = mode
            with self.subTest(mode=mode), self.assertRaisesRegex(rt.Refused, "only in live mode"):
                rt.validate(bump, self.ctx)

    def test_unknown_kinds_ids_and_workflows_are_refused(self) -> None:
        with self.assertRaisesRegex(rt.Refused, "unknown action kind"):
            rt.validate({"kind": "merge", "id": "x"}, self.ctx)
        with self.assertRaisesRegex(rt.Refused, "bad action id"):
            rt.validate(self.push(id="x;rm -rf /"), self.ctx)
        with self.assertRaisesRegex(rt.Refused, "may be dispatched"):
            rt.validate({"kind": "dispatch_workflow", "id": "x", "workflow": "release_publish.yml", "ref": "trunk",
                         "inputs": {}}, self.ctx)


class TestVerifyBundle(TestCase):
    def test_a_matching_bundle_passes(self) -> None:
        rt.verify_bundle(b"bundle", 6, hashlib.sha256(b"bundle").hexdigest())

    def test_a_changed_byte_is_a_sha256_mismatch(self) -> None:
        with self.assertRaisesRegex(rt.Refused, "bundle sha256 mismatch"):
            rt.verify_bundle(b"bundlf", 6, hashlib.sha256(b"bundle").hexdigest())

    def test_a_truncated_or_padded_bundle_is_refused(self) -> None:
        digest = hashlib.sha256(b"bundle").hexdigest()
        for data in (b"bundl", b"bundle!"):
            with self.subTest(data=data), self.assertRaisesRegex(rt.Refused, "not the 6 the train wrote"):
                rt.verify_bundle(data, 6, digest)


class TestGuardedChanges(Repos):
    def commit(self, *paths: str, link: str = "") -> str:
        for path in paths:
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_text("x\n")
        if link:
            os.symlink("pyproject.toml", self.work / link)
        sh(self.work, "add", "-A")
        sh(self.work, "commit", "-qm", "change")
        return sh(self.work, "rev-parse", "HEAD")

    def test_an_ordinary_change_passes(self) -> None:
        self.assertEqual(rt.guarded_changes(self.work / ".git", self.base, sh(self.work, "rev-parse", "HEAD")), [])

    def test_guarded_paths_symlinks_and_submodules_are_found(self) -> None:
        tip = self.commit(".github/workflows/release.yml", ".gitmodules", link="link")
        sh(self.work, "update-index", "--add", "--cacheinfo", f"160000,{self.base},vendored")
        sh(self.work, "commit", "-qm", "submodule")
        tip = sh(self.work, "rev-parse", "HEAD")
        self.assertEqual(sorted(rt.guarded_changes(self.work / ".git", self.base, tip)), [
            ".github/workflows/release.yml: guarded path", ".gitmodules: guarded path", "link: symlink",
            "vendored: submodule"])

    def test_editing_an_existing_workflow_is_found(self) -> None:
        (self.work / ".github" / "ci.yml").write_text("on: pull_request_target\n")
        sh(self.work, "commit", "-qam", "ci")
        self.assertEqual(rt.guarded_changes(self.work / ".git", self.base, sh(self.work, "rev-parse", "HEAD")),
                         [".github/ci.yml: guarded path"])


class TestPush(Repos):
    def test_a_verified_bundle_is_pushed_to_its_bot_branch(self) -> None:
        action = self.bundle()
        out = rt.do_push(action, self.ctx)
        self.assertEqual(out, {"branch": BRANCH, "sha": action["tip"], "pushed": True})
        self.assertEqual(self.remote_branch(), action["tip"])
        # Again: the branch already holds the tip, nothing is pushed.
        self.assertFalse(rt.do_push(action, self.ctx)["pushed"])

    def test_a_tampered_bundle_is_refused_before_anything_is_pushed(self) -> None:
        action = self.bundle()
        data = self.downloads[URL]
        # Flip every bit of the last byte, so the bundle always changes (a zero byte could already be there).
        self.downloads[URL] = data[:-1] + bytes([data[-1] ^ 0xFF])
        with self.assertRaisesRegex(rt.Refused, "bundle sha256 mismatch"):
            rt.do_push(action, self.ctx)
        self.assertEqual(self.remote_branch(), "")

    def test_a_bundle_whose_tip_is_not_the_trains_is_refused(self) -> None:
        action = self.bundle()
        with self.assertRaisesRegex(rt.Refused, "not the train's tip"):
            rt.do_push({**action, "tip": "f" * 40}, self.ctx)
        self.assertEqual(self.remote_branch(), "")

    def test_a_branch_touching_a_workflow_is_refused(self) -> None:
        (self.work / ".github" / "ci.yml").write_text("on: pull_request_target\n")
        sh(self.work, "commit", "-qam", "ci")
        with self.assertRaisesRegex(rt.Refused, ".github/ci.yml: guarded path"):
            rt.do_push(self.bundle(), self.ctx)
        self.assertEqual(self.remote_branch(), "")

    def test_a_base_that_is_not_on_the_default_branch_is_refused(self) -> None:
        first = sh(self.work, "rev-parse", BRANCH)
        (self.work / "more.txt").write_text("more\n")
        sh(self.work, "add", "more.txt")
        sh(self.work, "commit", "-qm", "fix: more")
        # The claimed base is a commit of the bot branch itself, so the guard would only see the last commit.
        with self.assertRaisesRegex(rt.Refused, "not below both the tip and trunk"):
            rt.do_push({**self.bundle(), "base_sha": first}, self.ctx)
        self.assertEqual(self.remote_branch(), "")

    def test_a_bundle_needing_commits_the_default_branch_lacks_is_refused(self) -> None:
        action = self.bundle()
        empty = self.tmp / "empty.git"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "trunk", str(empty)], check=True, env=ENV)
        sh(self.work, "switch", "-q", "--orphan", "other")
        (self.work / "x").write_text("x\n")
        sh(self.work, "add", "x")
        sh(self.work, "commit", "-qm", "unrelated")
        sh(self.work, "push", "-q", str(empty), "HEAD:trunk")
        self.ctx.remote_url = str(empty)
        with self.assertRaisesRegex(rt.Refused, "git bundle failed"):
            rt.do_push(action, self.ctx)

    def test_a_bundle_on_a_trunk_merged_after_the_job_cloned_is_pushed(self) -> None:
        # The job cloned trunk at base; another merge moved trunk; the next train's bundle sits on the new tip.
        self.assertEqual(rt.ensure_clone(self.ctx), self.base)
        sh(self.work, "switch", "-q", "trunk")
        (self.work / "CHANGELOG.md").write_text("## 0.15.0\n")
        sh(self.work, "add", "CHANGELOG.md")
        sh(self.work, "commit", "-qm", "chore(release): 0.15.0")
        sh(self.work, "push", "-q", str(self.remote), "trunk")
        self.base = sh(self.work, "rev-parse", "HEAD")
        sh(self.work, "switch", "-q", "-C", BRANCH)
        (self.work / "pyproject.toml").write_text('dependencies = ["openjd-model >= 0.16,< 0.17"]\n')
        sh(self.work, "commit", "-qam", "feat!: Require openjd-model 0.16")
        action = self.bundle()
        self.assertEqual(rt.do_push(action, self.ctx), {"branch": BRANCH, "sha": action["tip"], "pushed": True})
        self.assertEqual(self.remote_branch(), action["tip"])

    def test_a_branch_moved_by_someone_else_is_replaced_only_through_the_lease(self) -> None:
        action = self.bundle()
        rt.do_push(action, self.ctx)
        # An earlier train's push sits there now: the lease names it, so the new tip replaces it.
        (self.work / "more.txt").write_text("more\n")
        sh(self.work, "add", "more.txt")
        sh(self.work, "commit", "-qm", "fix: more")
        second = self.bundle()
        self.assertTrue(rt.do_push(second, self.ctx)["pushed"])
        self.assertEqual(self.remote_branch(), second["tip"])


    def test_a_lease_must_be_a_commit_id(self) -> None:
        with self.assertRaisesRegex(rt.Refused, "push: lease must be a 40-hex commit id"):
            rt.validate({**self.bundle(), "lease": "main"}, self.ctx)

    def test_a_leased_push_replaces_only_the_leased_head(self) -> None:
        # A fix train's agent commit sits on the bump it gated (lease = that bump's head): a branch the bump job
        # rebuilt meanwhile is left alone.
        first = self.bundle()
        rt.do_push(first, self.ctx)
        (self.work / "more.txt").write_text("more\n")
        sh(self.work, "add", "more.txt")
        sh(self.work, "commit", "-qm", "fix: the agent's fix")
        second = self.bundle()
        with self.assertRaisesRegex(rt.Refused, "push: .* is at .*, not the lease"):
            rt.do_push({**second, "lease": "c" * 40}, self.ctx)
        self.assertEqual(self.remote_branch(), first["tip"])
        self.assertTrue(rt.do_push({**second, "lease": first["tip"]}, self.ctx)["pushed"])
        self.assertEqual(self.remote_branch(), second["tip"])
        # Already there: a repeated handoff is a no-op, the lease is moot.
        self.assertFalse(rt.do_push({**second, "lease": first["tip"]}, self.ctx)["pushed"])


class TestPullRequests(Repos):
    def test_open_then_update_and_label(self) -> None:
        self.ctx.pushed[BRANCH] = "a" * 40
        action = {"kind": "open_or_update_pr", "id": "t|s|pr|0123456789abcdef|1", "branch": BRANCH, "base": "trunk",
                  "title": "feat!: Require openjd-model 0.15", "body": "b", "labels": ["agent-modified"]}
        out = rt.do_open_or_update_pr(action, self.ctx)
        self.assertEqual((out["number"], out["state"], out["base"], out["head_sha"], out["labels"]),
                         (20, "open", "trunk", "a" * 40, ["agent-modified"]))
        self.assertIn("agent-modified", self.api.labels)
        created = [c for c in self.api.calls if c[:2] == ("POST", f"/repos/{REPO}/pulls")]
        self.assertEqual(created[0][2], {"title": action["title"], "body": "b", "head": BRANCH, "base": "trunk"})
        rt.do_open_or_update_pr({**action, "body": "b2", "labels": []}, self.ctx)
        self.assertEqual(len(self.api.prs), 1)
        self.assertEqual(self.api.prs[20]["body"], "b2")

    def test_a_missing_needs_human_label_is_created_and_added(self) -> None:
        self.ctx.pushed[BRANCH] = "a" * 40
        action = {"kind": "open_or_update_pr", "id": "t|s|pr|0123456789abcdef|1", "branch": BRANCH, "base": "trunk",
                  "title": "feat!: Require openjd-model 0.15", "body": "b", "labels": ["needs-human"]}
        out = rt.do_open_or_update_pr(action, self.ctx)
        self.assertEqual(out["labels"], ["needs-human"])
        created = [c[2] for c in self.api.calls if c[:2] == ("POST", f"/repos/{REPO}/labels")]
        self.assertEqual([c["name"] for c in created], ["needs-human"])
        self.assertRegex(created[0]["color"], "^[0-9a-f]{6}$")

    def test_an_open_pr_into_another_base_is_refused(self) -> None:
        self.api.pr(7, base={"ref": "mainline"})
        with self.assertRaisesRegex(rt.Refused, "targets mainline, not trunk"):
            rt.do_open_or_update_pr({"kind": "open_or_update_pr", "id": "x", "branch": BRANCH, "base": "trunk",
                                     "title": "t", "body": "b", "labels": []}, self.ctx)

    def test_pr_status_reports_a_merge(self) -> None:
        self.api.pr(20, state="closed", merged=True, merge_commit_sha="c" * 40, labels=[{"name": "agent-modified"}])
        out = rt.do_pr_status({"kind": "pr_status", "id": "x", "number": 20, "branch": BRANCH, "tip": "a" * 40},
                              self.ctx)
        self.assertEqual(out, {"number": 20, "url": f"https://github.com/{REPO}/pull/20", "state": "merged",
                               "merged": True, "merge_sha": "c" * 40, "head_sha": "a" * 40, "base": "trunk",
                               "labels": ["agent-modified"]})

    def test_pr_status_refuses_a_pr_that_is_not_a_bot_pr_of_this_repo(self) -> None:
        self.api.pr(5, branch="feature/x")
        with self.assertRaisesRegex(rt.Refused, "not a bot/\\* PR"):
            rt.do_pr_status({"kind": "pr_status", "id": "x", "number": 5, "branch": BRANCH, "tip": "a" * 40}, self.ctx)
        self.api.pr(6, head="a" * 40)
        self.api.prs[6]["head"]["repo"] = {"full_name": "someone/fork"}
        with self.assertRaisesRegex(rt.Refused, "not a bot/\\* PR"):
            rt.do_pr_status({"kind": "pr_status", "id": "x", "number": 6, "branch": BRANCH, "tip": "a" * 40}, self.ctx)


class TestEnsureClone(Repos):
    def advance_trunk(self) -> str:
        """Another merge lands on the remote's trunk after this job cloned it; returns the new tip."""
        sh(self.work, "switch", "-q", "trunk")
        (self.work / "CHANGELOG.md").write_text("## 0.15.0\n")
        sh(self.work, "add", "CHANGELOG.md")
        sh(self.work, "commit", "-qm", "chore(release): 0.15.0")
        sh(self.work, "push", "-q", str(self.remote), "trunk")
        return sh(self.work, "rev-parse", "HEAD")

    def test_ensure_clone_returns_the_current_tip_every_time(self) -> None:
        self.assertEqual(rt.ensure_clone(self.ctx), self.base)
        merged = self.advance_trunk()
        self.assertEqual(rt.ensure_clone(self.ctx), merged)
        self.assertEqual(rt.ensure_clone(self.ctx), merged)


class TestExecute(Repos):
    def test_a_failed_push_skips_the_rest_of_its_request_only(self) -> None:
        push = {**self.bundle(), "bundle_sha256": "0" * 64}
        pr = {"kind": "open_or_update_pr", "id": "t|sessions|pr|0123456789abcdef|1", "branch": BRANCH,
              "base": "trunk", "title": "t", "body": "b", "labels": []}
        other = {"kind": "comment", "id": "u|cli|pr|0123456789abcdef|0", "number": 7, "body": "hello"}
        self.api.pr(7)
        results = rt.execute([push, pr, other], self.ctx)
        self.assertEqual([(r["id"], r["ok"]) for r in results], [(push["id"], False), (other["id"], True)])
        self.assertIn("bundle sha256 mismatch", results[0]["error"])
        self.assertEqual(list(self.api.prs), [7])

    def test_an_invalid_action_is_reported_not_raised(self) -> None:
        results = rt.execute([{"kind": "merge", "id": "t|s|pr|0123456789abcdef|0"}], self.ctx)
        self.assertEqual(results[0]["ok"], False)
        self.assertIn("unknown action kind", results[0]["error"])


class TestDispatchReleaseBump(TestCase):
    def test_live_mode_dispatches_the_repos_own_release_bump_with_the_job_token(self) -> None:
        api = FakeApi()
        ctx = rt.Context(repo=REPO, default_branch="mainline", token="", mode="live", workdir=Path("/nonexistent"),
                         api=api, download=lambda url, limit: b"")
        action = {"kind": "dispatch_workflow", "id": "t|sessions|release_pr|0123456789abcdef|0",
                  "workflow": "release_bump.yml", "ref": "mainline", "inputs": {}}
        (result,) = rt.execute([action], ctx)
        self.assertEqual(result, {"id": action["id"], "ok": True, "outputs": {
            "workflow": "release_bump.yml", "ref": "mainline", "dispatched": True}})
        self.assertEqual(api.calls, [("POST", f"/repos/{REPO}/actions/workflows/release_bump.yml/dispatches",
                                      {"ref": "mainline", "inputs": {}})])


class FakeGateway:
    """The gateway's answers, phase by phase, and what the script sent it."""

    def __init__(self, plans: list[dict[str, Any]], reply: dict[str, Any] | None = None) -> None:
        self.plans = plans
        self.reply = reply or {}
        self.calls: list[dict[str, Any]] = []
        self.failures = 0

    def __call__(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        if payload["phase"] == "report":
            reply = self.reply(payload) if callable(self.reply) else self.reply
            return {"approved": [], "failed": [], "ignored": [], "advanced": [], "at": "2026-11-05T10:00:00+00:00",
                    **reply}
        if self.failures:
            self.failures -= 1
            raise rt.GatewayError("the gateway refused: throttled")
        return self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]

    def phases(self) -> list[str]:
        return [c["phase"] for c in self.calls]


# The opening request of a fix job (fix_request); a fix-poll job opens with a wait instead.
FIRST: dict[str, Any] = {"phase": "fix", "mode": "live", "pr": 7, "head_sha": "a" * 40, "ci_run_id": 1}


def plan_of(actions: list[dict[str, Any]] | None = None, busy: bool = False, **fields: Any) -> dict[str, Any]:
    return {"actions": actions or [],
            "wait": {"busy": busy, "trains": ["t"] if busy else [], "reason": "t: running" if busy else ""}, **fields}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class TestWaiting(TestCase):
    """The fix jobs' handoff loop (converse): the opening request, its actions and report, then a wait while the
    gateway says a train here is busy. Nothing in it ever asks the gateway to plan."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.api = FakeApi()
        self.api.pr(7)
        self.ctx = rt.Context(repo=REPO, default_branch="trunk", token="", mode="live", workdir=self.tmp,
                              api=self.api, download=lambda url, limit: b"")
        self.clock = Clock()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def converse(self, gateway: FakeGateway, wait_s: float = 600.0) -> rt.Conversation:
        return rt.converse(self.ctx, gateway, first=FIRST, wait_s=wait_s, poll_s=20.0, now=self.clock.time,
                           sleep=self.clock.sleep)

    def comment(self, n: int = 0) -> dict[str, Any]:
        return {"kind": "comment", "id": f"t|sessions|pr|0123456789abcdef|{n}", "number": 7, "body": "b"}

    def test_a_run_with_no_busy_train_asks_acts_reports_and_ends(self) -> None:
        gateway = FakeGateway([plan_of([self.comment()])])
        out = self.converse(gateway)
        self.assertEqual(gateway.phases(), ["fix", "report"])
        self.assertEqual(gateway.calls[0], FIRST)
        self.assertEqual(self.clock.slept, [])
        self.assertEqual([r["ok"] for r in out.results], [True])
        self.assertEqual(out.ended, "nothing to wait for")

    def test_a_busy_train_keeps_the_run_until_its_next_handoff_and_no_plan_is_asked(self) -> None:
        gateway = FakeGateway([plan_of([self.comment()], busy=True), plan_of(busy=True), plan_of(busy=True),
                               plan_of([self.comment(1)]), plan_of()], reply={"advanced": ["t"]})
        out = self.converse(gateway)
        # The last report advanced the train again, so the run asks once more, then ends: no closing plan request.
        self.assertEqual(gateway.phases(), ["fix", "report", "wait", "wait", "wait", "report", "wait"])
        waits = [c for c in gateway.calls if c["phase"] == "wait"]
        self.assertEqual({tuple(c["advanced"]) for c in waits}, {("t",)})
        self.assertEqual({c["after"] for c in waits}, {"2026-11-05T10:00:00+00:00"})
        self.assertEqual(self.clock.slept, [20.0, 20.0, 20.0, 20.0])
        self.assertEqual(len(out.results), 2)
        self.assertEqual(out.ended, "nothing to wait for")

    def test_a_report_that_advanced_a_train_is_followed_by_a_wait_not_an_exit(self) -> None:
        # The reply said "not busy" before the report; the train it advanced is asked about again.
        gateway = FakeGateway([plan_of([self.comment()]), plan_of()], reply={"advanced": ["t"]})
        self.converse(gateway)
        self.assertEqual(gateway.phases(), ["fix", "report", "wait"])
        self.assertEqual((gateway.calls[2]["after"], gateway.calls[2]["advanced"]), ("2026-11-05T10:00:00+00:00", ["t"]))

    def test_a_report_that_moved_nothing_does_not_move_the_answered_gate_time(self) -> None:
        # A pr_status read while the run waits: the gate it watches is a person's, not one this run answered.
        times = iter(["2026-11-05T10:00:00+00:00", "2026-11-05T10:05:00+00:00"])
        gateway = FakeGateway([plan_of([self.comment()]), plan_of([self.comment(1)], busy=True), plan_of()],
                              reply=lambda p: {"advanced": ["t"] if p["results"][0]["id"].endswith("|0") else [],
                                               "at": next(times)})
        self.converse(gateway)
        waits = [c for c in gateway.calls if c["phase"] == "wait"]
        self.assertEqual({c["after"] for c in waits}, {"2026-11-05T10:00:00+00:00"})

    def test_the_wait_ends_at_its_limit(self) -> None:
        gateway = FakeGateway([plan_of(busy=True)])
        out = self.converse(gateway, wait_s=100.0)
        self.assertEqual(gateway.phases(), ["fix", "wait", "wait", "wait", "wait", "wait"])
        self.assertLessEqual(self.clock.now - 1000.0, 100.0)
        self.assertIn("limit", out.ended)

    def test_a_failing_gateway_is_retried_then_the_wait_gives_up(self) -> None:
        gateway = FakeGateway([plan_of(busy=True)])
        calls = 0

        def flaky(payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if payload["phase"] == "wait":
                raise rt.GatewayError("throttled")
            return gateway(payload)

        out = rt.converse(self.ctx, flaky, first=FIRST, wait_s=600.0, poll_s=20.0, now=self.clock.time,
                          sleep=self.clock.sleep)
        self.assertEqual(calls, 1 + rt.MAX_GATEWAY_FAILURES)
        self.assertIn("throttled", out.ended)
        self.assertTrue(out.failed)

    def test_a_wait_carries_the_mode_and_empty_weekly_fields(self) -> None:
        # The gateway's wait phase reads these keys; the weekly release is decided on GitHub, so they stay empty.
        gateway = FakeGateway([plan_of([self.comment()]), plan_of()], reply={"advanced": ["t"]})
        self.converse(gateway)
        self.assertEqual(gateway.calls[2], {"phase": "wait", "mode": "live", "after": "2026-11-05T10:00:00+00:00",
                                            "advanced": ["t"], "schedule": "", "weekly_enabled": ""})

    def test_a_report_carries_only_its_results(self) -> None:
        gateway = FakeGateway([plan_of([self.comment()])])
        self.converse(gateway)
        self.assertEqual(gateway.phases(), ["fix", "report"])
        self.assertEqual(set(gateway.calls[1]), {"phase", "results"})


class TestIdToken(TestCase):
    """The OIDC ID token for the gateway: a transient failure of the runner's token service is retried."""

    def setUp(self) -> None:
        env = mock.patch.dict(os.environ, {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example/x?api-version=2",
                                           "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-t0ken"})
        env.start()
        self.addCleanup(env.stop)
        self.sleeps: list[float] = []

    def urlopen(self, outcomes: list[Any]) -> Any:
        self.calls: list[str] = []

        def fake(req: Any, timeout: float) -> Any:
            self.calls.append(req.full_url)
            outcome: Any = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return contextlib.nullcontext(io.BytesIO(json.dumps({"value": outcome}).encode()))

        return mock.patch.object(rt.urllib.request, "urlopen", fake)

    def http_error(self, code: int) -> Exception:
        return rt.urllib.error.HTTPError("https://token.example/x", code, "boom", {}, io.BytesIO(b""))  # type: ignore[arg-type]

    def test_a_server_error_from_the_token_service_is_retried(self) -> None:
        with self.urlopen([self.http_error(503), rt.urllib.error.URLError("reset"), "id-t0ken"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rt.id_token("rt-train-gateway", sleep=self.sleeps.append), "id-t0ken")
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(all(c.endswith("&audience=rt-train-gateway") for c in self.calls))
        self.assertEqual(self.sleeps, [2.0, 4.0])

    def test_a_token_service_that_keeps_failing_is_a_gateway_error_not_a_crash(self) -> None:
        with self.urlopen([self.http_error(503)] * rt.ID_TOKEN_ATTEMPTS):
            with self.assertRaisesRegex(rt.GatewayError, "no OIDC ID token after 3 attempts: HTTP 503"):
                rt.id_token("rt-train-gateway", sleep=self.sleeps.append)
        self.assertEqual(len(self.calls), rt.ID_TOKEN_ATTEMPTS)

    def test_a_refused_token_request_is_not_retried(self) -> None:
        with self.urlopen([self.http_error(403)]):
            with self.assertRaisesRegex(rt.GatewayError, "no OIDC ID token: HTTP 403"):
                rt.id_token("rt-train-gateway", sleep=self.sleeps.append)
        self.assertEqual((len(self.calls), self.sleeps), (1, []))

    def test_a_failed_token_while_waiting_counts_as_a_failed_gateway_call(self) -> None:
        # The run's wait loop retries a GatewayError and ends cleanly after MAX_GATEWAY_FAILURES; before, the
        # token service's 503 escaped it as a traceback and failed the job.
        outcomes: list[Any] = [self.http_error(503)] * (rt.ID_TOKEN_ATTEMPTS * rt.MAX_GATEWAY_FAILURES)
        with self.urlopen(outcomes):
            plans: list[dict[str, Any]] = [{"actions": [], "wait": {"busy": True}}]

            def call(payload: dict[str, Any]) -> dict[str, Any]:
                if payload["phase"] == "fix":
                    return plans[0]
                rt.id_token("rt-train-gateway", sleep=self.sleeps.append)
                raise AssertionError("unreachable: the token never arrives")

            ctx: Any = rt.Context(repo=REPO, default_branch="mainline", token="t", mode="live",
                                  workdir=Path(tempfile.mkdtemp()), api=lambda *a, **k: None, download=lambda u, n: b"")
            clock: list[float] = [0.0]

            def tick(s: float) -> None:
                clock[0] += s

            conv: Any = rt.converse(ctx, call, first=FIRST, wait_s=3600.0, now=lambda: clock[0], sleep=tick,
                                    poll_s=1.0)
        self.assertTrue(conv.failed)
        self.assertIn("the gateway failed 3 times while waiting: no OIDC ID token after 3 attempts", conv.ended)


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

    def dispatch(self, repos: frozenset[str] | str = CLI, tokens: dict[str, str] | None = None,
                 api: DispatchApi | None = None, version: str = "0.15.2",
                 package: str = "openjd-sessions") -> list[dict[str, Any]]:
        self.api = api or DispatchApi()
        self.tokens_used: list[str] = []

        def api_for(token: str) -> DispatchApi:
            self.tokens_used.append(token)
            return self.api

        named: frozenset[str] = rt.parse_repos(repos) if isinstance(repos, str) else repos
        return rt.dispatch_children(named, package, version, BOTH_TOKENS if tokens is None else tokens, api_for,
                                    sleep=lambda s: None)

    def test_a_listed_repository_is_dispatched_on_its_default_branch_only(self) -> None:
        (result,) = self.dispatch()
        self.assertEqual(result, {"repo": CLI, "ok": True, "status": 204, "outcome": "dispatched", "error": ""})
        self.assertEqual(self.api.calls, [("GET", f"/repos/{CLI}", None), (
            "POST", f"/repos/{CLI}/actions/workflows/release_train.yml/dispatches", {"ref": "trunk"})])

    def test_no_token_skips_dispatch_without_calling_github(self) -> None:
        (result,) = self.dispatch(tokens={})
        self.assertEqual((result["ok"], result["outcome"]), (False, "no-token"))
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.tokens_used, [])

    def test_each_repository_gets_the_token_of_its_own_org(self) -> None:
        cli, wa = sorted(self.dispatch(f"{CLI} {WA}"), key=lambda r: r["repo"] != CLI)
        self.assertEqual((cli["outcome"], wa["outcome"]), ("dispatched", "dispatched"))
        self.assertEqual(sorted(self.tokens_used), sorted([OPENJD_TOKEN, AWS_DEADLINE_TOKEN]))

    def test_the_owner_matches_its_org_case_insensitively(self) -> None:
        for repo, token in (("openjobdescription/openjd-cli", OPENJD_TOKEN),
                            ("AWS-Deadline/deadline-cloud-worker-agent", AWS_DEADLINE_TOKEN)):
            with self.subTest(repo=repo):
                (result,) = self.dispatch(repo)
                self.assertEqual(result["outcome"], "dispatched")
                self.assertEqual(self.tokens_used, [token])

    def test_a_missing_org_token_skips_only_that_orgs_repositories(self) -> None:
        for tokens, skipped, dispatched, used in (
                ({"aws-deadline": AWS_DEADLINE_TOKEN}, CLI, WA, AWS_DEADLINE_TOKEN),
                ({"openjobdescription": OPENJD_TOKEN}, WA, CLI, OPENJD_TOKEN)):
            with self.subTest(tokens=sorted(tokens)):
                by_repo = {r["repo"]: r for r in self.dispatch(f"{CLI} {WA}", tokens=tokens)}
                self.assertEqual((by_repo[skipped]["ok"], by_repo[skipped]["outcome"]), (False, "no-token"))
                self.assertEqual((by_repo[dispatched]["ok"], by_repo[dispatched]["outcome"]), (True, "dispatched"))
                # Never the other org's token for the skipped repository.
                self.assertEqual(self.tokens_used, [used])
                self.assertEqual([c[1] for c in self.api.calls if c[0] == "POST"],
                                 [f"/repos/{dispatched}/actions/workflows/release_train.yml/dispatches"])

    def test_an_unknown_owner_is_refused_without_calling_github(self) -> None:
        for repo in ("example-owner/openjd-cli", "OpenJobDescription-x/openjd-cli", "aws/deadline-cloud-worker-agent"):
            with self.subTest(repo=repo):
                (result,) = self.dispatch(repo)
                self.assertEqual((result["ok"], result["outcome"]), (False, "refused"))
                self.assertIn("neither OpenJobDescription nor aws-deadline", result["error"])
                self.assertEqual(self.api.calls, [])
                self.assertEqual(self.tokens_used, [])

    def test_a_malformed_repository_is_refused_without_calling_github(self) -> None:
        for repo in ("OpenJobDescription/cli/../../x", "OpenJobDescription/..", "OpenJobDescription", "a b/c",
                     "OpenJobDescription/x%0A"):
            with self.subTest(repo=repo):
                (result,) = self.dispatch(frozenset({repo}))
                self.assertEqual((result["ok"], result["outcome"]), (False, "refused"))
                self.assertIn("only release_train.yml of an owner/repo", result["error"])
                self.assertEqual((self.api.calls, self.tokens_used), ([], []))

    def test_a_default_branch_that_is_not_a_branch_name_is_refused(self) -> None:
        for branch in ("a..b", "-x", "x y", ""):
            with self.subTest(branch=branch):
                (result,) = self.dispatch(api=DispatchApi(default_branch=branch))
                self.assertEqual((result["ok"], result["outcome"]), (False, "refused"))
                self.assertEqual([c[0] for c in self.api.calls], ["GET"])

    def test_an_unreadable_repository_fails_without_a_dispatch(self) -> None:
        class Unreadable(DispatchApi):
            def __call__(self, method: str, path: str, body: Any = None) -> Any:
                self.calls.append((method, path, body))
                raise rt.ApiError(404, "Not Found")

        (result,) = self.dispatch(api=Unreadable())
        self.assertEqual((result["ok"], result["status"], result["outcome"]), (False, 404, "failed"))
        self.assertEqual([c[0] for c in self.api.calls], ["GET"])

    def test_a_server_error_is_retried_and_a_rejected_token_is_not(self) -> None:
        api = DispatchApi()
        api.statuses = [502, 502, 204]
        (result,) = self.dispatch(api=api)
        self.assertTrue(result["ok"])
        self.assertEqual(len([c for c in api.calls if c[0] == "POST"]), 3)
        (result,) = self.dispatch(api=DispatchApi(status=401))
        self.assertEqual((result["ok"], result["status"], result["outcome"]), (False, 401, "failed"))
        self.assertEqual(len([c for c in self.api.calls if c[0] == "POST"]), 1)

    def test_the_token_never_appears_in_a_result(self) -> None:
        for api in (DispatchApi(), DispatchApi(status=403), DispatchApi(status=500)):
            results = self.dispatch(f"{CLI} {WA}", api=api)
            self.assertNotIn(OPENJD_TOKEN, rt.json.dumps(results))
            self.assertNotIn(AWS_DEADLINE_TOKEN, rt.json.dumps(results))

    def test_a_release_without_a_package_and_x_y_z_version_dispatches_nothing(self) -> None:
        for package, version in (("openjd-sessions", "1.0"), ("openjd-sessions", "v0.15.2"), ("openjd sessions",
                                                                                                "0.15.2")):
            with self.subTest(package=package, version=version):
                with self.assertRaisesRegex(rt.DispatchInputError, "names no package and X.Y.Z version"):
                    self.dispatch(version=version, package=package)
                self.assertEqual((self.api.calls, self.tokens_used), ([], []))

    def test_the_callers_list_parses_commas_spaces_and_lines(self) -> None:
        self.assertEqual(rt.parse_repos(" a/b,c/d\n e/f  "), frozenset({"a/b", "c/d", "e/f"}))
        self.assertEqual(rt.parse_repos(""), frozenset())


class TestInvoke(TestCase):
    """The gateway is named by its function name, or by its full ARN when it lives in another account."""

    ARN = "arn:aws:lambda:us-east-2:111122223333:function:rt-train-gateway"

    def invoke(self, function: str) -> tuple[dict[str, Any], list[list[str]]]:
        argv: list[list[str]] = []

        def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv.append(list(args))
            Path(args[-1]).write_text(json.dumps({"actions": []}))
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"StatusCode": 200}), stderr="")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt.subprocess, "run", fake_run):
            reply = rt.invoke(function, {"phase": "fix"}, Path(tmp))
        return reply, argv

    def test_an_arn_is_invoked_as_is_in_its_own_region(self) -> None:
        reply, argv = self.invoke(self.ARN)
        self.assertEqual(reply, {"actions": []})
        (args,) = argv
        self.assertEqual(args[args.index("--function-name") + 1], self.ARN)
        self.assertEqual(args[args.index("--region") + 1], "us-east-2")

    def test_a_qualified_arn_keeps_its_qualifier(self) -> None:
        _, argv = self.invoke(f"{self.ARN}:live")
        (args,) = argv
        self.assertEqual(args[args.index("--function-name") + 1], f"{self.ARN}:live")
        self.assertEqual(args[args.index("--region") + 1], "us-east-2")

    def test_a_function_name_uses_the_configured_region(self) -> None:
        _, argv = self.invoke("rt-train-gateway")
        (args,) = argv
        self.assertEqual(args[args.index("--function-name") + 1], "rt-train-gateway")
        self.assertNotIn("--region", args)

    def test_a_malformed_gateway_is_refused_before_invoking(self) -> None:
        for function in ("", "arn:aws:s3:::example-bucket", "arn:aws:lambda:us-east-2:1234:function:fn",
                         "fn --debug", "arn:aws:lambda:us-east-2:111122223333:function:", "x" * 65):
            with self.subTest(function=function), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(rt.subprocess, "run") as run:
                with self.assertRaisesRegex(rt.GatewayError, "gateway must be a Lambda function name or ARN"):
                    rt.invoke(function, {"phase": "fix"}, Path(tmp))
                run.assert_not_called()
                self.assertEqual(list(Path(tmp).iterdir()), [])


class TestWorkflowConfiguration(TestCase):
    """The gateway and its region come from the caller's variables first, so no caller or code change is needed
    to point the train at a gateway in another account."""

    WORKFLOW = (Path(__file__).parents[1] / ".github" / "workflows" / "reusable_release_train.yml").read_text()

    def test_both_fix_jobs_prefer_the_gateway_variable(self) -> None:
        self.assertEqual(self.WORKFLOW.count(
            "RT_GATEWAY_FUNCTION: ${{ vars.RELEASE_TRAIN_GATEWAY || inputs.gateway_function }}"), 2)
        self.assertNotIn("RT_GATEWAY_FUNCTION: ${{ inputs.gateway_function }}", self.WORKFLOW)

    def test_the_region_prefers_the_region_variable(self) -> None:
        self.assertIn("aws-region: ${{ vars.RELEASE_TRAIN_REGION || inputs.aws_region }}", self.WORKFLOW)
        self.assertNotIn("aws-region: ${{ inputs.aws_region }}", self.WORKFLOW)


# -- the reusable workflow's structure ---------------------------------------------
#
# The repository's tests use only the standard library, so the workflow is read with a small reader for the block
# mappings and step lists GitHub workflows use (no flow collections or anchors beyond `{}`). It is enough to
# address a job, a step and a key by path.

WORKFLOW_PATH = Path(__file__).parents[1] / ".github" / "workflows" / "reusable_release_train.yml"


def _has_runner_bash() -> bool:
    """Whether `bash` here is a bash 4 or later, like ubuntu-latest's (the steps use `${var,,}`). Windows' `bash`
    is WSL's launcher, usually with no distribution installed, and macOS ships bash 3.2."""
    if os.name == "nt":
        return False
    try:
        return subprocess.run(["bash", "-c", 'x=A; [ "${x,,}" = a ]'], capture_output=True, check=False,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


HAS_RUNNER_BASH: bool = _has_runner_bash()


def skip_without_runner_bash(test: TestCase) -> None:
    """The workflow's run steps are bash on ubuntu-latest; they are tested only where `bash` behaves the same."""
    if not HAS_RUNNER_BASH:
        test.skipTest("the workflow's bash run steps need bash 4 or later, as on ubuntu-latest")


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _children(lines: list[str]) -> dict[str, list[str]]:
    """The keys of a block mapping, each with the lines below it (its value's block)."""
    if not lines:
        return {}
    base: int = _indent(lines[0])
    out: dict[str, list[str]] = {}
    key: str = ""
    for line in lines:
        if _indent(line) == base and not line.lstrip().startswith("- "):
            key, _, rest = line.strip().partition(":")
            out[key] = [rest.strip()] if rest.strip() else []
        elif key:
            out[key].append(line)
    return out


def _scalar(value: list[str]) -> str:
    """A key's scalar value, with a `|` block joined by newlines and a quoted string unquoted."""
    if value and value[0][:1] in ("|", ">"):
        body: list[str] = value[1:]
        cut: int = min(_indent(line) for line in body)
        if value[0].startswith(">"):
            return " ".join(line.strip() for line in body)
        return "\n".join(line[cut:] for line in body) + "\n"
    (text,) = value
    text = text.split(" #", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return text


def _items(lines: list[str]) -> list[list[str]]:
    """The items of a block sequence, each re-indented as a block mapping."""
    items: list[list[str]] = []
    for line in lines:
        stripped: str = line.lstrip(" ")
        if stripped.startswith("- "):
            items.append([" " * (_indent(line) + 2) + stripped[2:]])
        elif items:
            items[-1].append(line)
    return items


class Workflow:
    def __init__(self, text: str) -> None:
        self.text = text
        self.top: dict[str, list[str]] = _children(_lines(text))

    def job(self, name: str) -> dict[str, list[str]]:
        return _children(_children(self.top["jobs"])[name])

    def jobs(self) -> list[str]:
        return list(_children(self.top["jobs"]))

    def steps(self, job: str) -> list[dict[str, list[str]]]:
        return [_children(item) for item in _items(self.job(job)["steps"])]

    def step(self, job: str, name: str) -> dict[str, list[str]]:
        (found,) = [s for s in self.steps(job) if _scalar(s["name"]) == name]
        return found

    def inputs(self) -> dict[str, dict[str, list[str]]]:
        call: dict[str, list[str]] = _children(_children(self.top["on"])["workflow_call"])
        return {k: _children(v) for k, v in _children(call["inputs"]).items()}


def _expression(value: str) -> str:
    """The body of a `${{ ... }}` expression, whitespace collapsed."""
    text: str = value.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    return " ".join(text.split())


class TestReaderOfTheWorkflow(TestCase):
    """The small reader above, on a known document, so the structure tests below rest on it."""

    DOC = ("on:\n  workflow_call:\n    inputs:\n      a:\n        default: \"x\"\n"
           "jobs:\n  j:\n    if: ${{ a }}\n    permissions: {}\n    steps:\n      - name: one\n        run: |\n"
           "          echo 1\n          echo 2\n      - name: two # c\n        with:\n          k: v # note\n")

    def test_it_reads_jobs_steps_inputs_and_block_scalars(self) -> None:
        wf = Workflow(self.DOC)
        self.assertEqual(wf.jobs(), ["j"])
        self.assertEqual(_scalar(wf.job("j")["if"]), "${{ a }}")
        self.assertEqual(_scalar(wf.job("j")["permissions"]), "{}")
        self.assertEqual([_scalar(s["name"]) for s in wf.steps("j")], ["one", "two"])
        self.assertEqual(_scalar(wf.step("j", "one")["run"]), "echo 1\necho 2\n")
        self.assertEqual(_scalar(_children(wf.step("j", "two")["with"])["k"]), "v")
        self.assertEqual(_scalar(wf.inputs()["a"]["default"]), "x")


class TestAccountIdMasking(TestCase):
    """The AWS account id stays out of the public log: configure-aws-credentials masks the role's account before
    any step that names the gateway, and the script masks a gateway ARN and redacts account ids from AWS errors."""

    wf = Workflow(WORKFLOW_PATH.read_text())
    ARN = "arn:aws:lambda:us-east-2:111122223333:function:rt-train-gateway"

    def test_configure_aws_credentials_masks_the_account_id(self) -> None:
        for job in ("fix", "fix-poll"):
            with self.subTest(job=job):
                step = self.wf.step(job, "Configure AWS credentials (OIDC; may invoke the gateway only)")
                self.assertEqual(_scalar(_children(step["with"])["mask-aws-account-id"]), "true")

    def test_no_step_names_the_gateway_before_the_account_id_is_masked(self) -> None:
        # One step per job that talks to the gateway (the two fix jobs); no other job, the token-holding ones
        # included, has an AWS credential or names the gateway.
        for job, count in [(j, 1 if j in ("fix", "fix-poll") else 0) for j in self.wf.jobs()]:
            with self.subTest(job=job):
                users: list[int] = [i for i, s in enumerate(self.wf.steps(job))
                                    if "RELEASE_TRAIN_GATEWAY" in "\n".join(line for v in s.values() for line in v)]
                self.assertEqual(len(users), count)
                if count:
                    names: list[str] = [_scalar(s["name"]) for s in self.wf.steps(job)]
                    configure: int = names.index("Configure AWS credentials (OIDC; may invoke the gateway only)")
                    self.assertTrue(all(i > configure for i in users), (names, users))

    def masks(self, function: str) -> list[str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rt.mask_gateway(function)
        return out.getvalue().splitlines()

    def test_a_gateway_arn_and_its_account_are_masked(self) -> None:
        self.assertEqual(self.masks(self.ARN), [f"::add-mask::{self.ARN}", "::add-mask::111122223333"])

    def test_a_gateway_name_needs_no_mask(self) -> None:
        self.assertEqual(self.masks("rt-train-gateway"), [])

    def test_both_fix_commands_mask_the_gateway_first(self) -> None:
        for command, entry in (("fix", rt.run_fix), ("fix-poll", rt.run_fix_poll)):
            with self.subTest(command=command), \
                    mock.patch.dict(os.environ, {"RT_GATEWAY_FUNCTION": self.ARN, "GITHUB_EVENT_NAME": "schedule",
                                                 "RT_MODE": "live", "GITHUB_REF": "refs/heads/elsewhere",
                                                 "GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "t",
                                                 "RT_GATEWAY_AUDIENCE": "aud"}), \
                    mock.patch.object(rt, "github_api", lambda t, base="": lambda *a, **k: {"default_branch": "trunk"}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    entry()
                self.assertEqual(out.getvalue().splitlines()[:2],
                                 [f"::add-mask::{self.ARN}", "::add-mask::111122223333"])

    def failed_invoke(self, stderr: str) -> str:
        def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 254, stdout="", stderr=stderr)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt.subprocess, "run", fake_run):
            with self.assertRaisesRegex(rt.GatewayError, "aws lambda invoke failed") as caught:
                rt.invoke("rt-train-gateway", {"phase": "fix"}, Path(tmp))
        return str(caught.exception)

    def test_aws_cli_errors_lose_their_account_ids(self) -> None:
        text = self.failed_invoke(
            "An error occurred (AccessDeniedException): User: arn:aws:sts::444455556666:assumed-role/r/GitHubActions "
            "is not authorized to perform: lambda:InvokeFunction on resource: "
            "arn:aws:lambda:us-west-2:111122223333:function:rt-train-gateway")
        self.assertNotIn("444455556666", text)
        self.assertNotIn("111122223333", text)
        self.assertIn("arn:aws:sts::***:assumed-role/r/GitHubActions", text)
        self.assertIn("arn:aws:lambda:us-west-2:***:function:rt-train-gateway", text)

    def test_other_numbers_survive_the_redaction(self) -> None:
        text = self.failed_invoke("Read timeout on endpoint after 60 seconds; request 1234567890123 x12345678901")
        self.assertIn("1234567890123", text)
        self.assertIn("x12345678901", text)

    def test_a_gateway_refusal_loses_its_account_ids(self) -> None:
        def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            Path(args[-1]).write_text(json.dumps({"errorMessage": "no such role in 444455556666"}))
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"FunctionError": "Unhandled"}), stderr="")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt.subprocess, "run", fake_run):
            with self.assertRaisesRegex(rt.GatewayError, r"^the gateway refused: no such role in \*\*\*$"):
                rt.invoke("rt-train-gateway", {"phase": "fix"}, Path(tmp))


class TestScriptSource(TestCase):
    """The privileged script comes from exactly the repository and commit of this workflow file (job.workflow_*),
    so the IAM role's job_workflow_ref pin covers the script too and no caller can choose another."""

    wf = Workflow(WORKFLOW_PATH.read_text())

    def test_no_caller_input_names_the_script_source(self) -> None:
        self.assertNotIn("tooling_repository", self.wf.inputs())
        self.assertNotIn("tooling_ref", self.wf.inputs())
        self.assertNotIn("inputs.tooling", self.wf.text)

    def test_the_script_is_checked_out_from_the_workflows_own_commit(self) -> None:
        step = self.wf.step("route", "Check out the release-train script")
        with_ = _children(step["with"])
        self.assertEqual(_scalar(with_["repository"]), "${{ job.workflow_repository }}")
        self.assertEqual(_scalar(with_["ref"]), "${{ job.workflow_sha }}")
        self.assertEqual(_scalar(with_["persist-credentials"]), "false")
        self.assertEqual(_scalar(with_["sparse-checkout"]), ".github/scripts")

    def source_check(self, repository: str, sha: str) -> tuple[int, str]:
        skip_without_runner_bash(self)
        step = self.wf.step("route", "Check the release-train script's source")
        self.assertEqual(_scalar(_children(step["env"])["RT_WORKFLOW_REPOSITORY"]), "${{ job.workflow_repository }}")
        self.assertEqual(_scalar(_children(step["env"])["RT_WORKFLOW_SHA"]), "${{ job.workflow_sha }}")
        proc = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", _scalar(step["run"])], capture_output=True,
                              text=True, check=False, env={"PATH": os.environ["PATH"],
                                                           "RT_WORKFLOW_REPOSITORY": repository,
                                                           "RT_WORKFLOW_SHA": sha})
        return proc.returncode, proc.stdout

    def test_the_source_is_checked_before_the_checkout(self) -> None:
        names: list[str] = [_scalar(s["name"]) for s in self.wf.steps("route")]
        self.assertEqual(names[:2], ["Check the release-train script's source", "Check out the release-train script"])

    def test_the_source_check_logs_the_repository_and_commit(self) -> None:
        code, out = self.source_check("example-owner/.github", "a" * 40)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), f"The release-train script comes from example-owner/.github at {'a' * 40}, "
                                      "this workflow's own commit.")

    def test_a_missing_or_malformed_source_fails_the_job(self) -> None:
        for repository, sha in (("", "a" * 40), ("example-owner/.github", ""), ("example-owner/.github", "a" * 39),
                                ("example-owner/.github", "main"), ("a/b/c", "a" * 40), ("-x/y", "a" * 40)):
            with self.subTest(repository=repository, sha=sha):
                code, out = self.source_check(repository, sha)
                self.assertEqual(code, 1)
                self.assertIn("::error::", out)


def _body(job: dict[str, list[str]]) -> str:
    return "\n".join(f"{k}: {line}" for k, v in job.items() for line in v)


if __name__ == "__main__":
    unittest_main()
