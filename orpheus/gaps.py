"""Questions the wiki could not answer, and who is to answer them.

`insights.py` counts the searches that found nothing. That is a measurement; this
makes one a task. An administrator **tracks** a missed search, which makes it a
gap; the gap is **routed** to a domain, where its curators see it; and a
curator **answers** it -- by making or finding the page, or by saying what the
answer is -- or **dismisses** it with a reason.

Nothing here is automatic and nothing is deleted:

- A search never creates a gap by itself. Most misses are typos and partial
  words, and turning each into a task would bury the few that are real. A person
  looks at the list and decides.
- Answered and dismissed gaps stay, with who and why, and reopen if asked for
  again. A gap answered whose search is made *again* afterwards is shown as
  asked again, because that is the signal the answer did not work.

The text of a gap is what somebody typed. It is shown only to people who may act
on it (see `auth.can_work_gap`) and is kept out of `edit_history`, which records
that a gap was tracked, routed or settled but not what it said.
"""

from __future__ import annotations

from . import insights
from .audit import record_edit
from .store import Store
from .utils import NotFound, OrpheusError, now

STATUSES = ("open", "answered", "dismissed")

_SELECT = (
    "SELECT g.*, d.name AS domain, COALESCE(m.n, 1) AS n_asks, "
    "       m.last_seen AS last_asked, e.canonical_name AS entity_name, "
    "       CASE WHEN g.resolved_at IS NOT NULL AND m.last_seen > g.resolved_at "
    "            THEN 1 ELSE 0 END AS asked_again "
    "FROM knowledge_gaps g "
    "LEFT JOIN domains d ON d.domain_id = g.domain_id "
    "LEFT JOIN search_misses m ON m.query_key = g.query_key "
    "LEFT JOIN entities e ON e.entity_id = g.entity_id ")


def get_gap(store: Store, gap_id: str) -> dict:
    row = store.one(_SELECT + "WHERE g.gap_id = ?", (gap_id,))
    if row is None:
        raise NotFound(f"No gap {gap_id!r}.")
    return dict(row)


def list_gaps(store: Store, status: str = "open") -> list[dict]:
    """Every gap with this status, most-asked first. Not filtered by who is
    looking: the caller applies `auth.can_work_gap`."""
    if status not in STATUSES:
        raise OrpheusError(f"`status` is one of {', '.join(STATUSES)}.")
    return [dict(r) for r in store.query(
        _SELECT + "WHERE g.status = ? ORDER BY n_asks DESC, g.created_at",
        (status,))]


def counts(store: Store) -> dict[str | None, int]:
    """Open gaps by domain; `None` is the ones nobody has routed."""
    return {r["domain_id"]: r["n"] for r in store.query(
        "SELECT domain_id, COUNT(*) AS n FROM knowledge_gaps "
        "WHERE status = 'open' GROUP BY domain_id")}


def track(store: Store, query_key: str, actor_id: str) -> str:
    """Make a missed search a gap. One gap per query."""
    store.assert_writable()
    miss = store.one("SELECT query_key, query FROM search_misses WHERE query_key = ?",
                     (insights._key(query_key),))
    if miss is None:
        raise NotFound("That search is not in the log of searches that found nothing.")
    if store.scalar("SELECT 1 FROM knowledge_gaps WHERE query_key = ?",
                    (miss["query_key"],)):
        raise OrpheusError("That search is already tracked.")
    gap_id = _new_id()
    with store.transaction():
        store.insert("knowledge_gaps", {
            "gap_id": gap_id, "query_key": miss["query_key"],
            "query": miss["query"], "status": "open",
            "created_by": actor_id, "created_at": now()})
        record_edit(store, "knowledge_gaps", gap_id, None, "gap_tracked",
                    new={"status": "open"}, actor_id=actor_id)
    return gap_id


def route(store: Store, gap_id: str, domain_id: str | None, actor_id: str) -> dict:
    """Hand a gap to a domain's curators, or back to administrators."""
    store.assert_writable()
    gap = get_gap(store, gap_id)
    if domain_id:
        from . import domains
        domains.get_domain(store, domain_id)
    domain_id = domain_id or None
    if domain_id == gap["domain_id"]:
        return gap
    with store.transaction():
        store.execute("UPDATE knowledge_gaps SET domain_id = ? WHERE gap_id = ?",
                      (domain_id, gap_id))
        record_edit(store, "knowledge_gaps", gap_id, None, "gap_routed",
                    previous={"domain_id": gap["domain_id"]},
                    new={"domain_id": domain_id}, actor_id=actor_id)
    return get_gap(store, gap_id)


def settle(store: Store, gap_id: str, status: str, actor_id: str,
           note: str | None = None, entity_id: str | None = None) -> dict:
    """Answer or dismiss a gap, saying why.

    Answering needs a page or a note -- somebody has to be able to see what the
    answer was. Dismissing needs a note, because a gap that quietly disappears
    is indistinguishable from one nobody read.
    """
    store.assert_writable()
    if status not in ("answered", "dismissed"):
        raise OrpheusError("A gap is settled as `answered` or `dismissed`.")
    gap = get_gap(store, gap_id)
    if gap["status"] != "open":
        raise OrpheusError(f"That gap is already {gap['status']}.")
    note = (note or "").strip() or None
    if status == "dismissed" and not note:
        raise OrpheusError("Say why it is being dismissed.")
    if status == "answered" and not (note or entity_id):
        raise OrpheusError("Say how it was answered: name the page, or write a note.")
    if entity_id and not store.scalar(
            "SELECT 1 FROM entities WHERE entity_id = ?", (entity_id,)):
        raise NotFound(f"No page {entity_id!r}.")
    with store.transaction():
        store.execute(
            "UPDATE knowledge_gaps SET status = ?, resolved_by = ?, resolved_at = ?, "
            "resolution_note = ?, entity_id = ? WHERE gap_id = ?",
            (status, actor_id, now(), note, entity_id or None, gap_id))
        record_edit(store, "knowledge_gaps", gap_id, None, f"gap_{status}",
                    previous={"status": "open"},
                    new={"status": status, "entity_id": entity_id or None},
                    actor_id=actor_id, note=note)
    return get_gap(store, gap_id)


def reopen(store: Store, gap_id: str, actor_id: str,
           note: str | None = None) -> dict:
    store.assert_writable()
    gap = get_gap(store, gap_id)
    if gap["status"] == "open":
        return gap
    with store.transaction():
        # The earlier resolution is kept in the history; the row is open again
        # and carries no stale answer.
        store.execute(
            "UPDATE knowledge_gaps SET status = 'open', resolved_by = NULL, "
            "resolved_at = NULL, resolution_note = NULL, entity_id = NULL "
            "WHERE gap_id = ?", (gap_id,))
        record_edit(store, "knowledge_gaps", gap_id, None, "gap_reopened",
                    previous={"status": gap["status"],
                              "entity_id": gap["entity_id"],
                              "resolution_note": gap["resolution_note"]},
                    new={"status": "open"}, actor_id=actor_id,
                    note=(note or "").strip() or None)
    return get_gap(store, gap_id)


def _new_id() -> str:
    from .utils import new_id
    return new_id("gap")
