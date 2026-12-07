#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's script (reusable_release_train.yml). Normal releases run in GitHub Actions only; AWS is asked
# only when a bump PR's CI fails, and then only to run the train's fix agent (the gateway's fix phase). Each command
# is one job of that workflow (see the workflow for which job holds which credential):
#
#   route               what the event runs (rt_route.py), as job outputs
#
# Nothing here checks out or executes repository code: a bundle is fetched into a bare repository and only
# inspected with git plumbing. A token reaches git only through the environment of the one fetch or push that
# needs it, and no token, ID token or presigned URL is ever printed.
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

KINDS = frozenset({"push", "open_or_update_pr", "pr_status", "comment", "dispatch_workflow"})
# The modes a caller's RELEASE_TRAIN_MODE may name; any other value fails the run before anything is asked.
MODES = frozenset({"live"})
# A bot branch: path components of safe characters, none starting with "." or ending in ".lock".
BOT_BRANCH = re.compile(r"bot/(?!\.)[A-Za-z0-9._+-]+(?<!\.lock)(/(?!\.)[A-Za-z0-9._+-]+(?<!\.lock))*")
RELEASE_TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
ACTION_ID = re.compile(r"[A-Za-z0-9|_-]{1,200}")
# The only labels the train asks for, with how they are created when missing.
LABELS = {"agent-modified": ("d93f0b", "Contains commits written by the release train's fix agent; needs human review"),
          "needs-human": ("b60205", "The release train's fix agent could not finish; a person must complete this PR")}
DISPATCHABLE = frozenset({"release_bump.yml"})
# Release: Bump's one input (the repositories' release_bump.yml).
BUMP_INPUTS: dict[str, frozenset[str]] = {"force_version_bump": frozenset({"", "patch", "minor", "major"})}
GUARDED_PREFIXES = (".github/",)
GUARDED_FILES = frozenset({".gitmodules"})
MAX_BUNDLE_BYTES = 200 * 1024 * 1024
MAX_TITLE = 256
MAX_BODY = 60000
HEAD_WAIT_S = 60.0


class Refused(Exception):
    """An action this script will not perform; it is reported as failed."""


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


@dataclass
class Context:
    repo: str  # owner/name
    default_branch: str
    token: str
    mode: str
    workdir: Path
    api: Callable[..., Any]
    download: Callable[[str, int], bytes]
    remote_url: str = ""
    sleep: Callable[[float], None] = time.sleep
    pushed: dict[str, str] = field(default_factory=dict)
    _cloned: bool = False

    def __post_init__(self) -> None:
        if not self.remote_url:
            self.remote_url = f"https://github.com/{self.repo}.git"

    @property
    def owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def git_dir(self) -> Path:
        return self.workdir / "repo.git"


# -- validation -------------------------------------------------------------------


def _str(action: dict[str, Any], key: str, limit: int = 1000) -> str:
    value: Any = action.get(key)
    if not isinstance(value, str) or len(value) > limit:
        raise Refused(f"{action.get('kind')}: {key} must be a string of at most {limit} characters")
    return value


def _sha(action: dict[str, Any], key: str) -> str:
    value: str = _str(action, key, 40)
    if not SHA.fullmatch(value):
        raise Refused(f"{action.get('kind')}: {key} must be a 40-hex commit id")
    return value


def _bot(action: dict[str, Any]) -> str:
    branch: str = _str(action, "branch", 200)
    if not BOT_BRANCH.fullmatch(branch) or ".." in branch or branch.endswith("."):
        raise Refused(f"{action.get('kind')}: refusing branch {branch!r}: only bot/* branches are written")
    return branch


def _number(action: dict[str, Any]) -> int:
    value: Any = action.get("number")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise Refused(f"{action.get('kind')}: number must be a positive integer")
    return value


def validate(action: Any, ctx: Context) -> dict[str, Any]:
    """The action if this script may perform it in this repository; Refused otherwise."""
    if not isinstance(action, dict):
        raise Refused("an action must be an object")
    kind: Any = action.get("kind")
    if kind not in KINDS:
        raise Refused(f"unknown action kind {kind!r}")
    if not isinstance(action.get("id"), str) or not ACTION_ID.fullmatch(action["id"]):
        raise Refused(f"{kind}: bad action id")
    if kind == "push":
        _bot(action)
        _sha(action, "tip")
        _sha(action, "base_sha")
        url: str = _str(action, "bundle_url", 4096)
        host: str = urllib.parse.urlsplit(url).hostname or ""
        if not url.startswith("https://") or not (host.endswith(".amazonaws.com") and ".s3" in f".{host}"):
            raise Refused("push: the bundle URL must be an https S3 URL")
        if not SHA256.fullmatch(_str(action, "bundle_sha256", 64)):
            raise Refused("push: bundle_sha256 must be 64 hex characters")
        if "lease" in action:
            _sha(action, "lease")
        size: Any = action.get("bundle_bytes")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_BUNDLE_BYTES:
            raise Refused(f"push: bundle_bytes must be between 1 and {MAX_BUNDLE_BYTES}")
    elif kind == "open_or_update_pr":
        _bot(action)
        if _str(action, "base", 200) != ctx.default_branch:
            raise Refused(f"open_or_update_pr: base must be the default branch {ctx.default_branch}, "
                          f"not {action['base']!r}")
        title: str = _str(action, "title", MAX_TITLE)
        if not title.strip() or "\n" in title:
            raise Refused("open_or_update_pr: the title must be one non-empty line")
        _str(action, "body", MAX_BODY)
        labels: Any = action.get("labels", [])
        if not isinstance(labels, list) or any(label not in LABELS for label in labels):
            raise Refused(f"open_or_update_pr: labels must be among {sorted(LABELS)}")
    elif kind == "pr_status":
        _number(action)
        _bot(action)
        _sha(action, "tip")
    elif kind == "comment":
        _number(action)
        _str(action, "body", MAX_BODY)
    elif kind == "dispatch_workflow":
        if _str(action, "workflow", 200) not in DISPATCHABLE:
            raise Refused(f"dispatch_workflow: only {sorted(DISPATCHABLE)} may be dispatched")
        if ctx.mode != "live":
            raise Refused("dispatch_workflow: only in live mode")
        if _str(action, "ref", 200) != ctx.default_branch:
            raise Refused(f"dispatch_workflow: only on the default branch {ctx.default_branch}, not {action['ref']!r}")
        inputs: Any = action.get("inputs", {})
        if not isinstance(inputs, dict) or any(k not in BUMP_INPUTS or v not in BUMP_INPUTS[k] for k, v in inputs.items()):
            raise Refused(f"dispatch_workflow: inputs may be only force_version_bump in "
                          f"{sorted(BUMP_INPUTS['force_version_bump'])}")
    return action


def verify_bundle(data: bytes, size: int, sha256: str) -> None:
    if len(data) != size:
        raise Refused(f"push: the bundle has {len(data)} bytes, not the {size} the train wrote")
    actual: str = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise Refused(f"push: bundle sha256 mismatch ({actual[:12]}, expected {sha256[:12]})")


# -- git --------------------------------------------------------------------------


def _git_env(token: str = "") -> dict[str, str]:
    env: dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    if token:
        basic: str = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}")
    return env


def git(git_dir: Path, *args: str, token: str = "", check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", f"--git-dir={git_dir}", *args], capture_output=True, text=True,
                          env=_git_env(token), check=False, timeout=600)
    if check and proc.returncode != 0:
        raise Refused(f"git {args[0]} failed: {proc.stderr.strip()[-400:]}")
    return proc


def guarded_changes(git_dir: Path, base: str, tip: str) -> list[str]:
    """What base..tip changes that a bot branch may not: guarded paths, symlinks and submodules."""
    found: list[str] = []
    fields: list[str] = git(git_dir, "diff", "--raw", "-z", "--no-renames", base, tip).stdout.split("\0")
    for meta, path in zip(fields[0::2], fields[1::2]):
        if not meta.startswith(":"):
            continue
        new_mode: str = meta[1:].split()[1]
        if path in GUARDED_FILES or path.startswith(GUARDED_PREFIXES):
            found.append(f"{path}: guarded path")
        elif new_mode == "120000":
            found.append(f"{path}: symlink")
        elif new_mode == "160000":
            found.append(f"{path}: submodule")
    return found


def ensure_clone(ctx: Context) -> str:
    """A bare repository holding the default branch's full history; returns its current tip on the remote.

    One job can wait an hour across several handoffs while people merge the train's PRs, so the branch is
    fetched again on every call (incrementally, into the same repository); only the init is done once."""
    tracking: str = f"refs/remotes/origin/{ctx.default_branch}"
    if not ctx._cloned:
        subprocess.run(["git", "init", "--bare", "--quiet", str(ctx.git_dir)], env=_git_env(), check=True,
                       capture_output=True, timeout=60)
        ctx._cloned = True
    git(ctx.git_dir, "fetch", "--quiet", "--no-tags", ctx.remote_url,
        f"+refs/heads/{ctx.default_branch}:{tracking}", token=ctx.token)
    return git(ctx.git_dir, "rev-parse", "--verify", f"{tracking}^{{commit}}").stdout.strip()


def _ancestor(ctx: Context, older: str, newer: str) -> bool:
    return git(ctx.git_dir, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def _remote_head(ctx: Context, ref: str) -> str:
    out: str = git(ctx.git_dir, "ls-remote", ctx.remote_url, ref, token=ctx.token).stdout.strip()
    return out.split("\t")[0] if out else ""


# -- actions ----------------------------------------------------------------------


def do_push(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    branch: str = action["branch"]
    tip: str = action["tip"]
    base: str = action["base_sha"]
    default_tip: str = ensure_clone(ctx)
    data: bytes = ctx.download(action["bundle_url"], int(action["bundle_bytes"]))
    verify_bundle(data, int(action["bundle_bytes"]), action["bundle_sha256"])
    bundle: Path = ctx.workdir / f"{tip}.bundle"
    bundle.write_bytes(data)
    git(ctx.git_dir, "bundle", "verify", "--quiet", str(bundle))
    incoming: str = "refs/rt/incoming"
    git(ctx.git_dir, "fetch", "--quiet", "--no-tags", str(bundle), f"+refs/heads/{branch}:{incoming}")
    got: str = git(ctx.git_dir, "rev-parse", "--verify", f"{incoming}^{{commit}}").stdout.strip()
    if got != tip:
        raise Refused(f"push: the bundle's {branch} is {got[:12]}, not the train's tip {tip[:12]}")
    if not _ancestor(ctx, base, tip) or not _ancestor(ctx, base, default_tip):
        raise Refused(f"push: the base {base[:12]} is not below both the tip and {ctx.default_branch}")
    problems: list[str] = guarded_changes(ctx.git_dir, base, tip)
    if problems:
        raise Refused(f"push: refusing {branch}: {'; '.join(problems)}")
    lease: str = str(action.get("lease") or "")
    ref: str = f"refs/heads/{branch}"
    remote: str = _remote_head(ctx, ref)
    pushed: bool = remote != tip
    if pushed and lease and remote != lease:
        # A fix train's commits sit on the bump it gated (the lease): a branch rebuilt since is not replaced.
        raise Refused(f"push: {branch} is at {remote[:12] or '(absent)'}, not the lease {lease[:12]}")
    if pushed:
        # Exact lease on what the branch holds now (absent, or an earlier train's push): nothing else is replaced.
        git(ctx.git_dir, "push", "--porcelain", "--no-verify", "--no-follow-tags", f"--force-with-lease={ref}:{remote}",
            ctx.remote_url, f"{tip}:{ref}", token=ctx.token)
    ctx.pushed[branch] = tip
    return {"branch": branch, "sha": tip, "pushed": pushed}


def _pr_out(pr: dict[str, Any]) -> dict[str, Any]:
    merged: bool = bool(pr.get("merged") or pr.get("merged_at"))
    return {"number": int(pr["number"]), "url": str(pr["html_url"]),
            "state": "merged" if merged else str(pr.get("state", "")), "merged": merged,
            "merge_sha": str(pr.get("merge_commit_sha") or "") if merged else "",
            "head_sha": str(pr["head"]["sha"]), "base": str(pr["base"]["ref"]),
            "labels": [str(label["name"]) for label in pr.get("labels", [])]}


def _own_bot_pr(pr: dict[str, Any], ctx: Context) -> None:
    head: dict[str, Any] = pr.get("head") or {}
    if (head.get("repo") or {}).get("full_name") != ctx.repo or not BOT_BRANCH.fullmatch(str(head.get("ref", ""))):
        raise Refused(f"PR #{pr.get('number')} is not a bot/* PR of {ctx.repo}")


def _ensure_label(name: str, ctx: Context) -> None:
    try:
        ctx.api("GET", f"/repos/{ctx.repo}/labels/{urllib.parse.quote(name)}")
    except ApiError as e:
        if e.status != 404:
            raise
        color, description = LABELS[name]
        try:
            ctx.api("POST", f"/repos/{ctx.repo}/labels", {"name": name, "color": color, "description": description})
        except ApiError as again:
            if again.status != 422:  # created meanwhile
                raise


def do_open_or_update_pr(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    branch: str = action["branch"]
    query: str = urllib.parse.urlencode({"head": f"{ctx.owner}:{branch}", "state": "open"})
    found: list[dict[str, Any]] = ctx.api("GET", f"/repos/{ctx.repo}/pulls?{query}")
    fields: dict[str, Any] = {"title": action["title"], "body": action["body"]}
    if found:
        pr: dict[str, Any] = found[0]
        if pr["base"]["ref"] != action["base"]:
            raise Refused(f"open PR #{pr['number']} targets {pr['base']['ref']}, not {action['base']}")
        pr = ctx.api("PATCH", f"/repos/{ctx.repo}/pulls/{pr['number']}", fields)
    else:
        pr = ctx.api("POST", f"/repos/{ctx.repo}/pulls", {**fields, "head": branch, "base": action["base"]})
    _own_bot_pr(pr, ctx)
    labels: list[str] = list(action.get("labels", []))
    if labels:
        for label in labels:
            _ensure_label(label, ctx)
        ctx.api("POST", f"/repos/{ctx.repo}/issues/{pr['number']}/labels", {"labels": labels})
    # GitHub reports a pushed head with a delay; the train records the PR only at the head it pushed.
    want: str = ctx.pushed.get(branch, "")
    waited: float = 0.0
    while True:
        pr = ctx.api("GET", f"/repos/{ctx.repo}/pulls/{pr['number']}")
        if not want or pr["head"]["sha"] == want or waited >= HEAD_WAIT_S:
            return _pr_out(pr)
        ctx.sleep(5.0)
        waited += 5.0


def do_pr_status(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    pr: dict[str, Any] = ctx.api("GET", f"/repos/{ctx.repo}/pulls/{action['number']}")
    _own_bot_pr(pr, ctx)
    if pr["head"]["ref"] != action["branch"]:
        raise Refused(f"PR #{action['number']} is from {pr['head']['ref']}, not {action['branch']}")
    return _pr_out(pr)


def do_comment(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    pr: dict[str, Any] = ctx.api("GET", f"/repos/{ctx.repo}/pulls/{action['number']}")
    _own_bot_pr(pr, ctx)
    made: dict[str, Any] = ctx.api("POST", f"/repos/{ctx.repo}/issues/{action['number']}/comments",
                                   {"body": action["body"]})
    return {"url": str(made.get("html_url", ""))}


def do_dispatch_workflow(action: dict[str, Any], ctx: Context) -> dict[str, Any]:
    # The repository's own Release: Bump, with this job's GITHUB_TOKEN: a workflow_dispatch in the job's own
    # repository is the one event that token may start. It opens the bump/X.Y.Z release PR.
    ctx.api("POST", f"/repos/{ctx.repo}/actions/workflows/{action['workflow']}/dispatches",
            {"ref": action["ref"], "inputs": dict(action.get("inputs", {}))})
    return {"workflow": action["workflow"], "ref": action["ref"], "dispatched": True}


HANDLERS: dict[str, Callable[[dict[str, Any], Context], dict[str, Any]]] = {
    "push": do_push, "open_or_update_pr": do_open_or_update_pr, "pr_status": do_pr_status, "comment": do_comment,
    "dispatch_workflow": do_dispatch_workflow}


def execute(actions: list[Any], ctx: Context) -> list[dict[str, Any]]:
    """Run the actions in order; after a failure, the rest of that action's request is skipped."""
    results: list[dict[str, Any]] = []
    failed: set[str] = set()
    for raw in actions:
        group: str = str(raw.get("id", "")).rsplit("|", 1)[0] if isinstance(raw, dict) else ""
        if group in failed:
            continue
        try:
            action: dict[str, Any] = validate(raw, ctx)
            results.append({"id": action["id"], "ok": True, "outputs": HANDLERS[action["kind"]](action, ctx)})
        except (Refused, ApiError, OSError, subprocess.SubprocessError, KeyError, ValueError) as e:
            failed.add(group)
            results.append({"id": str(raw.get("id", "")) if isinstance(raw, dict) else "", "ok": False,
                            "error": f"{type(e).__name__}: {e}"[:1000]})
    return results


# -- GitHub and AWS ---------------------------------------------------------------


def github_api(token: str, base: str = "https://api.github.com") -> Callable[..., Any]:
    def call(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        req = urllib.request.Request(f"{base}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}",
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "User-Agent": "release-train-workflow"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - the GitHub API
                text: str = resp.read().decode()
        except urllib.error.HTTPError as e:
            detail: str = e.read().decode(errors="replace")[:300]
            raise ApiError(e.code, f"{method} {path.split('?')[0]}: {detail}") from None
        return json.loads(text) if text else None

    return call


def download(url: str, limit: int) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 - an https S3 URL (validate())
        data: bytes = resp.read(limit + 1)
    return data


def write_output(name: str, value: str) -> None:
    """Set a step output (GITHUB_OUTPUT), which the job maps to a job output. One line only: a newline in the value
    could start another output."""
    if "\n" in value or "\r" in value:
        raise ValueError(f"the {name} output must be one line")
    path: str = os.environ.get("GITHUB_OUTPUT", "")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


# -- the train's jobs -------------------------------------------------------------

BUMP_BRANCH = "bot/rt-bump"
BOT_LOGIN = "github-actions[bot]"
AGENT_TRAILER = re.compile(r"^Agent-Session:", re.MULTILINE)


def agent_refusal(pr: dict[str, Any], commits: list[dict[str, Any]]) -> str:
    """Why a bot PR is no longer the train's own (it must not get the PR token, nor the fix agent), or ""."""
    labels: set[str] = {str(label.get("name", "")) for label in pr.get("labels") or [] if isinstance(label, dict)}
    for label in ("agent-modified", "needs-human"):
        if label in labels:
            return f"it is labelled {label}"
    if not commits:
        return "it has no commits"
    for c in commits:
        sha: str = str(c.get("sha", ""))[:12]
        message: str = str((c.get("commit") or {}).get("message", ""))
        if AGENT_TRAILER.search(message):
            return f"commit {sha} carries an Agent-Session trailer (the fix agent wrote it)"
        login: str = str((c.get("author") or {}).get("login", ""))
        if login != BOT_LOGIN:
            return f"commit {sha} is not the train's (author {login or 'unknown'})"
    return ""


def _summary_line(text: str) -> None:
    print(text)
    path: str = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def _notice(text: str) -> None:
    escaped: str = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::notice::{escaped}")


def run_route() -> int:
    import rt_route

    repo: str = os.environ["GITHUB_REPOSITORY"]
    api: Callable[..., Any] = github_api(os.environ["GITHUB_TOKEN"],
                                         os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    default_branch: str = str(api("GET", f"/repos/{repo}")["default_branch"])
    try:
        found = rt_route.route(
            os.environ.get("GITHUB_EVENT_NAME", ""), rt_route.event_payload(os.environ.get("GITHUB_EVENT_PATH", "")),
            repo=repo, default_branch=default_branch, ref=os.environ.get("GITHUB_REF", ""),
            mode=os.environ.get("RT_MODE", ""), schedule=os.environ.get("RT_SCHEDULE", ""),
            release_input=os.environ.get("RT_RELEASE", ""),
            ci_workflow=os.environ.get("RT_CI_WORKFLOW", ""), has_role=os.environ.get("RT_HAS_ROLE", "") == "true",
            api=api, release_branch=os.environ.get("RT_RELEASE_BRANCH", ""))
    except (ApiError, OSError, KeyError, TypeError, ValueError) as e:
        print(f"::error::route: {type(e).__name__}: {e}"[:1000])
        return 1
    for name, value in rt_route.outputs(found).items():
        write_output(name, value)
    if found.notice:
        _notice(f"Release train: {found.notice}")
    _summary_line(rt_route.summary(found, os.environ.get("RT_NODE", "")))
    return 0


GH_COMMANDS: dict[str, Callable[[], int]] = {"route": run_route}


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] in GH_COMMANDS:
        return GH_COMMANDS[argv[1]]()
    print(f"usage: release_train.py {' | '.join(GH_COMMANDS)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    # The jobs run this file as a script, and the rt_* modules `import release_train`: without the alias that import
    # loads a second copy whose ApiError is another class, so their `except rt.ApiError` misses this script's errors
    # (a route's 404 for a not-yet-created tag failed the job instead of routing to publish).
    sys.modules.setdefault("release_train", sys.modules[__name__])
    sys.exit(main(sys.argv))
