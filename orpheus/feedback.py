"""What readers -- mostly agents -- say about a page, sent to who decides on it.

An agent that reads a page and finds it wrong, stale or missing something has
nowhere to say so, and the next agent finds the same fault. This is the place: a
short note of one of four kinds, attached to the page, seen by the people who
curate it.

It changes nothing. Feedback never edits a page, confirms or rejects anything, or
counts as a document's say-so; it is a note to a person, and a person answers it
(*addressed*, or *dismissed* with a reason). Settled feedback stays, with who and
why.

Seen only by administrators and the curators of the page's domain
(`auth.can_work_feedback`): it is attached to a page, but it is not part of it, and
an agent's complaint about a page is not something every reader needs. What the
comment said is kept out of `edit_history`.
"""

from __future__ import annotations

from .audit import record_edit
from .store import Store
from .utils import NotFound, OrpheusError, new_id, now

KINDS = ("wrong", "outdated", "missing", "unclear")
STATUSES = ("open", "addressed", "dismissed")
MAX_COMMENT = 1000

_SELECT = (
    "SELECT f.*, e.canonical_name AS page, e.type_id, a.display_name AS author "
    "FROM page_feedback f JOIN entities e ON e.entity_id = f.entity_id "
    "LEFT JOIN actors a ON a.actor_id = f.created_by ")


def get_feedback(store: Store, feedback_id: str) -> dict:
    row = store.one(_SELECT + "WHERE f.feedback_id = ?", (feedback_id,))
    if row is None:
        raise NotFound(f"No feedback {feedback_id!r}.")
    return dict(row)


def list_feedback(store: Store, status: str = "open") -> list[dict]:
    """Every item with this status, oldest first. Not filtered by who is
    looking: the caller applies `auth.can_work_feedback`."""
    if status not in STATUSES:
        raise OrpheusError(f"`status` is one of {', '.join(STATUSES)}.")
    return [dict(r) for r in store.query(
        _SELECT + "WHERE f.status = ? ORDER BY f.created_at", (status,))]


def submit(store: Store, entity_id: str, kind: str, comment: str,
           actor_id: str) -> dict:
    """Attach a note to a page. The caller has checked the page is visible."""
    store.assert_writable()
    if kind not in KINDS:
        raise OrpheusError(f"`kind` is one of {', '.join(KINDS)}.")
    comment = " ".join((comment or "").split())
    if not comment:
        raise OrpheusError("Say what is wrong: `comment` is required.")
    comment = comment[:MAX_COMMENT]
    page = store.one("SELECT entity_id, merged_into, status FROM entities "
                     "WHERE entity_id = ?", (entity_id,))
    if page is None:
        raise NotFound(f"No page {entity_id!r}.")
    # A merged page's feedback belongs to the page it landed on.
    landed = page["merged_into"] or entity_id
    if store.scalar(
            "SELECT 1 FROM page_feedback WHERE entity_id = ? AND kind = ? "
            "AND created_by IS ? AND status = 'open'", (landed, kind, actor_id)):
        raise OrpheusError("You already reported this and it is waiting for a "
                           "curator.")
    feedback_id = new_id("fbk")
    with store.transaction():
        store.insert("page_feedback", {
            "feedback_id": feedback_id, "entity_id": landed, "kind": kind,
            "comment": comment, "status": "open",
            "created_by": actor_id, "created_at": now()})
        record_edit(store, "page_feedback", feedback_id, None, "feedback_submitted",
                    new={"kind": kind, "entity_id": landed}, actor_id=actor_id)
    return get_feedback(store, feedback_id)


def settle(store: Store, feedback_id: str, status: str, actor_id: str,
           note: str | None = None) -> dict:
    store.assert_writable()
    if status not in ("addressed", "dismissed"):
        raise OrpheusError("Feedback is settled as `addressed` or `dismissed`.")
    item = get_feedback(store, feedback_id)
    if item["status"] != "open":
        raise OrpheusError(f"That feedback is already {item['status']}.")
    note = (note or "").strip() or None
    if status == "dismissed" and not note:
        raise OrpheusError("Say why it is being dismissed.")
    with store.transaction():
        store.execute(
            "UPDATE page_feedback SET status = ?, resolved_by = ?, resolved_at = ?, "
            "resolution_note = ? WHERE feedback_id = ?",
            (status, actor_id, now(), note, feedback_id))
        record_edit(store, "page_feedback", feedback_id, None, f"feedback_{status}",
                    previous={"status": "open"}, new={"status": status},
                    actor_id=actor_id, note=note)
    return get_feedback(store, feedback_id)


def reopen(store: Store, feedback_id: str, actor_id: str) -> dict:
    store.assert_writable()
    item = get_feedback(store, feedback_id)
    if item["status"] == "open":
        return item
    with store.transaction():
        store.execute(
            "UPDATE page_feedback SET status = 'open', resolved_by = NULL, "
            "resolved_at = NULL, resolution_note = NULL WHERE feedback_id = ?",
            (feedback_id,))
        record_edit(store, "page_feedback", feedback_id, None, "feedback_reopened",
                    previous={"status": item["status"],
                              "resolution_note": item["resolution_note"]},
                    new={"status": "open"}, actor_id=actor_id)
    return get_feedback(store, feedback_id)
