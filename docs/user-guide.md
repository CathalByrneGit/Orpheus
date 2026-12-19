# User guide

## 1. Add a document

Orpheus opens on your documents. Choose a file and press **Add and extract**.
PDF, docx and plain text work as they are. **Options** has the model, the
engine, and the switch that allows a cloud model for this one document.

![The documents page](images/app-documents.png)

Add several files, or a whole folder, under **Add several files or a folder**. Name a
folder to file them in; adding from different places with the same name collects them
in one. A document's page has **Move or delete**: move files it under another folder
(the old place stays as history), and delete works only if nothing has been read from
it or decided on. Otherwise use Redact.

## 2. Check what it found

Open the document. The text is on the left and the facts are on the right.
Opening a fact highlights the sentence it was read from.

![Reviewing a document](images/app-document.png)

For each fact:

- It's right: press **Confirm**.
- A value is wrong: fix it (or clear it) and press **Save & confirm**.
- It shouldn't be there: press **Reject**.

The next unchecked fact opens by itself. Nothing is deleted: the original value
and who changed it stay in the history.

## 3. Or work through the queue

**Review** shows one fact at a time across all documents, most useful first.

| Key | Does |
|---|---|
| `c` | confirm |
| `a` | amend, then `Enter` to save or `Esc` to cancel |
| `r` | reject |
| `s` / `b` | skip / back |
| `o` | open the document |

![The review queue](images/app-review.png)

## 4. Look across documents

**Wiki** has a page per company, person or contract, listing every source for
it. Pages are proposed by matching names, so confirm a page before relying on
it. Where two documents disagree, both values are shown.

![The wiki](images/app-wiki.png)

**Calendar** lists what expires, renews or falls due.

## 5. Everything else

Under **More**:

| | |
|---|---|
| Network, Map | How companies, people and contracts connect |
| Questions | Connections that might be worth a look. Not findings |
| Lint | Places the store may be misleading: missing quotations, unrecorded conflicts |
| Domains | Business areas, and who decides on their pages. Once a domain has a curator, only they confirm, reject, rename or merge its pages; everyone can still read and propose |
| Folders | Where each file was found. `orpheus ingest <dir>` records every file's path relative to that folder, and an identical file found elsewhere adds a location to the existing document instead of being dropped. Browse by folder on Documents; a document's page lists every location. Redacting a document deletes its paths |
| Insights | How much of each domain is checked, how long pages have waited, domains with no curator, documents not yet extracted. Administrators also see searches that found nothing, counted by what was typed and never by who typed it |
| Gaps | Questions the wiki could not answer. An administrator tracks a missed search from Insights and routes it to a domain; that domain's curators answer it (naming a page or writing a note) or dismiss it with a reason. Nothing becomes a gap by itself |
| Scanned pages | `pip install -e '.[ocr]'` then `orpheus ocr setup` lets Orpheus read pages that have no text layer, on a CPU. A fact from a scanned page has **See it on the scan**, which outlines its quotation on the page image. See [Scanned pages](notes/ocr.md) |
| Large maps | Above about 1,500 pages the map is drawn on a WebGL canvas (Sigma) instead of SVG: same data and filters, no dragging of single nodes, a pale line instead of a dashed one for a relation nobody has confirmed. Add `?renderer=svg` or `?renderer=sigma` to the address to choose |
| Agents (MCP) | `orpheus mcp` lets Claude Desktop, Claude Code or a script search and read the wiki, suggest a page, and report a page that is wrong. A suggested page arrives unconfirmed in its domain's queue and a report appears under Gaps; the agent cannot confirm, edit or delete anything. See [MCP](notes/mcp.md) |
| Registers | Reference lists (e.g. a companies register) used to match organisations. Administrators add one from a CSV; it stays staged until promoted |
| Data | The raw tables, in Datasette |

Longer worked examples on two real corpora are in the
[case studies](notes/case-studies.md) (screenshots there show the older UI).

## Search

Press `/` or use the box in the top bar. It finds wiki pages, file names and
words inside documents you can see.

## Review and Items

**Review** is the one queue for everything suggested from any document: each card has
**Record**, **Amend** and **Not worth it** buttons (or `c`, `a`, `r`; `s` skips, `b` goes
back, `o` opens the document). Recording decides it. **Items** lists what has been
recorded, one row per name, filtered by type, status or search and paged. Open a row to
see each mention with its quote, then rename (renaming to an existing name merges),
remove one mention, or remove them all. Nothing is deleted; it stays in the history.

## Ontology

The **Ontology** tab has three panes: the **current** ontology, what is **proposed**,
and **Survey**. Accepting an item is enough: accepted types, fields and links become
the active ontology straight away. (An ontology someone installed on purpose is never
replaced by accepting; Survey offers a separate, ticked replace.) To add something
yourself, select words in a document or on **Process page by page**: say whether it is
an item of an existing type (a Person), or propose a new field, link or type.

The **Assistant** button (bottom right) lists commands for the page you are on. They
work without a model. With a chat model set, ask there and it opens the chat.

## Settings

Administrators only. The **Use AI** box turns models on or off. The model for reading
documents (`orpheus`) and for the chat (`agent`) is chosen at `/-/llm`, where a job's
own pick wins over the page's default model; Settings shows what is set. A `llama-server/` model (enable it at `/-/llama-server`; llama.cpp
starts on first use) runs on this machine. Any other model is **off-premise**:
its provider receives the document text. Settings shows which it is. For an
off-premise model it asks whether text may leave the machine (off by default),
and Add a document then shows a warning and a tick to send each document.
Nothing is sent without both. With no model chosen, only rules run, and the
command line extracts by rules or by environment variables. AI on a local model
needs Datasette. For a server you run yourself, set `base_url` on
`datasette-llama-server` in `datasette.yml`.

## Cloud model keys

Keys for cloud models (OpenRouter, OpenAI and the rest of the `llm` plugins) are
entered at `/-/secrets`, under the name `<PROVIDER>_API_KEY`, and are encrypted
with the key in `secrets.key` beside `datasette.yml`. Orpheus's cloud extraction
uses them, but only after the Settings choice and the per-document tick allow the
call. `ORPHEUS_CLOUD_API_KEY` in the environment overrides a stored key. The
command line has no Datasette: it reads the environment or `llm keys set`.

To keep OpenRouter calls in a region, set `cloud_provider_routing` (or
`ORPHEUS_CLOUD_PROVIDER_ROUTING`) to `{"only": ["mistral/eu"], "allow_fallbacks": false}`.
Without it OpenRouter picks the provider. The setting is applied by the `llm` and
`chat` engines with an OpenRouter model, and any other engine or endpoint refuses
to run while it is set. It is written on each audit row.

## Chat

Install with `pip install -e '.[agent]'`. Once a chat model is chosen,
use **Assistant** (bottom right) and ask; it opens the chat knowing which page you are on. The chat
uses that same model. It can read, and it asks you before it records anything.

The chat page is the general Datasette agent: ask questions across
all the tables and it writes and runs read-only SQL. Administrators only.

## Plugins

`pip install -e '.[agent,plugins]'` adds:

- **Charts** at the top of any table or query page.
- **Apps** (`/-/apps`): small dashboards built by hand or by the chat. An app sees what the person viewing it may see.
- **Local model server** (`/-/llama-server`): download and manage llama.cpp models.
- **Secrets** (`/-/secrets`): encrypted API keys. Needs an [encryption key](https://github.com/datasette/datasette-secrets).
- **Bluesky sign-in** (`/-/atproto`): lets in only the DIDs listed under
  `bluesky_allow` in the `orpheus-datasette` plugin config.

Start Datasette with `--internal data/internal.db`, or apps and chat history are
lost on restart (`orpheus serve` does this).
