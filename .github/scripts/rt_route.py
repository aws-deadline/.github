# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The route job of the release train (reusable_release_train.yml): what one event runs. Stdlib only.
#
#   schedule, workflow_dispatch     bump (a dispatch with release=true: release); a schedule run also polls the fix
#                                   trains (fix_poll) when the caller passes the AWS role, and the plan job checks the
#                                   weekly release
#   push to the default branch      the merge of this repository's bot/rt-bump PR: release; any other push: bump
#                                   (replan against the new default branch)
#   workflow_run "Release: Publish" a success of this repository's own release_publish.yml (on push or
#                                   workflow_dispatch) of its release branch: publish (the children's dispatch; the
#                                   repository's own workflow published)
#   workflow_run <ci_workflow>      a failed pull_request run of this repository's own open bot/rt-bump PR that only
#                                   the train has touched (no agent-modified or needs-human label, every commit the
#                                   Actions bot's without an Agent-Session trailer) at the PR's current head: fix;
#                                   none when the caller passes no AWS role
#   anything else                   none, with a notice saying why
#
# Nothing here is read from a PR's content: a workflow_run's fields are compared, never executed or checked out, and a
# fork's run (another head repository) is answered without one API call. Nothing runs off the repository's default
# branch.
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

import release_train as rt

__all__ = ["Route", "route", "outputs", "summary", "PUBLISH_WORKFLOW", "PUBLISH_WORKFLOW_PATH"]

PUBLISH_WORKFLOW: str = "Release: Publish"
# The repositories' own Release: Publish (release_publish.yml), which runs on a push to the release branch or a
# maintainer's dispatch. A workflow's name is free text any workflow file can claim; its path and event are not.
PUBLISH_WORKFLOW_PATH: str = ".github/workflows/release_publish.yml"
PUBLISH_EVENTS = frozenset({"push", "workflow_dispatch"})
KINDS = frozenset({"bump", "release", "publish", "fix", "none"})
# The caller's node input (model, sessions, cli, worker-agent), shown in the summary only when it is this plain.
NODE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


@dataclass(frozen=True)
class Route:
    kind: str
    fix_poll: bool = False
    version: str = ""
    sha: str = ""
    pr: int = 0
    head_sha: str = ""
    run_id: int = 0
    notice: str = ""


def _none(why: str) -> Route:
    return Route("none", notice=why)


def _truthy(value: str) -> bool:
    return value.strip().lower() == "true"


def _merged_heads(pulls: Any, repo: str) -> list[str]:
    """The head branches of the merged PRs of this repository (not a fork's) that `/commits/{sha}/pulls` names."""
    heads: list[str] = []
    for pull in pulls if isinstance(pulls, list) else []:
        if not isinstance(pull, dict):
            continue
        head: dict[str, Any] = pull.get("head") or {}
        if pull.get("merged_at") and str((head.get("repo") or {}).get("full_name", "")).lower() == repo.lower():
            heads.append(str(head.get("ref", "")))
    return heads


def _push(event: dict[str, Any], repo: str, api: Callable[..., Any]) -> Route:
    sha: str = str(event.get("after", ""))
    if not rt.SHA.fullmatch(sha):
        return _none("the push names no commit")
    pulls: Any = api("GET", f"/repos/{repo}/commits/{sha}/pulls")
    merged: list[str] = _merged_heads(pulls, repo)
    if rt.BUMP_BRANCH in merged:
        return Route("release", sha=sha)
    return Route("bump")


def _live_publish(run: dict[str, Any], repo: str, release_branch: str, api: Callable[..., Any]) -> Route:
    if run.get("conclusion") != "success" or str((run.get("head_repository") or {}).get("full_name", "")).lower() \
            != repo.lower() or run.get("head_branch") != release_branch:
        return _none(f"the {PUBLISH_WORKFLOW} run did not succeed for this repository's {release_branch}")
    if run.get("path") != PUBLISH_WORKFLOW_PATH or run.get("event") not in PUBLISH_EVENTS:
        return _none(f"the {PUBLISH_WORKFLOW} run is not {PUBLISH_WORKFLOW_PATH} on push or workflow_dispatch")
    head: str = str(run.get("head_sha", ""))
    tags: Any = api("GET", f"/repos/{repo}/tags?per_page=20")
    for tag in tags if isinstance(tags, list) else []:
        name: str = str(tag.get("name", ""))
        if rt.RELEASE_TAG.fullmatch(name) and (tag.get("commit") or {}).get("sha") == head:
            return Route("publish", version=name, sha=head)
    return _none(f"no X.Y.Z tag names the published commit {head[:12]}")


def _fix(run: dict[str, Any], repo: str, api: Callable[..., Any]) -> Route:
    """A fix route for a failed CI run of the untouched bump PR, or none with the reason."""
    if run.get("conclusion") != "failure":
        return _none(f"the CI run concluded {run.get('conclusion') or 'without a conclusion'}; nothing to fix")
    if str((run.get("head_repository") or {}).get("full_name", "")).lower() != repo.lower():
        return _none("the CI run is for another repository's commit")
    if run.get("head_branch") != rt.BUMP_BRANCH or run.get("event") != "pull_request":
        return _none(f"the CI run is not a pull_request run of {rt.BUMP_BRANCH}")
    run_id: Any = run.get("id")
    head: str = str(run.get("head_sha", ""))
    pulls: Any = run.get("pull_requests") or []
    if type(run_id) is not int or run_id <= 0 or not rt.SHA.fullmatch(head) or not isinstance(pulls, list) or not pulls:
        return _none("the CI run names no pull request, run id and head commit")
    number: Any = (pulls[0] or {}).get("number")
    if type(number) is not int or number <= 0:
        return _none("the CI run names no pull request")
    pr: dict[str, Any] = api("GET", f"/repos/{repo}/pulls/{number}")
    pr_head: dict[str, Any] = pr.get("head") or {}
    if pr.get("state") != "open" or pr_head.get("ref") != rt.BUMP_BRANCH \
            or str((pr_head.get("repo") or {}).get("full_name", "")).lower() != repo.lower():
        return _none(f"PR #{number} is not this repository's open {rt.BUMP_BRANCH} PR")
    if pr_head.get("sha") != head:
        return _none(f"PR #{number} moved on since the CI run; its next run decides")
    refusal: str = rt.agent_refusal(pr, api("GET", f"/repos/{repo}/pulls/{number}/commits"))
    if refusal:
        return _none(f"PR #{number}: {refusal}; a person takes it from here")
    return Route("fix", pr=number, head_sha=head, run_id=run_id)


def route(event_name: str, event: dict[str, Any], *, repo: str, default_branch: str, ref: str, mode: str,
          schedule: str, release_input: str, ci_workflow: str, has_role: bool, api: Callable[..., Any],
          release_branch: str = "") -> Route:
    if mode not in rt.MODES:
        return _none(f"unknown release train mode {mode!r}")
    if ref != f"refs/heads/{default_branch}":
        return _none(f"the release train runs only on the default branch {default_branch}")
    if event_name == "schedule":
        return Route("bump", fix_poll=has_role)
    if event_name == "workflow_dispatch":
        return Route("release" if _truthy(release_input) else "bump")
    if event_name == "push":
        return _push(event, repo, api)
    if event_name == "workflow_run":
        run: dict[str, Any] = event.get("workflow_run") or {}
        name: str = str(run.get("name", ""))
        if name == PUBLISH_WORKFLOW:
            return _live_publish(run, repo, release_branch or default_branch, api)
        if ci_workflow and name == ci_workflow:
            if not has_role:
                return _none("the caller passes no AWS role (role_arn), so no fix agent runs")
            return _fix(run, repo, api)
        return _none("the workflow run is neither Release: Publish nor the CI workflow")
    return _none(f"the release train does not run on {event_name or 'this'} events")


def outputs(found: Route) -> dict[str, str]:
    """The route job's outputs: one line each, nothing from the event but validated ids."""
    if found.kind not in KINDS:
        raise ValueError(f"unknown route {found.kind!r}")
    return {"route": found.kind, "fix_poll": "true" if found.fix_poll else "false", "version": found.version,
            "sha": found.sha, "pr": str(found.pr) if found.pr else "", "head_sha": found.head_sha,
            "run_id": str(found.run_id) if found.run_id else ""}


def summary(found: Route, node: str) -> str:
    """The route job's step summary line, naming the caller's node when it is a plain name."""
    where: str = f" ({node})" if NODE.fullmatch(node) else ""
    poll: str = " (and the fix-train poll)" if found.fix_poll else ""
    notice: str = ". " + found.notice.replace("`", "'") if found.notice else ""
    return f"Release train route{where}: {found.kind}{poll}{notice}"


def event_payload(path: str) -> dict[str, Any]:
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        doc: Any = json.load(f)
    return doc if isinstance(doc, dict) else {}
