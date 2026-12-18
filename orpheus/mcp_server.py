"""Orpheus as a Model Context Protocol server, for agents that live elsewhere.

Claude Desktop, Claude Code, an IDE agent or a script can read the wiki and say
what is wrong with it, without being given the database.

**It is a client of the running Datasette, not a second writer.** Orpheus has one
writer by design (`Store` refuses a second writing process), so this process
never opens the store. It speaks HTTP to `/-/orpheus/api/`, as a signed-in actor,
and the server decides everything: what the actor may see, whether a page is
visible, who may curate it. Nothing about permissions is repeated here, so there
is nothing here to get out of step with `auth.py`.

**Optional.** The protocol library is an extra (`pip install 'orpheus[mcp]'`) and
is imported only by `build_server`. The tool functions are stdlib-only and take a
`Client`, so they are tested against the real API without it.

Tools, and what each is for:

    search_pages     find pages by name, best-evidenced first, each with why
    get_page         one page with every source, and how far to rely on it
    connections      what a page is linked to
    propose_page     suggest a page that should exist -- created *unconfirmed*,
                     for a curator; never a statement of fact
    submit_feedback  say a page is wrong, outdated, missing something or unclear

There is no tool to confirm, reject, edit or delete anything. An agent can read,
suggest and complain; people decide.

Credentials come from the environment (`ORPHEUS_MCP_TOKEN`), never the command
line, where any user on the machine can read them with `ps`. Use a token for an
identity of its own (`datasette create-token agent-claude`), so that what it
proposed is attributed to it and can be turned off by itself.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Literal, Protocol

API_PREFIX = "/-/orpheus/api"
TIMEOUT = 30

INSTRUCTIONS = (
    "Orpheus is a store of facts read from documents, each with its source and a "
    "review state. Search with search_pages and read a page with get_page before "
    "answering. Report how far a page can be relied on: every page has an "
    "`authority` level with the reasons, and a `status`. A high-ranked page is not "
    "a confirmed one; say 'unconfirmed' when it is. If pages disagree, say so. "
    "If a page is wrong, out of date or missing something, call submit_feedback. "
    "If something should exist and does not, call propose_page. Both go to the "
    "people who decide; neither changes the wiki by itself.")


class ToolFailed(Exception):
    """A refusal or failure whose message is safe and useful to show the model."""


class Client(Protocol):
    def request(self, method: str, path: str,
                body: dict | None = None) -> Any: ...


class HttpClient:
    """The running Datasette, as one signed-in actor."""

    def __init__(self, base_url: str, token: str):
        if not token:
            raise ToolFailed("No token. Set ORPHEUS_MCP_TOKEN to a Datasette API "
                             "token (datasette create-token <id>).")
        self.base = base_url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, body: dict | None = None) -> Any:
        url = f"{self.base}{API_PREFIX}{path}"
        data = None
        if method == "GET" and body:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in body.items() if v is not None})
        elif method != "GET":
            data = json.dumps(body or {}).encode()
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            raise ToolFailed(_message(exc.code, exc.read())) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ToolFailed(f"Could not reach Orpheus at {self.base}: "
                             f"{getattr(exc, 'reason', exc)}") from None


def _message(status: int, raw: bytes) -> str:
    if status in (401, 403) and not raw:
        return "Orpheus did not accept this token."
    try:
        found = json.loads(raw)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        found = f"Orpheus answered {status}."
    return "Orpheus did not accept this token." if status == 401 else found


# ---------------------------------------------------------------------------
# The tools. Plain functions over a client, so they can be tested without the SDK.
# ---------------------------------------------------------------------------

READING = (
    "`authority` is how far to rely on a page, best first: curated > confirmed > "
    "corroborated > single-source > unevidenced, with `why`. It is not a "
    "confirmation -- report `status`, and say so when a page is `unconfirmed` or "
    "`disputed`.")


def search_pages(client: Client, query: str, type_id: str | None = None,
                 limit: int = 5) -> dict:
    """Pages matching a name, best-evidenced first, each saying why."""
    query = (query or "").strip()
    if not query:
        raise ToolFailed("Give a name or phrase to search for.")
    found = client.request("GET", "/graph/find", {
        "q": query, "rank": "authority", "type_id": type_id,
        "limit": max(1, min(int(limit), 20))})
    pages = [{
        "entity_id": h["entity_id"], "name": h["canonical_name"],
        "type": h["type_id"], "status": h["status"], "match": h["match"],
        "authority": h["authority"]["level"], "why": h["authority"]["reasons"],
        "documents": h["authority"]["n_documents"],
        "disputed": h["authority"]["disputed"], "domain": h["authority"]["domain"],
    } for h in found["hits"]]
    out: dict = {"query": query, "pages": pages, "total": found["total"],
                 "reading": READING}
    if not pages:
        # Noted for the people who maintain the wiki. The server re-runs the
        # search as this actor and records it only if it really found nothing.
        try:
            client.request("POST", "/search/miss", {"q": query})
        except ToolFailed:
            pass
        out["note"] = ("Nothing found. The wiki not having a page is not the same "
                       "as the fact being false: say it is not there, not that it "
                       "is untrue. This search has been noted for the curators.")
    return out


def get_page(client: Client, entity_id: str) -> dict:
    """One page with every source behind it."""
    page = client.request("GET", f"/entities/{_id(entity_id)}",
                          {"include_unconfirmed": "1"})
    return {"page": page, "reading": READING + " Every property lists the "
            "documents it came from and whether each was checked."}


def connections(client: Client, entity_id: str, depth: int = 1) -> dict:
    """What a page is linked to, and how well each link is evidenced."""
    return client.request("GET", f"/graph/entities/{_id(entity_id)}",
                          {"depth": max(1, min(int(depth), 3))})


def propose_page(client: Client, type_id: str, name: str,
                 description: str | None = None) -> dict:
    """Suggest a page that should exist. It is created unconfirmed."""
    made = client.request("POST", "/pages/propose", {
        "type_id": type_id, "canonical_name": name, "description": description})
    made["reading"] = (
        "Already there: say it exists and give its status." if not made["created"]
        else "Created as unconfirmed and sent to the people who decide on pages of "
             "this type. It is a suggestion, not a fact: do not present it as one.")
    return made


def submit_feedback(client: Client, entity_id: str, kind: str, comment: str) -> dict:
    """Tell the curators a page is wrong, outdated, missing something or unclear."""
    done = client.request("POST", "/feedback", {
        "entity_id": _id(entity_id), "kind": kind, "comment": comment})
    done["reading"] = ("Received. It goes to the people who decide on this page; "
                       "the page itself is unchanged.")
    return done


def _id(value: str) -> str:
    value = (value or "").strip()
    if not value or "/" in value:
        raise ToolFailed("Give a page id such as ent_….")
    return urllib.parse.quote(value, safe="")


# ---------------------------------------------------------------------------
# The server. The only place the SDK is imported.
# ---------------------------------------------------------------------------

def build_server(client: Client):
    """An MCP server exposing the tools above. Needs `pip install 'orpheus[mcp]'`."""
    try:
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError
        from mcp.types import ToolAnnotations
    except ImportError as exc:
        raise ToolFailed("The MCP server needs the optional `mcp` package: "
                         "pip install 'orpheus[mcp]'.") from exc
    import functools

    def guarded(fn):
        """Show the model why a call failed.

        The SDK withholds the text of any exception but its own `ToolError`, on
        the reasonable ground that a crash may carry secrets. A refusal or a
        validation message from Orpheus is exactly what the model needs to hear
        ("no such page", "say why"), and it is already written to be safe: it is
        the same text a person sees.
        """
        @functools.wraps(fn)
        def run(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except ToolFailed as exc:
                raise ToolError(str(exc)) from None
        return run

    server = MCPServer("orpheus", instructions=INSTRUCTIONS)
    read = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                            idempotentHint=False, openWorldHint=False)

    @server.tool(annotations=read)
    @guarded
    def orpheus_search(query: str, type_id: str | None = None, limit: int = 5) -> dict:
        """Find pages by name, best-evidenced first. Start here."""
        return search_pages(client, query, type_id, limit)

    @server.tool(annotations=read)
    @guarded
    def orpheus_get_page(entity_id: str) -> dict:
        """Read one page with every source and its review state."""
        return get_page(client, entity_id)

    @server.tool(annotations=read)
    @guarded
    def orpheus_connections(entity_id: str, depth: int = 1) -> dict:
        """What a page is linked to (depth 1 to 3)."""
        return connections(client, entity_id, depth)

    @server.tool(annotations=write)
    @guarded
    def orpheus_propose_page(type_id: str, name: str,
                             description: str | None = None) -> dict:
        """Suggest a page that should exist. Created unconfirmed, for a curator."""
        return propose_page(client, type_id, name, description)

    @server.tool(annotations=write)
    @guarded
    def orpheus_submit_feedback(
            entity_id: str,
            kind: Literal["wrong", "outdated", "missing", "unclear"],
            comment: str) -> dict:
        """Tell the curators a page is wrong, outdated, missing something or unclear."""
        return submit_feedback(client, entity_id, kind, comment)

    return server


def serve(url: str, token: str) -> None:
    """Run over stdio until the client disconnects."""
    build_server(HttpClient(url, token)).run("stdio")
