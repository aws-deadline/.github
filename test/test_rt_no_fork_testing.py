# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Only live mode belongs in the release train. This test fails if a non-live mode, its marker comment or its names
# come back, whole or split across string literals.

from __future__ import annotations

import re
from pathlib import Path
from unittest import TestCase, main as unittest_main

import rt_helpers  # noqa: F401 - puts .github/scripts on sys.path

import release_train as rt

ROOT: Path = Path(__file__).parents[1]
# Assembled from parts so this file does not match itself.
FORBIDDEN: tuple[str, ...] = (
    "FORK" + "-ONLY",
    "not an " + "official release",
    "rt_" + "wheels",
    "FORK_" + "DISPATCH",
)
# Fragments, so a name split across string literals is caught too.
FRAGMENTS: tuple[str, ...] = ("re" + "hear", "se" + "ant")
PATTERN = re.compile("|".join(re.escape(f) for f in FORBIDDEN + FRAGMENTS), re.IGNORECASE)
THIS_FILE: Path = Path(__file__).resolve()
TEXT_SUFFIXES = frozenset({".py", ".yml", ".yaml", ".md", ".txt", ".toml", ".json", ".cfg", ".ini", ""})


def files() -> list[Path]:
    found: list[Path] = []
    for path in sorted(ROOT.rglob("*")):
        parts = path.relative_to(ROOT).parts
        if ".git" in parts or "__pycache__" in parts or not path.is_file() or path.suffix not in TEXT_SUFFIXES:
            continue
        found.append(path)
    return found


class TestLiveOnly(TestCase):
    def test_the_scan_covers_the_train(self) -> None:
        names = {p.relative_to(ROOT).as_posix() for p in files()}
        for expected in (".github/scripts/release_train.py", ".github/workflows/reusable_release_train.yml",
                         ".github/workflows/reusable_python_build.yml", "test/test_release_train.py"):
            with self.subTest(expected=expected):
                self.assertIn(expected, names)

    def test_no_file_holds_a_forbidden_string(self) -> None:
        hits: list[str] = []
        for path in files():
            if path.resolve() == THIS_FILE:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if PATTERN.search(line):
                    hits.append(f"{path.relative_to(ROOT).as_posix()}:{number}: {line.strip()[:120]}")
        self.assertEqual(hits, [])

    def test_this_file_holds_no_fragment_whole(self) -> None:
        text: str = THIS_FILE.read_text(encoding="utf-8").lower()
        for fragment in FRAGMENTS:
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, text)

    def test_only_live_mode_runs(self) -> None:
        self.assertEqual(rt.MODES, frozenset({"live"}))

    def test_a_dispatch_token_is_chosen_by_the_owner_alone(self) -> None:
        self.assertEqual(rt.dispatch_org("OpenJobDescription/openjd-cli"), "openjobdescription")
        self.assertEqual(rt.dispatch_org("Example-Owner/openjd-cli"), "example-owner")
        self.assertNotIn("example-owner", rt.DISPATCH_TOKEN_ENV)


if __name__ == "__main__":
    unittest_main()
