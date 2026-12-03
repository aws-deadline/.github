# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The next release version of the release train's weekly check (rt_release.py): the repository's own semantic-release
# rules, from the previous release tag.

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest import TestCase, main as unittest_main

from rt_helpers import commit, init_repo, sh

import rt_release
from rt_release import Commit, PsrConfig

OPENJD_PSR = ('[project]\nname = "openjd-cli"\n\n[tool.semantic_release]\nmajor_on_zero = false\n\n'
              '[tool.semantic_release.commit_parser_options]\nallowed_tags = ["build", "chore", "ci", "docs", "feat", '
              '"fix", "perf", "style", "refactor", "test"]\nminor_tags = []\npatch_tags = ["chore", "feat", "fix", '
              '"perf", "refactor"]\n')


class TestVersion(TestCase):
    config = PsrConfig.from_pyproject(OPENJD_PSR)

    def test_the_repositorys_rules_decide_the_next_version(self) -> None:
        cases = [(["feat!: Require openjd-model 0.19 (#12)"], "0.11.0"),  # breaking on 0.x is a minor
                 (["feat: add a flag"], "0.10.1"),  # minor_tags = [] makes feat a patch here
                 (["docs: words", "fix: a bug"], "0.10.1"),
                 (["docs: words", "ci: x"], None),
                 (["chore(release): 0.10.0"], "0.10.1")]
        for messages, expected in cases:
            with self.subTest(messages=messages):
                commits = [Commit(str(i) * 40, m) for i, m in enumerate(messages)]
                self.assertEqual(rt_release.next_version("0.10.0", commits, self.config), expected)

    def test_a_squash_commit_is_read_commit_by_commit(self) -> None:
        squash = Commit("a" * 40, "docs: retitled squash (#5)\n\n* fix!: break the api surface\n\n* docs: more words")
        self.assertEqual(rt_release.next_version("0.10.0", [squash], self.config), "0.11.0")

    def test_merge_commits_are_ignored(self) -> None:
        self.assertIsNone(rt_release.next_version("0.10.0", [Commit("a" * 40, "fix: x", parents=2)], self.config))


class TestPreviousRelease(TestCase):
    """The weekly check's starting point: the highest release tag reachable from the ref, and the commits since."""

    def setUp(self) -> None:
        self.repo = init_repo(Path(tempfile.mkdtemp()) / "repo", "mainline")
        self.first = commit(self.repo, {"pyproject.toml": OPENJD_PSR}, "init")
        sh(self.repo, "tag", "0.9.0")
        self.second = commit(self.repo, {"a.txt": "a"}, "fix: a")
        sh(self.repo, "tag", "0.10.0")
        sh(self.repo, "tag", "latest")

    def test_the_highest_x_y_z_tag_wins_whatever_its_name_sorts_as(self) -> None:
        self.assertEqual(rt_release.previous_release(self.repo, "HEAD"), ("0.10.0", "0.10.0"))
        self.assertEqual(rt_release.previous_release(self.repo, self.first), ("0.9.0", "0.9.0"))

    def test_a_tag_off_the_ref_is_not_a_previous_release(self) -> None:
        sh(self.repo, "switch", "--quiet", "-c", "side", self.first)
        commit(self.repo, {"b.txt": "b"}, "feat: side")
        sh(self.repo, "tag", "0.11.0")
        self.assertEqual(rt_release.previous_release(self.repo, "mainline"), ("0.10.0", "0.10.0"))

    def test_no_release_tag_is_an_error(self) -> None:
        bare = init_repo(Path(tempfile.mkdtemp()) / "bare", "mainline")
        commit(bare, {"x": "x"}, "init")
        sh(bare, "tag", "latest")
        with self.assertRaisesRegex(ValueError, "no release tag is reachable from HEAD"):
            rt_release.previous_release(bare, "HEAD")

    def test_the_commits_since_a_tag_are_newest_first_with_their_parents_counted(self) -> None:
        third = commit(self.repo, {"b.txt": "b"}, "feat: b\n\nbody")
        fourth = commit(self.repo, {"c.txt": "c"}, "docs: c")
        got = rt_release.commits_since(self.repo, "0.10.0", "HEAD")
        self.assertEqual([(c.sha, c.message.strip(), c.parents) for c in got],
                         [(fourth, "docs: c", 1), (third, "feat: b\n\nbody", 1)])


if __name__ == "__main__":
    unittest_main()
