"""The HTTP surface, as a dispatch table over the core.

Deliberately transport-agnostic: `handle()` takes a method, a path and a body
and returns `(status, payload)`. The Datasette plugin mounts it under
`/-/orpheus/api/`, a test calls it directly, and neither has to stand up a
server. It is not a second service — Datasette is the writer, and this runs
inside it.

Two things every route goes through, and the reason there is a single dispatch
table rather than a router per module:

**Authentication and per-document permission are checked here, once.** A route
that forgot would not fail; it would quietly serve someone else's document.

**Errors become status codes with the message the core wrote.** Those messages
are written for a person — they say what to do next — so they are surfaced
verbatim rather than replaced with a generic string.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

from . import localmodel

import re
from typing import Any, Callable

from .audit import record_edit
from .rubric import CLOUD_POLICIES
from . import analysis, asof as asof_mod, audit as audit_mod, auth
from . import bundle as bundle_mod, classify, concepts
from . import entities as entities_mod
from . import items as items_mod
from . import engines, extract as extract_mod, ingest as ingest_mod
from . import llm as llm_mod
from . import export_md
from . import companion as companion_mod
from . import corroboration as corroboration_mod
from . import graph as graph_mod
from . import obligations as obligations_mod
from . import ontology
from . import rdf as rdf_mod
from . import redact as redact_mod
from . import domains as domains_mod
from . import gaps as gaps_mod
from . import insights as insights_mod
from . import sources as sources_mod
from . import authority as authority_mod
from . import feedback as feedback_mod
from . import find as find_mod
from . import refs as refs_mod
from . import registers as registers_mod
from . import questions as questions_mod
from . import lint as lint_mod
from . import llm, quality, review, rubric, tensions as tensions_mod
from . import textract
from .store import Store
from .utils import NotFound, OrpheusError, PermissionDenied
from .visibility import Reader, unrestricted

# (method, pattern, handler, permission) — permission is the action required on
# the document named by the path, or None for routes that are not about one.
Route = tuple[str, re.Pattern, Callable, str | None]

_ROUTES: list[Route] = []


def route(method: str, pattern: str, permission: str | None = None):
    def register(fn):
        _ROUTES.append((method, re.compile(f"^{pattern}$"), fn, permission))
        return fn
    return register


# How many references one request may resolve. A page of prose cites tens, not
# thousands; a cap keeps a single request from walking the corpus one id at a
# time under cover of looking like a document.
REF_BATCH = 100


class ApiError(OrpheusError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class FileBody:
    """A payload that is a file on disk rather than JSON.

    `handle()` returns one of these like any other payload, and a transport
    that can send bytes sends them. It is a distinct type rather than a dict
    with an agreed key so that a transport which *cannot* -- or a caller that
    forgot -- fails visibly instead of serialising a `PosixPath` into a JSON
    body and calling that a download.

    It carries a path, not bytes: the file has been located and checked, and
    reading it is the transport's business, which is the only layer that knows
    whether it can stream.
    """

    __slots__ = ("path", "filename", "media_type", "byte_size", "file_hash")

    def __init__(self, *, path, filename, media_type, byte_size, file_hash):
        self.path = path
        self.filename = filename
        self.media_type = media_type
        self.byte_size = byte_size
        self.file_hash = file_hash

    def __repr__(self) -> str:                       # pragma: no cover - debug
        return (f"FileBody({self.filename!r}, {self.byte_size} bytes, "
                f"{self.media_type})")


def handle(store: Store, method: str, path: str, body: dict | None = None,
           token: str | None = None, actor: dict | None = None) -> tuple[int, Any]:
    """Dispatch one request. Returns `(status, payload)`."""
    body = body or {}
    path = "/" + path.strip("/")

    for route_method, pattern, handler, permission in _ROUTES:
        if route_method != method:
            continue
        match = pattern.match(path)
        if not match:
            continue

        if handler.__dict__.get("public"):
            return _run(handler, store, match, body, None)

        resolved = actor or auth.authenticate(store, token)
        if resolved is None:
            return 401, {"error": {"message": "Authentication required."}}

        if permission:
            document_id = match.group("document_id")
            if not auth.can(store, resolved, document_id, permission):
                # Deliberately the same answer whether the document does not
                # exist or is simply not theirs: distinguishing them tells an
                # actor which documents exist.
                return 403, {"error": {
                    "message": f"Not permitted to {permission} document {document_id}."}}
        return _run(handler, store, match, body, resolved)

    return 404, {"error": {"message": f"No route for {method} {path}."}}


def _run(handler, store, match, body, actor) -> tuple[int, Any]:
    try:
        result = handler(store=store, actor=actor, body=body, **match.groupdict())
    except PermissionDenied as exc:
        return 403, {"error": {"message": str(exc)}}
    except NotFound as exc:
        return 404, {"error": {"message": str(exc)}}
    except ingest_mod.OriginalUnavailable as exc:
        # `altered` is not a 404 and not a 400. The row is there, the request
        # was well formed, and the answer is that the store disagrees with its
        # own disk -- which an operator has to act on, and which a client must
        # not retry its way past. 409 is the only code that says that.
        status = {"altered": 409, "redacted": 410}.get(exc.reason, 404)
        return status, {"error": {"message": str(exc), "reason": exc.reason}}
    except ApiError as exc:
        return exc.status, {"error": {"message": str(exc)}}
    except OrpheusError as exc:
        # The core writes its messages for a person, so they are surfaced
        # verbatim rather than replaced with something generic.
        return 400, {"error": {"message": str(exc)}}
    if isinstance(result, tuple):
        return result
    return 200, result


def public(fn):
    fn.public = True
    return fn


def _actor_id(actor: dict | None) -> str | None:
    return actor.get("actor_id") if actor else None


def _reader(store, actor) -> Reader:
    """Who is looking, for the routes that serve corpus-wide views.

    `auth.can()` answers one question about one document. The wiki, the tensions
    and the relation graph are built from many, and none of their routes used to
    ask at all -- see `visibility.py` for the rule and why it is all-or-nothing.
    """
    return Reader(store, actor)


def _see_entity(store, actor, entity_id: str) -> None:
    """Refuse to act on a page the actor could not read: the answer for a page
    that is not there, so it cannot be used to find out which pages exist."""
    found = store.one("SELECT entity_id, merged_into FROM entities "
                      "WHERE entity_id = ?", (entity_id,))
    if found is None:
        raise NotFound(f"No entity {entity_id!r}.")
    landed = entities_mod.get_entity(store, entity_id)["entity_id"]
    if not _reader(store, actor).sees_entity(landed):
        raise NotFound(f"No entity {entity_id!r}.")


def _see_tension(store, actor, tension_id: str) -> None:
    if not _reader(store, actor).sees_tension_id(tension_id):
        raise NotFound(f"No tension {tension_id!r}.")


def _int(body: dict, key: str, default: int) -> int:
    """A number out of a query string, or a message saying it was not one.

    Every count and depth on this surface arrives as text, and `int("")` --
    which is what an empty form field sends -- is a traceback, not an answer.
    A caller who mistypes a limit should be told so.
    """
    raw = body.get(key, default)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ApiError(400, f"{key} must be a whole number, not {raw!r}.")


# ---------------------------------------------------------------------------
# Open routes
# ---------------------------------------------------------------------------

@route("GET", "/health")
@public
def health(**_):
    return {"status": "ok"}


@route("GET", "/capabilities")
def capabilities(store, **_):
    """What this install can do, without doing any of it.

    Includes the active bundle, because "what can this store do" is only half
    answered by the engines: the other half is which ontology is loaded, and a
    store serving a planning bundle answers different questions from one
    serving contracts.
    """
    active = bundle_mod.active(store)
    return {
        "text_extraction": textract.capabilities(),
        "models": llm.status(store),
        "cloud": llm.cloud_policy(store),
        "extraction_engines": engines.available_engines(),
        # Whether, not which: enough for a page to decide to offer a chat.
        "local_model_configured": bool(localmodel.model_id(store)),
        "chat_ready": _chat_ready(store),
        "bundle": _bundle_summary(active),
        "confidence_rubric": rubric.CONFIDENCE,
    }


def _bundle_summary(active: dict | None) -> dict | None:
    if not active:
        return None
    metadata = active.get("metadata") or {}
    return {"bundle_id": active.get("bundleId"),
            "version": active.get("bundleVersion"),
            "name": metadata.get("name"),
            "object_types": [o["id"] for o in
                             bundle_mod.managed_object_types(active)]}


@route("GET", "/bundle")
def get_bundle(store, **_):
    return bundle_mod.active(store) or bundle_mod.load()


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

@route("GET", "/folders")
def list_folders(store, actor, body, **_):
    visible = {d["document_id"] for d in auth.visible_documents(store, actor, limit=1_000_000)}
    return {"folders": sources_mod.all_folders(store, visible)}


@route("GET", "/documents")
def list_documents(store, actor, body, **_):
    """The documents this actor may see directly in one folder (the top by default).

    Folders are derived from where each file was found (`sources.py`) and are
    counted over what this actor may see, so a folder's name and size never
    reveal a document they cannot read.
    """
    limit = _int(body, "limit", 100)
    folder = sources_mod.clean_path(body.get("folder"))
    everything = auth.visible_documents(store, actor, limit=1_000_000)
    visible_ids = {d["document_id"] for d in everything}
    inside = sources_mod.documents_directly_in(store, folder, visible_ids)
    return {"documents": [d for d in everything if d["document_id"] in inside][:limit],
            "n_documents": len(inside),
            "n_all": len(visible_ids),
            "tree": sources_mod.tree(store, visible_ids, folder),
            **sources_mod.folders(store, visible_ids, folder)}


@route("POST", "/documents")
def create_document(store, actor, body, **_):
    path = body.get("path")
    if not path:
        raise ApiError(400, "Give a `path` to ingest.")
    kind = body.get("source_kind", "api")
    if kind not in sources_mod.SOURCE_KINDS or kind == "migrated":
        raise ApiError(400, "`source_kind` is one of cli, upload, api.")
    return ingest_mod.ingest(store, path, actor_id=_actor_id(actor),
                             storage_root=body.get("storage_root", "storage"),
                             filename=body.get("filename"),
                             visibility=body.get("visibility", "private"),
                             original_path=body.get("original_path"),
                             source_kind=kind)


@route("GET", r"/documents/(?P<document_id>[^/]+)", permission="view")
def get_document(store, document_id, actor, **_):
    document = ingest_mod.get_document(store, document_id)
    if document is None:
        raise NotFound(f"No document {document_id!r}.")
    # The runs come with the document because "what has been tried on this, and
    # did any of it fail" is part of reading it. A partial run -- deterministic
    # findings kept, model pass failed -- is otherwise invisible to anyone who
    # arrives after the person who started it.
    runs = store.query(
        "SELECT run_id, tier, status, error, n_entities, started_at, finished_at "
        "FROM extraction_runs WHERE document_id = ? ORDER BY started_at DESC",
        (document_id,))
    return {**document, "review": review.review_progress(store, document_id),
            # Everywhere this file was found, not just where it was found first.
            "sources": sources_mod.sources_for(store, document_id),
            "discard_blocked": redact_mod.why_not_discardable(store, document_id),
            "runs": [dict(r) for r in runs],
            "original": _original_summary(store, document_id),
            # What this actor may do, resolved once here rather than guessed
            # at by every client that wants to know whether to draw a button.
            "permissions": {action: auth.can(store, actor, document_id, action)
                            for action in rubric.ACTIONS}}


def _original_summary(store, document_id: str) -> dict:
    """Is the file still there -- without reading it.

    `verify=False` on purpose. A page load should not hash a fifty-megabyte
    PDF to decide whether to draw a link, and the download itself hashes
    anyway. So this answers the cheap question, "is there a file", and the
    download answers the expensive one, "is it the right file". A page that
    offers the link and a download that then refuses is the correct pair: the
    second is a real finding and deserves to be seen, not hidden by greying
    out a button.
    """
    try:
        located = ingest_mod.original(store, document_id, verify=False)
    except ingest_mod.OriginalUnavailable as exc:
        return {"available": False, "reason": exc.reason, "message": str(exc)}
    return {"available": True, "byte_size": located["byte_size"],
            "media_type": located["media_type"],
            "file_hash": located["file_hash"]}


@route("GET", r"/documents/(?P<document_id>[^/]+)/text", permission="view")
def get_text(store, document_id, **_):
    _refuse_if_redacted(store, document_id)
    return {"document_id": document_id,
            "pages": ingest_mod.document_pages(store, document_id)}


def _refuse_if_redacted(store, document_id: str) -> None:
    """A redacted document has no text, no instances and no original.

    Those routes would answer with empty lists, which reads as "this document
    said nothing" rather than "this document was removed". The difference is
    the whole point of keeping the row.
    """
    row = store.one("SELECT redacted_at, redaction_note FROM documents "
                    "WHERE document_id = ?", (document_id,))
    if row and row["redacted_at"]:
        raise ApiError(410, f"Document {document_id!r} was redacted on "
                            f"{row['redacted_at']}: {row['redaction_note']}")


@route("POST", r"/documents/(?P<document_id>[^/]+)/redact", permission="delete")
def post_redact(store, document_id, actor, body, **_):
    """Destroy everything read from a document; keep the record it was here.

    `delete` permission, which resolves to the document's owner and to
    administrators -- the same two who could have shared it. A `viewer` or an
    `editor` cannot, and neither can a link: a share is permission to work on
    a document, never to remove one.

    `?dry_run=1` counts what would go without touching anything. Offering an
    irreversible action without a way to look first is not offering a choice.
    """
    dry_run = str(body.get("dry_run", "")).lower() in ("1", "true", "yes")
    return redact_mod.redact_document(
        store, document_id, actor_id=_actor_id(actor),
        note=body.get("note"), dry_run=dry_run)


@route("POST", r"/documents/(?P<document_id>[^/]+)/move", permission="delete")
def post_move(store, document_id, actor, body, **_):
    """File a document under another folder, keeping where it was as history."""
    return sources_mod.move_document(store, document_id, body.get("folder") or "",
                                     _actor_id(actor), from_folder=body.get("from_folder"))


@route("POST", r"/documents/(?P<document_id>[^/]+)/discard", permission="delete")
def post_discard(store, document_id, actor, body, **_):
    """Delete a document nothing has been read from. Otherwise, Redact."""
    return redact_mod.discard_document(store, document_id, actor_id=_actor_id(actor),
                                       note=body.get("note"))


@route("GET", r"/documents/(?P<document_id>[^/]+)/original", permission="view")
def get_original(store, document_id, body, **_):
    """The file as it was uploaded.

    Everything else this surface returns is Orpheus's reading of a document:
    text with page markers, instances, excerpts, a wiki page. All of it is
    derived, and a reviewer confirming a finding is entitled to the thing it
    was derived from -- the signature block, the table that lost its columns in
    text extraction, the handwriting the OCR guessed at.

    `?metadata=1` answers without the file: what it is, how big, and whether it
    is still there and still itself. That is the question a client asks before
    deciding to fetch fifty megabytes, and answering it with fifty megabytes
    would be a strange way to do it.
    """
    wants_metadata = str(body.get("metadata", "")).lower() in ("1", "true", "yes")
    located = ingest_mod.original(store, document_id)
    if wants_metadata:
        return {"document_id": document_id,
                "filename": located["filename"],
                "media_type": located["media_type"],
                "byte_size": located["byte_size"],
                "file_hash": located["file_hash"],
                "available": True}
    return FileBody(path=located["path"], filename=located["filename"],
                    media_type=located["media_type"],
                    byte_size=located["byte_size"],
                    file_hash=located["file_hash"])


@route("GET", r"/documents/(?P<document_id>[^/]+)/pages/(?P<page_no>\d+)/scan",
       permission="view")
def get_page_scan(store, document_id, page_no, **_):
    """The image a scanned page was read from, for checking the reading."""
    located = ingest_mod.page_scan(store, document_id, int(page_no))
    return FileBody(path=located["path"], filename=located["filename"],
                    media_type=located["media_type"],
                    byte_size=located["byte_size"], file_hash=located["file_hash"])


@route("GET", r"/documents/(?P<document_id>[^/]+)/pages/(?P<page_no>\d+)/boxes",
       permission="view")
def get_page_boxes(store, document_id, page_no, body, **_):
    """Where a quotation sits on that scan: boxes on a 0-1000 grid."""
    return ingest_mod.page_boxes(store, document_id, int(page_no),
                                 body.get("excerpt") or None)


@route("POST", r"/documents/(?P<document_id>[^/]+)/classify", permission="edit")
def post_classify(store, document_id, actor, body, **_):
    _refuse_if_redacted(store, document_id)
    return classify.classify(store, document_id, actor_id=_actor_id(actor),
                             tier=body.get("tier", "local"),
                             opt_in=bool(body.get("cloud_opt_in")),
                             engine=body.get("engine") or None)


@route("POST", r"/documents/(?P<document_id>[^/]+)/extract", permission="edit")
def post_extract(store, document_id, actor, body, **_):
    _refuse_if_redacted(store, document_id)
    return extract_mod.extract(store, document_id, tier=llm_mod.default_tier(body.get("tier")),
                               actor_id=_actor_id(actor),
                               opt_in=bool(body.get("cloud_opt_in")),
                               deterministic=body.get("deterministic", True),
                               force=bool(body.get("force")),
                               engine_name=body.get("engine"))


@route("GET", r"/documents/(?P<document_id>[^/]+)/instances", permission="view")
def get_instances(store, document_id, body, **_):
    _refuse_if_redacted(store, document_id)
    return {"instances": extract_mod.document_instances(
        store, document_id, type_id=body.get("type_id"),
        include_rejected=bool(body.get("include_rejected")))}


@route("GET", r"/documents/(?P<document_id>[^/]+)/history", permission="view")
def get_history(store, document_id, **_):
    from .audit import document_history
    return {"history": document_history(store, document_id)}


@route("POST", r"/documents/(?P<document_id>[^/]+)/review", permission="edit")
def post_document_review(store, document_id, actor, body, **_):
    _refuse_if_redacted(store, document_id)
    return review.mark_document_reviewed(store, document_id, _actor_id(actor),
                                         reviewed=body.get("reviewed", True))


@route("POST", r"/documents/(?P<document_id>[^/]+)/share", permission="share")
def post_share(store, document_id, actor, body, **_):
    _refuse_if_redacted(store, document_id)
    return {"share": auth.share_document(store, document_id, body["actor_id"],
                                         body.get("role", "viewer"), actor)}


@route("POST", r"/documents/(?P<document_id>[^/]+)/visibility", permission="share")
def post_visibility(store, document_id, actor, body, **_):
    _refuse_if_redacted(store, document_id)
    return {"visibility": auth.set_visibility(store, document_id,
                                              body["visibility"], _actor_id(actor))}


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------

def _instance_permission(store, actor, instance_id) -> str:
    location = review.locate_instance(store, instance_id)
    auth.require(store, actor, location["document_id"], "edit")
    return location["document_id"]


@route("POST", r"/instances/(?P<instance_id>[^/]+)/confirm")
def post_confirm(store, instance_id, actor, body, **_):
    _instance_permission(store, actor, instance_id)
    return {"instance_id": review.confirm_instance(store, instance_id,
                                                   _actor_id(actor),
                                                   note=body.get("note"))}


@route("POST", r"/instances/(?P<instance_id>[^/]+)/amend")
def post_amend(store, instance_id, actor, body, **_):
    _instance_permission(store, actor, instance_id)
    changes = body.get("changes")
    if not changes:
        raise ApiError(400, "Give `changes` as a mapping of property to value.")
    return {"instance_id": review.amend_instance(store, instance_id, changes,
                                                 _actor_id(actor),
                                                 note=body.get("note"))}


@route("POST", r"/instances/(?P<instance_id>[^/]+)/reject")
def post_reject(store, instance_id, actor, body, **_):
    _instance_permission(store, actor, instance_id)
    return {"instance_id": review.reject_instance(store, instance_id,
                                                  _actor_id(actor),
                                                  note=body.get("note"))}


@route("GET", "/schema-amendments")
def get_amendments(store, body, **_):
    return {"amendments": review.schema_amendments(
        store, status=body.get("status", "pending"))}


@route("POST", r"/schema-amendments/(?P<amendment_id>[^/]+)/review")
def post_amendment_review(store, amendment_id, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Accepting a schema amendment changes the bundle for every "
            "document, so it is an administrator decision.")
    return review.review_schema_amendment(store, amendment_id,
                                          body.get("decision", "rejected"),
                                          _actor_id(actor), note=body.get("note"))


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

@route("POST", r"/documents/(?P<document_id>[^/]+)/concepts/evaluate",
       permission="edit")
def post_evaluate(store, document_id, actor, **_):
    _refuse_if_redacted(store, document_id)
    return {"results": concepts.evaluate_concepts(store, document_id,
                                                  actor_id=_actor_id(actor))}


@route("POST", r"/documents/(?P<document_id>[^/]+)/score", permission="edit")
def post_score(store, document_id, actor, body, **_):
    _refuse_if_redacted(store, document_id)
    return concepts.evaluate_score(store, document_id, body.get("score_id"),
                                   actor_id=_actor_id(actor))


@route("GET", r"/documents/(?P<document_id>[^/]+)/evaluations", permission="view")
def get_evaluations(store, document_id, body, **_):
    _refuse_if_redacted(store, document_id)
    return {"evaluations": concepts.document_evaluations(
        store, document_id, kind=body.get("kind"),
        include_stale=body.get("include_stale", True))}


@route("POST", r"/evaluations/(?P<evaluation_id>[^/]+)/review")
def post_evaluation_review(store, evaluation_id, actor, body, **_):
    return {"evaluation_id": concepts.review_evaluation(
        store, evaluation_id, body.get("status", "confirmed"),
        _actor_id(actor), note=body.get("note"))}


@route("POST", r"/documents/(?P<document_id>[^/]+)/corpus-analysis",
       permission="edit")
def post_corpus_analysis(store, document_id, actor, body, **_):
    _refuse_if_redacted(store, document_id)
    return analysis.corpus_analysis(store, document_id, actor_id=_actor_id(actor),
                                    narrate=bool(body.get("narrate")),
                                    tier=body.get("tier", "cloud"),
                                    opt_in=bool(body.get("cloud_opt_in")))


# ---------------------------------------------------------------------------
# Entities: the wiki
# ---------------------------------------------------------------------------

@route("GET", "/entities")
def get_entities(store, actor, body, **_):
    limit = _int(body, "limit", 100)
    viewer = _reader(store, actor)
    # A restricted reader's page is filtered *after* the query, so the limit has
    # to be applied after as well: cutting first would hand back fewer than
    # asked for, and a short page reads as a small corpus.
    wanted = body.get("domain_id") or None
    # Filtering by domain happens after the query too, so it follows the same
    # rule: cut last.
    rows = entities_mod.list_entities(
        store, type_id=body.get("type_id"), status=body.get("status"),
        query=body.get("q"),
        limit=limit if viewer.unrestricted and not wanted else 10_000)
    if not viewer.unrestricted:
        rows = [r for r in rows if viewer.sees_entity(r["entity_id"])]
    placed = domains_mod.domains_for(store)
    names = {d["domain_id"]: d["name"] for d in domains_mod.list_domains(store)}
    for row in rows:
        row["domain_id"] = placed.get(row["entity_id"])
        row["domain"] = names.get(row["domain_id"])
    if wanted:
        wanted = None if wanted == "none" else wanted
        rows = [r for r in rows if r["domain_id"] == wanted]
    return {"entities": rows[:limit]}


@route("POST", "/entities")
def post_entity(store, actor, body, **_):
    if not body.get("type_id") or not body.get("canonical_name"):
        raise ApiError(400, "Give `type_id` and `canonical_name`.")
    entity_id = entities_mod.create_entity(
        store, body["type_id"], body["canonical_name"],
        actor_id=_actor_id(actor), description=body.get("description"))
    return {"entity_id": entity_id}


@route("POST", "/pages/propose")
def post_page_propose(store, actor, body, **_):
    """A page somebody -- usually an agent -- thinks should exist.

    `POST /entities` is a person naming a page, so it is confirmed. This is not
    that (and is not `POST /entities/propose`, which proposes pages from extracted
    mentions): the page is created *unconfirmed*, from a model, and goes to the people
    who decide on pages of its type (`domains.awaiting`). It never confirms
    anything and nothing about it reads as a person's say-so.

    If a page of that name and type already exists and this reader can see it,
    that page is returned instead of a duplicate, with its state, so the caller
    can say "it is already there, and unconfirmed" rather than propose again.
    """
    if not body.get("type_id") or not body.get("canonical_name"):
        raise ApiError(400, "Give `type_id` and `canonical_name`.")
    type_id, name = body["type_id"], " ".join(str(body["canonical_name"]).split())
    viewer = _reader(store, actor)
    key = entities_mod._key(store, type_id, name)
    for row in store.query(
            "SELECT entity_id, canonical_name, status FROM entities "
            "WHERE type_id = ? AND naive_key = ? AND merged_into IS NULL",
            (type_id, key)):
        if viewer.sees_entity(row["entity_id"]):
            return {"entity_id": row["entity_id"], "created": False,
                    "status": row["status"],
                    "canonical_name": row["canonical_name"]}
    entity_id = entities_mod.create_entity(
        store, type_id, name, actor_id=_actor_id(actor),
        description=body.get("description"), source="ai_cloud")
    return {"entity_id": entity_id, "created": True, "status": "unconfirmed",
            "canonical_name": name}


@route("POST", "/feedback")
def post_feedback(store, actor, body, **_):
    """Tell the people who decide on a page that it is wrong, stale, missing
    something or unclear. Anyone who can see the page may."""
    if not body.get("entity_id"):
        raise ApiError(400, "Give `entity_id`.")
    _see_entity(store, actor, body["entity_id"])
    item = feedback_mod.submit(store, body["entity_id"], body.get("kind") or "",
                               body.get("comment") or "", _actor_id(actor))
    # The submitter is not shown the queue; they are told it was received.
    return {"feedback_id": item["feedback_id"], "status": item["status"]}


@route("GET", "/feedback")
def get_feedback(store, actor, body, **_):
    """Feedback on pages this actor curates (all of it, for an administrator)."""
    status = body.get("status") or "open"
    return {"feedback": [f for f in feedback_mod.list_feedback(store, status)
                         if auth.can_work_feedback(store, actor, f["entity_id"])],
            "status": status}


def _feedback_for(store, actor, feedback_id: str) -> dict:
    """An item this actor may act on; anything else is "not found", so the
    answer cannot be used to find out what has been reported."""
    item = feedback_mod.get_feedback(store, feedback_id)
    if not auth.can_work_feedback(store, actor, item["entity_id"]):
        raise NotFound(f"No feedback {feedback_id!r}.")
    return item


@route("POST", r"/feedback/(?P<feedback_id>[^/]+)/settle")
def post_feedback_settle(store, feedback_id, actor, body, **_):
    _feedback_for(store, actor, feedback_id)
    return feedback_mod.settle(store, feedback_id, body.get("status") or "",
                               _actor_id(actor), note=body.get("note"))


@route("POST", r"/feedback/(?P<feedback_id>[^/]+)/reopen")
def post_feedback_reopen(store, feedback_id, actor, body, **_):
    _feedback_for(store, actor, feedback_id)
    return feedback_mod.reopen(store, feedback_id, _actor_id(actor))


@route("GET", "/entities/duplicates")
def get_duplicate_pages(store, actor, body, **_):
    """Pages that look like one thing. The queue cannot show these: every
    mention has a home, so the split is invisible exactly when the machine has
    finished."""
    viewer = _reader(store, actor)
    pairs = entities_mod.duplicate_pages(
        store, type_id=body.get("type_id"),
        limit=_int(body, "limit", 50) if viewer.unrestricted else 10_000)
    if not viewer.unrestricted:
        # A pair is offered for merging, so both halves must be pages the
        # reader could open: a pair with one hidden half names it.
        pairs = [p for p in pairs
                 if viewer.sees_entity(p["keep"]["entity_id"])
                 and viewer.sees_entity(p["merge"]["entity_id"])
                 ][:_int(body, "limit", 50)]
    return {"pairs": pairs}


@route("GET", r"/entities/(?P<entity_id>[^/]+)")
def get_entity_page(store, entity_id, actor, body, **_):
    """The page. A projection of mentions, so every line carries a source.

    A page that rests on a document the reader may not see is not there at all:
    the same 404 as one that does not exist.
    """
    page = entities_mod.entity_page(
        store, entity_id,
        include_unconfirmed=body.get("include_unconfirmed", "1") not in
        ("0", "false", "False", False),
        viewer=_reader(store, actor))
    landed = page["entity"]["entity_id"]
    domain = domains_mod.domain_of(store, landed)
    # What the page needs to draw only what this person may do. The decision is
    # still made again by every route that acts.
    page["curation"] = {
        "domain": domain,
        "curators": domains_mod.curators_of(store, domain["domain_id"]) if domain else [],
        "stewarded": bool(domain) and domains_mod.is_stewarded(store, domain["domain_id"]),
        "can_curate": auth.can_curate(store, actor, landed),
    }
    # How far to rely on it, with the reasons. Not a confirmation.
    page["authority"] = authority_mod.authority_of(store, [landed])[landed]
    return page


@route("POST", r"/entities/(?P<entity_id>[^/]+)/rename")
def post_entity_rename(store, entity_id, actor, body, **_):
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    if not body.get("canonical_name"):
        raise ApiError(400, "Give `canonical_name`.")
    entities_mod.rename_entity(store, entity_id, body["canonical_name"],
                               _actor_id(actor), note=body.get("note"))
    return {"entity_id": entity_id}


@route("POST", r"/entities/(?P<entity_id>[^/]+)/describe")
def post_entity_describe(store, entity_id, actor, body, **_):
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    entities_mod.describe_entity(store, entity_id, body.get("description") or "",
                                 _actor_id(actor), note=body.get("note"))
    return {"entity_id": entity_id}


@route("POST", r"/entities/(?P<entity_id>[^/]+)/confirm")
def post_entity_confirm(store, entity_id, actor, body, **_):
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    entities_mod.confirm_entity(store, entity_id, _actor_id(actor),
                                note=body.get("note"))
    return {"entity_id": entity_id, "status": "confirmed"}


@route("POST", r"/entities/(?P<entity_id>[^/]+)/reject")
def post_entity_reject(store, entity_id, actor, body, **_):
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    entities_mod.reject_entity(store, entity_id, _actor_id(actor),
                               note=body.get("note"))
    return {"entity_id": entity_id, "status": "rejected"}


@route("POST", r"/entities/(?P<entity_id>[^/]+)/delete")
def post_entity_delete(store, entity_id, actor, body, **_):
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    return entities_mod.delete_entity(store, entity_id, _actor_id(actor), note=body.get("note"))


@route("POST", r"/entities/(?P<entity_id>[^/]+)/merge")
def post_entity_merge(store, entity_id, actor, body, **_):
    if not body.get("merge_id"):
        raise ApiError(400, "Give `merge_id`: the entity being merged away.")
    _see_entity(store, actor, entity_id)
    _see_entity(store, actor, body["merge_id"])
    # Both pages: folding a page into a stewarded one, or one out of it, is
    # deciding on both.
    auth.require_curator(store, actor, entity_id)
    auth.require_curator(store, actor, body["merge_id"])
    return entities_mod.merge_entities(store, entity_id, body["merge_id"],
                                       _actor_id(actor), note=body.get("note"))


@route("POST", r"/entities/(?P<entity_id>[^/]+)/mentions")
def post_entity_link(store, entity_id, actor, body, **_):
    if not body.get("instance_id"):
        raise ApiError(400, "Give `instance_id`.")
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    auth.require(store, actor,
                 review.locate_instance(store, body["instance_id"])["document_id"],
                 "edit")
    return entities_mod.link_mention(
        store, entity_id, body["instance_id"], actor_id=_actor_id(actor),
        basis=body.get("basis", "human"), note=body.get("note"))


@route("POST", r"/entities/(?P<entity_id>[^/]+)/mentions/(?P<instance_id>[^/]+)/confirm")
def post_link_confirm(store, entity_id, instance_id, actor, body, **_):
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    return entities_mod.confirm_link(store, entity_id, instance_id,
                                     _actor_id(actor), note=body.get("note"))


@route("POST", r"/entities/(?P<entity_id>[^/]+)/mentions/(?P<instance_id>[^/]+)/unlink")
def post_link_unlink(store, entity_id, instance_id, actor, body, **_):
    _see_entity(store, actor, entity_id)
    auth.require_curator(store, actor, entity_id)
    return entities_mod.unlink_mention(store, entity_id, instance_id,
                                       _actor_id(actor), note=body.get("note"))


# ---------------------------------------------------------------------------
# Domains: who decides on which pages
# ---------------------------------------------------------------------------

@route("GET", "/domains")
def get_domains(store, actor, body, **_):
    """Every domain, who curates it, and how much of it is waiting.

    Open to any signed-in person: who is responsible for a page is the thing a
    reader needs to know to ask the right one.
    """
    listed = domains_mod.list_domains(store)
    # Who can be added is only offered to somebody who may add them, so this
    # is not a way to list everyone's name.
    manager = actor.get("is_admin") or any(
        c["actor_id"] == _actor_id(actor) for d in listed for c in d["curators"])
    for d in listed:
        d["can_manage"] = auth.can_manage_domain(store, actor, d["domain_id"])
    return {"domains": listed,
            "can_admin": bool(actor.get("is_admin")),
            "types": domains_mod.all_types(store),
            "people": domains_mod.people(store) if manager else [],
            "mine": domains_mod.awaiting(store, _actor_id(actor))}


@route("POST", "/domains")
def post_domain(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Creating a domain is an administrator decision.")
    if not body.get("name"):
        raise ApiError(400, "Give `name`.")
    return {"domain_id": domains_mod.create_domain(
        store, body["name"], _actor_id(actor), description=body.get("description"))}


@route("POST", r"/domains/(?P<domain_id>[^/]+)/update")
def post_domain_update(store, domain_id, actor, body, **_):
    domains_mod.get_domain(store, domain_id)
    if not auth.can_manage_domain(store, actor, domain_id):
        raise PermissionDenied("Only an administrator or a curator of this "
                               "domain may change it.")
    return domains_mod.update_domain(
        store, domain_id, _actor_id(actor), name=body.get("name"),
        description=body.get("description"))


@route("POST", r"/domains/(?P<domain_id>[^/]+)/retire")
def post_domain_retire(store, domain_id, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Retiring a domain is an administrator decision.")
    return domains_mod.retire_domain(store, domain_id, _actor_id(actor),
                                     note=body.get("note"))


@route("POST", r"/domains/(?P<domain_id>[^/]+)/types")
def post_domain_type(store, domain_id, actor, body, **_):
    """Make this the default home of a type's pages.

    Administrator only: it moves every page of the type, and so moves who
    decides on all of them.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied("Assigning a type to a domain changes who decides "
                               "on every page of it, so it is an administrator "
                               "decision.")
    if not body.get("type_id"):
        raise ApiError(400, "Give `type_id`.")
    return domains_mod.assign_type(store, domain_id, body["type_id"],
                                   _actor_id(actor))


@route("POST", r"/domains/types/(?P<type_id>[^/]+)/remove")
def post_domain_type_remove(store, type_id, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Taking a type out of a domain is an "
                               "administrator decision.")
    return {"removed": domains_mod.unassign_type(store, type_id, _actor_id(actor))}


@route("POST", r"/domains/(?P<domain_id>[^/]+)/curators")
def post_domain_curator(store, domain_id, actor, body, **_):
    """Hand the work to somebody. Administrators and current curators may."""
    domains_mod.get_domain(store, domain_id)
    if not auth.can_manage_domain(store, actor, domain_id):
        raise PermissionDenied("Only an administrator or a curator of this "
                               "domain may add a curator.")
    if not body.get("actor_id"):
        raise ApiError(400, "Give `actor_id`.")
    return {"curators": domains_mod.add_curator(
        store, domain_id, body["actor_id"], _actor_id(actor))}


@route("POST", r"/domains/(?P<domain_id>[^/]+)/curators/(?P<curator_id>[^/]+)/remove")
def post_domain_curator_remove(store, domain_id, curator_id, actor, body, **_):
    domains_mod.get_domain(store, domain_id)
    if not auth.can_manage_domain(store, actor, domain_id):
        raise PermissionDenied("Only an administrator or a curator of this "
                               "domain may remove a curator.")
    return {"curators": domains_mod.remove_curator(
        store, domain_id, curator_id, _actor_id(actor),
        # Taking the last one out opens the domain to everybody.
        allow_last=bool(actor.get("is_admin")))}


@route("POST", r"/entities/(?P<entity_id>[^/]+)/domain")
def post_entity_domain(store, entity_id, actor, body, **_):
    """Move one page to another domain, or with an empty `domain_id` back to its
    type's.

    Moving a page changes who decides on it, so the mover must be able to
    decide on it where it is, and on it where it is going.
    """
    _see_entity(store, actor, entity_id)
    landed = entities_mod.get_entity(store, entity_id)["entity_id"]
    auth.require_curator(store, actor, landed)
    target = body.get("domain_id") or None
    if target and domains_mod.is_stewarded(store, target) \
            and not auth.can_manage_domain(store, actor, target):
        raise PermissionDenied(
            "That domain has curators, and you are not one of them, so you "
            "cannot place a page in it.")
    return domains_mod.assign_entity(store, landed, target, _actor_id(actor))


@route("POST", "/entities/propose")
def post_entities_propose(store, actor, body, **_):
    """Turn a pile of mentions into a reviewable queue.

    Everything it makes is unconfirmed and linked on the weakest basis there
    is. It decides nothing; a person confirming a page is what makes it real.

    It groups every unlinked mention in the store, so what it *answers* is
    filtered: a restricted reader is told about the pages they could open, not
    the names of the ones it made from documents they cannot.
    """
    made = entities_mod.propose_entities(store, type_id=body.get("type_id"),
                                         actor_id=_actor_id(actor))
    viewer = _reader(store, actor)
    if not viewer.unrestricted:
        made["entities"] = [e for e in made["entities"]
                            if viewer.sees_entity(e["entity_id"])]
    return made


@route("GET", "/mentions/unlinked")
def get_unlinked_mentions(store, actor, body, **_):
    viewer = _reader(store, actor)
    limit = _int(body, "limit", 200)
    if body.get("document_id") and not viewer.can_view(body["document_id"]):
        raise PermissionDenied(f"Not permitted to view {body['document_id']}.")
    rows = entities_mod.unlinked_mentions(
        store, type_id=body.get("type_id"), document_id=body.get("document_id"),
        limit=limit if viewer.unrestricted else 10_000)
    if not viewer.unrestricted:
        rows = [r for r in rows if viewer.can_view(r["document_id"])][:limit]
    return {"mentions": rows}


@route("GET", r"/mentions/(?P<instance_id>[^/]+)/candidates")
def get_mention_candidates(store, instance_id, actor, body, **_):
    location = review.locate_instance(store, instance_id)
    auth.require(store, actor, location["document_id"], "view")
    viewer = _reader(store, actor)
    limit = _int(body, "limit", 10)
    found = entities_mod.candidates_for_mention(
        store, instance_id, limit=limit if viewer.unrestricted else 200)
    if not viewer.unrestricted:
        # The candidates are *other* pages, which may rest on documents this
        # reader may not see even though they may see this mention's.
        found = [c for c in found if viewer.sees_entity(c["entity_id"])][:limit]
    return {"instance_id": instance_id, "candidates": found}


@route("GET", r"/documents/(?P<document_id>[^/]+)/entities", permission="view")
def get_document_entities(store, document_id, actor, **_):
    _refuse_if_redacted(store, document_id)
    viewer = _reader(store, actor)
    # A page this document is evidence for may also rest on documents the
    # reader may not see; naming it would say so.
    return {"entities": [e for e in
                         entities_mod.entities_in_document(store, document_id)
                         if viewer.sees_entity(e["entity_id"])]}


# ---------------------------------------------------------------------------
# Tensions: conflicts that survive review
# ---------------------------------------------------------------------------
#
# Registered before nothing and after the entity routes on purpose: the paths
# here are all `/tensions...`, which no earlier pattern can swallow. The entity
# routes learned that lesson the hard way -- `/entities/duplicates` registered
# after `/entities/<id>` is a page called "duplicates".

@route("GET", "/tensions")
def get_tensions(store, actor, body, **_):
    viewer = _reader(store, actor)
    limit = _int(body, "limit", 200)
    rows = tensions_mod.list_tensions(
        store, scope=body.get("scope"), subject_id=body.get("subject_id"),
        status=body.get("status"), kind=body.get("kind"),
        open_only=body.get("standing") in ("1", "true", "True", True),
        limit=limit if viewer.unrestricted else 10_000)
    if not viewer.unrestricted:
        # All or nothing: a tension with a side the reader cannot see would
        # quote that side in its summary.
        rows = [r for r in rows if viewer.sees_tension(r)][:limit]
    return {"tensions": rows}


@route("POST", "/tensions")
def post_tension(store, actor, body, **_):
    """Record a conflict. Needs at least two cited sides, and says why if not."""
    if not body.get("kind") or not body.get("summary"):
        raise ApiError(400, "Give `kind` and `summary`.")
    sides = body.get("sides") or []
    if isinstance(sides, str):
        sides = [s.strip() for s in sides.split(",") if s.strip()]
    tension_id = tensions_mod.raise_tension(
        store, kind=body["kind"], summary=body["summary"], sides=sides,
        actor_id=_actor_id(actor), scope=body.get("scope", "entity"),
        subject_id=body.get("subject_id"), property_id=body.get("property_id"),
        detail=body.get("detail"))
    return {"tension_id": tension_id}


@route("GET", "/tensions/conflicts")
def get_conflicts(store, actor, body, **_):
    """Properties whose reviewed mentions disagree, whether or not recorded.

    Reads only. Turning these into rows is `POST /tensions/propose`, because
    the machine can see that two values differ and cannot see whether the
    difference matters.
    """
    if not actor.get("is_admin"):
        if not body.get("entity_id"):
            raise PermissionDenied(
                "Conflicts across the whole corpus quote values from documents "
                "you may not be able to read, so they are an administrator "
                "view. Pass entity_id to ask about one page.")
        _see_entity(store, actor, body["entity_id"])
    return {"conflicts": tensions_mod.detect_conflicts(
        store, entity_id=body.get("entity_id"), type_id=body.get("type_id"),
        reviewed_only=body.get("reviewed_only", "1") not in
        ("0", "false", "False", False))}


@route("POST", "/tensions/propose")
def post_tensions_propose(store, actor, body, **_):
    if not actor.get("is_admin"):
        if not body.get("entity_id"):
            raise PermissionDenied(
                "Proposing tensions reads every document in the store, so "
                "without entity_id it is an administrator action.")
        _see_entity(store, actor, body["entity_id"])
    return tensions_mod.propose_tensions(
        store, actor_id=_actor_id(actor), entity_id=body.get("entity_id"),
        type_id=body.get("type_id"),
        reviewed_only=body.get("reviewed_only", "1") not in
        ("0", "false", "False", False))


@route("GET", r"/tensions/(?P<tension_id>tns_[^/]+)")
def get_tension(store, tension_id, actor, **_):
    found = tensions_mod.get_tension(store, tension_id)
    if not _reader(store, actor).sees_tension_id(tension_id):
        raise NotFound(f"No tension {tension_id!r}.")
    return found


@route("POST", r"/tensions/(?P<tension_id>tns_[^/]+)/accept")
def post_tension_accept(store, tension_id, actor, body, **_):
    _see_tension(store, actor, tension_id)
    """The conflict is real and it stands. A finished piece of review work."""
    return tensions_mod.accept_tension(
        store, tension_id, _actor_id(actor), note=body.get("note"))


@route("POST", r"/tensions/(?P<tension_id>tns_[^/]+)/resolve")
def post_tension_resolve(store, tension_id, actor, body, **_):
    _see_tension(store, actor, tension_id)
    if not body.get("resolution"):
        raise ApiError(400, "Give `resolution` -- a resolved tension with no "
                            "account of the reasoning looks decided and cannot "
                            "be checked.")
    return tensions_mod.resolve_tension(
        store, tension_id, _actor_id(actor), body["resolution"])


@route("POST", r"/tensions/(?P<tension_id>tns_[^/]+)/withdraw")
def post_tension_withdraw(store, tension_id, actor, body, **_):
    _see_tension(store, actor, tension_id)
    if not body.get("reason"):
        raise ApiError(400, "Give `reason`.")
    return tensions_mod.withdraw_tension(
        store, tension_id, _actor_id(actor), body["reason"])


@route("GET", r"/documents/(?P<document_id>[^/]+)/tensions", permission="view")
def get_document_tensions(store, document_id, actor, **_):
    """Every tension this document is a side of, however it is scoped."""
    viewer = _reader(store, actor)
    return {"tensions": [t for t in
                         tensions_mod.tensions_for_document(store, document_id)
                         if viewer.sees_tension(t)]}


# ---------------------------------------------------------------------------
# Reading with the machine, a passage at a time
# ---------------------------------------------------------------------------

@route("POST", r"/documents/(?P<document_id>[^/]+)/passages/(?P<page_no>\d+)/read",
       permission="view")
def post_read_passage(store, document_id, page_no, actor, body, **_):
    """Offer what this page seems to hold, and record that it was read.

    A POST guarded by `view` rather than `edit`, which looks odd and is right:
    it writes, but what it writes is a fact about the reader's own progress and
    a set of proposals, not a change to the document. Requiring `edit` would
    stop a viewer from reading with the companion at all.
    """
    _refuse_if_redacted(store, document_id)
    engine = body.get("engine", companion_mod.DEFAULT_ENGINE)
    tier = llm_mod.default_tier(body.get("tier"))
    engine = _resolve_ai_engine(store, engine, tier)
    return companion_mod.read_passage(
        store, document_id, int(page_no), actor_id=_actor_id(actor),
        engine=engine,
        tier=tier,
        opt_in=body.get("cloud_opt_in") in ("1", "true", "True", True),
        context_chars=_int(body, "context_chars",
                           companion_mod.DEFAULT_CONTEXT_CHARS))


@route("GET", r"/documents/(?P<document_id>[^/]+)/passages/(?P<page_no>\d+)",
       permission="view")
def get_passage(store, document_id, page_no, body, **_):
    _refuse_if_redacted(store, document_id)
    return companion_mod.passage(store, document_id, int(page_no),
                                 status=body.get("status", "offered"))


@route("GET", r"/documents/(?P<document_id>[^/]+)/reading", permission="view")
def get_reading_progress(store, document_id, actor, **_):
    _refuse_if_redacted(store, document_id)
    return companion_mod.reading_progress(store, document_id,
                                          actor_id=_actor_id(actor))


def _suggestion_permission(store, actor, suggestion_id) -> str:
    """A suggestion is decided on the document it came from."""
    row = store.one("SELECT document_id FROM suggestions WHERE suggestion_id = ?",
                    (suggestion_id,))
    if row is None:
        raise NotFound(f"No suggestion {suggestion_id!r}.")
    if not auth.can(store, actor, row["document_id"], "edit"):
        raise PermissionDenied("Not permitted to edit that document.")
    return row["document_id"]


@route("POST", r"/suggestions/(?P<suggestion_id>sug_[^/]+)/accept")
def post_accept_suggestion(store, suggestion_id, actor, body, **_):
    """Record it. Properties given here correct it on the way in."""
    _suggestion_permission(store, actor, suggestion_id)
    return companion_mod.accept_suggestion(
        store, suggestion_id, _actor_id(actor),
        properties=body.get("properties") or None, note=body.get("note"))


@route("POST", r"/suggestions/(?P<suggestion_id>sug_[^/]+)/dismiss")
def post_dismiss_suggestion(store, suggestion_id, actor, body, **_):
    _suggestion_permission(store, actor, suggestion_id)
    return companion_mod.dismiss_suggestion(
        store, suggestion_id, _actor_id(actor), note=body.get("note"))


@route("GET", "/suggestions/quality")
def get_suggestion_quality(store, actor, body, **_):
    """How often the companion was right. Separate from extraction quality.

    That measures extraction against review; this measures offers against a
    person's attention. Mixing them would answer neither.
    """
    document_id = body.get("document_id")
    if document_id:
        if not auth.can(store, actor, document_id, "view"):
            raise PermissionDenied(f"Not permitted to view {document_id}.")
    elif not actor.get("is_admin"):
        raise PermissionDenied(
            "Corpus-wide suggestion quality spans documents you may not be "
            "able to read. Pass `document_id` for one you can.")
    return companion_mod.suggestion_quality(store, document_id)


# ---------------------------------------------------------------------------
# The corpus as a network
# ---------------------------------------------------------------------------
#
# All of these project instance-level rows up to entity pages, so what they can
# see is bounded by how much of the wiki has been built. Every one of them
# carries `coverage` for that reason.

@route("GET", "/graph/topology")
def get_topology(store, actor, body, **_):
    """The whole structural picture. Administrator only.

    Spans every document in the store, including ones this actor cannot read --
    the same reason `/quality` is administrator-only. A neighbourhood around one
    page is the scoped view and needs no such thing.

    Every list comes back capped, with its total beside it; `?list_cap=0` lifts
    the caps, which is what a script wants and a page does not.

    Betweenness is sampled unless `?exact=1`. It is the only computation here
    that does not finish in about a second on a corpus-sized graph -- measured
    at 51 seconds on 3,000 pages against 1.3 for everything else combined --
    and `centrality_method` says which ran.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "The corpus topology spans documents you may not be able to read, "
            "so it is an administrator view. GET /graph/entities/<id> is scoped "
            "to one page and its neighbours.")
    cap = _int(body, "list_cap", graph_mod.LIST_CAP)
    return graph_mod.topology(
        store, seed=_int(body, "seed", graph_mod.DEFAULT_SEED),
        reviewed_only=body.get("reviewed_only") in ("1", "true", "True", True),
        list_cap=cap or None,
        exact_betweenness=body.get("exact") in ("1", "true", "True", True))


# ---------------------------------------------------------------------------
# Registers
# ---------------------------------------------------------------------------

@route("GET", "/registers")
def list_registers(store, actor, body, **_):
    """Every register and whether anybody has vouched for it."""
    return {"registers": registers_mod.list_registers(store),
            "reading": ("A `staged` register is readable and is not evidence. "
                        "Only an `active` one bears on a merge.")}


# Declared before `/registers/<register_id>`, which would otherwise
# match "columns" as a register id and 404. First match wins.
@route("GET", "/registers/columns")
def get_register_columns(store, actor, body, **_):
    """Which register keys are queryable, and how many rows carry each."""
    return {"exposed": registers_mod.exposed_columns(store),
            "n_rows": store.scalar("SELECT COUNT(*) FROM register_rows") or 0,
            "reading": ("Everything except name, naive_key and identifier "
                        "lives in values_json, where no query reaches it. An "
                        "exposed column is computed from that JSON on read -- "
                        "nothing is copied, and hiding one loses nothing.")}


@route("POST", "/registers/columns/expose")
def post_expose_column(store, actor, body, **_):
    """Lift one key out of values_json into an indexed column.

    Administrator-only for the same reason promoting a register is: this
    changes the shape of the table every later answer is read from.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Exposing a column alters `register_rows` for every register in "
            "the store, so it is an administrator decision.")
    return registers_mod.expose_column(
        store, body.get("key") or "", actor_id=_actor_id(actor),
        note=body.get("note"), as_column=body.get("as_column") or None)


@route("POST", "/registers/columns/hide")
def post_hide_column(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Exposing a column alters `register_rows` for every register in "
            "the store, so it is an administrator decision.")
    return registers_mod.hide_column(
        store, body.get("column") or "", actor_id=_actor_id(actor),
        note=body.get("note"))


@route("GET", "/registers/identifiers")
def get_identifier_candidates(store, actor, body, **_):
    """Pages an active register could give an identifier to, if somebody agreed.

    Administrator-only: it reads every page in the corpus, and reference data
    everybody's answers rest on is an administrator's to settle.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Linking pages to reference data settles what every later "
            "comparison rests on, so it is an administrator view.")
    return registers_mod.identifier_candidates(
        store, type_id=body.get("type_id"), limit=_int(body, "limit", 50))


@route("POST", r"/entities/(?P<entity_id>[^/]+)/register-link")
def post_register_link(store, entity_id, actor, body, **_):
    """Record that a register row is, or is not, about this page."""
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Reference data everybody's answers rest on is an administrator's "
            "to settle.")
    register_id = body.get("register_id")
    row_no = body.get("row_no")
    if not register_id or row_no in (None, ""):
        raise ApiError(400, "Give a `register_id` and a `row_no`.")
    return registers_mod.link_row(
        store, entity_id, register_id, int(row_no),
        body.get("status", "confirmed"), actor_id=_actor_id(actor),
        note=body.get("note"), basis=body.get("basis", "naive_key"))


@route("POST", "/registers")
def post_register(store, actor, body, **_):
    """Bring in a register from CSV text. It arrives staged: readable, not evidence."""
    if not actor.get("is_admin"):
        raise PermissionDenied("Reference data everybody's answers rest on is an "
                               "administrator's to bring in.")
    text = body.get("csv") or ""
    if not text.strip():
        raise ApiError(400, "Choose a CSV file with a header row.")
    register_id = registers_mod.create_register(
        store, body.get("name") or "Register", description=body.get("description") or None,
        origin=body.get("origin") or None, actor_id=_actor_id(actor))
    loaded = registers_mod.load_csv(
        store, register_id, text, name_column=body.get("name_column") or None,
        identifier_column=body.get("identifier_column") or None,
        type_id=body.get("type_id") or None, actor_id=_actor_id(actor))
    return {**loaded, "register_id": register_id}


@route("GET", r"/registers/(?P<register_id>[^/]+)")
def get_register(store, register_id, actor, body, **_):
    return {"register": registers_mod.get_register(store, register_id),
            "rows": registers_mod.rows(store, register_id,
                                       status=body.get("status"),
                                       limit=_int(body, "limit", 100),
                                       column=body.get("column") or None,
                                       value=body.get("value")),
            "exposed": registers_mod.exposed_columns(store)}


@route("POST", r"/registers/(?P<register_id>[^/]+)/rows/(?P<row_no>\d+)/reject")
def reject_register_row(store, register_id, row_no, actor, body, **_):
    """Mark one row as not to be used. It stays readable."""
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Reference data everybody's answers rest on is an administrator's "
            "to vouch for.")
    return registers_mod.review_row(
        store, register_id, int(row_no), "rejected", note=body.get("note"),
        actor_id=_actor_id(actor))


@route("POST", r"/registers/(?P<register_id>[^/]+)/promote")
def promote_register(store, register_id, actor, body, **_):
    """Vouch for a register, and let it count as evidence.

    Administrator-only, and not because the rows are sensitive. A register is
    reference data every later answer rests on, so the person who says it is
    good is taking responsibility for what it decides.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Reference data everybody's answers rest on is an administrator's "
            "to vouch for.")
    return registers_mod.promote(store, register_id,
                                 actor_id=_actor_id(actor),
                                 note=body.get("note"))


@route("POST", r"/registers/(?P<register_id>[^/]+)/withdraw")
def withdraw_register(store, register_id, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Reference data everybody's answers rest on is an administrator's "
            "to vouch for.")
    return registers_mod.withdraw(store, register_id,
                                  actor_id=_actor_id(actor),
                                  note=body.get("note"))


# ---------------------------------------------------------------------------
# The ontology itself
# ---------------------------------------------------------------------------

@route("GET", "/ontology/candidates")
def get_ontology_candidates(store, actor, body, **_):
    """What a survey proposed, most-supported first.

    Capped, with `n_total` beside it. A queue is not a listing: you decide the
    top item, it leaves the queue, and the next appears -- so the front of it
    plus a count of what is behind is what a reviewer needs, and every
    candidate carries its excerpts, so an uncapped one is a screen nobody can
    read. `?limit=0` for all of them.
    """
    if not actor.get("is_admin"):
        # Every candidate carries quotations from the documents it was proposed
        # from, and every decision about the queue is already administrator-only.
        raise PermissionDenied(
            "The ontology queue quotes documents you may not be able to read, "
            "so it is an administrator view.")
    status = body.get("status", "proposed")
    kind = body.get("kind") or None
    limit = _int(body, "limit", ontology.QUEUE_LIMIT)
    return {"candidates": ontology.candidates(store, status=status, kind=kind,
                                              limit=limit or None),
            "n_total": ontology.n_candidates(store, status=status, kind=kind),
            "limit": limit or None,
            "reading": ("`n_documents` of `n_sampled` is how many documents show "
                        "this, counted rather than claimed. It is not a "
                        "confidence: the model is never asked how sure it is.")}


@route("POST", "/ontology/survey")
def post_ontology_survey(store, actor, body, **_):
    """Read a sample of the corpus and propose what it seems to be about.

    Administrator-only, and for a different reason from the other admin routes.
    A survey reads across every document in the sample, including ones this
    actor may not be allowed to read -- but the decisive reason is what it is
    *for*: the queue it fills is the input to a decision that shapes every row
    the store will ever hold.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "A survey reads across the whole corpus and proposes the shape of "
            "everything that will be stored in it, so it is an administrator "
            "decision.")
    tier = llm_mod.default_tier(body.get("tier"))
    return ontology.survey(
        store, engine=(_resolve_ai_engine(store, body.get("engine"), tier)
                       or ontology.DEFAULT_ENGINE),
        sample=_int(body, "sample", ontology.DEFAULT_SAMPLE),
        actor_id=_actor_id(actor), tier=tier,
        opt_in=bool(body.get("cloud_opt_in")),
        min_support=_int(body, "min_support", ontology.DEFAULT_MIN_SUPPORT),
        document_ids=body.get("document_ids") or None,
        primary_type=body.get("primary_type") or ontology.DEFAULT_PRIMARY_TYPE,
        chars_per_document=_int(body, "chars_per_document",
                                ontology.DEFAULT_CHARS_PER_DOCUMENT))


@route("POST", r"/ontology/candidates/(?P<candidate_id>[^/]+)/review")
def post_ontology_review(store, candidate_id, actor, body, **_):
    """Accept, rename or reject one proposal.

    `accepted_as` renames it. That is the ordinary accepting move, not an edge
    case: a survey notices that something recurs and has no way to know what it
    is called.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Accepting an object type decides the shape of every row that will "
            "ever be filed under it, so it is an administrator decision.")
    decided = ontology.review_candidate(
        store, candidate_id, body.get("decision", "rejected"),
        _actor_id(actor), accepted_as=body.get("accepted_as"),
        note=body.get("note"))
    return {**decided, "applied": ontology.sync_accepted(store, _actor_id(actor))}


@route("POST", r"/ontology/candidates/(?P<candidate_id>[^/]+)/reopen")
def post_ontology_reopen(store, candidate_id, actor, body, **_):
    """Put a decided candidate back in the queue.

    Some consequences of a decision only show up after the extraction has run,
    and a warning about one is only worth having if it can be acted on.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Reopening an ontology decision is an administrator decision.")
    reopened = ontology.reopen_candidate(store, candidate_id, _actor_id(actor),
                                         note=body.get("note"))
    return {**reopened, "applied": ontology.sync_accepted(store, _actor_id(actor))}


@route("GET", "/ontology/export")
def get_ontology_export(store, actor, body, **_):
    """The active ontology as OWL in Turtle, optionally with reviewed facts.

    Facts are filtered to what this actor may read, as every other view of them
    is, so an export cannot be the way round a document's visibility.
    """
    bundle = bundle_mod.active(store)
    if bundle is None:
        raise NotFound("No ontology is registered in this store.")
    facts = body.get("facts") in ("1", "true", "True", True)
    content = rdf_mod.export_turtle(
        bundle, base=body.get("base") or None, store=store, facts=facts,
        viewer=_reader(store, actor) if facts else None)
    return {"format": "turtle", "media_type": "text/turtle",
            "filename": f"{bundle['bundleId']}.ttl", "content": content}


@route("POST", "/ontology/import")
def post_ontology_import(store, actor, body, **_):
    """Map an OWL/RDFS file to a draft bundle, and return it.

    Like drafting, it registers nothing: it is a reading of a file, and the
    answer carries `warnings` for whatever a bundle cannot hold. Needs rdflib.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied("Importing an ontology is an administrator decision.")
    if not body.get("content"):
        raise ApiError(400, "Give the file's text as `content`.")
    return rdf_mod.import_ontology(
        body["content"], fmt=body.get("format") or None,
        bundle_id=body.get("bundle_id") or "imported-core",
        bundle_version=body.get("bundle_version") or "0.1.0",
        name=body.get("name"), primary_type=body.get("primary_type") or None,
        named=body.get("named") or None,
        document_types=body.get("document_types") or None)


@route("POST", r"/documents/(?P<document_id>[^/]+)/ontology/add", permission="view")
def post_ontology_add(store, document_id, actor, body, **_):
    """Add a type, property or link to the ontology from words marked in a document."""
    if not actor.get("is_admin"):
        raise PermissionDenied("Changing the ontology is an administrator decision.")
    _refuse_if_redacted(store, document_id)
    added = ontology.add_by_hand(
        store, document_id, body.get("excerpt") or "", body.get("kind") or "object_type",
        body.get("name") or "", _actor_id(actor),
        type_id=body.get("type_id") or None, to_type_id=body.get("to_type_id") or None,
        data_type=body.get("data_type") or None,
        description=body.get("description") or None,
        accept=body.get("accept", True) not in (False, "0", "false", "off"))
    if added["accepted"]:
        added["applied"] = ontology.sync_accepted(store, _actor_id(actor))
    return added


@route("POST", "/ontology/add")
def post_ontology_add_plain(store, actor, body, **_):
    """Add a type, field or link by name, with no document quoted."""
    if not actor.get("is_admin"):
        raise PermissionDenied("Changing the ontology is an administrator decision.")
    added = ontology.add_by_hand(
        store, None, "", body.get("kind") or "object_type", body.get("name") or "",
        _actor_id(actor), type_id=body.get("type_id") or None,
        to_type_id=body.get("to_type_id") or None, data_type=body.get("data_type") or None,
        description=body.get("description") or None,
        cardinality=body.get("cardinality") or None)
    added["applied"] = ontology.sync_accepted(store, _actor_id(actor))
    return added


@route("POST", r"/documents/(?P<document_id>[^/]+)/entities/add", permission="view")
def post_entity_add(store, document_id, actor, body, **_):
    """Record a thing marked in a document and give it a page (confirmed: a person said so)."""
    if not actor.get("is_admin") and not auth.can(store, actor, document_id, "edit"):
        raise PermissionDenied("Adding to this document's facts needs edit access.")
    _refuse_if_redacted(store, document_id)
    return entities_mod.add_by_hand(
        store, document_id, body.get("excerpt") or "", body.get("type_id") or "",
        body.get("name") or "", _actor_id(actor), entity_id=body.get("entity_id") or None)


@route("GET", "/ontology/types")
def get_ontology_types(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("The ontology is an administrator view.")
    active = bundle_mod.active(store)
    return {"types": ontology.type_names(store),
            # The kinds of thing that can have a page: what "add a Person" offers.
            "named": bundle_mod.implementing_types(active, "Named") if active else [],
            # What an item can be recorded as: types with a table. The starter
            # placeholder is not an ontology anyone chose.
            "items": [] if not active or active.get("bundleId") == "starter" else
                     [o["id"] for o in bundle_mod.managed_object_types(active)]}


@route("POST", "/ontology/draft")
def post_ontology_draft(store, actor, body, **_):
    """Assemble a bundle from what was accepted, and return it.

    Returns the bundle; it does not register it. Registering an ontology is a
    deliberate act with a deployment behind it, and a drafting route that also
    installed it would be the one place in this API where an ontology arrived
    in a store without anybody choosing it.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Drafting a bundle is an administrator decision.")
    result = ontology.draft_bundle(
        store, body.get("bundle_id") or "drafted-core",
        bundle_version=body.get("bundle_version") or "0.1.0",
        name=body.get("name"), description=body.get("description"),
        primary_type=body.get("primary_type") or None,
        document_types=body.get("document_types") or None,
        document_scoped=body.get("document_scoped") or None,
        sectors=body.get("sectors") or None,
        jurisdictions=body.get("jurisdictions") or None)
    if body.get("register"):
        # A separate, explicit act: asked for by name and confirmed, never a
        # side effect of drafting.
        if body.get("confirm") not in (True, "1", "true", "on"):
            raise ApiError(400, "Installing an ontology needs `confirm`.")
        if result["problems"]:
            raise ApiError(400, "This draft has problems, so it is not being "
                                "installed: " + "; ".join(result["problems"]))
        bundle_mod.register(store, result["bundle"], actor_id=_actor_id(actor),
                            activate=True)
        bundle_mod.apply_schema(store, result["bundle"])
        result = {**result, "registered": True}
    return result


@route("GET", "/graph/map")
def get_graph_map(store, actor, body, **_):
    """Nodes and edges together, for drawing.

    The other graph routes answer questions in prose or in rows. This one is
    the shape a picture needs, and it is the same data: no separate projection,
    so a map cannot show a relation the text views would not.

    Centred on a page it is the scoped view and needs no special permission.
    Uncentred it spans every document in the store, including ones this actor
    cannot read, and is administrator-only for exactly the reason
    `/graph/topology` is.
    """
    entity_id = body.get("entity_id") or None
    reviewed_only = body.get("reviewed_only") in ("1", "true", "True", True)
    if not entity_id and not actor.get("is_admin"):
        raise PermissionDenied(
            "A map of the whole corpus spans documents you may not be able to "
            "read, so it is an administrator view. Pass entity_id to draw one "
            "page and its neighbours instead.")

    built = graph_mod.build(store, reviewed_only=reviewed_only,
                            viewer=_reader(store, actor))
    nodes, edges = built["nodes"], built["edges"]
    if entity_id and entity_id not in nodes:
        raise NotFound(f"No entity {entity_id!r} in the graph.")

    if entity_id:
        depth = max(1, min(_int(body, "depth", 2), 4))
        keep, frontier = {entity_id}, {entity_id}
        for _hop in range(depth):
            nxt = set()
            for node in frontier:
                nxt |= set(built["adjacency"].get(node, ()))
            frontier = nxt - keep
            keep |= nxt
        nodes = {k: v for k, v in nodes.items() if k in keep}
        edges = [e for e in edges
                 if e["from_entity_id"] in keep and e["to_entity_id"] in keep]

    return {
        "centre": entity_id,
        "nodes": list(nodes.values()),
        "edges": edges,
        "coverage": graph_mod.coverage(store),
        "caveat": ("The graph is a projection of the wiki, so its completeness "
                   "is the wiki's. Read `coverage` before reading the shape."),
    }


@route("GET", "/graph/find")
def get_graph_find(store, actor, body, **_):
    """Pages by name, ranked, for the box that picks a page.

    Open to any reader and filtered to what they may see, so it cannot list
    pages the map would refuse them.
    """
    # `rank=authority` puts the best-evidenced page first within each match
    # band, and says why on every hit. Plain `find` orders by the match alone.
    finder = (authority_mod.ranked_pages if body.get("rank") == "authority"
              else find_mod.find_pages)
    return finder(
        store, body.get("q") or "", viewer=_reader(store, actor),
        limit=max(1, min(_int(body, "limit", 10), 50)),
        type_id=body.get("type_id") or None)


@route("GET", "/graph/edges")
def get_graph_edges(store, actor, body, **_):
    """Canonical relations between pages, each with every source behind it."""
    return {"edges": graph_mod.canonical_edges(
        store, link_type_id=body.get("link_type_id"),
        reviewed_only=body.get("reviewed_only") in ("1", "true", "True", True),
        viewer=_reader(store, actor)),
        "coverage": graph_mod.coverage(store)}


@route("GET", r"/graph/entities/(?P<entity_id>ent_[^/]+)")
def get_neighbourhood(store, entity_id, actor, body, **_):
    """One page and what surrounds it. The view an agent or reviewer wants."""
    return graph_mod.neighbourhood(store, entity_id,
                                   depth=_int(body, "depth", 1),
                                   viewer=_reader(store, actor))


@route("GET", "/graph/paths")
def get_paths(store, actor, body, **_):
    """How two pages are connected, with the evidence for every hop.

    Each chain names its weakest link: one running through an unconfirmed
    machine guess is not the same finding as one a person has checked end to
    end, and reporting them alike invites the conclusion the store exists to
    prevent.
    """
    if not body.get("from") or not body.get("to"):
        raise ApiError(400, "Give `from` and `to` entity ids.")
    return graph_mod.paths_between(
        store, body["from"], body["to"],
        max_paths=_int(body, "max_paths", 5),
        max_length=_int(body, "max_length", 6), viewer=_reader(store, actor))


@route("GET", "/graph/centrality")
def get_centrality(store, actor, body, **_):
    """Degree, and betweenness where networkx is installed."""
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Centrality is computed over the whole corpus, including documents "
            "you may not be able to read, so it is an administrator view.")
    sample = body.get("sample")
    return graph_mod.centrality(
        graph_mod.build(store), k=int(sample) if sample else None)


@route("GET", "/questions")
def get_questions(store, actor, body, **_):
    """Questions the shape of the corpus raises. Administrator only.

    Spans every document, like the topology it reads. Nothing here is a
    finding: each question names a chain, cites the documents behind each hop,
    and says how much of it anybody has confirmed.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "These questions are drawn from the whole corpus, including "
            "documents you may not be able to read, so it is an administrator "
            "view.")
    return questions_mod.raised(
        store, open_only=body.get("open_only") in ("1", "true", "True", True))


@route("POST", "/questions/review")
def post_review_question(store, actor, body, **_):
    """Record what somebody decided about a question, and why.

    The verb that makes this a feature rather than a display. `standing` is how
    a person says *this one is real and stays on the list*; `rationale` is
    required for every state, because the reason is the part worth anything to
    the next reviewer.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "These questions are drawn from the whole corpus, so ruling on one "
            "is an administrator action.")
    if not body.get("fingerprint") or not body.get("status"):
        raise ApiError(400, "Give `fingerprint` and `status`.")
    if not body.get("rationale"):
        raise ApiError(400, "Give `rationale` -- a judgement with no reason "
                            "means the next reviewer establishes it again.")
    return questions_mod.review_question(
        store, body["fingerprint"], body["status"], body["rationale"],
        actor_id=_actor_id(actor), kind=body.get("kind"),
        summary=body.get("summary"), subjects=body.get("subjects"),
        chain_digest=body.get("chain_digest"))


@route("GET", "/questions/reviews")
def get_question_reviews(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Administrator view.")
    return {"reviews": questions_mod.reviews(store, status=body.get("status"))}


@route("GET", "/corroboration")
def get_corroboration(store, actor, body, **_):
    """Where the corpus agrees with itself, and where it is quoting itself."""
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Corpus-wide corroboration spans documents you may not be able to "
            "read, so it is an administrator view. An entity page carries its "
            "own.")
    return corroboration_mod.summary(
        store, min_documents=_int(body, "min_documents", 2))


@route("GET", r"/entities/(?P<entity_id>ent_[^/]+)/corroboration")
def get_entity_corroboration(store, entity_id, actor, **_):
    _see_entity(store, actor, entity_id)
    return corroboration_mod.for_entity(store, entity_id,
                                        viewer=_reader(store, actor))


# ---------------------------------------------------------------------------
# Quality and administration
# ---------------------------------------------------------------------------

@route("GET", "/quality")
def get_quality(store, actor, body, **_):
    """Corpus-wide extraction quality. Administrator only.

    Not because the numbers are sensitive, but because they aggregate over every
    document in the store, including ones this actor has no permission to read.
    A per-document report needs only `view` on that document, and is the route
    a reviewer wants anyway.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "The corpus-wide quality report aggregates documents you may not "
            "be able to read, so it is an administrator view. "
            "GET /documents/<id>/quality is scoped to one document.")
    return quality.quality_report(store,
                                  min_reviewed=_int(body, "min_reviewed", 5))


@route("POST", "/export")
def post_export(store, actor, body, **_):
    """Write the markdown bundle to a directory on the server.

    Administrator only, and for a sharper reason than `/quality`: this writes
    every page in the store to a path the caller names. Scoping it per document
    would not help -- a bundle is a corpus-wide artefact by definition.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "An export writes every page in the store to disk, so it is an "
            "administrator action.")
    if not body.get("out"):
        raise ApiError(400, "Give `out` -- the directory to write into.")
    return export_md.export(
        store, body["out"], type_id=body.get("type_id"),
        confirmed_only=body.get("confirmed_only") in ("1", "true", "True", True))


@route("GET", "/as-of")
def get_as_of(store, actor, body, **_):
    """Both pasts for one date, and the sentence that keeps them apart.

    `?axis=believed` for transaction time alone, `?axis=in_force` for valid
    time alone; omit it for both, which is what somebody asking "what about
    June" usually wants and rarely knows to ask for.
    """
    document_id = body.get("document_id")
    if document_id:
        if not auth.can(store, actor, document_id, "view"):
            raise PermissionDenied(f"Not permitted to view {document_id}.")
    elif not actor.get("is_admin"):
        raise PermissionDenied(
            "A corpus-wide view of the past spans documents you may not be "
            "able to read. Pass `document_id` for one you can.")
    when = body.get("date") or body.get("as_of")
    if not when:
        raise ApiError(400, "Give a `date` to ask about, as YYYY-MM-DD.")
    axis = body.get("axis")
    if axis == "believed":
        return asof_mod.believed_at(store, when, document_id=document_id)
    if axis == "in_force":
        return asof_mod.in_force_on(store, when, document_id=document_id)
    if axis:
        raise ApiError(400, "`axis` is `believed` (what this store held then) "
                            "or `in_force` (what the documents say was running "
                            "then). Omit it for both.")
    return asof_mod.compare(store, when, document_id=document_id)


@route("GET", r"/instances/(?P<instance_id>[^/]+)/values")
def get_value_history(store, instance_id, actor, body, **_):
    """What one extracted value has said, and from when."""
    # `view`, not `edit`: reading what a value used to say is reading.
    location = review.locate_instance(store, instance_id)
    auth.require(store, actor, location["document_id"], "view")
    return asof_mod.value_history(store, instance_id,
                                  property_id=body.get("property_id"))


@route("GET", "/calendar")
def get_calendar(store, actor, body, **_):
    """What falls due, and how much of the corpus can speak to that.

    Scoped like the other corpus-wide views: administrator-only across the
    whole store, or pass `document_id` for one you can read.

    `as_of` is a plain ISO date and defaults to today, so a report can be
    reproduced -- "seventeen things were due last quarter" is a claim about a
    date, and reading it off the clock makes the same request answer
    differently every morning with nothing recording why.
    """
    document_id = body.get("document_id")
    if document_id:
        if not auth.can(store, actor, document_id, "view"):
            raise PermissionDenied(f"Not permitted to view {document_id}.")
    elif not actor.get("is_admin"):
        raise PermissionDenied(
            "A corpus-wide calendar spans documents you may not be able to "
            "read. Pass `document_id` for one you can.")
    return obligations_mod.upcoming(
        store, within_days=_int(body, "within_days",
                                obligations_mod.DEFAULT_WINDOW),
        as_of=body.get("as_of") or None, document_id=document_id,
        limit=_int(body, "limit", 200))


@route("GET", "/review/triage")
def get_triage(store, actor, body, **_):
    """Which unreviewed extractions to look at first, and what it would settle.

    Corpus-wide it spans documents the caller may not be able to read, so it is
    administrator-only for the reason `/lint` is; pass `document_id` for one
    you can see.
    """
    document_id = body.get("document_id")
    if document_id:
        if not auth.can(store, actor, document_id, "view"):
            raise PermissionDenied(f"Not permitted to view {document_id}.")
    elif not actor.get("is_admin"):
        raise PermissionDenied(
            "A corpus-wide review queue spans documents you may not be able to "
            "read. Pass `document_id` for one you can.")
    return review.triage(store, limit=_int(body, "limit", 50),
                         min_reviewed=_int(body, "min_reviewed", 5),
                         document_id=document_id)


@route("GET", "/review/queue")
def get_review_queue(store, actor, body, **_):
    """The ranked queue with the evidence attached, for reviewing one at a time.

    Scoped like `/review/triage`, with one difference that matters: the cards
    are filtered to documents the caller may **edit**, so a reviewer who is not
    an administrator gets a working corpus-wide queue of their own documents
    rather than a refusal. Administrators see everything, as they do everywhere.
    """
    document_id = body.get("document_id")
    if document_id and not auth.can(store, actor, document_id, "edit"):
        raise PermissionDenied(f"Not permitted to correct {document_id}.")
    return review.review_queue(
        store, actor=actor, document_id=document_id,
        limit=_int(body, "limit", review.QUEUE_BATCH),
        min_reviewed=_int(body, "min_reviewed", 5))


def _docs_for(store, actor, action: str) -> set[str] | None:
    """The documents this actor may `action`; None means all of them (admin)."""
    if actor.get("is_admin"):
        return None
    return {r["document_id"] for r in
            review.visible_documents(store, actor, limit=100000, action=action)}


@route("GET", "/items")
def get_items(store, actor, body, **_):
    """What has been recorded, one row per name, filtered and paged."""
    return items_mod.list_items(
        store, type_id=body.get("type_id") or None,
        status=body.get("status") or "active", q=(body.get("q") or "").strip() or None,
        document_id=body.get("document_id") or None,
        allowed=_docs_for(store, actor, "view"),
        page=_int(body, "page", 1), limit=_int(body, "limit", items_mod.PAGE))


@route("GET", "/items/mentions")
def get_item_mentions(store, actor, body, **_):
    return {"mentions": items_mod.mentions(
        store, body.get("type_id") or "", body.get("key") or "",
        allowed=_docs_for(store, actor, "view"))}


@route("POST", "/items/rename")
def post_item_rename(store, actor, body, **_):
    return items_mod.rename(store, body.get("type_id") or "", body.get("key") or "",
                            body.get("name") or "", _actor_id(actor),
                            allowed=_docs_for(store, actor, "edit"), note=body.get("note"))


@route("GET", "/items/links")
def get_item_links(store, actor, body, **_):
    return {"links": items_mod.links_for(store, body.get("type_id") or "")}


@route("POST", "/items/link")
def post_item_link(store, actor, body, **_):
    return items_mod.link_by_hand(
        store, body.get("type_id") or "", body.get("key") or "", body.get("link_id") or "",
        body.get("other_type") or "", body.get("other_key") or "",
        body.get("outgoing") in (True, "1", "true", 1), _actor_id(actor),
        allowed=_docs_for(store, actor, "edit"))


@route("POST", "/items/remove")
def post_item_remove(store, actor, body, **_):
    return items_mod.remove(store, body.get("type_id") or "", body.get("key") or "",
                            _actor_id(actor), allowed=_docs_for(store, actor, "edit"),
                            note=body.get("note"))


@route("GET", "/lint")
def get_lint(store, actor, body, **_):
    """The adversarial pass. Administrator only, same reason as `/quality`.

    Not a health check: it reports located problems and, when it finds none,
    says why that proves less than it looks like it proves.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "The lint spans documents you may not be able to read, so it is an "
            "administrator view.")
    checks = body.get("checks")
    if isinstance(checks, str):
        checks = [c.strip() for c in checks.split(",") if c.strip()]
    return lint_mod.lint(
        store, deep=body.get("deep", "1") not in ("0", "false", "False", False),
        document_id=body.get("document_id"), checks=checks or None)


@route("GET", "/storage/audit")
def get_storage_audit(store, actor, body, **_):
    """Is every original still there, and is it still itself.

    Administrator-only for the reason `/lint` is: it spans documents the caller
    may not be able to read.

    Corpus-wide, this is one `stat` per document and returns immediately.
    `?verify=1` re-reads and hashes, which is bounded here to a single
    `document_id` on purpose -- it costs the size of the corpus in disk reads,
    and this route runs on the connection Datasette serves pages from. A pass
    over the whole corpus is `orpheus verify`, at a terminal, where taking four
    minutes is a thing an operator watches rather than a request that times
    out.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "A storage audit spans documents you may not be able to read, so "
            "it is an administrator view.")
    document_id = body.get("document_id")
    verify = str(body.get("verify", "")).lower() in ("1", "true", "yes")
    if verify and not document_id:
        raise ApiError(400,
                       "Hashing the whole corpus would hold the connection "
                       "this server answers pages on. Pass `document_id` to "
                       "verify one, or run `orpheus verify` for all of them.")
    return ingest_mod.audit_storage(store, verify=verify,
                                    document_id=document_id,
                                    limit=_int(body, "limit", 0) or None)


@route("GET", r"/refs/(?P<ref>[^/]+)")
def get_ref(store, ref, actor, **_):
    """What one reference points at, as the caller, right now.

    Built for the drafting space, where prose lives outside the store and a
    citation has to be resolved against the *reader* rather than the author --
    see `orpheus/refs.py` for why that is the whole design.

    Always 200, even for a reference that resolves to nothing. The status is in
    the payload because a page of prose resolves many of these at once and one
    dead citation must not read as a failed request; and because `denied` and
    `not_found` have to come back through the same door, in the same shape, or
    the difference between them is readable from the outside.
    """
    return refs_mod.resolve(store, ref, actor)


@route("POST", "/refs")
def post_refs(store, actor, body, **_):
    """A page of prose at once. Same answers, one round trip."""
    asked = body.get("refs") or []
    if not isinstance(asked, list):
        raise ApiError(400, "`refs` must be a list of reference ids.")
    if len(asked) > REF_BATCH:
        raise ApiError(400, f"At most {REF_BATCH} references at a time; "
                            f"{len(asked)} were asked for.")
    return {"refs": refs_mod.resolve_many(store, asked, actor)}


@route("GET", "/refs")
def get_ref_search(store, actor, body, **_):
    """Things the caller could cite, for the picker that offers them."""
    return {"hits": refs_mod.search(store, body.get("q") or "", actor,
                                    limit=_int(body, "limit", 10))}


@route("GET", "/search")
def get_search(store, actor, body, **_):
    """Wiki pages, filenames and document text matching `q`, as this actor."""
    query = " ".join((body.get("q") or "").split())
    out = {"q": query, "pages": [], "documents": [], "text": []}
    if not query:
        return out
    return _search_everywhere(store, actor, query, out)


@route("POST", "/search/miss")
def post_search_miss(store, actor, body, **_):
    """Note that a search found nothing.

    A separate write because a search is a read, and Datasette serves reads on a
    connection that cannot write. The search is run again for this actor and
    only an empty result is recorded, so the log cannot be filled with queries
    that did find something, or with ones this actor could not have run.
    """
    query = " ".join((body.get("q") or "").split())
    if not query:
        return {"recorded": False}
    found = _search_everywhere(store, actor, query,
                               {"q": query, "pages": [], "documents": [], "text": []})
    if found["pages"] or found["documents"] or found["text"]:
        return {"recorded": False}
    return {"recorded": insights_mod.record_miss(store, query)}


@route("GET", "/insights")
def get_insights(store, actor, **_):
    """How healthy the wiki is, as this actor may see it.

    What people searched for and did not find is included for administrators
    only: it is what people typed.
    """
    visible = {d["document_id"] for d in
               auth.visible_documents(store, actor, limit=1_000_000)}
    out = insights_mod.health(store, _reader(store, actor), visible,
                              include_misses=bool(actor.get("is_admin")))
    # Open gaps this actor may act on, so the number matches the page it links to.
    mine = [g for g in gaps_mod.list_gaps(store, "open")
            if auth.can_work_gap(store, actor, g)]
    out["open_feedback"] = sum(
        1 for f in feedback_mod.list_feedback(store, "open")
        if auth.can_work_feedback(store, actor, f["entity_id"]))
    out["open_gaps"] = len(mine)
    per: dict = {}
    for g in mine:
        per[g["domain_id"]] = per.get(g["domain_id"], 0) + 1
    for row in out["domains"]:
        row["n_gaps"] = per.get(row["domain_id"], 0)
    out["unrouted_gaps"] = per.get(None, 0)
    return out


def _gap_for(store, actor, gap_id: str) -> dict:
    """A gap this actor may act on, or the refusal.

    A gap they may not act on is reported as not found rather than forbidden:
    its text is what somebody typed, and "forbidden" would confirm it exists.
    """
    gap = gaps_mod.get_gap(store, gap_id)
    if not auth.can_work_gap(store, actor, gap):
        raise NotFound(f"No gap {gap_id!r}.")
    return gap


@route("GET", "/gaps")
def get_gaps(store, actor, body, **_):
    """Questions the wiki could not answer, in the domains this actor curates
    (all of them, for an administrator). Open ones say what a search would find
    now, so a curator can see that a gap has been closed by somebody's work."""
    status = body.get("status") or "open"
    viewer = _reader(store, actor)
    rows = [g for g in gaps_mod.list_gaps(store, status)
            if auth.can_work_gap(store, actor, g)]
    for gap in rows:
        gap["now_finds"] = ([
            {"entity_id": h["entity_id"], "canonical_name": h["canonical_name"]}
            for h in find_mod.find_pages(store, gap["query"], viewer=viewer,
                                         limit=3)["hits"]]
            if gap["status"] == "open" else [])
    return {"gaps": rows, "status": status,
            "can_track": bool(actor.get("is_admin")),
            "domains": [{"domain_id": d["domain_id"], "name": d["name"]}
                        for d in domains_mod.list_domains(store)]}


@route("POST", "/gaps")
def post_gap(store, actor, body, **_):
    """Track a search that found nothing. Administrators, who are the ones who
    see that log."""
    if not actor.get("is_admin"):
        raise PermissionDenied("Tracking a gap is an administrator decision.")
    if not body.get("query_key"):
        raise ApiError(400, "Give `query_key`.")
    return gaps_mod.get_gap(store, gaps_mod.track(
        store, body["query_key"], _actor_id(actor)))


@route("POST", r"/gaps/(?P<gap_id>[^/]+)/route")
def post_gap_route(store, gap_id, actor, body, **_):
    _gap_for(store, actor, gap_id)
    return gaps_mod.route(store, gap_id, body.get("domain_id") or None,
                          _actor_id(actor))


@route("POST", r"/gaps/(?P<gap_id>[^/]+)/settle")
def post_gap_settle(store, gap_id, actor, body, **_):
    _gap_for(store, actor, gap_id)
    entity_id = body.get("entity_id") or None
    if entity_id and not _reader(store, actor).sees_entity(entity_id):
        # Not "no such page" in one case and "forbidden" in the other.
        raise NotFound(f"No page {entity_id!r}.")
    return gaps_mod.settle(store, gap_id, body.get("status") or "", _actor_id(actor),
                           note=body.get("note"), entity_id=entity_id)


@route("POST", r"/gaps/(?P<gap_id>[^/]+)/reopen")
def post_gap_reopen(store, gap_id, actor, body, **_):
    _gap_for(store, actor, gap_id)
    return gaps_mod.reopen(store, gap_id, _actor_id(actor), note=body.get("note"))


def _search_everywhere(store, actor, query, out):
    for hit in refs_mod.search(store, query, actor, limit=10):
        kind = "pages" if hit["href"].startswith("/-/orpheus/wiki/") else "documents"
        out[kind].append({k: hit[k] for k in ("label", "detail", "href")})

    visible = {d["document_id"]: d["filename"] for d in
               auth.visible_documents(store, actor, limit=1_000_000)}
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    for row in store.query(
            "SELECT p.document_id, p.page_no, p.text FROM document_pages p "
            "JOIN documents d ON d.document_id = p.document_id "
            "WHERE d.redacted_at IS NULL AND p.text LIKE ? ESCAPE '\\' "
            "ORDER BY d.date_added DESC, p.page_no", (f"%{escaped}%",)):
        if row["document_id"] not in visible:
            continue
        found = re.search(re.escape(query), row["text"], re.I)
        if not found:
            continue
        start, end = found.span()
        out["text"].append({
            "document_id": row["document_id"], "page_no": row["page_no"],
            "filename": visible[row["document_id"]],
            "before": row["text"][max(0, start - 90):start],
            "match": found.group(0), "after": row["text"][end:end + 130]})
        if len(out["text"]) >= 30:
            break
    return out


def _require_settings_admin(actor) -> None:
    # These decide whether document text may go to a cloud model.
    if not actor.get("is_admin"):
        raise PermissionDenied("Settings are for administrators.")


def _settings(store) -> dict:
    from . import engines
    return {
        "extraction_engine": store.setting("extraction_engine", "auto"),
        "ai_enabled": "on" if llm_mod.ai_enabled(store) else "off",
        "cloud_ai_policy": store.setting("cloud_ai_policy", "disabled"),
        "chat_tools": store.setting("chat_tools", "essential"),
        "engines": engines.available_engines(),
        "cloud_policies": list(CLOUD_POLICIES),
        "ai": ai_state(store),
    }


def _resolve_ai_engine(store, engine: str | None, tier: str) -> str | None:
    """`ai` means the model Settings has chosen; anything else passes through.

    A remote model goes through the `llm` library, under the cloud gate; a local
    one through the local backend. Refuses, with the reason, when AI is off or
    nothing is chosen, so a page never silently falls back to something else.
    """
    if engine != "ai":
        return engine
    if not llm_mod.ai_enabled(store):
        raise ApiError(400, "AI is off in Settings.")
    if not llm_mod.chosen_model()["model_id"]:
        raise ApiError(400, "No model is set for Orpheus. Choose one at /-/llm.")
    return "llm" if tier == "cloud" else "chat"


def _chat_ready(store) -> bool:
    """Whether the chat has a model it may use: chosen, AI on, and if it is
    off-premise, sending off-premise allowed."""
    if not llm_mod.ai_enabled(store):
        return False
    chat = llm_mod.chosen_model("agent")
    if not chat["model_id"]:
        return False
    return chat["tier"] == "local" or store.setting("cloud_ai_policy", "disabled") != "disabled"


def ai_state(store) -> dict:
    """What AI is set to do here, in one answer for the pages that ask.

    `model` is the model chosen where models are managed, `where` is `local`
    (runs on this machine), `cloud` (the provider receives page text) or None
    when nothing is chosen. `needs_consent` is true when using it would send text
    off the machine, which is when a person has to be told and has to agree.
    """
    chosen = llm_mod.chosen_model()
    policy = store.setting("cloud_ai_policy", "disabled")
    enabled = llm_mod.ai_enabled(store)
    cloud = chosen["tier"] == "cloud"
    routing = llm_mod.provider_routing(store) if cloud else None
    chat = llm_mod.chosen_model("agent")
    return {
        "chat": {"model": chat["model_id"], "where": chat["tier"],
                 "provider": chat["provider"]},
        "model": chosen["model_id"], "where": chosen["tier"],
        "provider": chosen["provider"], "routing": routing,
        "policy": policy,
        "allowed": (not cloud) or policy != "disabled",
        "enabled": enabled,
        "needs_consent": cloud and enabled,
    }


@route("GET", "/ai")
def get_ai(store, actor, body, **_):
    return ai_state(store)


@route("GET", "/settings")
def get_settings(store, actor, body, **_):
    _require_settings_admin(actor)
    return _settings(store)


@route("POST", "/settings")
def post_settings(store, actor, body, **_):
    _require_settings_admin(actor)
    from . import engines
    new = {}
    if "extraction_engine" in body:
        engine = body["extraction_engine"]
        if engine != "auto" and engine not in engines.engine_names():
            raise ApiError(400, f"Unknown extraction engine {engine!r}.")
        new["extraction_engine"] = engine
    if "ai_enabled" in body:
        if body["ai_enabled"] not in ("on", "off"):
            raise ApiError(400, "ai_enabled must be 'on' or 'off'.")
        new["ai_enabled"] = body["ai_enabled"]
    if "cloud_ai_policy" in body:
        if body["cloud_ai_policy"] not in CLOUD_POLICIES:
            raise ApiError(400, f"Unknown cloud policy {body['cloud_ai_policy']!r}.")
        new["cloud_ai_policy"] = body["cloud_ai_policy"]

    if "chat_tools" in body:
        if body["chat_tools"] not in ("essential", "all"):
            raise ApiError(400, "Chat tools must be 'essential' or 'all'.")
        new["chat_tools"] = body["chat_tools"]

    # Everything is validated before anything is written.
    before = _settings(store)
    with store.transaction():
        for key, value in new.items():
            if value == before[key]:
                continue
            store.set_setting(key, value, _actor_id(actor))
            record_edit(store, "org_settings", key, None, "setting",
                        previous={key: before[key]}, new={key: value},
                        actor_id=_actor_id(actor))
    return _settings(store)


@route("GET", "/grounding")
def get_grounding(store, actor, body, **_):
    """How often each engine quoted something its document contains.

    Corpus-wide, so administrator-only for the same reason as `/quality`: it
    spans documents the caller may not be able to read.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Corpus-wide grounding spans documents you may not be able to "
            "read, so it is an administrator view.")
    return quality.grounding(store)


@route("GET", r"/documents/(?P<document_id>[^/]+)/quality", permission="view")
def get_document_quality(store, document_id, body, **_):
    return quality.quality_report(store, document_id,
                                  min_reviewed=_int(body, "min_reviewed", 1))


@route("GET", "/concept-parameters")
def get_concept_parameters(store, **_):
    return {"parameters": concepts.concept_parameters(store)}


@route("POST", "/admin/concept-parameters")
def post_concept_parameter(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Changing a concept threshold is an "
                               "administrator decision.")
    return {"result": concepts.set_concept_parameter(
        store, body["template_id"], body["parameter"], body["value"],
        _actor_id(actor))}


@route("POST", "/admin/concepts/setup")
def post_setup_concepts(store, actor, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Registering concepts is an administrator decision.")
    return {"concepts": concepts.setup_concepts(store, actor_id=_actor_id(actor)),
            "scores": concepts.setup_scores(store, actor_id=_actor_id(actor))}


@route("POST", "/admin/settings")
def post_setting(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Changing a setting is an administrator decision.")
    store.set_setting(body["key"], body["value"], _actor_id(actor))
    return {"key": body["key"], "value": body["value"]}


@route("GET", "/audit/history")
def get_history_verification(store, actor, body, **_):
    """Replay the audit trail's hash chain and say whether it holds.

    Administrator-only: it spans every document, and a broken chain is a
    statement about the store rather than about any one row.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied(
            "Verifying the audit trail is an administrator view: it spans "
            "every document in the store.")
    return audit_mod.verify_history(store, since=_int(body, "since", 0))


@route("GET", "/audit/history/anchors")
def get_history_anchors(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("Anchors are an administrator view.")
    return {"anchors": audit_mod.anchors(store, limit=_int(body, "limit", 20))}


@route("POST", "/audit/history/anchor")
def post_history_anchor(store, actor, body, **_):
    """Pin the chain's head so a later wholesale rewrite shows up.

    The response says to copy it out of the store, and means it: an anchor
    kept only in the database it attests is one a rewrite would rewrite too.
    """
    if not actor.get("is_admin"):
        raise PermissionDenied("Recording an anchor is an administrator action.")
    return audit_mod.anchor(store, actor_id=_actor_id(actor),
                            note=body.get("note"))


@route("GET", "/audit/llm")
def get_llm_audit(store, actor, body, **_):
    if not actor.get("is_admin"):
        raise PermissionDenied("The model audit log is an administrator view.")
    return {"calls": llm.cloud_calls(store, document_id=body.get("document_id"))}
