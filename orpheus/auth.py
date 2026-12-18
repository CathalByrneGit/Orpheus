"""Who is asking, and what they may see.

Two layers, deliberately separate. **Identity** — actors and the tokens that
authenticate them — is thin and replaceable: `upsert_actor()` is where any
external provider lands, and `datasette-accounts` is the candidate for taking it
over entirely. **Authorisation** — who may see which document — is Orpheus's
own, because it is about documents rather than about people.

The permission rule is written once, in `can()`, and emitted as SQL by
`permission_sql()` for `visible_documents()`. One rule, two consumers, so a list
and a single check cannot drift apart.

It does **not** reach Datasette's own pages -- the table browser, the SQL
console, the exports. `permission_resources_sql` works on databases, tables and
queries, not rows, so it cannot carry this rule; `exposure.py` is what guards
those, and it is deliberately coarser. See `docs/notes/raw-access.md`.
"""

from __future__ import annotations

import hashlib
import secrets

from .audit import record_edit
from .rubric import ACTIONS, SHARE_ROLES, VISIBILITY
from .store import Store
from .utils import (NotFound, OrpheusError, PermissionDenied, new_id, now,
                    require_choice, require_string, to_json)


# Identity providers that are not people. An actor filed under one of these is
# the deployment acting on its own behalf -- so far, only the scheduler -- and
# the whole point of giving it a row is that `created_by` can tell the
# difference. Named here rather than in `scheduled.py` because the rule this
# list governs is an auth rule, and because `scheduled` imports `auth`.
MACHINE_IDPS = ("orpheus-scheduled",)


# ---------------------------------------------------------------------------
# Actors
# ---------------------------------------------------------------------------

def create_actor(store: Store, display_name: str, email: str | None = None,
                 idp: str | None = None, external_id: str | None = None,
                 departments: list[str] | None = None, is_admin: bool = False,
                 actor_id: str | None = None) -> str:
    store.assert_writable()
    require_string(display_name, "display_name")
    actor_id = actor_id or new_id("act")
    store.insert("actors", {
        "actor_id": actor_id,
        "display_name": display_name,
        "email": email,
        "idp": idp,
        "external_id": external_id,
        "departments_json": to_json(departments) if departments else None,
        "is_admin": 1 if is_admin else 0,
        "created_at": now(),
    })
    return actor_id


def upsert_actor(store: Store, idp: str, external_id: str, display_name: str,
                 email: str | None = None,
                 departments: list[str] | None = None,
                 is_admin: bool | None = None) -> str:
    """Where an external identity provider lands.

    Kept as one function so that adopting a provider — `datasette-accounts`,
    an SSO, anything — is a change here and nowhere else. The plugin calls it
    on every sign-in, so an identity that already exists is updated rather than
    duplicated: the key is `(idp, external_id)`, not the display name, because
    people are renamed and the rows they created must not be orphaned by it.

    `is_admin` is left alone when None, so a person promoted inside Orpheus
    keeps that promotion under a provider that has no opinion about admins.
    Pass it, and the provider becomes the authority — which is what keeps
    `can()` and `permission_sql()` agreeing, since the SQL can only read the
    `actors` row and never sees what the provider said.
    """
    store.assert_writable()
    existing = store.one(
        "SELECT actor_id FROM actors WHERE idp = ? AND external_id = ?",
        (idp, external_id))
    if existing:
        store.execute(
            "UPDATE actors SET display_name = ?, email = ?, departments_json = ? "
            "WHERE actor_id = ?",
            (display_name, email, to_json(departments) if departments else None,
             existing["actor_id"]))
        if is_admin is not None:
            store.execute("UPDATE actors SET is_admin = ? WHERE actor_id = ?",
                          (1 if is_admin else 0, existing["actor_id"]))
        return existing["actor_id"]
    return create_actor(store, display_name, email, idp, external_id, departments,
                        is_admin=bool(is_admin))


def get_actor(store: Store, actor_id: str) -> dict | None:
    return store.one("SELECT * FROM actors WHERE actor_id = ?", (actor_id,))


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------

def hash_token(token: str) -> str:
    """Only the hash is stored, so the database never holds a usable credential."""
    return hashlib.sha256(f"orpheus:{token}".encode()).hexdigest()


def create_token(store: Store, actor_id: str, label: str | None = None,
                 expires_at: str | None = None) -> dict:
    """Mint a token. The raw value is returned once and never stored."""
    store.assert_writable()
    actor = get_actor(store, actor_id)
    if actor is None:
        raise NotFound(f"No actor {actor_id!r}.")
    # A machine actor is a label on rows the deployment wrote for itself, not
    # an account. It exists so `created_by` on a scheduled proposal says
    # "scheduled" rather than borrowing whichever administrator happened to
    # configure the schedule -- and the moment it can hold a credential it
    # stops being a label and becomes a way in that nobody is watching.
    if actor["idp"] in MACHINE_IDPS:
        raise OrpheusError(
            f"{actor['display_name']!r} is a machine actor ({actor['idp']}). It "
            "names work the deployment did on its own behalf; it cannot hold a "
            "token, and nothing can sign in as it.")
    raw = secrets.token_urlsafe(32)
    token_id = new_id("tok")
    store.insert("actor_tokens", {
        "token_id": token_id,
        "actor_id": actor_id,
        "token_hash": hash_token(raw),
        "label": label,
        "created_at": now(),
        "expires_at": expires_at,
    })
    return {"token_id": token_id, "actor_id": actor_id, "token": raw,
            "label": label, "expires_at": expires_at}


def revoke_token(store: Store, token_id: str, actor_id: str | None = None) -> bool:
    store.assert_writable()
    cursor = store.execute(
        "UPDATE actor_tokens SET revoked_at = ? WHERE token_id = ? AND revoked_at IS NULL",
        (now(), token_id))
    return cursor.rowcount > 0


def authenticate(store: Store, token: str | None) -> dict | None:
    """Resolve a token to an actor, or None.

    Returns None rather than raising for every failure mode — missing, revoked,
    expired, unknown — because the caller turns all of them into the same 401
    and distinguishing them in the reply tells an attacker which tokens exist.
    """
    if not token:
        return None
    row = store.one(
        "SELECT actor_id, expires_at, revoked_at FROM actor_tokens WHERE token_hash = ?",
        (hash_token(token),))
    if row is None or row["revoked_at"]:
        return None
    if row["expires_at"] and row["expires_at"] < now():
        return None
    return get_actor(store, row["actor_id"])


# ---------------------------------------------------------------------------
# Per-document permissions
# ---------------------------------------------------------------------------

def can(store: Store, actor: dict | None, document_id: str, action: str) -> bool:
    """Whether this actor may do this to this document.

    The one rule. `permission_sql()` below emits the same logic as SQL for
    Datasette, and the tests hold the two to agreeing.
    """
    require_choice(action, ACTIONS, "action")
    if not actor or not actor.get("actor_id"):
        return False
    if actor.get("is_admin"):
        return True

    document = store.one(
        "SELECT created_by, visibility FROM documents WHERE document_id = ?",
        (document_id,))
    if document is None:
        return False
    if document["created_by"] and document["created_by"] == actor["actor_id"]:
        return True

    # Sharing and deleting stay with the owner and administrators: a share
    # cannot be used to widen a share.
    if action in ("share", "delete"):
        return False

    share = store.one(
        "SELECT role FROM document_shares WHERE document_id = ? AND actor_id = ?",
        (document_id, actor["actor_id"]))
    if share:
        if action == "view":
            return True
        if action == "edit":
            return share["role"] == "editor"

    visibility = document["visibility"] or "private"
    if visibility == "link-view":
        return action == "view"
    if visibility == "link-edit":
        return action in ("view", "edit")
    return False


def require(store: Store, actor: dict | None, document_id: str, action: str) -> None:
    if not can(store, actor, document_id, action):
        raise PermissionDenied(
            f"Not permitted to {action} document {document_id}. Ask its owner for access.")


# ---------------------------------------------------------------------------
# Deciding on pages: domains and their curators
# ---------------------------------------------------------------------------
#
# Separate from `can()` on purpose. `can()` answers what a person may do with a
# *document*; this answers who may *decide* on a wiki page -- confirm it, reject
# it, rename it, merge it. Seeing a page is still the documents' rule
# (`visibility.py`); a domain governs deciding and nothing else.

def can_curate(store: Store, actor: dict | None, entity_id: str) -> bool:
    """May this person decide on this page?

    Everyone may if the page's domain has no curators or it has no domain --
    which is every page in a store that has not set any up. Once a domain has
    curators, only they and administrators may. No actor is never a curator.
    """
    if actor and actor.get("is_admin"):
        return True
    from . import domains
    domain = domains.domain_of(store, entity_id)
    if domain is None or not domains.is_stewarded(store, domain["domain_id"]):
        return True
    if not actor:
        return False
    return store.scalar(
        "SELECT 1 FROM domain_curators WHERE domain_id = ? AND actor_id = ?",
        (domain["domain_id"], actor.get("actor_id"))) is not None


def require_curator(store: Store, actor: dict | None, entity_id: str) -> None:
    if can_curate(store, actor, entity_id):
        return
    from . import domains
    domain = domains.domain_of(store, entity_id)
    names = ", ".join(c["display_name"] for c in
                      domains.curators_of(store, domain["domain_id"]))
    raise PermissionDenied(
        f"Pages in {domain['name']} are decided by its curators: {names}. "
        "You can read this page; ask one of them to confirm or change it.")


def can_manage_domain(store: Store, actor: dict | None, domain_id: str) -> bool:
    """Administrators, and the curators of that domain, who may hand the work on."""
    if actor and actor.get("is_admin"):
        return True
    return bool(actor) and store.scalar(
        "SELECT 1 FROM domain_curators WHERE domain_id = ? AND actor_id = ?",
        (domain_id, actor.get("actor_id"))) is not None


def can_work_gap(store: Store, actor: dict | None, gap: dict) -> bool:
    """May this person see and act on this knowledge gap?

    Administrators, and the curators of the gap's domain. A gap nobody has
    routed yet is for administrators: it is what somebody typed, and nobody has
    yet said whose area it is.
    """
    if actor and actor.get("is_admin"):
        return True
    if not actor or not gap.get("domain_id"):
        return False
    return store.scalar(
        "SELECT 1 FROM domain_curators WHERE domain_id = ? AND actor_id = ?",
        (gap["domain_id"], actor.get("actor_id"))) is not None


def can_work_feedback(store: Store, actor: dict | None, entity_id: str) -> bool:
    """May this person read and settle feedback on this page?

    Administrators, and the curators of the page's domain. Not "anyone who may
    decide on it": a page in an open domain is decidable by everyone, and feedback
    on it should not be broadcast to everyone.
    """
    if actor and actor.get("is_admin"):
        return True
    if not actor:
        return False
    from . import domains
    domain = domains.domain_of(store, entity_id)
    if domain is None:
        return False
    return store.scalar(
        "SELECT 1 FROM domain_curators WHERE domain_id = ? AND actor_id = ?",
        (domain["domain_id"], actor.get("actor_id"))) is not None


def share_document(store: Store, document_id: str, actor_id: str,
                   role: str, granted_by: dict | str) -> str:
    store.assert_writable()
    require_choice(role, SHARE_ROLES, "role")
    granter = granted_by if isinstance(granted_by, dict) else get_actor(store, granted_by)
    require(store, granter, document_id, "share")
    if get_actor(store, actor_id) is None:
        raise NotFound(f"No actor {actor_id!r}.")

    with store.transaction():
        store.execute(
            "INSERT INTO document_shares (document_id, actor_id, role, "
            "granted_by, granted_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(document_id, actor_id) DO UPDATE SET role = excluded.role, "
            "granted_by = excluded.granted_by, granted_at = excluded.granted_at",
            (document_id, actor_id, role, granter["actor_id"], now()))
        # The share has no id of its own -- (document, actor) is the key -- so
        # the history is keyed on the pair.
        record_edit(store, "document_shares", f"{document_id}:{actor_id}",
                    document_id, "share", new={"actor_id": actor_id, "role": role},
                    actor_id=granter["actor_id"])
    return f"{document_id}:{actor_id}"


def unshare_document(store: Store, document_id: str, actor_id: str,
                     revoked_by: dict | str) -> bool:
    store.assert_writable()
    revoker = revoked_by if isinstance(revoked_by, dict) else get_actor(store, revoked_by)
    require(store, revoker, document_id, "share")
    with store.transaction():
        cursor = store.execute(
            "DELETE FROM document_shares WHERE document_id = ? AND actor_id = ?",
            (document_id, actor_id))
        if cursor.rowcount:
            record_edit(store, "document_shares", f"{document_id}:{actor_id}",
                        document_id, "unshare",
                        previous={"actor_id": actor_id}, actor_id=revoker["actor_id"])
    return cursor.rowcount > 0


def set_visibility(store: Store, document_id: str, visibility: str,
                   actor_id: str) -> str:
    store.assert_writable()
    require_choice(visibility, VISIBILITY, "visibility")
    actor = get_actor(store, actor_id)
    require(store, actor, document_id, "share")
    before = store.scalar("SELECT visibility FROM documents WHERE document_id = ?",
                          (document_id,))
    with store.transaction():
        store.execute("UPDATE documents SET visibility = ? WHERE document_id = ?",
                      (visibility, document_id))
        record_edit(store, "documents", document_id, document_id, "visibility",
                    previous={"visibility": before}, new={"visibility": visibility},
                    actor_id=actor_id)
    return visibility


def visible_documents(store: Store, actor: dict | None, limit: int = 100,
                      action: str = "view") -> list[dict]:
    """Documents this actor may act on, via the same rule as `can()`.

    `action` exists because "what may I read" and "what may I correct" are
    different lists, and a queue that offers work on the first is a queue whose
    every second card is refused when the person tries to act on it. A viewer
    can read a shared document and cannot amend a row in it.
    """
    require_choice(action, ACTIONS, "action")
    if not actor or not actor.get("actor_id"):
        return []
    sql = permission_sql(action).replace(
        "SELECT d.document_id AS resource",
        "SELECT d.document_id, d.filename, d.doc_type, d.review_status, d.date_added")
    return store.query(sql + " ORDER BY d.date_added DESC LIMIT :limit",
                       {"actor_id": actor["actor_id"], "limit": limit})


def permission_sql(action: str = "view") -> str:
    """The same rule as `can()`, as SQL for Datasette.

    Feeds `visible_documents()`, so a list and a single `can()` enforce one rule
    rather than two copies that drift.

    **Not** what guards Datasette's own pages, and this docstring used to say it
    was. `permission_resources_sql` yields `(parent, child, allow, reason)` --
    databases, tables, queries -- so it cannot express "this document and not
    that one", and Datasette's one row-level hook is applied by the table view
    but not by a row's own page. `orpheus/exposure.py` is the coarser rule that
    closes every door at once.
    """
    require_choice(action, ("view", "edit"), "action")
    visibility = "('link-view', 'link-edit')" if action == "view" else "('link-edit')"
    share_clause = "" if action == "view" else " AND s.role = 'editor'"
    return (
        f"-- Documents an actor may {action}. Bind :actor_id.\n"
        "SELECT d.document_id AS resource\n"
        "FROM documents d\n"
        "LEFT JOIN actors a ON a.actor_id = :actor_id\n"
        "WHERE a.actor_id IS NOT NULL\n"
        "  AND (\n"
        "    a.is_admin = 1\n"
        "    OR d.created_by = :actor_id\n"
        f"    OR d.visibility IN {visibility}\n"
        "    OR EXISTS (\n"
        "      SELECT 1 FROM document_shares s\n"
        f"      WHERE s.document_id = d.document_id AND s.actor_id = :actor_id{share_clause}\n"
        "    )\n"
        "  )"
    )
