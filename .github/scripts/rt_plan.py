# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The plan job of the release train (reusable_release_train.yml). It has read permissions only: it checks out the
# caller's default branch (no credentials persisted), plans a bump (rt_bump.py), commits it as the Actions bot with a
# sign-off on the bot branch, and writes for the write job
#   plan.json      kind, action (create / update / comment), branch, base and tip, the lease (what the branch held
#                  when this job read it), the PR title, body or comment, and the bundle's size and sha256
#   branch.bundle  the bot branch's commit, as a git bundle on top of the base
# Its outputs: status (write, noop, waiting, problem, release-bump), kind, and plan.json's sha256, which the write
# job checks before it reads the artifact.
#
# A schedule run whose bump has nothing to do checks the weekly release (rt_weekly.py): the repository's own state
# from this checkout and the API, each ancestor's from an anonymous blob-less clone of its default branch. The train
# never commits a release itself: status release-bump hands it to the repository's own Release: Bump.
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from packaging.version import InvalidVersion, Version

import release_train as rt
import rt_bump
import rt_pins
import rt_release
import rt_weekly
from rt_bump import Parent

__all__ = ["PlanResult", "plan_job", "run"]

_USER_AGENT: str = "openjd-release-train (+https://github.com/OpenJobDescription)"
_BOT_CONFIG: tuple[str, ...] = ("-c", f"user.name={rt.BOT_LOGIN}", "-c", f"user.email={rt.BOT_EMAIL}",
                                "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")
@dataclass(frozen=True)
class PlanResult:
    status: str  # write | noop | waiting | problem | release-bump
    kind: str = ""  # bump | release
    message: str = ""
    plan_sha256: str = ""


def _git(repo: Path, *args: str) -> str:
    return rt_release.git(repo, *args)


def _bundle(repo: Path, out_dir: Path, branch: str, base: str, tip: str) -> tuple[int, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    path: Path = out_dir / "branch.bundle"
    _git(repo, "bundle", "create", "--quiet", str(path), f"refs/heads/{branch}", f"^{base}")
    return path.stat().st_size, rt._sha256_file(path)


def _write_plan(out_dir: Path, plan: dict[str, Any]) -> str:
    rt.parse_plan(json.dumps(plan))  # the write job's own check, before anything is uploaded
    out_dir.mkdir(parents=True, exist_ok=True)
    path: Path = out_dir / "plan.json"
    path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    return rt._sha256_file(path)


def _commit(repo: Path, branch: str, base: str, files: dict[str, str], subject: str, body: str,
            extra: list[str] | None = None) -> str:
    _git(repo, "switch", "--quiet", "--force-create", branch, base)
    for rel, text in files.items():
        (repo / rel).write_bytes(text.encode())
    _git(repo, "add", "--", *files, *(extra or []))
    args: list[str] = ["-m", subject] + (["-m", body] if body else [])
    _git(repo, *_BOT_CONFIG, "commit", "--quiet", "--signoff", *args)
    return _git(repo, "rev-parse", "HEAD")


def _open_prs(api: Callable[..., Any], repo: str, head: str = "") -> list[dict[str, Any]]:
    query: dict[str, str] = {"state": "open", "per_page": "100"}
    if head:
        query["head"] = f"{repo.split('/', 1)[0]}:{head}"
    found: Any = api("GET", f"/repos/{repo}/pulls?{urllib.parse.urlencode(query)}")
    return [p for p in found if isinstance(p, dict)] if isinstance(found, list) else []


def _pin_files(repo_dir: Path, repo_name: str) -> dict[str, str | None]:
    rels: list[str] = [rt_bump.PYPROJECT]
    policy: rt_bump.RepoPolicy | None = rt_bump.POLICIES.get(repo_name)
    if policy is not None and policy.crates is not None:
        rels.append(policy.crates.file)
    files: dict[str, str | None] = {}
    for rel in rels:
        try:
            files[rel] = rt_release.git(repo_dir, "show", f"HEAD:{rel}", strip=False)
        except RuntimeError:
            files[rel] = None
    return files


def _plan_bump(*, mode: str, repo: str, repo_dir: Path, parents: list[Parent], api: Callable[..., Any],
               sources: rt_bump.Sources, out_dir: Path, remote_head: Callable[[str], str],
               fetch_branch: Callable[[str], str | None], read_at: Callable[[str, str], str | None],
               pr_commits: Callable[[int], list[dict[str, Any]]]) -> PlanResult:
    repo_name: str = repo.split("/", 1)[1]
    files: dict[str, str | None] = _pin_files(repo_dir, repo_name)
    bump: rt_bump.BumpPlan = rt_bump.plan_bump(repo_name, files, parents, mode, sources)
    if bump.status in ("problem", "waiting", "noop"):
        why: str = "; ".join(bump.reasons) or "the pins already admit every parent's newest release"
        return PlanResult(bump.status, "bump", f"bump {bump.status}: {why}")
    open_pr: dict[str, Any] | None = next(iter(_open_prs(api, repo, rt.BUMP_BRANCH)), None)
    pr_files: dict[str, str | None] = {}
    commits: list[dict[str, Any]] = []
    if open_pr is not None:
        head: str | None = fetch_branch(rt.BUMP_BRANCH)
        if head is not None:
            pr_files = {rel: read_at(head, rel) for rel in bump.files}
        commits = pr_commits(int(open_pr["number"]))
    decision: rt_bump.Decision = rt_bump.dedupe(bump, open_pr, pr_files, commits)
    base: str = _git(repo_dir, "rev-parse", "HEAD")
    if decision.action == "noop":
        return PlanResult("noop", "bump", f"bump: {decision.reason}")
    if decision.action == "comment":
        plan: dict[str, Any] = {"kind": "bump", "action": "comment", "branch": rt.BUMP_BRANCH, "base_sha": base,
                                "tip": base, "lease": "", "number": decision.number, "title": "", "body": "",
                                "comment": decision.comment, "bundle_sha256": "", "bundle_bytes": 0}
        return PlanResult("write", "bump", f"bump: {decision.reason}; one comment", _write_plan(out_dir, plan))
    lease: str = remote_head(rt.BUMP_BRANCH)
    if decision.action == "update" and lease != decision.lease:
        return PlanResult("noop", "bump", f"bump: {rt.BUMP_BRANCH} moved while planning; the next run replans")
    extra: list[str] = []
    for rel in sorted({e.file for e in bump.edits if e.pin.kind == rt_pins.CARGO}):
        text: str | None = files.get(rel)
        assert text is not None
        try:
            if rt_bump.sync_cargo_lock(repo_dir, rel, text, [e for e in bump.edits if e.file == rel],
                                       [h for h in bump.held if h.file == rel]):
                extra.append(rt_bump.CARGO_LOCK)
        except rt_pins.PinError as e:
            _git(repo_dir, "checkout", "--quiet", "--", ".")
            return PlanResult("problem", "bump", f"bump problem: {e}")
    tip: str = _commit(repo_dir, rt.BUMP_BRANCH, base, bump.files, bump.subject, bump.body, extra)
    size, digest = _bundle(repo_dir, out_dir, rt.BUMP_BRANCH, base, tip)
    body: str = (f"{bump.body}\n\n---\n\nOpened by the release train. One bump branch per repository: a newer parent "
                 "release updates this PR while only the train has touched it. Review and squash-merge; the merge "
                 "starts the release.")
    plan = {"kind": "bump", "action": decision.action, "branch": rt.BUMP_BRANCH, "base_sha": base, "tip": tip,
            "lease": lease, "number": decision.number, "title": bump.subject, "body": body, "comment": "",
            "bundle_sha256": digest, "bundle_bytes": size}
    return PlanResult("write", "bump", f"bump {decision.action}: {bump.subject}", _write_plan(out_dir, plan))


def _release() -> PlanResult:
    """A weekly release: the repository's own Release: Bump computes the version and opens the release PR."""
    return PlanResult("release-bump", "release", "release: the repository's own Release: Bump releases")


def repo_state(repo_dir: Path, ref: str, open_bot_pr: bool) -> rt_weekly.RepoState:
    """A repository's weekly-release state at `ref` (a checkout or a blob-less clone with its tags)."""
    previous, tag = rt_release.previous_release(repo_dir, ref)
    commits: list[rt_release.Commit] = rt_release.commits_since(repo_dir, tag, ref)
    config: rt_release.PsrConfig = rt_release.PsrConfig.from_pyproject(
        rt_release.git(repo_dir, "show", f"{ref}:pyproject.toml"))
    releasable: list[str] = [c.sha for c in commits for p in rt_release.parse_all(c, config)
                             if rt_release._level(p, config) is not None]
    dates: dict[str, datetime] = {}
    for line in rt_release.git(repo_dir, "log", "--format=%H %ct", f"refs/tags/{tag}..{ref}").splitlines():
        sha, _, when = line.partition(" ")
        dates[sha] = datetime.fromtimestamp(int(when), timezone.utc)
    tag_date: datetime = datetime.fromtimestamp(
        int(rt_release.git(repo_dir, "log", "-1", "--format=%ct", f"refs/tags/{tag}")), timezone.utc)
    oldest: datetime | None = min((dates[s] for s in releasable if s in dates), default=None)
    return rt_weekly.RepoState(rt_release.next_version(previous, commits, config) is not None, tag_date, open_bot_pr,
                               oldest)


def _has_bot_pr(api: Callable[..., Any], repo: str) -> bool:
    return any(str((p.get("head") or {}).get("ref", "")).startswith("bot/") for p in _open_prs(api, repo))


def plan_job(*, route: str, mode: str, repo: str, repo_dir: Path, parents_text: str, schedule: str,
             weekly_enabled: str, now: datetime, api: Callable[..., Any], sources: rt_bump.Sources,
             ancestor_state: Callable[[Parent], rt_weekly.RepoState | None], out_dir: Path,
             remote_head: Callable[[str], str], fetch_branch: Callable[[str], str | None], today: str,
             read_at: Callable[[str, str], str | None] | None = None,
             pr_commits: Callable[[int], list[dict[str, Any]]] | None = None) -> PlanResult:
    def default_read_at(sha: str, rel: str) -> str | None:
        try:
            return rt_release.git(repo_dir, "show", f"{sha}:{rel}", strip=False)
        except RuntimeError:
            return None

    def default_pr_commits(number: int) -> list[dict[str, Any]]:
        found: Any = api("GET", f"/repos/{repo}/pulls/{number}/commits")
        return list(found) if isinstance(found, list) else []

    try:
        parents: list[Parent] = rt_bump.parse_parents(parents_text)
    except ValueError as e:
        return PlanResult("problem", route, str(e))
    if route == "release":
        return _release()
    if route != "bump":
        return PlanResult("problem", route, f"the plan job does not plan a {route!r} route")
    bumped: PlanResult = _plan_bump(mode=mode, repo=repo, repo_dir=repo_dir, parents=parents, api=api,
                                    sources=sources, out_dir=out_dir, remote_head=remote_head,
                                    fetch_branch=fetch_branch, read_at=read_at or default_read_at,
                                    pr_commits=pr_commits or default_pr_commits)
    if bumped.status != "noop" or not rt_weekly.weekly_due(schedule, now, weekly_enabled):
        return bumped
    own: rt_weekly.RepoState = repo_state(repo_dir, "HEAD", _has_bot_pr(api, repo))
    ancestors: dict[str, rt_weekly.RepoState | None] = {p.package: ancestor_state(p) for p in parents
                                                         if p.kind != rt_bump.CRATE}
    release, why = rt_weekly.decide(own, ancestors, now)
    if not release:
        return PlanResult("noop", "bump", f"{bumped.message}; weekly release deferred: {why}")
    return _release()


# -- the job's real sources -------------------------------------------------------


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https URLs
        return json.loads(resp.read())


def _newest_stable(versions: list[str]) -> str | None:
    parsed: list[Version] = []
    for v in versions:
        try:
            parsed.append(Version(v))
        except InvalidVersion:
            continue
    stable: list[Version] = [v for v in parsed if not v.is_prerelease]
    return str(max(stable)) if stable else None


class LiveSources:
    """PyPI and crates.io, read without credentials."""

    def __init__(self, api: Callable[..., Any]) -> None:
        self.api = api

    def pypi_latest(self, package: str) -> str | None:
        try:
            doc: dict[str, Any] = _get_json(f"https://pypi.org/pypi/{urllib.parse.quote(package)}/json")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        return _newest_stable([v for v, files in (doc.get("releases") or {}).items()
                               if files and not all(f.get("yanked") for f in files)])

    def pypi_requires(self, package: str, version: str) -> list[str]:
        doc: dict[str, Any] = _get_json(f"https://pypi.org/pypi/{urllib.parse.quote(package)}/"
                                        f"{urllib.parse.quote(version)}/json")
        return [str(r) for r in (doc.get("info") or {}).get("requires_dist") or []]

    def crate_latest(self, name: str) -> str:
        doc: dict[str, Any] = _get_json(f"https://crates.io/api/v1/crates/{urllib.parse.quote(name)}")
        found: str | None = _newest_stable([str(v["num"]) for v in doc.get("versions", []) if not v.get("yanked")])
        if found is None:
            raise ValueError(f"crates.io has no release of {name}")
        return found


def _anonymous(repo_dir: Path | None, *args: str) -> str:
    env: dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    cmd: list[str] = ["git", *(["-C", str(repo_dir)] if repo_dir else []), "-c", "credential.helper=",
                      "-c", "http.extraHeader=", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False, timeout=900)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def run() -> int:
    repo: str = os.environ["GITHUB_REPOSITORY"]
    repo_dir: Path = Path(os.environ["RT_REPO_DIR"]).resolve()
    out_dir: Path = Path(os.environ["RT_PLAN_DIR"])
    api: Callable[..., Any] = rt.github_api(os.environ["GITHUB_TOKEN"],
                                            os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    url: str = f"https://github.com/{repo}.git"

    def remote_head(branch: str) -> str:
        out: str = _anonymous(repo_dir, "ls-remote", url, f"refs/heads/{branch}")
        return out.split("\t")[0] if out else ""

    def fetch_branch(branch: str) -> str | None:
        try:
            _anonymous(repo_dir, "fetch", "--quiet", "--no-tags", url, f"+refs/heads/{branch}:refs/rt/{branch}")
        except RuntimeError:
            return None
        return _git(repo_dir, "rev-parse", f"refs/rt/{branch}")

    def ancestor_state(parent: Parent) -> rt_weekly.RepoState | None:
        try:
            default: str = str(api("GET", f"/repos/{parent.repo}")["default_branch"])
            with tempfile.TemporaryDirectory(prefix="rt-ancestor-", dir=os.environ.get("RUNNER_TEMP")) as tmp:
                dest: Path = Path(tmp) / "repo"
                _anonymous(None, "clone", "--quiet", "--filter=blob:none", "--no-checkout", "--single-branch",
                           "--branch", default, f"https://github.com/{parent.repo}.git", str(dest))
                return repo_state(dest, "HEAD", _has_bot_pr(api, parent.repo))
        except (rt.ApiError, RuntimeError, OSError, ValueError, KeyError) as e:
            print(f"::warning::the weekly check could not read {parent.repo}: {type(e).__name__}: {str(e)[:200]}")
            return None

    # The checkout's own identity is not used: every commit names the Actions bot through -c.
    try:
        result: PlanResult = plan_job(
            route=os.environ.get("RT_ROUTE", ""), mode=os.environ.get("RT_MODE", ""), repo=repo, repo_dir=repo_dir,
            parents_text=os.environ.get("RT_PARENTS", ""), schedule=os.environ.get("RT_SCHEDULE", ""),
            weekly_enabled=os.environ.get("RT_WEEKLY_ENABLED", ""), now=datetime.now(timezone.utc), api=api,
            sources=LiveSources(api), ancestor_state=ancestor_state, out_dir=out_dir, remote_head=remote_head,
            fetch_branch=fetch_branch, today=time.strftime("%Y-%m-%d", time.gmtime()))
    except (rt.ApiError, rt.Refused, RuntimeError, OSError, ValueError, KeyError) as e:
        print(f"::error::plan: {type(e).__name__}: {e}"[:1000])
        return 1
    rt.write_output("status", result.status)
    rt.write_output("kind", result.kind)
    rt.write_output("plan_sha256", result.plan_sha256)
    if result.status == "problem":
        print(f"::error::{result.message}")
    elif result.status == "waiting":
        rt._notice(f"Release train: {result.message}")
    rt._summary_line(f"Release train plan: {result.status}: {result.message.replace('`', chr(39))}")
    return 1 if result.status == "problem" else 0
