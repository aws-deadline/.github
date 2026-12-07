# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Bump planning of the release train (rt_bump.py, rt_plan.LiveSources): which parent releases a repository's pins move
# to, when it waits instead, whether an open bump PR already holds the plan, and the PyPI reads behind it.

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any
from unittest import TestCase, main as unittest_main, mock

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import rt_bump
import rt_plan
from rt_bump import Parent

SESSIONS_PYPROJECT = ('[project]\nname = "openjd-sessions"\ndependencies = [\n  "pywin32 >= 307",\n'
                      '  "openjd-model >= 0.18,< 0.19",\n]\n\n[tool.other]\ndependencies = ["openjd-model == 0.1"]\n')
CLI_PYPROJECT = ('[project]\nname = "openjd-cli"\ndependencies = [\n  "openjd-sessions >= 0.16,< 0.17",\n'
                 '  "openjd-model >= 0.17,< 0.18"\n]\n')
WA_PYPROJECT = ('[project]\nname = "deadline-cloud-worker-agent"\ndependencies = [\n'
                '    "openjd-sessions == 0.15.0",\n    "openjd-model >= 0.16, < 0.17",\n]\n')


class Sources:
    """The published releases a bump reads."""

    def __init__(self, pypi: dict[str, str] | None = None,
                 requires: dict[tuple[str, str], list[str]] | None = None) -> None:
        self.pypi = pypi or {}
        self.requires = requires or {}

    def pypi_latest(self, package: str) -> str | None:
        return self.pypi.get(package)

    def pypi_requires(self, package: str, version: str) -> list[str]:
        return self.requires.get((package, version), [])


MODEL = Parent("openjd-model", "OpenJobDescription/openjd-model-for-python", rt_bump.PIN)
SESSIONS = Parent("openjd-sessions", "OpenJobDescription/openjd-sessions-for-python", rt_bump.PIN)
CLI_ORDER = Parent("openjd-cli", "OpenJobDescription/openjd-cli", rt_bump.ORDER)


def sessions_plan(model: str) -> rt_bump.BumpPlan:
    return rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL], "live",
                             Sources(pypi={"openjd-model": model}))


class TestPlanBump(TestCase):
    def test_a_release_outside_the_cap_moves_the_pin(self) -> None:
        plan = sessions_plan("0.19.0")
        self.assertEqual((plan.status, plan.subject), ("edit", "feat!: Require openjd-model 0.19"))
        self.assertEqual(plan.files["pyproject.toml"],
                         SESSIONS_PYPROJECT.replace('"openjd-model >= 0.18,< 0.19"', '"openjd-model >= 0.19,< 0.20"'))

    def test_a_release_inside_the_pins_is_nothing_to_do(self) -> None:
        for version in ("0.18.3", "0.14.0"):
            with self.subTest(version=version):
                self.assertEqual((sessions_plan(version).status, sessions_plan(version).files), ("noop", {}))

    def test_a_child_waits_until_every_parent_admits_the_others(self) -> None:
        # The worker agent pins model and sessions only; cli, its ordering parent, must admit the new pins first.
        old_cli = ["openjd-model >= 0.18,< 0.19", "openjd-sessions >= 0.17,< 0.18"]
        new_cli = ["openjd-model >= 0.19,< 0.20", "openjd-sessions >= 0.18,< 0.19"]
        for cli, requires, status in (("0.10.0", old_cli, "waiting"), ("0.11.0", new_cli, "edit")):
            with self.subTest(cli=cli):
                sources = Sources(pypi={"openjd-model": "0.19.0", "openjd-sessions": "0.18.0", "openjd-cli": cli},
                                  requires={("openjd-sessions", "0.18.0"): ["openjd-model >= 0.19, < 0.20"],
                                            ("openjd-cli", cli): requires})
                plan = rt_bump.plan_bump("deadline-cloud-worker-agent", {"pyproject.toml": WA_PYPROJECT},
                                         [MODEL, SESSIONS, CLI_ORDER], "live", sources)
                self.assertEqual(plan.status, status)
                if status == "waiting":
                    self.assertEqual(plan.files, {})
                    self.assertEqual(plan.reasons[0], "openjd-cli 0.10.0 requires openjd-model<0.19,>=0.18, which "
                                                      "excludes openjd-model 0.19.0")
                else:
                    self.assertIn('"openjd-sessions == 0.18.0"', plan.files["pyproject.toml"])
                    self.assertNotIn("openjd-cli", plan.files["pyproject.toml"])


BOT_COMMIT = {"sha": "c" * 40, "author": {"login": "github-actions[bot]"},
              "commit": {"message": "feat!: Require openjd-model 0.19\n\nSigned-off-by: github-actions[bot]",
                         "author": {"email": "41898282+github-actions[bot]@users.noreply.github.com"}}}
AGENT_COMMIT = {**BOT_COMMIT, "sha": "d" * 40, "commit": {**BOT_COMMIT["commit"],  # type: ignore[dict-item]
                                                          "message": "fix: rename\n\nAgent-Session: abc\n"}}


def pr(*labels: str) -> dict[str, Any]:
    return {"number": 7, "state": "open", "labels": [{"name": n} for n in labels], "base": {"ref": "mainline"},
            "head": {"ref": "bot/rt-bump", "sha": "c" * 40, "repo": {"full_name": "OpenJobDescription/openjd-cli"}}}


class TestDedupe(TestCase):
    """One bump branch per repository: the open PR is the state."""

    def test_the_open_pr_decides_create_noop_update_or_comment(self) -> None:
        held = dict(sessions_plan("0.19.0").files)
        cases = [("no PR", "0.19.0", None, [], "create"),
                 ("the PR holds the plan", "0.19.0", pr(), [BOT_COMMIT], "noop"),
                 ("a newer release", "0.20.0", pr(), [BOT_COMMIT], "update"),
                 ("agent-modified", "0.20.0", pr("agent-modified"), [BOT_COMMIT], "comment"),
                 ("needs-human", "0.20.0", pr("needs-human"), [BOT_COMMIT], "comment"),
                 ("an agent commit", "0.20.0", pr(), [BOT_COMMIT, AGENT_COMMIT], "comment")]
        for name, version, open_pr, commits, action in cases:
            with self.subTest(name):
                decision = rt_bump.dedupe(sessions_plan(version), open_pr, held if open_pr else {}, commits)
                self.assertEqual(decision.action, action)
                if action == "update":
                    self.assertEqual(decision.lease, "c" * 40)


class Response(io.BytesIO):
    def __enter__(self) -> Response:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def urlopen(answer: Any) -> Any:
    def fake(req: Any, timeout: Any = None) -> Response:
        if isinstance(answer, BaseException):
            raise answer
        return Response(json.dumps(answer).encode())

    return mock.patch("urllib.request.urlopen", fake)


class TestPyPI(TestCase):
    """Live mode plans from PyPI: the newest release that is not a prerelease and not yanked."""

    def test_prereleases_and_yanked_releases_are_never_the_target(self) -> None:
        def files(*yanked: bool) -> list[dict[str, Any]]:
            return [{"filename": f"f{i}", "yanked": y} for i, y in enumerate(yanked)]

        releases = {"0.9.0": files(False), "0.18.10": files(False), "0.18.2": files(True, False),
                    "0.19.0rc1": files(False), "0.19.0.dev1": files(False), "0.19.0": files(True, True),
                    "0.20.0": [], "not-a-version": files(False)}
        with urlopen({"info": {}, "releases": releases}):
            self.assertEqual(rt_plan.LiveSources(lambda *a: None).pypi_latest("openjd-model"), "0.18.10")

    def test_a_pypi_outage_or_timeout_fails_instead_of_looking_like_no_release(self) -> None:
        outage = urllib.error.HTTPError("u", 503, "x", None, io.BytesIO(b""))  # type: ignore[arg-type]
        for name, error in (("server error", outage), ("timeout", TimeoutError("timed out"))):
            with self.subTest(name), urlopen(error), self.assertRaises(OSError):
                rt_bump.resolve_targets([MODEL], "live", rt_plan.LiveSources(lambda *a: None))


if __name__ == "__main__":
    unittest_main()
