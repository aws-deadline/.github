# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Shared by the release-train tests: puts .github/scripts on sys.path so the rt_* modules (and the
# release_train module they share helpers with) import the way the workflow runs them.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPTS: Path = Path(__file__).parents[1] / ".github" / "scripts"
WORKFLOWS: Path = Path(__file__).parents[1] / ".github" / "workflows"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

GIT_ENV: dict[str, str] = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t",
                           "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
                           "PATH": os.environ["PATH"], "HOME": os.devnull}


def sh(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**GIT_ENV, **(env or {})}).stdout.strip()


def init_repo(path: Path, branch: str = "trunk") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    sh(path, "init", "--quiet", "-b", branch)
    return path


BOT_IDENTITY: dict[str, str] = {"GIT_AUTHOR_NAME": "github-actions[bot]",
                                "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
                                "GIT_COMMITTER_NAME": "github-actions[bot]",
                                "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com"}


def commit(repo: Path, files: dict[str, str], message: str, date: str = "", bot: bool = False) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
        sh(repo, "add", "--", rel)
    env: dict[str, str] = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
    if bot:
        env.update(BOT_IDENTITY)
    sh(repo, "commit", "--quiet", "--allow-empty", "-m", message, env=env)
    return sh(repo, "rev-parse", "HEAD")
