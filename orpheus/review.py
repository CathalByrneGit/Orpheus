"""Steps 6 and 8: a machine reading becomes a checked fact.

Four states, and they are a vocabulary rather than a convention:
`unconfirmed` → `confirmed` / `amended` / `rejected`. Everything downstream
reads them, so nothing else may be written into that column.

**Nothing is destructively overwritten.** A correction updates the instance row
and appends to `edit_history`; the provenance row still says what the machine
claimed. A rejection excludes a row without deleting it, because a rejected
extraction is evidence about extraction quality and deleting it would throw away
the measurement along with the mistake.

An amendment is ground truth, so it takes `source = 'human'` and the top rubric
level. Leaving the model's confidence in place would mean a corrected row still
read as a machine guess.
"""

from __future__ import annotations

from . import bundle as bundle_mod
from . import quality
from .audit import record_edit
from .auth import visible_documents
from .rubric import (CONFIDENCE, RESERVED_PROPS, REVIEWED_STATUSES,
                     STATUSES, confidence_label)
from .store import Store
from .utils import (NotFound, OrpheusError, from_json, naive_key, now,
                    require_choice, require_string)


def locate_instance(store: Store, instance_id: str) -> dict:
    row = store.one(
        "SELECT instance_id, type_id, table_name, document_id FROM instance_index "
        "WHERE instance_id = ?", (instance_id,))
    if row is None:
        raise NotFound(f"No instance {instance_id!r}.")
    return row


def read_instance(store: Store, table: str, instance_id: str) -> dict:
    row = store.one(f'SELECT * FROM "{table}" WHERE instance_id = ?', (instance_id,))
    if row is None:
        raise NotFound(f"No row for instance {instance_id!r} in {table}.")
    return row


# ---------------------------------------------------------------------------
# The three verbs
# ---------------------------------------------------------------------------

def confirm_instance(store: Store, instance_id: str, actor_id: str,
                     note: str | None = None) -> str:
    """Keep the machine's value, and record that a person checked it."""
    store.assert_writable()
    require_string(actor_id, "actor_id")
    location = locate_instance(store, instance_id)
    before = read_instance(store, location["table_name"], instance_id)

    with store.transaction():
        store.execute(
            f'UPDATE "{location["table_name"]}" SET status = \'confirmed\', '
            "amended_by = ?, amended_at = ? WHERE instance_id = ?",
            (actor_id, now(), instance_id))
        record_edit(store, location["table_name"], instance_id,
                    location["document_id"], "confirm",
                    previous={"status": before["status"]},
                    new={"status": "confirmed"}, actor_id=actor_id, note=note)
    return instance_id


def amend_instance(store: Store, instance_id: str, changes: dict, actor_id: str,
                   note: str | None = None) -> str:
    """Replace one or more property values, keeping the original in the history."""
    store.assert_writable()
    require_string(actor_id, "actor_id")
    if not isinstance(changes, dict) or not changes:
        raise OrpheusError("changes must be a non-empty mapping.")

    location = locate_instance(store, instance_id)
    bundle = bundle_mod.active(store)
    obj = bundle_mod.object_type(bundle, location["type_id"]) if bundle else None
    if obj is None:
        raise OrpheusError(
            f"The active bundle has no object type {location['type_id']!r}.")

    amendable = set(bundle_mod.property_ids(obj)) - set(RESERVED_PROPS)
    unknown = sorted(set(changes) - amendable)
    if unknown:
        raise OrpheusError(
            f"{', '.join(repr(u) for u in unknown)} "
            f"{'is not a declared property' if len(unknown) == 1 else 'are not declared properties'} "
            f"of {location['type_id']!r}. Propose a schema amendment instead — "
            "adding a property changes the bundle, which is a separate review "
            "from correcting one row."
        )

    before = read_instance(store, location["table_name"], instance_id)

    # A cleared box is "there is no value here", which is NULL rather than "".
    changes = {key: (None if value == "" else value)
               for key, value in changes.items()}

    # An "amendment" that changes nothing is not an amendment. Recording it as
    # one would flip source to `human` and status to `amended` on a value the
    # machine got right, so the row would claim a person supplied what a person
    # only agreed with -- and the quality report counts amendments as machine
    # errors a human had to fix. A browser form posts every field it renders,
    # so most of what arrives here is unchanged; the comparison is on the
    # stored type, since a form sends everything back as a string.
    changes = {key: value for key, value in changes.items()
               if not _same(before.get(key), value)}
    if not changes:
        raise OrpheusError(
            "Nothing was changed. Confirming records that a person checked the "
            "value and agreed with it; amending is for correcting it."
        )
    previous = {key: before.get(key) for key in changes}

    updates = dict(changes)
    updates.update({
        "status": "amended",
        "source": "human",
        "confidence": CONFIDENCE["explicit"],
        "amended_by": actor_id,
        "amended_at": now(),
    })
    # Derived from `name`, so it has to be recomputed rather than left stale --
    # otherwise a corrected name still matches under the old key.
    if "name" in changes and "naive_key" in bundle_mod.property_ids(obj):
        updates["naive_key"] = naive_key(changes["name"],
                                         bundle_mod.name_style(obj))

    assignments = ", ".join(f'"{c}" = ?' for c in updates)
    with store.transaction():
        store.execute(
            f'UPDATE "{location["table_name"]}" SET {assignments} WHERE instance_id = ?',
            tuple(updates.values()) + (instance_id,))
        record_edit(store, location["table_name"], instance_id,
                    location["document_id"], "amend", previous=previous,
                    new=changes, actor_id=actor_id, note=note)
        mark_dependent_evaluations_stale(
            store, instance_id, f"Instance {instance_id} was amended.")
    return instance_id


def _same(stored, submitted) -> bool:
    """Whether a submitted value means the same as what is already stored.

    A form posts strings, so `1480000.0` comes back as `"1480000.0"` and a
    naive `!=` would read every rendered number as an edit.
    """
    if stored is None:
        return submitted is None or submitted == ""
    if isinstance(stored, (int, float)) and not isinstance(stored, bool):
        try:
            return float(stored) == float(submitted)
        except (TypeError, ValueError):
            return False
    return str(stored) == str(submitted)


def reject_instance(store: Store, instance_id: str, actor_id: str,
                    note: str | None = None) -> str:
    """Exclude a finding without deleting it."""
    store.assert_writable()
    require_string(actor_id, "actor_id")
    location = locate_instance(store, instance_id)
    before = read_instance(store, location["table_name"], instance_id)

    with store.transaction():
        store.execute(
            f'UPDATE "{location["table_name"]}" SET status = \'rejected\', '
            "amended_by = ?, amended_at = ? WHERE instance_id = ?",
            (actor_id, now(), instance_id))
        record_edit(store, location["table_name"], instance_id,
                    location["document_id"], "reject",
                    previous={"status": before["status"]},
                    new={"status": "rejected"}, actor_id=actor_id, note=note)
        mark_dependent_evaluations_stale(
            store, instance_id, f"Instance {instance_id} was rejected.")
    return instance_id


def review_edge(store: Store, edge_id: str, status: str, actor_id: str,
                link_type_id: str | None = None, note: str | None = None) -> str:
    store.assert_writable()
    require_string(actor_id, "actor_id")
    require_choice(status, ("confirmed", "amended", "rejected"), "status")
    edge = store.one("SELECT * FROM edges WHERE edge_id = ?", (edge_id,))
    if edge is None:
        raise NotFound(f"No edge {edge_id!r}.")

    updates = {"status": status, "amended_by": actor_id, "amended_at": now()}
    if link_type_id:
        updates["link_type_id"] = link_type_id
        updates["status"] = "amended"
        updates["source"] = "human"
    assignments = ", ".join(f'"{c}" = ?' for c in updates)
    with store.transaction():
        store.execute(f"UPDATE edges SET {assignments} WHERE edge_id = ?",
                      tuple(updates.values()) + (edge_id,))
        record_edit(store, "edges", edge_id, edge["document_id"], f"edge_{status}",
                    previous={"status": edge["status"],
                              "link_type_id": edge["link_type_id"]},
                    new=updates, actor_id=actor_id, note=note)
    return edge_id


# ---------------------------------------------------------------------------
# Document-level review state
# ---------------------------------------------------------------------------

def review_progress(store: Store, document_id: str) -> dict:
    counts = {status: 0 for status in STATUSES}
    tables = {r["table_name"] for r in store.query(
        "SELECT DISTINCT table_name FROM instance_index WHERE document_id = ?",
        (document_id,))}
    for table in tables:
        for row in store.query(
                f'SELECT status, COUNT(*) AS n FROM "{table}" WHERE document_id = ? '
                "GROUP BY status", (document_id,)):
            if row["status"] in counts:
                counts[row["status"]] += row["n"]
    edges = store.scalar("SELECT COUNT(*) FROM edges WHERE document_id = ?",
                         (document_id,)) or 0
    return {**counts, "total": sum(counts.values()), "edges_total": edges}


def mark_document_reviewed(store: Store, document_id: str, actor_id: str,
                           reviewed: bool = True) -> dict:
    """Set the document-level flag.

    Deliberately not derived from the instance counts. "I have looked at this
    document" and "every row in it has been confirmed" are different claims, and
    a reviewer may finish with a document while leaving rows they cannot judge.
    Marking it reviewed with rows outstanding is allowed, and says so.
    """
    store.assert_writable()
    require_string(actor_id, "actor_id")
    document = store.one("SELECT review_status FROM documents WHERE document_id = ?",
                         (document_id,))
    if document is None:
        raise NotFound(f"No document {document_id!r}.")

    status = "reviewed" if reviewed else "unreviewed"
    with store.transaction():
        store.execute(
            "UPDATE documents SET review_status = ?, reviewed_by = ?, reviewed_at = ? "
            "WHERE document_id = ?",
            (status, actor_id if reviewed else None,
             now() if reviewed else None, document_id))
        record_edit(store, "documents", document_id, document_id, "review_status",
                    previous={"review_status": document["review_status"]},
                    new={"review_status": status}, actor_id=actor_id)

    outstanding = review_progress(store, document_id)["unconfirmed"]
    return {
        "document_id": document_id,
        "review_status": status,
        "unconfirmed_instances": outstanding,
        "note": (f"Marked reviewed with {outstanding} instance(s) still unconfirmed."
                 if reviewed and outstanding else None),
    }


# ---------------------------------------------------------------------------
# Schema amendments
# ---------------------------------------------------------------------------

def triage(store: Store, *, limit: int = 50, min_reviewed: int = 5,
           document_id: str | None = None) -> dict:
    """Which unreviewed extractions to look at first, and what it would settle.

    A store with nine hundred unconfirmed instances and no order on them is a
    store nobody reviews. That matters more than it sounds: `orpheus report`
    answers `insufficient_evidence` until review has happened, so every quality
    claim this system makes is downstream of somebody starting -- and "start
    anywhere" is the instruction people do not act on.

    **The ranking is not a heuristic about importance.** It is read off the
    thing the report is actually waiting for. `confidence_calibration` needs
    two confidence levels each holding `min_reviewed` reviewed instances before
    it will say anything at all; below that it returns `insufficient_evidence`
    no matter how much work has gone in. So a reviewer can confirm three
    hundred `explicit` extractions and move the verdict not one inch, while
    five at a level nobody has touched would move it from silence to an answer.
    This puts those five at the top and says so.

    Within a level, the queue rotates through documents. A calibration measured
    on one document is a measurement of that document -- it says how well the
    extractor read *that* contract, which is not the question. Spreading the
    same amount of review across the corpus costs the reviewer nothing and is
    the difference between a number and a number that generalises.

    Once two levels are over the line the ranking keeps going, weakest level
    first. It cannot promise a verdict then: the next thing in the way is
    whether the levels *separate*, and that depends on the corpus containing
    enough wrong extractions to tell them apart. Saying so is better than
    ranking on a rule invented to look purposeful.
    """
    outcomes = quality.collect_review_outcomes(store, document_id)
    if not outcomes:
        return {"n_unreviewed": 0, "queue": [], "levels": [],
                "headline": "Nothing has been extracted yet."}

    reviewed_at: dict[float, int] = {}
    waiting: dict[float, list[dict]] = {}
    for row in outcomes:
        level = row["confidence"]
        if row["status"] in REVIEWED_STATUSES:
            reviewed_at[level] = reviewed_at.get(level, 0) + 1
        else:
            waiting.setdefault(level, []).append(row)
        reviewed_at.setdefault(level, 0)

    over_the_line = [lvl for lvl, n in reviewed_at.items() if n >= min_reviewed]
    # A level with nothing left to review cannot be brought over the line, so
    # counting it among the ways out would be offering work that does not exist.
    reachable = [lvl for lvl in waiting
                 if reviewed_at[lvl] < min_reviewed
                 and reviewed_at[lvl] + len(waiting[lvl]) >= min_reviewed]

    levels = [{
        "confidence": lvl,
        "confidence_label": confidence_label(lvl),
        "n_reviewed": reviewed_at[lvl],
        "n_waiting": len(waiting.get(lvl, [])),
        "short_by": max(0, min_reviewed - reviewed_at[lvl]),
        "counts_toward_a_verdict": lvl in over_the_line,
    } for lvl in sorted(reviewed_at, reverse=True)]

    # The levels that would unblock a verdict, cheapest first: the one closest
    # to the threshold is the shortest way to a second qualifying level. On a
    # tie -- which is the ordinary case, since a corpus nobody has reviewed has
    # every level at zero -- prefer the level with the fewest waiting. That is
    # the scarcest evidence in the store and the one a reviewer working through
    # volume will never reach on their own, so it is the review that buys
    # something nothing else would.
    unblocking = sorted(reachable, key=lambda lvl: (min_reviewed - reviewed_at[lvl],
                                                    len(waiting[lvl])))
    if len(over_the_line) >= 2:
        # Already answerable. Deepen the thinnest evidence instead, which is
        # where a wrong verdict would come from.
        ordered = sorted(waiting, key=lambda lvl: reviewed_at[lvl])
        why = "deepening"
    else:
        needed = 2 - len(over_the_line)
        ordered = unblocking[:needed] + [
            lvl for lvl in sorted(waiting, key=lambda l: reviewed_at[l])
            if lvl not in unblocking[:needed]]
        why = "unblocking"

    queue: list[dict] = []
    for lvl in ordered:
        rows = waiting.get(lvl, [])
        if not rows:
            continue
        short_by = max(0, min_reviewed - reviewed_at[lvl])
        unblocks = why == "unblocking" and lvl in unblocking[:2 - len(over_the_line)]
        # A level being brought over the line contributes exactly what it is
        # short by and no more. Letting the first one fill the whole queue
        # would leave the second one short and the report still silent, which
        # is the failure this exists to prevent -- and it is why the count
        # comes out at `min_reviewed` times two rather than approximately that.
        candidates = _round_robin_by_document(rows)
        if unblocks:
            candidates = candidates[:short_by]
        for row in candidates:
            queue.append({
                "instance_id": row["instance_id"],
                "document_id": row["document_id"],
                "type_id": row["type_id"],
                "confidence": lvl,
                "confidence_label": confidence_label(lvl),
                "source": row["source"],
                "reason": (
                    f"{confidence_label(lvl)} is {short_by} reviewed instance(s) "
                    "short of counting toward a verdict, and nothing else is "
                    "closer." if unblocks else
                    f"{confidence_label(lvl)} has the least review behind it "
                    f"({reviewed_at[lvl]} instance(s))."),
            })
            if len(queue) >= limit:
                break
        if len(queue) >= limit:
            break

    n_unreviewed = sum(len(rows) for rows in waiting.values())
    return {"n_unreviewed": n_unreviewed, "min_reviewed": min_reviewed,
            "levels": levels, "queue": queue,
            "headline": _triage_headline(n_unreviewed, over_the_line, unblocking,
                                         reviewed_at, min_reviewed)}


def _round_robin_by_document(rows: list[dict]) -> list[dict]:
    """One from each document, then round again.

    A calibration measured on one document is a measurement of that document.
    Spreading the same amount of review across the corpus costs the reviewer
    nothing and is the difference between a number and a number that
    generalises.
    """
    by_document: dict[str, list[dict]] = {}
    for row in rows:
        by_document.setdefault(row["document_id"], []).append(row)
    spread = []
    while by_document:
        for document_id in list(by_document):
            spread.append(by_document[document_id].pop(0))
            if not by_document[document_id]:
                del by_document[document_id]
    return spread


def _triage_headline(n_unreviewed: int, over_the_line: list, unblocking: list,
                     reviewed_at: dict, min_reviewed: int) -> str:
    if not n_unreviewed:
        return "Everything extracted has been reviewed."
    if len(over_the_line) >= 2:
        return (f"{n_unreviewed} unreviewed. The rubric already has two levels "
                "with enough behind them, so the report will answer; what is "
                "left is depth, weakest level first.")
    # Not "can any level qualify" but "can *two*". A corpus where one level is
    # reachable and no other can ever get there is still a corpus the report
    # will never speak about, and telling somebody five reviews is "the
    # shortest way to an answer" when there is no way to an answer is the worst
    # thing this could say -- they would do the work and get the same silence.
    if len(over_the_line) + len(unblocking) < 2:
        return (f"{n_unreviewed} unreviewed, and no amount of review will make "
                f"the report speak: it needs two confidence levels with "
                f"{min_reviewed} reviewed instances each, and this corpus has "
                f"{len(over_the_line) + len(unblocking)} level(s) that can "
                "ever get there. That is a corpus too uniform to calibrate "
                "against -- it needs more documents, or more variety in them, "
                "not more review.")
    first = unblocking[0]
    needed = min_reviewed - reviewed_at[first]
    return (f"{n_unreviewed} unreviewed, and the report is silent because "
            f"fewer than two confidence levels have {min_reviewed} reviewed "
            f"instances behind them. Reviewing {needed} at "
            f"`{confidence_label(first)}` is the shortest way to an answer.")


def schema_amendments(store: Store, status: str = "pending") -> list[dict]:
    return store.query(
        "SELECT * FROM schema_amendments WHERE status = ? ORDER BY occurrences DESC, proposed_at",
        (status,))


def bump_patch(version: str) -> str:
    parts = str(version).split(".")
    try:
        numbers = [int(p) for p in parts]
    except ValueError:
        return f"{version}.1"
    if len(numbers) < 3:
        return f"{version}.1"
    return f"{numbers[0]}.{numbers[1]}.{numbers[2] + 1}"


def review_schema_amendment(store: Store, amendment_id: str, decision: str,
                            actor_id: str, note: str | None = None) -> dict:
    """Accept or reject a proposed change to the bundle.

    Accepting a `new_property` applies it and bumps the bundle's patch version,
    because the bundle that produced yesterday's extractions and the bundle in
    force today are different objects and the store records which was which.
    Other amendment types are recorded but not applied: adding a type or a link
    type is a modelling decision with a shape to design, not a column to append.
    """
    store.assert_writable()
    require_string(actor_id, "actor_id")
    require_choice(decision, ("accepted", "rejected"), "decision")

    amendment = store.one("SELECT * FROM schema_amendments WHERE amendment_id = ?",
                          (amendment_id,))
    if amendment is None:
        raise NotFound(f"No schema amendment {amendment_id!r}.")
    if amendment["status"] != "pending":
        raise OrpheusError(
            f"Amendment {amendment_id} was already {amendment['status']}.")

    applied = False
    new_version = None
    with store.transaction():
        store.execute(
            "UPDATE schema_amendments SET status = ?, reviewed_by = ?, "
            "reviewed_at = ?, review_note = ? WHERE amendment_id = ?",
            (decision, actor_id, now(), note, amendment_id))

        if decision == "accepted" and amendment["amendment_type"] == "new_property":
            bundle = bundle_mod.active(store)
            obj = bundle_mod.object_type(bundle, amendment["type_id"]) if bundle else None
            if obj is not None and amendment["property_id"] not in bundle_mod.property_ids(obj):
                obj["properties"].append({
                    "id": amendment["property_id"],
                    "type": amendment["inferred_type"] or "string",
                    "nullable": True,
                    "display": {"description":
                                f"Accepted schema amendment: {amendment['rationale'] or ''}"},
                    "source": {"column": amendment["property_id"]},
                })
                new_version = bump_patch(bundle["bundleVersion"])
                bundle["bundleVersion"] = new_version
                bundle_mod.register(store, bundle, actor_id=actor_id, activate=True)
                applied = True

        record_edit(store, "schema_amendments", amendment_id,
                    amendment["document_id"], f"schema_amendment_{decision}",
                    previous={"status": "pending"},
                    new={"status": decision, "applied": applied,
                         "bundle_version": new_version},
                    actor_id=actor_id, note=note)

    return {
        "amendment_id": amendment_id,
        "decision": decision,
        "applied_to_bundle": applied,
        "bundle_version": new_version,
        "note": ("Recorded. This amendment type is not applied automatically — "
                 "register an updated bundle."
                 if decision == "accepted" and not applied else None),
    }


# ---------------------------------------------------------------------------
# Staleness
# ---------------------------------------------------------------------------

def mark_dependent_evaluations_stale(store: Store, instance_id: str,
                                     reason: str) -> int:
    """Every interpretation built on an amended instance becomes visibly stale.

    This is the point of recording which instances an evaluation read: staleness
    is automatic rather than something a person has to notice. A concept
    evaluated over a value that has since been corrected is not wrong-and-quiet;
    it is marked.
    """
    store.assert_writable()
    cursor = store.execute(
        "UPDATE concept_evaluations SET stale = 1, stale_reason = ? "
        "WHERE stale = 0 AND evaluation_id IN ("
        "  SELECT evaluation_id FROM concept_evaluation_dependencies WHERE instance_id = ?)",
        (reason, instance_id))
    return cursor.rowcount


# ---------------------------------------------------------------------------
# The queue, as cards somebody can decide from
# ---------------------------------------------------------------------------

#: Properties `amend_instance` recomputes for itself, so a box offering to edit
#: one is a box whose value gets overwritten the moment its source changes.
#: `amend` accepts them -- this is a behavioural rule, not a declared one, and
#: the bundle has no way to say "derived" yet -- so the filter lives here and
#: names where the recomputing happens. If that ever grows past one entry it
#: belongs in the bundle instead.
DERIVED_PROPS = ("naive_key",)          # recomputed in `amend_instance` from `name`

#: How many cards one pass hands over. Small on purpose: the ranking changes as
#: review happens -- five reviews at a level can move it over the line and make
#: a different level the shortest way to a verdict -- so a long page of cards is
#: a page that is stale by the time it is halfway read. A short batch, re-ranked
#: when it runs out, is the honest shape.
QUEUE_BATCH = 20


def review_queue(store: Store, *, actor: dict | None = None,
                 limit: int = QUEUE_BATCH, min_reviewed: int = 5,
                 document_id: str | None = None) -> dict:
    """`triage()`, hydrated into what a person needs in front of them to decide.

    `triage()` answers *which* extraction to look at and says why. It returns
    ids, which is right for a ranking and useless for reviewing: deciding
    whether a value is correct means seeing the value, the sentence it was read
    from, and the page that sentence is on. Fetching those one page-load at a
    time is the reason a corpus nobody has reviewed stays a corpus nobody has
    reviewed.

    So this is the same ranking with the evidence attached, and the cost of the
    attaching is two queries per card -- paid once for a batch rather than once
    per decision.

    **Only work the actor can actually do.** Filtered on `edit`, not `view`: a
    viewer can read a shared document and cannot amend a row in it, and a queue
    that offers a card whose verb is refused wastes the one thing this exists to
    save. That also makes the corpus-wide queue useful to a reviewer who is not
    an administrator -- the usual case, since reviewing is the job and
    administering is not.
    """
    ranked = triage(store, limit=limit * 3, min_reviewed=min_reviewed,
                    document_id=document_id)

    allowed: set[str] | None = None
    if actor is not None and not actor.get("is_admin"):
        allowed = {row["document_id"] for row in
                   visible_documents(store, actor, limit=1000, action="edit")}

    bundle = bundle_mod.active(store)
    filenames: dict[str, str] = {}
    # Suggestions first: they are what somebody is waiting on, from every
    # document. Then the ranked extractions nobody has checked yet.
    cards, n_offered, n_hidden = _suggestion_cards(
        store, bundle, allowed, document_id, limit, filenames)
    for entry in ranked["queue"]:
        if allowed is not None and entry["document_id"] not in allowed:
            continue
        card = _card(store, entry, bundle, filenames)
        if card is not None:
            cards.append(card)
        if len(cards) >= limit:
            break

    withheld = (len(ranked["queue"]) - len(cards)) if allowed is not None else 0
    return {
        "cards": cards,
        "n_offered": n_offered,
        "n_offered_hidden": n_hidden,
        "n_unreviewed": ranked["n_unreviewed"],
        "levels": ranked["levels"],
        "min_reviewed": ranked.get("min_reviewed", min_reviewed),
        "headline": ranked["headline"],
        # Said rather than silently shortened. A queue that hands back three
        # cards when the corpus holds nine hundred unreviewed rows is either a
        # nearly-finished corpus or a permission boundary, and a reviewer has
        # no way to tell those apart unless it says which.
        "n_withheld": withheld,
        "withheld_note": (
            f"{withheld} further card(s) are not offered here: they belong to "
            "documents you may read but not correct."
            if withheld else None),
    }


def _suggestion_cards(store: Store, bundle: dict | None, allowed: set[str] | None,
                      document_id: str | None, limit: int,
                      filenames: dict[str, str]) -> tuple[list[dict], int, int]:
    """Offered suggestions, from every document, as cards.

    Only types the ontology has: a suggestion of a type with no table cannot be
    recorded, so offering it would be offering a button that fails. Those are
    counted and said, not hidden silently.
    """
    managed = {o["id"]: o for o in (bundle_mod.managed_object_types(bundle)
                                    if bundle else [])}
    clause, params = (" AND document_id = ?", (document_id,)) if document_id else ("", ())
    rows = store.query(
        "SELECT * FROM suggestions WHERE status = 'offered'" + clause +
        " ORDER BY document_id, page_no, IFNULL(char_start, 0)", params)
    cards: list[dict] = []
    n_offered = n_hidden = 0
    links = {l["id"] for l in (bundle or {}).get("links", []) or []}
    for row in rows:
        if allowed is not None and row["document_id"] not in allowed:
            continue
        props = from_json(row["properties_json"]) or {}
        is_link = bool(props.get("_link"))
        if (row["type_id"] not in links) if is_link else (row["type_id"] not in managed):
            n_hidden += 1
            continue
        if is_link:
            n_offered += 1
            if len(cards) >= limit:
                continue
            if row["document_id"] not in filenames:
                filenames[row["document_id"]] = store.scalar(
                    "SELECT filename FROM documents WHERE document_id = ?",
                    (row["document_id"],)) or row["document_id"]
            cards.append({
                "kind": "suggestion", "suggestion_id": row["suggestion_id"],
                "instance_id": row["suggestion_id"], "document_id": row["document_id"],
                "filename": filenames[row["document_id"]], "type_id": "link",
                "headline": f"{props['from_name']} ({props['from_type']}) \u2014{row['type_id']}\u2192 "
                            f"{props['to_name']} ({props['to_type']})",
                "confidence": row["confidence"], "confidence_label": "suggested link",
                "source": row["source"],
                "reason": f"Suggested by {row['engine']}. Both ends have to be recorded first.",
                "status": "offered", "page_no": row["page_no"], "excerpt": row["excerpt"],
                "alignment": row["alignment"], "values": {}, "amendable": [],
            })
            continue
        n_offered += 1
        if len(cards) >= limit:
            continue
        obj = managed[row["type_id"]]
        hidden = bundle_mod.machine_columns(
            bundle, row["type_id"], from_json(row["properties_json"]) or {})
        amendable = [p for p in bundle_mod.property_ids(obj)
                     if p not in RESERVED_PROPS and p not in DERIVED_PROPS and p not in hidden]
        values = {p: None for p in amendable}
        values.update({k: v for k, v in (from_json(row["properties_json"]) or {}).items()
                       if k in values})
        if "name" in values and not values["name"] and row["excerpt"] \
                and len(row["excerpt"]) <= 120:
            values["name"] = " ".join(row["excerpt"].split())
        if row["document_id"] not in filenames:
            filenames[row["document_id"]] = store.scalar(
                "SELECT filename FROM documents WHERE document_id = ?",
                (row["document_id"],)) or row["document_id"]
        cards.append({
            "kind": "suggestion",
            "suggestion_id": row["suggestion_id"],
            "instance_id": row["suggestion_id"],      # the key the page tracks cards by
            "document_id": row["document_id"],
            "filename": filenames[row["document_id"]],
            "type_id": row["type_id"],
            "confidence": row["confidence"],
            "confidence_label": "suggested",
            "source": row["source"],
            "reason": f"Suggested by {row['engine']}. Nothing is stored until you record it.",
            "status": "offered",
            "page_no": row["page_no"],
            "excerpt": row["excerpt"],
            "alignment": row["alignment"],
            "values": values,
            "amendable": amendable,
        })
    return cards, n_offered, n_hidden


def _card(store: Store, entry: dict, bundle: dict | None,
          filenames: dict[str, str]) -> dict | None:
    """One ranked entry, with the evidence a decision needs.

    Returns None for an instance that has gone since the ranking was computed --
    a redaction between the two, most likely. A queue that raised there would
    let one removed document take down the whole batch.
    """
    try:
        location = locate_instance(store, entry["instance_id"])
        row = read_instance(store, location["table_name"], entry["instance_id"])
    except NotFound:
        return None

    document_id = entry["document_id"]
    if document_id not in filenames:
        filenames[document_id] = store.scalar(
            "SELECT filename FROM documents WHERE document_id = ?",
            (document_id,)) or document_id

    # The excerpt the machine claimed to read this from. Best-located first
    # rather than first-written: an instance can carry several provenance rows
    # -- the deterministic pass and a model pass both finding it -- and the one
    # worth putting in front of a person is the one located most exactly.
    #
    # It is never missing in practice, because the ranking reads
    # `collect_review_outcomes`, which joins through `provenance` on purpose.
    # Handled anyway for the race where the row goes between the two queries.
    evidence = store.one(
        "SELECT excerpt, page_no, source_label, confidence, alignment "
        "FROM provenance WHERE instance_id = ? "
        "ORDER BY confidence DESC, rowid LIMIT 1", (entry["instance_id"],))

    obj = (bundle_mod.object_type(bundle, location["type_id"])
           if bundle else None)
    hidden = bundle_mod.machine_columns(bundle, location["type_id"])
    amendable = ([p for p in bundle_mod.property_ids(obj)
                  if p not in RESERVED_PROPS and p not in DERIVED_PROPS and p not in hidden]
                 if obj else [])

    return {
        "kind": "instance",
        "instance_id": entry["instance_id"],
        "document_id": document_id,
        "filename": filenames[document_id],
        "type_id": entry["type_id"],
        "confidence": entry["confidence"],
        "confidence_label": entry["confidence_label"],
        "source": entry["source"],
        "reason": entry["reason"],
        "status": row["status"] if "status" in row.keys() else None,
        "page_no": evidence["page_no"] if evidence else None,
        "excerpt": evidence["excerpt"] if evidence else None,
        "alignment": evidence["alignment"] if evidence else None,
        # Only the properties the bundle declares and `amend` will accept, in
        # the bundle's order. Rendering the reserved columns would offer a
        # person boxes their edit would be refused for touching.
        "values": {p: row[p] for p in amendable if p in row.keys()},
        "amendable": amendable,
    }
