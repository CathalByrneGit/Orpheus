"""The controlled vocabularies, and the rubric every confidence is snapped onto.

Kept in its own module with no imports of its own, because everything else
depends on it and nothing it says depends on anything else.
"""

from __future__ import annotations

# The platform deliberately does not store arbitrary floats. Every confidence
# is one of five rubric levels, so "0.7" means the same thing to every reviewer
# rather than being an opaque model score.
CONFIDENCE = {
    "explicit": 1.0,     # stated verbatim in the document
    "named": 0.9,        # clearly named with its attributes listed
    "implied": 0.7,      # mentioned as a concept with structure implied
    "inferred": 0.5,     # inferred from surrounding context
    "speculative": 0.2,  # speculative
}

_LEVELS = sorted(CONFIDENCE.values())

SOURCES = ("ai_local", "ai_cloud", "human")
STATUSES = ("unconfirmed", "confirmed", "amended", "rejected")
REVIEWED_STATUSES = ("confirmed", "amended", "rejected")
EXCLUDED_STATUSES = ("rejected",)

# The other axis. `confidence` says how sure the machine is; `STATUSES` says
# whether a person has checked. Neither can express "two people checked, they
# disagree, and both are right" -- every value in both vocabularies resolves
# toward a single answer. TENSION_STATUSES is that missing axis.
#
# `accepted` is a terminal state on purpose. Most review vocabularies have no
# way to stop at "this conflict is real", so a reviewer's only exits are to
# pick a side or leave it looking unreviewed; both bury the finding.
TENSION_STATUSES = ("open", "accepted", "resolved", "withdrawn")
SETTLED_TENSIONS = ("resolved", "withdrawn")

# Where a tension came from. `SOURCES` plus `lint`, which is neither a model nor
# a person: the detector compares values that are already in the store and
# invents nothing, so calling it `ai_local` would overstate what it did.
TENSION_SOURCES = SOURCES + ("lint",)

# What kind of conflict. Deliberately about the *shape* of the disagreement
# rather than about contracts, so a bundle from another domain describes its
# own conflicts in the same four words.
TENSION_KINDS = (
    # Two sources give different values for the same property of one thing.
    "conflicting_value",
    # Both sources claim to govern the same question.
    "competing_authority",
    # One source can be read two ways and the readings differ materially.
    "ambiguous_wording",
    # Something is verifiably so and nothing explains why. The residual, and
    # the honest place for "this surprised me and I could not resolve it".
    "unexplained",
)

# What has happened to a proposal the companion made while somebody was
# reading. Deliberately not the instance vocabulary: `unconfirmed` means a
# machine wrote a row and nobody has checked it, and an offered suggestion is
# not a row yet. `dismissed` is kept rather than deleted, like a rejected
# instance, because it measures how good the suggestions are.
SUGGESTION_STATUSES = ("offered", "accepted", "dismissed")

# What a person decided about a question the corpus raised. `standing` is the
# load-bearing one: it is how somebody says *this is real and it stays on the
# list*, which is what separates a feature that informs a decision from one that
# only ever shows the same list again. `explained` is the ordinary outcome and
# is not a dismissal -- it records the innocent explanation so nobody has to
# rediscover it.
QUESTION_STATUSES = ("open", "explained", "standing", "dismissed")

#: What a person decided about an object type, property or link the machine
#: proposed for a corpus that has no ontology yet.
#:
#: `amended` is the one that carries the weight. A survey is good at noticing
#: that the same kind of thing keeps appearing and bad at naming it, so the
#: ordinary accepting move is "yes, but it is called this" -- and a vocabulary
#: with only accept and reject would record that as a rejection followed by a
#: type nobody proposed, losing the evidence that argued for it.
CANDIDATE_STATUSES = ("proposed", "accepted", "amended", "rejected")
SETTLED_CANDIDATES = ("accepted", "amended", "rejected")

#: What kinds of thing a survey can propose. Exactly the three shapes a bundle
#: has, and deliberately no more: anything the machine cannot express in these
#: is something a person writes into the bundle by hand.
CANDIDATE_KINDS = ("object_type", "property", "link_type")

#: What somebody can decide about two pages that might be one thing.
#:
#: Its own vocabulary rather than a reuse of the one above, because "dismissed"
#: would have to mean "these are two different companies" here and "this
#: question is not worth pursuing" there. `unsure` is a real answer and is
#: recorded: it says somebody looked, which the next reviewer needs to know.
RESOLUTION_STATUSES = ("same", "different", "unsure")
SETTLED_QUESTIONS = ("explained", "dismissed")

ACTIONS = ("view", "edit", "share", "delete")
SHARE_ROLES = ("viewer", "editor")
# Matches datasette-paper's three levels, which is not a coincidence: the same
# shape solves the same problem. Enforced by `auth.can()` on every Orpheus
# route; Datasette's own pages cannot enforce it row by row, and are guarded
# more coarsely by `exposure.py`.
VISIBILITY = ("private", "link-view", "link-edit")
CLOUD_POLICIES = ("disabled", "per_user", "org_allow")

# Every naive-matched corpus result carries this, so nothing downstream can
# mistake name matching for entity resolution.
NAIVE_RESOLUTION = "naive_unresolved"

# Columns the platform owns on every instance table. A bundle may not declare
# a property with one of these names -- it would collide with the review state.
RESERVED_PROPS = (
    "instance_id", "document_id", "source", "confidence", "status",
    "amended_by", "amended_at", "created_at",
)


def snap_confidence(score: float | None) -> float:
    """Snap an arbitrary score onto the rubric.

    Extraction backends return arbitrary floats, and storing those directly
    would quietly abandon the rubric. Snapping is **downward-biased**: a score
    is promoted to a level only when it is at least that level, so the pipeline
    never reports more certainty than the backend claimed. A missing score is
    treated as `inferred` rather than as the top of the scale.
    """
    if score is None:
        return CONFIDENCE["inferred"]
    try:
        value = float(score)
    except (TypeError, ValueError):
        return CONFIDENCE["inferred"]
    if value != value:  # NaN
        return CONFIDENCE["inferred"]
    value = max(0.0, min(1.0, value))
    eligible = [lvl for lvl in _LEVELS if lvl <= value + 1e-9]
    return max(eligible) if eligible else min(_LEVELS)


def confidence_label(value: float) -> str:
    """Name the rubric level, or `"unknown"` for anything off-rubric."""
    for name, level in CONFIDENCE.items():
        if abs(level - float(value)) < 1e-9:
            return name
    return "unknown"
