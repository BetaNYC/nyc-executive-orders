#!/usr/bin/env bash
# Put the daily run on its branch, up to date with origin/main (daily.yml).
#
#   daily_branch.sh <branch of the open pull request, or ""> <new branch name> <note file>
#
# When the open branch conflicts with main, the files are generated JSON that no
# text merge can fix, so the branch starts over from main's files and the run adds
# back whatever is still missing. History is kept and the push stays an ordinary
# one (no force). Edits people made on the branch are replaced, so the note file
# says so and names their commits; the workflow posts it on the pull request.
set -euo pipefail
open_branch=$1 new_branch=$2 note=$3

if [ -z "$open_branch" ]; then
  git checkout -q -b "$new_branch"
  exit 0
fi
git checkout -q "$open_branch"
git merge -q --no-edit origin/main && exit 0
git rev-parse -q --verify MERGE_HEAD >/dev/null || exit 1  # failed, but not on a conflict
git merge --abort

before=$(git rev-parse HEAD)
people=$(git log --no-merges --format='- %h %s (%an)' --perl-regexp \
  --author='^((?!github-actions\[bot\]).*)$' origin/main..HEAD)
git merge -q --ff-only "$(git commit-tree 'origin/main^{tree}' -p HEAD -p origin/main \
  -m 'Start over from main: this branch conflicted with it')"
{
  echo "**This branch conflicted with \`main\`, so it started over from \`main\`'s files.** Orders still missing were read again."
  echo
  if [ -n "$people" ]; then
    echo "**These edits made by people on this branch were replaced. Please redo them** (the earlier files are at $before):"
    echo
    echo "$people"
  else
    echo "Nobody had edited this branch by hand. The earlier files are at $before."
  fi
  echo
} > "$note"
