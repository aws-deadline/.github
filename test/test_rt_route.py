# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The route table of the release train (rt_route.py): what one event runs. Every answer comes from the event payload
# and the GitHub API, never from a PR's content.

from __future__ import annotations

from typing import Any
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import release_train as rt
import rt_route

REPO = "OpenJobDescription/openjd-sessions-for-python"
SHA = "a" * 40
HEAD = "b" * 40
BOT = {"login": "github-actions[bot]"}
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
PULLS = f"/repos/{REPO}/commits/{SHA}/pulls"
TAGS = {f"/repos/{REPO}/tags?per_page=20": [{"name": "v0.19.0", "commit": {"sha": SHA}},
                                            {"name": "0.19.0", "commit": {"sha": SHA}},
                                            {"name": "0.18.0", "commit": {"sha": "c" * 40}}]}


class Api:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        assert method == "GET", (method, path)
        self.calls.append(path)
        if path not in self.responses:
            raise rt.ApiError(404, f"GET {path}: Not Found")
        return self.responses[path]


def bump_pr(**fields: Any) -> dict[str, Any]:
    return {"number": 12, "state": "open", "labels": [], "base": {"ref": "mainline"},
            "head": {"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": REPO}}, **fields}


def commits(*extra: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"sha": HEAD, "author": BOT, "commit": {"message": "feat!: Require openjd-model 0.19\n\nSigned-off-by: x",
                                                    "author": {"email": BOT_EMAIL}}}, *extra]


FIX_API = {f"/repos/{REPO}/pulls/12": bump_pr(), f"/repos/{REPO}/pulls/12/commits": commits()}


def merged(ref: str = "bot/rt-bump", repo: str = REPO, merged_at: str | None = "2026-12-01T00:00:00Z") -> dict:
    return {"number": 12, "merged_at": merged_at, "head": {"ref": ref, "repo": {"full_name": repo}}}


def push(*pulls: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    message = "feat!: Require openjd-model 0.19 (#12)"
    return "push", {"after": SHA, "head_commit": {"message": message}}, {PULLS: list(pulls)}


def publish(**fields: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    run = {"name": "Release: Publish", "conclusion": "success", "event": "push", "head_branch": "mainline",
           "path": ".github/workflows/release_publish.yml", "head_repository": {"full_name": REPO}, "head_sha": SHA}
    return "workflow_run", {"workflow_run": {**run, **fields}}, TAGS


def ci(api: dict[str, Any] | None = None, **fields: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    run = {"name": "Code Quality", "conclusion": "failure", "event": "pull_request", "id": 991,
           "head_branch": "bot/rt-bump", "head_sha": HEAD, "head_repository": {"full_name": REPO},
           "pull_requests": [{"number": 12}]}
    return "workflow_run", {"workflow_run": {**run, **fields}}, {**FIX_API, **(api or {})}


def route(event_name: str, event: dict[str, Any], api: Api, **kw: Any) -> rt_route.Route:
    args: dict[str, Any] = {"repo": REPO, "default_branch": "mainline", "ref": "refs/heads/mainline", "mode": "live",
                            "schedule": "", "release_input": "false", "ci_workflow": "Code Quality", "has_role": True,
                            "release_branch": "mainline", **kw}
    return rt_route.route(event_name, event, api=api, **args)


AGENT = {"sha": "d" * 40, "author": BOT, "commit": {"message": "fix: y\n\nAgent-Session: s1",
                                                    "author": {"email": BOT_EMAIL}}}
# (name, (event, payload, API answers), route keywords, expected kind, whether the API may be read at all)
CASES: list[tuple[str, tuple[str, dict[str, Any], dict[str, Any]], dict[str, Any], str, bool]] = [
    ("a schedule bumps", ("schedule", {}, {}), {"schedule": "17 6 * * *"}, "bump", True),
    ("a dispatch bumps", ("workflow_dispatch", {}, {}), {}, "bump", True),
    ("a release dispatch releases", ("workflow_dispatch", {}, {}), {"release_input": "true"}, "release", True),
    ("off the default branch", ("workflow_dispatch", {}, {}), {"ref": "refs/heads/feature"}, "none", True),
    ("an unknown mode", ("schedule", {}, {}), {"mode": "Live", "schedule": "17 6 * * *"}, "none", True),
    ("the bump PR's merge releases", push(merged()), {}, "release", True),
    ("an unmerged bump PR replans", push(merged(merged_at=None)), {}, "bump", True),
    ("a fork's bump PR replans", push(merged(repo="someone/fork")), {}, "bump", True),
    ("another branch replans", push(merged(ref="bot/rt-bump-2")), {}, "bump", True),
    ("Release: Bump's merge replans", push(merged(ref="bump/0.19.0")), {}, "bump", True),
    ("a publish dispatches the children", publish(), {}, "publish", True),
    ("a dispatched publish too", publish(event="workflow_dispatch"), {}, "publish", True),
    ("another workflow file", publish(path=".github/workflows/evil.yml"), {}, "none", False),
    ("a pull_request publish", publish(event="pull_request"), {}, "none", False),
    ("a fork's publish", publish(head_repository={"full_name": "someone/fork"}), {}, "none", False),
    ("a failed publish", publish(conclusion="failure"), {}, "none", False),
    ("a publish off the release branch", publish(), {"release_branch": "release"}, "none", False),
    ("a failed bump CI asks for a fix", ci(), {}, "fix", True),
    ("no role, no fix", ci(), {"has_role": False}, "none", False),
    ("a passing CI run", ci(conclusion="success"), {}, "none", True),
    ("a fork's CI run", ci(head_repository={"full_name": "someone/fork"}), {}, "none", False),
    ("another branch's CI run", ci(head_branch="bot/release-0.19.0"), {}, "none", True),
    ("another workflow's run", ci(name="CodeQL"), {}, "none", True),
    ("a push CI run", ci(event="push"), {}, "none", True),
    ("a foreign head on the PR", ci({f"/repos/{REPO}/pulls/12": bump_pr(
        head={"ref": "bot/rt-bump", "sha": HEAD, "repo": {"full_name": "someone/fork"}})}), {}, "none", True),
    ("an agent-modified PR", ci({f"/repos/{REPO}/pulls/12": bump_pr(labels=[{"name": "agent-modified"}])}), {},
     "none", True),
    ("an agent commit", ci({f"/repos/{REPO}/pulls/12/commits": commits(AGENT)}), {}, "none", True),
    ("a moved head", ci({f"/repos/{REPO}/pulls/12": bump_pr(
        head={"ref": "bot/rt-bump", "sha": "f" * 40, "repo": {"full_name": REPO}})}), {}, "none", True),
]


class TestRoute(TestCase):
    def test_each_event_routes_to_one_path(self) -> None:
        for name, (event_name, payload, answers), kw, kind, may_read in CASES:
            with self.subTest(name):
                api = Api(answers)
                got = route(event_name, payload, api, **kw)
                self.assertEqual(got.kind, kind)
                if kind == "none":
                    self.assertTrue(got.notice)
                if not may_read:
                    self.assertEqual(api.calls, [])

    def test_the_routes_carry_their_identifiers(self) -> None:
        got = route(*ci()[:2], Api(ci()[2]))
        self.assertEqual(rt_route.outputs(got), {"route": "fix", "fix_poll": "false", "version": "", "sha": "",
                                                 "pr": "12", "head_sha": HEAD, "run_id": "991"})
        got = route(*publish()[:2], Api(TAGS))
        self.assertEqual((got.version, got.sha), ("0.19.0", SHA))
        self.assertTrue(route("schedule", {}, Api({}), schedule="17 6 * * *").fix_poll)


if __name__ == "__main__":
    unittest_main()
