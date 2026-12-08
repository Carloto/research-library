# Research Library

Research Library is a local MCP server for searching books and papers and reading excerpts.
The tool names, parameters, messages, and documentation are in English. Source text stays in its
original language.

## Setup

Run `uv sync --locked` in this directory with Python 3.12 or newer. Put your PDF, EPUB, Markdown, or
UTF-8 text files in `collection/`. Subfolders are supported. Give files descriptive names so agents
can find them.

PDF and EPUB extraction requires Linux, Bubblewrap 0.10 or newer with user namespaces, `prlimit` from util-linux,
and ClamAV with current signature files. On Ubuntu, the packages are `bubblewrap`, `util-linux`,
`clamav`, and `clamav-freshclam`. Keep the signature database up to date with FreshClam. The
server returns an error if the scanner or the sandbox cannot process a document.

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
| `read_passages` for an exact Anna’s Archive edition | `{"work_id":"https://annas-archive.gd/md5/<32-character-md5>"}` |

Pass the `id` from a search result as `work_id`. To continue reading, pass `next_start` as `start`.
The excerpts include page numbers, EPUB chapters, or PMC text offsets when available.

## Anna’s Archive handoff

Online `search_works` results include an Anna’s Archive search link under `fallback_links`.
Pass an exact edition URL or `anna:<md5>` to `read_passages`. The server tries the free download
route or an existing direct HTTPS `download_url` on a supported host. When the website requires
a browser, the response provides a `handoff` with the edition URL, expected MD5, and import directory.

Download the PDF or EPUB in your browser and place it in the displayed directory. Call
`read_passages` with the same work ID. The server matches the file to the edition by MD5, scans
and extracts it, and then shares the extracted text with other agents. The import directory is
under `imports/` by default. It retains files you place there.

## Sources and storage

- Local matches are returned without network requests. Online search uses OpenAlex, Internet Archive,
  World Bank Documents & Reports, Open Textbook Library, OAPEN, DOAB, and Project Gutenberg where
  applicable.
- `read_passages` retrieves public full text from arXiv, PMC BioC, OAPEN and DOAB bitstreams, and
  the Project Gutenberg mirror, as well as public downloadable files from Internet Archive and the
  World Bank. Sources that provide only publisher or lending pages return links for follow-up.
- The server scans and extracts PDFs and EPUBs in a read-only sandbox without network or home
  access. It caches their text by SHA-256. The combined text and quarantine budget is 2 GiB, with
  least-recently-used files evicted first. `collection/` and `imports/` are outside that eviction
  policy. Catalogs and small source references are stored separately. Book catalogs refresh after
  seven days and the first book search can take longer.
- Optional environment variables are `OPENALEX_API_KEY` for the OpenAlex free account allowance,
  `UNPAYWALL_EMAIL` for a DOI-based open-copy lookup, `RESEARCH_LIBRARY_DIR` for a shared collection
  path, `RESEARCH_LIBRARY_IMPORTS` for the handoff directory, and `RESEARCH_LIBRARY_CACHE` for a
  shared cache path. `RESEARCH_LIBRARY_CLAMSCAN`, `RESEARCH_LIBRARY_CLAMAV_DATABASE`,
  `RESEARCH_LIBRARY_CLAMAV_LIBDIR`, and `RESEARCH_LIBRARY_CLAMAV_CERTS` locate a non-system ClamAV
  installation. Set them in the environment that launches the MCP server.
- Text extraction requires selectable text in PDFs. Apply OCR before adding scanned PDFs if you need
  passage retrieval. Files served only by a publisher can be added to the collection manually.
- The Git repository contains the software and synthetic test fixtures. Keep your collection,
  imports, cache, and API credentials outside version control.

## Checks

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/ruff check .
.venv/bin/mypy .
```
