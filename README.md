# Orpheus

Point it at a folder of documents. Get back facts you can query, each linked to
the sentence it came from and marked with whether a person has checked it.

![A contract on the left, the facts read from it on the right](docs/images/app-document.png)

## What it does

- **Extracts** parties, dates, amounts and clauses, with the excerpt and page for each.
- **Review**: confirm, correct or reject each fact. Every decision is recorded in a hash-chained history.
- **Wiki**: one page per company or person, across all your documents, plus a graph of how they connect.
- **Calendar** of what expires, renews or falls due.
- **Flags** quotations that aren't in the source and documents that disagree.

It's one SQLite file with a Datasette UI on top. Models can run locally; cloud
models are opt-in per document.

## Try it

```bash
pip install -e '.[server,pdf]'

orpheus --db data/orpheus.sqlite init --admin "Ada"
datasette serve data/orpheus.sqlite \
  --metadata config/metadata.yml --config config/datasette.yml \
  --plugins-dir plugins --template-dir templates --port 8001 --root
```

Open the sign-in link Datasette prints and add a document.

Or `cd deploy && docker compose up -d` for the same thing plus Ollama.

> Don't serve the store with `--immutable`: it silently hides rows.
> [Why](docs/notes/deployment.md#the-wal-and-immutable-mode-trap).

## Docs

- [User guide](docs/user-guide.md): using the app
- [Developer guide](docs/developer-guide.md): setup, tests, how the code is laid out
- [Notes](docs/notes/index.md): design write-ups, API reference, deployment, corpus runs
