"""Does the ontology help? The same questions, with and without it.

Databricks demonstrates its ontology by asking an agent the same questions with
and without one. This is that comparison, for a store of your own, with an
important difference in what it claims.

**It measures what each arm puts in front of a model, not what a model says.** For
every question it builds the context an agent would be handed -- under the same
character budget -- and asks whether the answer is in it. That is deterministic,
needs no API key, and is the part the ontology can be held responsible for: a model
cannot answer from a fact that was never retrieved. What it cannot judge is how
well a model uses the context, or whether it should have abstained; that needs an
answerer, and a question with no answer in the corpus is refused here rather than
scored badly.

The two arms:

    without  full text. The question's words are matched against the pages of every
             document the reader may see, and the best-matching passages are
             quoted until the budget is spent. This is a sensible retriever, not a
             straw one.
    with     the wiki. Names in the question are looked up as pages (ranked by
             `authority`), and each page is rendered as what it says: its
             properties and the documents behind each value, whether anybody has
             checked them, and any conflict between documents.

Three numbers, because they answer different questions:

    recall     is every expected string in the context?
    flags      where a question expects "this is disputed" or "this is
               unconfirmed", does the context say so? Plain text cannot: it has no
               review state to report, so it scores zero by construction, and that
               is the point rather than a trick -- an answer that does not say it
               rests on one unchecked document is the failure this store exists to
               prevent.
    chars      how much of the budget was used, since a retriever that wins by
               dumping everything has not won.

The shipped demo is five invented documents written to exercise an alias, a
conflict, a lookup across documents and an unconfirmed page. It shows the harness
working. It is not evidence about any real corpus, and the way to learn anything is
to run it on your own with questions you wrote.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from . import authority as authority_mod
from . import entities as entities_mod
from .store import Store
from .utils import OrpheusError

DEMO = Path(__file__).parent / "benchmarks" / "ontology-demo"
DEFAULT_BUDGET = 1200
FLAGS = ("disputed", "unconfirmed")

_WORD = re.compile(r"\w+", re.UNICODE)
_NAME_WORD = re.compile(r"[\w/&'.-]+", re.UNICODE)
_STOP = frozenset("""
a an and are as at be been by do does for from has have how in is it its of on or
that the their there these this to was were what when where which who whom whose
why will with you your about between under over per into than then them they
""".split())
#: Properties that are bookkeeping, not something a page says.
_BOOKKEEPING = frozenset({
    "instance_id", "naive_key", "document_id", "source", "confidence", "status",
    "amended_by", "amended_at", "name", "created_at"})


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------

def load_questions(path: str | Path) -> dict:
    """Read and validate a question file.

    A list of questions, or `{"name", "note", "questions"}`. Each needs an `id`, a
    `question` and at least one `gold` string: a question with nothing to find
    cannot be scored by looking at what was retrieved, and pretending it can
    would reward whichever arm retrieved the least.
    """
    path = Path(path)
    if not path.exists():
        raise OrpheusError(f"No question file at {path}.")
    try:
        raw = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise OrpheusError(f"{path} is not valid JSON: {exc}") from None
    meta = raw if isinstance(raw, dict) else {}
    questions = raw.get("questions") if isinstance(raw, dict) else raw
    if not isinstance(questions, list) or not questions:
        raise OrpheusError(f"{path} has no questions.")

    seen: set[str] = set()
    for i, q in enumerate(questions, 1):
        where = f"question {i}"
        if not isinstance(q, dict):
            raise OrpheusError(f"{where} is not an object.")
        for key in ("id", "question"):
            if not str(q.get(key) or "").strip():
                raise OrpheusError(f"{where} needs `{key}`.")
        where = f"question {q['id']!r}"
        if q["id"] in seen:
            raise OrpheusError(f"{where} appears twice.")
        seen.add(q["id"])
        gold = q.get("gold")
        if not isinstance(gold, list) or not [g for g in gold if str(g).strip()]:
            raise OrpheusError(
                f"{where} needs at least one `gold` string. A question with no "
                "answer in the corpus cannot be scored from what was retrieved; "
                "that needs an answerer.")
        if q.get("match", "all") not in ("all", "any"):
            raise OrpheusError(f"{where}: `match` is all or any.")
        if q.get("expect_flag") not in (None, *FLAGS):
            raise OrpheusError(f"{where}: `expect_flag` is one of {', '.join(FLAGS)}.")
    return {"name": meta.get("name") or path.stem, "note": meta.get("note"),
            "questions": questions}


# ---------------------------------------------------------------------------
# What each arm retrieves
# ---------------------------------------------------------------------------

def _context(items: list[dict], flags: set[str]) -> dict:
    return {"items": items, "flags": sorted(flags),
            "text": "\n".join(i["text"] for i in items),
            "chars": sum(len(i["text"]) for i in items)}


def _fit(lines: list[str], budget: int) -> list[str]:
    """Whole lines until the budget is spent; the first is never dropped, only cut."""
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > budget:
            if not kept:
                kept.append(line[:max(0, budget - 1)])
            break
        kept.append(line)
        used += len(line) + 1
    return kept


def _tokens(text: str) -> list[str]:
    return list(dict.fromkeys(
        t for t in _WORD.findall((text or "").casefold())
        if (len(t) >= 3 or t.isdigit()) and t not in _STOP))


def _window(text: str, tokens: list[str], width: int = 300) -> str:
    """The stretch of `text` that holds the most distinct question words."""
    low = text.casefold()
    spots = sorted({m.start() for t in tokens for m in re.finditer(re.escape(t), low)})
    if not spots:
        return " ".join(text.split())[:width]
    best_start, best_count = spots[0], -1
    for start in spots:
        count = sum(1 for t in tokens if low.find(t, start, start + width) != -1)
        if count > best_count:
            best_start, best_count = start, count
    begin = max(0, best_start - 40)
    return " ".join(text[begin:begin + width].split())


def retrieve_without(store: Store, question: str, viewer=None,
                     budget: int = DEFAULT_BUDGET, min_overlap: float = 0.6) -> dict:
    """Best-matching document passages, quoted until the budget is spent."""
    tokens = _tokens(question)
    if not tokens:
        return _context([], set())
    scored = []
    for row in store.query(
            "SELECT p.document_id, p.page_no, p.text, d.filename FROM document_pages p "
            "JOIN documents d ON d.document_id = p.document_id "
            "WHERE d.redacted_at IS NULL ORDER BY d.filename, p.page_no"):
        if viewer is not None and not viewer.can_view(row["document_id"]):
            continue
        words = _WORD.findall((row["text"] or "").casefold())
        present = set(words)
        overlap = sum(1 for t in tokens if t in present) / len(tokens)
        if overlap >= min_overlap:
            scored.append((-overlap, -sum(words.count(t) for t in tokens),
                           row["filename"], row))
    scored.sort(key=lambda s: s[:3])
    lines = []
    for *_, row in scored:
        stem = Path(row["filename"]).stem
        lines.append(f"[{stem}] ...{_window(row['text'], tokens)}...")
    items = [{"kind": "passage", "text": line} for line in _fit(lines, budget)]
    return _context(items, set())


def _name_candidates(question: str) -> list[str]:
    """Phrases in the question that might be a page's name, longest first."""
    words = [w.strip(".,;:!?()\"'") for w in _NAME_WORD.findall(question)]
    words = [w for w in words if w]
    found = []
    for n in range(min(6, len(words)), 0, -1):
        for i in range(len(words) - n + 1):
            gram = words[i:i + n]
            if gram[0].casefold() in _STOP or gram[-1].casefold() in _STOP:
                continue
            phrase = " ".join(gram)
            if len(phrase) >= 4:
                found.append((n, phrase))
    return [p for _, p in found]


_STRONG = ("exact", "starts with", "all words")


def _find_pages(store: Store, question: str, viewer, limit: int = 3) -> list[dict]:
    """Pages the question names. The longest phrase that finds anything wins, so
    "Kestrel Medical Group" is not diluted by pages matching only "Group"."""
    pages: dict[str, dict] = {}
    longest = None
    for phrase in _name_candidates(question):
        size = len(phrase.split())
        if longest is not None and size < longest:
            break
        for hit in authority_mod.ranked_pages(store, phrase, viewer=viewer,
                                              limit=limit)["hits"]:
            if hit["match"] in _STRONG and hit["entity_id"] not in pages:
                pages[hit["entity_id"]] = hit
                longest = size
    ranked = sorted(pages.values(), key=lambda h: -h["authority"]["rank"])
    return ranked[:limit]


def _render_page(store: Store, hit: dict, viewer) -> tuple[list[str], set[str]]:
    try:
        page = entities_mod.entity_page(store, hit["entity_id"], viewer=viewer)
    except OrpheusError:
        return [], set()
    entity = page["entity"]
    flags: set[str] = set()
    by_instance = {m["instance_id"]: Path(m["document"]["filename"]).stem
                   for m in page["mentions"] if m.get("document")}
    stems = sorted({s for s in by_instance.values()})
    auth = hit["authority"]

    header = f"{entity['canonical_name']} ({entity['type_id']}; page {entity['status']}"
    header += f"; {auth['level']})"
    if entity["status"] not in ("confirmed", "amended"):
        flags.add("unconfirmed")
    if page.get("aliases"):
        header += f"; also written: {', '.join(sorted(page['aliases']))}"
    lines = [header]
    if stems:
        lines.append(f"  found in: {', '.join(stems)}")

    contested = set(page.get("contested_properties") or [])
    props = [(name, values) for name, values in page["properties"].items()
             if name not in _BOOKKEEPING and values]
    props.sort(key=lambda p: (p[0] not in contested, p[0]))
    for name, values in props:
        shown = []
        for v in sorted(values, key=lambda v: (-v["n_confirmed"], -len(v["mentions"]))):
            where = sorted({by_instance[i] for i in v["mentions"] if i in by_instance})
            state = "checked" if v["n_confirmed"] else "unchecked"
            if not v["n_confirmed"]:
                flags.add("unconfirmed")
            shown.append(f"{v['value']} [{', '.join(where) or 'no document'}; {state}]")
        line = f"  {name.replace('_', ' ')}: " + " | ".join(shown)
        if name in contested:
            line += " -- DISPUTED: documents disagree"
            flags.add("disputed")
        lines.append(line)
    if page.get("n_tensions") and not contested:
        flags.add("disputed")
    return lines, flags


def retrieve_with(store: Store, question: str, viewer=None,
                  budget: int = DEFAULT_BUDGET) -> dict:
    """The pages the question names, rendered with their evidence and state."""
    blocks: list[list[str]] = []
    flags: set[str] = set()
    for hit in _find_pages(store, question, viewer):
        lines, page_flags = _render_page(store, hit, viewer)
        if lines:
            blocks.append(lines)
            flags |= page_flags
    lines = [line for block in blocks for line in block]
    kept = _fit(lines, budget)
    # A flag only counts if the line that raises it survived the budget.
    text = "\n".join(kept)
    flags = {f for f in flags if _flag_visible(f, text)}
    return _context([{"kind": "page", "text": line} for line in kept], flags)


def _flag_visible(flag: str, text: str) -> bool:
    return ("DISPUTED" in text) if flag == "disputed" else (
        "unchecked" in text or "page unconfirmed" in text)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _norm(text: str) -> str:
    text = re.sub(r"(?<=\d),(?=\d)", "", (text or "").casefold())
    return " ".join(_WORD.findall(text))


def answered(context_text: str, gold: list[str], match: str = "all") -> bool:
    haystack = f" {_norm(context_text)} "
    found = [f" {_norm(g)} " in haystack for g in gold if _norm(g)]
    return bool(found) and (all(found) if match == "all" else any(found))


def score_question(question: dict, context: dict) -> dict:
    flag = question.get("expect_flag")
    return {
        "answered": answered(context["text"], question["gold"],
                             question.get("match", "all")),
        "flag_ok": (flag in context["flags"]) if flag else None,
        "chars": context["chars"], "items": len(context["items"]),
    }


def _summary(rows: list[dict]) -> dict:
    flagged = [r for r in rows if r["flag_ok"] is not None]
    n = len(rows)
    return {
        "recall": round(sum(r["answered"] for r in rows) / n, 3) if n else None,
        "n_answered": sum(r["answered"] for r in rows),
        "flags": (round(sum(r["flag_ok"] for r in flagged) / len(flagged), 3)
                  if flagged else None),
        "n_flagged": sum(bool(r["flag_ok"]) for r in flagged),
        "n_flag_questions": len(flagged),
        "mean_chars": round(sum(r["chars"] for r in rows) / n) if n else 0,
    }


def run(store: Store, questions: list[dict], viewer=None,
        budget: int = DEFAULT_BUDGET) -> dict:
    """Both arms over every question, under the same budget."""
    if budget < 100:
        raise OrpheusError("A budget under 100 characters holds no answer.")
    rows = []
    for q in questions:
        row = {"id": q["id"], "kind": q.get("kind") or "other", "question": q["question"]}
        row["without"] = score_question(q, retrieve_without(store, q["question"], viewer, budget))
        row["with"] = score_question(q, retrieve_with(store, q["question"], viewer, budget))
        rows.append(row)

    kinds = sorted({r["kind"] for r in rows})
    arms = {a: _summary([r[a] for r in rows]) for a in ("without", "with")}
    return {
        "budget": budget, "n_questions": len(rows), "arms": arms,
        "by_kind": {k: {a: _summary([r[a] for r in rows if r["kind"] == k])
                        for a in ("without", "with")} for k in kinds},
        "only_with": [r["id"] for r in rows if r["with"]["answered"] and not r["without"]["answered"]],
        "only_without": [r["id"] for r in rows if r["without"]["answered"] and not r["with"]["answered"]],
        "neither": [r["id"] for r in rows if not r["with"]["answered"] and not r["without"]["answered"]],
        "questions": rows,
        "caveat": ("Measures what each arm puts in front of a model, under one "
                   "budget. It does not say how well a model would use it, and it "
                   "cannot score abstention. Questions written by the same people "
                   "who built the corpus favour whoever knows the corpus."),
    }


# ---------------------------------------------------------------------------
# The demonstration corpus
# ---------------------------------------------------------------------------

def build_demo(store: Store, storage_root: str | Path, actor_id: str = "act_eval") -> dict:
    """Ingest the demo documents and review them the way a person would.

    Extraction is replaced by the recorded result in `extractions.json`, so this
    needs no model and gives the same store every time. Most of the corpus is then
    confirmed -- as it would be after a review pass -- but not the Orchard licence,
    so one page is honestly unconfirmed. The contract that arrived as two pages is
    merged, which is what makes its two values a conflict.
    """
    from . import bundle as bundle_mod
    from . import extract as extract_mod
    from . import ingest as ingest_mod
    from . import review, tensions
    from .auth import create_actor
    from .population import set_populator

    store.assert_writable()
    baked = json.loads((DEMO / "extractions.json").read_text())

    def populate(*, text, **_):
        for marker, extractions in baked.items():
            if marker in text:
                return {"extractions": extractions}
        return {"extractions": []}

    bundle = bundle_mod.load()
    bundle_mod.register(store, bundle)
    bundle_mod.apply_schema(store, bundle)
    if store.one("SELECT 1 FROM actors WHERE actor_id = ?", (actor_id,)) is None:
        create_actor(store, "Eval", actor_id=actor_id, is_admin=True)

    previous = set_populator(populate)
    try:
        documents = {}
        for path in sorted((DEMO / "documents").glob("*.txt")):
            made = ingest_mod.ingest(store, path, actor_id=actor_id,
                                     storage_root=storage_root)
            extract_mod.extract(store, made["document_id"], tier="local",
                                actor_id=actor_id)
            documents[path.name] = made["document_id"]
    finally:
        set_populator(previous)

    entities_mod.propose_entities(store, actor_id=actor_id)
    # A reviewer confirms what they have read; the licence is left unread.
    unread = documents["licence-orchard.txt"]
    for row in store.query("SELECT instance_id, document_id FROM instance_index"):
        if row["document_id"] != unread:
            review.confirm_instance(store, row["instance_id"], actor_id)

    contracts = store.query(
        "SELECT entity_id FROM entities WHERE type_id = 'Contract' "
        "AND canonical_name = 'Services Agreement HSE/2023/0117' "
        "AND merged_into IS NULL ORDER BY entity_id")
    if len(contracts) == 2:
        entities_mod.merge_entities(store, contracts[0]["entity_id"],
                                    contracts[1]["entity_id"], actor_id)
    # ...and the links from those readings to their pages, which is what makes a
    # value count as checked on the page and lets two checked values conflict.
    for row in store.query(
            "SELECT m.entity_id, m.instance_id FROM entity_mentions m "
            "WHERE m.unlinked_at IS NULL AND m.document_id != ?", (unread,)):
        entities_mod.confirm_link(store, row["entity_id"], row["instance_id"], actor_id)
    for name in ("Ardmore Digital Limited", "Kestrel Medical Group PLC",
                 "Health Service Executive"):
        found = store.scalar("SELECT entity_id FROM entities WHERE canonical_name = ? "
                             "AND merged_into IS NULL", (name,))
        if found:
            entities_mod.confirm_entity(store, found, actor_id)
    tensions.propose_tensions(store, actor_id=actor_id)
    store.conn.commit()
    return {"documents": documents}


def run_demo(budget: int = DEFAULT_BUDGET) -> dict:
    """The shipped comparison, on a throwaway store."""
    from .visibility import Reader
    spec = load_questions(DEMO / "questions.json")
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "demo.sqlite", mode="write")
        try:
            build_demo(store, Path(tmp) / "storage")
            viewer = Reader(store, {"actor_id": "act_eval", "is_admin": True})
            report = run(store, spec["questions"], viewer=viewer, budget=budget)
        finally:
            store.close()
    return {"corpus": spec["name"], "note": spec["note"], **report}
