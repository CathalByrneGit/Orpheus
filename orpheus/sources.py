"""Where each copy of a document was found, and the folders that implies.

Content and place are different things. `documents` is unique on the bytes'
SHA-256, so one contract is one row however many times it turns up -- and that
is right for reading it and wrong for knowing about it. That the same agreement
sat in `Legal/2023/` and in `Finance/archive/`, under two names, is a fact about
the corpus, and it used to be thrown away: a second copy returned "duplicate" and
left nothing behind.

So a document has many **sources**. Each records one finding: the path it had
(relative to the folder that was ingested, beginning with that folder's own
name), the file's modification time, and the ingest run it came in with. A
duplicate adds a source instead of vanishing.

**There is no folder tree to maintain.** Folders here are *derived*: the
segments of the stored paths, counted. That is the whole design decision.
Docbank keeps a mutable tree of nodes, with stable ids and move, rename and
trash; Orpheus is not a file manager, and a tree you can reorganise brings the
things a file manager has -- a move UI, a second permission rule ("share this
folder") beside the one in `auth.can()` -- for a job provenance does. Where a
file was found is a fact and is never edited. Organising is what collections and
domains are for.

Paths are labels. Nothing opens one, and one that arrives from a browser upload
is attacker input like any other: it is cleaned to plain segments (no `..`, no
leading slash, no NUL) so that it displays and groups predictably, and it is
never joined to a filesystem path.

Redaction deletes a document's sources. A path is often a name.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from .audit import record_edit
from .store import Store
from .utils import new_id, now

MAX_PATH = 1024

SOURCE_KINDS = ("cli", "upload", "api", "migrated")


def clean_path(raw: str | None) -> str:
    """A display path: NFC, forward slashes, no empty, `.` or `..` segments.

    Lenient rather than strict. A label that fails to record would fail the
    ingest it describes, and refusing a document over its filename is the wrong
    trade; the dangerous parts are dropped instead.
    """
    text = unicodedata.normalize("NFC", str(raw or "")).replace("\\", "/")
    text = text.replace("\x00", "")
    parts = [p.strip() for p in text.split("/")]
    kept = [p for p in parts if p and p not in (".", "..")]
    return "/".join(kept)[:MAX_PATH]


def mtime_of(path: str | Path) -> str | None:
    """A file's modification time as UTC text, or None if it cannot be read."""
    try:
        stamp = Path(path).stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def begin_ingest(store: Store, source_kind: str, source_desc: str | None = None,
                 actor_id: str | None = None) -> str:
    """Open one run, so everything that came in together can be asked about
    together. Called inside the caller's transaction."""
    store.assert_writable()
    ingest_id = new_id("ing")
    store.insert("ingests", {
        "ingest_id": ingest_id, "source_kind": source_kind,
        "source_desc": clean_path(source_desc) or None,
        "started_at": now(), "actor_id": actor_id})
    return ingest_id


def record_source(store: Store, document_id: str, ingest_id: str,
                  original_path: str, original_mtime: str | None = None) -> str | None:
    """Note that this document was found at this path in this run.

    Idempotent on `(document, path)`: the same file listed twice, or the same
    folder ingested again, is one finding -- a path already recorded is not news. Returns the new source id, or None if it was already there.
    """
    store.assert_writable()
    path = clean_path(original_path)
    if not path:
        return None
    if store.scalar(
            "SELECT 1 FROM document_sources WHERE document_id = ? "
            "AND original_path = ?", (document_id, path)):
        return None
    source_id = new_id("src")
    store.insert("document_sources", {
        "source_id": source_id, "document_id": document_id,
        "ingest_id": ingest_id, "original_path": path,
        "original_mtime": original_mtime, "seen_at": now()})
    return source_id


def note_duplicate(store: Store, document_id: str, ingest_id: str,
                   original_path: str, original_mtime: str | None,
                   actor_id: str | None) -> bool:
    """A second copy turned up. Record where, and that it happened.

    The history row carries the run and not the path: a path can be a name, and
    the history is the one thing redaction only clears rather than deletes.
    """
    added = record_source(store, document_id, ingest_id, original_path,
                          original_mtime)
    if added:
        record_edit(store, "document_sources", added, document_id, "source_seen",
                    new={"ingest_id": ingest_id}, actor_id=actor_id)
    return bool(added)


def sources_for(store: Store, document_id: str) -> list[dict]:
    """Every place this document was found, newest first."""
    return [dict(r) for r in store.query(
        "SELECT s.source_id, s.original_path, s.original_mtime, s.seen_at, "
        "       i.ingest_id, i.source_kind, i.actor_id, a.display_name AS actor "
        "FROM document_sources s JOIN ingests i ON i.ingest_id = s.ingest_id "
        "LEFT JOIN actors a ON a.actor_id = i.actor_id "
        "WHERE s.document_id = ? ORDER BY s.seen_at DESC, s.original_path",
        (document_id,))]


# ---------------------------------------------------------------------------
# Folders, derived
# ---------------------------------------------------------------------------

def _folder_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _paths(store: Store, document_ids: set[str]) -> list[tuple[str, str]]:
    """`(document_id, folder)` for every source of the given documents."""
    out = []
    for row in store.query(
            "SELECT document_id, original_path FROM document_sources "
            "WHERE original_path LIKE '%/%'"):
        if row["document_id"] in document_ids:
            out.append((row["document_id"], _folder_of(row["original_path"])))
    return out


def folders(store: Store, document_ids: set[str], parent: str = "") -> dict:
    """The folders directly under `parent`, with how many documents each holds.

    Counted over `document_ids` -- the ones this reader may see -- so a folder
    name never reveals a document they cannot. A document found in two folders
    is counted in both; that is the point of keeping every source.
    """
    parent = clean_path(parent)
    prefix = f"{parent}/" if parent else ""
    counted: dict[str, set[str]] = {}
    for document_id, folder in _paths(store, document_ids):
        if folder == parent or not (folder.startswith(prefix) if parent else True):
            continue
        child = folder[len(prefix):].split("/", 1)[0]
        counted.setdefault(child, set()).add(document_id)
    crumbs, walked = [], ""
    for part in parent.split("/") if parent else []:
        walked = f"{walked}/{part}" if walked else part
        crumbs.append({"name": part, "path": walked})
    return {
        "parent": parent,
        "breadcrumb": crumbs,
        "folders": [{"name": name, "path": f"{prefix}{name}",
                     "n_documents": len(ids)}
                    for name, ids in sorted(counted.items(),
                                            key=lambda kv: kv[0].casefold())],
    }


def documents_in(store: Store, folder: str, document_ids: set[str]) -> set[str]:
    """Documents with a source at or below `folder`."""
    folder = clean_path(folder)
    if not folder:
        return set(document_ids)
    found = set()
    for row in store.query(
            "SELECT DISTINCT document_id FROM document_sources "
            "WHERE original_path LIKE ? ESCAPE '\\'",
            (folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%",)):
        found.add(row["document_id"])
    return found & set(document_ids)


def documents_directly_in(store: Store, folder: str, document_ids: set[str]) -> set[str]:
    """Documents with a source in `folder` itself, not in a folder below it.

    The listing uses this, so a folder shows its own files and the folders row
    leads to the rest. At the top that includes a document with no recorded
    path at all (an upload, or one from before folders existed).
    """
    folder = clean_path(folder)
    found: set[str] = set()
    has_source: set[str] = set()
    for row in store.query("SELECT document_id, original_path FROM document_sources"):
        has_source.add(row["document_id"])
        if _folder_of(row["original_path"]) == folder:
            found.add(row["document_id"])
    if not folder:
        found |= set(document_ids) - has_source
    return found & set(document_ids)


def tree(store: Store, document_ids: set[str], current: str = "") -> list[dict]:
    """The folder tree for a sidebar, opened only along the path to `current`.

    Each entry is `{name, path, depth, n_documents, current, open}`. Siblings of
    every folder on the way down are listed, and nothing else, so the tree stays
    short however large the archive is. Counts are over `document_ids`, like
    `folders`.
    """
    current = clean_path(current)
    parts = current.split("/") if current else []
    on_path = {"/".join(parts[:i + 1]) for i in range(len(parts))}

    def walk(parent: str, depth: int) -> list[dict]:
        out = []
        for child in folders(store, document_ids, parent)["folders"]:
            opened = child["path"] in on_path
            out.append({**child, "depth": depth, "open": opened,
                        "current": child["path"] == current})
            if opened:
                out.extend(walk(child["path"], depth + 1))
        return out

    return walk("", 0)
