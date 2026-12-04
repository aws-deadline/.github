# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The stateless weekly release (rt_weekly.py): when a repository releases what is merged without a bump, and why it
# defers. No ledger: every answer comes from tags, commits and open PRs.

from __future__ import annotations

from datetime import datetime, timezone
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import rt_weekly
from rt_weekly import RepoState

DAILY = "17 6 * * *"
WEEKLY = "17 15 * * 1"
# 2026-11-30 is a Monday.
MONDAY_CRON = datetime(2026, 11, 30, 15, 17, tzinfo=timezone.utc)
WEDNESDAY = datetime(2026, 12, 2, 6, 17, tzinfo=timezone.utc)
LAST_WEEK = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
THIS_TUESDAY = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def ready(**fields: object) -> RepoState:
    base: dict[str, object] = {"releasable": True, "last_tag_date": LAST_WEEK, "open_bot_pr": False,
                               "oldest_releasable": LAST_WEEK}
    base.update(fields)
    return RepoState(**base)  # type: ignore[arg-type]


QUIET = RepoState(releasable=False, last_tag_date=LAST_WEEK, open_bot_pr=False, oldest_releasable=None)


class TestDue(TestCase):
    def test_the_monday_schedule_and_the_daily_runs_after_it_check(self) -> None:
        cases = [(WEEKLY, MONDAY_CRON, "", True),
                 (DAILY, WEDNESDAY, "", True),
                 (DAILY, datetime(2026, 11, 30, 6, 17, tzinfo=timezone.utc), "", False),  # Monday, before the cron
                 (DAILY, datetime(2026, 12, 6, 6, 17, tzinfo=timezone.utc), "", True),  # Sunday
                 ("", WEDNESDAY, "", False),  # not a schedule run
                 ("5 4 * * *", WEDNESDAY, "", False),
                 (WEEKLY, MONDAY_CRON, "false", False),
                 (DAILY, WEDNESDAY, "FALSE", False),
                 (WEEKLY, MONDAY_CRON, "true", True)]
        for schedule, now, enabled, due in cases:
            with self.subTest(schedule=schedule, now=now.isoformat(), enabled=enabled):
                self.assertEqual(rt_weekly.weekly_due(schedule, now, enabled), due)


class TestDecide(TestCase):
    def test_a_repository_with_releasable_commits_and_a_quiet_ancestry_releases(self) -> None:
        self.assertEqual(rt_weekly.decide(ready(), {"openjd-model": QUIET}, MONDAY_CRON), (True, "releasable"))

    def test_the_reasons_it_defers(self) -> None:
        cases = {
            "no releasable commits since the last tag": (QUIET, {}),
            "already released this week (a tag dated 2026-12-01)": (ready(last_tag_date=THIS_TUESDAY), {}),
            "its own release-train PR is open": (ready(open_bot_pr=True), {}),
            "ancestor openjd-model has an open release-train PR": (ready(), {"openjd-model": ready(open_bot_pr=True)}),
            "ancestor openjd-sessions has releasable commits; it releases first":
                (ready(), {"openjd-model": QUIET, "openjd-sessions": ready()}),
        }
        for reason, (own, ancestors) in cases.items():
            with self.subTest(reason):
                self.assertEqual(rt_weekly.decide(own, ancestors, WEDNESDAY), (False, reason))

    def test_a_daily_run_releases_only_commits_that_were_there_at_the_monday_check(self) -> None:
        merged_today = ready(oldest_releasable=datetime(2026, 12, 2, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(rt_weekly.decide(merged_today, {}, WEDNESDAY),
                         (False, "every releasable commit is newer than this week's Monday check; next week"))
        self.assertEqual(rt_weekly.decide(ready(), {}, WEDNESDAY), (True, "releasable"))
        # On the Monday run itself, anything merged before it counts.
        self.assertEqual(rt_weekly.decide(ready(oldest_releasable=datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)),
                                          {}, MONDAY_CRON), (True, "releasable"))

    def test_an_ancestor_that_could_not_be_read_defers_rather_than_guessing(self) -> None:
        self.assertEqual(rt_weekly.decide(ready(), {"openjd-model": None}, WEDNESDAY),
                         (False, "ancestor openjd-model could not be read"))


if __name__ == "__main__":
    unittest_main()
