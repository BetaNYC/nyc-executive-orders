#!/usr/bin/env python3
"""Add newly posted mayoral orders to the corpus. Run once a day (issue #23).

Reads the City's list, downloads the PDF of every order the corpus does not hold,
reads its text, appends it, and rebuilds the supersession graph and the agency
scan. It reuses the harvest, parse, supersede and lineage stages as they are; the only new idea is APPENDING.
A full `run_parse.py` needs every source PDF on disk (1.1 GB of git-LFS). This
parses the new PDFs only, so a daily checkout downloads no LFS objects.

Commits and pushes nothing: .github/workflows/daily.yml does that, after the tests.

Writes to --report-dir:
  report.md   what was added, and the counts (the pull request body)
  alert.md    only when a person is needed: an order that could not be added, or
              no new order on the City's list for 14 days

Exit codes: 0 finished (look for alert.md), 1 stopped early with the corpus
untouched: refused, partial list, or a failed request for the list.

    uv run --extra ocr python scripts/run_daily.py --report-dir /tmp/eo-daily
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from datetime import date, timedelta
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
from nyc_executive_orders.fetch import Fetcher, FetchError, build_fetcher  # noqa: E402
from nyc_executive_orders.harvest import run_harvest  # noqa: E402

STALE_DAYS = 14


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
) -> list[dict]:
    """Add every order on the City's list that the corpus lacks; return them."""
    corpus_dir = repo_root / "corpus"
    records = json.loads((corpus_dir / "eo.json").read_text(encoding="utf-8"))
    have = {r["eo_id"] for r in records}
    if not registry.exists():  # needed after the append, so check before it
        raise FileNotFoundError(f"registry not found at {registry}")
    report_dir.mkdir(parents=True, exist_ok=True)

    # Looking back a month keeps last December in view through January.
    harvest = run_harvest(
        fetcher, (today - timedelta(days=31)).year, today.year,
        download=True, delay=delay, pdf_dir=repo_root / "pdfs",
        out_dir=report_dir, index_dir=report_dir / "index", skip_ids=have,
    )

    added: list[dict] = []
    problems: list[str] = []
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

    newest = max((r["date_signed"] or "" for r in records + added), default="")
    if newest < (today - timedelta(days=STALE_DAYS)).isoformat():
        problems.append(f"- No new order for {STALE_DAYS} days. The newest we hold is dated "
                        f"{newest}. Check that the City's list still works.")

    (report_dir / "report.md").write_text(
        render_report(added, problems, harvest.listed_ids, have), encoding="utf-8")
    if problems:
        (report_dir / "alert.md").write_text("\n".join(problems) + "\n", encoding="utf-8")
    return added


def render_report(added: list[dict], problems: list[str], listed: set[str], have: set[str]) -> str:
    held = have | {r["eo_id"] for r in added}
    lines = [
        f"The City lists {len(listed)} orders for the years checked. The archive holds "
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
            lines += ["", f"**Read the text against the PDF: {len(rescan)} scans** "
                          "(`scripts/run_post1974_ocr.py` has not read them yet): "
                          + ", ".join(f"`{i}`" for i in rescan)]
    if problems:
        lines += ["", "**Not added, or needs a person:**", "", *problems]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--report-dir", type=Path, required=True)
    p.add_argument("--registry", type=Path, default=run_supersede.DEFAULT_REGISTRY)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        run_daily(build_fetcher(), date.today(), args.report_dir, registry=args.registry)
    except (FetchError, ValueError) as exc:  # ValueError: the list was not JSON
        print(f"STOPPED, corpus untouched: {exc}", file=sys.stderr)
        return 1
    print((args.report_dir / "report.md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
