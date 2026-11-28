"""Every GET route, asked as a person who may not see one document.

`auth.can()` answers one question about one document, and the routes that build
corpus-wide views (the wiki, tensions, the relation graph, cards) never asked it:
a person refused a private contract read its filename, quoted excerpt and
extracted values off the wiki page built from it. Fixing the routes one at a time
is how the next route gets forgotten, so this enumerates them from the router
itself. A route added next year is swept the day it is registered; one whose path
parameters the sweep cannot fill fails the test and has to be taught, rather than
being skipped.

The positive control matters as much as the leaks: a sweep that passes because
everything answered 404 would prove nothing, so a page resting only on documents
the stranger may see must still be served.
"""

from __future__ import annotations

import json
import re

import pytest

import orpheus.bundle as bundle_mod
from orpheus import api, auth, entities, ingest, tensions, visibility
from orpheus.store import connect
from orpheus.utils import naive_key

PRIVATE = ["KESTREL-PRIVATE", "SECRETWORD", "PRIVATE-contract",
           "SECRET-ADDRESS-1", "inst_secret", "inst_kestrel"]


@pytest.fixture
def world(tmp_path):
    store = connect(tmp_path / "o.sqlite")
    bundle = bundle_mod.load()
    bundle_mod.register(store, bundle)
    bundle_mod.apply_schema(store, bundle)
    owner = auth.create_actor(store, "Owner", idp="d", external_id="owner")
    stranger = auth.create_actor(store, "Stranger", idp="d", external_id="stranger")
    root = auth.create_actor(store, "Root", idp="d", external_id="root",
                             is_admin=True)

    def doc(name, text, who):
        path = tmp_path / name
        path.write_text(text)
        return ingest.ingest(store, path, actor_id=who,
                             storage_root=tmp_path / "storage")["document_id"]

    private = doc("PRIVATE-contract.txt",
                  "SECRETWORD agreement with Halloran Instruments, Inc.", owner)
    shared = doc("shared.txt", "Halloran Instruments Inc is a supplier. "
                 "Public Works Ltd is a client.", owner)
    auth.share_document(store, shared, stranger, "viewer", owner)

    def finding(iid, document_id, name, address):
        store.execute(
            "INSERT INTO instances_Company (instance_id, document_id, name, "
            "naive_key, address, source, confidence, status, created_at) "
            "VALUES (?,?,?,?,?,'ai_local',1.0,'unconfirmed',datetime('now'))",
            (iid, document_id, name, naive_key(name), address))
        store.execute(
            "INSERT INTO instance_index (instance_id, type_id, table_name, "
            "document_id, created_at) VALUES (?,'Company','instances_Company',?,"
            "datetime('now'))", (iid, document_id))
        store.execute(
            "INSERT INTO provenance (provenance_id, instance_id, document_id, "
            "excerpt, page_no, source, confidence, alignment, created_at) "
            "VALUES (?,?,?,?,1,'ai_local',1.0,'exact',datetime('now'))",
            (f"p_{iid}", iid, document_id, f"SECRETWORD excerpt for {name}"))

    finding("inst_secret", private, "Halloran Instruments, Inc.",
            "SECRET-ADDRESS-1 Dublin")
    finding("inst_kestrel", private, "KESTREL-PRIVATE Ltd", "k addr")
    finding("inst_other", shared, "Halloran Instruments Inc.", "Cork")
    finding("inst_public", shared, "Public Works Ltd", "Galway")
    store.execute(
        "INSERT INTO edges (edge_id, from_instance_id, to_instance_id, "
        "link_type_id, document_id, evidence, source, confidence, status, "
        "created_at) VALUES ('edge_1','inst_kestrel','inst_secret','suppliedBy',"
        "?,'SECRETWORD supplies','ai_local',1.0,'unconfirmed',datetime('now'))",
        (private,))
    # A survey candidate quoting the private document, which no other route in
    # the fixture would otherwise exercise.
    store.execute(
        "INSERT INTO ontology_candidates (candidate_id, survey_id, kind, type_id,"
        " n_documents, n_sampled, status, created_at) VALUES ('cand_1','srv_1',"
        "'object_type','Widget',1,1,'proposed',datetime('now'))")
    store.execute(
        "INSERT INTO ontology_evidence (evidence_id, candidate_id, document_id,"
        " page_no, excerpt) VALUES ('ev_1','cand_1',?,1,"
        "'SECRETWORD widget')", (private,))
    entities.propose_entities(store)
    halloran = store.scalar("SELECT entity_id FROM entities "
                            "WHERE canonical_name LIKE 'Halloran%' LIMIT 1")
    public = store.scalar("SELECT entity_id FROM entities "
                          "WHERE canonical_name LIKE 'Public%'")
    kestrel = store.scalar("SELECT entity_id FROM entities "
                           "WHERE canonical_name LIKE 'KESTREL%'")
    tension = tensions.raise_tension(
        store, kind="conflicting_value", summary="SECRETWORD addresses differ",
        sides=["inst_secret", "inst_other"], scope="entity",
        subject_id=halloran, property_id="address")
    yield {"store": store, "private": private, "shared": shared,
           "halloran": halloran, "public": public, "kestrel": kestrel,
           "tension": tension, "stranger": {"actor_id": stranger, "is_admin": 0},
           "root": {"actor_id": root, "is_admin": 1}}
    store.close()


def _fill(pattern, ids):
    """A concrete path for a route, failing loudly on a parameter it cannot fill
    so a new route is taught to the sweep instead of silently skipped."""
    text = pattern.pattern.strip("^$")

    def sub(match):
        name = match.group(1)
        if name not in ids:
            raise AssertionError(
                f"the sweep does not know how to fill {{{name}}} in "
                f"{pattern.pattern!r}: add it to `ids` in test_route_sweep.py")
        return ids[name]
    return re.sub(r"\(\?P<(\w+)>[^)]*\)", sub, text).replace("\\.", ".")


def _ids(w):
    return {"document_id": w["private"], "entity_id": w["halloran"],
            "instance_id": "inst_secret", "tension_id": w["tension"],
            "page_no": "1", "register_id": "reg_x", "ref": "inst_secret"}


#: Query strings that make each family of route do real work rather than
#: answer an empty default.
BODIES = [
    {},
    {"q": "SECRETWORD"}, {"q": "Halloran"}, {"q": "KESTREL"},
    {"document_id": "__private__"},
    {"entity_id": "__halloran__"},
    {"from": "__halloran__", "to": "__kestrel__"},
    {"standing": "1"}, {"reviewed_only": "0"},
]


def _body(template, w):
    swaps = {"__private__": w["private"], "__halloran__": w["halloran"],
             "__kestrel__": w["kestrel"]}
    return {k: swaps.get(v, v) for k, v in template.items()}


def _sweep(w, actor):
    leaks, served = [], []
    ids = _ids(w)
    for method, pattern, _handler, _perm in api._ROUTES:
        if method != "GET":
            continue
        path = _fill(pattern, ids)
        for template in BODIES:
            body = _body(template, w)
            status, payload = api.handle(w["store"], "GET", path, body, actor=actor)
            text = json.dumps(payload, default=str)
            # An id the caller typed may be echoed back to them; that tells
            # them nothing they did not already have.
            for echoed in [path.rsplit("/", 1)[-1], *map(str, body.values())]:
                text = text.replace(echoed, "")
            hits = [t for t in PRIVATE + [w["private"]] if t in text]
            if status == 200 and hits:
                leaks.append((path, template, hits))
            elif status == 200:
                served.append(path)
    return leaks, served


def test_a_stranger_reads_nothing_of_a_private_document_from_any_get_route(world):
    leaks, _ = _sweep(world, world["stranger"])
    assert leaks == [], "\n".join(f"{p} {b} -> {h}" for p, b, h in leaks)


def test_the_sweep_notices_when_the_filter_is_removed(world, monkeypatch):
    """Mutation check: with every reader unrestricted the same sweep must find
    leaks, or it is not looking."""
    monkeypatch.setattr(api, "_reader",
                        lambda store, actor: visibility.Reader.internal(store))
    leaks, _ = _sweep(world, world["stranger"])
    assert len(leaks) >= 5


def test_a_page_resting_only_on_visible_documents_is_still_served(world):
    status, page = api.handle(world["store"], "GET",
                              f"/entities/{world['public']}", {},
                              actor=world["stranger"])
    assert status == 200 and page["entity"]["canonical_name"] == "Public Works Ltd"


def test_a_page_resting_on_a_hidden_document_is_a_404_like_one_that_is_not_there(world):
    store, who = world["store"], world["stranger"]
    hidden = api.handle(store, "GET", f"/entities/{world['halloran']}", {}, actor=who)
    absent = api.handle(store, "GET", "/entities/ent_nonexistent", {}, actor=who)
    assert hidden[0] == absent[0] == 404
    # Same words, so the message cannot tell the two apart either.
    assert (hidden[1]["error"]["message"].replace(world["halloran"], "X")
            == absent[1]["error"]["message"].replace("ent_nonexistent", "X"))


def test_lists_do_not_name_a_hidden_page_or_say_how_many_are_hidden(world):
    store, who = world["store"], world["stranger"]
    _, listing = api.handle(store, "GET", "/entities", {}, actor=who)
    names = [e["canonical_name"] for e in listing["entities"]]
    assert names == ["Public Works Ltd"]
    _, tens = api.handle(store, "GET", "/tensions", {}, actor=who)
    assert tens["tensions"] == []


def test_an_administrator_still_sees_everything(world):
    store, root = world["store"], world["root"]
    status, page = api.handle(store, "GET", f"/entities/{world['halloran']}", {},
                              actor=root)
    assert status == 200
    _, listing = api.handle(store, "GET", "/entities", {}, actor=root)
    assert len(listing["entities"]) == 3


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/entities/{halloran}/rename", {"canonical_name": "HIJACKED"}),
    ("POST", "/entities/{halloran}/confirm", {}),
    ("POST", "/entities/{halloran}/reject", {"reason": "x"}),
    ("POST", "/entities/{halloran}/merge", {"merge_id": "{public}"}),
    ("POST", "/tensions/{tension}/accept", {}),
])
def test_a_stranger_cannot_act_on_a_page_they_cannot_see(world, method, path, body):
    store = world["store"]
    fmt = lambda s: s.format(**world)                          # noqa: E731
    body = {k: fmt(v) if isinstance(v, str) else v for k, v in body.items()}
    before = store.scalar("SELECT canonical_name FROM entities WHERE entity_id = ?",
                          (world["halloran"],))
    status, _ = api.handle(store, method, fmt(path), body, actor=world["stranger"])
    assert status == 404
    assert store.scalar("SELECT canonical_name FROM entities WHERE entity_id = ?",
                        (world["halloran"],)) == before
