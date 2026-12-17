"""Who Bluesky sign-in lets in, and what the chat is handed."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

import orpheus.bundle as bundle_mod
from orpheus.datasette_config import build_config
from orpheus.store import connect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins"))
datasette_app = pytest.importorskip("datasette.app")

DID = "did:plc:ewvi7nxzyoun6zhxrhs64oiz"


def serve(tmp_path, allow=None, **settings):
    db = tmp_path / "store.sqlite"
    store = connect(db)
    bundle = bundle_mod.load()
    bundle_mod.register(store, bundle)
    bundle_mod.apply_schema(store, bundle)
    for key, value in settings.items():
        store.set_setting(key, value, None)
    store.conn.commit()
    store.close()
    config = build_config(bundle, database_name="store", storage_root="s")
    if allow:
        config["plugins"]["orpheus-datasette"]["bluesky_allow"] = allow
    ds = datasette_app.Datasette([str(db)], config=config,
                                 plugins_dir=str(ROOT / "plugins"))
    asyncio.run(ds.invoke_startup())
    return ds


def who(ds, actor):
    async def ask():
        cookie = {"ds_actor": ds.client.actor_cookie(actor)}
        return (await ds.client.get("/-/actor.json", cookies=cookie)).json()
    return asyncio.run(ask())


def test_a_bluesky_account_nobody_invited_is_not_signed_in(tmp_path):
    ds = serve(tmp_path)
    assert not (who(ds, {"id": DID}).get("actor"))


def test_an_invited_bluesky_account_is(tmp_path):
    ds = serve(tmp_path, allow=[DID])
    assert who(ds, {"id": DID})["actor"]["id"] == DID


@pytest.mark.parametrize("setting, trimmed", [("essential", True), ("all", False)])
def test_the_chat_is_given_the_tools_settings_says(tmp_path, setting, trimmed):
    pytest.importorskip("datasette_agent")
    from datasette_agent.tools import get_agent_tools
    ds = serve(tmp_path, chat_tools=setting)
    names = {tool.name for tool in asyncio.run(get_agent_tools(ds))}
    assert {"orpheus_record", "sql_query"} <= names
    assert ("save_query" not in names) is trimmed
    assert ("orpheus_decide_ontology_candidate" not in names) is trimmed


@pytest.mark.parametrize("action", [
    "insert-row", "update-row", "delete-row", "alter-table", "drop-table"])
def test_datasettes_own_editor_cannot_change_the_store_even_as_root(tmp_path, action):
    # Denying execute-write-sql is not enough: the row editor and the JSON write
    # API have permissions of their own, and --root holds all of them.
    from datasette.resources import TableResource
    ds = serve(tmp_path)
    ds.root_enabled = True
    assert not asyncio.run(ds.allowed(
        action=action, resource=TableResource("store", "documents"),
        actor={"id": "root"}))
