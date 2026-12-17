"""What a reviewer typed is what gets stored.

Both bugs these cover were silent: the page said it had worked, and the row
was marked as checked by a person while holding the machine's value.
"""

from __future__ import annotations

import asyncio

import pytest

from orpheus import companion, review
from test_companion import reading  # noqa: F401 - fixture
from test_datasette_plugin import plugin
from test_review import extracted  # noqa: F401 - fixture


class _Datasette:
    class urls:
        @staticmethod
        def path(path):
            return path


class _Request:
    actor = {"id": "root"}
    method = "POST"

    def __init__(self, form):
        self.form_data = form

    async def post_vars(self):
        return self.form_data


@pytest.fixture
def submit(monkeypatch):
    calls = []

    async def call(datasette, request, method, path, body=None):
        calls.append((path, body))
        return 200, {}

    monkeypatch.setattr(plugin, "_call", call)

    def run(handler, **form):
        asyncio.run(handler(_Datasette(), _Request(form)))
        return calls[-1]
    return run


FIELDS = {"instance_id": "inst_1", "document_id": "doc_1",
          "was_name": "Ardmore", "was_address": "12 Ushers Quay"}


def test_confirm_with_an_edited_field_is_an_amendment(submit):
    path, body = submit(plugin.review, **FIELDS, action="confirm",
                        change_name="Ardmore", change_address="14 Ushers Quay")
    assert path == "/instances/inst_1/amend"
    assert body["changes"] == {"address": "14 Ushers Quay"}


def test_confirm_with_nothing_touched_is_a_confirmation(submit):
    path, body = submit(plugin.review, **FIELDS, action="confirm",
                        change_name="Ardmore", change_address="12 Ushers Quay")
    assert path == "/instances/inst_1/confirm"
    assert "changes" not in body


def test_a_stored_newline_is_not_mistaken_for_an_edit(submit):
    # A text input strips line breaks from its value before posting it.
    path, _ = submit(plugin.review, instance_id="inst_1", document_id="doc_1",
                     action="confirm", was_address="12 Ushers Quay,\r\nDublin",
                     change_address="12 Ushers Quay,Dublin")
    assert path == "/instances/inst_1/confirm"


def test_a_cleared_field_is_sent_as_a_change(submit):
    path, body = submit(plugin.review, **FIELDS, action="amend",
                        change_name="Ardmore", change_address="")
    assert body["changes"] == {"address": ""}


def test_rejecting_ignores_whatever_was_typed(submit):
    path, body = submit(plugin.review, **FIELDS, action="reject",
                        change_name="something else")
    assert path == "/instances/inst_1/reject"
    assert "changes" not in body


def test_a_field_cleared_while_accepting_is_sent(submit):
    _, body = submit(plugin.read_act, action="accept", document_id="doc_1",
                     suggestion_id="sug_1", prop_raw_text="")
    assert body["properties"] == {"raw_text": ""}


def test_clearing_a_value_stores_null(extracted):  # noqa: F811
    store, _, instance_id = extracted
    table = review.locate_instance(store, instance_id)["table_name"]
    review.amend_instance(store, instance_id, {"address": "somewhere"}, "act_test")
    review.amend_instance(store, instance_id, {"address": ""}, "act_test")
    assert review.read_instance(store, table, instance_id)["address"] is None


def test_clearing_a_value_while_accepting_stores_null(reading):  # noqa: F811
    offers = companion.read_passage(reading, "doc_1", 1,
                                    actor_id="act_a")["suggestions"]
    offer = next(s for s in offers if s["type_id"] == "KeyDate")
    accepted = companion.accept_suggestion(
        reading, offer["suggestion_id"], "act_a", properties={"raw_text": ""})
    table = review.locate_instance(reading, accepted["instance_id"])["table_name"]
    row = review.read_instance(reading, table, accepted["instance_id"])
    assert row["raw_text"] is None


def test_the_network_page_and_the_wiki_agree_on_what_has_no_page(extracted):  # noqa: F811
    from orpheus import entities, graph
    store, _, _ = extracted
    entities.propose_entities(store, actor_id="act_test")
    assert entities.unlinked_mentions(store) == []
    assert graph.coverage(store)["n_unlinked_mentions"] == 0
