← [Back to index](index.md)

# Authority

The agent's `orpheus_find_entity` used to match by substring and list pages
alphabetically, so a curated, confirmed page and one document's unconfirmed
say-so looked the same. Pages now come back best-evidenced first, each saying
why.

| Level | Meaning |
|---|---|
| `curated` | confirmed or amended, in a domain with named curators |
| `confirmed` | confirmed or amended; nobody owns the area |
| `corroborated` | not confirmed, but more than one document says it |
| `single-source` | not confirmed; one document is all there is |
| `unevidenced` | not confirmed and not read from any document |

`disputed` is a flag: the page has a standing conflict between its documents.
It sorts below undisputed pages of the same level and is always reported, and
the page keeps its level.

## Order

1. **How well the name matched**, in bands: exact, then starts-with or all-words,
   then the rest. A weak match on a well-evidenced page never beats the page
   that was asked for.
2. Authority level, then undisputed before disputed, then more checked
   mentions, then more documents, then alphabetical.

## Why not a score

Databricks ranks with a learned score. This gives a level and the reasons
instead: a reviewer can state what each level means, the agent can repeat the
reason, and a number that hides what it is made of invites the false precision
`corroboration.py` already refuses. Two mentions in one document are one source.

## Rules

- **A rank is not a confirmation.** The page's own `page_status` is returned
  beside it and the tool's `reading` tells the model to report it.
- **Reader-scoped.** Hits pass `Reader.sees_entity` first, which is
  all-or-nothing, so the counts say nothing the reader may not know.
- **It ranks; it does not decide.** Nothing here changes a page's status.
- Also available to any client as `GET /graph/find?rank=authority`.

Not done: freshness (how long since a page was last decided), and ranking pages
by what a question is about rather than by name.
