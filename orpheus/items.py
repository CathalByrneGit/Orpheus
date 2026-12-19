"""Recorded items: what has been accepted, one row per name, at any size.

An item is a row in a type's table (a Person read from a document). The same
Person recorded from forty documents is forty rows; reading and editing them one
by one does not scale, and neither does a page per row. So this lists them
grouped by name within a type, filtered and paged in SQL, and edits a whole
group at once or one mention at a time. Every change goes through `review`, so
it lands in the history like any other correction.
"""

from __future__ import annotations

from . import bundle as bundle_mod
from . import review
from .store import Store
from .utils import OrpheusError, naive_key, require_string

PAGE = 50
MAX_PAGE = 200


def _named_tables(store: Store, type_id: str | None = None) -> list[tuple[str, str, str | None]]:
    """(type, table, name style) for every managed type that can hold a name."""
    bundle = bundle_mod.active(store)
    out = []
    for obj in (bundle_mod.managed_object_types(bundle) if bundle else []):
        table = bundle_mod.table_name(obj)
        if type_id and obj["id"] != type_id:
            continue
        if table and store.table_exists(table) and "name" in store.columns(table):
            out.append((obj["id"], table, bundle_mod.name_style(obj)))
    return out


def _key_sql(table_columns: list[str], prefix: str = "") -> str:
    p = prefix
    return (f"COALESCE(NULLIF({p}naive_key, ''), LOWER(TRIM({p}name)))"
            if "naive_key" in table_columns else f"LOWER(TRIM({p}name))")


def list_items(store: Store, *, type_id: str | None = None, status: str = "active",
               q: str | None = None, document_id: str | None = None,
               allowed: set[str] | None = None, page: int = 1, limit: int = PAGE) -> dict:
    """One row per (type, name), with how many mentions and documents back it."""
    limit = max(1, min(int(limit or PAGE), MAX_PAGE))
    page = max(1, int(page or 1))
    tables = _named_tables(store, type_id)
    parts, params = [], []
    for tid, table, _style in tables:
        key = _key_sql(store.columns(table))
        where = ["name IS NOT NULL", "TRIM(name) != ''"]
        wparams: list = []
        if status == "active":
            where.append("status != 'rejected'")
        elif status != "all":
            where.append("status = ?"); wparams.append(status)
        if q:
            where.append("LOWER(name) LIKE ?"); wparams.append(f"%{q.lower()}%")
        if document_id:
            where.append("document_id = ?"); wparams.append(document_id)
        if allowed is not None:
            if not allowed:
                continue
            where.append(f"document_id IN ({','.join('?' * len(allowed))})")
            wparams.extend(sorted(allowed))
        parts.append(
            f"SELECT ? AS type_id, {key} AS key, MIN(name) AS name, COUNT(*) AS n_mentions, "
            f"COUNT(DISTINCT document_id) AS n_documents, "
            f"SUM(status IN ('confirmed', 'amended')) AS n_decided, "
            f"SUM(status = 'unconfirmed') AS n_waiting "
            f'FROM "{table}" WHERE {" AND ".join(where)} GROUP BY {key}')
        params.extend([tid, *wparams])
    if not parts:
        return {"items": [], "n_total": 0, "page": page, "limit": limit, "types": []}
    union = " UNION ALL ".join(parts)
    total = store.scalar(f"SELECT COUNT(*) FROM ({union})", tuple(params)) or 0
    rows = store.query(
        f"SELECT * FROM ({union}) ORDER BY n_mentions DESC, name COLLATE NOCASE "
        f"LIMIT ? OFFSET ?", (*params, limit, (page - 1) * limit))
    return {"items": rows, "n_total": total, "page": page, "limit": limit,
            "types": [t for t, _, _ in _named_tables(store)]}


def mentions(store: Store, type_id: str, key: str,
             allowed: set[str] | None = None) -> list[dict]:
    """Every row behind one item, with where it was read."""
    found = _named_tables(store, type_id)
    if not found:
        raise OrpheusError(f"{type_id} has no named items.")
    _, table, _ = found[0]
    cols = store.columns(table)
    out = []
    for row in store.query(
            f'SELECT i.instance_id, i.document_id, i.status, i.source, i.name, '
            f'd.filename, (SELECT excerpt FROM provenance p WHERE p.instance_id = i.instance_id '
            f'ORDER BY p.confidence DESC, p.rowid LIMIT 1) AS excerpt, '
            f'(SELECT page_no FROM provenance p WHERE p.instance_id = i.instance_id '
            f'ORDER BY p.confidence DESC, p.rowid LIMIT 1) AS page_no '
            f'FROM "{table}" i LEFT JOIN documents d USING (document_id) '
            f'WHERE {_key_sql(cols, "i.")} = ? '
            f"AND i.status != 'rejected' ORDER BY d.filename, page_no", (key,)):
        if allowed is None or row["document_id"] in allowed:
            out.append(row)
    return out


def rename(store: Store, type_id: str, key: str, new_name: str, actor_id: str,
           allowed: set[str] | None = None, note: str | None = None) -> dict:
    """Give every mention of an item a new name. Renaming to a name that already
    exists merges the two, because items are grouped by name."""
    require_string(new_name, "name")
    rows = mentions(store, type_id, key, allowed)
    if not rows:
        raise OrpheusError("Nothing to rename: no such item, or none you may edit.")
    for row in rows:
        review.amend_instance(store, row["instance_id"], {"name": new_name.strip()},
                              actor_id, note=note or "renamed from Items")
    return {"renamed": len(rows), "name": new_name.strip(),
            "key": naive_key(new_name.strip())}


def remove(store: Store, type_id: str, key: str, actor_id: str,
           allowed: set[str] | None = None, note: str | None = None) -> dict:
    """Reject every mention. Kept in the history, gone from the list."""
    rows = mentions(store, type_id, key, allowed)
    if not rows:
        raise OrpheusError("Nothing to remove: no such item, or none you may edit.")
    for row in rows:
        review.reject_instance(store, row["instance_id"], actor_id,
                               note=note or "removed from Items")
    return {"removed": len(rows)}


def flat_items(store: Store, *, type_id: str | None = None, status: str = "active",
               document_id: str | None = None, q: str | None = None,
               can_view=None, limit: int = 100) -> dict:
    """Every recorded mention as one row, with everything a reader asks next.

    Name, type, state, where it was read and the quotation, who decided it, and
    whether it sits under a wiki page. For a reader (a person or an agent) that
    wants "the people" in one query rather than a join across five tables.
    """
    limit = max(1, min(int(limit or 100), 500))
    rows: list[dict] = []
    for tid, table, _style in _named_tables(store, type_id):
        where, params = ["i.name IS NOT NULL", "TRIM(i.name) != ''"], []
        if status == "active":
            where.append("i.status != 'rejected'")
        elif status != "all":
            where.append("i.status = ?"); params.append(status)
        if document_id:
            where.append("i.document_id = ?"); params.append(document_id)
        if q:
            where.append("(LOWER(i.name) LIKE ? OR EXISTS (SELECT 1 FROM provenance p "
                         "WHERE p.instance_id = i.instance_id AND LOWER(p.excerpt) LIKE ?))")
            params.extend([f"%{q.lower()}%"] * 2)
        for r in store.query(
                f'SELECT ? AS type_id, i.instance_id, i.name, i.status, i.source, i.document_id, '
                f'd.filename, '
                f'(SELECT excerpt FROM provenance p WHERE p.instance_id = i.instance_id '
                f' ORDER BY p.confidence DESC, p.rowid LIMIT 1) AS quote, '
                f'(SELECT page_no FROM provenance p WHERE p.instance_id = i.instance_id '
                f' ORDER BY p.confidence DESC, p.rowid LIMIT 1) AS page_no, '
                f'COALESCE((SELECT a.display_name FROM suggestions s JOIN actors a '
                f'  ON a.actor_id = s.decided_by WHERE s.instance_id = i.instance_id), '
                f'(SELECT a.display_name FROM actors a WHERE a.actor_id = i.amended_by), '
                f'(SELECT a.display_name FROM edit_history h JOIN actors a ON a.actor_id = h.edited_by '
                f' WHERE h.row_id = i.instance_id ORDER BY h.seq LIMIT 1)) AS decided_by, '
                f'(SELECT m.entity_id FROM entity_mentions m WHERE m.instance_id = i.instance_id '
                f' AND m.unlinked_at IS NULL LIMIT 1) AS entity_id '
                f'FROM "{table}" i LEFT JOIN documents d USING (document_id) '
                f'WHERE {" AND ".join(where)} ORDER BY LOWER(i.name), d.filename',
                (tid, *params)):
            if can_view is None or can_view(r["document_id"]):
                has_page = bool(r.pop("entity_id"))
                rows.append({**r, "has_page": has_page})
    return {"items": rows[:limit], "n_total": len(rows), "truncated": len(rows) > limit}


def overview(store: Store, can_view=None) -> dict:
    """What the store holds, in counts, and said plainly when a count is zero."""
    counts: dict[str, dict[str, int]] = {}
    for tid, table, _s in _named_tables(store):
        counts[tid] = {r["status"]: r["n"] for r in store.query(
            f'SELECT status, COUNT(*) n FROM "{table}" GROUP BY status')}
    pages = {f"{r['type_id']} ({r['status']})": r["n"] for r in store.query(
        "SELECT type_id, status, COUNT(*) n FROM entities WHERE merged_into IS NULL "
        "GROUP BY type_id, status")}
    bundle = bundle_mod.active(store)
    known = {o["id"] for o in (bundle_mod.managed_object_types(bundle) if bundle else [])}
    offered = {r["type_id"]: r["n"] for r in store.query(
        "SELECT type_id, COUNT(*) n FROM suggestions WHERE status = 'offered' GROUP BY type_id")}
    n_items = sum(sum(v.values()) - v.get("rejected", 0) for v in counts.values())
    n_pages = sum(pages.values())
    n_docs = store.scalar("SELECT COUNT(*) FROM documents WHERE redacted_at IS NULL") or 0
    return {
        "documents": n_docs,
        "items_by_type_and_status": counts,
        "pages_by_type_and_status": pages,
        "suggestions_offered": {t: {"count": n, "in_ontology": t in known}
                                for t, n in offered.items()},
        "summary": (f"{n_docs} document(s). {n_items} recorded item(s) and {n_pages} wiki "
                    f"page(s)" + (" — items exist but none has a page yet." if n_items and not n_pages
                                  else ".") +
                    (f" {sum(offered.values())} suggestion(s) still offered, "
                     f"{sum(n for t, n in offered.items() if t not in known)} of a kind the "
                     "ontology does not have." if offered else "")),
    }


def make_page(store: Store, type_id: str, key: str, actor_id: str,
              allowed: set[str] | None = None) -> dict:
    """Give an item a wiki page and put every mention of it under that page.

    Joins the page already holding this name if there is one, otherwise makes
    one. A person asking for this is asserting that the mentions are one thing,
    so the page and the links are recorded as theirs. Mentions already under a
    page are left where they are.
    """
    from . import entities as entities_mod
    store.assert_writable()
    bundle = bundle_mod.active(store)
    if not bundle or type_id not in bundle_mod.implementing_types(bundle, "Named"):
        raise OrpheusError(f"{type_id} is not a kind of thing that has wiki pages.")
    rows = mentions(store, type_id, key, allowed)
    if not rows:
        raise OrpheusError("No such item, or none of its documents are yours to edit.")
    label = rows[0]["name"]
    page = store.one(
        "SELECT entity_id FROM entities WHERE type_id = ? AND naive_key = ? "
        "AND status != 'rejected' AND merged_into IS NULL",
        (type_id, entities_mod._key(store, type_id, label, bundle)))
    created = page is None
    with store.transaction():
        page_id = (page["entity_id"] if page else
                   entities_mod.create_entity(store, type_id, label, actor_id=actor_id))
        linked = 0
        for row in rows:
            if store.scalar("SELECT 1 FROM entity_mentions WHERE instance_id = ? "
                            "AND unlinked_at IS NULL", (row["instance_id"],)):
                continue
            entities_mod.link_mention(store, page_id, row["instance_id"],
                                      actor_id=actor_id, basis="human")
            linked += 1
    return {"entity_id": page_id, "name": label, "created": created,
            "mentions_linked": linked, "n_mentions": len(rows)}
