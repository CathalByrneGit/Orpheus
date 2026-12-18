"""Domains: who is authoritative for which pages.

A domain is a business area -- Finance, Legal, Procurement. It does two things
and only two.

**It groups pages.** Object types are assigned to a domain as the default home
of their pages, and one page can be moved to another. Every page has at most one
*effective* domain: its own assignment if it has one, else its type's, else none.

**It says who decides.** A domain with curators is *stewarded*: only those
people, and administrators, may confirm, reject, rename, describe or merge its
pages. Anybody who can see a page can still open it and read it, and can still
propose one -- stewardship governs deciding, not looking, and not suggesting. A
domain with no curators is open and behaves exactly as every page did before
this module existed, which is what makes adding it safe for a store that does
not use it.

The check is `auth.can_curate`, because permissions are decided in `auth.py`.
This module owns the rows and the reads.

Two things it deliberately does not do:

- **Hide anything.** What a person may *see* is still the documents' rule, in
  `visibility.py`. A domain is not a visibility boundary, and treating it as one
  would give two rules for the same question that could disagree.
- **Nest.** Databricks has subdomains; a flat list is enough until somebody has
  a page that needs two stewards, and a tree makes "who decides" a question of
  inheritance. A page that belongs to two areas is a sign the areas are cut
  wrong.

Everything a person does here is written to `edit_history`, including each
removal -- the rows are deleted, the fact that they existed is not.
"""

from __future__ import annotations

from .audit import record_edit
from .store import Store
from .utils import NotFound, OrpheusError, new_id, now, require_string

#: Every live page and the domain it effectively belongs to. A retired domain
#: assigns nothing: pages fall back to their type's domain, then to none.
_EFFECTIVE = """
SELECT e.entity_id, e.type_id, e.status,
       COALESCE(
         (SELECT ed.domain_id FROM entity_domains ed
            JOIN domains d ON d.domain_id = ed.domain_id AND d.retired_at IS NULL
           WHERE ed.entity_id = e.entity_id),
         (SELECT dt.domain_id FROM domain_types dt
            JOIN domains d ON d.domain_id = dt.domain_id AND d.retired_at IS NULL
           WHERE dt.type_id = e.type_id)) AS domain_id
FROM entities e
WHERE e.merged_into IS NULL
"""


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def get_domain(store: Store, domain_id: str, include_retired: bool = False) -> dict:
    row = store.one("SELECT * FROM domains WHERE domain_id = ?", (domain_id,))
    if row is None or (row["retired_at"] and not include_retired):
        raise NotFound(f"No domain {domain_id!r}.")
    return dict(row)


def curators_of(store: Store, domain_id: str) -> list[dict]:
    return [dict(r) for r in store.query(
        "SELECT c.actor_id, a.display_name, c.granted_by, c.granted_at "
        "FROM domain_curators c JOIN actors a ON a.actor_id = c.actor_id "
        "WHERE c.domain_id = ? ORDER BY a.display_name", (domain_id,))]


def is_stewarded(store: Store, domain_id: str | None) -> bool:
    """Whether anybody has been made responsible for this domain.

    Counts every curator row, disabled people included. A departed curator
    leaves the domain locked to administrators until somebody replaces them,
    which is a nuisance; counting only the active would open it the moment the
    last one left, which is the unsafe direction to fail in.
    """
    return bool(domain_id) and store.scalar(
        "SELECT 1 FROM domain_curators WHERE domain_id = ? LIMIT 1",
        (domain_id,)) is not None


def domain_of(store: Store, entity_id: str) -> dict | None:
    """The domain a page effectively belongs to, following a merge."""
    row = store.one(
        "SELECT COALESCE(e.merged_into, e.entity_id) AS landed FROM entities e "
        "WHERE e.entity_id = ?", (entity_id,))
    if row is None:
        return None
    found = store.one(
        "SELECT domain_id FROM (" + _EFFECTIVE + ") WHERE entity_id = ?",
        (row["landed"],))
    if not found or not found["domain_id"]:
        return None
    return get_domain(store, found["domain_id"])


def domains_for(store: Store, entity_ids: list[str] | None = None) -> dict[str, str]:
    """`{entity_id: domain_id}` for pages that have one. For annotating lists."""
    rows = store.query("SELECT entity_id, domain_id FROM (" + _EFFECTIVE
                       + ") WHERE domain_id IS NOT NULL")
    wanted = set(entity_ids) if entity_ids is not None else None
    return {r["entity_id"]: r["domain_id"] for r in rows
            if wanted is None or r["entity_id"] in wanted}


def list_domains(store: Store, include_retired: bool = False) -> list[dict]:
    """Every domain with its curators, types and how much of it is unchecked."""
    clause = "" if include_retired else "WHERE retired_at IS NULL"
    domains = [dict(r) for r in store.query(
        f"SELECT * FROM domains {clause} ORDER BY name COLLATE NOCASE")]
    counts: dict[str, dict] = {}
    for row in store.query(
            "SELECT domain_id, COUNT(*) AS n_pages, "
            "SUM(CASE WHEN status = 'unconfirmed' THEN 1 ELSE 0 END) AS n_awaiting "
            "FROM (" + _EFFECTIVE + ") WHERE domain_id IS NOT NULL "
            "AND status != 'rejected' GROUP BY domain_id"):
        counts[row["domain_id"]] = row
    for domain in domains:
        found = counts.get(domain["domain_id"])
        domain["n_pages"] = found["n_pages"] if found else 0
        domain["n_awaiting"] = (found["n_awaiting"] or 0) if found else 0
        domain["curators"] = curators_of(store, domain["domain_id"])
        domain["stewarded"] = bool(domain["curators"])
        domain["types"] = [r["type_id"] for r in store.query(
            "SELECT type_id FROM domain_types WHERE domain_id = ? ORDER BY type_id",
            (domain["domain_id"],))]
    return domains


def all_types(store: Store) -> list[dict]:
    """Every type a page can have, and the domain it defaults into, if any."""
    from . import bundle as bundle_mod
    known = {r["type_id"] for r in store.query("SELECT DISTINCT type_id FROM entities")}
    bundle = bundle_mod.active(store)
    if bundle:
        known |= {o["id"] for o in bundle.get("objects", [])
                  if (o.get("extensions", {}).get("orpheus") or {}).get("managed")}
    homes = {r["type_id"]: r["domain_id"] for r in store.query(
        "SELECT dt.type_id, dt.domain_id FROM domain_types dt "
        "JOIN domains d ON d.domain_id = dt.domain_id AND d.retired_at IS NULL")}
    return [{"type_id": t, "domain_id": homes.get(t)} for t in sorted(known)]


def people(store: Store) -> list[dict]:
    """Who can be made a curator: people, not scheduled tasks, not the disabled."""
    from .auth import MACHINE_IDPS
    marks = ",".join("?" * len(MACHINE_IDPS))
    return [dict(r) for r in store.query(
        "SELECT actor_id, display_name FROM actors WHERE disabled_at IS NULL "
        f"AND (idp IS NULL OR idp NOT IN ({marks})) ORDER BY display_name",
        MACHINE_IDPS)]


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def create_domain(store: Store, name: str, actor_id: str,
                  description: str | None = None) -> str:
    store.assert_writable()
    require_string(name, "name")
    name = name.strip()
    if store.scalar("SELECT 1 FROM domains WHERE name = ? COLLATE NOCASE "
                    "AND retired_at IS NULL", (name,)):
        raise OrpheusError(f"There is already a domain called {name!r}.")
    domain_id = new_id("dom")
    with store.transaction():
        store.insert("domains", {
            "domain_id": domain_id, "name": name,
            "description": (description or "").strip() or None,
            "created_by": actor_id, "created_at": now()})
        record_edit(store, "domains", domain_id, None, "domain_created",
                    new={"name": name}, actor_id=actor_id)
    return domain_id


def update_domain(store: Store, domain_id: str, actor_id: str,
                  name: str | None = None, description: str | None = None) -> dict:
    """Rename or re-describe. What was typed is stored, including a cleared
    description."""
    store.assert_writable()
    before = get_domain(store, domain_id)
    changes: dict = {}
    if name is not None:
        require_string(name, "name")
        name = name.strip()
        if name.lower() != before["name"].lower() and store.scalar(
                "SELECT 1 FROM domains WHERE name = ? COLLATE NOCASE "
                "AND retired_at IS NULL", (name,)):
            raise OrpheusError(f"There is already a domain called {name!r}.")
        changes["name"] = name
    if description is not None:
        changes["description"] = description.strip() or None
    changes = {k: v for k, v in changes.items() if v != before[k]}
    if not changes:
        return before
    with store.transaction():
        for column, value in changes.items():
            store.execute(f"UPDATE domains SET {column} = ? WHERE domain_id = ?",
                          (value, domain_id))
        record_edit(store, "domains", domain_id, None, "domain_updated",
                    previous={k: before[k] for k in changes}, new=changes,
                    actor_id=actor_id)
    return get_domain(store, domain_id)


def retire_domain(store: Store, domain_id: str, actor_id: str,
                  note: str | None = None) -> dict:
    """Take a domain out of use. Its pages fall back to their type's domain, or
    to none, and its curators stop mattering -- a retired domain governs
    nothing. The row stays, because its name is in the history."""
    store.assert_writable()
    before = get_domain(store, domain_id)
    with store.transaction():
        store.execute("UPDATE domains SET retired_at = ? WHERE domain_id = ?",
                      (now(), domain_id))
        record_edit(store, "domains", domain_id, None, "domain_retired",
                    previous={"name": before["name"]}, actor_id=actor_id,
                    note=note)
    return get_domain(store, domain_id, include_retired=True)


def assign_type(store: Store, domain_id: str, type_id: str, actor_id: str) -> dict:
    """Make `domain_id` the default home of every page of `type_id`.

    A type is in one domain at a time, so assigning it again moves it, and the
    move is recorded with where it came from. Pages that were individually
    placed elsewhere stay where they were put.
    """
    store.assert_writable()
    require_string(type_id, "type_id")
    get_domain(store, domain_id)
    known = {r["type_id"] for r in store.query("SELECT DISTINCT type_id FROM entities")}
    from . import bundle as bundle_mod
    bundle = bundle_mod.active(store)
    if bundle:
        known |= {o["id"] for o in bundle.get("objects", [])}
    if type_id not in known:
        raise NotFound(f"No type {type_id!r} in this store.")
    previous = store.one("SELECT domain_id FROM domain_types WHERE type_id = ?",
                         (type_id,))
    if previous and previous["domain_id"] == domain_id:
        return {"type_id": type_id, "domain_id": domain_id}
    with store.transaction():
        store.execute("DELETE FROM domain_types WHERE type_id = ?", (type_id,))
        store.insert("domain_types", {"type_id": type_id, "domain_id": domain_id,
                                      "assigned_by": actor_id,
                                      "assigned_at": now()})
        record_edit(store, "domain_types", type_id, None, "domain_type_assigned",
                    previous={"domain_id": previous["domain_id"]} if previous else None,
                    new={"domain_id": domain_id}, actor_id=actor_id)
    return {"type_id": type_id, "domain_id": domain_id}


def unassign_type(store: Store, type_id: str, actor_id: str) -> bool:
    store.assert_writable()
    previous = store.one("SELECT domain_id FROM domain_types WHERE type_id = ?",
                         (type_id,))
    if previous is None:
        return False
    with store.transaction():
        store.execute("DELETE FROM domain_types WHERE type_id = ?", (type_id,))
        record_edit(store, "domain_types", type_id, None, "domain_type_removed",
                    previous={"domain_id": previous["domain_id"]},
                    actor_id=actor_id)
    return True


def assign_entity(store: Store, entity_id: str, domain_id: str | None,
                  actor_id: str) -> dict:
    """Place one page in a domain, or with `None` clear its own placement so it
    follows its type again."""
    store.assert_writable()
    found = store.one("SELECT entity_id, merged_into FROM entities WHERE entity_id = ?",
                      (entity_id,))
    if found is None:
        raise NotFound(f"No entity {entity_id!r}.")
    if found["merged_into"]:
        raise OrpheusError(
            f"{entity_id} was merged into {found['merged_into']}; place that "
            "page instead.")
    if domain_id:
        get_domain(store, domain_id)
    previous = store.one("SELECT domain_id FROM entity_domains WHERE entity_id = ?",
                         (entity_id,))
    if (previous["domain_id"] if previous else None) == (domain_id or None):
        return {"entity_id": entity_id, "domain_id": domain_id or None}
    with store.transaction():
        store.execute("DELETE FROM entity_domains WHERE entity_id = ?", (entity_id,))
        if domain_id:
            store.insert("entity_domains", {
                "entity_id": entity_id, "domain_id": domain_id,
                "assigned_by": actor_id, "assigned_at": now()})
        record_edit(store, "entity_domains", entity_id, None,
                    "entity_domain_set" if domain_id else "entity_domain_cleared",
                    previous={"domain_id": previous["domain_id"]} if previous else None,
                    new={"domain_id": domain_id} if domain_id else None,
                    actor_id=actor_id)
    return {"entity_id": entity_id, "domain_id": domain_id or None}


def add_curator(store: Store, domain_id: str, curator_id: str,
                actor_id: str) -> list[dict]:
    store.assert_writable()
    get_domain(store, domain_id)
    person = store.one("SELECT actor_id, disabled_at, idp FROM actors WHERE actor_id = ?",
                       (curator_id,))
    if person is None:
        raise NotFound(f"No actor {curator_id!r}.")
    if person["disabled_at"]:
        raise OrpheusError("That account is disabled.")
    from .auth import MACHINE_IDPS
    if person["idp"] in MACHINE_IDPS:
        raise OrpheusError("A scheduled task is not a person, so it cannot "
                           "curate a domain.")
    if not store.scalar("SELECT 1 FROM domain_curators WHERE domain_id = ? "
                        "AND actor_id = ?", (domain_id, curator_id)):
        with store.transaction():
            store.insert("domain_curators", {
                "domain_id": domain_id, "actor_id": curator_id,
                "granted_by": actor_id, "granted_at": now()})
            record_edit(store, "domain_curators", f"{domain_id}:{curator_id}",
                        None, "domain_curator_added",
                        new={"actor_id": curator_id}, actor_id=actor_id)
    return curators_of(store, domain_id)


def remove_curator(store: Store, domain_id: str, curator_id: str, actor_id: str,
                   allow_last: bool = True) -> list[dict]:
    """Stop a person curating a domain.

    Removing the last curator makes the domain open to everyone again. That is
    a real change in who may decide, so a caller that is not an administrator
    passes `allow_last=False` and is refused instead.
    """
    store.assert_writable()
    get_domain(store, domain_id)
    present = curators_of(store, domain_id)
    if curator_id not in {c["actor_id"] for c in present}:
        return present
    if len(present) == 1 and not allow_last:
        raise OrpheusError(
            "That is the only curator, and removing them would let anyone "
            "decide on this domain's pages. Add another curator first, or ask "
            "an administrator.")
    with store.transaction():
        store.execute("DELETE FROM domain_curators WHERE domain_id = ? "
                      "AND actor_id = ?", (domain_id, curator_id))
        record_edit(store, "domain_curators", f"{domain_id}:{curator_id}", None,
                    "domain_curator_removed", previous={"actor_id": curator_id},
                    actor_id=actor_id)
    return curators_of(store, domain_id)


def awaiting(store: Store, actor_id: str, limit: int = 100) -> list[dict]:
    """Unconfirmed pages in the domains this person curates: their queue."""
    return [dict(r) for r in store.query(
        "SELECT x.entity_id, e.canonical_name, e.type_id, x.domain_id, d.name AS domain "
        "FROM (" + _EFFECTIVE + ") x "
        "JOIN entities e ON e.entity_id = x.entity_id "
        "JOIN domains d ON d.domain_id = x.domain_id "
        "JOIN domain_curators c ON c.domain_id = x.domain_id AND c.actor_id = ? "
        "WHERE x.status = 'unconfirmed' ORDER BY d.name, e.canonical_name "
        f"LIMIT {int(limit)}", (actor_id,))]
