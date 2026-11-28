← [Back to index](index.md)

# What Datasette's own pages show

`auth.can()` decides what a person may do with a document, and every Orpheus
route asks it. Datasette's own pages never did.

That was tested rather than suspected. A signed-in person with no access to a
private document:

```
Orpheus API  /-/orpheus/api/documents/<id>        -> 403
SQL console  select name from instances_Company   -> 200   the extracted rows
table JSON   /orpheus/instances_Company.json      -> 200
row page     /orpheus/instances_Company/<id>      -> 200
canned query /orpheus/amendment_trail.json        -> 200   every amendment, every document
```

The same person, the same document, refused by one door and served by five. The
per-document rule lived in `auth.permission_sql()` as a comment in the generated
config, waiting for a plugin that was never written — and that plugin could not
have done what the comment said.

## Why it is not a row filter

The comment, and the docs around it, said a `permission_resources_sql` plugin
would enforce the rule row by row. It cannot. That hook yields
`(parent, child, allow, reason)`: databases, tables and queries. There is no row
in it, so it cannot say *this document and not that one*.

Datasette does have a row-level hook, `filters_from_request`. It is applied by
the **table view** and by nothing else:

| Door | `filters_from_request` applies? |
|---|---|
| table page, JSON, CSV | yes |
| a row's own page | **no** — it runs its own query by primary key |
| the SQL console | **no** |
| canned queries | **no** |

A filter on the table would have guarded the list and left
`/orpheus/instances_Company/<id>` open, and the ids are not secret — entity pages
list them. A guard with a door beside it is worse than no guard, because people
stop looking.

The first version of this fix was exactly that: a row filter, prototyped, and it
looked right until the row page was probed. The earlier claim in
[the ecosystem notes](datasette-ecosystem.md) — that this was "a small plugin"
with `datasette-paper` as "a worked example" — was written without checking what
the hook could express, and is corrected there.

## What is enforced instead

**Everything in the store's database is for administrators, except what is
named open.** Three actions are guarded — `view-table`, `view-query` and
`execute-sql` — with one deny at the database level and an allow beneath it for
each open name. Datasette resolves the more specific rule over the less
specific, so the allows survive the deny; that was checked against a real
Datasette, because the other reading (deny beats everything) would have closed
the wiki without anybody noticing.

| | |
|---|---|
| **Open by default** | nothing. `entities` was open until the wiki routes learned to filter; the raw table names private documents, so it is closed like the rest |
| **Open queries** | none. Every shipped query reads document-scoped rows or the audit trail |
| **Everything else** | administrators only, including tables added later |

**Default deny is the point.** The list is what is *open*, not what is closed. A
table added next year by a bundle, a migration or a plugin is closed until
somebody decides otherwise. The failure being fixed was exactly the opposite: a
table that is open until somebody remembers.

A test enumerates **every table in the database** and asserts a stranger gets a
403 for all of them but the open one. Not a list of the tables somebody
remembered — all of them, read from the store, FTS tables included, because
`document_pages_fts` holds the document text.

Disabling the guard fails 22 of the 33 tests, including every door above.

### Who is an administrator

The Orpheus `actors` row, with the provider's word taking precedence only when
it is explicit.

That is not what the `allow: {is_admin: 1}` blocks already in the generated
config test. Those read a key on the *Datasette* actor, which a provider that
says nothing about administrators never sets — so a person promoted inside
Orpheus was refused its own `actors` table. The hook resolves the person exactly
as a request does (it shares the identity reading), so two readings of *who is
this* cannot disagree about who is an administrator.

| | |
|---|---|
| `--root` | administrator |
| Orpheus row says admin, provider silent | administrator |
| provider says admin | administrator |
| Orpheus row says admin, provider says **no** | not an administrator: a demotion should not be one that does not take |
| signed in, no Orpheus row yet | not an administrator: fails closed |

The hook only ever **narrows**. For an administrator it returns nothing at all,
which leaves Datasette's own rules exactly as they were.

The lookup is a synchronous read-only connection of its own, because the hook is
synchronous and cannot await the database Datasette holds. That is stated
because the project's invariant is one *writer*: a `mode=ro` reader on a WAL
database cannot block a writer and cannot be one, and a test asserts it cannot
write. It costs about 0.7 ms a check, measured; answers are remembered for a
second, so a page that makes dozens of checks pays once, and a demotion lingers
for at most that second. Every failure — missing file, locked database, missing
table, no row — answers *not an administrator*.

## What it costs

Said as a test, because it would otherwise be discovered: **owning a document
does not open its raw table.** An owner or an editor is refused
`/orpheus/instances_Company.json` and served by the Orpheus pages, which filter
row by row. A reviewer who liked browsing their own documents' tables in the
raw Datasette view has lost that.

It is the price of closing every door at once, and it is smaller than it sounds:
the document page, the review queue, the wiki and the calendar are how
non-administrators work, and they enforce `auth.can()`. Raw tables were never
documented as a surface for them. The one thing that would give it back is a
row-level permission in Datasette itself, which does not exist.

## Opening something on purpose

```yaml
plugins:
  orpheus-datasette:
    open_tables:  [instance_index]
    open_queries: [rule_concept_precision]
```

A recorded decision in a file rather than a code change. Names are bound as
parameters, never interpolated.

Do not open a table that carries `document_id` unless you mean to publish it to
everyone signed in. `rule_concept_precision` and `extraction_accuracy_by_confidence`
are aggregates, which is why they are reasonable candidates; `amendment_trail`
returns every amendment payload in the store and is not.

## What this does not close

**Nothing in this list is a Datasette surface, but one used to be here.** The
wiki page, the entity list, tensions, the relation graph and reference cards are
our own routes, and they never asked `auth.can()` at all: a person refused a
private contract read its filename, document id, extracted properties and quoted
excerpt from `GET /entities/<id>`. That is closed, by the rule in
`orpheus/visibility.py`, and kept closed by `tests/test_route_sweep.py`, which
enumerates every GET route as a stranger.

**The rule is all or nothing.** A page, a tension or a relation is visible only
if *every* document it rests on is; otherwise it is the same 404 as one that does
not exist. The alternative, showing the page with the sources the reader may see
and counting the rest, would let a page look more settled than it is: the dispute
is the first thing a filter hides. The cost is stated: for a non-administrator
the wiki is sparser, because a page spanning documents that belong to different
people is visible only to somebody who may see all of them.

**The chat tools are held to the same rule.** They call core functions directly
and never went through `api.handle`, so none of its checks applied to them: a
person the API refused could ask the model for the same page, passage or
neighbourhood. Every tool in `plugins/orpheus_agent.py` now answers for the person
asking. The reading tools take a `Reader`; the tools that write check the same
permission the route does (`edit` on the document for `record` and `settle`,
administrator for the ontology, lint and register rejections). A person who cannot
be identified is treated as a stranger, not as an operator.
`GET /ontology/candidates` is administrator-only for the same reason as its
decisions: every candidate quotes the documents it was proposed from.

Two smaller things that remain, stated rather than hidden:

- `GET /graph/map` and `GET /graph/edges` return a `coverage` block of corpus-wide
  counts. They are aggregates with no content, but they are computed over every
  document, so a restricted reader's coverage describes a corpus larger than
  the one they can see.
- **Wiki writes are open to any signed-in person**, as the API reference says.
  A stranger could rename a page they can now no longer read; the entity-keyed
  writes now refuse a page the actor cannot see, but the wiki has no notion of
  who *may edit* a page they can see. That is a policy decision, not a patch.

**`disabled_at`.** The `actors` table has the column and nothing reads it, so a
disabled administrator is still an administrator on every door, including this
one. The guard deliberately does not honour it alone: stricter on one door than
on the others would be confusing, and the fix is to honour it everywhere.

**Another process.** `orpheus` run at a terminal opens the store directly and
asks nothing of any of this. That is the CLI's design — it is the operator — but
it means this guard is about Datasette's pages, not about the file.

## For anything that adds a door

`datasette-mcp` would put an `execute_sql` tool at `/-/mcp`. It would be governed
by `execute-sql`, so this guard covers it — but that is a reason to check, not to
assume, and the README of that plugin does not say how an MCP request is
authenticated. Add it only with a test beside the ones above that asks the same
question of its endpoint.

---

[← Back to index](index.md)
