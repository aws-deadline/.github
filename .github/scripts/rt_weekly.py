# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The weekly release of the release train, stateless: no ledger, every answer from tags, commits and open
# PRs. A repository releases what is merged ("weekly") when
#   - the run is the Monday schedule, or a daily schedule run later in the same ISO week (Tuesday to Sunday), and the
#     caller's RELEASE_TRAIN_WEEKLY variable is not "false";
#   - it has releasable commits since its last release tag (semantic-release's rules, rt_release.next_version);
#   - none of its release tags is dated this ISO week (one weekly release per week);
#   - it has no open release-train PR (bot/*) of its own;
#   - none of its ancestors (the caller's static parents) has an open release-train PR or releasable commits: those
#     release first, and their release dispatches this repository's bump;
#   - on a daily run, at least one releasable commit is older than this week's Monday check: a repository deferred on
#     Monday is re-evaluated by the daily runs until Sunday, but a change merged after the Monday check waits for the
#     next week.
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

__all__ = ["RepoState", "weekly_due", "decide", "DAILY_CRON", "WEEKLY_CRON", "monday_check"]

DAILY_CRON: str = "17 6 * * *"
WEEKLY_CRON: str = "17 15 * * 1"


@dataclass(frozen=True)
class RepoState:
    releasable: bool
    last_tag_date: datetime | None
    open_bot_pr: bool
    oldest_releasable: datetime | None


def monday_check(now: datetime) -> datetime:
    """This ISO week's Monday schedule (15:17 UTC)."""
    utc: datetime = now.astimezone(timezone.utc)
    monday: datetime = (utc - timedelta(days=utc.weekday())).replace(hour=15, minute=17, second=0, microsecond=0)
    return monday


def weekly_due(schedule: str, now: datetime, enabled: str) -> bool:
    if enabled.strip().lower() == "false":
        return False
    if schedule == WEEKLY_CRON:
        return True
    return schedule == DAILY_CRON and now.astimezone(timezone.utc) >= monday_check(now)


def _same_week(a: datetime, b: datetime) -> bool:
    return a.astimezone(timezone.utc).isocalendar()[:2] == b.astimezone(timezone.utc).isocalendar()[:2]


def decide(own: RepoState, ancestors: dict[str, RepoState | None], now: datetime) -> tuple[bool, str]:
    """(release, reason): whether this repository releases this week now, and why not."""
    if not own.releasable:
        return False, "no releasable commits since the last tag"
    if own.last_tag_date is not None and _same_week(own.last_tag_date, now):
        return False, f"already released this week (a tag dated {own.last_tag_date.date().isoformat()})"
    if own.open_bot_pr:
        return False, "its own release-train PR is open"
    for name, state in ancestors.items():
        if state is None:
            return False, f"ancestor {name} could not be read"
        if state.open_bot_pr:
            return False, f"ancestor {name} has an open release-train PR"
        if state.releasable:
            return False, f"ancestor {name} has releasable commits; it releases first"
    check: datetime = monday_check(now)
    if own.oldest_releasable is not None and own.oldest_releasable > check:
        return False, "every releasable commit is newer than this week's Monday check; next week"
    return True, "releasable"
