# Research Library

Research Library is a local MCP server for searching books and papers and reading excerpts.
The tool names, parameters, messages, and documentation are in English. Source text stays in its
original language.

## Setup

Run `uv sync --locked` in this directory with Python 3.12 or newer. Put your PDF, EPUB, Markdown, or UTF-8 text files in
`collection/`. Subfolders are supported. Give files descriptive names so agents can find them.

The MCP command is `.venv/bin/python` with `server.py` as its only argument. Use absolute paths for
both in your client's configuration. For Codex, run this from the project directory.

```sh
codex mcp add research-library -- "$PWD/.venv/bin/python" "$PWD/server.py"
```

| Tool | Example |
| --- | --- |
| `search_works` | `{"query":"asset pricing","kind":"paper"}` |
| `search_works` on the collection only | `{"query":"market history","include_online":false}` |
| `read_passages` | `{"work_id":"arxiv:1706.03762","query":"attention","limit":3}` |

Pass the `id` from a search result as `work_id`. To continue reading, pass `next_start` as `start`.
The excerpts include page numbers, EPUB chapters, or PMC text offsets when available.

## Sources and storage

- Local matches are returned without network requests. If the collection has no match, online search
  uses OpenAlex and, for books, the OAPEN, DOAB, and Project Gutenberg catalogs.
- `read_passages` retrieves public full text from arXiv, PMC BioC, OAPEN and DOAB bitstreams, and
  the Project Gutenberg mirror. For other publishers it returns the source link so you can add an
  authorized copy to the collection.
- `.cache/` shares downloads between agents on the same machine. Book catalogs refresh after seven
  days, with the previous copy available when a refresh fails. The first book search downloads the
  catalogs and can take longer.
- Optional environment variables are `OPENALEX_API_KEY` for the OpenAlex free account allowance,
  `UNPAYWALL_EMAIL` for a DOI-based open-copy lookup, `RESEARCH_LIBRARY_DIR` for a shared collection
  path, and `RESEARCH_LIBRARY_CACHE` for a shared cache path. Set them in the environment that
  launches the MCP server. The server can start with none of these set.
- Text extraction requires selectable text in PDFs. Apply OCR before adding scanned PDFs if you need
  passage retrieval. Files served only by a publisher can be added to the collection manually.
- The Git repository contains the software and synthetic test fixtures. Keep your collection, cache,
  and API credentials outside version control. Follow each source's license when storing or sharing
  documents or excerpts.

## Checks

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/ruff check .
.venv/bin/mypy documents.py sources.py library.py server.py
```
