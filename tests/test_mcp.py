"""Orpheus over MCP: what an agent elsewhere can read, suggest and complain about.

The tool functions are plain Python over a `Client`, so most of this runs them
against the real API with a client that behaves like HTTP (a failure status
becomes a `ToolFailed`). What is being pinned down:

- the agent sees only what its actor may see, and a refusal never confirms that
  something exists;
- a page it proposes is *unconfirmed*, from a model, and waits for a person;
- feedback reaches the curators of the page and nobody else, and changes nothing;
- there is no tool that confirms, rejects, edits or deletes;
- the token is never put in a URL, and the optional SDK is optional.
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import orpheus.bundle as bundle_mod
from orpheus import domains as dom, insights, mcp_server as mcp
from orpheus.api import handle
from orpheus.auth import create_actor, create_token
from orpheus.entities import create_entity


class LocalClient:
    """The real API, called the way HTTP would: strings in, failures raised."""

    def __init__(self, store, token):
        self.store, self.token = store, token

    def request(self, method, path, body=None):
        body = {k: str(v) for k, v in (body or {}).items() if v is not None} \
            if method == "GET" else dict(body or {})
        status, payload = handle(self.store, method, path, body, token=self.token)
        if status >= 400:
            raise mcp.ToolFailed(payload["error"]["message"])
        return payload


@pytest.fixture
def world(store):
    people = {
        "admin": create_actor(store, "Admin", actor_id="act_admin", is_admin=True),
        "ada": create_actor(store, "Ada", actor_id="act_ada"),
        "agent": create_actor(store, "Agent", actor_id="act_agent"),
        "other": create_actor(store, "Other", actor_id="act_other"),
    }
    tokens = {n: create_token(store, a)["token"] for n, a in people.items()}
    bundle_mod.register(store, bundle_mod.load(), actor_id=people["admin"])
    bundle_mod.apply_schema(store, bundle_mod.load())
    finance = dom.create_domain(store, "Finance", "act_admin")
    dom.assign_type(store, finance, "Company", "act_admin")
    dom.add_curator(store, finance, "act_ada", "act_admin")

    store.execute(
        "INSERT INTO documents (document_id, filename, file_hash, byte_size, n_pages,"
        " date_added, created_by, visibility, review_status) VALUES "
        "('d1','d1.pdf','h1',1,1,datetime('now'),'act_admin','link-view','unreviewed'),"
        "('dp','dp.pdf','hp',1,1,datetime('now'),'act_admin','private','unreviewed')")

    def mention(entity_id, document_id):
        instance = f"i_{entity_id}_{document_id}"
        store.execute(
            "INSERT INTO instances_Company (instance_id, document_id, name, naive_key,"
            " source, confidence, status, created_at) VALUES "
            "(?,?,'x','x','ai_local',0.9,'confirmed',datetime('now'))",
            (instance, document_id))
        store.execute(
            "INSERT INTO instance_index (instance_id, type_id, table_name, document_id,"
            " created_at) VALUES (?,'Company','instances_Company',?,datetime('now'))",
            (instance, document_id))
        store.execute(
            "INSERT INTO entity_mentions (entity_id, instance_id, document_id, basis,"
            " confidence, status, linked_at, linked_by) VALUES "
            "(?,?,?,'human',1.0,'confirmed',datetime('now'),'act_admin')",
            (entity_id, instance, document_id))

    acme = create_entity(store, "Company", "Acme Ltd", actor_id="act_admin",
                         status="confirmed")
    mention(acme, "d1")
    secret = create_entity(store, "Company", "Hidden Holdings", actor_id="act_admin",
                           status="confirmed")
    mention(secret, "dp")
    store.conn.commit()

    def client(who):
        return LocalClient(store, tokens[who])

    return store, client, {"acme": acme, "secret": secret, "finance": finance}


# -- reading ---------------------------------------------------------------

def test_a_search_ranks_by_authority_and_says_why(world):
    store, client, ids = world
    create_entity(store, "Company", "Acme Single", actor_id="act_admin")
    store.conn.commit()
    got = mcp.search_pages(client("agent"), "acme")
    assert [p["name"] for p in got["pages"]][0] == "Acme Ltd"
    top = got["pages"][0]
    assert top["authority"] == "curated" and top["why"] and top["status"] == "confirmed"
    assert "not a confirmation" in got["reading"] or "is not a" in got["reading"]


def test_a_search_that_finds_nothing_is_noted_and_does_not_say_the_fact_is_false(world):
    store, client, _ = world
    got = mcp.search_pages(client("agent"), "quarterly rebate terms")
    assert got["pages"] == [] and "not the same as the fact being false" in got["note"]
    mcp.search_pages(client("agent"), "quarterly rebate terms")
    miss = insights.misses(store)
    assert len(miss) == 1 and miss[0]["n"] == 2


def test_the_agent_is_not_told_about_pages_it_may_not_see(world):
    store, client, ids = world
    assert mcp.search_pages(client("agent"), "hidden")["pages"] == []
    with pytest.raises(mcp.ToolFailed) as refused:
        mcp.get_page(client("agent"), ids["secret"])
    # The same answer as a page that does not exist.
    with pytest.raises(mcp.ToolFailed) as absent:
        mcp.get_page(client("agent"), "ent_nope")
    assert str(refused.value).replace(ids["secret"], "X") == \
        str(absent.value).replace("ent_nope", "X")
    assert "Hidden" not in str(refused.value)


def test_a_page_carries_its_sources_and_how_far_to_rely_on_it(world):
    store, client, ids = world
    got = mcp.get_page(client("agent"), ids["acme"])
    assert got["page"]["authority"]["level"] == "curated"
    assert got["page"]["entity"]["status"] == "confirmed"


def test_connections_respects_visibility(world):
    store, client, ids = world
    assert mcp.connections(client("agent"), ids["acme"], depth=1)
    with pytest.raises(mcp.ToolFailed):
        mcp.connections(client("agent"), ids["secret"])


def test_a_page_id_cannot_smuggle_a_path(world):
    _, client, _ = world
    for bad in ("", "  ", "ent_1/../x", "a/b"):
        with pytest.raises(mcp.ToolFailed):
            mcp.get_page(client("agent"), bad)


def test_an_empty_search_is_refused_not_run(world):
    _, client, _ = world
    with pytest.raises(mcp.ToolFailed):
        mcp.search_pages(client("agent"), "   ")


# -- proposing -------------------------------------------------------------

def test_a_proposed_page_is_unconfirmed_and_attributed_to_the_agent(world):
    store, client, _ = world
    got = mcp.propose_page(client("agent"), "Company", "Rebate Co",
                           "Mentioned in a chat about rebates.")
    assert got["created"] and got["status"] == "unconfirmed"
    row = store.one("SELECT * FROM entities WHERE entity_id = ?", (got["entity_id"],))
    assert row["status"] == "unconfirmed" and row["source"] == "ai_cloud"
    assert row["created_by"] == "act_agent"
    assert "do not present it as one" in got["reading"]


def test_a_proposed_page_waits_in_the_curators_queue(world):
    store, client, _ = world
    got = mcp.propose_page(client("agent"), "Company", "Rebate Co")
    mine = dom.awaiting(store, "act_ada")
    assert got["entity_id"] in [m["entity_id"] for m in mine]


def test_an_agent_cannot_confirm_what_it_proposed(world):
    store, client, _ = world
    got = mcp.propose_page(client("agent"), "Company", "Rebate Co")
    status, _ = handle(store, "POST", f"/entities/{got['entity_id']}/confirm",
                       {}, token=client("agent").token)
    assert status == 403      # Finance is curated, and the agent is not a curator


def test_proposing_something_already_there_returns_it_instead_of_a_duplicate(world):
    store, client, ids = world
    got = mcp.propose_page(client("agent"), "Company", "Acme Ltd")
    assert got["created"] is False and got["entity_id"] == ids["acme"]
    assert got["status"] == "confirmed" and "Already there" in got["reading"]
    assert store.scalar("SELECT COUNT(*) FROM entities WHERE canonical_name = 'Acme Ltd'") == 1


def test_a_hidden_page_is_not_revealed_by_proposing_its_name(world):
    store, client, ids = world
    got = mcp.propose_page(client("agent"), "Company", "Hidden Holdings")
    # Not "already exists": that would confirm the hidden page is there.
    assert got["created"] is True and got["entity_id"] != ids["secret"]


def test_an_unknown_type_is_refused_with_a_reason(world):
    _, client, _ = world
    with pytest.raises(mcp.ToolFailed) as refused:
        mcp.propose_page(client("agent"), "Spaceship", "Enterprise")
    assert "Spaceship" in str(refused.value)


def test_a_proposal_needs_a_name_and_a_type(world):
    _, client, _ = world
    with pytest.raises(mcp.ToolFailed):
        mcp.propose_page(client("agent"), "", "")


# -- feedback --------------------------------------------------------------

def _feedback(client, ids, who="agent", kind="outdated", comment="Address has changed."):
    return mcp.submit_feedback(client(who), ids["acme"], kind, comment)


def test_feedback_is_received_and_changes_nothing_on_the_page(world):
    store, client, ids = world
    before = store.one("SELECT * FROM entities WHERE entity_id = ?", (ids["acme"],))
    got = _feedback(client, ids)
    assert got["status"] == "open" and "unchanged" in got["reading"]
    after = store.one("SELECT * FROM entities WHERE entity_id = ?", (ids["acme"],))
    assert dict(before) == dict(after)


def test_feedback_reaches_the_pages_curator_and_an_administrator_only(world):
    store, client, ids = world
    _feedback(client, ids)
    seen = lambda who: client(who).request("GET", "/feedback")["feedback"]  # noqa: E731
    assert len(seen("ada")) == 1 and len(seen("admin")) == 1
    assert seen("agent") == [] and seen("other") == []
    assert seen("ada")[0]["comment"] == "Address has changed."


def test_feedback_on_a_page_nobody_owns_is_for_administrators(world):
    store, client, ids = world
    person = create_entity(store, "Person", "Ann Smith", actor_id="act_admin",
                           status="confirmed")
    store.conn.commit()
    mcp.submit_feedback(client("agent"), person, "wrong", "Wrong spelling.")
    assert client("ada").request("GET", "/feedback")["feedback"] == []
    assert len(client("admin").request("GET", "/feedback")["feedback"]) == 1


def test_feedback_cannot_be_left_on_a_page_the_agent_cannot_see(world):
    store, client, ids = world
    with pytest.raises(mcp.ToolFailed):
        mcp.submit_feedback(client("agent"), ids["secret"], "wrong", "x")
    assert store.scalar("SELECT COUNT(*) FROM page_feedback") == 0


@pytest.mark.parametrize("kind,comment", [
    ("nonsense", "text"), ("wrong", ""), ("wrong", "   ")])
def test_feedback_needs_a_real_kind_and_a_comment(world, kind, comment):
    _, client, ids = world
    with pytest.raises(mcp.ToolFailed):
        _feedback(client, ids, kind=kind, comment=comment)


def test_the_same_complaint_twice_is_refused_while_the_first_waits(world):
    _, client, ids = world
    _feedback(client, ids)
    with pytest.raises(mcp.ToolFailed) as again:
        _feedback(client, ids)
    assert "already reported" in str(again.value)
    _feedback(client, ids, kind="wrong")           # a different complaint is fine


def test_long_comments_are_cut(world):
    store, client, ids = world
    _feedback(client, ids, comment="x" * 5000)
    assert len(store.scalar("SELECT comment FROM page_feedback")) == 1000


def test_a_curator_settles_feedback_and_dismissing_needs_a_reason(world):
    store, client, ids = world
    fid = _feedback(client, ids)["feedback_id"]
    ada = client("ada")
    with pytest.raises(mcp.ToolFailed):
        ada.request("POST", f"/feedback/{fid}/settle", {"status": "dismissed"})
    done = ada.request("POST", f"/feedback/{fid}/settle",
                       {"status": "addressed", "note": "Updated the page."})
    assert done["status"] == "addressed" and done["resolved_by"] == "act_ada"
    assert client("ada").request("GET", "/feedback")["feedback"] == []
    assert len(ada.request("GET", "/feedback", {"status": "addressed"})["feedback"]) == 1
    ada.request("POST", f"/feedback/{fid}/reopen")
    assert len(ada.request("GET", "/feedback")["feedback"]) == 1


@pytest.mark.parametrize("path,body", [
    ("settle", {"status": "dismissed", "note": "x"}), ("reopen", {})])
def test_someone_else_is_told_the_feedback_does_not_exist(world, path, body):
    _, client, ids = world
    fid = _feedback(client, ids)["feedback_id"]
    for who in ("agent", "other"):
        with pytest.raises(mcp.ToolFailed) as refused:
            client(who).request("POST", f"/feedback/{fid}/{path}", body)
        assert "No feedback" in str(refused.value)


def test_what_the_agent_wrote_never_reaches_the_history(world):
    store, client, ids = world
    fid = _feedback(client, ids, comment="secret rebate detail")["feedback_id"]
    client("ada").request("POST", f"/feedback/{fid}/settle",
                          {"status": "addressed", "note": "done"})
    rows = store.query("SELECT previous_value, new_value FROM edit_history "
                       "WHERE table_name = 'page_feedback'")
    assert rows and all("rebate" not in f"{r['previous_value']}{r['new_value']}"
                        for r in rows)


def test_feedback_on_a_merged_page_lands_on_the_page_it_became(world):
    store, client, ids = world
    gone = create_entity(store, "Company", "ACME Limited", actor_id="act_admin",
                         status="confirmed")
    store.execute("UPDATE entities SET merged_into = ? WHERE entity_id = ?",
                  (ids["acme"], gone))
    store.conn.commit()
    mcp.submit_feedback(client("agent"), gone, "wrong", "Merged badly.")
    assert store.scalar("SELECT entity_id FROM page_feedback") == ids["acme"]


def test_redacting_the_documents_that_made_a_page_deletes_feedback_about_it(world):
    from orpheus import redact
    store, client, ids = world
    _feedback(client, ids)
    redact.redact_document(store, "d1", actor_id="act_admin", note="erasure")
    assert store.one("SELECT 1 FROM entities WHERE entity_id = ?", (ids["acme"],)) is None
    assert store.scalar("SELECT COUNT(*) FROM page_feedback") == 0


# -- the transport ---------------------------------------------------------

@pytest.fixture
def http_server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status, payload):
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            seen.append(("GET", self.path, self.headers.get("Authorization"), None))
            if "bad" in self.path:
                return self._reply(404, {"error": {"message": "No entity 'x'."}})
            if "denied" in self.path:
                return self._reply(401, {"error": {"message": "internal detail"}})
            self._reply(200, {"ok": True})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen.append(("POST", self.path, self.headers.get("Authorization"),
                         json.loads(self.rfile.read(length) or b"{}")))
            self._reply(200, {"entity_id": "ent_1", "created": True})

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()


def test_the_token_travels_in_a_header_and_never_in_the_url(http_server):
    url, seen = http_server
    client = mcp.HttpClient(url, "sekret-token")
    client.request("GET", "/graph/find", {"q": "acme rebate", "rank": "authority"})
    client.request("POST", "/feedback", {"entity_id": "ent_1"})
    for method, path, auth, body in seen:
        assert auth == "Bearer sekret-token"
        assert "sekret" not in path
        assert path.startswith("/-/orpheus/api/")
    assert "q=acme+rebate" in seen[0][1] and "rank=authority" in seen[0][1]
    assert seen[1][3] == {"entity_id": "ent_1"}


def test_a_server_error_becomes_its_message_and_a_401_hides_the_detail(http_server):
    url, _ = http_server
    client = mcp.HttpClient(url, "t")
    with pytest.raises(mcp.ToolFailed, match="No entity"):
        client.request("GET", "/bad")
    with pytest.raises(mcp.ToolFailed) as denied:
        client.request("GET", "/denied")
    assert "did not accept this token" in str(denied.value)
    assert "internal detail" not in str(denied.value)


def test_an_unreachable_server_says_so_without_a_traceback():
    with pytest.raises(mcp.ToolFailed, match="Could not reach Orpheus"):
        mcp.HttpClient("http://127.0.0.1:9", "t").request("GET", "/x")


def test_no_token_is_refused_up_front():
    with pytest.raises(mcp.ToolFailed, match="ORPHEUS_MCP_TOKEN"):
        mcp.HttpClient("http://127.0.0.1:1", "")


def test_the_command_reads_the_token_from_the_environment(monkeypatch, capsys):
    from orpheus.cli import cli
    monkeypatch.delenv("ORPHEUS_MCP_TOKEN", raising=False)
    assert cli(["mcp"]) != 0
    assert "ORPHEUS_MCP_TOKEN" in capsys.readouterr().err
    assert "--token" not in capsys.readouterr().out


# -- the optional SDK ------------------------------------------------------

def test_the_core_does_not_import_the_sdk():
    import subprocess, sys
    code = ("import sys, orpheus.mcp_server, orpheus.api, orpheus.cli;"
            "print('mcp' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.stdout.strip() == "False", out.stderr


def test_without_the_sdk_the_server_says_how_to_install_it(monkeypatch):
    import builtins
    real = builtins.__import__

    def refuse(name, *a, **k):
        if name.startswith("mcp.server") or name == "mcp":
            raise ImportError(name)
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", refuse)
    with pytest.raises(mcp.ToolFailed, match=r"orpheus\[mcp\]"):
        mcp.build_server(object())


def test_the_server_offers_exactly_five_tools_and_none_that_decide(world):
    pytest.importorskip("mcp.server.mcpserver")
    _, client, _ = world
    server = mcp.build_server(client("agent"))
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert names == {"orpheus_search", "orpheus_get_page", "orpheus_connections",
                     "orpheus_propose_page", "orpheus_submit_feedback"}
    assert not any(w in n for n in names for w in ("confirm", "reject", "delete",
                                                   "edit", "merge", "rename"))
    by_name = {t.name: t for t in tools}
    assert by_name["orpheus_search"].annotations.read_only_hint is True
    assert by_name["orpheus_propose_page"].annotations.read_only_hint is False
    assert by_name["orpheus_propose_page"].annotations.destructive_hint is False


def test_a_tool_called_through_the_sdk_reaches_the_real_api(world):
    pytest.importorskip("mcp.server.mcpserver")
    _, client, ids = world
    server = mcp.build_server(client("agent"))
    result = asyncio.run(server.call_tool("orpheus_search", {"query": "acme"}))
    assert "Acme Ltd" in json.dumps(result, default=str)


def test_a_refusal_reaches_the_model_as_a_message_not_a_crash(world):
    """The SDK hides the text of anything but its own ToolError."""
    pytest.importorskip("mcp.server.mcpserver")
    from mcp.server.mcpserver.exceptions import ToolError
    _, client, ids = world
    server = mcp.build_server(client("agent"))
    with pytest.raises(ToolError) as refused:
        asyncio.run(server.call_tool("orpheus_get_page", {"entity_id": "ent_nope"}))
    assert "No entity 'ent_nope'" in str(refused.value)
    with pytest.raises(ToolError) as why:
        asyncio.run(server.call_tool("orpheus_submit_feedback", {
            "entity_id": ids["acme"], "kind": "wrong", "comment": " "}))
    assert "comment" in str(why.value)
