"""How much a page should be believed, for ranking what an agent reads first.

Databricks ranks with a learned score ("OntoRank"). This does not, for the
reason `corroboration.py` gives for not combining confidences: a number like
0.82 stops meaning anything a reviewer can state, and it hides what it is made
of. Authority here is an **ordered level with the reasons beside it**, so a
person -- or a model -- can see *why* one page outranks another and repeat that
reason rather than a score.

From most to least authoritative:

    curated       confirmed or amended, in a domain with named curators: a
                  person responsible for that area made the call
    confirmed     confirmed or amended by someone, in an area nobody owns
    corroborated  not yet confirmed, but more than one document says it
    single-source not yet confirmed, and one document's word is all there is
    unevidenced   not confirmed and resting on no document at all

**Disputed is a flag, not a level.** A page whose documents disagree is
still as decided as it was; what changes is that anyone relying on it must say
so. It sorts below undisputed pages of the same level and is always reported.

Relevance comes first. A weak match on an authoritative page must not beat the
page that was actually asked for, so results are banded by how well the *name*
matched (exact, then starts-with or all-words, then the rest) and ranked by
authority within a band. Ties go to the page with more confirmed evidence, then
alphabetically, so two runs list the same thing.

Counts are over live mentions, following merges, and every hit has already
passed `Reader.sees_entity`, which is all-or-nothing: if a page is visible,
everything it rests on is, so the counts say nothing the reader may not know.

This ranks; it does not decide. Nothing here changes a page's status, and an
unconfirmed page is never presented as confirmed because it ranks high.
"""

from __future__ import annotations

from . import find as find_mod
from .store import Store

LEVELS = ("curated", "confirmed", "corroborated", "single-source", "unevidenced")
_RANK = {name: len(LEVELS) - i for i, name in enumerate(LEVELS)}   # higher is better
DECIDED = ("confirmed", "amended")

#: Match bands. Authority orders pages *within* one.
_BAND = {"exact": 0, "starts with": 1, "all words": 1}


def authority_of(store: Store, entity_ids: list[str]) -> dict[str, dict]:
    """Level, reasons and the numbers behind them, for each page."""
    if not entity_ids:
        return {}
    marks = ",".join("?" * len(entity_ids))
    pages = {r["entity_id"]: r for r in store.query(
        f"SELECT entity_id, status FROM entities WHERE entity_id IN ({marks})",
        tuple(entity_ids))}

    evidence: dict[str, dict] = {}
    for row in store.query(
            "SELECT COALESCE(e.merged_into, e.entity_id) AS landed, "
            "COUNT(DISTINCT m.document_id) AS n_documents, "
            "SUM(CASE WHEN m.status IN ('confirmed', 'amended') THEN 1 ELSE 0 END) "
            "  AS n_checked, COUNT(*) AS n_mentions "
            "FROM entity_mentions m JOIN entities e ON e.entity_id = m.entity_id "
            "WHERE m.unlinked_at IS NULL "
            f"AND COALESCE(e.merged_into, e.entity_id) IN ({marks}) GROUP BY 1",
            tuple(entity_ids)):
        evidence[row["landed"]] = row

    disputed = {r["subject_id"]: r["n"] for r in store.query(
        "SELECT subject_id, COUNT(*) AS n FROM tensions "
        "WHERE scope = 'entity' AND status IN ('open', 'accepted') "
        f"AND subject_id IN ({marks}) GROUP BY subject_id", tuple(entity_ids))}

    from . import domains as domains_mod
    homes = {r["entity_id"]: r["domain_id"] for r in store.query(
        "SELECT entity_id, domain_id FROM (" + domains_mod._EFFECTIVE + ") "
        f"WHERE entity_id IN ({marks})", tuple(entity_ids))}
    domain_cache: dict[str, dict] = {}

    def domain(domain_id: str | None) -> dict | None:
        if not domain_id:
            return None
        if domain_id not in domain_cache:
            curators = domains_mod.curators_of(store, domain_id)
            found = domains_mod.get_domain(store, domain_id)
            domain_cache[domain_id] = {
                "domain": found["name"], "stewarded": bool(curators),
                "curators": [c["display_name"] for c in curators]}
        return domain_cache[domain_id]

    out = {}
    for entity_id in entity_ids:
        page = pages.get(entity_id)
        if page is None:
            continue
        seen = evidence.get(entity_id)
        n_documents = seen["n_documents"] if seen else 0
        n_checked = (seen["n_checked"] or 0) if seen else 0
        home = domain(homes.get(entity_id))
        decided = page["status"] in DECIDED
        reasons = []

        if decided and home and home["stewarded"]:
            level = "curated"
            who = ", ".join(home["curators"])
            reasons.append(f"{page['status']} in {home['domain']}, curated by {who}")
        elif decided:
            level = "confirmed"
            reasons.append(f"{page['status']} by a reviewer; no one is responsible "
                           "for its area")
        elif n_documents >= 2:
            level = "corroborated"
            reasons.append(f"not yet confirmed; {n_documents} documents say it")
        elif n_documents == 1:
            level = "single-source"
            reasons.append("not yet confirmed; one document is all there is")
        else:
            level = "unevidenced"
            reasons.append("not confirmed and not read from any document")

        n_disputes = disputed.get(entity_id, 0)
        if n_disputes:
            reasons.append(f"{n_disputes} standing "
                           f"{'conflict' if n_disputes == 1 else 'conflicts'} "
                           "between its documents")
        out[entity_id] = {
            "level": level, "rank": _RANK[level], "reasons": reasons,
            "n_documents": n_documents, "n_checked_mentions": n_checked,
            "disputed": bool(n_disputes),
            "domain": home["domain"] if home else None,
            "curators": home["curators"] if home else [],
        }
    return out


def ranked_pages(store: Store, query: str, viewer=None, limit: int = 10,
                 type_id: str | None = None) -> dict:
    """`find_pages`, with the best-evidenced pages first within each match band.

    The same shape as `find_pages`, with an `authority` block on each hit.
    """
    pool = find_mod.find_pages(store, query, viewer=viewer,
                               limit=max(50, limit), type_id=type_id)
    scores = authority_of(store, [h["entity_id"] for h in pool["hits"]])
    for hit in pool["hits"]:
        hit["authority"] = scores[hit["entity_id"]]

    pool["hits"].sort(key=lambda h: (
        _BAND.get(h["match"], 2),
        -h["authority"]["rank"],
        h["authority"]["disputed"],
        -h["authority"]["n_checked_mentions"],
        -h["authority"]["n_documents"],
        h["canonical_name"].casefold()))
    pool["hits"] = pool["hits"][:limit]
    pool["ranking"] = "authority"
    return pool
