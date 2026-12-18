← [Back to index](index.md)

# Where documents were found

`documents` is unique on the file's SHA-256, so one contract is one row. A
`document_sources` row records each place a copy turned up: path, modification
time and the `ingests` run it came in with. A duplicate adds a source instead of
returning "duplicate" and leaving nothing.

- **Paths are labels.** Relative to the ingested folder, starting with its name
  (`contracts/Legal/a.pdf`), never absolute. Cleaned to NFC plain segments (no
  `..`, no leading `/`, no NUL) and never joined to a filesystem path.
- **Folders are derived.** Split the stored paths and count, over the documents
  the reader may see. There is no tree to edit: no move, rename or trash, and no
  folder permission beside `auth.can()`. Organising is for domains.
- **Redaction deletes a document's sources**; a later copy does not restore them.
  The history row for a found copy holds the run id, not the path.
- **Upgrading** gives each existing document one `migrated` source from its
  filename. The folder it was in was not kept.
- **Writes are durable.** Originals are written to a temp file, fsynced and
  renamed to their hash name, so a crash leaves no partial file under it.

Not done: a `supersedes` link between versions of a document. See [Superseded documents](supersedes.md).
