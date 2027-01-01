"""The committed derived files must describe the committed text.

`run_parse.py` blanks the supersession fields and can move text. In December 2026
it ran without the two steps after it, and the corpus was published with an empty
graph and 3,048 agency positions pointing at the wrong letters.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

CORPUS = Path(__file__).resolve().parents[1] / "corpus"


def _load(name):
    return json.loads((CORPUS / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def orders():
    return _load("eo.json")


def _spans(node, eo_id=None):
    """Every (eo_id, start, end, text) in mentions.json, roles inside events included."""
    if isinstance(node, dict):
        eo_id = node.get("eo_id", eo_id)
        if "start" in node:
            yield eo_id, node["start"], node["end"], node["text"]
        node = node.values()
    if not isinstance(node, str) and hasattr(node, "__iter__"):
        for child in node:
            if isinstance(child, (dict, list)):
                yield from _spans(child, eo_id)


def test_every_stored_agency_position_matches_the_text(orders):
    text = {r["eo_id"]: r["full_text"] for r in orders + _load("eo_pre1974.json")}
    mentions = _load("mentions.json")
    assert mentions["corpus_records"] == len(text), "re-run lineage/run_scan.py"
    spans = list(_spans(mentions))
    assert len(spans) > 20_000
    wrong = [s for s in spans if text[s[0]][s[1]:s[2]] != s[3]]
    assert not wrong, f"{len(wrong)} stale positions, re-run lineage/run_scan.py: {wrong[:3]}"


def test_supersession_fields_match_the_edge_list(orders):
    graph = _load("supersession.json")
    assert graph["corpus_records"] == len(orders), "re-run scripts/run_supersede.py"
    edges = {(e["actor"], e["target"]) for e in graph["edges"]}
    assert {(r["eo_id"], t) for r in orders for t in r["supersedes"]} == edges
    assert {(a, r["eo_id"]) for r in orders for a in r["superseded_by"]} == edges
    assert any(r["in_effect"] is False for r in orders)
