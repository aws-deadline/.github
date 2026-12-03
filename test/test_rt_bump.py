# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Bump planning of the release train (rt_bump.py): which parent releases a repository's pins move to,
# when it waits instead, and whether an open bump PR already holds the plan (one bump branch per repository).

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from unittest import TestCase, main as unittest_main, mock

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import rt_bump
import rt_release
from rt_bump import Parent

SESSIONS_PYPROJECT = ('[project]\nname = "openjd-sessions"\ndependencies = [\n  "pywin32 >= 307",\n'
                      '  "openjd-model >= 0.18,< 0.19",\n]\n\n[tool.other]\ndependencies = ["openjd-model == 0.1"]\n')
CLI_PYPROJECT = ('[project]\nname = "openjd-cli"\ndependencies = [\n  "openjd-sessions >= 0.16,< 0.17",\n'
                 '  "openjd-model >= 0.17,< 0.18"\n]\n')
WA_PYPROJECT = ('[project]\nname = "deadline-cloud-worker-agent"\ndependencies = [\n'
                '    "openjd-sessions == 0.15.0",\n    "openjd-model >= 0.16, < 0.17",\n]\n')
CARGO_TOML = ('[package]\nname = "openjd-python"\n\n[dependencies]\nopenjd-expr = "0.17.0"\nopenjd-model = "0.16.0"\n'
              'openjd-sessions = "0.11.0"\n# openjd-model = "0.1.0"\npyo3 = { version = "0.29.3" }\n')


class Sources:
    """The published releases a bump reads: PyPI and crates.io."""

    def __init__(self, pypi: dict[str, str] | None = None, crates: dict[str, str] | None = None,
                 requires: dict[tuple[str, str], list[str]] | None = None) -> None:
        self.pypi = pypi or {}
        self.crates = crates or {}
        self.requires = requires or {}
        self.asked: list[str] = []

    def pypi_latest(self, package: str) -> str | None:
        self.asked.append(f"pypi:{package}")
        return self.pypi.get(package)

    def pypi_requires(self, package: str, version: str) -> list[str]:
        self.asked.append(f"pypi-requires:{package}=={version}")
        return self.requires.get((package, version), [])

    def crate_latest(self, name: str) -> str:
        self.asked.append(f"crate:{name}")
        return self.crates[name]


MODEL = Parent("openjd-model", "OpenJobDescription/openjd-model-for-python", rt_bump.PIN)
SESSIONS = Parent("openjd-sessions", "OpenJobDescription/openjd-sessions-for-python", rt_bump.PIN)
CLI_ORDER = Parent("openjd-cli", "OpenJobDescription/openjd-cli", rt_bump.ORDER)


class TestParents(TestCase):
    def test_the_parents_input_names_pinned_ordering_and_crate_parents(self) -> None:
        self.assertEqual(rt_bump.parse_parents(
            "openjd-model=OpenJobDescription/openjd-model-for-python, openjd-cli=OpenJobDescription/openjd-cli?order\n"
            "crate:openjd-expr"),
            [MODEL, CLI_ORDER, Parent("openjd-expr", "", rt_bump.CRATE)])

    def test_a_malformed_parent_is_refused(self) -> None:
        for bad in ("openjd-model", "openjd-model=nope", "openjd-model=a/b?later", "crate:", "=a/b", "x=a/../b"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "parent"):
                rt_bump.parse_parents(bad)


class TestTargets(TestCase):
    def test_the_newest_pypi_release_is_the_target(self) -> None:
        targets, problems = rt_bump.resolve_targets([MODEL], "live", Sources(pypi={"openjd-model": "0.19.0"}))
        self.assertEqual(problems, [])
        self.assertEqual((targets["openjd-model"].version, targets["openjd-model"].source), ("0.19.0", "pypi"))

    def test_a_crate_is_read_from_crates_io(self) -> None:
        sources = Sources(crates={"openjd-expr": "0.18.0"})
        targets, _ = rt_bump.resolve_targets([Parent("openjd-expr", "", rt_bump.CRATE)], "live", sources)
        self.assertEqual((targets["openjd-expr"].version, targets["openjd-expr"].source), ("0.18.0", "crates"))
        self.assertEqual(sources.asked, ["crate:openjd-expr"])

    def test_a_parent_with_no_release_anywhere_is_a_problem(self) -> None:
        _, problems = rt_bump.resolve_targets([MODEL], "live", Sources())
        self.assertEqual(problems, ["openjd-model has no published release"])


class TestPlanBump(TestCase):
    def test_a_new_minor_moves_the_floor_and_the_cap_with_a_library_commit(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.19.0"})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "live", sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "feat!: Require openjd-model 0.19")
        self.assertEqual(plan.files["pyproject.toml"],
                         SESSIONS_PYPROJECT.replace('"openjd-model >= 0.18,< 0.19"', '"openjd-model >= 0.19,< 0.20"'))
        self.assertIn("openjd-model >= 0.18,< 0.19 -> >= 0.19,< 0.20 in pyproject.toml", plan.body)

    def test_a_version_the_pins_admit_is_nothing_to_do(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.18.3"})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "live", sources)
        self.assertEqual((plan.status, plan.files), ("noop", {}))

    def test_a_target_below_the_pinned_floor_is_nothing_to_do_not_a_problem(self) -> None:
        # The pin was raised by hand above the newest published release.
        sources = Sources(pypi={"openjd-model": "0.14.0"})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "live", sources)
        self.assertEqual(plan.status, "noop")
        self.assertEqual(plan.reasons, ["openjd-model: the newest release 0.14.0 is below the pin >= 0.18,< 0.19"])

    def test_a_parent_missing_from_the_dependencies_is_a_problem(self) -> None:
        sources = Sources(pypi={"openjd-model": "0.19.0"})
        plan = rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": "[project]\ndependencies = []\n"},
                                 [MODEL], "live", sources)
        self.assertEqual(plan.status, "problem")
        self.assertEqual(plan.reasons, ["openjd-model is not a dependency in pyproject.toml"])

    def test_a_published_parent_that_caps_another_target_makes_the_child_wait(self) -> None:
        # cli: model 0.19 is out, but the newest sessions still requires model < 0.19.
        sources = Sources(
            pypi={"openjd-model": "0.19.0", "openjd-sessions": "0.17.0"},
            requires={("openjd-sessions", "0.17.0"): ["openjd-model >= 0.18, < 0.19", "pywin32; sys_platform == 'win32'"]})
        plan = rt_bump.plan_bump("openjd-cli", {"pyproject.toml": CLI_PYPROJECT}, [SESSIONS, MODEL], "live",
                                 sources)
        self.assertEqual(plan.status, "waiting")
        self.assertEqual(plan.reasons, ["openjd-sessions 0.17.0 requires openjd-model<0.19,>=0.18, which excludes "
                                        "openjd-model 0.19.0"])
        self.assertEqual(plan.files, {})

    def test_once_every_parent_admits_the_others_both_pins_move_in_one_commit(self) -> None:
        sources = Sources(
            pypi={"openjd-model": "0.19.0", "openjd-sessions": "0.18.0"},
            requires={("openjd-sessions", "0.18.0"): ["openjd-model >= 0.19, < 0.20"]})
        plan = rt_bump.plan_bump("openjd-cli", {"pyproject.toml": CLI_PYPROJECT}, [SESSIONS, MODEL], "live",
                                 sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "feat!: Require openjd-sessions 0.18 and openjd-model 0.19")
        self.assertIn('"openjd-sessions >= 0.18,< 0.19"', plan.files["pyproject.toml"])
        self.assertIn('"openjd-model >= 0.19,< 0.20"', plan.files["pyproject.toml"])

    def test_the_worker_agent_waits_for_cli_its_ordering_parent(self) -> None:
        # The worker agent pins model and sessions only; cli's newest release still caps model below the target.
        sources = Sources(
            pypi={"openjd-model": "0.19.0", "openjd-sessions": "0.18.0", "openjd-cli": "0.10.0"},
            requires={("openjd-sessions", "0.18.0"): ["openjd-model >= 0.19, < 0.20"],
                      ("openjd-cli", "0.10.0"): ["openjd-model >= 0.18,< 0.19", "openjd-sessions >= 0.17,< 0.18"]})
        plan = rt_bump.plan_bump("deadline-cloud-worker-agent", {"pyproject.toml": WA_PYPROJECT},
                                 [MODEL, SESSIONS, CLI_ORDER], "live", sources)
        self.assertEqual(plan.status, "waiting")
        self.assertEqual(plan.reasons, [
            "openjd-cli 0.10.0 requires openjd-model<0.19,>=0.18, which excludes openjd-model 0.19.0",
            "openjd-cli 0.10.0 requires openjd-sessions<0.18,>=0.17, which excludes openjd-sessions 0.18.0"])

    def test_the_worker_agent_bumps_once_cli_admits_the_new_pins_and_never_pins_cli(self) -> None:
        sources = Sources(
            pypi={"openjd-model": "0.19.0", "openjd-sessions": "0.18.0", "openjd-cli": "0.11.0"},
            requires={("openjd-sessions", "0.18.0"): ["openjd-model >= 0.19, < 0.20"],
                      ("openjd-cli", "0.11.0"): ["openjd-model >= 0.19,< 0.20", "openjd-sessions >= 0.18,< 0.19"]})
        plan = rt_bump.plan_bump("deadline-cloud-worker-agent", {"pyproject.toml": WA_PYPROJECT},
                                 [MODEL, SESSIONS, CLI_ORDER], "live", sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "chore(deps): bump openjd-model to 0.19 and openjd-sessions to 0.18.0")
        self.assertNotIn("openjd-cli", plan.files["pyproject.toml"])
        self.assertIn('"openjd-sessions == 0.18.0"', plan.files["pyproject.toml"])

    def test_the_model_bindings_move_to_the_newest_crates(self) -> None:
        crates = [Parent(c, "", rt_bump.CRATE) for c in ("openjd-expr", "openjd-model", "openjd-sessions")]
        sources = Sources(crates={"openjd-expr": "0.18.0", "openjd-model": "0.17.0", "openjd-sessions": "0.11.2"})
        plan = rt_bump.plan_bump("openjd-model-for-python", {"rust-bindings/Cargo.toml": CARGO_TOML}, crates,
                                 "live", sources)
        self.assertEqual(plan.status, "edit")
        self.assertEqual(plan.subject, "feat!: Bump openjd-* Rust crates to the openjd-model 0.17.0 release")
        text = plan.files["rust-bindings/Cargo.toml"]
        self.assertIn('openjd-expr = "0.18.0"\nopenjd-model = "0.17.0"\nopenjd-sessions = "0.11.0"\n', text)
        self.assertIn('# openjd-model = "0.1.0"', text)
        # openjd-sessions 0.11.2 is inside its caret pin: the manifest keeps it, the lock still moves it.
        self.assertEqual([(h.pin.package, h.version) for h in plan.held], [("openjd-sessions", "0.11.2")])


class TestCargoLock(TestCase):
    def test_cargo_update_runs_without_the_job_token(self) -> None:
        crates = [Parent("openjd-model", "", rt_bump.CRATE)]
        plan = rt_bump.plan_bump("openjd-model-for-python", {"rust-bindings/Cargo.toml": CARGO_TOML}, crates,
                                 "live", Sources(crates={"openjd-model": "0.17.0"}))
        ran: list[dict[str, Any]] = []

        def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            ran.append({"cmd": cmd, **kw})
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"GITHUB_TOKEN": "gh-job-token", "GH_TOKEN": "gh-job-token",
                                             "GIT_ASKPASS": "/bin/askpass", "PATH": "/usr/bin"}), \
                mock.patch.object(rt_release, "git", return_value="Cargo.lock"), \
                mock.patch.object(rt_bump.shutil, "which", return_value="/usr/bin/cargo"), \
                mock.patch.object(rt_bump.subprocess, "run", run):
            (Path(tmp) / "rust-bindings").mkdir()
            self.assertTrue(rt_bump.sync_cargo_lock(Path(tmp), "rust-bindings/Cargo.toml", CARGO_TOML,
                                                    list(plan.edits), list(plan.held)))
        self.assertEqual(len(ran), 1)
        self.assertEqual(ran[0]["cmd"][:3], ["/usr/bin/cargo", "update", "--workspace"])
        env: dict[str, str] = ran[0]["env"]
        self.assertEqual({k for k in ("GITHUB_TOKEN", "GH_TOKEN", "GIT_ASKPASS") if k in env}, set())
        self.assertEqual((env["PATH"], env["GIT_TERMINAL_PROMPT"]), ("/usr/bin", "0"))


def pr(labels: tuple[str, ...] = (), number: int = 7, head_sha: str = "c" * 40) -> dict[str, Any]:
    return {"number": number, "state": "open", "labels": [{"name": n} for n in labels],
            "head": {"ref": "bot/rt-bump", "sha": head_sha, "repo": {"full_name": "OpenJobDescription/openjd-cli"}},
            "base": {"ref": "mainline"}}


BOT_COMMIT = {"sha": "c" * 40, "author": {"login": "github-actions[bot]"},
              "commit": {"message": "feat!: Require openjd-model 0.19\n\nSigned-off-by: github-actions[bot]",
                         "author": {"email": "41898282+github-actions[bot]@users.noreply.github.com"}}}
AGENT_COMMIT = {"sha": "d" * 40, "author": {"login": "github-actions[bot]"},
                "commit": {"message": "fix: rename\n\nAgent-Session: abc\n",
                           "author": {"email": "41898282+github-actions[bot]@users.noreply.github.com"}}}
PERSON_COMMIT = {"sha": "e" * 40, "author": {"login": "someone"},
                 "commit": {"message": "fix: by hand", "author": {"email": "someone@example.com"}}}


class TestDedupe(TestCase):
    """One bump branch per repository: the open PR is the state."""

    def plan(self, version: str = "0.19.0") -> rt_bump.BumpPlan:
        sources = Sources(pypi={"openjd-model": version})
        return rt_bump.plan_bump("openjd-sessions-for-python", {"pyproject.toml": SESSIONS_PYPROJECT}, [MODEL],
                                 "live", sources)

    def test_no_open_pr_creates_one(self) -> None:
        self.assertEqual(rt_bump.dedupe(self.plan(), None, {}, []).action, "create")

    def test_an_open_pr_that_already_holds_the_planned_pins_is_nothing_to_do(self) -> None:
        plan = self.plan()
        decision = rt_bump.dedupe(plan, pr(), dict(plan.files), [BOT_COMMIT])
        self.assertEqual((decision.action, decision.number), ("noop", 7))

    def test_a_newer_release_rebuilds_the_bot_pr_on_its_current_head(self) -> None:
        older = self.plan("0.19.0")
        decision = rt_bump.dedupe(self.plan("0.20.0"), pr(), dict(older.files), [BOT_COMMIT])
        self.assertEqual((decision.action, decision.number, decision.lease), ("update", 7, "c" * 40))

    def test_an_agent_modified_or_needs_human_pr_is_left_with_one_comment(self) -> None:
        older = self.plan("0.19.0")
        cases = {"label agent-modified": (pr(("agent-modified",)), [BOT_COMMIT]),
                 "label needs-human": (pr(("needs-human",)), [BOT_COMMIT]),
                 "Agent-Session trailer": (pr(), [BOT_COMMIT, AGENT_COMMIT]),
                 "a person's commit": (pr(), [BOT_COMMIT, PERSON_COMMIT])}
        for name, (open_pr, commits) in cases.items():
            with self.subTest(name):
                decision = rt_bump.dedupe(self.plan("0.20.0"), open_pr, dict(older.files), commits)
                self.assertEqual(decision.action, "comment")
                self.assertIn("feat!: Require openjd-model 0.20", decision.comment)
                self.assertIn("close this PR to restart", decision.comment)
                self.assertIn(rt_bump.comment_marker("feat!: Require openjd-model 0.20"), decision.comment)

    def test_an_agent_modified_pr_that_holds_the_plan_gets_no_comment(self) -> None:
        plan = self.plan()
        decision = rt_bump.dedupe(plan, pr(("agent-modified",)), dict(plan.files), [BOT_COMMIT, AGENT_COMMIT])
        self.assertEqual(decision.action, "noop")


if __name__ == "__main__":
    unittest_main()
