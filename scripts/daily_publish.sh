#!/usr/bin/env bash
# Harvest, test, and commit new orders straight to main (daily.yml).
#
#   daily_publish.sh <report dir>
#
# Nothing is pushed unless the harvest and the whole test suite pass. The push is
# an ordinary one. If main moved meanwhile, start once more from the new main; if it
# moved again, stop. HARVEST and TESTS are replaced in tests/test_daily_publish.py.
set -euo pipefail
export REPORT=$1
# shellcheck disable=SC2016  # expanded by the bash -c below
harvest=${HARVEST:-'uv run --extra ocr python scripts/run_daily.py --report-dir "$REPORT" --accept "${ACCEPT:-}"'}
tests=${TESTS:-'uv run --extra ocr --with pytest python -m pytest -q'}

for _ in 1 2; do
  git fetch -q origin main
  git checkout -q --detach FETCH_HEAD
  bash -c "$harvest"
  bash -c "$tests"
  git add corpus pdfs supersession_report.md
  if git diff --cached --quiet; then
    echo "Nothing new."
    exit 0
  fi
  git commit -q -m "data: new mayoral orders found $(date -u +%F)" -m "$(cat "$REPORT/report.md")"
  if git push origin HEAD:main; then exit 0; fi
done
echo "Could not push: main moved twice, or the push was refused." | tee -a "$REPORT/alert.md" >&2
exit 1
