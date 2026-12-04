# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Bump planning of the release train (reusable_release_train.yml's plan job), ported from the train's
# bump step: which parent releases a repository's pins move to, as one minimal-diff commit on bot/rt-bump.
#
#   parse_parents()    the caller's static `parents` input: `<package>=<owner>/<repo>` for a pinned parent,
#                      `<package>=<owner>/<repo>?order` for an ordering-only parent (cli for the worker agent: never
#                      pinned, but its newest release must admit the new pins, see blockers()), `crate:<name>` for a
#                      Rust crate the bindings pin (openjd-rs, from crates.io)
#   resolve_targets()  the newest release of every parent, not the one that dispatched this run (a dispatch is only a
#                      wake-up): PyPI for packages, crates.io for crates
#   plan_bump()        the pin edits (rt_pins.next_spec, only where the version is outside the pin) and the commit
#                      message (POLICIES: feat! for the libraries, chore(deps) for the worker agent, the crate set for
#                      the model bindings); `waiting` when blockers() finds a published parent capping another target
#                      (the blocking parent's own release dispatches this repository again)
#   dedupe()           one bump branch per repository, the open PR is the state: the same pins are a no-op; newer
#                      releases rebuild the branch (exact lease on the PR's head) unless the fix agent or a person has
#                      touched the PR, which instead gets one comment ("close this PR to restart")
#   sync_cargo_lock()  a tracked Cargo.lock moved to exactly the new crate versions (cargo update), in the same commit
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

import release_train as rt
import rt_release
from rt_pins import CARGO, PYTHON, Pin, PinError, find_pin, next_spec

__all__ = ["PIN", "ORDER", "CRATE", "Parent", "Target", "Sources", "parse_parents", "resolve_targets", "blockers",
           "PinEdit", "BumpPlan", "plan_bump", "Decision", "dedupe", "comment_marker", "sync_cargo_lock", "POLICIES",
           "PYPROJECT", "CARGO_LOCK"]

PIN: str = "pin"
ORDER: str = "order"
CRATE: str = "crate"
PYPROJECT: str = "pyproject.toml"
CARGO_LOCK: str = "Cargo.lock"
_PARENT = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,99})=([A-Za-z0-9-]{1,39}/(?!\.+(?:\?|$))[A-Za-z0-9._-]{1,100})"
                     r"(\?order)?")
_CRATE = re.compile(r"crate:([a-z0-9][a-z0-9_-]{0,63})")


@dataclass(frozen=True)
class Parent:
    package: str
    repo: str  # owner/name of the repository that releases it; "" for a crate
    kind: str


@dataclass(frozen=True)
class CrateSet:
    """Rust crates released together by an external upstream, pinned in one Cargo.toml."""

    file: str
    primary: str  # the crate whose version the commit subject names
    crates: tuple[str, ...]


@dataclass(frozen=True)
class RepoPolicy:
    # Libraries raising a dependency floor use feat! (a minor bump under major_on_zero=false);
    # the worker agent uses chore(deps), which is a patch bump.
    commit_type: str
    crates: CrateSet | None = None


POLICIES: dict[str, RepoPolicy] = {
    "openjd-model-for-python": RepoPolicy(
        "feat!", CrateSet("rust-bindings/Cargo.toml", "openjd-model", ("openjd-expr", "openjd-model", "openjd-sessions"))
    ),
    "openjd-sessions-for-python": RepoPolicy("feat!"),
    "openjd-cli": RepoPolicy("feat!"),
    "deadline-cloud-worker-agent": RepoPolicy("chore(deps)"),
}


def parse_parents(text: str) -> list[Parent]:
    parents: list[Parent] = []
    for token in (t for t in re.split(r"[\s,]+", text or "") if t):
        crate = _CRATE.fullmatch(token)
        if crate is not None:
            parents.append(Parent(crate.group(1), "", CRATE))
            continue
        match = _PARENT.fullmatch(token)
        if match is None or ".." in match.group(2):
            raise ValueError(f"bad parent {token[:120]!r}: want <package>=<owner>/<repo>[?order] or crate:<name>")
        parents.append(Parent(match.group(1), match.group(2), ORDER if match.group(3) else PIN))
    return parents


class Sources(Protocol):
    def pypi_latest(self, package: str) -> str | None: ...

    def pypi_requires(self, package: str, version: str) -> list[str]: ...

    def crate_latest(self, name: str) -> str: ...


@dataclass(frozen=True)
class Target:
    package: str
    version: str
    kind: str
    source: str  # pypi | crates


def resolve_targets(parents: list[Parent], mode: str, sources: Sources) -> tuple[dict[str, Target], list[str]]:
    targets: dict[str, Target] = {}
    problems: list[str] = []
    for parent in parents:
        if parent.kind == CRATE:
            targets[parent.package] = Target(parent.package, sources.crate_latest(parent.package), CRATE, "crates")
            continue
        pypi: str | None = sources.pypi_latest(parent.package)
        best: Target | None = Target(parent.package, pypi, parent.kind, "pypi") if pypi else None
        if best is None:
            problems.append(f"{parent.package} has no published release")
        else:
            targets[parent.package] = best
    return targets, problems


def _requires(target: Target, sources: Sources) -> list[str]:
    if target.source == "pypi":
        return sources.pypi_requires(target.package, target.version)
    return []


def blockers(targets: dict[str, Target], sources: Sources) -> list[str]:
    """Why the bump waits: each pinned or ordering parent whose published release excludes a pinned parent's target. A
    wheel-only parent (cli for the worker agent) that still caps the new version means the child waits for that
    parent's next release instead of opening a PR whose CI cannot resolve."""
    pinned: dict[str, Target] = {str(canonicalize_name(t.package)): t for t in targets.values() if t.kind == PIN}
    ordering: list[Target] = [t for t in targets.values() if t.kind == ORDER
                              and str(canonicalize_name(t.package)) not in pinned]
    found: list[str] = []
    for target in [*pinned.values(), *ordering]:
        for line in _requires(target, sources):
            try:
                req = Requirement(line)
            except InvalidRequirement:
                continue
            if req.marker is not None and not req.marker.evaluate({"extra": ""}):
                continue  # an extra's or another platform's requirement
            other: Target | None = pinned.get(str(canonicalize_name(req.name)))
            if other is None or other.package == target.package or req.specifier.contains(other.version,
                                                                                            prereleases=True):
                continue
            found.append(f"{target.package} {target.version} requires {req.name}{req.specifier}, which excludes "
                         f"{other.package} {other.version}")
    return found


@dataclass(frozen=True)
class PinEdit:
    file: str
    pin: Pin
    to_pin: str
    version: str


@dataclass(frozen=True)
class BumpPlan:
    status: str  # edit | noop | waiting | problem
    reasons: list[str] = field(default_factory=list)
    edits: tuple[PinEdit, ...] = ()
    # Crate pins that already admit their released version: the manifest keeps them, a tracked Cargo.lock still
    # moves them to the released set (sync_cargo_lock).
    held: tuple[PinEdit, ...] = ()
    subject: str = ""
    body: str = ""
    files: dict[str, str] = field(default_factory=dict)  # each edited file's new text


def _apply(text: str, edits: list[PinEdit]) -> str:
    for edit in sorted(edits, key=lambda e: e.pin.start, reverse=True):
        text = text[: edit.pin.start] + edit.to_pin + text[edit.pin.end:]
    return text


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _shown(edit: PinEdit) -> str:
    """How a subject names the new requirement: the floor of a range, or the exact pin."""
    first: str = edit.to_pin.split(",")[0].strip()
    return first.lstrip("=<>~! ")


def _message(policy: RepoPolicy, edits: tuple[PinEdit, ...], targets: dict[str, Target]) -> tuple[str, str]:
    kind: str = policy.commit_type
    if policy.crates is not None and all(e.pin.kind == CARGO for e in edits):
        primary: Target | None = targets.get(policy.crates.primary)
        version: str = primary.version if primary is not None else edits[0].version
        subject: str = f"{kind}: Bump openjd-* Rust crates to the {policy.crates.primary} {version} release"
    elif kind.startswith("feat"):
        subject = f"{kind}: Require " + _join([f"{e.pin.package} {_shown(e)}" for e in edits])
    else:
        subject = f"{kind}: bump " + _join([f"{e.pin.package} to {_shown(e)}" for e in edits])
    body: str = "\n".join(f"{e.pin.package} {e.pin.spec} -> {e.to_pin} in {e.file}, for the {e.pin.package} "
                          f"{e.version} release." for e in edits)
    return subject, body


def plan_bump(repo_name: str, files: dict[str, str | None], parents: list[Parent], mode: str,
              sources: Sources) -> BumpPlan:
    """The bump of `repo_name` whose pin files hold `files` (rel path -> text, None when absent); side-effect free."""
    policy: RepoPolicy | None = POLICIES.get(repo_name)
    if policy is None:
        return BumpPlan("problem", [f"{repo_name} has no bump policy"])
    targets, problems = resolve_targets(parents, mode, sources)
    edits: list[PinEdit] = []
    held: list[PinEdit] = []
    notes: list[str] = []
    for target in targets.values():
        if target.kind == ORDER:
            continue  # never pinned; only blockers() reads it
        if target.kind == CRATE:
            if policy.crates is None or target.package not in policy.crates.crates:
                problems.append(f"crate {target.package} is not in {repo_name}'s crate set")
                continue
            rel, kind = policy.crates.file, CARGO
        else:
            rel, kind = PYPROJECT, PYTHON
        text: str | None = files.get(rel)
        pin: Pin | None = find_pin(text, target.package, kind) if text is not None else None
        if pin is None:
            problems.append(f"{target.package} is not a dependency in {rel}")
            continue
        try:
            to_pin: str | None = next_spec(pin, target.version)
        except PinError as e:
            if "is lower than" in str(e):
                # The pin already names a newer release than any this run can install (a pin raised by hand ahead
                # of the parent's publish, say): nothing to move.
                notes.append(f"{target.package}: the newest release {target.version} is below the pin {pin.spec}")
            else:
                problems.append(f"{target.package} {pin.spec!r} in {rel}: {e}")
            continue
        if to_pin is not None:
            edits.append(PinEdit(rel, pin, to_pin, target.version))
        elif kind == CARGO:
            held.append(PinEdit(rel, pin, pin.spec, target.version))
    if problems:
        return BumpPlan("problem", problems)
    if not edits:
        return BumpPlan("noop", notes)
    blocked: list[str] = blockers(targets, sources)
    if blocked:
        return BumpPlan("waiting", blocked)
    subject, body = _message(policy, tuple(edits), targets)
    new_files: dict[str, str] = {}
    for rel in sorted({e.file for e in edits}):
        text = files[rel]
        assert text is not None
        new_files[rel] = _apply(text, [e for e in edits if e.file == rel])
    return BumpPlan("edit", notes, tuple(edits), tuple(held), subject, body, new_files)


@dataclass(frozen=True)
class Decision:
    action: str  # create | update | noop | comment
    reason: str = ""
    number: int = 0
    lease: str = ""
    comment: str = ""


def comment_marker(subject: str) -> str:
    return f"<!-- release-train: newer {subject} -->"


def dedupe(plan: BumpPlan, pr: dict[str, Any] | None, pr_files: dict[str, str | None],
           pr_commits: list[dict[str, Any]]) -> Decision:
    """What to do with the open bump PR (`pr`, its head's pin files and commits) for an `edit` plan."""
    if pr is None:
        return Decision("create", "no open bump PR")
    number: int = int(pr["number"])
    if all(pr_files.get(rel) == text for rel, text in plan.files.items()):
        return Decision("noop", f"PR #{number} already holds these pins", number)
    refusal: str = rt.agent_refusal(pr, pr_commits)
    if refusal:
        comment: str = (f"A newer release is out: the release train would now make this PR `{plan.subject}`, but "
                        f"{refusal}, so the train leaves it as it is. Merge it as it is, or close this PR to restart: "
                        f"the next release-train run opens a fresh one.\n\n{comment_marker(plan.subject)}")
        return Decision("comment", refusal, number, comment=comment)
    return Decision("update", "newer releases", number, str((pr.get("head") or {}).get("sha", "")))


def sync_cargo_lock(repo: Path, rel: str, base_text: str, edits: list[PinEdit], held: list[PinEdit]) -> bool:
    """Move a tracked Cargo.lock to exactly the new versions of the crates edited in `rel` (and the held ones of the
    same released set). The manifest is resolved once with each crate pinned `=version`; the caller then writes it
    with the plain pins, as the real bump PRs record it. Returns whether a lock was updated."""
    cargo_edits: list[PinEdit] = [e for e in edits if e.pin.kind == CARGO]
    if not cargo_edits or not rt_release.git(repo, "ls-files", "--", CARGO_LOCK):
        return False
    cargo: str | None = shutil.which("cargo")
    if cargo is None:
        raise PinError(f"cargo is not on PATH; it is needed to update {CARGO_LOCK}")
    exact: list[PinEdit] = [replace(e, to_pin=f"={e.to_pin}") for e in cargo_edits]
    exact += [replace(h, to_pin=f"={h.version}") for h in held if h.pin.kind == CARGO]
    manifest: Path = repo / rel
    manifest.write_bytes(_apply(base_text, exact).encode())
    # cargo reads the public crates.io index and the caller's git dependencies anonymously: the job's token, and any
    # git credential setting, stay out of a tool run on the caller's code.
    env: dict[str, str] = {k: v for k, v in os.environ.items()
                           if k not in ("GITHUB_TOKEN", "GH_TOKEN") and not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run([cargo, "update", "--workspace", "--manifest-path", str(manifest)], cwd=repo,
                          capture_output=True, text=True, env=env, check=False, timeout=900)
    if proc.returncode != 0:
        lines: list[str] = proc.stderr.strip().splitlines()
        raise PinError(f"cargo update for {CARGO_LOCK} failed: {lines[-1] if lines else proc.returncode}")
    return True

