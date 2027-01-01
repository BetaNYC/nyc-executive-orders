"""The daily run (scripts/run_daily.py), offline: made-up orders, fake fetcher."""

from __future__ import annotations

import json
from datetime import date

import pytest
import run_daily as rd
import run_supersede
from nyc_executive_orders.build_corpus import FRONTMATTER_FIELDS
from nyc_executive_orders.download import download_pdf
from nyc_executive_orders.fetch import FetchError, RequestsFetcher, WAFBlocked, build_fetcher

TODAY = date(2026, 7, 20)
ORIGIN = "https://www.nyc.gov"


def _item(number: str, day: str = "July 18, 2026") -> dict:
    return {"link": f"/news/eo-{number}.html", "title": f"Executive Order No. {number}",
            "articleDate": day}


def _pdf_url(number: str) -> str:
    return f"{ORIGIN}/content/dam/executive-orders/2026/eo-{number}.pdf"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A one-order corpus: 2026-EO-001, dated July 15."""
    root = tmp_path / "repo"
    (root / "corpus").mkdir(parents=True)
    old = {**dict.fromkeys(FRONTMATTER_FIELDS), "eo_id": "2026-EO-001", "number": "1",
           "year": 2026, "is_emergency": False, "date_signed": "2026-07-15",
           "title": "Executive Order No. 1", "supersedes": [], "superseded_by": [],
           "text_source": "born-digital", "text_quality": "clean", "dropped_marks": [],
           "clean_flags": [], "full_text": "Old order.", "full_text_raw": "Old order."}
    (root / "corpus" / "eo.json").write_text(json.dumps([old]))
    (root / "registry.json").write_text('{"entities": []}')
    for name, path in {"CORPUS_DIR": "corpus", "EO_JSON": "corpus/eo.json",
                       "SUPERSESSION_JSON": "corpus/supersession.json",
                       "REPORT_MD": "supersession_report.md"}.items():
        monkeypatch.setattr(run_supersede, name, root / path)
    monkeypatch.setattr(rd, "rescan_agencies", lambda *a: (root / "scanned").touch())
    return root


@pytest.fixture
def run(repo, fake_fetcher_cls, born_digital_pdf):
    def _run(items, *, today=TODAY, total=None, pdf=None, name="report", fetcher=None):
        page = {"totalResults": len(items) if total is None else total,
                "totalPages": 1, "results": items}
        numbers = [i["link"].split("eo-")[1][:-5] for i in items]
        fetcher = fetcher or fake_fetcher_cls(
            pages={1: json.dumps(page)},
            texts={f"{ORIGIN}/news/eo-{n}.html": f'<a href="{_pdf_url(n)}">PDF</a>' for n in numbers},
            pdf_bytes=pdf or {}, default_pdf=born_digital_pdf.read_bytes())
        out = repo.parent / name
        added = rd.run_daily(fetcher, today, out, repo_root=repo,
                             registry=repo / "registry.json", delay=0)
        return [r["eo_id"] for r in added], out, fetcher
    return _run


def _files(repo):
    return {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}


def test_nothing_new_changes_nothing(repo, run):
    before = _files(repo)
    added, out, fetcher = run([_item("1", "July 15, 2026")])
    assert added == []
    assert _files(repo) == before
    assert len(fetcher.text_calls) == 1  # the list only: no article page
    assert not (out / "alert.md").exists()


def test_one_new_order_then_run_twice(repo, run):
    items = [_item("2"), _item("1", "July 15, 2026")]
    added, out, _ = run(items)
    assert added == ["2026-EO-002"]
    records = json.loads((repo / "corpus/eo.json").read_text())
    assert [r["eo_id"] for r in records] == ["2026-EO-001", "2026-EO-002"]
    assert records[1]["pdf_path"] == "pdfs/2026/2026-EO-002.pdf"
    assert records[1]["text_source"] == "born-digital" and records[1]["full_text"]
    assert (repo / "corpus/2026/2026-EO-002.md").exists()
    assert json.loads((repo / "corpus/supersession.json").read_text())["corpus_records"] == 2
    assert (repo / "scanned").exists()  # the agency scan follows every text change
    assert "lists 2 orders" in (out / "report.md").read_text()

    before = _files(repo)
    added, _, fetcher = run(items, name="second")
    assert added == []
    assert _files(repo) == before
    assert fetcher.bytes_calls == []


@pytest.mark.parametrize("read_ok, source", [(True, "ocr"), (False, "ocr-layer")])
def test_a_scan_is_read_here_and_listed(repo, run, monkeypatch, ocr_layer_pdf, read_ok, source):
    """Our own read replaces the City's OCR; if it fails, the City's text stands."""
    from nyc_executive_orders import build_corpus
    from nyc_executive_orders.extract import ExtractResult

    answer = ExtractResult("Our read.", 1, 9, "ocr") if read_ok else ExtractResult("", 0, 0, "ocr-failed")
    monkeypatch.setattr(build_corpus, "ocr_and_extract", lambda *a, **k: answer)
    added, out, _ = run([_item("2")], pdf={_pdf_url("2"): ocr_layer_pdf.read_bytes()})
    assert added == ["2026-EO-002"]
    record = json.loads((repo / "corpus/eo.json").read_text())[1]
    assert record["text_source"] == source and len(record["full_text"]) > 5
    assert "1 scans" in (out / "report.md").read_text()


def test_partial_list_stops_with_corpus_untouched(repo, run):
    before = _files(repo)
    with pytest.raises(FetchError, match="partial list"):
        run([_item("2")], total=5)
    assert _files(repo) == before


@pytest.mark.parametrize("method", ["get_text", "get_bytes"])
def test_refused_stops_at_once(repo, run, fake_fetcher_cls, method):
    """A 403 on an article page or a PDF ends the run: no further request."""
    items = [_item("2"), _item("3")]
    calls = []

    class Refused(fake_fetcher_cls):
        def get_text(self, url):
            if "articlesearch" in url:
                return json.dumps({"totalResults": 2, "totalPages": 1, "results": items})
            return self._answer("get_text", url)

        def get_bytes(self, url):
            return self._answer("get_bytes", url)

        def _answer(self, kind, url):
            calls.append(kind)
            if kind == method:
                raise WAFBlocked("HTTP 403")
            return f'<a href="{_pdf_url("2")}">PDF</a>'

    before = (repo / "corpus/eo.json").read_bytes()
    with pytest.raises(WAFBlocked):
        run(items, fetcher=Refused())
    assert calls.count(method) == 1 and calls[-1] == method
    assert (repo / "corpus/eo.json").read_bytes() == before


@pytest.mark.parametrize("body", [b"<html>error page</html>", b"%PDF-1.4 cut off"])
def test_bad_pdf_is_reported_and_the_rest_go_through(repo, run, body):
    added, out, _ = run([_item("2"), _item("3")], pdf={_pdf_url("2"): body})
    assert added == ["2026-EO-003"]
    assert "2026-EO-002" in (out / "alert.md").read_text()
    assert not (repo / "pdfs/2026/2026-EO-002.pdf").exists()  # so tomorrow tries again


def test_unreadable_number_is_reported(run):
    item = {**_item("2"), "title": "Executive Order on Housing"}
    added, out, _ = run([item])
    assert added == []
    assert "number could not be read" in (out / "alert.md").read_text()


def test_fourteen_quiet_days_raise_an_alert(run):
    items = [_item("1", "July 15, 2026")]
    _, out, _ = run(items, today=date(2026, 7, 29), name="day14")
    assert not (out / "alert.md").exists()
    _, out, _ = run(items, today=date(2026, 7, 30), name="day15")
    assert "No new order for 14 days" in (out / "alert.md").read_text()


@pytest.mark.parametrize("status", [403, 429])
def test_default_client_is_plain_and_has_no_second_way_in(monkeypatch, status):
    fetcher = build_fetcher()
    assert isinstance(fetcher, RequestsFetcher)
    headers = fetcher._session.headers
    assert headers["User-Agent"] == "BetaNYC-civic-data/1.0" and "From" not in headers

    class Response:
        status_code = status

    monkeypatch.setattr(fetcher._session, "get", lambda *a, **k: Response())
    with pytest.raises(WAFBlocked):
        fetcher.get_text(ORIGIN)


def test_refused_download_is_not_swallowed(tmp_path, fake_fetcher_cls):
    with pytest.raises(WAFBlocked):
        download_pdf(fake_fetcher_cls(raise_on_bytes=WAFBlocked("403")), "x", 2026, "u",
                     pdf_dir=tmp_path)



def test_an_order_with_no_readable_text_waits_for_the_next_run(repo, run, monkeypatch, scanned_pdf):
    from nyc_executive_orders import build_corpus
    from nyc_executive_orders.extract import ExtractResult

    answers = [ExtractResult("", 0, 0, "ocr-failed"), ExtractResult("Read.", 1, 5, "ocr")]
    monkeypatch.setattr(build_corpus, "ocr_and_extract", lambda *a, **k: answers.pop(0))
    before = _files(repo)
    pdf = {_pdf_url("2"): scanned_pdf.read_bytes()}
    added, out, _ = run([_item("2")], pdf=pdf)
    assert added == [] and _files(repo) == before
    assert "no text could be read" in (out / "alert.md").read_text()

    added, _, _ = run([_item("2")], pdf=pdf, name="next")
    assert added == ["2026-EO-002"]
