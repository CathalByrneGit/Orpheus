"""Find a page by what a person types.

The graph had no way in. The network page asked for two raw `ent_…` ids, the map
had no search box, and the only name lookup (`refs.search`) was
`canonical_name LIKE '%q%'`: no ranking, no aliases, and a typo found nothing.

This ranks, in tiers, so the order is explainable rather than a score:

    exact > prefix > every word starts a word in the name > initials >
substring > near miss

A name is matched through its canonical name *and* every name a mention of it
was written under, because "Ardmore" is how the contract says it and
"Ardmore Digital Ltd" is what the page is called. `matched` says which one hit,
so a result that surprises can be explained.

Stdlib only (`difflib` for near misses; `rapidfuzz` is used when installed, since
it is much faster, and gives the same tier). Pages are matched in memory: a
corpus of tens of thousands of names is a few milliseconds a query, and an index
would have to be kept in step with merges, renames and unlinks for no gain a
person would notice.

Filtered by the reader. A search box that lists pages somebody may not read is
an enumeration tool, so every hit goes through `Reader.sees_entity`.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from . import entities as entities_mod
from .store import Store
from .utils import naive_key

_WORD = re.compile(r"\w+", re.UNICODE)

#: Tiers, highest first. The number is the tier, not a probability.
EXACT, PREFIX, WORDS, INITIALS, SUBSTRING, NEAR = 6, 5, 4, 3, 2, 1
TIER_NAMES = {EXACT: "exact", PREFIX: "starts with", WORDS: "all words",
              INITIALS: "initials", SUBSTRING: "contains", NEAR: "close spelling"}

#: Below this a near miss is noise. Tuned conservatively: a false hit in a
#: search box costs a glance, but a list padded with look-alikes costs trust.
NEAR_CUTOFF = 0.82

#: Queries shorter than this do not get near-miss matching; two letters are
#: close to everything.
NEAR_MIN_LENGTH = 4


def _fold(text: str) -> str:
    return " ".join(_WORD.findall((text or "").casefold()))


def _similarity(a: str, b: str) -> float:
    try:
        from rapidfuzz import fuzz
        return fuzz.ratio(a, b) / 100.0
    except ImportError:
        return SequenceMatcher(None, a, b).ratio()


def _tier(query: str, words: list[str], name: str) -> tuple[int, float]:
    """How well `name` answers `query`, as `(tier, closeness within it)`."""
    folded = _fold(name)
    if not folded:
        return 0, 0.0
    if folded == query or naive_key(name) == naive_key(query) != "":
        return EXACT, 1.0
    # Shorter names first within a tier: "Acme" before "Acme Holdings Group".
    brevity = len(query) / max(len(folded), 1)
    if folded.startswith(query):
        return PREFIX, brevity
    name_words = folded.split()
    if words and all(any(nw.startswith(w) for nw in name_words) for w in words):
        return WORDS, brevity
    # "hse" for Health Service Executive: how people actually write bodies they
    # name often. Two letters is already a lot of look-alikes, so three or more.
    if len(query) >= 3 and " " not in query and len(name_words) >= 3 \
            and "".join(w[0] for w in name_words) == query:
        return INITIALS, 1.0
    if query in folded:
        return SUBSTRING, brevity
    if len(query) >= NEAR_MIN_LENGTH:
        # Whole-name, then the best single word: "Ardmoer" against
        # "Ardmore Digital Ltd" is a typo in one word, not a bad whole match.
        best = max([_similarity(query, folded)]
                   + [_similarity(query, nw) for nw in name_words])
        if best >= NEAR_CUTOFF:
            return NEAR, best
    return 0, 0.0


def names_by_page(store: Store) -> dict[str, dict]:
    """Every live page with the names it has been written under."""
    pages = {
        row["entity_id"]: {**row, "aliases": set(), "n_mentions": 0}
        for row in store.query(
            "SELECT entity_id, type_id, canonical_name, status FROM entities "
            "WHERE merged_into IS NULL AND status != 'rejected'")}
    for row in store.query(
            "SELECT COALESCE(e.merged_into, e.entity_id) AS entity_id, "
            "COUNT(*) AS n FROM entity_mentions m "
            "JOIN entities e ON e.entity_id = m.entity_id "
            "WHERE m.unlinked_at IS NULL GROUP BY 1"):
        if row["entity_id"] in pages:
            pages[row["entity_id"]]["n_mentions"] = row["n"]
    for _type_id, table in entities_mod._named_tables(store):
        # A merged page's mentions still carry the names it was merged from.
        for row in store.query(
                f'SELECT COALESCE(e.merged_into, e.entity_id) AS entity_id, '
                f't.name AS name FROM entity_mentions m '
                f'JOIN entities e ON e.entity_id = m.entity_id '
                f'JOIN "{table}" t ON t.instance_id = m.instance_id '
                f'WHERE m.unlinked_at IS NULL AND t.name IS NOT NULL'):
            page = pages.get(row["entity_id"])
            if page and row["name"] != page["canonical_name"]:
                page["aliases"].add(row["name"])
    return pages


def find_pages(store: Store, query: str, viewer=None, limit: int = 10,
               type_id: str | None = None) -> dict:
    """Pages matching `query`, best first, each saying why it matched."""
    query = _fold(query)
    if not query:
        return {"query": "", "hits": [], "total": 0}
    words = query.split()

    scored = []
    for page in names_by_page(store).values():
        if type_id and page["type_id"] != type_id:
            continue
        best = (0, 0.0, page["canonical_name"])
        for name in [page["canonical_name"], *sorted(page["aliases"])]:
            tier, closeness = _tier(query, words, name)
            if (tier, closeness) > best[:2]:
                best = (tier, closeness, name)
        if best[0]:
            scored.append((best, page))

    # Best tier, then closeness; then pages that are better evidenced; then a
    # stable alphabetical order so two runs list the same thing.
    scored.sort(key=lambda s: (-s[0][0], -s[0][1], -s[1]["n_mentions"],
                               s[1]["canonical_name"].casefold()))
    hits = []
    total = 0
    for (tier, _closeness, name), page in scored:
        if viewer is not None and not viewer.sees_entity(page["entity_id"]):
            continue
        total += 1
        if len(hits) < limit:
            hits.append({
                "entity_id": page["entity_id"],
                "canonical_name": page["canonical_name"],
                "type_id": page["type_id"],
                "status": page["status"],
                "n_mentions": page["n_mentions"],
                "match": TIER_NAMES[tier],
                # Only when the hit came through another name; saying "matched
                # on Ardmore Digital Ltd" under a page of that name is noise.
                "matched": name if name != page["canonical_name"] else None,
            })
    return {"query": query, "hits": hits, "total": total}
