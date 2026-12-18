"""Wiki health, and the searches that found nothing.

Two properties matter more than the arithmetic. Counts are over what the reader
may see, because a total that included a page they cannot open says it exists;
and the log of failed searches is what people typed, so only an administrator
reads it and it never records who typed it.
"""

from __future__ import annotations

import pytest

import orpheus.bundle as bundle_mod
from orpheus import insights
from orpheus.api import handle
from orpheus.auth import create_actor, create_token
from orpheus.entities import create_entity


@pytest.fixture
def world(store):
    people = {
        "admin": create_actor(store, "Admin", actor_id="act_admin", is_admin=True),
        "ada": create_actor(store, "Ada", actor_id="act_ada"),
        "cy": create_actor(store, "Cy", actor_id="act_cy"),
    }
    tokens = {n: create_token(store, a)["token"] for n, a in people.items()}
    bundle_mod.register(store, bundle_mod.load(), actor_id=people["admin"])
    bundle_mod.apply_schema(store, bundle_mod.load())

    def call(who, method, path, body=None):
        return handle(store, method, path, body or {}, token=tokens[who])

    pages = {
        "acme": create_entity(store, "Company", "Acme Ltd", actor_id="act_admin",
                              status="confirmed"),
        "beta": create_entity(store, "Company", "Beta Ltd", actor_id="act_admin",
                              status="unconfirmed"),
        "ann": create_entity(store, "Person", "Ann Smith", actor_id="act_admin",
                             status="unconfirmed"),
    }
    store.conn.commit()
    return store, call, pages


def test_pages_are_counted_by_what_has_been_decided(world):
    _, call, _ = world
    status, h = call("admin", "GET", "/insights")
    assert status == 200
    assert (h["pages"]["n_pages"], h["pages"]["confirmed"], h["pages"]["awaiting"]) == (3, 1, 2)
    assert h["pages"]["reviewed_share"] == pytest.approx(0.333, abs=0.001)
    assert h["pages"]["oldest_waiting_days"] == 0


def test_a_rejected_page_is_not_waiting(world):
    store, call, pages = world
    store.execute("UPDATE entities SET status = 'rejected' WHERE entity_id = ?",
                  (pages["beta"],))
    h = call("admin", "GET", "/insights")[1]
    assert h["pages"]["n_pages"] == 2 and h["pages"]["awaiting"] == 1


def test_an_empty_store_has_no_rates_rather_than_a_zero_percent(store):
    from orpheus.visibility import Reader
    h = insights.health(store, Reader(store, {"actor_id": "x", "is_admin": True}), set())
    assert h["pages"]["n_pages"] == 0 and h["pages"]["reviewed_share"] is None
    assert h["pages"]["oldest_waiting_days"] is None


def test_each_domain_reports_its_own_backlog_and_curators(world):
    store, call, pages = world
    d = call("admin", "POST", "/domains", {"name": "Finance"})[1]["domain_id"]
    call("admin", "POST", f"/domains/{d}/types", {"type_id": "Company"})
    call("admin", "POST", f"/domains/{d}/curators", {"actor_id": "act_ada"})
    h = call("admin", "GET", "/insights")[1]
    finance = next(r for r in h["domains"] if r["name"] == "Finance")
    assert (finance["n_pages"], finance["confirmed"], finance["awaiting"]) == (2, 1, 1)
    assert finance["curators"] == ["Ada"] and finance["stewarded"]
    assert h["unassigned"]["n_pages"] == 1          # Ann, a Person
    assert h["unstewarded"] == []


def test_a_domain_with_pages_and_nobody_to_decide_is_called_out(world):
    store, call, pages = world
    d = call("admin", "POST", "/domains", {"name": "Finance"})[1]["domain_id"]
    call("admin", "POST", f"/domains/{d}/types", {"type_id": "Company"})
    assert call("admin", "GET", "/insights")[1]["unstewarded"] == ["Finance"]


def test_counts_leave_out_pages_the_reader_cannot_see(world):
    store, call, pages = world
    store.execute(
        "INSERT INTO documents (document_id, filename, file_hash, byte_size, n_pages,"
        " date_added, created_by, visibility, review_status) VALUES "
        "('doc_p','p.pdf','hp',1,1,datetime('now'),'act_admin','private','unreviewed')")
    store.execute(
        "INSERT INTO instances_Company (instance_id, document_id, name, naive_key,"
        " source, confidence, status, created_at) VALUES "
        "('i_p','doc_p','Acme Ltd','acme','ai_local',0.9,'confirmed',datetime('now'))")
    store.execute(
        "INSERT INTO instance_index (instance_id, type_id, table_name, document_id,"
        " created_at) VALUES ('i_p','Company','instances_Company','doc_p',datetime('now'))")
    store.execute(
        "INSERT INTO entity_mentions (entity_id, instance_id, document_id, basis,"
        " confidence, status, linked_at, linked_by) VALUES "
        "(?, 'i_p','doc_p','human',1.0,'confirmed',datetime('now'),'act_admin')",
        (pages["acme"],))
    store.conn.commit()
    assert call("admin", "GET", "/insights")[1]["pages"]["n_pages"] == 3
    seen = call("cy", "GET", "/insights")[1]
    assert seen["pages"]["n_pages"] == 2 and seen["documents"]["total"] == 0


# -- searches that found nothing -------------------------------------------

def test_a_search_that_finds_nothing_is_counted_by_what_was_asked(world):
    store, call, _ = world
    for q in ("Quarterly   Rebate", "quarterly rebate", "Quarterly rebate "):
        assert call("cy", "POST", "/search/miss", {"q": q})[0] == 200
    rows = insights.misses(store)
    assert len(rows) == 1 and rows[0]["n"] == 3
    assert rows[0]["query"] == "Quarterly Rebate"


def test_a_search_that_finds_something_is_not_a_miss(world):
    store, call, _ = world
    assert call("admin", "POST", "/search/miss", {"q": "Acme"})[1] == {"recorded": False}
    assert insights.misses(store) == []


def test_a_plain_search_never_writes(world):
    store, call, _ = world
    call("cy", "GET", "/search", {"q": "nothing like this exists"})
    assert insights.misses(store) == []


def test_a_client_cannot_log_a_query_that_would_have_found_something(world):
    store, call, _ = world
    assert call("cy", "POST", "/search/miss", {"q": "Beta"})[1] == {"recorded": False}
    assert insights.misses(store) == []


def test_a_miss_records_no_person(store):
    cols = {r["name"] for r in store.query("PRAGMA table_info(search_misses)")}
    assert not ({"actor_id", "created_by", "user"} & cols)


def test_only_an_administrator_is_shown_what_people_searched_for(world):
    store, call, _ = world
    call("cy", "POST", "/search/miss", {"q": "salary of nuala ryan"})
    assert "misses" not in call("cy", "GET", "/insights")[1]
    assert "misses" not in call("ada", "GET", "/insights")[1]
    seen = call("admin", "GET", "/insights")[1]
    assert seen["misses"][0]["query"] == "salary of nuala ryan"


@pytest.mark.parametrize("q", ["", "  ", "ab"])
def test_very_short_queries_are_not_logged(world, q):
    store, call, _ = world
    call("cy", "POST", "/search/miss", {"q": q})
    assert insights.misses(store) == []


def test_the_log_is_bounded(world, monkeypatch):
    store, *_ = world
    monkeypatch.setattr(insights, "MAX_MISSES", 3)
    for i in range(6):
        insights.record_miss(store, f"unknown thing {i}")
    assert store.scalar("SELECT COUNT(*) FROM search_misses") == 3


def test_a_read_only_connection_does_not_log_and_does_not_fail(world, tmp_path):
    from orpheus.store import Store
    store, *_ = world
    reader = Store(store.path, mode="read")
    assert insights.record_miss(reader, "nothing here") is False
    reader.close()


def test_long_queries_are_cut_rather_than_stored_whole(world):
    store, *_ = world
    insights.record_miss(store, "x" * 5000)
    assert len(insights.misses(store)[0]["query"]) == insights.MAX_QUERY
