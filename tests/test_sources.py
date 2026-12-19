"""Where each copy of a document was found.

The defect being closed: a second copy of a file returned "duplicate" and left no
trace, and a directory ingest kept only the basename. So the corpus could not
say that one agreement sat in two folders, or tell two `agreement.pdf` apart.

Folders are *derived* from the stored paths and nothing else, so most of what is
tested here is that the derivation is honest: counted over what a reader may
see, a document in two folders counted in both, and a path that arrives from a
browser treated as a label and never as a place.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from orpheus import api, ingest, redact, sources
from orpheus.api import handle
from orpheus.auth import create_actor, create_token
from orpheus.cli import cli
from orpheus.schema import _backfill_sources
from orpheus.store import Store


def _file(tmp_path, name, text):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def env(store, tmp_path):
    create_actor(store, "Ada", actor_id="act_a", is_admin=True)
    store.conn.commit()
    return store, tmp_path / "storage", tmp_path


def _ingest(env, name, text, **kw):
    store, root, tmp = env
    return ingest.ingest(store, _file(tmp / "in", name, text), actor_id="act_a",
                         storage_root=root, **kw)


# -- recording ---------------------------------------------------------------

def test_a_document_records_where_it_was_found(env):
    store, *_ = env
    doc = _ingest(env, "a.txt", "alpha agreement", original_path="Legal/2023/a.txt")
    found = sources.sources_for(store, doc["document_id"])
    assert [s["original_path"] for s in found] == ["Legal/2023/a.txt"]
    assert found[0]["source_kind"] == "api" and found[0]["actor"] == "Ada"


def test_with_no_path_the_filename_is_the_path(env):
    store, *_ = env
    doc = _ingest(env, "lone.txt", "a lone file")
    assert sources.sources_for(store, doc["document_id"])[0]["original_path"] == "lone.txt"


def test_a_duplicate_adds_a_source_instead_of_vanishing(env):
    store, *_ = env
    first = _ingest(env, "a.txt", "same bytes", original_path="Legal/a.txt")
    second = _ingest(env, "b.txt", "same bytes", original_path="Finance/archive/copy.txt")
    assert second["duplicate"] and second["source_recorded"]
    assert second["document_id"] == first["document_id"]
    assert store.scalar("SELECT COUNT(*) FROM documents") == 1
    paths = {s["original_path"] for s in sources.sources_for(store, first["document_id"])}
    assert paths == {"Legal/a.txt", "Finance/archive/copy.txt"}


def test_the_same_file_twice_in_one_run_is_one_finding(env):
    store, *_ = env
    run = sources.begin_ingest(store, "cli", "inbox", "act_a")
    doc = _ingest(env, "a.txt", "once", ingest_id=run, original_path="inbox/a.txt")
    again = _ingest(env, "a.txt", "once", ingest_id=run, original_path="inbox/a.txt")
    assert again["duplicate"] and not again["source_recorded"]
    assert len(sources.sources_for(store, doc["document_id"])) == 1


def test_a_duplicates_history_row_carries_the_run_and_not_the_path(env):
    store, *_ = env
    _ingest(env, "a.txt", "same", original_path="Hollis Trust/a.txt")
    _ingest(env, "b.txt", "same", original_path="Hollis Trust/copy.txt")
    row = store.one("SELECT new_value FROM edit_history WHERE action = 'source_seen'")
    assert "Hollis" not in row["new_value"] and "ing_" in row["new_value"]


# -- paths are labels --------------------------------------------------------

@pytest.mark.parametrize("raw,clean", [
    ("../../etc/passwd", "etc/passwd"),
    ("/abs/olute/a.pdf", "abs/olute/a.pdf"),
    ("C:\\Users\\jo\\a.pdf", "C:/Users/jo/a.pdf"),
    ("a//b/./c.pdf", "a/b/c.pdf"),
    ("nul\x00byte/a.pdf", "nulbyte/a.pdf"),
    ("", ""), (None, ""), ("..", ""),
])
def test_paths_are_cleaned_to_plain_segments(raw, clean):
    assert sources.clean_path(raw) == clean


def test_accents_are_normalised_so_one_folder_is_not_two():
    composed, decomposed = "Caf\u00e9/a.pdf", "Cafe\u0301/a.pdf"
    assert sources.clean_path(composed) == sources.clean_path(decomposed)


def test_a_hostile_upload_name_is_stored_as_a_label_and_nothing_is_written_there(env):
    store, root, tmp = env
    doc = _ingest(env, "x.txt", "hostile", original_path="../../../tmp/pwned.txt")
    assert sources.sources_for(store, doc["document_id"])[0]["original_path"] == "tmp/pwned.txt"
    assert not Path("/tmp/pwned.txt").exists()


# -- folders, derived --------------------------------------------------------

@pytest.fixture
def tree(env):
    store, *_ = env
    ids = {}
    for name, path in (("a", "contracts/Legal/2023/a.txt"),
                       ("b", "contracts/Legal/2024/b.txt"),
                       ("c", "contracts/Finance/c.txt"),
                       ("d", "loose.txt")):
        ids[name] = _ingest(env, f"{name}.txt", f"text of {name}",
                            original_path=path)["document_id"]
    # `a` also turns up in Finance.
    _ingest(env, "a2.txt", "text of a", original_path="contracts/Finance/a-copy.txt")
    return store, ids


def test_folders_are_the_segments_of_where_files_were_found(tree):
    store, ids = tree
    top = sources.folders(store, set(ids.values()))
    assert [(f["name"], f["n_documents"]) for f in top["folders"]] == [("contracts", 3)]
    inside = sources.folders(store, set(ids.values()), "contracts")
    assert {(f["name"], f["n_documents"]) for f in inside["folders"]} == \
        {("Legal", 2), ("Finance", 2)}
    assert [c["name"] for c in inside["breadcrumb"]] == ["contracts"]


def test_a_document_found_in_two_folders_is_counted_in_both(tree):
    store, ids = tree
    assert ids["a"] in sources.documents_in(store, "contracts/Legal", set(ids.values()))
    assert ids["a"] in sources.documents_in(store, "contracts/Finance", set(ids.values()))


def test_folder_counts_never_include_a_document_the_reader_cannot_see(tree):
    store, ids = tree
    visible = {ids["b"], ids["c"]}
    top = sources.folders(store, visible, "contracts")
    assert {(f["name"], f["n_documents"]) for f in top["folders"]} == \
        {("Legal", 1), ("Finance", 1)}
    assert sources.documents_in(store, "contracts/Legal/2023", visible) == set()


def test_a_folder_name_with_sql_wildcards_matches_only_itself(env):
    store, *_ = env
    a = _ingest(env, "a.txt", "a", original_path="100%_done/a.txt")["document_id"]
    b = _ingest(env, "b.txt", "b", original_path="100xxdone/b.txt")["document_id"]
    assert sources.documents_in(store, "100%_done", {a, b}) == {a}


# -- the API -----------------------------------------------------------------

@pytest.fixture
def call(env):
    store, root, tmp = env
    admin = create_actor(store, "Root", actor_id="act_root", is_admin=True)
    other = create_actor(store, "Other", actor_id="act_other")
    tokens = {"admin": create_token(store, admin)["token"],
              "other": create_token(store, other)["token"]}
    store.conn.commit()
    return lambda who, method, path, body=None: handle(
        store, method, path, body or {}, token=tokens[who])


def test_the_listing_filters_by_folder_and_returns_the_next_level(tree, call):
    store, ids = tree
    status, out = call("admin", "GET", "/documents", {"folder": "contracts/Legal"})
    assert status == 200
    assert out["documents"] == []                      # its files are one level down
    assert {f["name"] for f in out["folders"]} == {"2023", "2024"}
    status, out = call("admin", "GET", "/documents", {"folder": "contracts/Legal/2023"})
    assert {d["document_id"] for d in out["documents"]} == {ids["a"]}
    assert out["n_documents"] == 1


def test_the_top_lists_only_loose_files_and_leads_to_the_folders(tree, call):
    store, ids = tree
    status, out = call("admin", "GET", "/documents", {})
    assert [d["document_id"] for d in out["documents"]] == [ids["d"]]
    assert [f["name"] for f in out["folders"]] == ["contracts"]


def test_a_document_with_no_recorded_path_is_listed_at_the_top(tree, call):
    store, ids = tree
    store.execute("DELETE FROM document_sources WHERE document_id = ?", (ids["d"],))
    status, out = call("admin", "GET", "/documents", {})
    assert ids["d"] in {d["document_id"] for d in out["documents"]}


def test_a_reader_is_only_told_about_folders_holding_documents_they_may_see(tree, call):
    store, ids = tree
    # Nothing is shared with `other`, so they see no documents and no folders.
    status, out = call("other", "GET", "/documents", {})
    assert status == 200 and out["documents"] == [] and out["folders"] == []


def test_the_document_carries_every_place_it_was_found(tree, call):
    store, ids = tree
    status, doc = call("admin", "GET", f"/documents/{ids['a']}")
    assert status == 200
    assert {s["original_path"] for s in doc["sources"]} == \
        {"contracts/Legal/2023/a.txt", "contracts/Finance/a-copy.txt"}


def test_only_real_source_kinds_are_accepted(env, call):
    store, root, tmp = env
    path = _file(tmp / "in", "k.txt", "k")
    assert call("admin", "POST", "/documents",
                {"path": str(path), "storage_root": str(root),
                 "source_kind": "migrated"})[0] == 400


# -- the command line --------------------------------------------------------

def test_a_directory_is_recorded_relative_to_itself_never_absolute(tmp_path, capsys):
    db = str(tmp_path / "o.sqlite")
    cli(["--db", db, "--json", "init", "--admin", "Ada", "--config",
         str(tmp_path / "d.yml"), "--storage-root", str(tmp_path / "storage")])
    actor = json.loads(capsys.readouterr().out)["admin_actor_id"]
    inbox = tmp_path / "inbox"
    _file(inbox, "Legal/2023/a.txt", "an agreement")
    _file(inbox, "Finance/a-copy.txt", "an agreement")
    _file(inbox, "Finance/b.txt", "another one")
    cli(["--db", db, "--json", "ingest", str(inbox), "--actor-id", actor,
         "--storage-root", str(tmp_path / "storage")])
    result = json.loads(capsys.readouterr().out)
    assert result["n_failed"] == 0
    assert sum(1 for d in result["documents"] if d["duplicate"]) == 1

    store = Store(db, mode="read")
    paths = sorted(r["original_path"] for r in store.query(
        "SELECT original_path FROM document_sources"))
    assert paths == ["inbox/Finance/a-copy.txt", "inbox/Finance/b.txt",
                     "inbox/Legal/2023/a.txt"]
    assert str(tmp_path) not in " ".join(
        str(v) for r in store.query("SELECT * FROM document_sources") for v in dict(r).values())
    run = store.one("SELECT * FROM ingests WHERE source_kind = 'cli'")
    assert run["source_desc"] == "inbox"
    assert store.scalar("SELECT COUNT(DISTINCT ingest_id) FROM document_sources") == 1
    assert store.scalar("SELECT COUNT(*) FROM document_sources "
                        "WHERE original_mtime IS NOT NULL") == 3


# -- redaction ---------------------------------------------------------------

def test_redaction_deletes_the_paths_and_a_copy_arriving_later_does_not_restore_them(env):
    store, *_ = env
    doc = _ingest(env, "a.txt", "secret", original_path="Hollis Trust/a.txt")
    redact.redact_document(store, doc["document_id"], actor_id="act_a", note="erasure")
    assert sources.sources_for(store, doc["document_id"]) == []
    again = _ingest(env, "a2.txt", "secret", original_path="Hollis Trust/again.txt")
    assert again["duplicate"] and not again["source_recorded"]
    assert sources.sources_for(store, doc["document_id"]) == []


# -- upgrading ---------------------------------------------------------------

def test_existing_documents_get_one_honestly_labelled_source(env):
    store, *_ = env
    doc = _ingest(env, "old.txt", "an old one")
    store.execute("DELETE FROM document_sources")
    store.execute("DELETE FROM ingests")
    _backfill_sources(store)
    found = sources.sources_for(store, doc["document_id"])
    assert [s["original_path"] for s in found] == ["old.txt"]
    assert found[0]["source_kind"] == "migrated"
    assert "not kept" in store.scalar("SELECT source_desc FROM ingests")


def test_the_backfill_skips_redacted_documents(env):
    store, *_ = env
    doc = _ingest(env, "gone.txt", "gone")
    redact.redact_document(store, doc["document_id"], actor_id="act_a", note="x")
    store.execute("DELETE FROM ingests")
    _backfill_sources(store)
    assert store.scalar("SELECT COUNT(*) FROM document_sources") == 0


# -- storing the original ----------------------------------------------------

def test_an_original_is_written_whole_and_leaves_nothing_behind(env):
    store, root, tmp = env
    doc = _ingest(env, "a.txt", "durable")
    stored = Path(store.scalar("SELECT storage_path FROM documents WHERE document_id = ?",
                               (doc["document_id"],)))
    assert stored.read_text() == "durable"
    assert [p.name for p in stored.parent.iterdir()] == [stored.name]


def test_a_failure_mid_write_leaves_no_file_under_the_hash_name(env, monkeypatch):
    store, root, tmp = env
    source = _file(tmp / "in", "a.txt", "never lands")

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        ingest.ingest(store, source, actor_id="act_a", storage_root=root)
    leftovers = [p for p in (root / "documents").rglob("*") if p.is_file()]
    assert leftovers == []
    assert store.scalar("SELECT COUNT(*) FROM documents") == 0


def test_ingesting_the_same_folder_again_records_nothing_new(env):
    store, *_ = env
    doc = _ingest(env, "a.txt", "again", original_path="inbox/a.txt")
    second = sources.begin_ingest(store, "cli", "inbox", "act_a")
    _ingest(env, "a.txt", "again", ingest_id=second, original_path="inbox/a.txt")
    assert len(sources.sources_for(store, doc["document_id"])) == 1


def test_the_tree_opens_only_along_the_current_path(tree, call):
    store, ids = tree
    status, out = call("admin", "GET", "/documents", {"folder": "contracts/Legal"})
    shown = [(t["path"], t["depth"], t["open"], t["current"]) for t in out["tree"]]
    assert shown == [("contracts", 0, True, False),
                     ("contracts/Finance", 1, False, False),
                     ("contracts/Legal", 1, True, True),
                     ("contracts/Legal/2023", 2, False, False),
                     ("contracts/Legal/2024", 2, False, False)]
    assert out["n_all"] == 4
    status, top = call("admin", "GET", "/documents", {})
    assert [t["path"] for t in top["tree"]] == ["contracts"]


# -- moving and deleting --------------------------------------------------------

def _doc(store, tmp_path, name, text, folder=None):
    from orpheus.ingest import ingest
    if not store.scalar("SELECT 1 FROM actors WHERE actor_id = 'act_a'"):
        create_actor(store, "Ada", actor_id="act_a", is_admin=True)
    f = tmp_path / name
    f.write_text(text)
    return ingest(store, f, actor_id="act_a", storage_root=tmp_path / "st",
                  original_path=f"{folder}/{name}" if folder else None)["document_id"]


def test_a_moved_document_leaves_its_old_folder_but_keeps_the_history(store, tmp_path):
    from orpheus import sources
    d = _doc(store, tmp_path, "a.txt", "alpha", folder="inbox")
    sources.move_document(store, d, "FBI/2016", "act_a")
    ids = {d}
    assert sources.documents_directly_in(store, "FBI/2016", ids) == {d}
    assert sources.documents_directly_in(store, "inbox", ids) == set()
    shown = sources.sources_for(store, d)
    assert {r["original_path"]: bool(r["moved_at"]) for r in shown} == {
        "inbox/a.txt": True, "FBI/2016/a.txt": False}
    sources.move_document(store, d, "inbox", "act_a")          # and back again
    assert sources.documents_directly_in(store, "inbox", ids) == {d}


def test_a_document_with_no_place_can_be_given_one(store, tmp_path):
    from orpheus import sources
    d = _doc(store, tmp_path, "b.txt", "beta")
    sources.move_document(store, d, "Loose", "act_a")
    assert sources.documents_directly_in(store, "Loose", {d}) == {d}


def test_an_untouched_document_can_be_deleted_and_a_processed_one_cannot(store, tmp_path):
    from orpheus import redact
    from orpheus.utils import OrpheusError
    from orpheus.ingest import ingest
    import pytest
    d = _doc(store, tmp_path, "c.txt", "gamma", folder="x")
    path = store.scalar("SELECT storage_path FROM documents WHERE document_id = ?", (d,))
    assert redact.why_not_discardable(store, d) is None
    redact.discard_document(store, d, actor_id="act_a")
    assert store.scalar("SELECT COUNT(*) FROM documents WHERE document_id = ?", (d,)) == 0
    assert store.scalar("SELECT COUNT(*) FROM document_sources WHERE document_id = ?", (d,)) == 0
    import os
    assert not path or not os.path.exists(path)
    # The same bytes can be added again afterwards.
    again = _doc(store, tmp_path, "c.txt", "gamma")
    assert again
    store.execute("INSERT INTO extraction_runs (run_id, document_id, tier, status, started_at) "
                  "VALUES ('run1', ?, 'local', 'ok', '2026-01-01')", (again,))
    with pytest.raises(OrpheusError, match="processed"):
        redact.discard_document(store, again, actor_id="act_a")
    assert store.scalar("SELECT COUNT(*) FROM documents WHERE document_id = ?", (again,)) == 1


def test_offers_nobody_acted_on_do_not_stop_a_delete(store, tmp_path):
    import pytest
    from orpheus import redact
    from orpheus.utils import OrpheusError
    d = _doc(store, tmp_path, "e.txt", "epsilon")
    store.execute("INSERT INTO suggestions (suggestion_id, document_id, page_no, type_id, engine, "
                  "source, confidence, fingerprint, status, suggested_at) VALUES "
                  "('s1', ?, 1, 'KeyDate', 'deterministic', 'ai_local', 1.0, 'f1', 'offered', "
                  "'2026-01-01')", (d,))
    assert redact.why_not_discardable(store, d) is None
    store.execute("UPDATE suggestions SET status = 'dismissed' WHERE suggestion_id = 's1'")
    assert "decided" in redact.why_not_discardable(store, d)
    store.execute("UPDATE suggestions SET status = 'offered' WHERE suggestion_id = 's1'")
    redact.discard_document(store, d, actor_id="act_a")
    assert store.scalar("SELECT COUNT(*) FROM suggestions") == 0
