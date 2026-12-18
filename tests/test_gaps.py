"""Turning a search that found nothing into a task for the right people.

What these pin down: nothing becomes a gap by itself; a gap is seen and acted on
only by administrators and the curators of its domain (a stranger is told it does
not exist); nothing is deleted; and what somebody typed never reaches
`edit_history`.
"""

from __future__ import annotations

import pytest

import orpheus.bundle as bundle_mod
from orpheus import gaps, insights
from orpheus.api import handle
from orpheus.auth import create_actor, create_token
from orpheus.entities import create_entity
from orpheus.utils import OrpheusError

QUERY = "quarterly rebate terms"


@pytest.fixture
def world(store):
    people = {
        "admin": create_actor(store, "Admin", actor_id="act_admin", is_admin=True),
        "ada": create_actor(store, "Ada", actor_id="act_ada"),
        "bo": create_actor(store, "Bo", actor_id="act_bo"),
        "cy": create_actor(store, "Cy", actor_id="act_cy"),
    }
    tokens = {n: create_token(store, a)["token"] for n, a in people.items()}
    bundle_mod.register(store, bundle_mod.load(), actor_id=people["admin"])
    bundle_mod.apply_schema(store, bundle_mod.load())

    def call(who, method, path, body=None):
        return handle(store, method, path, body or {}, token=tokens[who])

    finance = call("admin", "POST", "/domains", {"name": "Finance"})[1]["domain_id"]
    legal = call("admin", "POST", "/domains", {"name": "Legal"})[1]["domain_id"]
    call("admin", "POST", f"/domains/{finance}/curators", {"actor_id": "act_ada"})
    call("admin", "POST", f"/domains/{legal}/curators", {"actor_id": "act_bo"})
    insights.record_miss(store, QUERY)
    store.conn.commit()
    return store, call, {"finance": finance, "legal": legal}


def _track(call, key=QUERY):
    status, gap = call("admin", "POST", "/gaps", {"query_key": key})
    assert status == 200, gap
    return gap["gap_id"]


# -- nothing is automatic --------------------------------------------------

def test_a_missed_search_is_not_a_gap_until_somebody_tracks_it(world):
    store, call, _ = world
    assert call("admin", "GET", "/gaps")[1]["gaps"] == []
    assert len(insights.misses(store)) == 1


def test_only_an_administrator_can_track(world):
    _, call, _ = world
    assert call("ada", "POST", "/gaps", {"query_key": QUERY})[0] == 403


def test_tracking_something_that_was_never_missed_is_refused(world):
    _, call, _ = world
    assert call("admin", "POST", "/gaps", {"query_key": "never searched"})[0] == 404


def test_a_search_is_tracked_once(world):
    _, call, _ = world
    _track(call)
    assert call("admin", "POST", "/gaps", {"query_key": QUERY})[0] == 400


def test_a_tracked_search_leaves_the_untracked_list(world):
    store, call, _ = world
    _track(call)
    assert insights.misses(store) == []


# -- who sees it -----------------------------------------------------------

def test_an_unrouted_gap_is_for_administrators_only(world):
    _, call, _ = world
    gap = _track(call)
    assert [g["gap_id"] for g in call("admin", "GET", "/gaps")[1]["gaps"]] == [gap]
    assert call("ada", "GET", "/gaps")[1]["gaps"] == []


def test_a_routed_gap_is_seen_by_that_domains_curators_and_nobody_else(world):
    _, call, d = world
    gap = _track(call)
    assert call("admin", "POST", f"/gaps/{gap}/route", {"domain_id": d["finance"]})[0] == 200
    assert [g["gap_id"] for g in call("ada", "GET", "/gaps")[1]["gaps"]] == [gap]
    assert call("bo", "GET", "/gaps")[1]["gaps"] == []
    assert call("cy", "GET", "/gaps")[1]["gaps"] == []


@pytest.mark.parametrize("path,body", [
    ("route", {"domain_id": None}),
    ("settle", {"status": "dismissed", "note": "x"}),
    ("reopen", {}),
])
def test_a_stranger_is_told_the_gap_does_not_exist(world, path, body):
    _, call, d = world
    gap = _track(call)
    call("admin", "POST", f"/gaps/{gap}/route", {"domain_id": d["finance"]})
    assert call("bo", "POST", f"/gaps/{gap}/{path}", body)[0] == 404
    assert call("cy", "POST", f"/gaps/{gap}/{path}", body)[0] == 404


def test_a_curator_can_hand_a_gap_to_another_domain(world):
    _, call, d = world
    gap = _track(call)
    call("admin", "POST", f"/gaps/{gap}/route", {"domain_id": d["finance"]})
    assert call("ada", "POST", f"/gaps/{gap}/route", {"domain_id": d["legal"]})[0] == 200
    assert call("ada", "GET", "/gaps")[1]["gaps"] == []
    assert len(call("bo", "GET", "/gaps")[1]["gaps"]) == 1


def test_routing_to_a_domain_that_does_not_exist_is_refused(world):
    _, call, _ = world
    gap = _track(call)
    assert call("admin", "POST", f"/gaps/{gap}/route", {"domain_id": "dom_nope"})[0] == 404


# -- settling --------------------------------------------------------------

def _routed(call, d):
    gap = _track(call)
    call("admin", "POST", f"/gaps/{gap}/route", {"domain_id": d["finance"]})
    return gap


def test_a_curator_answers_a_gap_with_a_note(world):
    _, call, d = world
    gap = _routed(call, d)
    status, done = call("ada", "POST", f"/gaps/{gap}/settle",
                        {"status": "answered", "note": "Added to the Acme page."})
    assert status == 200 and done["status"] == "answered"
    assert done["resolved_by"] == "act_ada"
    assert call("ada", "GET", "/gaps")[1]["gaps"] == []
    assert len(call("ada", "GET", "/gaps", {"status": "answered"})[1]["gaps"]) == 1


def test_answering_can_name_the_page_that_answers_it(world):
    store, call, d = world
    page = create_entity(store, "Company", "Acme Ltd", actor_id="act_admin")
    store.conn.commit()
    gap = _routed(call, d)
    done = call("ada", "POST", f"/gaps/{gap}/settle",
                {"status": "answered", "entity_id": page})[1]
    assert done["entity_id"] == page and done["entity_name"] == "Acme Ltd"


def test_a_page_the_curator_cannot_see_is_reported_as_missing(world):
    store, call, d = world
    page = create_entity(store, "Company", "Hidden Ltd", actor_id="act_admin")
    store.execute(
        "INSERT INTO documents (document_id, filename, file_hash, byte_size, n_pages,"
        " date_added, created_by, visibility, review_status) VALUES "
        "('doc_h','h.pdf','hh',1,1,datetime('now'),'act_admin','private','unreviewed')")
    store.execute(
        "INSERT INTO instances_Company (instance_id, document_id, name, naive_key,"
        " source, confidence, status, created_at) VALUES "
        "('i_h','doc_h','Hidden Ltd','hidden','ai_local',0.9,'confirmed',datetime('now'))")
    store.execute(
        "INSERT INTO instance_index (instance_id, type_id, table_name, document_id,"
        " created_at) VALUES ('i_h','Company','instances_Company','doc_h',datetime('now'))")
    store.execute(
        "INSERT INTO entity_mentions (entity_id, instance_id, document_id, basis,"
        " confidence, status, linked_at, linked_by) VALUES "
        "(?, 'i_h','doc_h','human',1.0,'confirmed',datetime('now'),'act_admin')", (page,))
    store.conn.commit()
    gap = _routed(call, d)
    assert call("ada", "POST", f"/gaps/{gap}/settle",
                {"status": "answered", "entity_id": page})[0] == 404


def test_a_dismissal_needs_a_reason(world):
    _, call, d = world
    gap = _routed(call, d)
    assert call("ada", "POST", f"/gaps/{gap}/settle", {"status": "dismissed"})[0] == 400
    assert call("ada", "POST", f"/gaps/{gap}/settle",
                {"status": "dismissed", "note": "  "})[0] == 400
    assert call("ada", "POST", f"/gaps/{gap}/settle",
                {"status": "dismissed", "note": "A typo."})[0] == 200


def test_an_answer_needs_a_note_or_a_page(world):
    _, call, d = world
    gap = _routed(call, d)
    assert call("ada", "POST", f"/gaps/{gap}/settle", {"status": "answered"})[0] == 400


def test_a_settled_gap_cannot_be_settled_again(world):
    _, call, d = world
    gap = _routed(call, d)
    call("ada", "POST", f"/gaps/{gap}/settle", {"status": "dismissed", "note": "typo"})
    assert call("ada", "POST", f"/gaps/{gap}/settle",
                {"status": "answered", "note": "x"})[0] == 400


def test_a_gap_can_be_reopened_and_carries_no_stale_answer(world):
    _, call, d = world
    gap = _routed(call, d)
    call("ada", "POST", f"/gaps/{gap}/settle", {"status": "dismissed", "note": "typo"})
    done = call("ada", "POST", f"/gaps/{gap}/reopen")[1]
    assert done["status"] == "open" and done["resolution_note"] is None
    assert len(call("ada", "GET", "/gaps")[1]["gaps"]) == 1


def test_a_gap_asked_again_after_being_answered_says_so(world):
    store, call, d = world
    gap = _routed(call, d)
    call("ada", "POST", f"/gaps/{gap}/settle", {"status": "answered", "note": "done"})
    assert call("ada", "GET", "/gaps", {"status": "answered"})[1]["gaps"][0]["asked_again"] == 0
    store.execute("UPDATE search_misses SET last_seen = '2999-01-01T00:00:00Z'")
    store.conn.commit()
    assert call("ada", "GET", "/gaps", {"status": "answered"})[1]["gaps"][0]["asked_again"] == 1


def test_the_count_keeps_growing_after_it_is_tracked(world):
    store, call, d = world
    _routed(call, d)
    insights.record_miss(store, QUERY)
    insights.record_miss(store, QUERY)
    assert call("ada", "GET", "/gaps")[1]["gaps"][0]["n_asks"] == 3


def test_an_open_gap_says_what_a_search_finds_now(world):
    store, call, d = world
    gap = _routed(call, d)
    assert call("ada", "GET", "/gaps")[1]["gaps"][0]["now_finds"] == []
    create_entity(store, "Company", "Quarterly Rebate Terms", actor_id="act_admin")
    store.conn.commit()
    finds = call("ada", "GET", "/gaps")[1]["gaps"][0]["now_finds"]
    assert [f["canonical_name"] for f in finds] == ["Quarterly Rebate Terms"]


# -- history and insights --------------------------------------------------

def test_what_was_typed_never_reaches_the_history(world):
    store, call, d = world
    gap = _routed(call, d)
    call("ada", "POST", f"/gaps/{gap}/settle", {"status": "answered", "note": "done"})
    call("ada", "POST", f"/gaps/{gap}/reopen")
    rows = store.query("SELECT action, previous_value, new_value FROM edit_history "
                       "WHERE table_name = 'knowledge_gaps'")
    assert {r["action"] for r in rows} == {
        "gap_tracked", "gap_routed", "gap_answered", "gap_reopened"}
    assert all("rebate" not in f"{r['previous_value']}{r['new_value']}".lower()
               for r in rows)


def test_nothing_is_ever_deleted(world):
    store, call, d = world
    gap = _routed(call, d)
    call("ada", "POST", f"/gaps/{gap}/settle", {"status": "dismissed", "note": "typo"})
    assert store.scalar("SELECT COUNT(*) FROM knowledge_gaps") == 1


def test_insights_counts_only_the_gaps_that_person_may_act_on(world):
    _, call, d = world
    _routed(call, d)
    admin = call("admin", "GET", "/insights")[1]
    assert admin["open_gaps"] == 1
    assert next(r for r in admin["domains"] if r["name"] == "Finance")["n_gaps"] == 1
    assert call("ada", "GET", "/insights")[1]["open_gaps"] == 1
    assert call("bo", "GET", "/insights")[1]["open_gaps"] == 0
    assert call("cy", "GET", "/insights")[1]["open_gaps"] == 0


def test_an_unrouted_gap_is_counted_separately(world):
    _, call, _ = world
    _track(call)
    out = call("admin", "GET", "/insights")[1]
    assert out["open_gaps"] == 1 and out["unrouted_gaps"] == 1


def test_an_unknown_status_is_refused(world):
    store, *_ = world
    with pytest.raises(OrpheusError):
        gaps.list_gaps(store, "everything")
