# User guide

## 1. Add a document

Orpheus opens on your documents. Choose a file and press **Add and extract**.
PDF, docx and plain text work as they are. **Options** has the model, the
engine, and the switch that allows a cloud model for this one document.

![The documents page](images/app-documents.png)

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
| Ontology | Propose fact types for a kind of document Orpheus doesn't know yet |
| Registers | Reference lists (e.g. a companies register) used to match organisations |
| Data | The raw tables, in Datasette |

Longer worked examples on two real corpora are in the
[case studies](notes/case-studies.md) (screenshots there show the older UI).

## Search

Press `/` or use the box in the top bar. It finds wiki pages, file names and
words inside documents you can see.

## Settings

Administrators only. Settings → **AI models** picks the model for reading
documents and for the chat (it saves to `/-/llm`, which lists every installed model
and is slow with OpenRouter; use Settings instead). A `llama-server/` model (enable it at `/-/llama-server`; llama.cpp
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

Install with `pip install -e '.[agent]'`. Once a local model is set in Settings,
open a document, choose **Process page by page**, and ask about the page. The chat
uses that same model. It can read, and it asks you before it records anything.

**Chat** in the top bar is the general Datasette agent: ask questions across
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
