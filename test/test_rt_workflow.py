# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's workflow (reusable_release_train.yml): one job per credential, least privilege, pinned actions,
# and no expression interpolated into a shell script.

from __future__ import annotations

import re
from unittest import TestCase, main as unittest_main

from rt_helpers import WORKFLOWS, Workflow, _body, _children, _scalar

GH = Workflow((WORKFLOWS / "reusable_release_train.yml").read_text())


def perms(job: str) -> dict[str, str] | str:
    value = GH.job(job)["permissions"]
    if len(value) == 1 and value[0].strip() == "{}":
        return "{}"
    return {k: _scalar(v) for k, v in _children(value).items()}


class TestWorkflow(TestCase):
    def test_each_job_has_its_own_least_permissions(self) -> None:
        self.assertEqual(_scalar(GH.top["permissions"]), "{}")
        rw: dict[str, str] = {"contents": "write", "pull-requests": "write"}
        expected: dict[str, dict[str, str] | str] = {
            "route": {"contents": "read", "pull-requests": "read"},
            "plan": {"contents": "read", "pull-requests": "read"},
            "write": rw, "open-pr": "{}", "release-bump": {"actions": "write", "pull-requests": "read"},
            "dispatch": "{}", "fix": {**rw, "id-token": "write"}, "fix-poll": {**rw, "id-token": "write"}}
        self.assertEqual(GH.jobs(), list(expected))
        for job, want in expected.items():
            with self.subTest(job=job):
                self.assertEqual(perms(job), want)

    def test_actions_are_sha_pinned_and_run_scripts_interpolate_nothing(self) -> None:
        for job in GH.jobs():
            for step in GH.steps(job):
                with self.subTest(job=job, step=_scalar(step["name"])):
                    if "uses" in step:
                        self.assertRegex(_scalar(step["uses"]), r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+@[0-9a-f]{40}$")
                    if "run" in step:
                        self.assertNotIn("${{", _scalar(step["run"]))

    def test_the_script_comes_from_this_workflows_own_commit(self) -> None:
        for job in GH.jobs():
            with self.subTest(job=job):
                with_ = _children(GH.steps(job)[1]["with"])
                self.assertEqual((_scalar(with_["repository"]), _scalar(with_["ref"])),
                                 ("${{ job.workflow_repository }}", "${{ job.workflow_sha }}"))

    def test_each_secret_reaches_only_its_job(self) -> None:
        # (secret, the job that holds its value, {job: the only mention allowed elsewhere: whether it is set})
        cases: list[tuple[str, set[str], dict[str, str]]] = [
            ("secrets.pr_token", {"open-pr"}, {"write": "secrets.pr_token != '' "}),
            ("secrets.dispatch_token_openjd", {"dispatch"}, {}),
            ("secrets.dispatch_token_aws_deadline", {"dispatch"}, {}),
            ("secrets.role_arn", {"fix", "fix-poll"}, {"route": "secrets.role_arn != '' "})]
        for secret, holders, checks in cases:
            for job in GH.jobs():
                with self.subTest(secret=secret, job=job):
                    found = re.findall(re.escape(secret) + r"[^}]*", _body(GH.job(job)))
                    if job in holders:
                        self.assertTrue(found)
                    else:
                        self.assertEqual(found, [checks[job]] if job in checks else [])

    def test_the_token_jobs_hold_nothing_else(self) -> None:
        for job, command in (("open-pr", "open-pr"), ("dispatch", "dispatch-children")):
            with self.subTest(job=job):
                body = _body(GH.job(job))
                self.assertEqual(_scalar(GH.steps(job)[-1]["run"]),
                                 f"python3 workflow-tooling/.github/scripts/release_train.py {command}")
                for forbidden in ("github.token", "aws-actions/", "pip install", "vars.", "role_arn", "id-token"):
                    self.assertNotIn(forbidden, body)

    def test_the_fix_jobs_push_with_the_jobs_github_token_and_hold_only_the_role(self) -> None:
        for job in ("fix", "fix-poll"):
            with self.subTest(job=job):
                body = _body(GH.job(job))
                self.assertIn("GITHUB_TOKEN: ${{ github.token }}", body)
                self.assertEqual(set(re.findall(r"secrets\.[A-Za-z0-9_]+", body)), {"secrets.role_arn"})
                step = GH.step(job, "Configure AWS credentials (OIDC; may invoke the gateway only)")
                self.assertEqual(_scalar(_children(step["with"])["mask-aws-account-id"]), "true")
        for job in set(GH.jobs()) - {"fix", "fix-poll"}:
            with self.subTest(job=job):
                self.assertNotIn("id-token", _body(GH.job(job)))


if __name__ == "__main__":
    unittest_main()
