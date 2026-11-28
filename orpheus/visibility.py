"""Who may see which part of the corpus-wide views.

`auth.can()` answers one question about one document. The wiki, the tensions and
the relation graph are not about one document: a page is a projection over
mentions from many, a relation joins two pages, a tension cites sides in
several. Those routes never asked `can()` at all, so a person refused a private
contract by the API read its filename, its quoted excerpt and its extracted
values off the wiki page built from it.

**All or nothing, and the reason is the point.** The obvious fix is to filter: show
the page with the sources the reader may see, and count the rest. It is also
wrong here, for a reason this project has written down elsewhere. A page
rendered without some of its sources can look more settled than it is -- the
dispute that is the interesting part of a page is the first thing a filter hides,
and a property that looks corroborated by two documents may be contradicted by a
third the reader cannot see. Every summary that could read as an all-clear is
supposed to say what it did not check; a partial page cannot, because what it did
not check is the thing it is forbidden to name.

So **a page, a tension or a relation is visible to a reader only if every
document it rests on is**. Otherwise it is not there: the same 404 as one that
does not exist, because telling the two apart tells a reader which pages exist.
Nothing is ever shown in a form that was computed from a different set of sources
than the reader can see, so none of it can mislead by omission.

The cost is stated rather than discovered: for a non-administrator the wiki is
sparser, because a page that spans documents belonging to different people is
visible only to somebody who may see all of them. Administrators see everything,
as they do everywhere. Partial views are possible later; they are a decision
about what a page should say when it is incomplete, not a patch.

`Reader(store, actor)` for anything that serves a person. `Reader.internal(store)`
for the CLI, a test, a migration -- the callers that are the operator. Core
functions take `viewer=None` and treat it as internal, which is the same default
they always had; the routes and the chat tools are what must pass one, and the
route sweep in `tests/test_route_sweep.py` is what notices when one does not.
"""

from __future__ import annotations

from typing import Iterable

from . import auth
from .store import Store


def unrestricted(viewer: "Reader | None") -> bool:
    """Whether to skip filtering. `None` is an internal caller, as it always was."""
    return viewer is None or viewer.unrestricted


class Reader:
    """A person looking at the corpus, and what that means they may see."""

    def __init__(self, store: Store, actor: dict | None, *,
                 unrestricted: bool = False):
        self.store = store
        self.actor = actor
        # An administrator, or an internal caller that says so. Never inferred
        # from a missing actor: no actor at all is the one case that must fail
        # closed, because it is the shape a forgotten argument takes.
        self.unrestricted = unrestricted or bool(actor and actor.get("is_admin"))
        self._docs: dict[str | None, bool] = {}

    @classmethod
    def internal(cls, store: Store) -> "Reader":
        """The operator at a terminal, a test, a migration. Sees everything."""
        return cls(store, None, unrestricted=True)

    # -- documents ---------------------------------------------------------

    def can_view(self, document_id: str | None) -> bool:
        """Whether this reader may view one document, remembered per reader.

        A row with no document is not visible to a restricted reader: nothing
        says whose it is, and unknown provenance is for an administrator.
        """
        if self.unrestricted:
            return True
        if document_id is None:
            return False
        if document_id not in self._docs:
            self._docs[document_id] = auth.can(self.store, self.actor,
                                               document_id, "view")
        return self._docs[document_id]

    def can_view_all(self, document_ids: Iterable[str | None]) -> bool:
        return all(self.can_view(d) for d in document_ids)

    # -- the things built from documents ----------------------------------

    def entity_sources(self, entity_id: str) -> set[str]:
        """Every document a page currently rests on."""
        return {r["document_id"] for r in self.store.query(
            "SELECT DISTINCT document_id FROM entity_mentions "
            "WHERE entity_id = ? AND unlinked_at IS NULL", (entity_id,))}

    def sees_instance(self, instance_id: str) -> bool:
        if self.unrestricted:
            return True
        row = self.store.one(
            "SELECT document_id FROM instance_index WHERE instance_id = ?",
            (instance_id,))
        return bool(row) and self.can_view(row["document_id"])

    def sees_entity(self, entity_id: str) -> bool:
        """A page is visible only if everything it rests on is.

        A page with no live mention rests on nothing a reader could be refused,
        so it is visible: a hand-made page is the wiki's own. The same goes for
        the tensions standing on it, which are part of the page -- a page that
        showed itself and hid its dispute would be the failure in the docstring
        above, one level down.
        """
        if self.unrestricted:
            return True
        if not self.can_view_all(self.entity_sources(entity_id)):
            return False
        return all(self.sees_tension(t) for t in self.store.query(
            "SELECT tension_id, scope, subject_id FROM tensions "
            "WHERE scope = 'entity' AND subject_id = ?", (entity_id,)))

    def sees_tension(self, tension: dict) -> bool:
        """Visible only if every side, and the subject, is.

        `tension` needs `tension_id`, `scope` and `subject_id`. A tension with a
        side in a document the reader cannot see would quote that side to them
        in its summary, so it is not shown at all.
        """
        if self.unrestricted:
            return True
        sides = self.store.query(
            "SELECT document_id FROM tension_sides WHERE tension_id = ?",
            (tension["tension_id"],))
        if not self.can_view_all(s["document_id"] for s in sides):
            return False
        if tension.get("scope") == "document" and tension.get("subject_id"):
            return self.can_view(tension["subject_id"])
        return True

    def sees_tension_id(self, tension_id: str) -> bool:
        row = self.store.one(
            "SELECT tension_id, scope, subject_id FROM tensions "
            "WHERE tension_id = ?", (tension_id,))
        return bool(row) and self.sees_tension(row)

    def sees_edge(self, document_id: str | None, from_entity: str,
                  to_entity: str) -> bool:
        """A relation is visible only if its own document and both pages are.

        Both pages, not just the document: an edge drawn in a document the
        reader may see, to a page that rests on one they may not, would name
        that page and where it leads.
        """
        if self.unrestricted:
            return True
        return (self.can_view(document_id) and self.sees_entity(from_entity)
                and self.sees_entity(to_entity))
