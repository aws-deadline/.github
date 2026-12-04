# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's workflow (reusable_release_train.yml): one job per credential, least privilege,
# and the token-holding jobs running nothing but this workflow's own commit of the stdlib-only script.

from __future__ import annotations

import re
from unittest import TestCase, main as unittest_main

# The workflow reader of test_release_train.py; imported first so every test module shares one release_train.
from test_release_train import Workflow, _body, _children, _expression, _scalar

from rt_helpers import WORKFLOWS

GH = Workflow((WORKFLOWS / "reusable_release_train.yml").read_text())
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SOURCE_STEPS = ["Check the release-train script's source", "Check out the release-train script"]


def perms(job: str) -> dict[str, str] | str:
    value = GH.job(job)["permissions"]
    if len(value) == 1 and value[0].strip() == "{}":
        return "{}"
    return {k: _scalar(v) for k, v in _children(value).items()}


class TestJobs(TestCase):
    def test_the_jobs_and_their_permissions(self) -> None:
        self.assertEqual(GH.jobs(), ["route", "plan", "write", "open-pr", "release-bump", "dispatch", "fix",
                                     "fix-poll"])
        self.assertEqual(_scalar(GH.top["permissions"]), "{}")
        expected: dict[str, dict[str, str] | str] = {
            "route": {"contents": "read", "pull-requests": "read"},
            "plan": {"contents": "read", "pull-requests": "read"},
            "write": {"contents": "write", "pull-requests": "write"},
            "open-pr": "{}",
            "release-bump": {"actions": "write", "pull-requests": "read"},
            "dispatch": "{}",
            "fix": {"contents": "write", "pull-requests": "write", "id-token": "write"},
            "fix-poll": {"contents": "write", "pull-requests": "write", "id-token": "write"},
        }
        for job, want in expected.items():
            with self.subTest(job=job):
                self.assertEqual(perms(job), want)

    def test_every_job_starts_with_the_script_source_check_and_its_pinned_checkout(self) -> None:
        reference = GH.steps("route")[:2]
        for job in GH.jobs():
            with self.subTest(job=job):
                steps = GH.steps(job)
                self.assertEqual([_scalar(s["name"]) for s in steps[:2]], SOURCE_STEPS)
                self.assertEqual(steps[:2], reference)
        with_ = _children(reference[1]["with"])
        self.assertEqual((_scalar(with_["repository"]), _scalar(with_["ref"]), _scalar(with_["persist-credentials"])),
                         ("${{ job.workflow_repository }}", "${{ job.workflow_sha }}", "false"))

    def test_every_action_is_pinned_by_commit(self) -> None:
        for job in GH.jobs():
            for step in GH.steps(job):
                if "uses" in step:
                    with self.subTest(job=job, step=_scalar(step["name"])):
                        self.assertRegex(_scalar(step["uses"]), r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+@[0-9a-f]{40}$")

    def test_no_run_script_interpolates_an_expression(self) -> None:
        for job in GH.jobs():
            for step in GH.steps(job):
                if "run" in step:
                    with self.subTest(job=job, step=_scalar(step["name"])):
                        self.assertNotIn("${{", _scalar(step["run"]))


class TestTokenIsolation(TestCase):
    """The PR token and the dispatch tokens each reach one job, with no permissions and nothing else in it."""

    def test_the_pr_token_value_reaches_only_the_open_pr_job(self) -> None:
        for job in GH.jobs():
            body = _body(GH.job(job))
            with self.subTest(job=job):
                if job == "open-pr":
                    self.assertIn("RT_PR_TOKEN: ${{ secrets.pr_token }}", body)
                elif job == "write":
                    # Only whether it is set, never its value.
                    self.assertEqual(re.findall(r"secrets\.pr_token[^}]*", body), ["secrets.pr_token != '' "])
                else:
                    self.assertNotIn("pr_token", body)

    def test_the_dispatch_tokens_reach_only_the_dispatch_job(self) -> None:
        for token in ("secrets.dispatch_token_openjd", "secrets.dispatch_token_aws_deadline"):
            with self.subTest(token=token):
                self.assertEqual([j for j in GH.jobs() if token in _body(GH.job(j))], ["dispatch"])

    def test_the_role_reaches_only_the_fix_jobs_and_routes_boolean(self) -> None:
        for job in GH.jobs():
            body = _body(GH.job(job))
            with self.subTest(job=job):
                if job in ("fix", "fix-poll"):
                    self.assertIn("role-to-assume: ${{ secrets.role_arn }}", body)
                elif job == "route":
                    self.assertEqual(re.findall(r"secrets\.role_arn[^}]*", body), ["secrets.role_arn != '' "])
                else:
                    self.assertNotIn("role_arn", body)
                    self.assertNotIn("id-token", body)

    def test_the_token_jobs_run_only_the_script_from_this_workflows_commit(self) -> None:
        for job, command in (("open-pr", "open-pr"), ("dispatch", "dispatch-children")):
            with self.subTest(job=job):
                steps = GH.steps(job)
                self.assertEqual(len(steps), 3)
                self.assertEqual([_scalar(s["uses"]) for s in steps if "uses" in s], [CHECKOUT])
                self.assertEqual(_scalar(steps[2]["run"]),
                                 f"python3 workflow-tooling/.github/scripts/release_train.py {command}")
                for forbidden in ("github.token", "aws-actions/", "pip install", "vars.", "RT_GATEWAY"):
                    self.assertNotIn(forbidden, _body(GH.job(job)))

    def test_only_the_plan_job_installs_anything_and_only_hash_pinned(self) -> None:
        for job in GH.jobs():
            with self.subTest(job=job):
                body = _body(GH.job(job))
                if job == "plan":
                    self.assertIn("--require-hashes --no-deps", body)
                else:
                    self.assertNotIn("pip install", body)

    def test_the_open_pr_doc_and_its_flag_come_from_the_write_job(self) -> None:
        env = _children(GH.step("open-pr", "Open the PR with the PR token")["env"])
        self.assertEqual(_scalar(env["RT_OPEN_PR_DOC"]), "${{ needs.write.outputs.open_pr }}")
        self.assertEqual(_scalar(env["RT_OPEN_PR_FLAG"]), "${{ needs.write.outputs.open_pr_flag }}")
        self.assertEqual(_expression(_scalar(GH.job("open-pr")["if"])), "needs.write.outputs.open_pr_flag == 'true'")

    def test_the_dispatch_targets_come_from_the_callers_input(self) -> None:
        env = _children(GH.step("dispatch", "Dispatch the downstream release trains")["env"])
        self.assertEqual({k: _scalar(v) for k, v in env.items()}, {
            "RT_DISPATCH_TOKEN_OPENJOBDESCRIPTION": "${{ secrets.dispatch_token_openjd }}",
            "RT_DISPATCH_TOKEN_AWS_DEADLINE": "${{ secrets.dispatch_token_aws_deadline }}",
            "RT_DISPATCH_REPOS": "${{ inputs.dispatch_repos }}",
            "RT_RELEASE_VERSION": "${{ needs.route.outputs.version }}"})

    def test_the_fix_jobs_push_with_the_jobs_github_token_and_hold_no_other_secret(self) -> None:
        for job, step in (("fix", "Ask the gateway's fix phase and do its handoffs"),
                          ("fix-poll", "Do the fix trains' handoffs")):
            with self.subTest(job=job):
                env = _children(GH.step(job, step)["env"])
                self.assertEqual(_scalar(env["GITHUB_TOKEN"]), "${{ github.token }}")
                self.assertEqual(sorted(set(re.findall(r"secrets\.[A-Za-z0-9_]+", _body(GH.job(job))))),
                                 ["secrets.role_arn"])


class TestRouting(TestCase):
    def test_the_route_job_reads_no_engine_variable(self) -> None:
        # One train: a caller that wants another pins another ref of this file; nothing here switches engines.
        env = _children(GH.step("route", "Route the event")["env"])
        self.assertNotIn("RT_ENGINE", env)
        self.assertNotIn("RELEASE_TRAIN_ENGINE", GH.text)

    def test_the_route_job_passes_the_node_for_its_summary(self) -> None:
        env = _children(GH.step("route", "Route the event")["env"])
        self.assertEqual(_scalar(env["RT_NODE"]), "${{ inputs.node }}")

    def test_each_job_runs_only_for_its_route(self) -> None:
        conditions = {job: _expression(_scalar(GH.job(job)["if"])) for job in GH.jobs() if "if" in GH.job(job)}
        self.assertNotIn("route", conditions)
        self.assertEqual(conditions["fix"], "needs.route.outputs.route == 'fix'")
        self.assertEqual(conditions["fix-poll"], "needs.route.outputs.fix_poll == 'true'")
        self.assertEqual(conditions["plan"], "needs.route.outputs.route == 'bump'")
        self.assertEqual(conditions["write"], "needs.plan.outputs.status == 'write'")
        # The children are dispatched after the repository's own Release: Publish, which the route reads.
        self.assertEqual(conditions["dispatch"], "needs.route.outputs.route == 'publish'")
        self.assertEqual(_scalar(GH.job("dispatch")["needs"]), "route")

    def test_the_callers_interface(self) -> None:
        call = _children(_children(GH.top["on"])["workflow_call"])
        self.assertEqual({k: _scalar(_children(v)["required"]) for k, v in _children(call["secrets"]).items()},
                         {"role_arn": "false", "pr_token": "false", "dispatch_token_openjd": "false",
                          "dispatch_token_aws_deadline": "false"})
        self.assertEqual(_scalar(GH.inputs()["mode"]["required"]), "true")
        self.assertEqual(set(GH.inputs()), {"mode", "release_branch", "node", "parents", "dispatch_repos",
                                            "ci_workflow", "release", "aws_region", "gateway_function",
                                            "gateway_audience", "wait_minutes"})
        self.assertEqual(_scalar(GH.inputs()["release"]["type"]), "boolean")


if __name__ == "__main__":
    unittest_main()
