"""Ranking what an agent reads first by how far a page can be trusted.

The properties that matter: relevance still comes first (a weak match on a
well-evidenced page never beats the page that was asked for); the order is
explainable (a level and reasons, never a score); a high rank never reads as a
confirmation; and the counts cannot say anything the reader may not know.
"""

from __future__ import annotations

import json

import pytest

import orpheus.bundle as bundle_mod
from orpheus import authority, find
from orpheus.api import handle
from orpheus.auth import create_actor, create_token
from orpheus.entities import create_entity
from orpheus.visibility import Reader


@pytest.fixture
def world(store):
    admin = create_actor(store, "Admin", actor_id="act_admin", is_admin=True)
    ada = create_actor(store, "Ada", actor_id="act_ada")
    tokens = {"admin": create_token(store, admin)["token"],
              "ada": create_token(store, ada)["token"]}
    bundle_mod.register(store, bundle_mod.load(), actor_id=admin)
    bundle_mod.apply_schema(store, bundle_mod.load())
    store.conn.commit()

    def call(who, method, path, body=None):
        return handle(store, method, path, body or {}, token=tokens[who])

    def doc(document_id, visibility="shared"):
        store.execute(
            "INSERT INTO documents (document_id, filename, file_hash, byte_size,"
            " n_pages, date_added, created_by, visibility, review_status) VALUES "
            "(?,?,?,1,1,datetime('now'),'act_admin',?,'unreviewed')",
            (document_id, f"{document_id}.pdf", document_id, visibility))

    def mention(entity_id, document_id, status="confirmed", suffix=""):
        instance = f"i_{entity_id}_{document_id}{suffix}"
        store.execute(
            "INSERT INTO instances_Company (instance_id, document_id, name, naive_key,"
            " source, confidence, status, created_at) VALUES "
            "(?,?,'x','x','ai_local',0.9,?,datetime('now'))",
            (instance, document_id, status))
        store.execute(
            "INSERT INTO instance_index (instance_id, type_id, table_name, document_id,"
            " created_at) VALUES (?,'Company','instances_Company',?,datetime('now'))",
            (instance, document_id))
        store.execute(
            "INSERT INTO entity_mentions (entity_id, instance_id, document_id, basis,"
            " confidence, status, linked_at, linked_by) VALUES "
            "(?,?,?,'human',1.0,?,datetime('now'),'act_admin')",
            (entity_id, instance, document_id, status))

    def page(name, status="unconfirmed", docs=()):
        entity_id = create_entity(store, "Company", name, actor_id="act_admin",
                                  status=status)
        for d in docs:
            if not store.one("SELECT 1 FROM documents WHERE document_id = ?", (d,)):
                doc(d)
            mention(entity_id, d)
        return entity_id

    def tension(entity_id, status="open", n=[0]):
        n[0] += 1
        store.execute(
            "INSERT INTO tensions (tension_id, scope, subject_id, kind, summary,"
            " status, source, confidence, raised_by, raised_at) VALUES "
            "(?,'entity',?,'value_conflict','x',?,'human',1.0,'act_admin',"
            "datetime('now'))", (f"t{n[0]}", entity_id, status))

    return store, call, page, doc, mention, tension


def _levels(store, ids):
    return {i: authority.authority_of(store, [i])[i]["level"] for i in ids}


# -- the levels ------------------------------------------------------------

def test_each_level_is_assigned_for_a_stated_reason(world):
    store, call, page, *_ = world
    finance = call("admin", "POST", "/domains", {"name": "Finance"})[1]["domain_id"]
    call("admin", "POST", f"/domains/{finance}/types", {"type_id": "Person"})
    call("admin", "POST", f"/domains/{finance}/curators", {"actor_id": "act_ada"})
    ids = {
        "confirmed": page("Alpha", "confirmed", ["d1"]),
        "corroborated": page("Bravo", "unconfirmed", ["d1", "d2"]),
        "single": page("Charlie", "unconfirmed", ["d1"]),
        "none": page("Delta", "unconfirmed"),
    }
    curated = create_entity(store, "Person", "Echo Person", actor_id="act_admin",
                            status="confirmed")
    store.conn.commit()
    got = {k: authority.authority_of(store, [v])[v] for k, v in ids.items()}
    assert [got[k]["level"] for k in ("confirmed", "corroborated", "single", "none")] == \
        ["confirmed", "corroborated", "single-source", "unevidenced"]
    c = authority.authority_of(store, [curated])[curated]
    assert c["level"] == "curated" and c["curators"] == ["Ada"]
    assert "curated by Ada" in c["reasons"][0]
    assert all(g["reasons"] for g in got.values())


def test_an_amended_page_counts_as_decided(world):
    store, call, page, *_ = world
    a = page("Amended Ltd", "amended", ["d1"])
    assert authority.authority_of(store, [a])[a]["level"] == "confirmed"


def test_two_mentions_in_one_document_are_one_source_not_two(world):
    store, call, page, doc, mention, tension = world
    p = page("Twice Ltd", "unconfirmed", ["d1"])
    mention(p, "d1", suffix="second")  # same document, another mention
    n = authority.authority_of(store, [p])[p]
    assert n["n_documents"] == 1 and n["level"] == "single-source"


def test_a_merged_pages_mentions_count_toward_the_page_it_landed_on(world):
    store, call, page, *_ = world
    keep = page("Acme Ltd", "unconfirmed", ["d1"])
    gone = page("ACME Limited", "unconfirmed", ["d2"])
    store.execute("UPDATE entities SET merged_into = ? WHERE entity_id = ?", (keep, gone))
    store.conn.commit()
    got = authority.authority_of(store, [keep])[keep]
    assert got["n_documents"] == 2 and got["level"] == "corroborated"


def test_a_standing_conflict_is_a_flag_with_a_reason_not_a_demotion(world):
    store, call, page, doc, mention, tension = world
    p = page("Disputed Ltd", "confirmed", ["d1"])
    tension(p)
    store.conn.commit()
    got = authority.authority_of(store, [p])[p]
    assert got["level"] == "confirmed" and got["disputed"] is True
    assert any("conflict" in r for r in got["reasons"])


def test_a_withdrawn_conflict_does_not_count(world):
    store, call, page, doc, mention, tension = world
    p = page("Calm Ltd", "confirmed", ["d1"])
    tension(p, "withdrawn")
    store.conn.commit()
    assert authority.authority_of(store, [p])[p]["disputed"] is False


# -- ranking ---------------------------------------------------------------

def _names(result):
    return [h["canonical_name"] for h in result["hits"]]


def test_among_equal_matches_the_better_evidenced_page_comes_first(world):
    store, call, page, *_ = world
    page("Acme Single", "unconfirmed", ["d1"])
    page("Acme Confirmed", "confirmed", ["d1"])
    page("Acme Corroborated", "unconfirmed", ["d1", "d2"])
    page("Acme Nothing", "unconfirmed")
    store.conn.commit()
    got = authority.ranked_pages(store, "acme")
    assert _names(got) == ["Acme Confirmed", "Acme Corroborated",
                           "Acme Single", "Acme Nothing"]
    assert got["ranking"] == "authority"


def test_plain_find_is_unchanged_by_authority(world):
    store, call, page, *_ = world
    page("Acme Single", "unconfirmed", ["d1"])
    page("Acme Confirmed", "confirmed", ["d1", "d2"])
    store.conn.commit()
    plain = find.find_pages(store, "acme")
    assert "authority" not in plain["hits"][0]


def test_an_exact_match_is_never_beaten_by_a_better_evidenced_weaker_one(world):
    store, call, page, *_ = world
    page("Acme", "unconfirmed", ["d1"])
    page("Acme Holdings Group", "confirmed", ["d1", "d2"])
    store.conn.commit()
    assert _names(authority.ranked_pages(store, "acme"))[0] == "Acme"


def test_a_confirmed_page_in_a_weak_band_does_not_outrank_a_strong_match(world):
    store, call, page, *_ = world
    page("Rebate Ltd", "unconfirmed", ["d1"])
    page("The Big Rebate Company", "confirmed", ["d1", "d2"])   # contains only
    store.conn.commit()
    assert _names(authority.ranked_pages(store, "rebate"))[0] == "Rebate Ltd"


def test_a_disputed_page_sorts_below_an_undisputed_one_of_the_same_level(world):
    store, call, page, doc, mention, tension = world
    a = page("Acme Alpha", "confirmed", ["d1"])
    page("Acme Beta", "confirmed", ["d1"])
    tension(a)
    store.conn.commit()
    assert _names(authority.ranked_pages(store, "acme")) == ["Acme Beta", "Acme Alpha"]


def test_ties_are_stable_alphabetically(world):
    store, call, page, *_ = world
    for n in ("Acme C", "Acme A", "Acme B"):
        page(n, "unconfirmed", ["d1"])
    store.conn.commit()
    assert _names(authority.ranked_pages(store, "acme")) == ["Acme A", "Acme B", "Acme C"]


def test_rank_is_the_orderable_part_and_reasons_are_the_explanation(world):
    store, call, page, *_ = world
    page("Acme One", "confirmed", ["d1"])
    store.conn.commit()
    hit = authority.ranked_pages(store, "acme")["hits"][0]["authority"]
    assert isinstance(hit["rank"], int) and hit["reasons"]
    assert "score" not in hit


# -- what a reader may know ------------------------------------------------

def test_a_page_resting_on_a_private_document_is_not_ranked_for_a_stranger(world):
    store, call, page, doc, mention, tension = world
    doc("d_priv", visibility="private")
    p = page("Acme Secret", "confirmed")
    mention(p, "d_priv")
    page("Acme Open", "unconfirmed", ["d1"])
    store.conn.commit()
    for_admin = _names(authority.ranked_pages(store, "acme", Reader(store, {"actor_id": "act_admin", "is_admin": True})))
    for_ada = _names(authority.ranked_pages(store, "acme", Reader(store, {"actor_id": "act_ada"})))
    assert "Acme Secret" in for_admin and "Acme Secret" not in for_ada


# -- the API ---------------------------------------------------------------

def test_the_api_ranks_only_when_asked(world):
    store, call, page, *_ = world
    page("Acme Single", "unconfirmed", ["d1"])
    page("Acme Confirmed", "confirmed", ["d1"])
    store.conn.commit()
    plain = call("admin", "GET", "/graph/find", {"q": "acme"})[1]
    ranked = call("admin", "GET", "/graph/find", {"q": "acme", "rank": "authority"})[1]
    assert "authority" not in plain["hits"][0]
    assert ranked["hits"][0]["canonical_name"] == "Acme Confirmed"
    assert ranked["hits"][0]["authority"]["level"] == "confirmed"


def test_no_page_means_no_hits_and_no_error(world):
    store, *_ = world
    assert authority.ranked_pages(store, "nothing like it")["hits"] == []
    assert authority.authority_of(store, []) == {}
