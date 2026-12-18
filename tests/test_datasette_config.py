"""The two YAML files, and why they cannot be one."""

from __future__ import annotations

import asyncio

import pytest

import orpheus.bundle as bundle_mod
from orpheus.datasette_config import (build_config, build_metadata,
                                      instance_union, serve_command,
                                      write_config)

yaml = pytest.importorskip("yaml")


@pytest.fixture
def generated(tmp_path):
    paths = write_config(tmp_path / "datasette.yml")
    return (yaml.safe_load(open(paths["config"])),
            yaml.safe_load(open(paths["metadata"])),
            paths)


def test_both_files_are_parseable(generated):
    config, metadata, _ = generated
    assert isinstance(config, dict) and isinstance(metadata, dict)


def test_canned_queries_live_in_the_config_and_never_in_the_metadata(generated):
    # Datasette 1.0 reads queries from --config only. One left in the metadata
    # file loses its `sql` on the way through and the server dies at startup
    # with KeyError: 'sql'.
    config, metadata, _ = generated
    queries = config["databases"]["orpheus"]["queries"]
    assert queries
    assert all("sql" in q for q in queries.values())
    assert "queries" not in metadata["databases"]["orpheus"]


def test_descriptions_live_in_the_metadata_and_never_in_the_config(generated):
    # The mirror of the rule above: only --metadata reaches the rendered pages,
    # so a description in the config file renders nothing and says nothing.
    config, metadata, _ = generated
    assert metadata["databases"]["orpheus"]["tables"]["documents"]["description"]
    for table in config["databases"]["orpheus"]["tables"].values():
        assert "description" not in table


def test_the_queries_come_from_the_bundle_not_from_the_code(generated):
    config, _, _ = generated
    bundle_query_ids = {q["id"] for q in bundle_mod.queries(bundle_mod.load())}
    assert set(config["databases"]["orpheus"]["queries"]) == bundle_query_ids


def test_a_different_domain_ships_different_questions(tmp_path):
    # The queries were hardcoded once, which meant a domain-neutral engine
    # shipped a fixed set of contract-flavoured questions.
    bundle = bundle_mod.load()
    bundle["queries"] = [{
        "id": "applications_awaiting_decision",
        "display": {"name": "Applications awaiting decision"},
        "returns": {"kind": "table"},
        "definition": {"kind": "sql", "body": "SELECT 1"},
    }]
    config = build_config(bundle)
    assert list(config["databases"]["orpheus"]["queries"]) == \
        ["applications_awaiting_decision"]


def test_the_instance_union_is_expanded_from_the_bundles_tables(generated):
    config, _, _ = generated
    sql = config["databases"]["orpheus"]["queries"][
        "extraction_accuracy_by_confidence"]["sql"]
    assert "{{instanceUnion}}" not in sql
    assert "instances_Contract" in sql and "instances_KeyDate" in sql


def test_the_union_spans_every_managed_table():
    # instance_index deliberately carries no review status -- status lives on
    # the instance row, and copying it into the index would mean two places to
    # keep in step -- so a query grouping by status has to span the tables.
    bundle = bundle_mod.load()
    union = instance_union(bundle)
    for obj in bundle_mod.managed_object_types(bundle):
        assert bundle_mod.table_name(obj) in union


def test_the_title_comes_from_the_bundle_and_a_colon_does_not_break_it(tmp_path):
    bundle = bundle_mod.load()
    bundle.setdefault("metadata", {})["name"] = 'Planning: "core" set'
    metadata = build_metadata(bundle)
    assert "Planning" in metadata["title"]
    path = tmp_path / "m.yml"
    write_config(tmp_path / "d.yml", bundle=bundle, metadata_path=path)
    assert "Planning" in yaml.safe_load(open(path))["title"]


def test_closed_tables_stay_closed(generated):
    config, _, _ = generated
    tables = config["databases"]["orpheus"]["tables"]
    assert tables["actor_tokens"]["allow"] is False
    assert tables["actors"]["allow"] == {"is_admin": 1}
    assert config["allow"] == {"id": "*"}      # no anonymous access at all


def test_the_plugin_is_told_where_to_write_not_where_to_call(generated):
    """No base URL, no token: the plugin is in the process that holds the store.

    The R plugin was an HTTP client and needed both. Carrying them forward would
    have left a config knob that pointed nowhere, and a named secret nobody
    reads.
    """
    config, _, _ = generated
    plugin = config["plugins"]["orpheus-datasette"]
    assert "token" not in plugin and "api_url" not in plugin
    assert plugin["database"] == "orpheus"
    assert plugin["storage_root"] == "storage"


def test_the_config_says_what_actually_guards_datasettes_own_pages(tmp_path):
    """It used to carry a commented-out SQL dump for a `permission_resources_sql`
    plugin that was meant to filter rows. That hook yields (parent, child,
    allow, reason) and cannot, so the comment described something that could
    never have worked -- and a reader trusting it would have believed the
    table browser was filtered when it was wide open."""
    paths = write_config(tmp_path / "datasette.yml")
    text = open(paths["config"]).read()
    assert "open_tables" in text and "open_queries" in text
    assert "raw-access.md" in text
    assert "-- Documents an actor may" not in text     # no dead SQL left behind
    assert ":actor_id" not in text


def test_the_serve_command_is_not_immutable_by_default():
    # --immutable lets SQLite skip the WAL, so a live store reads as empty.
    command = serve_command()
    assert "--immutable" not in command
    assert "--metadata" in command and "--config" in command
    assert "--immutable" in serve_command(immutable=True)


def test_the_wiki_index_is_datasettes_own_table_page(generated):
    """It needs no code. Datasette renders `entities` sortable, searchable,
    faceted and exportable from config alone -- checked by serving it, not
    assumed. Only the page projection and the review actions are worth
    writing."""
    config, _, _ = generated
    entities = config["databases"]["orpheus"]["tables"]["entities"]
    assert entities["facets"] == ["type_id", "status"]
    assert config["databases"]["orpheus"]["tables"]["entity_mentions"]["facets"] \
        == ["basis", "status"]


def test_the_store_never_grants_execute_write_sql():
    # The invariant the whole design rests on is that nothing writes except
    # through orpheus core functions. A direct INSERT skips alignment,
    # provenance, the audit trail and the human/machine source split, and
    # leaves rows nothing downstream can tell apart from reviewed ones.
    bundle = bundle_mod.load()
    config = build_config(bundle, database_name="store", storage_root="s")
    assert config["databases"]["store"]["permissions"]["execute-write-sql"] is False


def test_the_write_denial_holds_even_for_root(tmp_path):
    # Datasette withholds this permission by default, but `--root` grants
    # everything the defaults withhold. An explicit deny is what survives that,
    # and it is the difference between a default and a decision.
    from datasette.app import Datasette
    from datasette.resources import DatabaseResource
    from orpheus.store import connect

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

    # asyncio.run rather than a pytest-asyncio dependency, matching
    # tests/test_datasette_plugin.py.
    async def check():
        datasette = Datasette([str(db)], config=config)
        datasette.root_enabled = True
        await datasette.invoke_startup()
        resource = DatabaseResource(database="store")
        writes = {actor["id"]: await datasette.allowed(
                      action="execute-write-sql", resource=resource, actor=actor)
                  for actor in ({"id": "alice"}, {"id": "root"})}
        reads = await datasette.allowed(
            action="execute-sql", resource=resource, actor={"id": "alice"})
        return writes, reads

    writes, reads = asyncio.run(check())
    for who, allowed in writes.items():
        assert not allowed, f"{who} must not be able to write around the core"

    # Reading is a different question and stays open: browsing the tables in
    # Datasette is how a person sees source, confidence and status for
    # themselves, which is the opposite of the problem above.
    assert reads


# -- the key that lets Datasette save secrets -------------------------------

def test_the_config_names_an_encryption_key_and_creates_it(tmp_path):
    import yaml
    from orpheus.datasette_config import write_config
    paths = write_config(tmp_path / "c" / "datasette.yml")
    key = tmp_path / "c" / "secrets.key"
    assert key.exists() and (key.stat().st_mode & 0o777) == 0o600
    text = key.read_text().strip()
    assert len(text) == 44 and text.endswith("=")          # a Fernet key
    config = yaml.safe_load(open(paths["config"]))
    assert config["plugins"]["datasette-secrets"]["encryption-key"] == {"$file": str(key.resolve())}


def test_regenerating_the_config_keeps_the_same_key(tmp_path):
    from orpheus.datasette_config import write_config
    write_config(tmp_path / "datasette.yml")
    first = (tmp_path / "secrets.key").read_text()
    write_config(tmp_path / "datasette.yml")
    assert (tmp_path / "secrets.key").read_text() == first


def test_the_generated_key_is_accepted_by_fernet(tmp_path):
    cryptography = pytest.importorskip("cryptography.fernet")
    from orpheus.datasette_config import write_config
    write_config(tmp_path / "datasette.yml")
    f = cryptography.Fernet((tmp_path / "secrets.key").read_text().strip().encode())
    assert f.decrypt(f.encrypt(b"sk-test")) == b"sk-test"
