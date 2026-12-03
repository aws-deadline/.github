# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's live hand-offs, end to end at the HTTP layer: the hand-off of a merged bump to the repository's
# own Release: Bump (release-bump), the route on a completed Release: Publish that
# dispatches the children, and the PyPI reads that plan the next repository's pins. HTTP is faked at urlopen, so the
# requests asserted here are the ones the jobs would send.

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

# The workflow reader of test_release_train.py; imported first so every test module shares one release_train.
from test_release_train import Workflow, _body, _children, _expression, _scalar

from rt_helpers import WORKFLOWS, commit, init_repo

import release_train as rt
import rt_bump
import rt_plan
import rt_route
from rt_bump import Parent
from test_rt_bump import CLI_PYPROJECT, SESSIONS_PYPROJECT

REPO = "OpenJobDescription/openjd-sessions-for-python"
API = "https://api.github.com"
SHA = "a" * 40
DISPATCH_URL = f"{API}/repos/{REPO}/actions/workflows/release_bump.yml/dispatches"
GH = Workflow((WORKFLOWS / "reusable_release_train.yml").read_text())
MODEL = Parent("openjd-model", "OpenJobDescription/openjd-model-for-python", rt_bump.PIN)
SESSIONS = Parent("openjd-sessions", "OpenJobDescription/openjd-sessions-for-python", rt_bump.PIN)


@dataclass(frozen=True)
class Sent:
    method: str
    url: str
    body: Any
    headers: dict[str, str]
    timeout: Any


class _Response:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, limit: int = -1) -> bytes:
        return self._data if limit < 0 else self._data[:limit]

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "error", hdrs=None,  # type: ignore[arg-type]
                                  fp=io.BytesIO(json.dumps({"message": f"status {code}"}).encode()))


class Http:
    """urlopen's stand-in: answers by (method, URL without its query); an exception answer is raised. Anything else
    is a 404, as the API would answer."""

    def __init__(self, answers: dict[tuple[str, str], Any]) -> None:
        self.answers = answers
        self.sent: list[Sent] = []

    def __call__(self, req: Any, timeout: Any = None) -> _Response:
        if isinstance(req, str):
            req = urllib.request.Request(req)
        url: str = req.full_url
        body: Any = json.loads(req.data) if req.data else None
        self.sent.append(Sent(req.get_method(), url, body, dict(req.header_items()), timeout))
        key: tuple[str, str] = (req.get_method(), url.split("?", 1)[0])
        if key not in self.answers:
            raise http_error(url, 404)
        answer: Any = self.answers[key]
        if isinstance(answer, BaseException):
            raise answer
        return _Response(b"" if answer is None else json.dumps(answer).encode())

    def posts(self) -> list[Sent]:
        return [s for s in self.sent if s.method == "POST"]


def own_pr(ref: str, repo: str | None = REPO) -> dict[str, Any]:
    return {"number": 7, "head": {"ref": ref, "repo": {"full_name": repo} if repo else None}}


def release_bump_answers(open_prs: list[dict[str, Any]] | Exception | None = None,
                         default_branch: str = "mainline") -> dict[tuple[str, str], Any]:
    return {("GET", f"{API}/repos/{REPO}"): {"default_branch": default_branch},
            ("GET", f"{API}/repos/{REPO}/pulls"): [] if open_prs is None else open_prs,
            ("POST", DISPATCH_URL): None}


class TestLiveReleaseBump(TestCase):
    """release_train.py release-bump: the repository's own Release: Bump on its default branch, at most once."""

    def run_it(self, http: Http, mode: str = "live") -> tuple[int, str]:
        out = io.StringIO()
        env = {"GITHUB_REPOSITORY": REPO, "GITHUB_TOKEN": "gh-job-token", "RT_MODE": mode,
               "GITHUB_API_URL": API, "GITHUB_STEP_SUMMARY": ""}
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", http), \
                contextlib.redirect_stdout(out):
            code: int = rt.run_release_bump()
        return code, out.getvalue()

    def test_it_dispatches_only_release_bump_yml_on_the_callers_default_branch_with_no_inputs(self) -> None:
        http = Http(release_bump_answers(default_branch="mainline"))
        code, out = self.run_it(http)
        self.assertEqual(code, 0)
        self.assertEqual([(s.url, s.body) for s in http.posts()], [(DISPATCH_URL, {"ref": "mainline", "inputs": {}})])
        self.assertIn("Dispatched Release: Bump on mainline.", out)

    def test_every_request_carries_the_jobs_github_token(self) -> None:
        http = Http(release_bump_answers())
        self.run_it(http)
        self.assertEqual({s.headers.get("Authorization") for s in http.sent}, {"Bearer gh-job-token"})

    def test_open_prs_that_are_not_release_bumps_prs_do_not_hold_the_release(self) -> None:
        prs = [own_pr("bot/rt-bump"), own_pr("bot/release-0.19.0"), own_pr("feature/bump"), own_pr("bumpy/0.19.0")]
        http = Http(release_bump_answers(prs))
        self.assertEqual(self.run_it(http)[0], 0)
        self.assertEqual([s.url for s in http.posts()], [DISPATCH_URL])

    def test_an_open_release_bump_pr_of_this_repository_dedupes_the_release(self) -> None:
        http = Http(release_bump_answers([own_pr("feature/x"), own_pr("bump/0.19.0")]))
        code, out = self.run_it(http)
        self.assertEqual(code, 0)
        self.assertEqual(http.posts(), [])
        self.assertIn("bump/0.19.0 is open", out)

    def test_outside_live_mode_nothing_is_dispatched_and_the_job_fails(self) -> None:
        for mode in ("staging", "", "Live"):
            with self.subTest(mode=mode):
                http = Http(release_bump_answers())
                code, out = self.run_it(http, mode=mode)
                self.assertEqual(code, 1)
                self.assertEqual(http.posts(), [])
                self.assertIn("::error::dispatch_workflow: only in live mode", out)

    def test_a_refused_dispatch_fails_the_job_with_the_apis_status(self) -> None:
        answers = release_bump_answers()
        answers[("POST", DISPATCH_URL)] = http_error(DISPATCH_URL, 422)
        code, out = self.run_it(Http(answers))
        self.assertEqual(code, 1)
        self.assertIn("::error::", out)
        self.assertIn("422", out)
        self.assertNotIn("Dispatched Release: Bump", out)

    def test_an_unreadable_repository_or_pr_list_fails_the_job_without_dispatching(self) -> None:
        for name, key in (("repository", ("GET", f"{API}/repos/{REPO}")),
                          ("open PRs", ("GET", f"{API}/repos/{REPO}/pulls"))):
            with self.subTest(name):
                answers = release_bump_answers()
                answers[key] = http_error(key[1], 502)
                http = Http(answers)
                code, out = self.run_it(http)
                self.assertEqual(code, 1)
                self.assertEqual(http.posts(), [])
                self.assertIn("::error::", out)
                self.assertIn("502", out)


def route(event_name: str, event: dict[str, Any], answers: dict[str, Any],
          **kw: Any) -> tuple[rt_route.Route, list[str]]:
    calls: list[str] = []

    def api(method: str, path: str, body: Any = None) -> Any:
        assert method == "GET", (method, path)
        calls.append(path)
        if path not in answers:
            raise rt.ApiError(404, f"GET {path}: Not Found")
        return answers[path]

    args: dict[str, Any] = {"repo": REPO, "default_branch": "mainline", "ref": "refs/heads/mainline", "mode": "live",
                            "schedule": "", "release_input": "false",
                            "ci_workflow": "Code Quality", "has_role": False, "release_branch": "mainline"}
    args.update(kw)
    return rt_route.route(event_name, event, api=api, **args), calls


def merged(ref: str = "bot/rt-bump", repo: str = REPO, merged_at: str | None = "2026-12-01T00:00:00Z") -> dict:
    return {"number": 12, "merged_at": merged_at, "head": {"ref": ref, "repo": {"full_name": repo}}}


class TestLiveReleaseRoute(TestCase):
    """A live release starts only from the merge of this repository's own bot/rt-bump PR (or a maintainer's
    release=true dispatch), never from a push's text."""

    PUSH = {"after": SHA, "head_commit": {"message": "feat!: Require openjd-model 0.19 (#12)"}}

    def test_the_merge_of_this_repositorys_bot_rt_bump_pr_starts_the_live_release(self) -> None:
        got, _ = route("push", self.PUSH, {f"/repos/{REPO}/commits/{SHA}/pulls": [merged()]})
        self.assertEqual((got.kind, got.sha), ("release", SHA))

    def test_every_other_push_replans_instead_of_releasing(self) -> None:
        cases: dict[str, list[dict[str, Any]]] = {
            "no PR": [],
            "an unmerged bot/rt-bump PR": [merged(merged_at=None)],
            "a fork's bot/rt-bump PR": [merged(repo="someone/openjd-sessions-for-python")],
            "a person's branch named like it": [merged(ref="rt-bump")],
            "another bot branch": [merged(ref="bot/rt-bump-2")],
        }
        for name, pulls in cases.items():
            with self.subTest(name):
                got, _ = route("push", self.PUSH, {f"/repos/{REPO}/commits/{SHA}/pulls": pulls})
                self.assertEqual(got.kind, "bump")

    def test_the_live_plan_hands_a_release_to_release_bump_without_reading_anything(self) -> None:
        def api(*args: Any) -> Any:
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            got = rt_plan.plan_job(route="release", mode="live", repo=REPO, repo_dir=Path(tmp), parents_text="",
                                   schedule="", weekly_enabled="", now=None, api=api, sources=None,  # type: ignore
                                   ancestor_state=lambda p: None, out_dir=out, remote_head=lambda b: "",
                                   fetch_branch=lambda b: None, today="2026-12-02")
            self.assertEqual((got.status, got.kind), ("release-bump", "release"))
            self.assertFalse(out.exists())


def publish_run(**fields: Any) -> dict[str, Any]:
    run: dict[str, Any] = {"name": "Release: Publish", "conclusion": "success", "event": "push",
                           "path": ".github/workflows/release_publish.yml", "head_branch": "mainline",
                           "head_repository": {"full_name": REPO}, "head_sha": SHA}
    run.update(fields)
    return run


TAGS = {f"/repos/{REPO}/tags": [{"name": "v0.19.0", "commit": {"sha": SHA}},
                                {"name": "0.19.0rc1", "commit": {"sha": SHA}},
                                {"name": "0.19.0", "commit": {"sha": SHA}},
                                {"name": "0.18.0", "commit": {"sha": "c" * 40}}]}


def tags_api(answers: dict[str, Any] = TAGS) -> dict[str, Any]:
    # route() keys by path; the route asks for one page of tags.
    return {f"{path}?per_page=20": value for path, value in answers.items()}


class TestLivePublishRoute(TestCase):
    """A completed Release: Publish dispatches the children only when it is this repository's own release_publish.yml
    that succeeded on its release branch; the version is the X.Y.Z tag on the published commit."""

    def test_a_successful_publish_routes_to_publish_with_the_tag_on_its_commit(self) -> None:
        for event in ("push", "workflow_dispatch"):
            with self.subTest(event=event):
                got, _ = route("workflow_run", {"workflow_run": publish_run(event=event)}, tags_api())
                self.assertEqual((got.kind, got.version, got.sha), ("publish", "0.19.0", SHA))
                self.assertEqual(rt_route.outputs(got)["version"], "0.19.0")

    def test_every_other_run_is_refused_without_reading_the_tags(self) -> None:
        cases: dict[str, dict[str, Any]] = {
            "another workflow file": {"path": ".github/workflows/release_publish_copy.yml"},
            "a pull_request run": {"event": "pull_request"},
            "a schedule run": {"event": "schedule"},
            "a fork's head repository": {"head_repository": {"full_name": "someone/openjd-sessions-for-python"}},
            "no head repository": {"head_repository": None},
            "failed": {"conclusion": "failure"},
            "cancelled": {"conclusion": "cancelled"},
            "no conclusion": {"conclusion": None},
            "another branch": {"head_branch": "feature"},
        }
        for name, bad in cases.items():
            with self.subTest(name):
                got, calls = route("workflow_run", {"workflow_run": publish_run(**bad)}, tags_api())
                self.assertEqual((got.kind, got.version), ("none", ""))
                self.assertTrue(got.notice)
                self.assertEqual(calls, [])

    def test_the_callers_release_branch_is_the_one_that_publishes(self) -> None:
        got, _ = route("workflow_run", {"workflow_run": publish_run(head_branch="release")}, tags_api(),
                       release_branch="release")
        self.assertEqual((got.kind, got.version), ("publish", "0.19.0"))

    def test_the_default_branch_does_not_publish_when_the_release_branch_differs(self) -> None:
        got, calls = route("workflow_run", {"workflow_run": publish_run(head_branch="mainline")}, tags_api(),
                           release_branch="release")
        self.assertEqual((got.kind, calls), ("none", []))

    def test_a_published_commit_without_an_x_y_z_tag_dispatches_nothing(self) -> None:
        only_other = {f"/repos/{REPO}/tags": [{"name": "v0.19.0", "commit": {"sha": SHA}},
                                              {"name": "0.18.0", "commit": {"sha": "c" * 40}}]}
        got, _ = route("workflow_run", {"workflow_run": publish_run()}, tags_api(only_other))
        self.assertEqual(got.kind, "none")
        self.assertIn(SHA[:12], got.notice)

    def test_the_live_dispatch_reaches_the_upstream_children_with_their_organizations_tokens(self) -> None:
        answers: dict[tuple[str, str], Any] = {}
        for child in ("OpenJobDescription/openjd-cli", "aws-deadline/deadline-cloud-worker-agent"):
            answers[("GET", f"{API}/repos/{child}")] = {"default_branch": "mainline"}
            answers[("POST", f"{API}/repos/{child}/actions/workflows/release_train.yml/dispatches")] = None
        http = Http(answers)
        with mock.patch("urllib.request.urlopen", http):
            results = rt.dispatch_children(
                frozenset({"OpenJobDescription/openjd-cli", "aws-deadline/deadline-cloud-worker-agent",
                           "example-owner/openjd-cli"}), "openjd-sessions-for-python", "0.19.0",
                {"openjobdescription": "T-ojd", "aws-deadline": "T-ad"}, lambda t: rt.github_api(t, API),
                sleep=lambda s: None)
        self.assertEqual({r["repo"]: r["outcome"] for r in results},
                         {"OpenJobDescription/openjd-cli": "dispatched",
                          "aws-deadline/deadline-cloud-worker-agent": "dispatched",
                          "example-owner/openjd-cli": "refused"})
        self.assertEqual(sorted((s.url, s.headers["Authorization"], s.body["ref"]) for s in http.posts()), [
            (f"{API}/repos/OpenJobDescription/openjd-cli/actions/workflows/release_train.yml/dispatches",
             "Bearer T-ojd", "mainline"),
            (f"{API}/repos/aws-deadline/deadline-cloud-worker-agent/actions/workflows/release_train.yml/dispatches",
             "Bearer T-ad", "mainline")])


def pypi_url(package: str, version: str = "") -> str:
    tail: str = f"{urllib.parse.quote(version)}/json" if version else "json"
    return f"https://pypi.org/pypi/{urllib.parse.quote(package)}/{tail}"


def files(*yanked: bool) -> list[dict[str, Any]]:
    return [{"filename": f"f{i}", "yanked": y} for i, y in enumerate(yanked)]


def releases_doc(releases: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {"info": {}, "releases": releases}


class TestLivePyPIReads(TestCase):
    """Live mode plans from PyPI: the newest release that is not a prerelease and not yanked."""

    def latest(self, releases: dict[str, list[dict[str, Any]]]) -> tuple[str | None, Http]:
        http = Http({("GET", pypi_url("openjd-model")): releases_doc(releases)})
        with mock.patch("urllib.request.urlopen", http):
            return rt_plan.LiveSources(lambda *a: None).pypi_latest("openjd-model"), http

    def test_the_newest_release_by_version_order_wins(self) -> None:
        got, _ = self.latest({"0.9.0": files(False), "0.18.2": files(False), "0.18.10": files(False),
                              "0.17.0": files(False)})
        self.assertEqual(got, "0.18.10")

    def test_prereleases_are_never_the_target(self) -> None:
        got, _ = self.latest({"0.18.0": files(False), "0.19.0rc1": files(False), "0.19.0a2": files(False),
                              "0.19.0.dev1": files(False)})
        self.assertEqual(got, "0.18.0")

    def test_a_release_whose_files_are_all_yanked_or_absent_is_ignored(self) -> None:
        got, _ = self.latest({"0.18.0": files(False), "0.19.0": files(True, True), "0.20.0": []})
        self.assertEqual(got, "0.18.0")

    def test_a_release_with_one_file_left_unyanked_still_counts(self) -> None:
        got, _ = self.latest({"0.18.0": files(False), "0.19.0": files(True, False)})
        self.assertEqual(got, "0.19.0")

    def test_only_prereleases_or_unparsable_versions_is_no_release(self) -> None:
        got, _ = self.latest({"0.19.0rc1": files(False), "not-a-version": files(False)})
        self.assertIsNone(got)

    def test_the_read_is_anonymous_bounded_and_names_the_package(self) -> None:
        _, http = self.latest({"0.18.0": files(False)})
        (sent,) = http.sent
        self.assertEqual((sent.method, sent.url), ("GET", "https://pypi.org/pypi/openjd-model/json"))
        self.assertNotIn("Authorization", sent.headers)
        self.assertIsInstance(sent.timeout, (int, float))
        self.assertGreater(sent.timeout, 0)

    def test_a_package_pypi_does_not_know_is_no_release_and_a_problem_for_the_plan(self) -> None:
        http = Http({})
        with mock.patch("urllib.request.urlopen", http):
            sources = rt_plan.LiveSources(lambda *a: None)
            self.assertIsNone(sources.pypi_latest("openjd-model"))
            targets, problems = rt_bump.resolve_targets([MODEL], "live", sources)
        self.assertEqual((targets, problems), ({}, ["openjd-model has no published release"]))

    def test_a_pypi_outage_or_timeout_fails_instead_of_looking_like_no_release(self) -> None:
        for name, error in (("server error", http_error(pypi_url("openjd-model"), 503)),
                            ("timeout", TimeoutError("timed out")),
                            ("unreachable", urllib.error.URLError("no route"))):
            with self.subTest(name):
                http = Http({("GET", pypi_url("openjd-model")): error})
                with mock.patch("urllib.request.urlopen", http), self.assertRaises(OSError):
                    rt_bump.resolve_targets([MODEL], "live", rt_plan.LiveSources(lambda *a: None))

    def test_live_mode_never_reads_the_github_api(self) -> None:
        def api(*args: Any) -> Any:
            raise AssertionError(f"live mode read the GitHub API: {args}")

        http = Http({("GET", pypi_url("openjd-model")): releases_doc({"0.19.0": files(False)})})
        with mock.patch("urllib.request.urlopen", http):
            targets, _ = rt_bump.resolve_targets([MODEL], "live", rt_plan.LiveSources(api))
        self.assertEqual((targets["openjd-model"].version, targets["openjd-model"].source), ("0.19.0", "pypi"))
        self.assertEqual([s.url for s in http.sent], [pypi_url("openjd-model")])

    def test_requires_dist_is_read_for_the_exact_version(self) -> None:
        http = Http({("GET", pypi_url("openjd-sessions", "0.18.0")): {"info": {"requires_dist": ["openjd-model<0.20"]}},
                     ("GET", pypi_url("openjd-sessions", "0.17.0")): {"info": {"requires_dist": None}}})
        with mock.patch("urllib.request.urlopen", http):
            sources = rt_plan.LiveSources(lambda *a: None)
            self.assertEqual(sources.pypi_requires("openjd-sessions", "0.18.0"), ["openjd-model<0.20"])
            self.assertEqual(sources.pypi_requires("openjd-sessions", "0.17.0"), [])


def live_pypi(sessions: str, sessions_requires: list[str], model: str = "0.19.0") -> Http:
    return Http({
        ("GET", pypi_url("openjd-model")): releases_doc({model: files(False), "0.20.0rc1": files(False)}),
        ("GET", pypi_url("openjd-sessions")): releases_doc({sessions: files(False)}),
        ("GET", pypi_url("openjd-sessions", sessions)): {"info": {"requires_dist": sessions_requires}},
        ("GET", pypi_url("openjd-model", model)): {"info": {"requires_dist": []}}})


class TestLivePinCap(TestCase):
    """The next repository's pins move to PyPI's newest releases only when every published parent admits the
    others: a parent whose Requires-Dist still caps another target makes the child wait."""

    def plan(self, http: Http) -> rt_bump.BumpPlan:
        with mock.patch("urllib.request.urlopen", http):
            return rt_bump.plan_bump("openjd-cli", {"pyproject.toml": CLI_PYPROJECT}, [SESSIONS, MODEL], "live",
                                     rt_plan.LiveSources(lambda *a: None))

    def test_a_published_parent_that_caps_another_target_makes_the_child_wait(self) -> None:
        plan = self.plan(live_pypi("0.17.0", ["openjd-model >= 0.18, < 0.19", "pywin32; sys_platform == 'win32'"]))
        self.assertEqual(plan.status, "waiting")
        self.assertEqual(plan.reasons, ["openjd-sessions 0.17.0 requires openjd-model<0.19,>=0.18, which excludes "
                                        "openjd-model 0.19.0"])
        self.assertEqual(plan.files, {})

    def test_once_the_parent_admits_the_target_both_pins_move_within_their_caps(self) -> None:
        plan = self.plan(live_pypi("0.18.0", ["openjd-model >= 0.19, < 0.20"]))
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.files["pyproject.toml"],
                         CLI_PYPROJECT.replace('"openjd-sessions >= 0.16,< 0.17"', '"openjd-sessions >= 0.18,< 0.19"')
                         .replace('"openjd-model >= 0.17,< 0.18"', '"openjd-model >= 0.19,< 0.20"'))

    def test_a_pypi_timeout_while_planning_writes_no_bump(self) -> None:
        http = Http({("GET", pypi_url("openjd-model")): TimeoutError("timed out")})
        with tempfile.TemporaryDirectory() as tmp:
            repo = init_repo(Path(tmp) / "repo", "mainline")
            commit(repo, {"pyproject.toml": SESSIONS_PYPROJECT}, "init")
            out = Path(tmp) / "out"
            with mock.patch("urllib.request.urlopen", http), self.assertRaises(TimeoutError):
                rt_plan.plan_job(route="bump", mode="live", repo=REPO, repo_dir=repo,
                                 parents_text="openjd-model=OpenJobDescription/openjd-model-for-python", schedule="",
                                 weekly_enabled="", now=None, api=lambda *a: [],  # type: ignore[arg-type]
                                 sources=rt_plan.LiveSources(lambda *a: []), ancestor_state=lambda p: None, out_dir=out,
                                 remote_head=lambda b: "", fetch_branch=lambda b: None, today="2026-12-02")
            self.assertFalse(out.exists() and any(out.iterdir()))


class TestReleaseBumpJob(TestCase):
    """The release-bump job: live only, after the release route or the plan's hand-off, with the job's GITHUB_TOKEN
    and nothing more than it needs to dispatch and to see the open PRs."""

    def test_its_permissions_are_only_actions_write_and_pull_requests_read(self) -> None:
        self.assertEqual({k: _scalar(v) for k, v in _children(GH.job("release-bump")["permissions"]).items()},
                         {"actions": "write", "pull-requests": "read"})

    def test_it_runs_only_in_live_mode_after_the_route_or_the_plans_hand_off(self) -> None:
        job = GH.job("release-bump")
        self.assertEqual(_expression(_scalar(job["if"])),
                         "!cancelled() && inputs.mode == 'live' && (needs.route.outputs.route == 'release' || "
                         "needs.plan.outputs.status == 'release-bump')")
        self.assertEqual(_scalar(job["needs"]), "[route, plan]")

    def test_it_holds_the_jobs_github_token_and_no_secret(self) -> None:
        body = _body(GH.job("release-bump"))
        self.assertNotIn("secrets.", body)
        env = _children(GH.step("release-bump", "Dispatch Release Bump")["env"])
        self.assertEqual({k: _scalar(v) for k, v in env.items()},
                         {"GITHUB_TOKEN": "${{ github.token }}", "RT_MODE": "${{ inputs.mode }}"})

    def test_its_run_scripts_interpolate_no_expression_and_run_only_the_pinned_script(self) -> None:
        steps = GH.steps("release-bump")
        for step in steps:
            if "run" in step:
                with self.subTest(step=_scalar(step["name"])):
                    self.assertNotIn("${{", _scalar(step["run"]))
        self.assertEqual(_scalar(steps[-1]["run"]),
                         "python3 workflow-tooling/.github/scripts/release_train.py release-bump")
        for forbidden in ("pip install", "aws-actions/", "vars.", "id-token", "contents:"):
            self.assertNotIn(forbidden, _body(GH.job("release-bump")))


if __name__ == "__main__":
    unittest_main()
