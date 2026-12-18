← [Back to index](index.md)

# Superseded documents (not built)

Written down so the next person does not have to rediscover it. See
[Sources](sources.md) for what already exists.

## The problem

`documents` is unique on the file's SHA-256. Edit a contract, re-save it, and the
new file has a different hash, so it arrives as an **unrelated document**. Orpheus
then treats the old and new versions as two independent sources, and four things
go wrong:

1. **False conflicts.** `tensions.detect_conflicts` compares the confirmed values
   across every mention of one entity. "Term: 24 months" in v1 and "Term: 36
   months" in v2 is the same clause being corrected, and it is raised as a
   disagreement between two documents. A reviewer then spends time on a conflict
   that is only history.
2. **Inflated corroboration.** `corroboration.py` counts documents that agree.
   v1 and v2 agreeing on a party's address is one source seen twice. The module
   already refuses to combine confidence because "six copies of one sentence is
   one source wearing six hats"; a version chain is the commonest way that
   happens, and nothing detects it.
3. **Wrong answers in `asof.py`.** `in_force_on` and `believed_at` read documents
   as equals. If v2 replaced v1 on 1 March, then on 1 June only v2 is in force,
   but v1's values are still returned as live.
4. **Stale pages.** An entity page keeps v1's mentions as current evidence next
   to v2's.

## What to build

A `supersedes` link: `document_supersessions(document_id, supersedes_id,
recorded_by, recorded_at, kind, effective_from)`, where `kind` is `revision` (same
document, new text), `amendment` (a separate instrument that changes it) or
`replacement` (withdrawn and reissued). Docbank models this as
`node_supersessions` plus effective windows, and the shape is right. Two ways to
fill it:

- **Proposed by the machine, decided by a person.** When a document arrives whose
  `original_path` already belongs to another document, or whose filename and
  first page are near-identical, propose the link into the review queue. Never
  apply it silently: a wrong link hides a real document from conflicts, which is
  the opposite of what this is for. The `document_sources` paths from Sources are
  the signal that makes the first case cheap.
- **Declared by a person** on the document page: "this replaces ...".

Corrections and unlinking go through `orpheus/review.py` into `edit_history`
like everything else. Review never deletes.

## What it changes

- **`detect_conflicts`:** a value from a superseded document is history, not one
  side of a disagreement. Compare only the head of each chain, and say so.
- **`corroboration`:** a chain counts as one source.
- **`asof.in_force_on`:** a document is in force from `effective_from`, and the
  one it supersedes stops then. This is the real prize and the reason to do it.
- **Entity pages and the graph:** show the head's evidence first and the older
  version as "earlier version", not as a second source.
- **Visibility:** a link between two documents must not reveal the older one to
  someone who cannot see it. Resolve through `visibility.Reader` like every
  other cross-document read.
- **Redaction:** removing a document must not leave a dangling link that names
  it. The head keeps standing; the chain shows a tombstone.

## Risks

- It touches four modules whose tests assert the current behaviour, so it needs
  its own change and a careful mutation check, as the curator gate got.
- Wrong links are worse than missing ones. Default to proposing.
- Amendments are the hard case: an amendment changes some clauses and leaves the
  rest of the parent in force, so it is *not* a replacement. That needs
  per-property reasoning, so start with `revision` and `replacement` only.

## Not needed

A version store, byte diffs, or revert. Each version is already its own
immutable document with its own original and hash. The link is the whole feature.
