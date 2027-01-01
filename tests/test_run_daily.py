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


BODY = ["By the power vested in me as Mayor of the City of New York, it is hereby ordered:"] * 4


def _pdf(number: str, day: str = "July 18, 2026", heading: str = "EXECUTIVE ORDER No.",
         body: list[str] = BODY) -> bytes:
    import fitz

    doc = fitz.open()
    doc.new_page().insert_text((72, 72), f"{heading} {number}\n{day}\n" + "\n".join(body))
    return doc.tobytes()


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
def run(repo, fake_fetcher_cls):
    def _run(items, *, today=TODAY, total=None, pdf=None, name="report", fetcher=None, accept=()):
        page = {"pageSize": 10, "totalResults": len(items) if total is None else total,
                "totalPages": 1, "results": items}
        numbers = [i["link"].split("eo-")[1][:-5] for i in items]
        fetcher = fetcher or fake_fetcher_cls(
            pages={1: json.dumps(page)},
            texts={f"{ORIGIN}/news/eo-{n}.html": f'<a href="{_pdf_url(n)}">PDF</a>' for n in numbers},
            pdf_bytes={**{_pdf_url(n): _pdf(n) for n in numbers}, **(pdf or {})})
        out = repo.parent / name
        added = rd.run_daily(fetcher, today, out, repo_root=repo,
                             registry=repo / "registry.json", delay=0,
                             accept=frozenset(accept))
        return [r["eo_id"] for r in added], out, fetcher
    return _run


def _text(number: str, day: str = "July 18, 2026") -> str:
    return f"EXECUTIVE ORDER No. {number}\n\n{day}\n\n" + "\n".join(BODY)


def _files(repo):
    return {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}


def test_nothing_new_changes_nothing(repo, run):
    before = _files(repo)
    added, out, fetcher = run([_item("1", "July 15, 2026")])
    assert added == []
    assert _files(repo) == before
    assert len(fetcher.text_calls) == 1  # one list request, no article page
    assert (out / "alert.md").read_text() == ""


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
    assert "has 2 orders" in (out / "report.md").read_text()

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
    added, out, _ = run([_item("2")], pdf={_pdf_url("2"): ocr_layer_pdf.read_bytes()},
                        accept=["2026-EO-002"])
    assert added == ["2026-EO-002"]
    record = json.loads((repo / "corpus/eo.json").read_text())[1]
    assert record["text_source"] == source and len(record["full_text"]) > 5
    assert "1 scans read by software" in (out / "report.md").read_text()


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
                return json.dumps({"pageSize": 10, "totalResults": 2, "totalPages": 1, "results": items})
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
    assert (out / "alert.md").read_text() == ""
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

    answers = [ExtractResult("", 0, 0, "ocr-failed"), ExtractResult(_text("2"), 1, 400, "ocr")]
    monkeypatch.setattr(build_corpus, "ocr_and_extract", lambda *a, **k: answers.pop(0))
    before = _files(repo)
    pdf = {_pdf_url("2"): scanned_pdf.read_bytes()}
    added, out, _ = run([_item("2")], pdf=pdf)
    assert added == [] and _files(repo) == before
    assert "no text could be read" in (out / "alert.md").read_text()

    added, _, _ = run([_item("2")], pdf=pdf, name="next")
    assert added == ["2026-EO-002"]


@pytest.mark.parametrize("pdf, why", [
    (_pdf("3"), "number read from the scan is 'EXECUTIVE ORDER No. 3'"),
    (_pdf("2", heading="EMERGENCY EXECUTIVE ORDER No."), "number read from the scan"),
    (_pdf("2", heading="NOTICE"), "no order number could be read"),
    (_pdf("2", day="July 17, 2026"), "scan is 2026-07-17, the City's list says 2026-07-18"),
    (_pdf("2", day="July |, 2026"), "scan is None"),
])
def test_an_order_that_fails_a_check_is_left_out_and_the_rest_go_in(repo, run, pdf, why):
    items = [_item("2"), _item("4")]
    added, out, _ = run(items, pdf={_pdf_url("2"): pdf})
    assert added == ["2026-EO-004"]
    assert why in (out / "alert.md").read_text()
    assert not (repo / "pdfs/2026/2026-EO-002.pdf").exists()
    assert not (repo / "corpus/2026/2026-EO-002.md").exists()

    # Tried again next run, and a person who checked the PDF can let it in.
    added, _, fetcher = run(items, pdf={_pdf_url("2"): pdf}, name="again")
    assert added == [] and fetcher.bytes_calls == [_pdf_url("2")]
    added, _, _ = run(items, pdf={_pdf_url("2"): pdf}, name="ok", accept=["2026-EO-002"])
    assert added == ["2026-EO-002"]


def test_far_too_many_new_orders_stops_before_any_download(repo, run, fake_fetcher_cls):
    before = _files(repo)
    items = [_item(str(n)) for n in range(2, 2 + rd.MAX_NEW + 1)]
    with pytest.raises(rd.TooManyNew, match="26 new orders"):
        run(items)
    assert _files(repo) == before


def test_a_changed_existing_record_stops_the_run(repo, run, monkeypatch):
    def meddle(*_):
        records = json.loads((repo / "corpus/eo.json").read_text())
        records[0]["title"] = "Something else"
        (repo / "corpus/eo.json").write_text(json.dumps(records))

    monkeypatch.setattr(rd, "rescan_agencies", meddle)
    with pytest.raises(rd.ExistingRecordChanged):
        run([_item("2")])


def test_a_stop_exits_1_and_says_why(tmp_path, monkeypatch):
    def stop(*_, **__):
        raise WAFBlocked("HTTP 403")

    monkeypatch.setattr(rd, "run_daily", stop)
    assert rd.main(["--report-dir", str(tmp_path / "r")]) == 1
    assert "HTTP 403" in (tmp_path / "r" / "alert.md").read_text()


@pytest.fixture
def our_read(monkeypatch):
    """Set what local OCR returns for a scan."""
    from nyc_executive_orders import build_corpus

    def _set(result):
        monkeypatch.setattr(build_corpus, "ocr_and_extract", lambda *a, **k: result)
    return _set


@pytest.mark.parametrize("text, why", [
    ("EXECUTIVE ORDER No. 2\n\nJuly 18, 2026\n", "little or no text after the heading"),
    ("EXECUTIVE ORDER No. 2\n\nJuly 18, 2026\n\nWHEREAS, " + "xq zvk wjrt qqf " * 40, "needs-review"),
], ids=["no-body", "garbled"])
def test_incomplete_or_garbled_text_is_held(run, our_read, scanned_pdf, text, why):
    from nyc_executive_orders.extract import ExtractResult

    our_read(ExtractResult(text, 1, len(text), "ocr"))
    pdf = {_pdf_url("2"): scanned_pdf.read_bytes()}
    added, out, _ = run([_item("2")], pdf=pdf)
    assert added == [] and why in (out / "alert.md").read_text()
    assert run([_item("2")], pdf=pdf, name="ok", accept=["2026-EO-002"])[0] == ["2026-EO-002"]


def test_a_page_our_read_got_nothing_from_holds_the_order(run, our_read, scanned_pdf):
    from nyc_executive_orders.extract import ExtractResult

    our_read(ExtractResult(_text("2"), 2, 400, "ocr", empty_pages=(2,)))
    added, out, _ = run([_item("2")], pdf={_pdf_url("2"): scanned_pdf.read_bytes()})
    assert added == [] and "needs-review" in (out / "alert.md").read_text()


def test_accept_never_lets_in_an_order_with_no_text(run, our_read, scanned_pdf):
    from nyc_executive_orders.extract import ExtractResult

    our_read(ExtractResult("", 0, 0, "ocr-failed"))
    added, out, _ = run([_item("2")], pdf={_pdf_url("2"): scanned_pdf.read_bytes()},
                        accept=["2026-EO-002"])
    assert added == [] and "no text could be read" in (out / "alert.md").read_text()


PROSE = ["WHEREAS, on", "July 18, 2026", "the City acted; and", *BODY]


@pytest.mark.parametrize("day, body, held", [
    ("July 19 2026", ["WHEREAS, on July 18, 2026 the City acted; and", *BODY], "2026-07-19"),
    ("July |, 2026", PROSE, "None"),          # the date in the body is not the signing date
    ("July 18 2026", BODY, None),             # only the comma is missing
])
def test_the_date_is_read_from_the_heading_only(run, day, body, held):
    added, out, _ = run([_item("2")], pdf={_pdf_url("2"): _pdf("2", day, body=body)})
    assert added == ([] if held else ["2026-EO-002"])
    if held:
        assert f"scan is {held}" in (out / "alert.md").read_text()


def _lists(fake_fetcher_cls, newest: dict, years: dict[int, list]):
    """A fetcher whose newest page and yearly lists can differ."""
    class Lists(fake_fetcher_cls):
        def get_text(self, url):
            self.text_calls.append(url)
            if "articlesearch" not in url:
                number = url.split("eo-")[1][:-5]
                return f'<a href="{_pdf_url(number)}">PDF</a>'
            if "fromDate" not in url:
                return json.dumps(newest)
            items = years.get(int(url.split("fromDate=")[1][:4]), [])
            return json.dumps({"pageSize": 10, "totalResults": len(items), "totalPages": 1,
                               "results": items})

        def get_bytes(self, url):
            self.bytes_calls.append(url)
            number = url.split("eo-")[-1][:-4]
            return _pdf(number, DAYS.get(number, "July 18, 2026"))
    return Lists()


DAYS = {"9": "December 20, 2026"}


def test_a_short_newest_page_stops_even_if_we_hold_all_of_it(run, fake_fetcher_cls):
    items = [_item("1", "July 15, 2026")]
    for newest in ({"pageSize": 10, "totalResults": 1143, "results": items}, {"results": items}):
        with pytest.raises(FetchError, match="partial list"):
            run(items, fetcher=_lists(fake_fetcher_cls, newest, {2026: items}))


def test_a_new_order_missing_from_the_yearly_list_stops_the_run(repo, run, fake_fetcher_cls):
    before = _files(repo)
    newest = {"pageSize": 10, "totalResults": 2, "results": [_item("3"), _item("2")]}
    fetcher = _lists(fake_fetcher_cls, newest, {2026: [_item("2")]})
    with pytest.raises(FetchError, match="2026-EO-003"):
        run([], fetcher=fetcher)
    assert _files(repo) == before and fetcher.bytes_calls == []


@pytest.mark.parametrize("on_newest_page", [True, False])
def test_last_years_order_is_found_after_january(run, fake_fetcher_cls, on_newest_page):
    late = _item("9", "December 20, 2026")
    items = [late] if on_newest_page else [_item("1", "July 15, 2026")]
    newest = {"pageSize": 10, "totalResults": 1, "results": items}
    added, out, _ = run([], today=date(2027, 3, 1), fetcher=_lists(fake_fetcher_cls, newest, {2026: [late]}),
                        accept=[] if on_newest_page else ["2026-EO-009"])
    assert added == ["2026-EO-009"]


@pytest.mark.parametrize("wanted", ["2026-EO-077", "1999-EO-001", "typo"])
def test_an_accepted_id_that_is_not_listed_alerts(run, wanted):
    added, out, fetcher = run([_item("2")], accept=[wanted])
    assert added == ["2026-EO-002"]
    assert f"`{wanted}`" in (out / "alert.md").read_text()
    assert sum("fromDate" in u for u in fetcher.text_calls) == 1  # no hunt through old years


def test_a_leading_zero_in_the_citys_title_is_the_same_number(run):
    """January 2026: the City listed "Executive Order 08"; the page prints "No. 8"."""
    added, _, _ = run([_item("08")], pdf={_pdf_url("08"): _pdf("8")})
    assert added == ["2026-EO-008"]


def test_an_emergency_order_listed_as_08_then_8_goes_in_once(run):
    """Both reviewers of PR #25 got two ids for this one order."""
    def listed(number):
        item = {**_item(number), "title": f"Emergency Executive Order {number}"}
        return run([item], pdf={_pdf_url(number): _pdf("8", heading="EMERGENCY EXECUTIVE ORDER No.")},
                   name=number)[0]

    assert listed("08") == ["2026-EEO-8"]
    assert listed("8") == []
