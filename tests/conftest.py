"""Shared fixtures.

Every test runs against a real SQLite store with the real schema. Only the
model and the population engine are ever doubled, because those are the two
things that need a network and a GPU; WAL, transactions, the permission rules
and the concept SQL are all exercised as they actually run.
"""

from __future__ import annotations

import pytest

from orpheus.store import connect


@pytest.fixture(autouse=True)
def _no_real_ocr_model(monkeypatch, tmp_path_factory):
    """A machine that has Pleias-OCR downloaded must not change what a test sees.

    Tests that want an OCR engine install one with `set_ocr_provider`; the rest
    expect an image-only page to be recorded as needing OCR.
    """
    monkeypatch.setenv("ORPHEUS_PLEIAS_DIR", str(tmp_path_factory.getbasetemp() / "no-pleias"))


@pytest.fixture
def store(tmp_path):
    s = connect(tmp_path / "orpheus.sqlite")
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "orpheus.sqlite"


def use_local_model(store, base_url: str) -> None:
    """Stand in for datasette-llm: the local model is an HTTP stub at `base_url`."""
    from orpheus import engines, localmodel

    class Stub:
        def model_id(self):
            return "stub"

        def ask(self, system, text):
            return engines._post_chat(base_url, None, {
                "model": "stub",
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": text}],
                "temperature": 0}, "local")

    localmodel.install(store.path, Stub())
