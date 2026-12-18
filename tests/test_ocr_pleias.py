"""Scanned pages: the text built from OCR geometry, and showing it on the scan.

The model itself is not run here (it is a 110 MB download); `layout_text` is fed
documents shaped like the ones it returns. What has to hold: every stored line
maps back to the same text at its recorded offsets, a table row stays one line,
a quotation finds only the lines it overlaps, and the page image is only ever
served from where Orpheus puts it, and only to somebody allowed the document.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orpheus import ingest as ingest_mod
from orpheus import ocr_pleias, textract
from orpheus.api import FileBody, handle
from orpheus.auth import create_actor, get_actor
from orpheus.ingest import ingest
from orpheus.utils import NotFound, OrpheusError


def _doc():
    return {
        "page": {"width": 1000, "height": 1000},
        "elements": [
            {"id": "e0", "type": "header", "bbox": [10, 10, 500, 30], "text": "HEADER",
             "lines": [{"bbox": [10, 10, 500, 30], "text": "HEADER"}]},
            {"id": "r0", "type": "image", "bbox": [0, 0, 100, 100], "text": ""},
            {"id": "e1", "type": "paragraph", "bbox": [10, 50, 600, 120], "text": "x",
             "lines": [{"bbox": [10, 50, 600, 70], "text": "First line of the body"},
                       {"bbox": [10, 75, 600, 95], "text": "second line of the body"}]},
            {"id": "e2", "type": "table", "bbox": [10, 200, 800, 300], "text": "<table>",
             "cells": [
                 {"row": 0, "col": 0, "bbox": [10, 200, 100, 220], "text": "Name"},
                 {"row": 0, "col": 1, "bbox": [100, 200, 300, 220], "text": "Value"},
                 {"row": 1, "col": 1, "bbox": [100, 230, 300, 250], "text": "42"},
                 {"row": 1, "col": 0, "bbox": [10, 230, 100, 250], "text": "Answer"},
                 {"row": 2, "col": 0, "bbox": [10, 260, 100, 280], "text": ""},
                 {"row": 2, "col": 1, "bbox": [100, 260, 300, 280], "text": " "}]},
            {"id": "e3", "type": "page_number", "bbox": [900, 970, 990, 990], "text": "EFTA00000001"},
        ],
    }


# -- text and geometry -------------------------------------------------------

def test_every_line_maps_back_to_its_own_text():
    built = ocr_pleias.layout_text(_doc())
    text, lines = built["text"], built["layout"]["lines"]
    assert [text[l["s"]:l["e"]] for l in lines] == [
        "HEADER", "First line of the body", "second line of the body",
        "Name | Value", "Answer | 42", "EFTA00000001"]


def test_elements_are_paragraphs_and_lines_within_them_are_not():
    text = ocr_pleias.layout_text(_doc())["text"]
    assert "HEADER\n\nFirst line of the body\nsecond line of the body\n\nName | Value" in text


def test_a_table_row_is_one_line_with_the_rows_box_and_empty_rows_are_dropped():
    built = ocr_pleias.layout_text(_doc())
    rows = [l for l in built["layout"]["lines"]
            if built["text"][l["s"]:l["e"]] in ("Name | Value", "Answer | 42")]
    assert [r["b"] for r in rows] == [[10, 200, 300, 220], [10, 230, 300, 250]]
    assert "|  " not in built["text"] and "\n |" not in built["text"]


def test_cells_are_ordered_by_column_whatever_order_they_arrive_in():
    assert "Answer | 42" in ocr_pleias.layout_text(_doc())["text"]


def test_pictures_have_no_text_and_furniture_is_kept():
    text = ocr_pleias.layout_text(_doc())["text"]
    assert "EFTA00000001" in text and "HEADER" in text


def test_an_element_without_lines_falls_back_to_its_text_and_box():
    built = ocr_pleias.layout_text({"elements": [
        {"type": "paragraph", "bbox": [1, 2, 3, 4], "text": "one\ntwo"}]})
    assert built["text"] == "one\ntwo"
    assert [l["b"] for l in built["layout"]["lines"]] == [[1, 2, 3, 4]] * 2


@pytest.mark.parametrize("doc", [{}, {"elements": []}, {"elements": [{"type": "image"}]},
                                 {"elements": [{"type": "paragraph", "text": "  "}]}])
def test_a_blank_page_is_an_empty_text_not_an_error(doc):
    built = ocr_pleias.layout_text(doc)
    assert built["text"] == "" and built["layout"]["lines"] == []


def test_malformed_boxes_are_ignored_not_fatal():
    built = ocr_pleias.layout_text({"elements": [
        {"type": "paragraph", "lines": [{"bbox": "bad", "text": "kept"},
                                        {"bbox": [1, 2], "text": "also kept"}]}]})
    assert built["text"] == "kept\nalso kept"
    assert all("b" not in l for l in built["layout"]["lines"])


def test_the_layout_is_json_serialisable():
    json.dumps(ocr_pleias.layout_text(_doc())["layout"])


def test_boxes_are_the_lines_a_span_overlaps():
    built = ocr_pleias.layout_text(_doc())
    text = built["text"]
    start = text.index("body\nsecond")
    got = ocr_pleias.boxes_for(built["layout"], start, start + len("body\nsecond"))
    assert got == [[10, 50, 600, 70], [10, 75, 600, 95]]
    assert ocr_pleias.boxes_for(built["layout"], 0, 0) == []
    assert ocr_pleias.boxes_for(None, 0, 5) == []
    assert ocr_pleias.boxes_for("not json", 0, 5) == []
    assert ocr_pleias.boxes_for(json.dumps(built["layout"]), 0, 3) == [[10, 10, 500, 30]]


# -- choosing the engine ------------------------------------------------------

def test_pleias_is_preferred_when_ready_and_tesseract_can_be_forced(monkeypatch):
    monkeypatch.setattr(ocr_pleias, "ready", lambda: True)
    monkeypatch.delenv("ORPHEUS_OCR_ENGINE", raising=False)
    assert textract._prefer_pleias() is True
    assert textract.capabilities()["ocr_backend"] == "pleias-ocr"
    monkeypatch.setenv("ORPHEUS_OCR_ENGINE", "tesseract")
    assert textract._prefer_pleias() is False


def test_it_is_not_chosen_when_it_cannot_run(monkeypatch):
    monkeypatch.setattr(ocr_pleias, "ready", lambda: False)
    monkeypatch.delenv("ORPHEUS_OCR_ENGINE", raising=False)
    assert textract._prefer_pleias() is False


def test_reading_without_the_model_says_what_to_do(monkeypatch, tmp_path):
    monkeypatch.setenv("ORPHEUS_PLEIAS_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(ocr_pleias, "_engine", None)
    with pytest.raises(OrpheusError, match="orpheus ocr setup"):
        ocr_pleias.read_page("x.png")
    assert ocr_pleias.status()["model_installed"] is False


# -- ingest keeps the geometry -----------------------------------------------

@pytest.fixture
def scanned(tmp_path):
    """An image-only file, which has no text to read and so goes to OCR."""
    path = tmp_path / "scan.png"
    path.write_bytes(bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000d49444154789c6360f8cfc00000030001010018dd8db00000000049454e44ae426082"))
    return path


@pytest.fixture
def provider(monkeypatch):
    # No engine unless a test installs one, whatever this machine has.
    monkeypatch.setattr(textract, "_have_module", lambda name: False)
    monkeypatch.setattr(textract, "_have", lambda name: False)
    previous = textract.set_ocr_provider(None)
    yield textract.set_ocr_provider
    textract.set_ocr_provider(previous)


def _ingest(store, path, tmp_path, as_actor="act_a"):
    if not store.one("SELECT 1 FROM actors WHERE actor_id = ?", (as_actor,)):
        create_actor(store, "A", actor_id=as_actor, is_admin=True)
    return ingest(store, path, actor_id=as_actor, storage_root=tmp_path / "storage")


def test_a_provider_that_returns_geometry_has_it_stored(store, tmp_path, scanned, provider):
    provider(lambda image: ocr_pleias.layout_text(_doc()))
    made = _ingest(store, scanned, tmp_path)
    row = store.one("SELECT text, text_source, layout_json, image_path FROM document_pages "
                    "WHERE document_id = ?", (made["document_id"],))
    assert row["text_source"] == "ocr" and "First line of the body" in row["text"]
    assert json.loads(row["layout_json"])["engine"] == "pleias-ocr"
    assert row["image_path"]


def test_a_provider_that_returns_a_string_still_works_and_has_no_layout(store, tmp_path, scanned, provider):
    provider(lambda image: "just some text from an older provider, long enough to count")
    made = _ingest(store, scanned, tmp_path)
    row = store.one("SELECT text, text_source, layout_json FROM document_pages "
                    "WHERE document_id = ?", (made["document_id"],))
    assert row["text_source"] == "ocr" and row["layout_json"] is None


def test_a_provider_that_fails_leaves_the_page_marked_unread(store, tmp_path, scanned, provider):
    def boom(image):
        raise RuntimeError("model fell over")
    provider(boom)
    made = _ingest(store, scanned, tmp_path)
    assert made["needs_ocr"] == [1]


# -- reading pages stored without text ----------------------------------------

def test_pages_stored_before_an_engine_existed_can_be_read_later(store, tmp_path, scanned, provider):
    made = _ingest(store, scanned, tmp_path)                      # no provider: needs_ocr
    assert made["needs_ocr"] == [1]
    with pytest.raises(OrpheusError, match="No OCR engine"):
        ingest_mod.read_pending_pages(store, made["document_id"])
    provider(lambda image: ocr_pleias.layout_text(_doc()))
    got = ingest_mod.read_pending_pages(store, made["document_id"], actor_id="act_a")
    assert got["read"] == [1] and got["still_unread"] == []
    row = store.one("SELECT text_source, layout_json FROM document_pages WHERE document_id = ?",
                    (made["document_id"],))
    assert row["text_source"] == "ocr" and row["layout_json"]
    assert store.scalar("SELECT text_source FROM documents WHERE document_id = ?",
                        (made["document_id"],)) == "ocr"
    assert store.scalar("SELECT COUNT(*) FROM edit_history WHERE action = 'ocr'") == 1
    assert ingest_mod.read_pending_pages(store, made["document_id"])["read"] == []   # nothing left


# -- the scan and the boxes ----------------------------------------------------

@pytest.fixture
def read(store, tmp_path, scanned, provider):
    provider(lambda image: ocr_pleias.layout_text(_doc()))
    return store, _ingest(store, scanned, tmp_path)["document_id"]


def test_the_scan_is_the_image_the_page_was_read_from(read):
    store, document_id = read
    located = ingest_mod.page_scan(store, document_id, 1)
    assert located["media_type"] == "image/png" and located["path"].is_file()


def test_a_quotation_is_found_on_the_scan(read):
    store, document_id = read
    got = ingest_mod.page_boxes(store, document_id, 1, "second line of the body")
    assert got["found"] and got["boxes"] == [[10, 75, 600, 95]]
    assert got["width"] == 1000


def test_a_quotation_spanning_two_lines_gets_both_boxes(read):
    store, document_id = read
    got = ingest_mod.page_boxes(store, document_id, 1, "body\nsecond line")
    assert len(got["boxes"]) == 2


def test_a_quotation_that_is_not_there_is_said_not_guessed(read):
    store, document_id = read
    got = ingest_mod.page_boxes(store, document_id, 1, "words the page never held")
    assert got["found"] is False and got["boxes"] == [] and got["has_layout"] is True
    assert ingest_mod.page_boxes(store, document_id, 1)["boxes"] == []


def test_a_page_with_no_geometry_still_has_a_scan(store, tmp_path, scanned, provider):
    provider(lambda image: "an older provider's text for this page, long enough to count")
    document_id = _ingest(store, scanned, tmp_path)["document_id"]
    got = ingest_mod.page_boxes(store, document_id, 1, "older provider")
    assert got["has_layout"] is False and got["boxes"] == []


def test_a_page_read_from_a_text_layer_has_no_scan(store, tmp_path):
    path = tmp_path / "t.txt"
    path.write_text("plain text, long enough to be treated as text and not sent to OCR at all")
    document_id = _ingest(store, path, tmp_path)["document_id"]
    with pytest.raises(NotFound, match="no scan"):
        ingest_mod.page_scan(store, document_id, 1)
    with pytest.raises(NotFound, match="no page 7"):
        ingest_mod.page_scan(store, document_id, 7)


def test_an_image_path_outside_where_orpheus_puts_them_is_refused(read, tmp_path):
    store, document_id = read
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"not for you")
    store.execute("UPDATE document_pages SET image_path = ? WHERE document_id = ?",
                  (str(secret), document_id))
    with pytest.raises(ingest_mod.OriginalUnavailable, match="no page image belongs"):
        ingest_mod.page_scan(store, document_id, 1)
    store.execute("UPDATE document_pages SET image_path = '/etc/passwd' WHERE document_id = ?",
                  (document_id,))
    with pytest.raises(ingest_mod.OriginalUnavailable):
        ingest_mod.page_scan(store, document_id, 1)


def test_a_deleted_image_is_reported_missing(read):
    store, document_id = read
    ingest_mod.page_scan(store, document_id, 1)["path"].unlink()
    with pytest.raises(ingest_mod.OriginalUnavailable, match="nothing there"):
        ingest_mod.page_scan(store, document_id, 1)


def test_redaction_destroys_the_scan_and_the_geometry(read):
    from orpheus import redact
    store, document_id = read
    path = ingest_mod.page_scan(store, document_id, 1)["path"]
    redact.redact_document(store, document_id, actor_id="act_a", note="test")
    assert not path.exists()
    assert store.scalar("SELECT COUNT(*) FROM document_pages WHERE document_id = ?",
                        (document_id,)) == 0
    with pytest.raises(ingest_mod.OriginalUnavailable, match="redacted"):
        ingest_mod.page_scan(store, document_id, 1)


# -- who may see it ------------------------------------------------------------

def test_the_scan_follows_the_documents_visibility(read):
    store, document_id = read
    stranger = get_actor(store, create_actor(store, "Nobody", actor_id="act_nobody"))
    admin = get_actor(store, "act_a")
    for route in ("scan", "boxes"):
        status, _ = handle(store, "GET", f"/documents/{document_id}/pages/1/{route}",
                           actor=stranger)
        assert status in (403, 404), route
    status, payload = handle(store, "GET", f"/documents/{document_id}/pages/1/scan", actor=admin)
    assert status == 200 and isinstance(payload, FileBody)
    status, payload = handle(store, "GET", f"/documents/{document_id}/pages/1/boxes",
                             body={"excerpt": "HEADER"}, actor=admin)
    assert status == 200 and payload["found"]
