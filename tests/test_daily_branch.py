"""scripts/daily_branch.sh against a real local bare remote."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "daily_branch.sh"
BOT = "github-actions[bot]"
BRANCH = "new-orders/old"


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """main at [1]; an open robot branch at [1, 2]. Returns (git, commit, run)."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    work, bare = tmp_path / "work", tmp_path / "remote.git"

    def git(*args, cwd=work):
        return subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                              capture_output=True).stdout.strip()

    def commit(branch, text, author, file="eo.json"):
        git("checkout", "-q", branch)
        (work / file).write_text(text)
        git("add", file)
        git("-c", f"user.name={author}", "-c", "user.email=a@b", "commit", "-qm", f"by {author}")
        git("push", "-q", "origin", branch)

    def run(open_branch):
        """A fresh clone, as in the workflow; then an ordinary push."""
        clone, note = tmp_path / "clone", tmp_path / "note.md"
        git("clone", "-q", str(bare), str(clone), cwd=tmp_path)
        git("config", "user.name", BOT, cwd=clone)
        git("config", "user.email", "bot@b", cwd=clone)
        subprocess.run([SCRIPT, open_branch, "new-orders/new", note], cwd=clone, check=True)
        git("push", "-q", "origin", "HEAD", cwd=clone)
        return clone, note.read_text() if note.exists() else "", lambda *a: git(*a, cwd=clone)

    git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    git("init", "-q", "-b", "main", str(work), cwd=tmp_path)
    git("remote", "add", "origin", str(bare))
    (work / "eo.json").write_text("[1]")
    git("add", ".")
    git("-c", "user.name=p", "-c", "user.email=a@b", "commit", "-qm", "start")
    git("push", "-q", "origin", "main")
    git("branch", BRANCH)
    commit(BRANCH, "[1, 2]", BOT)
    return git, commit, run


def test_no_open_pull_request_starts_a_new_branch(remote):
    _, _, run = remote
    _, note, git = run("")
    assert git("branch", "--show-current") == "new-orders/new" and note == ""


def test_without_a_conflict_the_branch_keeps_its_orders(remote):
    _, commit, run = remote
    commit("main", "docs", "Person", file="README.md")
    clone, note, _ = run(BRANCH)
    assert (clone / "eo.json").read_text() == "[1, 2]" and (clone / "README.md").exists()
    assert note == ""


def test_a_conflict_starts_over_from_main_and_names_lost_edits(remote):
    _, commit, run = remote
    commit(BRANCH, "[1, 2, 'fixed']", "Person")
    commit("main", "[1, 3]", "Someone")
    clone, note, git = run(BRANCH)  # run() also proves a plain push is accepted
    assert (clone / "eo.json").read_text() == "[1, 3]"
    assert git("status", "--porcelain") == ""
    assert "Please redo them" in note and "by Person" in note and f"by {BOT}" not in note
    old = note.split("earlier files are at ")[1][:40]
    assert git("show", f"{old}:eo.json") == "[1, 2, 'fixed']"
    assert git("merge-base", "HEAD", "origin/main") == git("rev-parse", "origin/main")


def test_a_conflict_with_no_hand_edits_says_so(remote):
    _, commit, run = remote
    commit("main", "[1, 3]", "Someone")
    _, note, _ = run(BRANCH)
    assert "Nobody had edited" in note
