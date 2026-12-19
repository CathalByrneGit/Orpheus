"""The Orpheus tool pack for datasette-agent.

These run the tool functions against a real store on a real Datasette, because
the thing worth testing is not that they return JSON — it is that the review
state and the provenance survive into the payload. A tool that answered like
`sql_query` would pass a shape check and fail the only requirement it has.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

import orpheus.bundle as bundle_mod
from orpheus.datasette_config import build_config
from orpheus.store import connect

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
datasette_app = pytest.importorskip("datasette.app")
agent = pytest.importorskip("orpheus_agent")


@pytest.fixture
def served(tmp_path):
    db = tmp_path / "store.sqlite"
    store = connect(db)
    store.insert("actors", {"actor_id": "act_a", "display_name": "Ada",
                            "is_admin": 1, "created_at": "2026-01-01T00:00:00Z"})
    bundle = bundle_mod.load()
    bundle_mod.register(store, bundle, actor_id="act_a")
    bundle_mod.apply_schema(store, bundle)
    store.execute(
        "INSERT INTO documents (document_id, filename, file_hash, byte_size,"
        " n_pages, date_added, created_by, visibility, review_status)"
        " VALUES ('doc_1','contract.txt','h1',100,1,datetime('now'),'act_a',"
        "'private','unreviewed')")
    text = "Ardmore Digital Ltd of 12 Ushers Quay is the supplier."
    store.execute(
        "INSERT INTO document_pages (document_id, page_no, text, text_source,"
        " char_count) VALUES ('doc_1',1,?,'text',?)", (text, len(text)))
    store.execute(
        "INSERT INTO instance_index (instance_id, type_id, table_name,"
        " document_id, created_at) VALUES ('inst_1','Company',"
        "'instances_Company','doc_1','2026-01-01T00:00:00Z')")
    # naive_key strips the legal suffix, so it is 'ardmore digital', not the
    # lowercased name. unextracted_mentions matches on it.
    store.execute(
        "INSERT INTO instances_Company (instance_id, document_id, name,"
        " naive_key, address, source, confidence, status, created_at) VALUES"
        " ('inst_1','doc_1','Ardmore Digital Ltd','ardmore digital',"
        "'12 Ushers Quay','ai_cloud',1.0,'unconfirmed','2026-01-01T00:00:00Z')")
    store.execute(
        "INSERT INTO provenance (provenance_id, instance_id, document_id,"
        " source_label, source, page_no, excerpt, confidence, alignment,"
        " created_at) VALUES ('p1','inst_1','doc_1','engine','ai_cloud',1,"
        "'Ardmore Digital Ltd of 12 Ushers Quay',1.0,'match_exact',"
        "'2026-01-01T00:00:00Z')")
    store.conn.commit()
    from orpheus import search as search_mod
    if search_mod.available():
        search_mod.enable_search(store)
        store.conn.commit()
    config = build_config(bundle, database_name="store", storage_root="s")
    store.close()

    datasette = datasette_app.Datasette([str(db)], config=config)
    asyncio.run(datasette.invoke_startup())
    return datasette


#: An administrator, as the provider says so. The tools now answer for the
#: person asking, and an unknown person sees nothing -- so the ordinary tests are
#: run by somebody who may see everything, and the permission tests by somebody
#: who may not (`STRANGER`).
ADMIN = {"id": "act_a", "is_admin": True}
STRANGER = {"id": "stranger"}


def call(fn, datasette, who=ADMIN, **kwargs):
    return json.loads(asyncio.run(fn(datasette, who, **kwargs)))


# -- the review state has to survive into the payload ------------------------

def test_a_lookup_distinguishes_absent_from_unextracted(served):
    result = call(agent.find_entity, served, query="Ardmore Digital Ltd")
    assert "documents_naming_it_with_no_extraction" in result
    assert {"filename": "contract.txt", "document_id": "doc_1"} \
        in result["documents_already_carrying_it"]
    assert "not 'absent'" in result["reading"]


def test_a_partial_name_matches_pages_but_not_the_extraction_check(served):
    # Two different matchers in one payload: pages are found by substring, and
    # the extraction check by a normalised whole name. A half-name therefore
    # finds no extraction even where one exists, which the caveat has to own —
    # otherwise it reads as "the extractor missed this".
    result = call(agent.find_entity, served, query="Ardmore")
    assert result["documents_already_carrying_it"] == []
    assert "neither is entity resolution" in result["caveat"]


def test_a_name_the_extractor_never_saw_is_reported_as_such(served):
    result = call(agent.find_entity, served, query="Ushers")
    # The phrase is in the document and no instance carries it, which is the
    # case orpheus_record exists for.
    assert result["documents_naming_it_with_no_extraction"]
    assert not result["documents_already_carrying_it"]


def test_the_page_payload_carries_status_and_provenance(served):
    from orpheus import entities as entities_mod

    def make(conn):
        from orpheus.store import Store
        store = Store.adopt(conn, path=None, owns_transaction=False)
        entity_id = entities_mod.create_entity(
            store, "Company", "Ardmore Digital Ltd", actor_id="act_a")
        entities_mod.link_mention(store, entity_id, "inst_1",
                                  actor_id="act_a", basis="naive_key")
        return entity_id

    database = served.get_database("store")
    entity_id = asyncio.run(database.execute_write_fn(make))

    result = call(agent.entity_page, served, entity_id=entity_id)
    blob = json.dumps(result)
    assert "unconfirmed" in blob, \
        "an answer written without the review state is the failure this exists to stop"
    assert "12 Ushers Quay" in blob
    assert "match_exact" in blob or "provenance" in blob
    assert "unconfirmed extraction" in result["reading"]


def test_every_tool_tells_the_model_not_to_use_raw_sql(served):
    tools = agent._tools() if agent.AgentTool is not None else []
    if not tools:
        pytest.skip("datasette-agent is not installed")
    # Tools that answer a question about the corpus carry the steer. The ones
    # that act on it -- record, settle -- are not alternatives to a query, and
    # needs_review is a report with no SQL equivalent worth writing.
    acts = ("orpheus_record", "orpheus_settle_suggestion", "orpheus_needs_review",
            "orpheus_record_comparison", "orpheus_reject_register_row",
            "orpheus_decide_ontology_candidate", "orpheus_make_page")
    lookups = [t for t in tools
               if t.name.startswith("orpheus_") and t.name not in acts]
    assert lookups
    for tool in lookups:
        assert "instead of sql_query" in tool.description


def test_the_hook_registers_nothing_when_the_extra_is_absent(monkeypatch, served):
    # The plugin's own pages must keep working without datasette-agent, which
    # is the normal install.
    monkeypatch.setattr(agent, "AgentTool", None)
    assert agent.register_agent_tools(served) == []


def test_a_missing_search_index_is_reported_rather_than_thrown(tmp_path):
    # The index is optional, and without it "the extractor missed this" cannot
    # be told apart from "no document says it" — opposite replies, so the tool
    # says it cannot tell rather than guessing or crashing inside a chat.
    from orpheus import search as search_mod

    db = tmp_path / "store.sqlite"
    store = connect(db)
    store.insert("actors", {"actor_id": "act_a", "display_name": "Ada",
                            "is_admin": 1, "created_at": "2026-01-01T00:00:00Z"})
    bundle = bundle_mod.load()
    bundle_mod.register(store, bundle, actor_id="act_a")
    bundle_mod.apply_schema(store, bundle)
    store.conn.commit()
    config = build_config(bundle, database_name="store", storage_root="s")
    store.close()

    datasette = datasette_app.Datasette([str(db)], config=config)
    asyncio.run(datasette.invoke_startup())

    result = call(agent.find_entity, datasette, query="Anybody")
    assert result["documents_naming_it_with_no_extraction"] is None
    assert "do not report either" in result["caveat"]


def test_the_reading_page_only_offers_a_chat_that_can_answer(served):
    pytest.importorskip("datasette_agent")
    import orpheus_datasette as plugin

    served.root_enabled = True
    root = {"id": "root"}

    def offered(actor, configured):
        return asyncio.run(plugin._agent_available(
            served, actor, {"local_model_configured": configured}))

    assert not offered(root, False), "no model chosen in Settings"
    assert not offered(STRANGER, True), "not allowed to use the agent"
    assert offered(root, True)


def test_the_passage_tool_says_a_suggestion_is_not_an_extraction(served):
    result = call(agent.passage, served, document_id="doc_1", page_no=1)
    assert "Ardmore Digital Ltd" in json.dumps(result)
    assert "not an extraction" in result["reading"]


def test_a_decision_is_attributed_to_an_orpheus_actor(served):
    # Datasette answers "who is this" in its own terms: under --root that is
    # the literal string "root", which is nobody here. Writing it into
    # decided_by attributed a decision to an actor that does not exist, and it
    # went in quietly because Datasette does not switch foreign keys on, so the
    # reference the schema declares was never checked. Found by clicking a
    # card in a live conversation and then reading the row it wrote.
    resolved = asyncio.run(agent._actor_id(served, {"id": "root"}))

    assert resolved and resolved.startswith("act_"), \
        f"expected an Orpheus actor id, got {resolved!r}"
    assert served.get_database("store")  # the resolution needs the database

    rows = asyncio.run(served.get_database("store").execute(
        "SELECT actor_id FROM actors WHERE actor_id = ?", [resolved]))
    assert rows.first(), "decided_by must name a row that exists"


def test_no_signed_in_identity_yields_no_actor(served):
    assert asyncio.run(agent._actor_id(served, None)) is None
    assert asyncio.run(agent._actor_id(served, {})) is None


# -- comparing two pages -----------------------------------------------------

@pytest.fixture
def two_pages(served):
    """Two Company pages carrying one distinctive address between them."""
    db = list(served.databases.values())[-1]
    store = connect(db.path, force_lock=True, migrate=False)
    try:
        store.execute(
            "INSERT INTO instance_index (instance_id, type_id, table_name,"
            " document_id, created_at) VALUES ('inst_2','Company',"
            "'instances_Company','doc_1','2026-01-01T00:00:00Z')")
        store.execute(
            "INSERT INTO instances_Company (instance_id, document_id, name,"
            " naive_key, address, source, confidence, status, created_at) VALUES"
            " ('inst_2','doc_1','Ardmore Digital Limited','ardmore digital',"
            "'12 Ushers Quay','ai_cloud',1.0,'unconfirmed','2026-01-01T00:00:00Z')")
        for entity_id, name, instance_id in (
                ("ent_a", "Ardmore Digital Ltd", "inst_1"),
                ("ent_b", "Ardmore Digital Limited", "inst_2")):
            store.execute(
                "INSERT INTO entities (entity_id, type_id, canonical_name,"
                " naive_key, source, confidence, status, created_at) VALUES"
                " (?,'Company',?,'ardmore digital','ai_local',0.7,"
                "'unconfirmed',datetime('now'))", (entity_id, name))
            store.execute(
                "INSERT INTO entity_mentions (entity_id, instance_id,"
                " document_id, basis, confidence, status, linked_at) VALUES"
                " (?,?, 'doc_1','naive_key',0.7,'unconfirmed',datetime('now'))",
                (entity_id, instance_id))
        store.conn.commit()
    finally:
        store.close()
    return served


def test_the_comparison_tool_hands_over_evidence_and_no_verdict(two_pages):
    result = call(agent.compare_pages, two_pages,
                  entity_id="ent_a", other_entity_id="ent_b")
    assert "verdict" not in result["evidence"]
    address = next(r for r in result["evidence"]["shared_attributes"]
                   if r["property"] == "address")
    assert address["value"] == "12 Ushers Quay"
    assert address["n_pages_sharing"] == 2
    # The two things a model reading this gets wrong on its own.
    assert "n_pages_sharing" in result["reading"]
    assert "same document is not evidence" in result["reading"]
    assert "a person does that" in result["reading"]


def test_it_says_when_somebody_has_already_looked(two_pages):
    call(agent.record_comparison, two_pages, context=_Answer(True), entity_id="ent_a",
         other_entity_id="ent_b", status="different",
         rationale="Different registered numbers in the 2019 filing.")

    result = call(agent.compare_pages, two_pages,
                  entity_id="ent_a", other_entity_id="ent_b")
    assert result["already_reviewed"]["status"] == "different"
    assert result["already_reviewed"]["stale"] is False


def test_recording_a_comparison_never_merges(two_pages):
    result = call(agent.record_comparison, two_pages, context=_Answer(True), entity_id="ent_a",
                  other_entity_id="ent_b", status="same",
                  rationale="Same company, same address.")
    assert result["recorded"]["status"] == "same"
    assert "does not merge" in result["reading"]

    db = list(two_pages.databases.values())[-1]
    store = connect(db.path, force_lock=True, migrate=False)
    try:
        assert store.scalar("SELECT merged_into FROM entities "
                            "WHERE entity_id = 'ent_b'") is None
    finally:
        store.close()


def test_recording_a_comparison_is_the_curators_where_a_domain_has_them(two_pages):
    from orpheus import domains
    from orpheus.visibility import Reader

    db = list(two_pages.databases.values())[-1]
    store = connect(db.path, force_lock=True, migrate=False)
    try:
        store.insert("actors", {"actor_id": "act_c", "display_name": "Cy",
                                "is_admin": 0, "created_at": "2026-01-01T00:00:00Z"})
        finance = domains.create_domain(store, "Finance", "act_a")
        domains.assign_type(store, finance, "Company", "act_a")
        check = agent._curates_pages("ent_a", "ent_b")
        cy = {"actor_id": "act_c", "is_admin": False}
        # Open until somebody is made responsible.
        check(store, Reader(store, cy), cy)
        domains.add_curator(store, finance, "act_a", "act_a")
        from orpheus.utils import PermissionDenied
        with pytest.raises(PermissionDenied, match="Ada"):
            check(store, Reader(store, cy), cy)
        check(store, Reader(store, ADMIN), {"actor_id": "act_a", "is_admin": False})
        check(store, Reader(store, cy), {"actor_id": "act_x", "is_admin": True})
    finally:
        store.close()


def test_a_status_the_vocabulary_does_not_have_is_refused(two_pages):
    result = call(agent.record_comparison, two_pages, context=_Answer(True), entity_id="ent_a",
                  other_entity_id="ent_b", status="probably",
                  rationale="a hunch")
    # Said back rather than raised, so the model can correct it instead of the
    # conversation ending.
    assert result["recorded"] is False
    assert "same, different, unsure" in result["refused"]


# -- the tools answer for the person asking ---------------------------------
#
# They call core functions directly and never went through `api.handle`, so none
# of its per-document checks applied: a person the API refused could ask the
# model for the same page. Each tool is asked here, as somebody who may not see
# `doc_1`, for what it holds.

PRIVATE = ["Ardmore", "contract.txt", "doc_1", "inst_1", "12 Ushers Quay"]


@pytest.fixture
def paged(served):
    """`served`, with the company on a wiki page, and that page's id."""
    from orpheus import entities
    store = connect(served.get_database("store").path)
    entities.propose_entities(store)
    store.conn.commit()
    entity_id = store.scalar("SELECT entity_id FROM entities")
    store.close()
    return served, entity_id


def _says_nothing_private(result, asked=()):
    text = json.dumps(result)
    for echoed in asked:                  # an id the caller typed may come back
        text = text.replace(str(echoed), "")
    leaked = [t for t in PRIVATE if t in text]
    assert not leaked, f"a stranger was told {leaked}: {text[:300]}"


def test_an_administrator_can_still_read_the_page(paged):
    served, entity_id = paged
    page = call(agent.entity_page, served, entity_id=entity_id)
    assert "Ardmore" in json.dumps(page)               # the control: not a 404 machine


@pytest.mark.parametrize("tool,kwargs", [
    ("entity_page", {"entity_id": "{e}"}),
    ("connections", {"entity_id": "{e}"}),
    ("corroboration_for", {"entity_id": "{e}"}),
    ("compare_pages", {"entity_id": "{e}", "other_entity_id": "{e}"}),
    ("passage", {"document_id": "doc_1", "page_no": 1}),
    ("needs_review", {}),
    ("review_ontology", {}),
])
def test_a_stranger_is_refused_by_every_reading_tool(paged, tool, kwargs):
    served, entity_id = paged
    kwargs = {k: (entity_id if v == "{e}" else v) for k, v in kwargs.items()}
    result = call(getattr(agent, tool), served, who=STRANGER, **kwargs)
    assert "error" in result, result
    _says_nothing_private(result, asked=kwargs.values())


def test_a_stranger_finding_a_name_learns_nothing_about_where_it_is(paged):
    served, _ = paged
    result = call(agent.find_entity, served, who=STRANGER,
                  query="Ardmore Digital Ltd")
    assert result["pages"] == []
    assert not result.get("documents_already_carrying_it")
    assert not result.get("documents_naming_it_with_no_extraction")
    _says_nothing_private(result, asked=["Ardmore Digital Ltd"])


def test_a_stranger_cannot_offer_or_read_through_the_companion(paged):
    served, _ = paged
    read = call(agent.read_page, served, who=STRANGER,
                document_id="doc_1", page_no=1)
    assert "error" in read
    _says_nothing_private(read, asked=["doc_1"])


def test_a_person_who_may_see_the_document_is_served(paged):
    """The other half: the filter is about the person, not a blanket refusal."""
    served, entity_id = paged
    store = connect(served.get_database("store").path)
    store.execute("UPDATE documents SET visibility = 'link-view' "
                  "WHERE document_id = 'doc_1'")
    store.conn.commit()
    store.close()
    page = call(agent.entity_page, served, who=STRANGER, entity_id=entity_id)
    assert "Ardmore" in json.dumps(page)


# -- nothing is decided without the person saying yes ------------------------

class _Answer:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def ask_user(self, question, **_):
        self.asked.append(question)
        return self.answer


@pytest.mark.parametrize("fn, kwargs", [
    ("reject_register_row", {"register_id": "reg_x", "row_no": 1, "note": "typo"}),
    ("decide_ontology_candidate", {"candidate_id": "cand_x", "decision": "accepted"}),
])
def test_declining_stops_the_write_before_it_starts(served, monkeypatch, fn, kwargs):
    async def never(*_):
        raise AssertionError("wrote after the person said no")

    monkeypatch.setattr(agent, "_write", never)
    context = _Answer(False)
    result = call(getattr(agent, fn), served, context=context, **kwargs)
    assert context.asked and result["declined"] is True


def test_raw_write_sql_is_denied_even_to_root(served):
    from datasette.resources import DatabaseResource
    served.root_enabled = True
    assert not asyncio.run(served.allowed(
        action="execute-write-sql", resource=DatabaseResource("store"),
        actor={"id": "root"}))


def test_declining_a_comparison_records_nothing(two_pages, monkeypatch):
    async def never(*_):
        raise AssertionError("wrote after the person said no")

    monkeypatch.setattr(agent, "_write", never)
    context = _Answer(False)
    result = call(agent.record_comparison, two_pages, context=context,
                  entity_id="ent_a", other_entity_id="ent_b",
                  status="same", rationale="same address")
    assert context.asked and result["declined"] is True


# -- which model the chat and extraction get -----------------------------------

def _models_plugin():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "plugins" / "orpheus_models.py"
    spec = importlib.util.spec_from_file_location("orpheus_models_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Served:
    def plugin_config(self, _):
        return {"database": "store"}

    def get_database(self, _):
        return object()


def test_the_chat_sees_only_local_models_until_off_premise_is_allowed(monkeypatch):
    from types import SimpleNamespace
    models = [SimpleNamespace(model_id=i) for i in
              ("gpt-5", "llama-server/gemma", "llama-server/qwen")]
    plugin = _models_plugin()
    monkeypatch.setattr(plugin, "_setting", lambda ds, key, default: "on")
    monkeypatch.setattr(plugin, "_offsite_allowed", lambda ds: False)
    kept = plugin.llm_filter_models(_Served(), models, "agent")
    assert [m.model_id for m in kept] == ["llama-server/gemma", "llama-server/qwen"]
    monkeypatch.setattr(plugin, "_offsite_allowed", lambda ds: True)
    assert plugin.llm_filter_models(_Served(), models, "agent") is None
    # Reading documents is not filtered here; the cloud gate decides.
    assert plugin.llm_filter_models(_Served(), models, "orpheus") is None
    assert plugin.llm_filter_models(_Served(), models, "enrichments") is None
    # AI off in Settings: neither job is offered anything.
    monkeypatch.setattr(plugin, "_setting", lambda ds, key, default: "off")
    assert plugin.llm_filter_models(_Served(), models, "agent") == []
    assert plugin.llm_filter_models(_Served(), models, "orpheus") == []


@pytest.mark.parametrize("config, expected", [
    ({}, "llama-server/gemma"),
    ({"default_model": "llama-server/qwen"}, "llama-server/qwen"),
    ({"default_model": "gpt-5"}, "llama-server/gemma"),
    ({"default_model": "llama-server/gemma",
      "purposes": {"orpheus": {"model": "llama-server/qwen"}}}, "llama-server/qwen"),
])
def test_the_model_is_the_one_chosen_for_the_job(monkeypatch, config, expected):
    web_config = pytest.importorskip("datasette_llm.web_config")
    plugin = _models_plugin()
    monkeypatch.setattr(web_config, "effective_config", lambda _: config)
    monkeypatch.setattr(plugin, "_enabled",
                        lambda: ["llama-server/gemma", "llama-server/qwen"])
    assert plugin.pick(_Served(), "orpheus") == expected




# -- ranking by authority ----------------------------------------------------

def test_a_found_page_says_how_far_to_rely_on_it_and_why(paged):
    served, entity_id = paged
    result = call(agent.find_entity, served, query="Ardmore")
    page = next(p for p in result["pages"] if p["entity_id"] == entity_id)
    # One unconfirmed extraction from one document: the honest label, with the
    # reason, and the page's own status alongside it rather than replaced by it.
    assert page["authority"] == "single-source"
    assert page["page_status"] == "unconfirmed"
    assert page["n_documents"] == 1 and page["disputed"] is False
    assert page["why"] and "one document" in page["why"][0]
    assert "A high rank is not a confirmation" in result["reading"]


def test_a_stranger_gets_no_ranking_for_a_page_they_cannot_see(paged):
    served, _ = paged
    result = call(agent.find_entity, served, who=STRANGER, query="Ardmore")
    assert result["pages"] == []
    _says_nothing_private(result, asked=["Ardmore"])


@pytest.mark.parametrize("config, expected", [
    ({}, None),
    ({"default_model": "gpt-5"}, "gpt-5"),       # the page's own default is a choice
    ({"default_model": "gpt-5", "purposes": {"orpheus": {"model": "a/b"}}}, "a/b"),
    ({"purposes": {"orpheus": {"model": "openrouter/x/y"}}}, "openrouter/x/y"),
    ({"purposes": {"agent": {"model": "gpt-5"}}}, None),
])
def test_the_jobs_own_pick_or_the_pages_default_counts(monkeypatch, config, expected):
    web_config = pytest.importorskip("datasette_llm.web_config")
    plugin = _models_plugin()
    monkeypatch.setattr(web_config, "effective_config", lambda _: config)
    assert plugin.chosen(_Served()) == expected



def test_the_secret_list_is_built_once_not_per_lookup():
    import asyncio
    datasette_secrets = pytest.importorskip("datasette_secrets")
    plugin = _models_plugin()
    calls = []
    real = datasette_secrets.get_secrets

    async def slow(datasette):
        calls.append(1)
        return ["a"]

    datasette_secrets.get_secrets = slow
    undo = plugin.cache_secret_list(ttl=60)
    try:
        async def run():
            return [await datasette_secrets.get_secrets(first) for _ in range(50)]

        first, second = object(), object()
        results = asyncio.run(run())
        assert len(calls) == 1 and all(r == ["a"] for r in results)
        asyncio.run(datasette_secrets.get_secrets(second))       # another instance is separate
        assert len(calls) == 2
    finally:
        undo()
        datasette_secrets.get_secrets = real


def test_the_overview_says_plainly_what_is_and_is_not_there(served):
    result = call(agent.overview, served)
    assert result["documents"] >= 1
    assert "document(s)" in result["summary"] and "wiki" in result["summary"]
    assert "instances_<Type>" in result["reading"]            # the join path is spelled out


def test_listing_items_returns_the_shape_an_answer_needs(served):
    result = call(agent.list_items, served)
    assert set(result) >= {"items", "n_total", "n_distinct_names", "reading"}
    assert "count distinct names" in result["reading"]
    for row in result["items"]:
        assert {"name", "status", "quote", "filename", "has_page"} <= set(row)


def test_a_lookup_also_reports_recorded_items_with_no_page(served):
    result = call(agent.find_entity, served, query="Ardmore")
    assert "recorded_items" in result and "never 'absent'" in result["reading"]


def test_the_page_text_can_be_left_out_of_the_passage(served):
    full = call(agent.passage, served, document_id="doc_1", page_no=1)
    lean = call(agent.passage, served, document_id="doc_1", page_no=1,
                include_text=False, status="offered")
    assert full["passage"]["text"] and lean["passage"]["text"] is None
