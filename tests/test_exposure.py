"""What Datasette's own pages show, against a real Datasette.

`auth.can()` guards every Orpheus route. Datasette's table browser, SQL
console, exports, row pages and canned queries never asked it, so a person the
API refused could read the same rows from `/orpheus/instances_Company.json`.
`orpheus/exposure.py` is the rule and `permission_resources_sql` in the plugin
applies it; these tests are about whether it actually holds.

Everything here goes through a real `Datasette` and its real client, because
the question is whether a *request* is refused -- and the first version of this
fix, prototyped as a row filter, would have passed every unit test while
leaving a row's own page open. The hook's contract (`parent, child, allow,
reason` -- no row in it) is the reason; only an end-to-end test could have
shown it.
"""

from __future__ import annotations

import asyncio
import pathlib
import sqlite3

import pytest
import yaml

pytest.importorskip("datasette")
from datasette.app import Datasette                                     # noqa: E402

import orpheus.bundle as bundle_mod                                      # noqa: E402
from orpheus import auth, datasette_config, exposure, ingest             # noqa: E402
from orpheus.store import connect                                        # noqa: E402
from orpheus.utils import naive_key                                      # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent

ORPHEUS = "orpheus"                 # the database name, from `orpheus.sqlite`


# -- a store with a private document, and people in every relation to it ----

def build_store(directory: pathlib.Path, extra_table: bool = False) -> dict:
    store = connect(directory / "orpheus.sqlite")
    bundle = bundle_mod.load()
    bundle_mod.register(store, bundle)
    bundle_mod.apply_schema(store, bundle)

    def person(name, external_id, is_admin=False):
        return auth.create_actor(store, name, idp="datasette",
                                 external_id=external_id, is_admin=is_admin)

    owner = person("Owner", "owner")
    shared = person("Shared", "shared")
    person("Stranger", "stranger")
    person("Promoted", "promoted", is_admin=True)    # promoted inside Orpheus
    person("Demoted", "demoted", is_admin=True)      # row says admin, provider says no

    path = directory / "secret.txt"
    path.write_text("Agreement with Halloran Instruments, Inc.")
    document_id = ingest.ingest(store, path, actor_id=owner,
                                storage_root=directory / "storage")["document_id"]
    auth.share_document(store, document_id, shared, "editor", owner)

    store.execute(
        "INSERT INTO instances_Company (instance_id, document_id, name, "
        "naive_key, source, confidence, status, created_at) VALUES "
        "('inst_secret',?,'Halloran Instruments, Inc.',?,'ai_local',1.0,"
        "'unconfirmed',datetime('now'))",
        (document_id, naive_key("Halloran Instruments, Inc.")))
    store.execute(
        "INSERT INTO instance_index (instance_id, type_id, table_name, "
        "document_id, created_at) VALUES ('inst_secret','Company',"
        "'instances_Company',?,datetime('now'))", (document_id,))
    store.execute(
        "INSERT INTO provenance (provenance_id, instance_id, document_id, "
        "excerpt, page_no, source, confidence, alignment, created_at) VALUES "
        "('prov_secret','inst_secret',?,'Agreement with Halloran',1,'ai_local',"
        "1.0,'exact',datetime('now'))", (document_id,))
    if extra_table:
        # What a bundle, a migration or a plugin will add next year.
        store.execute("CREATE TABLE brand_new_table (note TEXT)")
        store.execute("INSERT INTO brand_new_table VALUES ('written after the rule')")
    try:
        from orpheus import search
        search.enable_search(store)       # FTS tables hold the document text
    except Exception:                     # noqa: BLE001 - sqlite-utils is optional
        pass
    tables = [r[0] for r in store.conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")]
    store.close()
    return {"document_id": document_id, "tables": tables, "bundle": bundle,
            "path": str(directory / "orpheus.sqlite")}


ACTORS = {
    "owner":    {"id": "owner"},
    "shared":   {"id": "shared"},
    "stranger": {"id": "stranger"},
    "ghost":    {"id": "ghost"},                         # signed in, no Orpheus row
    "promoted": {"id": "promoted"},                      # admin by row, provider silent
    "demoted":  {"id": "demoted", "is_admin": False},    # admin by row, provider says no
    "root":     {"id": "root"},
    "anon":     None,
}


class Site:
    """A running Datasette, driven from synchronous tests."""

    def __init__(self, directory, plugin_config=None, extra_table=False):
        self.facts = build_store(directory, extra_table=extra_table)
        config = datasette_config.build_config(
            self.facts["bundle"], storage_root=str(directory / "storage"))
        if plugin_config:
            config["plugins"]["orpheus-datasette"].update(plugin_config)
        self.loop = asyncio.new_event_loop()
        self.ds = Datasette(
            [self.facts["path"]], config=config,
            metadata=datasette_config.build_metadata(self.facts["bundle"]),
            plugins_dir=str(ROOT / "plugins"),
            template_dir=str(ROOT / "templates"))
        self.loop.run_until_complete(self.ds.invoke_startup())
        self.queries = list(config["databases"][ORPHEUS]["queries"])

    def get(self, who: str, path: str) -> int:
        actor = ACTORS[who]
        cookies = {"ds_actor": self.ds.client.actor_cookie(actor)} if actor else {}
        response = self.loop.run_until_complete(
            self.ds.client.get(path, cookies=cookies, follow_redirects=True))
        return response.status_code

    def body(self, who: str, path: str) -> str:
        actor = ACTORS[who]
        cookies = {"ds_actor": self.ds.client.actor_cookie(actor)} if actor else {}
        return self.loop.run_until_complete(
            self.ds.client.get(path, cookies=cookies, follow_redirects=True)).text

    def close(self):
        # `datasette-cron` starts its scheduler on the first request, and a loop
        # closed under a running scheduler prints a page of "Task was destroyed
        # but it is pending" that buries real failures.
        scheduler = getattr(self.ds, "_cron_scheduler", None)
        if scheduler is not None:
            self.loop.run_until_complete(scheduler.shutdown())
        self.loop.close()


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    s = Site(tmp_path_factory.mktemp("exposed"))
    yield s
    s.close()


SQL = "/orpheus/-/query.json?sql=select+name+from+instances_Company&_shape=array"


# -- the finding itself -----------------------------------------------------

def test_the_api_and_the_raw_table_now_say_the_same_thing(site):
    """The original finding, as a test. One refused and one served the same
    rows, to the same person."""
    api = f"/-/orpheus/api/documents/{site.facts['document_id']}"
    assert site.get("stranger", api) == 403
    assert site.get("stranger", "/orpheus/instances_Company.json") == 403
    assert site.get("stranger", SQL) == 403


def test_the_row_s_own_page_is_closed_too(site):
    """The door a row filter would have left open: `filters_from_request` is
    applied by the table view only, and a row page runs its own query by
    primary key. Instance ids are listed on entity pages, so they are not
    secret."""
    assert site.get("stranger", "/orpheus/instances_Company/inst_secret.json") == 403
    assert site.get("stranger", "/orpheus/instances_Company/inst_secret") == 403


@pytest.mark.parametrize("path", [
    "/orpheus/instances_Company.csv",
    "/orpheus/instances_Company.json?_facet=status",
    "/orpheus/instances_Company.json?_search=Halloran",
    "/orpheus/provenance.json",
    "/orpheus/instance_index.json",
    "/orpheus/documents.json",
    "/orpheus/document_pages.json",
    "/orpheus/edit_history.json",
    "/orpheus.db",
])
def test_every_other_way_in_is_closed(site, path):
    assert site.get("stranger", path) in (403, 404)
    assert "Halloran" not in site.body("stranger", path)


def test_every_table_in_the_database_is_closed_except_what_is_open(site):
    """The property that matters, and the one that stops this regressing: not a
    list of tables somebody remembered, but *all of them*, read from the
    database. A new table is closed until somebody decides otherwise."""
    assert len(site.facts["tables"]) > 20            # it is enumerating something
    open_ones, leaks = set(), []
    for table in site.facts["tables"]:
        status = site.get("stranger", f"/orpheus/{table}.json")
        if status == 200:
            open_ones.add(table)
            if table not in exposure.OPEN_TABLES:
                leaks.append(table)
    assert leaks == [], f"open to a stranger, and not on the open list: {leaks}"
    assert open_ones == set(exposure.OPEN_TABLES)


def test_every_canned_query_is_closed(site):
    """The door the first prototype missed: `amendment_trail` returns every
    amendment payload in the store, and `needs_review` lists filenames. A
    canned query is not an `execute-sql`, so denying that did nothing."""
    assert site.queries, "the shipped config has canned queries"
    for name in site.queries:
        assert site.get("stranger", f"/orpheus/{name}.json") == 403, name
    assert "Halloran" not in site.body("stranger", "/orpheus/amendment_trail.json")


def test_the_wiki_index_stays_open(site):
    """Deliberate, and the one exception: the wiki index is Datasette's own
    table page over `entities`."""
    assert site.get("stranger", "/orpheus/entities.json") == 200


# -- people who may legitimately see the document ---------------------------

def test_the_owner_is_refused_the_raw_table_and_served_by_the_api(site):
    """The cost of the coarse rule, stated as a test rather than discovered.
    Owning a document does not open the raw table; the Orpheus pages, which
    filter row by row, are how an owner reads their own."""
    assert site.get("owner", "/orpheus/instances_Company.json") == 403
    api = f"/-/orpheus/api/documents/{site.facts['document_id']}"
    assert site.get("owner", api) == 200


def test_an_editor_is_in_the_same_position_as_the_owner(site):
    assert site.get("shared", "/orpheus/instances_Company.json") == 403
    api = f"/-/orpheus/api/documents/{site.facts['document_id']}"
    assert site.get("shared", api) == 200


def test_the_pages_a_non_administrator_actually_works_in_still_render(site):
    """The premise of the trade-off, shown rather than asserted: the raw tables
    are closed to an owner *because* the Orpheus pages serve them. If these
    stopped working the coarse rule would be a plain loss."""
    doc = site.facts["document_id"]
    for who in ("owner", "shared"):
        assert site.get(who, f"/-/orpheus/document/{doc}") == 200
        assert site.get(who, "/-/orpheus/review/queue") == 200
        assert site.get(who, "/-/orpheus/wiki") == 200
    # And the same pages still refuse the person the API refuses.
    body = site.body("stranger", f"/-/orpheus/document/{doc}")
    assert "Halloran" not in body and "secret.txt" not in body


def test_the_review_queue_offers_a_non_administrator_only_their_own_documents(site):
    body = site.body("stranger", "/-/orpheus/review/queue")
    assert "Halloran" not in body and "secret.txt" not in body
    assert "Halloran" in site.body("owner", "/-/orpheus/review/queue")


# -- who counts as an administrator -----------------------------------------

def test_the_root_actor_sees_everything(site):
    assert site.get("root", SQL) == 200
    assert site.get("root", "/orpheus/instances_Company/inst_secret.json") == 200
    assert site.get("root", "/orpheus/amendment_trail.json") == 200


def test_an_administrator_promoted_inside_orpheus_is_one_here_too(site):
    """The mismatch this fixes. The `allow: {is_admin: 1}` blocks in the
    generated config test a key on the *Datasette* actor, which a provider
    that says nothing about administrators never sets -- so a person promoted
    inside Orpheus was refused its own tables."""
    assert site.get("promoted", SQL) == 200
    assert site.get("promoted", "/orpheus/instances_Company.json") == 200
    assert site.get("promoted", "/orpheus/amendment_trail.json") == 200


def test_the_provider_saying_no_beats_a_row_that_has_not_caught_up(site):
    """The row is re-synced on the person's next Orpheus request, and until
    then a demotion should not be one that does not take."""
    assert site.get("demoted", SQL) == 403
    assert site.get("demoted", "/orpheus/instances_Company.json") == 403


def test_a_signed_in_person_with_no_orpheus_row_gets_nothing(site):
    """Fails closed. Not yet provisioned is the same as not an administrator,
    because the cost of a wrong False is a question to an administrator and the
    cost of a wrong True is the leak."""
    assert site.get("ghost", SQL) == 403
    assert site.get("ghost", "/orpheus/instances_Company.json") == 403


def test_nobody_who_is_not_signed_in_gets_anything(site):
    assert site.get("anon", SQL) == 403
    assert site.get("anon", "/orpheus/entities.json") == 403


# -- the rule only ever narrows ---------------------------------------------

def test_an_administrator_is_exactly_as_before(site):
    """The hook returns None for them, which leaves Datasette's own rules as
    they were -- so this can only ever have made things stricter."""
    for who in ("root", "promoted"):
        assert site.get(who, "/orpheus.json") == 200
        assert site.get(who, "/orpheus/entities.json") == 200


# -- deployment choices -----------------------------------------------------

def test_a_deployment_can_open_a_table_deliberately(tmp_path):
    s = Site(tmp_path, plugin_config={"open_tables": ["instance_index"]})
    try:
        assert s.get("stranger", "/orpheus/instance_index.json") == 200
        # And only that one: opening a table is not opening the database.
        assert s.get("stranger", "/orpheus/instances_Company.json") == 403
        assert s.get("stranger", "/orpheus/entities.json") == 200
    finally:
        s.close()


def test_a_deployment_can_open_a_query_deliberately(tmp_path):
    s = Site(tmp_path, plugin_config={"open_queries": ["rule_concept_precision"]})
    try:
        assert s.get("stranger", "/orpheus/rule_concept_precision.json") == 200
        assert s.get("stranger", "/orpheus/amendment_trail.json") == 403
    finally:
        s.close()


def test_a_table_added_after_the_rule_is_closed_until_somebody_decides(tmp_path):
    """Default deny, on purpose. The list is what is *open*, so a table nobody
    has thought about is not."""
    s = Site(tmp_path, extra_table=True)
    try:
        assert s.get("stranger", "/orpheus/brand_new_table.json") == 403
        assert s.get("promoted", "/orpheus/brand_new_table.json") == 200
    finally:
        s.close()


# -- the rule itself --------------------------------------------------------

def test_only_the_actions_it_has_an_opinion_about_are_guarded():
    assert exposure.is_guarded("view-table")
    assert exposure.is_guarded("view-query")
    assert exposure.is_guarded("execute-sql")
    assert not exposure.is_guarded("view-database")
    assert not exposure.is_guarded("insert-row")
    assert exposure.rules("insert-row", "orpheus") is None


def test_entities_is_always_open_whatever_the_config_says():
    tables, _ = exposure.open_lists({"open_tables": ["documents"]})
    assert "entities" in tables and "documents" in tables
    assert exposure.open_lists({})[0] == ("entities",)
    assert exposure.open_lists(None)[0] == ("entities",)


def test_names_from_config_are_bound_and_never_interpolated():
    """A table called `x' --` is somebody's problem to have created and
    nobody's to inject through."""
    sql, params = exposure.rules("view-table", "orpheus",
                                 open_tables=("entities", "x' -- ; DROP"))
    assert "DROP" not in sql and "x'" not in sql
    assert "x' -- ; DROP" in params.values()


def test_execute_sql_has_no_open_exceptions():
    """Arbitrary SQL cannot be filtered by document, so there is nothing to
    open."""
    sql, params = exposure.rules("execute-sql", "orpheus",
                                 open_tables=("entities", "anything"))
    assert "UNION" not in sql and params["db"] == "orpheus"


def test_an_answer_is_remembered_briefly_and_then_asked_again(tmp_path, monkeypatch):
    """A page makes dozens of permission checks and each is a synchronous read
    inside the event loop; remembering the answer for a second turns that into
    one. It is a second, not a minute, so a demotion is not one that lingers."""
    path = tmp_path / "o.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE actors (actor_id TEXT, idp TEXT, external_id TEXT, "
                 "is_admin INTEGER)")
    conn.execute("INSERT INTO actors VALUES ('a','datasette','x',1)")
    conn.commit()
    exposure.clear_admin_cache()

    clock = [1000.0]
    monkeypatch.setattr(exposure.time, "monotonic", lambda: clock[0])
    assert exposure.row_is_admin(path, "datasette", "x") is True

    conn.execute("UPDATE actors SET is_admin = 0"); conn.commit()
    assert exposure.row_is_admin(path, "datasette", "x") is True      # remembered
    clock[0] += exposure.ADMIN_CACHE_SECONDS + 0.01
    assert exposure.row_is_admin(path, "datasette", "x") is False     # asked again
    conn.close(); exposure.clear_admin_cache()


def test_a_missing_or_unreadable_database_is_not_an_administrator(tmp_path):
    """Fails closed, every way it can fail."""
    exposure.clear_admin_cache()
    assert exposure.row_is_admin(None, "datasette", "x") is False
    assert exposure.row_is_admin(tmp_path / "nope.sqlite", "datasette", "x") is False
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    assert exposure.row_is_admin(empty, "datasette", "x") is False   # no table


def test_the_admin_lookup_cannot_write(tmp_path):
    """A reader that could write would be a second writer, which is the one
    thing this project does not have."""
    path = tmp_path / "o.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE actors (actor_id TEXT, idp TEXT, external_id TEXT, "
                 "is_admin INTEGER)")
    conn.execute("INSERT INTO actors VALUES ('a','datasette','x',1)")
    conn.commit(); conn.close()
    assert exposure.row_is_admin(path, "datasette", "x") is True
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("UPDATE actors SET is_admin = 0")


# -- the half this does not close, recorded so it is not forgotten ----------

@pytest.mark.xfail(strict=True, reason=(
    "KNOWN LEAK, not closed by this change and not a Datasette surface: "
    "GET /entities/<id> returns the filename, document id, instance id, "
    "extracted properties and the quoted excerpt of a document the reader may "
    "not view. Closing it changes what a wiki page *is* when some of its "
    "sources are hidden, which is a design decision. strict=True so that "
    "fixing it fails this test and forces the marker to be removed."))
def test_a_wiki_page_does_not_quote_a_document_the_reader_cannot_see(site):
    import json
    from orpheus import entities
    store = connect(site.facts["path"])
    entities.propose_entities(store)
    entity_id = store.scalar("SELECT entity_id FROM entities")
    store.close()

    page = json.dumps(json.loads(site.body(
        "stranger", f"/-/orpheus/api/entities/{entity_id}")))
    assert "Agreement with Halloran" not in page      # the quoted excerpt
    assert "secret.txt" not in page                   # the filename
