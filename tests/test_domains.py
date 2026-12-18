"""Domains: who decides on which pages.

The rule under test is narrow, and the tests are about its edges. A domain with
curators is stewarded -- only they and administrators decide on its pages --
and everything else must stay exactly as it was: a store with no domains, a
domain with no curators, and anybody's right to *read* a page.
"""

from __future__ import annotations

import pytest

import orpheus.bundle as bundle_mod
from orpheus import domains as dom
from orpheus.api import handle
from orpheus.auth import create_actor, create_token
from orpheus.entities import create_entity
from orpheus.utils import OrpheusError


@pytest.fixture
def world(store):
    people = {
        "admin": create_actor(store, "Admin", actor_id="act_admin", is_admin=True),
        "ada": create_actor(store, "Ada Curator", actor_id="act_ada"),
        "bo": create_actor(store, "Bo Curator", actor_id="act_bo"),
        "cy": create_actor(store, "Cy Reader", actor_id="act_cy"),
    }
    tokens = {name: create_token(store, actor)["token"]
              for name, actor in people.items()}
    bundle_mod.register(store, bundle_mod.load(), actor_id=people["admin"])
    bundle_mod.apply_schema(store, bundle_mod.load())

    def call(who, method, path, body=None):
        return handle(store, method, path, body or {}, token=tokens[who])

    pages = {
        "acme": create_entity(store, "Company", "Acme Ltd", actor_id="act_admin",
                              status="unconfirmed"),
        "beta": create_entity(store, "Company", "Beta Ltd", actor_id="act_admin",
                              status="unconfirmed"),
        "ann": create_entity(store, "Person", "Ann Smith", actor_id="act_admin",
                             status="unconfirmed"),
    }
    store.conn.commit()
    return store, call, pages


def _finance(store, call):
    """Finance owns Company pages and is curated by Ada."""
    status, made = call("admin", "POST", "/domains", {"name": "Finance"})
    assert status == 200, made
    d = made["domain_id"]
    assert call("admin", "POST", f"/domains/{d}/types", {"type_id": "Company"})[0] == 200
    assert call("admin", "POST", f"/domains/{d}/curators", {"actor_id": "act_ada"})[0] == 200
    return d


# -- nothing changes until somebody sets it up --------------------------------

def test_with_no_domains_anyone_who_can_see_a_page_can_decide_on_it(world):
    _, call, pages = world
    assert call("cy", "POST", f"/entities/{pages['acme']}/confirm")[0] == 200


def test_a_domain_with_no_curators_is_open(world):
    store, call, pages = world
    d = call("admin", "POST", "/domains", {"name": "Finance"})[1]["domain_id"]
    call("admin", "POST", f"/domains/{d}/types", {"type_id": "Company"})
    assert call("cy", "POST", f"/entities/{pages['acme']}/confirm")[0] == 200


# -- stewardship --------------------------------------------------------------

DECISIONS = [
    ("confirm", {}), ("reject", {}), ("rename", {"canonical_name": "X"}),
    ("describe", {"description": "x"}), ("merge", {"merge_id": "{beta}"}),
    ("mentions", {"instance_id": "inst_x"}),
    ("mentions/inst_x/confirm", {}), ("mentions/inst_x/unlink", {}),
]


@pytest.mark.parametrize("verb,body", DECISIONS)
def test_a_non_curator_cannot_decide_on_a_stewarded_page(world, verb, body):
    store, call, pages = world
    _finance(store, call)
    body = {k: v.format(**pages) if isinstance(v, str) else v for k, v in body.items()}
    status, out = call("cy", "POST", f"/entities/{pages['acme']}/{verb}", body)
    assert status == 403
    assert "Ada Curator" in out["error"]["message"]


def test_a_curator_and_an_administrator_can(world):
    store, call, pages = world
    _finance(store, call)
    assert call("ada", "POST", f"/entities/{pages['acme']}/confirm")[0] == 200
    assert call("admin", "POST", f"/entities/{pages['beta']}/confirm")[0] == 200


def test_a_curator_of_one_domain_has_no_say_in_another(world):
    store, call, pages = world
    _finance(store, call)
    legal = call("admin", "POST", "/domains", {"name": "Legal"})[1]["domain_id"]
    call("admin", "POST", f"/domains/{legal}/types", {"type_id": "Person"})
    call("admin", "POST", f"/domains/{legal}/curators", {"actor_id": "act_bo"})
    assert call("ada", "POST", f"/entities/{pages['ann']}/confirm")[0] == 403
    assert call("bo", "POST", f"/entities/{pages['ann']}/confirm")[0] == 200


def test_reading_and_proposing_stay_open_to_everyone(world):
    store, call, pages = world
    _finance(store, call)
    status, page = call("cy", "GET", f"/entities/{pages['acme']}")
    assert status == 200
    assert page["curation"]["stewarded"] and not page["curation"]["can_curate"]
    assert page["curation"]["domain"]["name"] == "Finance"
    # Creating a page is a proposal, not a decision.
    assert call("cy", "POST", "/entities",
                {"type_id": "Company", "canonical_name": "Gamma Ltd"})[0] == 200


def test_merging_needs_both_pages_to_be_yours_to_decide(world):
    store, call, pages = world
    _finance(store, call)
    misc = call("admin", "POST", "/domains", {"name": "Misc"})[1]["domain_id"]
    free = create_entity(store, "Company", "Free Co", actor_id="act_admin")
    call("admin", "POST", f"/entities/{free}/domain", {"domain_id": misc})
    # Cy may decide on Free Co (an open domain) but not on Acme (Finance), so
    # merging either into the other is refused whichever way round it goes.
    assert call("cy", "POST", f"/entities/{free}/merge",
                {"merge_id": pages["acme"]})[0] == 403
    assert call("cy", "POST", f"/entities/{pages['acme']}/merge",
                {"merge_id": free})[0] == 403
    assert dom.domain_of(store, free)["domain_id"] == misc
    # Ada curates Finance and Misc is open, so she can do both.
    assert call("ada", "POST", f"/entities/{pages['acme']}/merge",
                {"merge_id": free})[0] == 200


# -- where a page lives -------------------------------------------------------

def test_a_pages_own_placement_beats_its_types_and_clearing_it_restores_it(world):
    store, call, pages = world
    d = _finance(store, call)
    legal = call("admin", "POST", "/domains", {"name": "Legal"})[1]["domain_id"]
    assert dom.domain_of(store, pages["acme"])["domain_id"] == d
    call("admin", "POST", f"/entities/{pages['acme']}/domain", {"domain_id": legal})
    assert dom.domain_of(store, pages["acme"])["domain_id"] == legal
    call("admin", "POST", f"/entities/{pages['acme']}/domain", {"domain_id": ""})
    assert dom.domain_of(store, pages["acme"])["domain_id"] == d


def test_moving_a_page_needs_you_to_decide_on_it_there_and_here(world):
    store, call, pages = world
    d = _finance(store, call)
    legal = call("admin", "POST", "/domains", {"name": "Legal"})[1]["domain_id"]
    call("admin", "POST", f"/domains/{legal}/curators", {"actor_id": "act_bo"})
    # Cy cannot take a page out of Finance.
    assert call("cy", "POST", f"/entities/{pages['acme']}/domain",
                {"domain_id": ""})[0] == 403
    # Ada can take it out of Finance, but not into Legal, which she does not curate.
    assert call("ada", "POST", f"/entities/{pages['acme']}/domain",
                {"domain_id": legal})[0] == 403
    # Into an open domain is fine.
    open_d = call("admin", "POST", "/domains", {"name": "Misc"})[1]["domain_id"]
    assert call("ada", "POST", f"/entities/{pages['acme']}/domain",
                {"domain_id": open_d})[0] == 200
    assert dom.domain_of(store, pages["acme"])["domain_id"] == open_d


def test_a_merged_page_follows_the_page_it_was_merged_into(world):
    store, call, pages = world
    d = _finance(store, call)
    assert call("admin", "POST", f"/entities/{pages['acme']}/merge",
                {"merge_id": pages["beta"]})[0] == 200
    assert dom.domain_of(store, pages["beta"])["domain_id"] == d


def test_retiring_a_domain_hands_its_pages_back(world):
    store, call, pages = world
    d = _finance(store, call)
    assert call("cy", "POST", f"/entities/{pages['acme']}/confirm")[0] == 403
    assert call("admin", "POST", f"/domains/{d}/retire")[0] == 200
    assert call("cy", "POST", f"/entities/{pages['acme']}/confirm")[0] == 200
    assert [x["name"] for x in dom.list_domains(store)] == []
    # Never deleted: its name is in the history.
    assert dom.get_domain(store, d, include_retired=True)["retired_at"]


# -- delegation ---------------------------------------------------------------

def test_a_curator_can_hand_the_work_on_but_a_stranger_cannot(world):
    store, call, pages = world
    d = _finance(store, call)
    assert call("cy", "POST", f"/domains/{d}/curators", {"actor_id": "act_cy"})[0] == 403
    assert call("ada", "POST", f"/domains/{d}/curators", {"actor_id": "act_bo"})[0] == 200
    assert call("bo", "POST", f"/entities/{pages['acme']}/confirm")[0] == 200


def test_the_last_curator_cannot_be_removed_by_a_curator_but_can_by_an_admin(world):
    store, call, pages = world
    d = _finance(store, call)
    status, out = call("ada", "POST", f"/domains/{d}/curators/act_ada/remove")
    assert status == 400
    assert "only curator" in out["error"]["message"]
    assert call("admin", "POST", f"/domains/{d}/curators/act_ada/remove")[0] == 200
    # And now the domain is open again.
    assert call("cy", "POST", f"/entities/{pages['acme']}/confirm")[0] == 200


def test_only_an_administrator_creates_a_domain_or_assigns_a_type(world):
    store, call, pages = world
    assert call("ada", "POST", "/domains", {"name": "Mine"})[0] == 403
    d = _finance(store, call)
    assert call("ada", "POST", f"/domains/{d}/types", {"type_id": "Person"})[0] == 403


def test_a_scheduled_task_cannot_be_a_curator(world):
    store, call, pages = world
    d = _finance(store, call)
    machine = create_actor(store, "Nightly", idp="orpheus-scheduled",
                           actor_id="act_machine")
    with pytest.raises(OrpheusError, match="not a person"):
        dom.add_curator(store, d, machine, "act_admin")


def test_domain_names_are_unique_ignoring_case(world):
    store, call, _ = world
    call("admin", "POST", "/domains", {"name": "Finance"})
    assert call("admin", "POST", "/domains", {"name": "finance"})[0] >= 400


# -- reading ------------------------------------------------------------------

def test_the_listing_filters_and_annotates_by_domain(world):
    store, call, pages = world
    d = _finance(store, call)
    rows = call("cy", "GET", "/entities", {"domain_id": d})[1]["entities"]
    assert {r["canonical_name"] for r in rows} == {"Acme Ltd", "Beta Ltd"}
    assert {r["domain"] for r in rows} == {"Finance"}
    none = call("cy", "GET", "/entities", {"domain_id": "none"})[1]["entities"]
    assert {r["canonical_name"] for r in none} == {"Ann Smith"}


def test_a_curators_queue_is_their_domains_unconfirmed_pages(world):
    store, call, pages = world
    _finance(store, call)
    call("ada", "POST", f"/entities/{pages['acme']}/confirm")
    mine = call("ada", "GET", "/domains")[1]["mine"]
    assert [m["canonical_name"] for m in mine] == ["Beta Ltd"]
    assert call("cy", "GET", "/domains")[1]["mine"] == []
    listed = call("cy", "GET", "/domains")[1]["domains"][0]
    assert (listed["n_pages"], listed["n_awaiting"]) == (2, 1)
    assert [c["display_name"] for c in listed["curators"]] == ["Ada Curator"]


# -- the record ---------------------------------------------------------------

def test_every_change_is_written_to_the_history_including_removals(world):
    store, call, pages = world
    d = _finance(store, call)
    call("admin", "POST", f"/domains/{d}/curators", {"actor_id": "act_bo"})
    call("admin", "POST", f"/domains/{d}/curators/act_bo/remove")
    actions = [r["action"] for r in store.query(
        "SELECT action FROM edit_history WHERE table_name LIKE 'domain%' ORDER BY seq")]
    assert actions == ["domain_created", "domain_type_assigned",
                       "domain_curator_added", "domain_curator_added",
                       "domain_curator_removed"]
    removed = store.one("SELECT previous_value FROM edit_history "
                        "WHERE action = 'domain_curator_removed'")
    assert "act_bo" in removed["previous_value"]


def test_people_to_add_are_only_offered_to_those_who_may_add_them(world):
    store, call, _ = world
    _finance(store, call)
    assert call("cy", "GET", "/domains")[1]["people"] == []
    names = [p["display_name"] for p in call("ada", "GET", "/domains")[1]["people"]]
    assert "Cy Reader" in names
    types = {t["type_id"]: t["domain_id"] for t in call("cy", "GET", "/domains")[1]["types"]}
    assert types["Company"] and types["Person"] is None
