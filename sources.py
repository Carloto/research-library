import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, BinaryIO, TypedDict
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_DOWNLOAD = 96 * 1024**2
MAX_CATALOG = 384 * 1024**2
ANNA_BASE = "https://annas-archive.gd"
ANNA_HOSTS = {"annas-archive.gd", "annas-archive.gl"}
MD5 = re.compile(r"[0-9a-f]{32}")
CATALOGS = {
    "gutenberg": "https://mirror.cs.odu.edu/gutenberg-epub/feeds/pg_catalog.csv",
    "oapen": "https://memo.oapen.org/file/oapen/OAPENLibrary.csv",
    "doab": "https://memo.doabooks.org/file/oapen/DOAB_KBART_books_with_download_url.tsv",
}
DOWNLOAD_HOSTS = {
    "api.openalex.org",
    "api.unpaywall.org",
    "arxiv.org",
    "www.ncbi.nlm.nih.gov",
    "www.gutenberg.org",
    "mirror.cs.odu.edu",
    "memo.oapen.org",
    "memo.doabooks.org",
    "library.oapen.org",
    "directory.doabooks.org",
    *ANNA_HOSTS,
    "archive.org",
    "search.worldbank.org",
    "documents.worldbank.org",
    "documents1.worldbank.org",
    "open.umn.edu",
}
DOI = re.compile(r"10\.\d{4,9}/[^\s?#]+", re.IGNORECASE)
ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?")


class Work(TypedDict):
    id: str
    title: str
    authors: str
    source: str
    url: str
    doi: str
    isbn: str


def work(
    work_id: str,
    title: str,
    source: str,
    *,
    authors: str = "",
    url: str = "",
    doi: str = "",
    isbn: str = "",
) -> Work:
    return Work(
        id=work_id, title=title, authors=authors, source=source, url=url, doi=doi, isbn=isbn
    )


def validate_url(url: str) -> None:
    if any(ord(character) < 32 or ord(character) == 127 for character in url):
        raise ValueError("The URL contains a control character.")
    target = urlsplit(url)
    archive_file = re.fullmatch(
        r"(?:ia|dn)\d+\.[a-z]{2}\.archive\.org", target.hostname or ""
    ) and re.match(r"/\d+/items/[^/]+/", target.path)
    if (
        target.scheme != "https"
        or (target.hostname not in DOWNLOAD_HOSTS and not archive_file)
        or target.username is not None
        or target.password is not None
        or target.port not in (None, 443)
    ):
        raise ValueError("The URL is outside the supported public sources.")


def anna_identifier(work_id: str) -> str:
    if work_id.startswith("anna:"):
        identifier = work_id.removeprefix("anna:").lower()
        if not MD5.fullmatch(identifier):
            raise ValueError("An Anna’s Archive work needs a 32-character MD5.")
        return identifier
    if work_id.startswith("https://"):
        target = urlsplit(work_id)
        if target.hostname in ANNA_HOSTS:
            validate_url(work_id)
            identifier = target.path.rstrip("/").removeprefix("/md5/").lower()
            if not MD5.fullmatch(identifier):
                raise ValueError("Use the Anna’s Archive link for an exact file edition.")
            return identifier
    return ""


class PublicRedirects(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@contextmanager
def open_source(url: str) -> Iterator[BinaryIO]:
    validate_url(url)
    request = Request(url, headers={"User-Agent": "ResearchLibrary/0.1"})
    with build_opener(PublicRedirects()).open(request, timeout=20) as response:
        if response.headers.get_content_type() == "text/html":
            raise ValueError("The source returned an HTML page instead of a data file.")
        yield response


def fetch(url: str) -> bytes:
    with open_source(url) as response:
        data = response.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("The source file exceeds the 96 MB download limit.")
    path = urlsplit(url).path
    if (
        path.endswith(".pdf") or path.startswith(("/pdf/", "/bitstream/"))
    ) and b"%PDF-" not in data[:1024]:
        raise ValueError("The source did not return a PDF.")
    if path.startswith(("/v2/", "/works", "/research/bionlp/")):
        json.loads(data)
    return data


def fetch_catalog(url: str, write: Callable[[bytes], int]) -> None:
    with open_source(url) as response:
        total = 0
        for block in iter(lambda: response.read(1024**2), b""):
            total += len(block)
            if total > MAX_CATALOG:
                raise ValueError("The catalog exceeds the 384 MB download limit.")
            write(block)


def openalex_url(path: str = "", /, **params: str | int) -> str:
    key = os.environ.get("OPENALEX_API_KEY")
    if key:
        params["api_key"] = key
    params["select"] = "id,title,authorships,doi,best_oa_location,locations"
    return f"https://api.openalex.org/works{path}?{urlencode(params)}"


def openalex_work(record: dict[str, Any]) -> Work:
    doi = (record.get("doi") or "").removeprefix("https://doi.org/")
    authors = ", ".join(
        entry["author"]["display_name"]
        for entry in (record.get("authorships") or [])
        if entry.get("author", {}).get("display_name")
    )
    return work(
        f"openalex:{record['id'].rsplit('/', 1)[-1]}",
        record.get("title") or "Untitled",
        "OpenAlex",
        authors=authors,
        url=record["id"],
        doi=doi,
    )


def public_links(record: dict[str, Any], *, unpaywall: bool = False) -> list[str]:
    unique: dict[str, None] = {}
    locations = record.get("oa_locations" if unpaywall else "locations") or []
    for location in [record.get("best_oa_location"), *locations]:
        if location and location.get("is_oa", unpaywall):
            for key in (
                "pdf_url",
                "url_for_pdf",
                "landing_page_url",
                "url_for_landing_page",
                "url",
            ):
                url = location.get(key)
                if isinstance(url, str):
                    try:
                        if urlsplit(url).scheme in {"http", "https"}:
                            unique[url] = None
                    except ValueError:
                        continue
    return list(unique)


def supported_target(url: str) -> str | None:
    source = urlsplit(url)
    if source.hostname in {"arxiv.org", "export.arxiv.org"}:
        match = re.fullmatch(r"/(?:abs|pdf)/(.+?)(?:\.pdf)?/?", source.path)
        if match and ARXIV_ID.fullmatch(match[1]):
            return f"arxiv:{match[1]}"
    if source.hostname in {"pmc.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov", "europepmc.org"}:
        match = re.search(r"(?:^|/)(PMC\d+)(?:/|$)", source.path)
        if match:
            return f"pmc:{match[1]}"
    return None


def book_pdf(url: str) -> str | None:
    source = urlsplit(url)
    if (
        source.scheme == "https"
        and source.hostname in {"library.oapen.org", "directory.doabooks.org"}
        and source.path.startswith("/bitstream/")
    ):
        return url
    return None


def pmc_sections(data: bytes) -> list[tuple[str, str]]:
    records = json.loads(data)
    return [
        (
            f"{part['infons'].get('section_type') or 'Article'}, offset {part['offset']}",
            part["text"],
        )
        for collection in records
        for document in collection["documents"]
        for part in document["passages"]
        if part.get("text")
    ]
