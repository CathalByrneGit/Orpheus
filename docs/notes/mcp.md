← [Back to index](index.md)

# MCP: Orpheus for agents elsewhere

`orpheus mcp` serves the wiki over the Model Context Protocol, so Claude Desktop,
Claude Code or a script can read it without being given the database.

```bash
pip install 'orpheus[mcp]'                       # optional; the core never imports it
datasette create-token agent-claude --secret "$SECRET"   # an identity of its own
ORPHEUS_MCP_TOKEN=dstok_... orpheus mcp --url http://127.0.0.1:8001
```

Claude Desktop / Claude Code config:

```json
{"mcpServers": {"orpheus": {
  "command": "orpheus", "args": ["mcp", "--url", "http://127.0.0.1:8001"],
  "env": {"ORPHEUS_MCP_TOKEN": "dstok_..."}}}}
```

The Datasette must be started with a fixed `--secret`, or its tokens stop
working at every restart.

## Tools

| Tool | |
|---|---|
| `orpheus_search` | pages by name, best-evidenced first, each with its [authority](authority.md) and why. A search that finds nothing is noted for [Insights](insights.md) |
| `orpheus_get_page` | one page with every source, review state and authority |
| `orpheus_connections` | what a page links to |
| `orpheus_propose_page` | suggest a page. Created **unconfirmed**, from a model, and waits in its domain's queue. If a visible page of that name exists it is returned instead |
| `orpheus_submit_feedback` | say a page is `wrong`, `outdated`, `missing` or `unclear`. Goes to that page's curators (Gaps), and changes nothing |

There is no tool to confirm, reject, edit, merge or delete. An agent reads,
suggests and complains; people decide.

## Why it is built this way

- **A client of the running Datasette, not a second writer.** Orpheus has one
  writer by design, so this process never opens the store. It calls
  `/-/orpheus/api/` as the token's actor, and the server decides what that actor
  may see and do. Nothing about permissions is repeated in the MCP code.
- **An identity per agent.** A page it proposed is attributed to that identity,
  and the token can be revoked without touching anyone else.
- **The token is read from the environment**, never the command line, where any
  user on the machine can read it with `ps`, and it only ever travels in a
  header.
- **Refusals are the same as absence.** An agent asking for a page it may not see
  gets the answer for a page that does not exist; proposing the name of a hidden
  page creates a new page rather than saying it already exists.
- **Feedback is not broadcast.** It goes to administrators and the curators of the
  page's domain only, and what was written is kept out of `edit_history`.
- **Optional.** Only `orpheus mcp` imports the SDK (`mcp>=2`). The tool functions
  are stdlib and are tested against the real API without it.

Not done: remote (HTTP) transport, which needs the server mounted inside
Datasette; resources and prompts; turning feedback into proposed edits.
