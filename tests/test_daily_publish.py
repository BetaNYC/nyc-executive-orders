"""scripts/daily_publish.sh against a real local bare remote."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "daily_publish.sh"
# Stands in for run_daily.py: adds one line to what main holds, and counts its runs.
HARVEST = """echo run >> "$REPORT/runs"; echo "1 added" > "$REPORT/report.md"
grep -q new corpus/eo.json || echo new >> corpus/eo.json"""


@pytest.fixture
def remote(tmp_path, monkeypatch):
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(name, "/dev/null")
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(name, "robot")
    for name in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "robot@example.org")
    bare, other, clone, report = (tmp_path / n for n in ("main.git", "other", "clone", "report"))
    report.mkdir()

    def git(*args, cwd=clone):
        return subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                              capture_output=True).stdout.strip()

    git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    git("clone", "-q", str(bare), str(other), cwd=tmp_path)
    git("checkout", "-q", "-b", "main", cwd=other)
    for name in ("corpus/eo.json", "pdfs/a.pdf", "supersession_report.md"):
        (other / name).parent.mkdir(exist_ok=True)
        (other / name).write_text("old\n")
    git("add", ".", cwd=other)
    git("commit", "-qm", "start", cwd=other)
    git("push", "-q", "origin", "main", cwd=other)
    git("clone", "-q", str(bare), str(clone), cwd=tmp_path)

    def publish(harvest=HARVEST, tests="true"):
        return subprocess.run([SCRIPT, report], cwd=clone, text=True, capture_output=True, env={
            **os.environ, "HARVEST": harvest, "TESTS": tests, "OTHER": str(other)}).returncode

    def on_main(path="corpus/eo.json"):
        return git("show", f"main:{path}", cwd=bare)

    def log():
        return git("log", "--format=%s", "main", cwd=bare).splitlines()

    return publish, on_main, log, report


def test_passes_and_pushes_then_finds_nothing_new(remote):
    publish, on_main, log, _ = remote
    assert publish() == 0
    assert on_main() == "old\nnew" and len(log()) == 2
    assert publish() == 0
    assert len(log()) == 2


@pytest.mark.parametrize("bad", [{"tests": "false"}, {"harvest": HARVEST + "\nexit 1"}])
def test_a_failed_test_or_harvest_pushes_nothing(remote, bad):
    publish, on_main, log, _ = remote
    assert publish(**bad) != 0
    assert on_main() == "old" and len(log()) == 1


# Someone pushes to main while the tests run.
MOVE = """cd "$OTHER" && git pull -q origin main && echo "$RANDOM$RANDOM" >> README.md \
  && git add . && git commit -qm "someone else" && git push -q origin main"""


def test_main_moved_once_starts_again_from_the_new_main(remote):
    publish, on_main, log, report = remote
    once = f'[ -e "$REPORT/moved" ] || {{ touch "$REPORT/moved"; {MOVE}; }}'
    assert publish(tests=once) == 0
    assert on_main() == "old\nnew" and on_main("README.md")
    assert log()[1:] == ["someone else", "start"]  # theirs kept, ours on top, no force
    assert (report / "runs").read_text().count("run") == 2


def test_main_moved_twice_gives_up_and_says_so(remote):
    publish, on_main, log, report = remote
    assert publish(tests=MOVE) == 1
    assert on_main() == "old" and log() == ["someone else", "someone else", "start"]
    assert "Could not push" in (report / "alert.md").read_text()
