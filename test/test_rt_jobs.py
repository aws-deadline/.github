# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's write-side jobs (release_train.py): open-pr (the only PR-token code), write (the bundle push and
# PR update), fix (the gateway's fix phase), release-bump, and the script's entry point. The children's dispatch is in
# test_release_train.py.

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

from rt_helpers import SCRIPTS, commit, init_repo, sh

import release_train as rt


REPO = "OpenJobDescription/openjd-cli"


HEAD = "b" * 40


BOT = {"login": "github-actions[bot]"}


BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def bot_commit(sha: str = HEAD, message: str = "feat!: Require openjd-model 0.19\n\nSigned-off-by: x") -> dict[str, Any]:
    return {"sha": sha, "author": BOT, "commit": {"message": message, "author": {"email": BOT_EMAIL}}}


class PrApi:
    """The GitHub REST calls open-pr makes, recorded; `prs` holds the repository's pull requests."""

    def __init__(self, prs: dict[int, dict[str, Any]] | None = None,
                 commits: dict[int, list[dict[str, Any]]] | None = None,
                 compare: list[dict[str, Any]] | None = None) -> None:
        self.prs = prs or {}
        self.commits = commits or {}
        self.compare = compare if compare is not None else [bot_commit()]
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        base = f"/repos/{REPO}"
        if (method, path) == ("GET", base):
            return {"default_branch": "mainline"}
        if method == "GET" and path.startswith(f"{base}/pulls?"):
            return [p for p in self.prs.values() if p["state"] == "open"]
        if method == "GET" and path.startswith(f"{base}/compare/"):
            return {"commits": self.compare}
        for number, pr in self.prs.items():
            if path == f"{base}/pulls/{number}" and method == "GET":
                return pr
            if path == f"{base}/pulls/{number}/commits":
                return self.commits.get(number, [bot_commit()])
            if path == f"{base}/pulls/{number}" and method == "PATCH":
                pr.update(body)
                return pr
        if (method, path) == ("POST", f"{base}/pulls"):
            return {"number": 40, "html_url": f"https://github.com/{REPO}/pull/40"}
        raise AssertionError((method, path))


def open_pr_state(**fields: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {"number": 12, "state": "open", "labels": [], "html_url": "https://github.com/x/pull/12",
                          "head": {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": REPO}},
                          "base": {"ref": "mainline"}}
    pr.update(fields)
    return pr


def doc(**fields: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"action": "reopen", "repo": REPO, "head": "bot/rt-bump", "head_sha": HEAD, "base": "mainline",
                         "number": 12, "title": "", "body": ""}
    d.update(fields)
    return d


class TestOpenPrDoc(TestCase):
    def test_a_well_formed_doc_parses(self) -> None:
        self.assertEqual(rt.parse_open_pr_doc(json.dumps(doc())), doc())
        create = doc(action="create", number=0, title="feat!: Require openjd-model 0.19", body="notes")
        self.assertEqual(rt.parse_open_pr_doc(json.dumps(create)), create)

    def test_every_malformed_field_is_refused(self) -> None:
        cases: dict[str, Any] = {
            "not JSON": "{",
            "a list": [],
            "an extra key": {**doc(), "labels": []},
            "a missing key": {k: v for k, v in doc().items() if k != "base"},
            "an unknown action": doc(action="merge"),
            "a foreign-looking repo": doc(repo="a/b/c"),
            "a non-bot head": doc(head="main"),
            "another bot branch": doc(head="bot/other"),
            "a release branch": doc(head="bot/release-0.19.0"),
            "a short sha": doc(head_sha="abc"),
            "a boolean number": doc(number=True),
            "reopen without a number": doc(number=0),
            "create with a number": doc(action="create", number=3, title="t"),
            "create without a title": doc(action="create", number=0, title=""),
            "a two-line title": doc(action="create", number=0, title="a\nb"),
            "a huge body": doc(action="create", number=0, title="t", body="x" * (rt.MAX_BODY + 1)),
        }
        for name, value in cases.items():
            with self.subTest(name), self.assertRaises(rt.OpenPrInputError):
                rt.parse_open_pr_doc(value if isinstance(value, str) else json.dumps(value))


class TestOpenPr(TestCase):
    def test_an_updated_bot_pr_is_closed_and_reopened_with_the_pr_token_so_ci_runs(self) -> None:
        api = PrApi({12: open_pr_state()})
        out = rt.open_pr(doc(), api, REPO)
        self.assertEqual(out, {"action": "reopen", "number": 12, "url": "https://github.com/x/pull/12"})
        patches = [(p, b) for m, p, b in api.calls if m == "PATCH"]
        self.assertEqual(patches, [(f"/repos/{REPO}/pulls/12", {"state": "closed"}),
                                   (f"/repos/{REPO}/pulls/12", {"state": "open"})])

    def test_a_head_github_reports_late_is_waited_for(self) -> None:
        state = open_pr_state(head={"ref": "bot/rt-bump", "sha": "f" * 40, "repo": {"full_name": REPO}})
        api = PrApi({12: state})
        slept: list[float] = []

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            state["head"]["sha"] = HEAD  # the push shows up

        self.assertEqual(rt.open_pr(doc(), api, REPO, sleep=sleep)["action"], "reopen")
        self.assertEqual(slept, [5.0])

    def test_a_new_pr_is_created_with_the_pr_token(self) -> None:
        api = PrApi()
        create = doc(action="create", number=0, title="feat!: Require openjd-model 0.19", body="b")
        self.assertEqual(rt.open_pr(create, api, REPO)["number"], 40)
        posts = [b for m, p, b in api.calls if m == "POST"]
        self.assertEqual(posts, [{"title": "feat!: Require openjd-model 0.19", "body": "b", "head": "bot/rt-bump",
                                  "base": "mainline"}])

    def test_agent_modified_prs_never_get_the_pr_token(self) -> None:
        agent = bot_commit("d" * 40, "fix: rename\n\nAgent-Session: s-1\nAgent-Model: m")
        person = {"sha": "e" * 40, "author": {"login": "someone"},
                  "commit": {"message": "fix: x", "author": {"email": "s@example.com"}}}
        cases: dict[str, PrApi] = {
            "agent-modified": PrApi({12: open_pr_state(labels=[{"name": "agent-modified"}])}),
            "needs-human": PrApi({12: open_pr_state(labels=[{"name": "needs-human"}])}),
            "Agent-Session": PrApi({12: open_pr_state()}, {12: [bot_commit("c" * 40), {**agent, "sha": HEAD}]}),
            "not the train's": PrApi({12: open_pr_state()}, {12: [{**person, "sha": HEAD}]}),
        }
        for name, api in cases.items():
            with self.subTest(name), self.assertRaisesRegex(rt.Refused, name):
                rt.open_pr(doc(), api, REPO)
            self.assertEqual([c for c in api.calls if c[0] != "GET"], [])
        with self.subTest("create"), self.assertRaisesRegex(rt.Refused, "Agent-Session"):
            rt.open_pr(doc(action="create", number=0, title="t"), PrApi(compare=[{**agent, "sha": HEAD}]), REPO)

    def test_it_refuses_another_repo_branch_base_or_head(self) -> None:
        cases: dict[str, tuple[dict[str, Any], PrApi]] = {
            "another repository": (doc(repo="OpenJobDescription/openjd-model-for-python"),
                                   PrApi({12: open_pr_state()})),
            "not the default branch": (doc(base="release"), PrApi({12: open_pr_state()})),
            "head moved": (doc(), PrApi({12: open_pr_state(head={"ref": "bot/rt-bump", "sha": "f" * 40,
                                                                 "repo": {"full_name": REPO}})})),
            "a fork's PR": (doc(), PrApi({12: open_pr_state(head={"ref": "bot/rt-bump", "sha": HEAD,
                                                                  "repo": {"full_name": "x/y"}})})),
            "closed": (doc(), PrApi({12: open_pr_state(state="closed")})),
            "already open": (doc(action="create", number=0, title="t"), PrApi({12: open_pr_state()})),
        }
        for name, (d, api) in cases.items():
            with self.subTest(name), self.assertRaises(rt.Refused):
                rt.open_pr(d, api, REPO, sleep=lambda s: None)
            self.assertEqual([c for c in api.calls if c[0] != "GET"], [])

    def test_the_job_without_a_token_or_a_doc_does_nothing_and_never_prints_the_token(self) -> None:
        env = {"GITHUB_REPOSITORY": REPO, "RT_OPEN_PR_DOC": "", "RT_PR_TOKEN": "tok-123"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", out):
            self.assertEqual(rt.run_open_pr(), 0)
        with mock.patch.dict(os.environ, {**env, "RT_OPEN_PR_DOC": json.dumps(doc()), "RT_PR_TOKEN": ""}), \
                mock.patch("sys.stdout", out):
            self.assertEqual(rt.run_open_pr(), 0)
        with mock.patch.dict(os.environ, {**env, "RT_OPEN_PR_DOC": "{bad"}), mock.patch("sys.stdout", out):
            self.assertEqual(rt.run_open_pr(), 1)
        self.assertNotIn("tok-123", out.getvalue())


class WriteApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.prs: list[dict[str, Any]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET" and "/issues/" in path and path.endswith("/comments?per_page=100"):
            return self.comments
        if method == "POST" and path.endswith("/comments"):
            self.comments.append({"body": body["body"]})
            return {"html_url": "c"}
        if method == "GET" and "/pulls/" in path:
            return open_pr_state(number=int(path.rsplit("/", 1)[1]))
        if method == "PATCH" and "/pulls/" in path:
            return open_pr_state()
        if method == "POST" and path.endswith("/pulls"):
            return {"number": 41, "html_url": "u", "head": {"ref": body["head"], "repo": {"full_name": REPO}}}
        raise AssertionError((method, path))


class TestWrite(TestCase):
    """The write job: the plan job's bundle, checked, pushed to the one bot branch with the lease the plan saw."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        sh(self.tmp, "init", "--quiet", "--bare", "-b", "mainline", str(self.origin))
        work = init_repo(self.tmp / "work", "mainline")
        self.base = commit(work, {"pyproject.toml": "x\n", "CHANGELOG.md": "old\n"}, "init")
        sh(work, "push", "--quiet", str(self.origin), "mainline")
        self.work = work

    def make(self, branch: str, files: dict[str, str], message: str = "feat!: Require openjd-model 0.19") -> tuple[str, bytes]:
        sh(self.work, "switch", "--quiet", "-C", branch, self.base)
        tip = commit(self.work, files, message, bot=True)
        bundle = self.tmp / "b.bundle"
        sh(self.work, "bundle", "create", "--quiet", str(bundle), f"refs/heads/{branch}", f"^{self.base}")
        return tip, bundle.read_bytes()

    def ctx(self, api: Any) -> rt.Context:
        workdir = self.tmp / "wd"
        workdir.mkdir(exist_ok=True)
        return rt.Context(repo=REPO, default_branch="mainline", token="", mode="live", workdir=workdir, api=api,
                          download=lambda u, n: b"", remote_url=str(self.origin))

    def plan(self, tip: str, data: bytes, **fields: Any) -> dict[str, Any]:
        p: dict[str, Any] = {"kind": "bump", "action": "create", "branch": "bot/rt-bump", "base_sha": self.base,
                             "tip": tip, "lease": "", "number": 0, "title": "feat!: Require openjd-model 0.19",
                             "body": "body", "comment": "", "bundle_sha256": hashlib.sha256(data).hexdigest(),
                             "bundle_bytes": len(data)}
        p.update(fields)
        return rt.parse_plan(json.dumps(p))

    def test_a_bump_is_pushed_and_its_pr_is_left_to_the_pr_token(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        api = WriteApi()
        out = rt.write(self.plan(tip, data), data, self.ctx(api), has_pr_token=True)
        self.assertEqual(sh(self.tmp, f"--git-dir={self.origin}", "rev-parse", "refs/heads/bot/rt-bump"), tip)
        self.assertEqual(out, {"action": "create", "repo": REPO, "head": "bot/rt-bump", "head_sha": tip,
                               "base": "mainline", "number": 0, "title": "feat!: Require openjd-model 0.19",
                               "body": "body"})
        self.assertEqual([c for c in api.calls if c[0] != "GET"], [])

    def test_without_a_pr_token_the_pr_is_opened_with_github_token(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        api = WriteApi()
        self.assertIsNone(rt.write(self.plan(tip, data), data, self.ctx(api), has_pr_token=False))
        self.assertEqual([(m, p) for m, p, _ in api.calls if m == "POST"], [("POST", f"/repos/{REPO}/pulls")])

    def test_an_update_needs_the_exact_lease_and_retitles_the_pr(self) -> None:
        old_tip, old = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        sh(self.work, "push", "--quiet", str(self.origin), "bot/rt-bump")
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "z\n"}, "feat!: Require openjd-model 0.20")
        api = WriteApi()
        with self.assertRaisesRegex(rt.Refused, "changed since the plan"):
            rt.write(self.plan(tip, data, action="update", number=12, lease=self.base), data, self.ctx(api), True)
        out = rt.write(self.plan(tip, data, action="update", number=12, lease=old_tip,
                                 title="feat!: Require openjd-model 0.20"), data, self.ctx(api), True)
        self.assertEqual(out["action"], "reopen")
        self.assertEqual(sh(self.tmp, f"--git-dir={self.origin}", "rev-parse", "refs/heads/bot/rt-bump"), tip)
        self.assertIn(("PATCH", f"/repos/{REPO}/pulls/12", {"title": "feat!: Require openjd-model 0.20",
                                                            "body": "body"}), api.calls)

    def test_a_bump_may_change_only_the_pin_files(self) -> None:
        for path in ("CHANGELOG.md", "src/x.py", ".github/workflows/x.yml"):
            with self.subTest(path=path):
                tip, data = self.make("bot/rt-bump", {path: "evil\n"})
                with self.assertRaisesRegex(rt.Refused, "may not change"):
                    rt.write(self.plan(tip, data), data, self.ctx(WriteApi()), True)
        self.assertEqual(sh(self.tmp, f"--git-dir={self.origin}", "branch", "--list", "bot/*"), "")

    def test_a_tampered_bundle_is_refused(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        with self.assertRaisesRegex(rt.Refused, "sha256"):
            rt.write(self.plan(tip, data), data[:-1] + b"x", self.ctx(WriteApi()), True)

    def test_a_newer_release_on_an_agent_pr_is_one_comment(self) -> None:
        api = WriteApi()
        marker = "<!-- release-train: newer feat!: Require openjd-model 0.20 -->"
        p = rt.parse_plan(json.dumps({"kind": "bump", "action": "comment", "branch": "bot/rt-bump", "base_sha": self.base,
                                      "tip": self.base, "lease": "", "number": 12, "title": "", "body": "",
                                      "comment": f"newer\n{marker}", "bundle_sha256": "", "bundle_bytes": 0}))
        self.assertIsNone(rt.write(p, b"", self.ctx(api), True))
        self.assertIsNone(rt.write(p, b"", self.ctx(api), True))
        self.assertEqual(len(api.comments), 1)

    def test_the_plan_doc_is_parsed_strictly(self) -> None:
        tip, data = self.make("bot/rt-bump", {"pyproject.toml": "y\n"})
        good = {"kind": "bump", "action": "create", "branch": "bot/rt-bump", "base_sha": self.base, "tip": tip,
                "lease": "", "number": 0, "title": "t", "body": "", "comment": "",
                "bundle_sha256": hashlib.sha256(data).hexdigest(), "bundle_bytes": len(data)}
        for name, bad in {"bump on a release branch": {**good, "branch": "bot/release-1.2.3"},
                          "a release": {**good, "kind": "release"},
                          "a release on its branch": {**good, "kind": "release", "branch": "bot/release-1.2.3"},
                          "an extra key": {**good, "labels": ["agent-modified"]},
                          "a bad lease": {**good, "lease": "main"}}.items():
            with self.subTest(name), self.assertRaises(rt.Refused):
                rt.parse_plan(json.dumps(bad))


class FakeGateway:
    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = replies
        self.payloads: list[dict[str, Any]] = []

    def __call__(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.payloads.append(payload)
        return self.replies.pop(0) if self.replies else {"actions": [], "wait": {"busy": False}}


class TestFix(TestCase):
    def test_the_fix_request_names_only_identifiers(self) -> None:
        self.assertEqual(rt.fix_request("live", "12", HEAD, "991"),
                         {"phase": "fix", "mode": "live", "pr": 12, "head_sha": HEAD, "ci_run_id": 991})
        for bad in (("live", "0", HEAD, "1"), ("live", "1", "x", "1"), ("live", "1", HEAD, "-1"),
                    ("staging", "1", HEAD, "1"), ("Live", "1", HEAD, "1"), ("", "1", HEAD, "1"),
                    ("live", "1e3", HEAD, "1")):
            with self.subTest(bad=bad), self.assertRaises(rt.Refused):
                rt.fix_request(*bad)

    def test_a_fix_run_starts_with_phase_fix_then_waits_and_never_plans(self) -> None:
        gw = FakeGateway([{"status": "started", "actions": [], "wait": {"busy": True}},
                          {"actions": [{"kind": "comment", "id": "t|fix|0", "number": 12, "body": "hi"}],
                           "wait": {"busy": False}},
                          {"advanced": []}])
        api = WriteApi()
        ctx = rt.Context(repo=REPO, default_branch="mainline", token="", mode="live", workdir=Path("."), api=api,
                         download=lambda u, n: b"")
        conv = rt.converse(ctx, gw, first=rt.fix_request("live", "12", HEAD, "991"), wait_s=600, poll_s=1,
                           now=lambda: 0.0, sleep=lambda s: None)
        self.assertEqual([p["phase"] for p in gw.payloads], ["fix", "wait", "report"])
        self.assertTrue(conv.results[0]["ok"])
        self.assertEqual(api.comments, [{"body": "hi"}])


    def test_the_first_wait_carries_the_fix_train_id(self) -> None:
        # A train that has no ledger yet is busy only while the run names it in `advanced` (gateway busy()).
        gw = FakeGateway([{"status": "started", "train_id": "rt-fix-cli-bbbbbbbbbbbb", "actions": [],
                           "wait": {"busy": True, "trains": ["rt-fix-cli-bbbbbbbbbbbb"], "reason": "started"}}])
        ctx = rt.Context(repo=REPO, default_branch="mainline", token="", mode="live", workdir=Path("."),
                         api=WriteApi(), download=lambda u, n: b"")
        rt.converse(ctx, gw, first=rt.fix_request("live", "12", HEAD, "991"), wait_s=600, poll_s=1,
                    now=lambda: 0.0, sleep=lambda s: None)
        self.assertEqual(gw.payloads[1]["phase"], "wait")
        self.assertEqual(gw.payloads[1]["advanced"], ["rt-fix-cli-bbbbbbbbbbbb"])

    def test_a_refused_fix_is_a_notice_and_a_started_one_says_nothing(self) -> None:
        refused = rt.Conversation(plan={"status": "refused", "reason": "the CI run did not fail", "train_id": ""})
        self.assertEqual(rt.fix_notice(refused), "::notice::fix refused: the CI run did not fail")
        for status in ("started", "exists", ""):
            with self.subTest(status=status):
                self.assertEqual(rt.fix_notice(rt.Conversation(plan={"status": status, "reason": "r"})), "")

    def _run_fix_env(self, tmp: str) -> dict[str, str]:
        return {"RT_MODE": "live", "RT_FIX_PR": "12", "RT_FIX_HEAD_SHA": HEAD, "RT_FIX_RUN_ID": "991",
                "GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "t", "RT_GATEWAY_FUNCTION": "rt-train-gateway",
                "RT_GATEWAY_AUDIENCE": "rt-train-gateway", "GITHUB_REF": "refs/heads/mainline", "RUNNER_TEMP": tmp,
                "GITHUB_STEP_SUMMARY": ""}

    def test_a_refused_fix_does_not_fail_the_job(self) -> None:
        reply = {"status": "refused", "reason": "the PR is not open", "train_id": "", "actions": [],
                 "wait": {"busy": False, "trains": [], "reason": ""}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, self._run_fix_env(tmp)), \
                mock.patch.object(rt, "github_api", lambda token, base="": PrApi()), \
                mock.patch.object(rt, "id_token", lambda audience: "a.b.c"), \
                mock.patch.object(rt, "invoke", lambda f, payload, w: reply), \
                mock.patch("builtins.print") as printed:
            self.assertEqual(rt.run_fix(), 0)
        self.assertIn(mock.call("::notice::fix refused: the PR is not open"), printed.call_args_list)

    def test_a_gateway_error_fails_the_job(self) -> None:
        def refuse(function: str, payload: dict[str, Any], workdir: Path) -> dict[str, Any]:
            raise rt.GatewayError("the gateway refused: refusing: phase fix needs a workflow_run event, not push")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, self._run_fix_env(tmp)), \
                mock.patch.object(rt, "github_api", lambda token, base="": PrApi()), \
                mock.patch.object(rt, "id_token", lambda audience: "a.b.c"), \
                mock.patch.object(rt, "invoke", refuse), mock.patch("builtins.print") as printed:
            self.assertEqual(rt.run_fix(), 1)
        self.assertTrue(any("::error::the gateway refused" in str(c) for c in printed.call_args_list))


FIX_URL = "https://example-bucket.s3.us-west-2.amazonaws.com/trains/t/handoff/cli/pr/x.bundle?X-Amz-Signature=s"


def fix_ctx(api: Any = None, **fields: Any) -> rt.Context:
    args: dict[str, Any] = {"repo": REPO, "default_branch": "mainline", "token": "", "mode": "live",
                            "workdir": Path("/nonexistent"), "api": api if api is not None else WriteApi(),
                            "download": lambda u, n: b"", "fix": True}
    args.update(fields)
    return rt.Context(**args)


def fix_push(**fields: Any) -> dict[str, Any]:
    a: dict[str, Any] = {"kind": "push", "id": "t|fix|0", "branch": "bot/rt-bump", "tip": "a" * 40,
                         "base_sha": "b" * 40, "lease": "c" * 40, "bundle_url": FIX_URL, "bundle_sha256": "d" * 64,
                         "bundle_bytes": 10}
    a.update(fields)
    return a


class TestFixPhaseAllowlist(TestCase):
    """A fix job may write only the bump branch: push and open_or_update_pr of bot/rt-bump, pr_status, comment."""

    def test_the_fix_actions_on_the_bump_branch_are_allowed(self) -> None:
        ctx = fix_ctx()
        allowed: list[dict[str, Any]] = [
            fix_push(),
            {"kind": "open_or_update_pr", "id": "t|fix|1", "branch": "bot/rt-bump", "base": "mainline", "title": "t",
             "body": "b", "labels": ["agent-modified"]},
            {"kind": "pr_status", "id": "t|fix|2", "number": 12, "branch": "bot/rt-bump", "tip": "a" * 40},
            {"kind": "comment", "id": "t|fix|3", "number": 12, "body": "hi"}]
        for action in allowed:
            with self.subTest(kind=action["kind"]):
                self.assertEqual(rt.validate(action, ctx)["kind"], action["kind"])

    def test_every_other_kind_is_refused(self) -> None:
        ctx = fix_ctx()
        refused: list[dict[str, Any]] = [
            {"kind": "dispatch_workflow", "id": "t|fix|0", "workflow": "release_bump.yml", "ref": "mainline",
             "inputs": {}}]
        for action in refused:
            with self.subTest(kind=action["kind"]), \
                    self.assertRaisesRegex(rt.Refused, f"{action['kind']}: a fix may do only "):
                rt.validate(action, ctx)

    def test_any_branch_but_the_bump_branch_is_refused(self) -> None:
        ctx = fix_ctx()
        for branch in ("bot/release-1.2.3", "bot/rt-bump-2", "bot/other"):
            for action in (fix_push(branch=branch),
                           {"kind": "open_or_update_pr", "id": "t|fix|1", "branch": branch, "base": "mainline",
                            "title": "t", "body": "b"},
                           {"kind": "pr_status", "id": "t|fix|2", "number": 12, "branch": branch, "tip": "a" * 40}):
                with self.subTest(kind=action["kind"], branch=branch), \
                        self.assertRaisesRegex(rt.Refused, f"a fix may write only bot/rt-bump, not '{branch}'"):
                    rt.validate(action, ctx)

    def test_a_fix_push_needs_its_lease(self) -> None:
        action = fix_push()
        del action["lease"]
        with self.assertRaisesRegex(rt.Refused, "push: a fix push needs the lease"):
            rt.validate(action, fix_ctx())

    def test_outside_a_fix_job_the_generic_set_applies(self) -> None:
        # Not a fix job (release-bump): another bot branch and Release: Bump are validated by the generic rules.
        ctx = fix_ctx(fix=False)
        self.assertEqual(rt.validate(fix_push(branch="bot/other"), ctx)["branch"], "bot/other")
        self.assertEqual(rt.validate({"kind": "dispatch_workflow", "id": "t|0", "workflow": "release_bump.yml",
                                      "ref": "mainline", "inputs": {}}, ctx)["workflow"], "release_bump.yml")

    def test_a_fix_comment_must_be_on_the_bump_pr(self) -> None:
        class ReleasePrApi(WriteApi):
            def __call__(self, method: str, path: str, body: Any = None) -> Any:
                if method == "GET" and path.endswith("/pulls/13"):
                    return open_pr_state(number=13, head={"ref": "bot/release-1.2.3", "sha": HEAD,
                                                          "repo": {"full_name": REPO}})
                return super().__call__(method, path, body)

        api = ReleasePrApi()
        (result,) = rt.execute([{"kind": "comment", "id": "t|fix|3", "number": 13, "body": "hi"}], fix_ctx(api))
        self.assertFalse(result["ok"])
        self.assertIn("PR #13 is from bot/release-1.2.3, not bot/rt-bump", result["error"])
        self.assertEqual(api.comments, [])

    def test_the_fix_jobs_run_their_handoffs_in_fix_mode(self) -> None:
        for command, env in (("fix", {"RT_FIX_PR": "12", "RT_FIX_HEAD_SHA": HEAD, "RT_FIX_RUN_ID": "991"}),
                             ("fix-poll", {})):
            seen: list[rt.Context] = []

            def converse(ctx: rt.Context, call: Any, **kw: Any) -> rt.Conversation:
                seen.append(ctx)
                return rt.Conversation(plan={})

            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"RT_MODE": "live", "GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "gh",
                                                 "RT_GATEWAY_FUNCTION": "rt-train-gateway",
                                                 "RT_GATEWAY_AUDIENCE": "rt-train-gateway",
                                                 "GITHUB_REF": "refs/heads/mainline", "RUNNER_TEMP": tmp,
                                                 "GITHUB_STEP_SUMMARY": "", **env}), \
                    mock.patch.object(rt, "github_api", lambda token, base="": PrApi()), \
                    mock.patch.object(rt, "converse", converse), mock.patch("builtins.print"):
                self.assertEqual(rt.GH_COMMANDS[command](), 0)
                self.assertEqual([(c.fix, c.token) for c in seen], [(True, "gh")])


class FixPushApi:
    """GitHub for a fix push: the open bump PR, its labels, and where the bump branch was when it was labelled."""

    def __init__(self, origin: Path, head_repo: str = REPO) -> None:
        self.origin = origin
        self.head_repo = head_repo
        self.calls: list[tuple[str, str, Any]] = []
        self.labelled_at: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        base = f"/repos/{REPO}"
        if method == "GET" and path.startswith(f"{base}/pulls?"):
            return [open_pr_state(head={"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": self.head_repo}})]
        if method == "GET" and path == f"{base}/labels/agent-modified":
            raise rt.ApiError(404, "Not Found")
        if method == "POST" and path == f"{base}/labels":
            return {}
        if method == "POST" and path == f"{base}/issues/12/labels":
            self.labelled_at.append(sh(self.origin, "rev-parse", "refs/heads/bot/rt-bump"))
            return []
        raise AssertionError((method, path))


class TestFixPush(TestCase):
    """A fix train's push: only the agent's commits on the gated bump, after the PR is labelled agent-modified."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.origin = self.tmp / "origin.git"
        sh(self.tmp, "init", "--quiet", "--bare", "-b", "mainline", str(self.origin))
        self.work = init_repo(self.tmp / "work", "mainline")
        self.base = commit(self.work, {"pyproject.toml": "x\n", "src.py": "a\n"}, "init")
        sh(self.work, "push", "--quiet", str(self.origin), "mainline")
        sh(self.work, "switch", "--quiet", "-c", "bot/rt-bump")
        self.bump = commit(self.work, {"pyproject.toml": "y\n"}, "feat!: Require openjd-model 0.19", bot=True)
        sh(self.work, "push", "--quiet", str(self.origin), "bot/rt-bump")

    def agent(self, message: str = "fix: adapt to openjd-model 0.19\n\nAgent-Session: s1") -> str:
        return commit(self.work, {"src.py": f"{message[:20]}\n"}, message, bot=True)

    def action(self) -> tuple[dict[str, Any], bytes]:
        tip = sh(self.work, "rev-parse", "HEAD")
        out = self.tmp / f"{tip}.bundle"
        sh(self.work, "bundle", "create", "--quiet", str(out), "refs/heads/bot/rt-bump", f"^{self.base}")
        data = out.read_bytes()
        return fix_push(tip=tip, base_sha=self.base, lease=self.bump, bundle_sha256=hashlib.sha256(data).hexdigest(),
                        bundle_bytes=len(data)), data

    def run_push(self, api: FixPushApi) -> dict[str, Any]:
        action, data = self.action()
        workdir = self.tmp / "wd"
        workdir.mkdir(exist_ok=True)
        ctx = fix_ctx(api, workdir=workdir, download=lambda u, n: data, remote_url=str(self.origin))
        (result,) = rt.execute([action], ctx)
        return result

    def remote(self) -> str:
        return sh(self.origin, "rev-parse", "refs/heads/bot/rt-bump")

    def test_the_agents_commits_are_pushed_after_the_pr_is_labelled_agent_modified(self) -> None:
        self.agent()
        tip = self.agent("test: cover it\n\nSigned-off-by: a\nAgent-Session: s1")
        api = FixPushApi(self.origin)
        result = self.run_push(api)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.remote(), tip)
        # Labelled once, while the branch still held the gated bump: CI's next run sees an agent-modified PR.
        self.assertEqual(api.labelled_at, [self.bump])
        self.assertIn(("POST", f"/repos/{REPO}/issues/12/labels", {"labels": ["agent-modified"]}), api.calls)

    def test_a_commit_without_an_agent_session_trailer_is_refused_unpushed_and_unlabelled(self) -> None:
        self.agent()
        self.agent("fix: a commit the agent did not sign\n\nSigned-off-by: a")
        api = FixPushApi(self.origin)
        result = self.run_push(api)
        self.assertFalse(result["ok"])
        self.assertRegex(result["error"], r"push: commit [0-9a-f]{12} has no Agent-Session trailer")
        self.assertEqual(self.remote(), self.bump)
        self.assertEqual(api.labelled_at, [])

    def test_a_trailer_only_in_the_body_text_does_not_count(self) -> None:
        self.agent("fix: x\n\nThe message mentions Agent-Session: s1 inline.")
        result = self.run_push(FixPushApi(self.origin))
        self.assertFalse(result["ok"])
        self.assertIn("has no Agent-Session trailer", result["error"])
        self.assertEqual(self.remote(), self.bump)

    def test_a_push_with_no_agent_commit_is_refused(self) -> None:
        result = self.run_push(FixPushApi(self.origin))
        self.assertFalse(result["ok"])
        self.assertIn("push: a fix push must add the agent's commits on top of the lease", result["error"])

    def test_without_this_repositorys_open_bump_pr_nothing_is_pushed(self) -> None:
        self.agent()
        api = FixPushApi(self.origin, head_repo="someone/fork")
        result = self.run_push(api)
        self.assertFalse(result["ok"])
        self.assertIn(f"push: no open bot/rt-bump PR of {REPO} to label agent-modified", result["error"])
        self.assertEqual(self.remote(), self.bump)
        self.assertEqual(api.labelled_at, [])


class ReleaseBumpApi:
    def __init__(self, open_prs: list[dict[str, Any]]) -> None:
        self.open_prs = open_prs
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path))
        if (method, path) == ("GET", f"/repos/{REPO}"):
            return {"default_branch": "mainline"}
        if method == "GET" and path.startswith(f"/repos/{REPO}/pulls?"):
            return self.open_prs
        if method == "POST" and path.endswith("/dispatches"):
            return None
        raise AssertionError((method, path))


class TestReleaseBump(TestCase):
    def run_it(self, open_prs: list[dict[str, Any]]) -> ReleaseBumpApi:
        api = ReleaseBumpApi(open_prs)
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "t", "RT_MODE": "live",
                                          "GITHUB_STEP_SUMMARY": ""}), \
                mock.patch.object(rt, "github_api", lambda token, base="": api), mock.patch("builtins.print"):
            self.assertEqual(rt.run_release_bump(), 0)
        return api

    def test_an_open_bump_pr_of_this_repository_holds_the_release(self) -> None:
        api = self.run_it([{"head": {"ref": "bump/0.19.0", "repo": {"full_name": REPO}}}])
        self.assertFalse(any(m == "POST" for m, _ in api.calls))

    def test_a_forks_bump_branch_pr_does_not_hold_the_release(self) -> None:
        for head_repo in ({"full_name": "someone/fork"}, None):
            with self.subTest(head_repo=head_repo):
                api = self.run_it([{"head": {"ref": "bump/0.19.0", "repo": head_repo}}])
                self.assertIn(("POST", f"/repos/{REPO}/actions/workflows/release_bump.yml/dispatches"), api.calls)


class TestScriptEntryPoint(TestCase):
    """The jobs run `python release_train.py <command>`, so the script is __main__ while the rt_* modules import
    release_train: both must be one module, or `except rt.ApiError` in an rt_* module misses the script's errors."""

    def test_rt_modules_see_the_running_script_when_run_as_main(self) -> None:
        driver: str = (
            "import runpy, sys\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "sys.argv = ['release_train.py']\n"
            "try:\n"
            f"    runpy.run_path({str(SCRIPTS / 'release_train.py')!r}, run_name='__main__')\n"
            "except SystemExit:\n"
            "    pass\n"
            "import rt_route\n"
            "print(rt_route.rt.__name__, rt_route.rt.ApiError.__module__)\n"
        )
        out = subprocess.run([sys.executable, "-c", driver], check=True, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "__main__ __main__")


if __name__ == "__main__":
    unittest_main()
