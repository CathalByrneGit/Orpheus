"""How healthy the wiki is, and what people look for and do not find.

`quality.py` asks whether *extraction* is good. `lint.py` finds structural
defects. This asks the questions a steward asks on Monday morning: how much of
my area has nobody checked, how long has it been waiting, which areas have no
one responsible, and what are people searching for that we do not have.

Every count is over what the reader may see, the same rule as the wiki and the
graph. A total that included pages they cannot open would tell them those pages
exist, and the sum of a number of small leaks is a large one.

**Search misses** are the one thing here that is written by reading. A search
that found nothing is recorded by query (see `record_miss`), so "people keep
asking for X and nothing says X" becomes visible. The queries are what people
typed, so they are shown to administrators only.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import domains as domains_mod
from .store import Store
from .utils import now

MIN_QUERY = 3
MAX_QUERY = 200
MAX_MISSES = 5000


def _key(query: str) -> str:
    return " ".join((query or "").split()).casefold()[:MAX_QUERY]


def record_miss(store: Store, query: str) -> bool:
    """Count one search that found nothing. Quietly does nothing it cannot.

    Never raises: failing to note a miss must not fail the search it describes,
    and a read-only connection simply does not log.
    """
    key = _key(query)
    if len(key) < MIN_QUERY or store.mode != "write":
        return False
    shown = " ".join(query.split())[:MAX_QUERY]
    stamp = now()
    try:
        with store.transaction():
            updated = store.execute(
                "UPDATE search_misses SET n = n + 1, last_seen = ? "
                "WHERE query_key = ?", (stamp, key)).rowcount
            if not updated:
                store.insert("search_misses", {
                    "query_key": key, "query": shown, "n": 1,
                    "first_seen": stamp, "last_seen": stamp})
                # Bounded, so a crawler cannot grow the table without limit:
                # the oldest, least-asked rows go first.
                store.execute(
                    "DELETE FROM search_misses WHERE query_key IN ("
                    "SELECT query_key FROM search_misses ORDER BY n, last_seen "
                    f"LIMIT MAX(0, (SELECT COUNT(*) FROM search_misses) - {MAX_MISSES}))")
    except Exception:  # noqa: BLE001 -- telemetry must not break a search
        return False
    return True


def misses(store: Store, limit: int = 20) -> list[dict]:
    """The most-asked searches that found nothing and are not yet tracked."""
    return [dict(r) for r in store.query(
        "SELECT query_key, query, n, first_seen, last_seen FROM search_misses "
        # Already a gap: it is a task now, not a measurement.
        "WHERE query_key NOT IN (SELECT query_key FROM knowledge_gaps) "
        "ORDER BY n DESC, last_seen DESC LIMIT ?", (limit,))]


def _days_since(stamp: str | None) -> int | None:
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - then).days)


def _share(done: int, total: int) -> float | None:
    return round(done / total, 3) if total else None


def health(store: Store, viewer, visible_document_ids: set[str],
           include_misses: bool = False) -> dict:
    """The state of the wiki as this reader may see it."""
    effective = {r["entity_id"]: r["domain_id"] for r in store.query(
        "SELECT entity_id, domain_id FROM (" + domains_mod._EFFECTIVE + ")")}
    names = {d["domain_id"]: d for d in domains_mod.list_domains(store)}

    def blank() -> dict:
        return {"n_pages": 0, "confirmed": 0, "awaiting": 0, "_oldest": None}

    total = blank()
    by_domain: dict[str | None, dict] = {}
    for page in store.query(
            "SELECT entity_id, status, created_at FROM entities "
            "WHERE merged_into IS NULL AND status != 'rejected'"):
        if not viewer.sees_entity(page["entity_id"]):
            continue
        for bucket in (total, by_domain.setdefault(effective.get(page["entity_id"]),
                                                   blank())):
            bucket["n_pages"] += 1
            if page["status"] in ("confirmed", "amended"):
                bucket["confirmed"] += 1
            else:
                bucket["awaiting"] += 1
                if bucket["_oldest"] is None or page["created_at"] < bucket["_oldest"]:
                    bucket["_oldest"] = page["created_at"]

    def finish(bucket: dict) -> dict:
        oldest = bucket.pop("_oldest")
        bucket["oldest_waiting_days"] = _days_since(oldest)
        bucket["reviewed_share"] = _share(bucket["confirmed"], bucket["n_pages"])
        return bucket

    rows = []
    for domain_id, domain in names.items():
        bucket = finish(by_domain.get(domain_id, blank()))
        rows.append({"domain_id": domain_id, "name": domain["name"],
                     "curators": [c["display_name"] for c in domain["curators"]],
                     "stewarded": domain["stewarded"], **bucket})
    rows.sort(key=lambda r: (-r["awaiting"], r["name"].casefold()))

    unassigned = finish(by_domain.get(None, blank()))
    total = finish(total)

    documents = len(visible_document_ids)
    extracted = {r["document_id"] for r in store.query(
        "SELECT DISTINCT document_id FROM instance_index")}
    tensions = [t for t in store.query(
        "SELECT tension_id FROM tensions WHERE status IN ('open', 'accepted')")]

    out = {
        "pages": total,
        "domains": rows,
        "unassigned": unassigned,
        # Pages that need deciding and nobody has been asked to: the gap a
        # domain with no curator leaves.
        "unstewarded": [r["name"] for r in rows if r["n_pages"] and not r["stewarded"]],
        "documents": {"total": documents,
                      "extracted": len(extracted & visible_document_ids)},
        "open_tensions": len(tensions),
    }
    out["documents"]["unextracted"] = documents - out["documents"]["extracted"]
    if include_misses:
        out["misses"] = misses(store)
    return out
