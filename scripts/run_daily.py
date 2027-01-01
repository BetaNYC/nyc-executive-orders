#!/usr/bin/env python3
"""Add newly posted mayoral orders to the corpus. Runs three times a day (issue #23).

One request reads the newest page of the City's list; if the corpus holds all of it,
that is the whole run. Otherwise it reads the year's list, downloads the PDF of every
missing order, reads its text, appends it, and rebuilds the supersession graph and
the agency scan. It reuses the harvest, parse, supersede and lineage stages as they
are; the only new idea is APPENDING. A full `run_parse.py` needs every source PDF on
disk (1.1 GB of git-LFS). This parses the new PDFs only.

No person reads an order before it is published, so an order goes in only if its text
was read and the number and date PRINTED on it agree with the City's list
(:func:`check_text`), and the text is complete and readable. One that fails is left out, reported, and tried again next
run. --accept adds one a person has checked.

Commits and pushes nothing: scripts/daily_publish.sh does that, after the tests.

Writes to --report-dir:
  report.md   what was added, and the counts (the commit message)
  alert.md    empty unless a person is needed

Exit codes: 0 finished (look at alert.md), 1 stopped, publish nothing: refused,
partial list, more than MAX_NEW new orders, or an existing record would change.

    uv run --extra ocr python scripts/run_daily.py --report-dir /tmp/eo-daily
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import run_supersede  # noqa: E402
from nyc_executive_orders import config, textlayer  # noqa: E402
from nyc_executive_orders.build_corpus import (  # noqa: E402
    TEXT_QUALITY_NO_TEXT,
    VLM_PROVENANCE_FILENAME,
    parse_record,
    render_markdown,
)
from nyc_executive_orders.clean import TEXT_QUALITY_REVIEW  # noqa: E402
from nyc_executive_orders.enumerate import list_latest  # noqa: E402
from nyc_executive_orders.fetch import Fetcher, FetchError, build_fetcher  # noqa: E402
from nyc_executive_orders.harvest import TooManyNew, run_harvest  # noqa: E402
from nyc_executive_orders.identity import mint_eo_id  # noqa: E402

STALE_DAYS = 14
# About a month of orders. More at once means the list or our reading of it broke.
MAX_NEW = 25
# The only fields of an existing record a run may change (run_supersede.py).
GRAPH_FIELDS = {"supersedes", "superseded_by", "in_effect", "establishes_entity"}

_PRINTED_NUMBER_RE = re.compile(
    r"(EMERGENCY\s+)?EXECUTIVE\s+ORDER\s+(?:No\.?\s*)?(\d+(?:\.\d+)?)", re.IGNORECASE)
_PRINTED_DATE_RE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|October|November"
    r"|December)\s+(\d{1,2})(?:\s*[,.]\s*|\s+)(\d{4})", re.IGNORECASE)
# Where the heading ends. Without one of these, the heading is the first 300 characters.
_BODY_START_RE = re.compile(
    r"WHEREAS|By\s+the\s+power|NOW,?\s+THEREFORE|hereby\s+ordered|Section\s|§", re.IGNORECASE)
_HEADING_CHARS = 300
# The shortest real order on file has about 300 characters after its heading.
_MIN_BODY_CHARS = 200


class ExistingRecordChanged(RuntimeError):
    """The run would alter an order that is already published."""


def check_text(record: dict) -> str | None:
    """Why this order should wait for a person, or None.

    The heading, before any body text, must carry the number and the signing date the
    City lists. A date in the body ("WHEREAS, on July 18, 2026") is not a signing date.
    """
    if record["text_quality"] == TEXT_QUALITY_REVIEW:
        return "the text reads badly or a page is missing (needs-review)"
    text = record["full_text"]
    start = _BODY_START_RE.search(text)
    end = min(start.start() if start else len(text), _HEADING_CHARS)
    if len(text) - end < _MIN_BODY_CHARS:
        return "there is little or no text after the heading"
    text = text[:end]
    head = _PRINTED_NUMBER_RE.search(text)
    if not head or head[2].lstrip("0") != record["number"].lstrip("0") or bool(head[1]) != record["is_emergency"]:
        return f"the order number read from the scan is {head[0]!r}" if head else \
            "no order number could be read from the scan"
    day = _PRINTED_DATE_RE.search(text, head.end())
    try:
        printed = datetime.strptime(" ".join(day.groups()).title(), "%B %d %Y").date() if day else None
    except ValueError:  # "June 31"
        printed = None
    if str(printed) != record["date_signed"]:
        return f"the date read from the scan is {printed}, the City's list says {record['date_signed']}"
    return None


def _unchanged_part(records: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if k not in GRAPH_FIELDS} for r in records]


def _dump(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def rescan_agencies(registry: Path, scratch: Path) -> None:
    """Refresh corpus/mentions.json. `lineage/` is standalone, so run it as a command."""
    subprocess.run(
        [sys.executable, str(run_supersede.REPO_ROOT / "lineage" / "run_scan.py"),
         "--registry", str(registry), "--out", str(scratch),
         "--mentions-out", str(run_supersede.CORPUS_DIR / "mentions.json")],
        check=True)


def run_daily(
    fetcher: Fetcher,
    today: date,
    report_dir: Path,
    *,
    repo_root: Path = run_supersede.REPO_ROOT,
    registry: Path = run_supersede.DEFAULT_REGISTRY,
    delay: float = config.DEFAULT_DELAY_SECONDS,
    accept: frozenset[str] = frozenset(),
) -> list[dict]:
    """Add every order on the City's list that the corpus lacks; return them."""
    corpus_dir = repo_root / "corpus"
    records = json.loads((corpus_dir / "eo.json").read_text(encoding="utf-8"))
    have = {r["eo_id"] for r in records}
    if not registry.exists():  # needed after the append, so check before it
        raise FileNotFoundError(f"registry not found at {registry}")
    report_dir.mkdir(parents=True, exist_ok=True)

    latest = {mint_eo_id(e.year, e.number, e.is_emergency): e.year
              for e in list_latest(fetcher, today.year)}
    if have.issuperset(latest) and not accept:
        _finish(report_dir, [], [], set(latest), have, today, records)
        return []
    time.sleep(delay)

    # Looking back a month keeps last December in view through January. A missing or
    # accepted order from before that widens the range to its year.
    missing = {i: year for i, year in latest.items() if i not in have}
    asked = [int(m[1]) for m in (re.match(r"(\d{4})-E?EO-", i) for i in accept) if m]
    harvest = run_harvest(
        fetcher,
        min([(today - timedelta(days=31)).year, *missing.values(),
             *(y for y in asked if y >= config.COVERAGE_FLOOR_YEAR)]),
        today.year, must_list=missing,
        download=True, delay=delay, pdf_dir=repo_root / "pdfs",
        out_dir=report_dir, index_dir=report_dir / "index", skip_ids=have, max_new=MAX_NEW,
    )

    added: list[dict] = []
    problems = [f"- `{i}` was to be accepted, but the City's list does not have it."
                for i in sorted(accept - have - harvest.listed_ids)]
    provenance: dict[str, dict] = {}
    clashing = {c[0] for c in harvest.conflicts}
    for row, ledger in zip(harvest.index_rows, harvest.manifest_rows):
        pdf = repo_root / "pdfs" / str(row.year) / f"{row.eo_id}.pdf"
        error = ledger.download_error
        if row.number is None:
            error = "the order number could not be read from the title"
        elif row.eo_id in clashing:
            error = "two different PDFs are listed for this one order"
        elif error is None and textlayer.classify_pdf(pdf).classification == textlayer.CLASS_ERROR:
            error = "the PDF cannot be opened"
        parsed = None
        if error is None:
            record = {**row.as_dict(), "pdf_path": str(pdf.relative_to(repo_root))}
            parsed = parse_record(record, repo_root=repo_root, do_ocr=True, ocr_config=None)
            if parsed.frontmatter["text_quality"] == TEXT_QUALITY_NO_TEXT:
                error = f"no text could be read from the PDF ({parsed.text_source})"
            elif row.eo_id not in accept:
                error = check_text({**row.as_dict(), "full_text": parsed.body,
                                    "text_quality": parsed.frontmatter["text_quality"]})
        if error:
            # Downloaded by this run and not usable. Left in place it would be
            # taken for a good copy tomorrow.
            if ledger.download_status == "downloaded":
                pdf.unlink(missing_ok=True)
            problems.append(f"- `{row.eo_id}` [{row.title}]({ledger.article_url}): {error}")
            continue
        md = corpus_dir / parsed.md_relpath
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text(render_markdown(parsed), encoding="utf-8")
        added.append({**parsed.frontmatter, "full_text": parsed.body,
                      "full_text_raw": parsed.raw_body})
        if parsed.vlm_provenance:
            provenance[row.eo_id] = parsed.vlm_provenance

    if added:
        added.sort(key=lambda r: (r["date_signed"] or "", r["eo_id"]))
        _dump(corpus_dir / "eo.json", records + added)
        if provenance:
            path = corpus_dir / VLM_PROVENANCE_FILENAME
            _dump(path, {**json.loads(path.read_text(encoding="utf-8")), **provenance})
        run_supersede.main(["--registry", str(registry)])
        rescan_agencies(registry, report_dir / "lineage")
        after = json.loads((corpus_dir / "eo.json").read_text(encoding="utf-8"))
        if _unchanged_part(after) != _unchanged_part(records + added):
            raise ExistingRecordChanged("the run would change orders already published")

    _finish(report_dir, added, problems, harvest.listed_ids, have, today, records)
    return added


def _finish(report_dir: Path, added: list[dict], problems: list[str], listed: set[str],
            have: set[str], today: date, records: list[dict]) -> None:
    """Write report.md and alert.md (empty when nobody is needed)."""
    newest = max((r["date_signed"] or "" for r in records + added), default="")
    if newest < (today - timedelta(days=STALE_DAYS)).isoformat():
        problems.append(f"- No new order for {STALE_DAYS} days. The newest we hold is dated "
                        f"{newest}. Check that the City's list still works.")

    (report_dir / "report.md").write_text(
        render_report(added, problems, listed, have), encoding="utf-8")
    (report_dir / "alert.md").write_text("".join(p + "\n" for p in problems), encoding="utf-8")


def render_report(added: list[dict], problems: list[str], listed: set[str], have: set[str]) -> str:
    held = have | {r["eo_id"] for r in added}
    lines = [
        f"The City's list, as far as this run read it, has {len(listed)} orders. The archive holds "
        f"{len(listed & held)} of them, {len(added)} added by this run. "
        f"It now holds {len(held)} orders from 1974 on.",
        "",
    ]
    if added:
        lines += ["| Order | Signed | Pages | Text from | Quality | City PDF |",
                  "|---|---|---:|---|---|---|"]
        lines += [
            f"| `{r['eo_id']}` | {r['date_signed']} | {r['page_count']} | {r['text_source']} "
            f"| {r['text_quality']} | [PDF]({r['source_pdf_url']}) |"
            for r in added
        ]
        rescan = [r["eo_id"] for r in added if r["text_source"] != "born-digital"]
        if rescan:
            lines += ["", f"**{len(rescan)} scans read by software, not checked by a person.** "
                          "`scripts/run_post1974_ocr.py` has not read them yet: "
                          + ", ".join(f"`{i}`" for i in rescan)]
    if problems:
        lines += ["", "**Not added, or needs a person:**", "", *problems]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--report-dir", type=Path, required=True)
    p.add_argument("--registry", type=Path, default=run_supersede.DEFAULT_REGISTRY)
    p.add_argument("--accept", default="",
                   help="Ids a person checked against the PDF: skip the text, number and date checks.")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        run_daily(build_fetcher(), date.today(), args.report_dir, registry=args.registry,
                  accept=frozenset(re.findall(r"[^\s,]+", args.accept)))
    except (FetchError, TooManyNew, ExistingRecordChanged, ValueError) as exc:
        # ValueError: the list was not JSON
        args.report_dir.mkdir(parents=True, exist_ok=True)
        (args.report_dir / "alert.md").write_text(f"- Stopped: {exc}\n", encoding="utf-8")
        print(f"STOPPED, publish nothing: {exc}", file=sys.stderr)
        return 1
    print((args.report_dir / "report.md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
