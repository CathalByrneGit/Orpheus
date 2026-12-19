"""Reading a document with the machine, a passage at a time.

The plugin reviews a document *after* extraction has run over the whole of it.
That is the right shape for grading a batch and the wrong shape for the thing
this project was started to do: a person and a machine going through a file
together, the machine offering things worth recording and the person deciding.

Three problems stood between the two. Identity is settled — the plugin
provisions an actor from whatever Datasette authenticated. The other two are
what this module is.

**Latency.** A companion reacting to a person scrolling cannot take seconds. So
the unit is the page, which is already how text is stored, and the default
engine is the deterministic pass — pattern matching over one page, microseconds,
no model, no network, no gate. A model engine can be asked for per passage and
goes through the same cloud gate as everything else.

**The unit of provenance.** This is the part that matters, and it is not a
performance question.

A batch extraction is a deliberate act: somebody asked for it, over a whole
document, and the queue it produces is the thing they wanted. A companion firing
as a person reads produces proposals nobody asked for, most of which will be
ignored — and if those land as `unconfirmed` instances they flood the review
queue, let `propose_entities()` build wiki pages out of guesses nobody looked at,
and pollute `extraction_quality` with proposals that were never reviewed. That
last one is the number Phase 1 turns on.

So **a suggestion is not an instance.** It lives in its own table until a person
accepts it, and accepting writes the row through the same `insert_instance` and
`write_provenance` path a batch pass uses — one way an instance comes into
being, still. Dismissals are kept, like rejected instances, because they measure
how good the suggestions are.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from . import bundle as bundle_mod
from .audit import record_edit
from .deterministic import (AMOUNT_ROLE_CUES, DATE_ROLE_CUES, find_amounts,
                            find_dates, infer_role)
from .align import MATCH_EXACT, align
from .extract import excerpt_around, insert_instance, write_provenance
from .population import confidence_for_alignment, page_offsets
from .rubric import SUGGESTION_STATUSES
from .store import Store
from .utils import (NotFound, OrpheusError, from_json, new_id, now,
                    require_choice, require_string, to_json)

# The always-available engine: no model, no network, no opt-in, microseconds
# over one page. Anything slower than this is not a companion.
DEFAULT_ENGINE = "deterministic"

#: How much of the rest of the document a model may see alongside the passage.
#:
#: Zero is the default, which is the behaviour that existed before there was a
#: choice: one page, in isolation. The cost is real and is charged in the same
#: currency as everything else -- `llm_calls.prompt_chars` counts the context,
#: because the model was sent it. In the calibration corpus a page averages
#: 1,908 characters and a whole document 20,707, so asking for all of it is
#: roughly an eleven-fold call.
DEFAULT_CONTEXT_CHARS = 0

#: What separates the two halves of the prompt. The model is told, and then the
#: page boundary is enforced anyway -- see `_on_this_page`.
CONTEXT_MARKER = "----- the passage to read -----"


def _fingerprint(type_id: str, properties: dict, page_no: int | None,
                 excerpt: str | None = None) -> str:
    """What makes two offers the same offer.

    Keyed on the page and the values rather than on the excerpt, so re-running a
    passage with a different engine does not re-offer what a person already
    dismissed. Without this, scrolling back is unusable and the companion
    becomes something to close.

    Except when the values identify nothing. A model reading a real contract
    returned four Clauses on one page, each quoting different text and each
    carrying `{"page_no": 4}` and nothing else -- so all four were one
    fingerprint, and three of them were dropped as duplicates of the first.
    Where the properties are empty the excerpt is the only thing telling two
    findings apart, so it goes in the key. That costs the engine-independence
    above for exactly the offers that never had it to lose.
    """
    identifying = {k: str(v) for k, v in sorted((properties or {}).items())
                   if k != "page_no" and v not in (None, "")}
    payload = {"type": type_id, "page": page_no,
               "properties": {k: str(v) for k, v in
                              sorted((properties or {}).items())}}
    if not identifying:
        payload["excerpt"] = (excerpt or "").strip()
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Reading one passage
# ---------------------------------------------------------------------------

def read_passage(store: Store, document_id: str, page_no: int,
                 actor_id: str | None = None, engine: str = DEFAULT_ENGINE,
                 tier: str = "local", opt_in: bool = False,
                 bundle: dict | None = None,
                 context_chars: int = DEFAULT_CONTEXT_CHARS) -> dict:
    """Offer what this page seems to contain, and record that it was read.

    Idempotent by construction: a page read twice re-offers only what is still
    outstanding. What was accepted is an instance now, and what was dismissed
    stays dismissed.

    `context_chars` lets a model see the rest of the document behind the
    passage, which is what a clause defined on an earlier page needs. It is off
    by default: the context is charged to the same budget as everything else,
    and eleven times the prompt for a slightly better read is a deployment's
    decision rather than this function's.

    What it never changes is the *scope*. The offers are still about this page:
    an excerpt the page does not contain is discarded rather than filed here,
    and the count comes back in `n_outside_the_page`.
    """
    store.assert_writable()
    page = store.one(
        "SELECT page_no, text FROM document_pages "
        "WHERE document_id = ? AND page_no = ?", (document_id, page_no))
    if page is None:
        raise NotFound(f"No page {page_no} in {document_id}.")
    bundle = bundle or bundle_mod.active(store)
    if bundle is None:
        raise OrpheusError("No bundle is registered, so nothing can be typed.")

    text = page["text"] or ""
    context = ""
    outside = 0
    if engine == DEFAULT_ENGINE:
        # Pattern matching over the page's own characters. Context would be
        # text it could match in and then mislocate, and it cannot use it for
        # understanding, so it is not offered any.
        found = _deterministic_offers(text, page_no)
    else:
        context = _context_for(store, document_id, page_no, context_chars)
        found, outside = _engine_offers(store, document_id, page_no, text,
                                        bundle, engine, tier, opt_in, actor_id,
                                        context=context)

    # Page-local offsets are lifted to document offsets here, for the same
    # reason the batch pass does it: both write to the same columns, and a
    # reading surface that highlights the right span on the wrong page is worse
    # than one that highlights nothing.
    offset = dict((p, start + len(f"--- Page {p} ---\n"))
                  for p, start, _ in page_offsets(store, document_id)
                  ).get(page_no, 0)

    offered = []
    seen_ids: set[str] = set()
    with store.transaction():
        for item in found:
            fingerprint = _fingerprint(item["type_id"], item["properties"],
                                       page_no, item.get("excerpt"))
            settled = store.one(
                "SELECT suggestion_id, status FROM suggestions "
                "WHERE document_id = ? AND fingerprint = ? "
                "AND status IN ('accepted', 'dismissed') LIMIT 1",
                (document_id, fingerprint))
            if settled:
                continue
            live = store.one(
                "SELECT suggestion_id FROM suggestions WHERE document_id = ? "
                "AND fingerprint = ? AND status = 'offered'",
                (document_id, fingerprint))
            if live:
                # Once. Two offers sharing a fingerprint are one suggestion,
                # and appending it twice reported 9 things to look at where the
                # store held 3 -- a number that also lands in `n_suggested` and
                # from there in how well the companion is judged to be doing.
                if live["suggestion_id"] not in seen_ids:
                    seen_ids.add(live["suggestion_id"])
                    offered.append(get_suggestion(store, live["suggestion_id"]))
                continue

            suggestion_id = new_id("sug")
            start = item.get("char_start")
            store.insert("suggestions", {
                "suggestion_id": suggestion_id,
                "document_id": document_id,
                "page_no": page_no,
                "type_id": item["type_id"],
                "properties_json": to_json(item["properties"]),
                "excerpt": item.get("excerpt"),
                "char_start": None if start is None else offset + start,
                "char_end": None if item.get("char_end") is None
                            else offset + item["char_end"],
                "alignment": item.get("alignment"),
                "engine": engine,
                "source": item.get("source", "ai_local"),
                "confidence": item["confidence"],
                "fingerprint": fingerprint,
                "status": "offered",
                "instance_id": None,
                "suggested_at": now(),
                "decided_by": None,
                "decided_at": None,
                "note": None,
            })
            seen_ids.add(suggestion_id)
            offered.append(get_suggestion(store, suggestion_id))

        # Recorded whether or not anything was found. A page read and found to
        # hold nothing is not the same as a page nobody has opened, and only
        # this row can tell them apart.
        store.execute(
            "INSERT INTO reading_passages (document_id, page_no, actor_id, "
            "engine, n_suggested, first_read, last_read, n_reads) "
            "VALUES (?,?,?,?,?,?,?,1) "
            "ON CONFLICT(document_id, page_no, actor_id, engine) DO UPDATE SET "
            "last_read = excluded.last_read, n_reads = n_reads + 1, "
            "n_suggested = n_suggested + excluded.n_suggested",
            (document_id, page_no, actor_id, engine, len(offered), now(), now()))

    return {"document_id": document_id, "page_no": page_no, "engine": engine,
            "suggestions": offered, "n_offered": len(offered),
            "context_chars": len(context),
            # Offers the model made about the background rather than the
            # passage. Reported rather than absorbed: a number that climbs says
            # the instruction is not holding and the context is costing more
            # than it returns.
            "n_outside_the_page": outside,
            "text": text}


def _deterministic_offers(text: str, page_no: int) -> list[dict]:
    """Dates and money by pattern. Grounded by construction — it cannot offer
    something the page does not contain, which is what separates it from a
    model and why it needs no opt-in."""
    offers = []
    for found in find_dates(text):
        offers.append({
            "type_id": "KeyDate",
            "properties": {"value": found["value"], "raw_text": found["raw_text"],
                           "date_role": infer_role(text, found["position"],
                                                   DATE_ROLE_CUES),
                           "page_no": page_no},
            "excerpt": excerpt_around(text, found["position"], found["raw_text"]),
            "char_start": found["position"],
            "char_end": found["position"] + len(found["raw_text"]),
            "alignment": MATCH_EXACT, "source": "ai_local",
            "confidence": found["confidence"],
        })
    for found in find_amounts(text):
        offers.append({
            "type_id": "MonetaryAmount",
            "properties": {"amount": found["amount"], "currency": found["currency"],
                           "raw_text": found["raw_text"],
                           "role": infer_role(text, found["position"],
                                              AMOUNT_ROLE_CUES),
                           "page_no": page_no},
            "excerpt": excerpt_around(text, found["position"], found["raw_text"]),
            "char_start": found["position"],
            "char_end": found["position"] + len(found["raw_text"]),
            "alignment": MATCH_EXACT, "source": "ai_local",
            "confidence": found["confidence"],
        })
    return offers




def _context_for(store: Store, document_id: str, page_no: int,
                 budget: int) -> str:
    """The document around this page, up to a character budget.

    Backwards first. A clause that only makes sense in the light of an earlier
    definition is the case this exists for, and in a contract the definitions
    come before the thing they define. Whatever budget is left runs forwards,
    because a reference to a schedule points the other way.

    Whole pages, never a truncated one: half a definition read as a whole one
    is worse than not seeing it.
    """
    if budget <= 0:
        return ""
    pages = {r["page_no"]: r["text"] or "" for r in store.query(
        "SELECT page_no, text FROM document_pages WHERE document_id = ?",
        (document_id,))}

    before: list[str] = []
    left = budget
    for n in range(page_no - 1, 0, -1):
        text = pages.get(n)
        if not text or len(text) > left:
            break
        before.append(f"--- Page {n} ---\n{text}")
        left -= len(text)
    before.reverse()

    after: list[str] = []
    for n in range(page_no + 1, max(pages, default=0) + 1):
        text = pages.get(n)
        if not text or len(text) > left:
            break
        after.append(f"--- Page {n} ---\n{text}")
        left -= len(text)

    return "\n\n".join(before + after)


def _on_this_page(offer: dict, page_text: str) -> bool:
    """Is this offer about the passage, or about the context around it?

    The model is asked to read one page and given the rest as background, and
    the difference between those two is not something to take its word for.
    An offer whose excerpt is not in the page is an offer about somewhere else,
    and letting it through would file a fact from page 3 under page 7 -- with a
    page-scoped fingerprint, a page-relative offset, and a reviewer sent to the
    wrong passage to check it.

    Computed rather than trusted, for the same reason alignment is.
    """
    excerpt = (offer.get("excerpt") or "").strip()
    if not excerpt:
        # Nothing to check it against. The deterministic pass never produces
        # this, and a model that does is offering something ungrounded, which
        # the alignment machinery already records as such.
        return True
    return excerpt in page_text


def _engine_offers(store: Store, document_id: str, page_no: int, text: str,
                   bundle: dict, engine: str, tier: str, opt_in: bool,
                   actor_id: str | None,
                   context: str = "") -> tuple[list[dict], int]:
    """A model, over one page, with the rest of the document behind it.

    Goes through the registry and the cloud gate exactly as a batch run does —
    a companion is not a reason to send text somewhere a batch could not.

    Context is carried in the prompt rather than in a new engine argument.
    Every engine takes the same keyword-only signature, including any a
    deployment registered itself through `register_engine`, and widening it
    would break those silently.

    Returns the offers and how many were discarded for being about the context
    rather than the passage — a number worth reporting rather than absorbing,
    because it says how well the boundary is holding.
    """
    from .engines import get_engine
    from .population import normalise_population

    prompt = text
    if context:
        # The instruction does not police scope, because `_on_this_page` does
        # and telling a model twice cost findings: an earlier wording ending
        # "report only things the passage itself contains" took the same page
        # from ten offers to two. So this asks for comprehension and nothing
        # else, and the boundary is enforced afterwards.
        prompt = (
            "Background from the rest of this document, to help you read the "
            "passage that follows it -- it may define an abbreviation the "
            "passage uses, or name something the passage only refers to.\n\n"
            f"{context}\n\n{CONTEXT_MARKER}\n\n{text}")

    document = store.one("SELECT * FROM documents WHERE document_id = ?",
                         (document_id,))
    raw = get_engine(engine)(store=store, document=document, bundle=bundle,
                             text=prompt, tier=tier, opt_in=opt_in,
                             actor_id=actor_id)
    # Located against the passage, never against the prompt. An excerpt from
    # the background would otherwise be found, given a character offset into
    # text the page does not contain, and filed as if the page said it.
    population = normalise_population(raw, source_label=f"page {page_no}",
                                      text=text)
    offers = []
    for entity in population.get("entities", []):
        properties = dict(entity.get("properties") or {})
        properties.setdefault("page_no", page_no)
        offers.append({
            "type_id": entity["type_id"], "properties": properties,
            "excerpt": entity.get("excerpt"),
            "char_start": entity.get("char_start"),
            "char_end": entity.get("char_end"),
            "alignment": entity.get("alignment"),
            "source": "ai_cloud" if tier == "cloud" else "ai_local",
            "confidence": entity.get("confidence"),
        })

    # Links the model saw between the things it offered. They are offers too:
    # nothing is stored until a person records one, and it can only be recorded
    # once both of its ends have been.
    by_local = {e.get("instance_id"): e for e in population.get("entities", [])}
    declared = {l["id"] for l in bundle.get("links", []) or []}
    for rel in population.get("relationships", []):
        a_, b_ = by_local.get(rel.get("from_instance_id")), by_local.get(rel.get("to_instance_id"))
        evidence = (rel.get("evidence") or "").strip()
        if not a_ or not b_ or rel.get("link_type_id") not in declared or not evidence:
            continue
        name = lambda e: ((e.get("properties") or {}).get("name") or e.get("excerpt") or "").strip()
        if not name(a_) or not name(b_):
            continue
        start, end, alignment = align(text, evidence, None)
        offers.append({
            "type_id": rel["link_type_id"],
            "properties": {"_link": True, "from_type": a_["type_id"], "from_name": name(a_),
                           "to_type": b_["type_id"], "to_name": name(b_), "page_no": page_no},
            "excerpt": evidence, "char_start": start, "char_end": end, "alignment": alignment,
            "source": "ai_cloud" if tier == "cloud" else "ai_local",
            "confidence": rel.get("confidence") or confidence_for_alignment(alignment),
        })

    if not context:
        return offers, 0
    kept = [o for o in offers if _on_this_page(o, text)]
    return kept, len(offers) - len(kept)


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------

def propose(store: Store, document_id: str, page_no: int, type_id: str,
            properties: dict, quote: str, engine: str,
            actor_id: str | None = None, bundle: dict | None = None) -> dict:
    """Offer something that did not come from a pass over the page.

    A page read is not the only way the machine proposes. Somebody reading with
    a chat beside them gets offers too, and those were going straight to
    `record` -- an instance written, and no trace at all when the offer was
    declined. The companion keeps a dismissal precisely because it is the only
    evidence there is about whether these offers are worth reading, and an
    offer that skips this table cannot be measured by anything.

    So a proposal from anywhere lands here first, and is accepted or dismissed
    through the same two functions as any other. `engine` says where it came
    from, which is what makes the rate answerable per source rather than in
    aggregate.

    Note this is for a *machine's* offer. A person recording what they read
    themselves has no offer to measure and goes through `record.record_fact`.
    """
    store.assert_writable()
    quote = (quote or "").strip()
    if not quote:
        raise OrpheusError(
            "An offer has to quote the page it came from. Without it there is "
            "nothing for the next person to check, and nothing to locate.")

    page = store.one(
        "SELECT page_no, text FROM document_pages "
        "WHERE document_id = ? AND page_no = ?", (document_id, page_no))
    if page is None:
        raise NotFound(f"No page {page_no} in {document_id}.")

    bundle = bundle or bundle_mod.active(store)
    if bundle is None:
        raise OrpheusError("No bundle is registered, so nothing can be typed.")
    if bundle_mod.object_type(bundle, type_id) is None:
        raise OrpheusError(
            f"{type_id} is not a type this bundle declares, so there is "
            "nowhere for this to go. A schema amendment comes first.")

    # Located in the page, by the code that locates a model's quotations
    # anywhere else. An offer citing text the page does not contain is the one
    # kind this surface must not carry: a person skimming offers is reading the
    # excerpt, not the document.
    start, end, alignment = align(page["text"] or "", quote)
    if alignment is None or start is None:
        raise OrpheusError(
            f"Page {page_no} of {document_id} does not contain that quote, so "
            "it cannot be offered against it. Quote the page as written.")

    offset = dict((n, begin + len(f"--- Page {n} ---\n"))
                  for n, begin, _ in page_offsets(store, document_id)
                  ).get(page_no, 0)

    fingerprint = _fingerprint(type_id, properties, page_no)
    with store.transaction():
        settled = store.one(
            "SELECT suggestion_id, status FROM suggestions "
            "WHERE document_id = ? AND fingerprint = ? "
            "AND status IN ('accepted', 'dismissed') LIMIT 1",
            (document_id, fingerprint))
        if settled:
            raise OrpheusError(
                f"That was already {settled['status']} on this page. Re-offering "
                "what somebody has settled is how a queue becomes something to "
                "be closed.")
        live = store.one(
            "SELECT suggestion_id FROM suggestions WHERE document_id = ? "
            "AND fingerprint = ? AND status = 'offered'",
            (document_id, fingerprint))
        if live:
            return get_suggestion(store, live["suggestion_id"])

        suggestion_id = new_id("sug")
        store.insert("suggestions", {
            "suggestion_id": suggestion_id,
            "document_id": document_id,
            "page_no": page_no,
            "type_id": type_id,
            "properties_json": to_json(properties),
            "excerpt": (page["text"] or "")[start:end],
            "char_start": offset + start,
            "char_end": offset + end,
            "alignment": alignment,
            "engine": engine,
            "source": "ai_cloud",
            "confidence": confidence_for_alignment(alignment),
            "fingerprint": fingerprint,
            "status": "offered",
            "instance_id": None,
            "suggested_at": now(),
            "decided_by": None,
            "decided_at": None,
            "note": None,
        })
    return get_suggestion(store, suggestion_id)


def accept_suggestion(store: Store, suggestion_id: str, actor_id: str,
                      properties: dict | None = None,
                      bundle: dict | None = None, note: str | None = None) -> dict:
    """Record it, through the path every other instance comes in by.

    `properties` corrects it on the way in — the companion's equivalent of
    amending, and the common case: the machine spotted the right thing and got
    one field wrong. What it offered is kept on the suggestion row either way,
    so "what did the machine say before a person fixed it" stays answerable.
    """
    store.assert_writable()
    suggestion = get_suggestion(store, suggestion_id)
    if suggestion["status"] != "offered":
        raise OrpheusError(
            f"That suggestion was {suggestion['status']} on "
            f"{suggestion['decided_at']}. Read the passage again to be offered "
            "anything still outstanding.")

    bundle = bundle or bundle_mod.active(store)
    if (suggestion["properties"] or {}).get("_link"):
        return _accept_link(store, suggestion, actor_id, note)
    # Never a key nobody can have typed: an invented link id would point at
    # nothing, and the matching key is worked out from the name.
    hidden = bundle_mod.machine_columns(
        bundle, suggestion["type_id"],
        list(suggestion["properties"] or {}) + list(properties or {}))
    values = {k: v for k, v in (suggestion["properties"] or {}).items() if k not in hidden}
    properties = {k: v for k, v in (properties or {}).items() if k not in hidden}
    corrected = {k: v for k, v in (properties or {}).items()
                 if str(values.get(k, "")) != str(v)}
    values.update(properties or {})
    # A type that has a name is recorded under the words it was read from,
    # unless the person typed something else.
    obj = bundle_mod.object_type(bundle, suggestion["type_id"]) if bundle else None
    if (obj and "name" in bundle_mod.property_ids(obj) and not values.get("name")
            and suggestion["excerpt"] and len(suggestion["excerpt"]) <= 120):
        values["name"] = " ".join(suggestion["excerpt"].split())

    instance_id = new_id("inst")
    with store.transaction():
        written = insert_instance(
            store, bundle, suggestion["type_id"], instance_id,
            suggestion["document_id"], values,
            # A person accepted it, so the row is theirs. `source` says who
            # vouches for the value; the suggestion row keeps what the machine
            # actually offered, and the engine that offered it.
            "human", suggestion["confidence"], status="confirmed",
            actor_id=actor_id)
        if written is None:
            raise OrpheusError(
                f"{suggestion['type_id']} is not a type this bundle declares, "
                "so the suggestion cannot be recorded. A schema amendment was.")
        write_provenance(
            store, instance_id, suggestion["document_id"],
            f"companion:{suggestion['engine']}", suggestion["source"],
            suggestion["page_no"], suggestion["excerpt"],
            suggestion["confidence"], alignment=suggestion["alignment"],
            char_start=suggestion["char_start"], char_end=suggestion["char_end"])
        store.execute(
            "UPDATE suggestions SET status = 'accepted', instance_id = ?, "
            "decided_by = ?, decided_at = ?, note = ? WHERE suggestion_id = ?",
            (instance_id, actor_id, now(), note, suggestion_id))
        record_edit(store, "suggestions", suggestion_id,
                    suggestion["document_id"], "accept_suggestion",
                    previous=suggestion["properties"], new=values,
                    actor_id=actor_id, note=note)
    return {**get_suggestion(store, suggestion_id), "corrected": corrected}


def find_item(store: Store, document_id: str, type_id: str, name: str,
              bundle: dict | None = None) -> str | None:
    """The instance of `type_id` recorded from this document under this name."""
    bundle = bundle or bundle_mod.active(store)
    obj = bundle_mod.object_type(bundle, type_id) if bundle else None
    table = bundle_mod.table_name(obj) if obj else None
    if not table or not store.table_exists(table):
        return None
    cols = store.columns(table)
    skip = {"instance_id", "document_id", "source", "status", "amended_by", "amended_at",
            "created_at", "naive_key"}
    text_cols = [c for c in cols if c not in skip and not c.endswith("_instance_id")]
    rows = store.query(
        f'SELECT * FROM "{table}" WHERE document_id = ? AND status != \'rejected\'', (document_id,))
    norm = lambda v: " ".join(str(v or "").lower().split())
    wanted = norm(name)
    if not wanted:
        return None
    exact = [r for r in rows if wanted in {norm(r[c]) for c in text_cols if r[c]}]
    if exact:
        return exact[0]["instance_id"]
    # A type with no name (an email has a subject and a body) is found by what
    # it holds: the link was offered under words taken from the message itself.
    inside = [r for r in rows if any(norm(r[c]) and (wanted in norm(r[c]) or norm(r[c]) in wanted)
                                     for c in text_cols if r[c])]
    if len(inside) == 1:
        return inside[0]["instance_id"]
    return rows[0]["instance_id"] if len(rows) == 1 else None


def _accept_link(store: Store, suggestion: dict, actor_id: str, note: str | None) -> dict:
    """Record a link between two items already recorded from this document."""
    p = suggestion["properties"]
    ends = []
    for side in ("from", "to"):
        found = find_item(store, suggestion["document_id"], p[f"{side}_type"], p[f"{side}_name"])
        if not found:
            raise OrpheusError(
                f"Record {p[f'{side}_name']} ({p[f'{side}_type']}) first, then record this link: "
                "a link joins two things that are already recorded.")
        ends.append(found)
    existing = store.one(
        "SELECT edge_id FROM edges WHERE from_instance_id = ? AND to_instance_id = ? "
        "AND link_type_id = ? AND status != 'rejected'",
        (ends[0], ends[1], suggestion["type_id"]))
    edge_id = existing["edge_id"] if existing else new_id("edge")
    with store.transaction():
        if not existing:
            store.insert("edges", {
                "edge_id": edge_id, "from_instance_id": ends[0], "to_instance_id": ends[1],
                "link_type_id": suggestion["type_id"], "document_id": suggestion["document_id"],
                "evidence": suggestion["excerpt"] or "", "source": "human",
                "confidence": suggestion["confidence"], "status": "confirmed",
                "created_at": now()})
            record_edit(store, "edges", edge_id, suggestion["document_id"], "extract",
                        new={"link_type_id": suggestion["type_id"], "from": ends[0], "to": ends[1]},
                        actor_id=actor_id)
        store.execute(
            "UPDATE suggestions SET status = 'accepted', instance_id = ?, decided_by = ?, "
            "decided_at = ?, note = ? WHERE suggestion_id = ?",
            (edge_id, actor_id, now(), note, suggestion["suggestion_id"]))
        record_edit(store, "suggestions", suggestion["suggestion_id"],
                    suggestion["document_id"], "accept_suggestion",
                    previous=suggestion["properties"], new=suggestion["properties"],
                    actor_id=actor_id, note=note)
    return {**get_suggestion(store, suggestion["suggestion_id"]), "corrected": {}}


def dismiss_suggestion(store: Store, suggestion_id: str, actor_id: str,
                       note: str | None = None) -> dict:
    """Not worth recording. Kept, not deleted.

    A dismissed suggestion is the only evidence there is about how good the
    suggestions are — the same reason a rejected instance is kept, and the
    reason the companion can be measured at all rather than merely felt.
    """
    store.assert_writable()
    suggestion = get_suggestion(store, suggestion_id)
    if suggestion["status"] != "offered":
        raise OrpheusError(f"That suggestion was already {suggestion['status']}.")
    with store.transaction():
        store.execute(
            "UPDATE suggestions SET status = 'dismissed', decided_by = ?, "
            "decided_at = ?, note = ? WHERE suggestion_id = ?",
            (actor_id, now(), note, suggestion_id))
        record_edit(store, "suggestions", suggestion_id,
                    suggestion["document_id"], "dismiss_suggestion",
                    previous=suggestion["properties"], actor_id=actor_id,
                    note=note)
    return get_suggestion(store, suggestion_id)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def get_suggestion(store: Store, suggestion_id: str) -> dict:
    row = store.one("SELECT * FROM suggestions WHERE suggestion_id = ?",
                    (suggestion_id,))
    if row is None:
        raise NotFound(f"No suggestion {suggestion_id!r}.")
    return {**row, "properties": from_json(row["properties_json"]) or {}}


def passage(store: Store, document_id: str, page_no: int,
            status: str = "offered") -> dict:
    """One page, its text, and what stands on it."""
    require_choice(status, SUGGESTION_STATUSES + ("all",), "status")
    page = store.one(
        "SELECT page_no, text, char_count FROM document_pages "
        "WHERE document_id = ? AND page_no = ?", (document_id, page_no))
    if page is None:
        raise NotFound(f"No page {page_no} in {document_id}.")
    clause = "" if status == "all" else " AND status = ?"
    params: tuple = ((document_id, page_no) if status == "all"
                     else (document_id, page_no, status))
    rows = store.query(
        f"SELECT * FROM suggestions WHERE document_id = ? AND page_no = ?"
        f"{clause} ORDER BY char_start", params)
    reads = store.query(
        "SELECT actor_id, engine, n_reads, first_read, last_read "
        "FROM reading_passages WHERE document_id = ? AND page_no = ?",
        (document_id, page_no))
    bundle = bundle_mod.active(store)
    return {
        "document_id": document_id, "page_no": page_no,
        "text": page["text"], "char_count": page["char_count"],
        # Without the columns nobody types and no model should guess.
        "suggestions": [{**r, "properties": {
            k: v for k, v in (from_json(r["properties_json"]) or {}).items()
            if k not in bundle_mod.machine_columns(
                bundle, r["type_id"], from_json(r["properties_json"]) or {})}}
            for r in rows],
        "read_by": reads,
        "has_been_read": bool(reads),
    }


def reading_progress(store: Store, document_id: str,
                     actor_id: str | None = None) -> dict:
    """How far through this document a person and the machine have got.

    The honest measure of a companion, and the reason `reading_passages` exists:
    pages read is a fact about the person, pages with findings is a fact about
    the document, and reporting the second as the first would overstate how much
    has actually been looked at.
    """
    total = store.scalar(
        "SELECT COUNT(*) FROM document_pages WHERE document_id = ?",
        (document_id,)) or 0
    clause, params = ((" AND actor_id = ?", (document_id, actor_id))
                      if actor_id else ("", (document_id,)))
    read = store.scalar(
        "SELECT COUNT(DISTINCT page_no) FROM reading_passages "
        f"WHERE document_id = ?{clause}", params) or 0
    counts = {row["status"]: row["n"] for row in store.query(
        "SELECT status, COUNT(*) AS n FROM suggestions WHERE document_id = ? "
        "GROUP BY status", (document_id,))}
    outstanding = counts.get("offered", 0)
    accepted = counts.get("accepted", 0)
    dismissed = counts.get("dismissed", 0)
    decided = accepted + dismissed

    if not total:
        note = "This document has no page text, so there is nothing to read."
    elif not read:
        note = f"None of the {total} page(s) has been read yet."
    else:
        note = (f"{read} of {total} page(s) read. {accepted} suggestion(s) "
                f"recorded, {dismissed} dismissed, {outstanding} still offered.")
        if decided:
            # The number that says whether the companion is worth having. A
            # low rate is not a failure to report -- it is the measurement.
            note += (f" {accepted / decided:.0%} of what was decided on was "
                     f"worth recording.")
    return {
        "n_pages": total, "n_read": read,
        "unread": [r["page_no"] for r in store.query(
            "SELECT page_no FROM document_pages WHERE document_id = ? "
            "AND page_no NOT IN (SELECT page_no FROM reading_passages "
            f"WHERE document_id = ?{clause}) ORDER BY page_no",
            (document_id, *params))],
        "n_accepted": accepted, "n_dismissed": dismissed,
        "n_offered": outstanding,
        "acceptance_rate": round(accepted / decided, 3) if decided else None,
        "note": note,
    }


def suggestion_quality(store: Store, document_id: str | None = None) -> dict:
    """How often the companion was right, by engine.

    Deliberately separate from `quality.extraction_quality()`. That measures
    extraction against review; this measures *offers* against a person's
    attention, and mixing them would answer neither question.
    """
    clause, params = ((" WHERE document_id = ?", (document_id,))
                      if document_id else ("", ()))
    rows = store.query(
        "SELECT engine, status, COUNT(*) AS n FROM suggestions"
        f"{clause} GROUP BY engine, status", params)
    by_engine: dict[str, dict] = {}
    for row in rows:
        entry = by_engine.setdefault(row["engine"], {
            "engine": row["engine"], "offered": 0, "accepted": 0, "dismissed": 0})
        entry[row["status"]] = row["n"]
    out = []
    for entry in by_engine.values():
        decided = entry["accepted"] + entry["dismissed"]
        entry["n_decided"] = decided
        entry["acceptance_rate"] = (round(entry["accepted"] / decided, 3)
                                    if decided else None)
        out.append(entry)
    out.sort(key=lambda e: e["engine"])

    judged = [e for e in out if e["n_decided"]]
    if not judged:
        note = ("Nothing offered has been decided on yet, so there is no "
                "acceptance rate. Offers nobody has looked at say nothing about "
                "whether the companion is useful.")
    else:
        best = max(judged, key=lambda e: e["acceptance_rate"])
        note = (f"{best['engine']} had {best['acceptance_rate']:.0%} of its "
                f"decided suggestions accepted, over {best['n_decided']}.")
    return {"by_engine": out, "note": note}
