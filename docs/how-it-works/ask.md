# Ask

You ask questions in a normal Claude chat. The answers come from your library, and every claim links to the paper
note it came from.

```mermaid
sequenceDiagram
    participant You
    participant Claude as Claude app<br/>(ask-library skill)
    participant MCP as zotwise mcp
    participant DB as corpus.sqlite,<br/>notes, PDFs
    You->>Claude: What do my papers say about X?
    Claude->>MCP: schema(), search(), sql()
    MCP->>DB: read only
    DB-->>MCP: rows, each with a cite link
    Claude->>MCP: paper(), concept(), pdf_pages()
    MCP-->>Claude: notes and pages, each with a cite link
    Claude-->>You: Answer, every library claim<br/>linked to its note
```

## The tool server

`zotwise mcp` is a stdio [MCP](https://modelcontextprotocol.io) server. `zotwise mcp --print-config` prints the
block to paste into the Claude desktop app's MCP configuration:

```json
{"mcpServers": {"zotwise": {"command": "/path/to/uv",
  "args": ["run", "--directory", "/path/to/zotwise", "zotwise", "mcp"]}}}
```

| Tool | What it returns |
|---|---|
| `schema` | A guide to the corpus database, then its live tables, values and row counts |
| `sql` | One SELECT or WITH statement, at most 200 rows and 5 seconds |
| `search` | Full-text search over papers, concept summaries or both; with both, up to 20 papers and 10 concepts, each kind ranked on its own |
| `paper` | A rendered paper note, with its link and cite string |
| `concept` | A rendered concept page; aliases resolve to the concept. A concept with very many papers lists as many cites as fit in part 1 and names the `sql` call that lists the rest |
| `related` | A paper's related papers with their reasons |
| `citing_lineage` | What a paper cites in the library, or what cites it |
| `outside_citations` | Works your papers cite that the library lacks, most cited first (asks OpenAlex) |
| `pdf_pages` | Up to five pages of an extracted paper's PDF, for detail a note lacks; in parts (`part`), like `paper` and `concept`, when the text is long |
| `unextracted` | Papers in Zotero not yet extracted, by metadata, with the command to extract them |
| `save_answer` | Saves an answer as a new note in the answers folder; never overwrites |

Everything is read-only except `save_answer`, which only creates new notes, and `outside_citations`, which caches
OpenAlex lookups. SQL is read-only three times over: the file is opened read-only, the connection is set to
query-only, and an authorizer allows only reads. Every call is logged by tool, arguments, row count and time,
never by result.

## Citations the model cannot invent

Each tool returns a `cite` field: a ready-made Obsidian link to the paper's note. The server's instructions and the
`ask-library` skill both say to copy it, never to compose a link. The skill also requires:

- every claim from the library cites its paper with the exact cite string, with "PDF p. N" in the label when a
  page was read;
- general knowledge, when used, is labelled "Background (not from your library)";
- the answer ends with a short trace of what was looked up.

## The evaluation

`zotwise ask eval` asks a fixed set of 20 questions headless (value lookups, comparisons, lineage, concept,
aggregation, gaps, papers outside the library, unextracted papers, PDF pages, a follow-up, a question the library
cannot answer, and five with a partly false premise), each with an answer key. Code checks every answer:

- the skill was used;
- every note link is a cite string a tool actually returned (otherwise it counts as invented), and none is
  relabelled;
- web links point only to DOIs the outside-citations tool returned;
- the papers the key requires are cited;
- the answer has its trace line and no em dashes.

The facts themselves are then graded by reading each answer against its key. See
[Findings](../findings.md#ask-evaluation) for the latest run.
