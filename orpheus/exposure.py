"""What Datasette's own pages may show, which is not what `auth.can()` guards.

**The gap this closes.** `auth.can()` decides what a person may do with a
document, and every Orpheus route asks it. Datasette's own pages -- the table
browser, the SQL console, the JSON and CSV exports, a row's own page, the
canned queries -- never did. A person who got a 403 from
`/-/orpheus/api/documents/<id>` got a 200 and the extracted rows from
`/orpheus/instances_Company.json`, because the per-document rule lived in
`auth.permission_sql()` as a comment in the generated config, waiting for a
hook that was never written.

**Why it is not a row filter, which is what the comment said it would be.**
`permission_resources_sql` yields `(parent, child, allow, reason)`: databases,
tables and queries. It has no row in it, so it cannot say "this document and not
that one". Datasette does have a row-level hook, `filters_from_request`, and it
is applied only by the table view -- not by a row's own page, which runs its own
query by primary key. A filter that guarded the list and left
`/orpheus/instances_Company/<id>` open would be a guard with a door beside it,
and the ids are not secret: entity pages list them.

So the rule is coarser, and it is the only one that closes every door at once:
**everything in the store's database is for administrators, except what is
named below.** People who are not administrators use Orpheus's own pages, which
enforce `auth.can()` row by row. That is a loss for a legitimate reviewer who
liked browsing their own documents' tables in the raw Datasette view; it is
stated in `docs/raw-access.md` rather than discovered.

**Default deny, on purpose.** The list below is what is *open*, not what is
closed. A table added next year -- by a bundle, a migration, a plugin -- is
closed until somebody decides otherwise, which is the opposite of the failure
this module exists to fix: a new table that is open until somebody remembers.

Pure functions, no Datasette import. The hook that applies them is in
`plugins/orpheus_datasette.py`; the arrangement of the two is tested through a
real Datasette in `tests/test_exposure.py`.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

#: Open to any signed-in person.
#:
#: `entities` only, and it is open by design rather than by oversight: the wiki
#: index is Datasette's own table page over it, and the wiki has never been
#: per-document permissioned (a page is a projection over mentions from many
#: documents). That is a property of the wiki, stated in `docs/entities.md`, and
#: it is the one thing this module deliberately leaves exposed.
#:
#: Note what that means for a `DocumentScoped` type: a contract's page carries
#: the contract's title and a "Read from <filename>" description, so its
#: *existence* is visible to every signed-in person. Opening it is the
#: deployment's decision to revisit, not this module's to make quietly.
OPEN_TABLES: tuple[str, ...] = ("entities",)

#: Open to any signed-in person. Empty: every shipped canned query reads
#: document-scoped rows or the audit trail, and `amendment_trail` returns every
#: amendment payload in the store.
OPEN_QUERIES: tuple[str, ...] = ()

#: The actions this module has an opinion about, and nothing else. A rule on an
#: action it does not name would be a rule about something it did not look at.
GUARDED_ACTIONS = ("view-table", "view-query", "execute-sql")


def is_guarded(action: str) -> bool:
    return action in GUARDED_ACTIONS


def open_lists(config: dict | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The tables and queries a deployment has chosen to leave open.

    Read from the plugin's config so opening one is a recorded decision in a
    file rather than a code change, and so the default stays the safe one when
    the key is absent. `entities` is always open: the wiki index is a Datasette
    table page over it and closing it would break the wiki for everybody.
    """
    config = config or {}
    tables = tuple(dict.fromkeys(
        (*OPEN_TABLES, *(config.get("open_tables") or ()))))
    queries = tuple(dict.fromkeys(
        (*OPEN_QUERIES, *(config.get("open_queries") or ()))))
    return tables, queries


def rules(action: str, database: str, open_tables=OPEN_TABLES,
          open_queries=OPEN_QUERIES) -> tuple[str, dict] | None:
    """SQL rows for `permission_resources_sql`, or None if this is not our action.

    One deny at the database level and an allow beneath it for each open name.
    Datasette resolves the more specific rule over the less specific one, so the
    allows survive the deny -- checked against a real Datasette rather than
    assumed, because the alternative reading (deny beats everything) would close
    the wiki without anybody noticing until somebody opened it.

    Parameters are bound, never interpolated: the names of open tables come from
    a config file, and a table called `x' --` is somebody's problem to have
    created and nobody's to inject through.
    """
    if action not in GUARDED_ACTIONS:
        return None

    if action == "execute-sql":
        return ("SELECT :db AS parent, NULL AS child, 0 AS allow, :why AS reason",
                {"db": database,
                 "why": "orpheus: arbitrary SQL cannot be filtered by "
                        "document, so it is for administrators"})

    names = open_tables if action == "view-table" else open_queries
    noun = "table" if action == "view-table" else "query"
    selects = ["SELECT :db AS parent, NULL AS child, 0 AS allow, :deny AS reason"]
    params: dict = {
        "db": database,
        "deny": (f"orpheus: raw {noun}s span documents the reader may not see, "
                 "so they are for administrators"),
    }
    for index, name in enumerate(names):
        selects.append(f"SELECT :db, :open_{index}, 1, :why_{index}")
        params[f"open_{index}"] = name
        params[f"why_{index}"] = f"orpheus: {name} is open to signed-in people"
    return " UNION ALL ".join(selects), params


#: How long an answer about one person is reused. The hook is called once per
#: permission check and a page makes dozens, each of them a synchronous read
#: inside the event loop at about 0.7 ms -- measured, not guessed. A second is
#: long enough to turn that into one read per page and short enough that a
#: demotion takes effect before anybody notices it had not.
ADMIN_CACHE_SECONDS = 1.0

_admin_cache: dict[tuple, tuple[float, bool]] = {}


def clear_admin_cache() -> None:
    """For tests, and for anything that changes who is an administrator and
    then immediately needs the answer to be true."""
    _admin_cache.clear()


def row_is_admin(path: str | Path | None, idp: str, external_id: str,
                 pinned: str | None = None) -> bool:
    """`_row_is_admin`, remembered for `ADMIN_CACHE_SECONDS`.

    A cached `False` is as safe as a fresh one, and a cached `True` outlives a
    demotion by at most the interval above -- which is stated rather than
    hidden, because a permission answer that lingers is a thing a deployment
    should be told about.
    """
    key = (str(path), idp, external_id, pinned)
    now = time.monotonic()
    hit = _admin_cache.get(key)
    if hit and now - hit[0] < ADMIN_CACHE_SECONDS:
        return hit[1]
    answer = _row_is_admin(path, idp, external_id, pinned)
    if len(_admin_cache) > 1024:          # a store of people, not a leak
        _admin_cache.clear()
    _admin_cache[key] = (now, answer)
    return answer


def _row_is_admin(path: str | Path | None, idp: str, external_id: str,
                  pinned: str | None = None) -> bool:
    """Whether the Orpheus `actors` row for this person says administrator.

    A read-only connection of its own, on purpose and with the cost stated:
    `permission_resources_sql` is synchronous, so it cannot await the database
    Datasette is holding, and an `is_admin` read is one indexed lookup. The
    invariant that this project keeps -- one writer, Datasette -- is about
    writers; a `mode=ro` reader on a WAL database cannot block one and cannot
    be one.

    **Fails closed.** A missing file, a locked database, a missing table, no row
    at all: all of them answer "not an administrator". The cost of a wrong
    `False` is a person asking an administrator; the cost of a wrong `True` is
    the leak this module exists to close.
    """
    if not path:
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return False
    try:
        if pinned:
            row = conn.execute(
                "SELECT is_admin FROM actors WHERE actor_id = ?",
                (pinned,)).fetchone()
        else:
            row = conn.execute(
                "SELECT is_admin FROM actors WHERE idp = ? AND external_id = ?",
                (idp, external_id)).fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return bool(row and row[0])
