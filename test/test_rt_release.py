# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The release train's weekly release: the next version from the repository's own semantic-release rules
# (rt_release.py), and when the stateless weekly check releases or defers (rt_weekly.py).

from __future__ import annotations

from datetime import datetime, timezone
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import rt_release
import rt_weekly
from rt_release import Commit, PsrConfig
from rt_weekly import RepoState

OPENJD_PSR = ('[project]\nname = "openjd-cli"\n\n[tool.semantic_release]\nmajor_on_zero = false\n\n'
              '[tool.semantic_release.commit_parser_options]\nallowed_tags = ["build", "chore", "ci", "docs", "feat", '
              '"fix", "perf", "style", "refactor", "test"]\nminor_tags = []\npatch_tags = ["chore", "feat", "fix", '
              '"perf", "refactor"]\n')
DAILY = "17 6 * * *"
WEEKLY = "17 15 * * 1"
MONDAY_CRON = datetime(2026, 11, 30, 15, 17, tzinfo=timezone.utc)  # 2026-11-30 is a Monday.
WEDNESDAY = datetime(2026, 12, 2, 6, 17, tzinfo=timezone.utc)
LAST_WEEK = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


class TestNextVersion(TestCase):
    def test_the_repositorys_rules_decide_the_next_version(self) -> None:
        config = PsrConfig.from_pyproject(OPENJD_PSR)
        cases = [(["feat!: Require openjd-model 0.19 (#12)"], "0.11.0"),  # breaking on 0.x is a minor
                 (["feat: add a flag"], "0.10.1"),  # minor_tags = [] makes feat a patch here
                 (["docs: words", "fix: a bug"], "0.10.1"),
                 (["docs: words", "ci: x"], None),
                 (["docs: squash (#5)\n\n* fix!: break the api surface\n\n* docs: more"], "0.11.0")]
        for messages, expected in cases:
            with self.subTest(messages=messages):
                commits = [Commit(str(i) * 40, m) for i, m in enumerate(messages)]
                self.assertEqual(rt_release.next_version("0.10.0", commits, config), expected)


def ready(**fields: object) -> RepoState:
    base: dict[str, object] = {"releasable": True, "last_tag_date": LAST_WEEK, "open_bot_pr": False,
                               "oldest_releasable": LAST_WEEK, **fields}
    return RepoState(**base)  # type: ignore[arg-type]


class TestWeekly(TestCase):
    def test_the_check_is_due_on_the_monday_schedule_and_after_unless_paused(self) -> None:
        cases = [(WEEKLY, MONDAY_CRON, "", True),
                 (DAILY, WEDNESDAY, "", True),
                 (DAILY, datetime(2026, 11, 30, 6, 17, tzinfo=timezone.utc), "", False),  # Monday, before the cron
                 ("", WEDNESDAY, "", False),  # not a schedule run
                 (WEEKLY, MONDAY_CRON, "false", False),  # paused
                 (DAILY, WEDNESDAY, "FALSE", False)]
        for schedule, now, enabled, due in cases:
            with self.subTest(schedule=schedule, now=now.isoformat(), enabled=enabled):
                self.assertEqual(rt_weekly.weekly_due(schedule, now, enabled), due)

    def test_it_releases_or_says_why_it_defers(self) -> None:
        quiet = ready(releasable=False, oldest_releasable=None)
        cases = {
            "releasable": (ready(), {"openjd-model": quiet}),
            "no releasable commits since the last tag": (quiet, {}),
            "its own release-train PR is open": (ready(open_bot_pr=True), {}),
            "ancestor openjd-sessions has releasable commits; it releases first":
                (ready(), {"openjd-model": quiet, "openjd-sessions": ready()}),
            "ancestor openjd-model could not be read": (ready(), {"openjd-model": None}),
        }
        for reason, (own, ancestors) in cases.items():
            with self.subTest(reason):
                self.assertEqual(rt_weekly.decide(own, ancestors, WEDNESDAY), (reason == "releasable", reason))


if __name__ == "__main__":
    unittest_main()
