import csv
import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from html import unescape
from itertools import islice, zip_longest
from pathlib import Path
from textwrap import wrap
from typing import Literal, TypedDict
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from pypdf.errors import PyPdfError

from documents import SUPPORTED_FILES, file_title, gutenberg_text, sections
from extra_sources import EXTRA_SOURCES, extra_document_suffix, find_works, source_work
from ingestion import (
    DOCUMENT_TYPES,
    DocumentStore,
    SectionList,
    atomic_write,
    bounded_file,
    directory_at,
    document_type,
)
from sandbox import ExtractionError
from sources import (
    ANNA_BASE,
    ARXIV_ID,
    CATALOGS,
    DOI,
    Work,
    anna_identifier,
    book_pdf,
    fetch,
    fetch_catalog,
    openalex_url,
    openalex_work,
    pmc_sections,
    public_links,
    supported_target,
    validate_url,
    work,
)

Kind = Literal["all", "paper", "book"]
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, PyPdfError, BadZipFile, ParseError)
INVALID_ID = "Use an ID from search_works, an arXiv ID, a PMCID, or a DOI."


class SearchResult(TypedDict):
    works: list[Work]
    source_errors: list[str]
    fallback_links: list[str]


class Passage(TypedDict):
    number: int
    location: str
    text: str


class Handoff(TypedDict):
    url: str
    directory: str
    formats: list[str]
    expected_md5: str


class ReadResult(TypedDict):
    work: Work
    passages: list[Passage]
    next_start: int | None
    links: list[str]
    message: str
    handoff: Handoff | None


def words(value: str) -> set[str]:
    normalized = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(character for character in normalized if not unicodedata.combining(character))
    return set(re.findall(r"[^\W_]+", plain))


def result(
    item: Work,
    contents: Iterable[tuple[str, str]],
    query: str,
    start: int,
    limit: int,
    links: list[str] | None = None,
) -> ReadResult:
    sought = words(query)
    chunks = (
        (location, passage)
        for location, text in contents
        for passage in wrap(" ".join(text.split()), width=1200, break_on_hyphens=False)
    )
    matching: Iterator[Passage] = (
        Passage(number=number, location=location[:240], text=text)
        for number, (location, text) in enumerate(chunks, 1)
        if number >= start and (not sought or sought <= words(text))
    )
    found = list(islice(matching, limit + 1))
    return ReadResult(
        work=item,
        passages=found[:limit],
        next_start=found[limit]["number"] if len(found) > limit else None,
        links=links or [],
        message="" if found else "No extractable passages match this request.",
        handoff=None,
    )


def catalog_work(source: str, row: dict[str, str]) -> Work:
    if source == "gutenberg":
        identifier = row["Text#"]
        return work(
            f"gutenberg:{identifier}",
            row["Title"],
            "Project Gutenberg",
            authors=row["Authors"],
            url=f"https://www.gutenberg.org/ebooks/{identifier}",
        )
    if source == "oapen":
        title = unescape(re.sub(r"<[^>]*>", "", row["dc.title"]))
        return work(
            f"oapen:{row['id']}",
            title,
            "OAPEN",
            authors=row["dc.contributor.author"].replace("||", "; "),
            url=row["dc.identifier.uri"],
            doi=row["oapen.identifier.doi"],
            isbn=row["oapen.relation.isbn"],
        )
    identifier = row["title_id"]
    return work(
        f"doab:{identifier}",
        row["publication_title"],
        "DOAB",
        authors=row["first_author"],
        url=row["title_url"],
        doi=row["doi_identifier"],
        isbn=row["online_identifier"] or row["print_identifier"],
    )


class Library:
    def __init__(self, collection: Path, cache: Path, imports: Path | None = None) -> None:
        self.collection = collection.resolve()
        self.cache = cache.resolve()
        self.imports = (imports or self.collection.parent / "imports").resolve()
        self.documents = DocumentStore(self.cache)

    def cache_file(self, url: str, catalog: bool = False) -> Path:
        key = hashlib.sha256(url.encode()).hexdigest()
        path = self.cache / key
        if path.is_file() and (not catalog or time.time() - path.stat().st_mtime < 7 * 86400):
            return path
        self.cache.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.cache, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            try:
                if catalog:
                    fetch_catalog(url, temporary.write)
                else:
                    temporary.write(fetch(url))
                temporary.close()
                temporary_path.replace(path)
            except (OSError, ValueError):
                if not catalog or not path.is_file():
                    raise
            finally:
                temporary_path.unlink(missing_ok=True)
        return path

    def cached(self, url: str) -> bytes:
        return self.cache_file(url).read_bytes()

    def local_path(self, identifier: str) -> Path:
        path = (self.collection / identifier).resolve()
        if (
            not path.is_relative_to(self.collection)
            or not path.is_file()
            or path.suffix.lower() not in SUPPORTED_FILES
        ):
            raise ValueError("The work is outside the collection or is not a supported file.")
        return path

    def catalog_rows(self, source: str) -> Iterator[tuple[Work, dict[str, str]]]:
        catalog = self.cache_file(CATALOGS[source], catalog=True)
        with catalog.open(encoding="utf-8-sig", newline="") as file:
            rows = csv.DictReader(file, delimiter="\t" if source == "doab" else ",")
            for row in rows:
                if source == "gutenberg" and row["Type"] != "Text":
                    continue
                if source == "oapen" and row["dc.type"] == "chapter":
                    continue
                item = catalog_work(source, row)
                if item["title"] and item["id"].split(":", 1)[1]:
                    yield item, row

    def search_source(self, source: str, query: str, kind: Kind, limit: int) -> list[Work]:
        if source in EXTRA_SOURCES:
            return find_works(source, query, kind, limit)
        if source == "openalex":
            doi = query.strip().removeprefix("doi:").removeprefix("https://doi.org/")
            if DOI.fullmatch(doi):
                record = self.openalex_record("https://doi.org/" + quote(doi, safe="/"))
                return [openalex_work(record)]
            filters = {
                "all": "",
                "paper": "type:article|preprint|review|conference-paper",
                "book": "type:book,open_access.is_oa:true",
            }
            parameters: dict[str, str | int] = {"search": query, "per_page": limit}
            if filters[kind]:
                parameters["filter"] = filters[kind]
            data = json.loads(fetch(openalex_url(**parameters)))
            return [openalex_work(record) for record in data["results"]]
        sought = words(query)
        isbn = re.sub(r"[-\s]", "", query).removeprefix("ISBN:").upper()
        matches = (
            item
            for item, _ in self.catalog_rows(source)
            if sought <= words(f"{item['title']} {item['authors']} {item['doi']} {item['isbn']}")
            or (
                re.fullmatch(r"(?:\d{13}|\d{9}[0-9X])", isbn)
                and isbn in re.sub(r"[- ]", "", item["isbn"]).upper()
            )
        )
        return list(islice(matches, limit))

    def openalex_record(self, identifier: str) -> dict[str, object]:
        record: dict[str, object] = json.loads(self.cached(openalex_url(f"/{identifier}")))
        return record

    def search(
        self,
        query: str,
        kind: Kind = "all",
        limit: int = 8,
        include_online: bool = True,
    ) -> SearchResult:
        sought = words(query)
        if not sought or len(query) > 300 or not 1 <= limit <= 25:
            raise ValueError("Use a query of up to 300 characters and a limit from 1 to 25.")
        local: list[Work] = []
        for path in sorted(self.collection.rglob("*")):
            if kind == "paper" and path.suffix.lower() == ".epub":
                continue
            if path.suffix.lower() not in SUPPORTED_FILES or not sought <= words(file_title(path)):
                continue
            identifier = path.relative_to(self.collection).as_posix()
            try:
                self.local_path(identifier)
            except (ValueError, OSError, RuntimeError):
                continue
            local.append(work(f"local:{identifier}", file_title(path), "Local collection"))
            if len(local) == limit:
                break
        if local or not include_online:
            return SearchResult(works=local, source_errors=[], fallback_links=[])

        sources = ["openalex", *EXTRA_SOURCES]
        if kind != "paper":
            sources.extend(CATALOGS)
        search_results = []
        errors = []
        with ThreadPoolExecutor(max_workers=len(sources)) as executor:
            futures = {
                source: executor.submit(self.search_source, source, query, kind, limit)
                for source in sources
            }
            for source, future in futures.items():
                try:
                    search_results.append(future.result())
                except (*READ_ERRORS, csv.Error) as error:
                    detail = f" (HTTP {error.code})" if isinstance(error, HTTPError) else ""
                    errors.append(f"{source}: the source could not be searched{detail}.")
        matches: dict[str, Work] = {}
        for group in zip_longest(*search_results):
            for item in group:
                if item is None:
                    continue
                key = (item["doi"] or item["isbn"] or item["title"]).casefold()
                key = key.removeprefix("https://doi.org/")
                previous = matches.get(key)
                if previous is None or (
                    previous["source"] == "OpenAlex" and item["source"] in {"OAPEN", "DOAB"}
                ):
                    matches[key] = item
        return SearchResult(
            works=list(islice(matches.values(), limit)),
            source_errors=errors,
            fallback_links=[f"{ANNA_BASE}/search?{urlencode({'q': query})}"],
        )

    def read_url(self, url: str, suffix: str) -> Iterable[tuple[str, str]]:
        cached = self.documents.get(url)
        if cached is not None:
            return cached
        return self.documents.ingest(fetch(url), suffix, key=url)

    def read_public_text(self, url: str, decode: Callable[[bytes], SectionList]) -> SectionList:
        cached = self.documents.get(url)
        if cached is not None:
            return cached
        contents = decode(fetch(url))
        self.documents.store_text(url, contents)
        return contents

    def read_anna(
        self,
        md5: str,
        query: str,
        start: int,
        limit: int,
        download_url: str,
    ) -> ReadResult:
        edition = f"{ANNA_BASE}/md5/{md5}"
        item = work(f"anna:{md5}", f"Anna’s Archive edition {md5}", "Anna’s Archive", url=edition)
        if download_url:
            if len(download_url) > 3000:
                raise ValueError("The direct download URL is too long.")
            validate_url(download_url)
        cached = self.documents.get(item["id"])
        if cached is not None:
            return result(item, cached, query, start, limit, [edition])

        directory = self.imports / md5
        self.imports.mkdir(mode=0o700, parents=True, exist_ok=True)
        with directory_at(self.imports, Path()) as imports_fd, suppress(FileExistsError):
            os.mkdir(md5, mode=0o700, dir_fd=imports_fd)
        pending = self.documents.root / "pending" / md5
        message = "Open the exact edition and place its PDF or EPUB in the import directory."
        with directory_at(self.imports, Path(md5)) as directory_fd:
            for name in sorted(os.listdir(directory_fd)):
                suffix = Path(name).suffix.lower()
                if suffix not in DOCUMENT_TYPES:
                    continue
                try:
                    text = self.documents.ingest(
                        bounded_file(name, directory_fd),
                        suffix,
                        item["id"],
                        md5,
                    )
                    pending.unlink(missing_ok=True)
                    return result(item, text, query, start, limit, [edition])
                except ExtractionError:
                    raise
                except (ValueError, OSError):
                    message = "The imported file does not match this edition or is not readable."

        try:
            retry_after = pending.stat().st_mtime + 600
        except FileNotFoundError:
            retry_after = 0
        if download_url or time.time() >= retry_after:
            # The free route may return a browser verification or a waiting page.
            target = download_url or f"{ANNA_BASE}/slow_download/{md5}/0/0"
            try:
                body = fetch(target)
                suffix = document_type(body)
                text = self.documents.ingest(body, suffix, item["id"], md5)
            except ExtractionError:
                raise
            except (ValueError, OSError):
                if not download_url:
                    atomic_write(pending, b"")
            else:
                pending.unlink(missing_ok=True)
                return result(item, text, query, start, limit, [edition])
        return ReadResult(
            work=item,
            passages=[],
            next_start=None,
            links=[edition],
            message=message,
            handoff=Handoff(
                url=edition,
                directory=str(directory),
                formats=["PDF", "EPUB"],
                expected_md5=md5,
            ),
        )

    def remote_document(self, work_id: str) -> tuple[Work, Iterable[tuple[str, str]]]:
        source, _, identifier = work_id.partition(":")
        if source == "arxiv" and ARXIV_ID.fullmatch(identifier):
            url = f"https://arxiv.org/abs/{identifier}"
            text = self.read_url(f"https://arxiv.org/pdf/{identifier}", ".pdf")
            return work(work_id, f"arXiv {identifier}", "arXiv", url=url), text
        if source == "pmc" and re.fullmatch(r"PMC\d+", identifier):
            url = f"https://pmc.ncbi.nlm.nih.gov/articles/{identifier}/"
            endpoint = f"https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_json/{identifier}/unicode"
            article = self.read_public_text(endpoint, pmc_sections)
            titles = (text for label, text in article if label.startswith("TITLE,"))
            title = next(titles, identifier)
            return work(work_id, title, "PubMed Central", url=url), article
        if source == "gutenberg" and re.fullmatch(r"[1-9]\d{0,7}", identifier):
            text = self.read_public_text(
                f"https://mirror.cs.odu.edu/gutenberg-epub/{identifier}/pg{identifier}.txt",
                lambda body: list(sections(gutenberg_text(body), ".txt")),
            )
            url = f"https://www.gutenberg.org/ebooks/{identifier}"
            item = work(work_id, f"Project Gutenberg #{identifier}", "Project Gutenberg", url=url)
            return item, text
        raise ValueError(INVALID_ID)

    def read(
        self,
        work_id: str,
        query: str = "",
        start: int = 1,
        limit: int = 5,
        download_url: str = "",
    ) -> ReadResult:
        if not 1 <= limit <= 20 or start < 1 or len(query) > 300 or len(work_id) > 600:
            raise ValueError(
                "Use a positive start, limit of 1 to 20, and query up to 300 characters."
            )
        anna = anna_identifier(work_id)
        if anna:
            return self.read_anna(anna, query, start, limit, download_url)
        if download_url:
            raise ValueError("A direct download URL requires an exact Anna’s Archive edition.")
        source, _, identifier = work_id.partition(":")
        doi = work_id.removeprefix("doi:").removeprefix("https://doi.org/")
        text: Iterable[tuple[str, str]]
        if source == "local":
            path = self.local_path(identifier)
            item = work(work_id, file_title(path), "Local collection")
            parent = path.parent.relative_to(self.collection)
            with directory_at(self.collection, parent) as directory_fd:
                body = bounded_file(path.name, directory_fd)
            suffix = path.suffix.lower()
            text = (
                self.documents.ingest(body, suffix)
                if suffix in DOCUMENT_TYPES
                else sections(body, suffix)
            )
            return result(item, text, query, start, limit)
        if source in {"arxiv", "pmc", "gutenberg"}:
            item, text = self.remote_document(work_id)
            return result(item, text, query, start, limit, [item["url"]])
        if source in EXTRA_SOURCES:
            item, links = source_work(work_id)
        elif source in {"oapen", "doab"}:
            matches = (entry for entry in self.catalog_rows(source) if entry[0]["id"] == work_id)
            entry = next(matches, None)
            if entry is None:
                raise ValueError("That book is not in the cached catalog.")
            item, row = entry
            links = [link for link in row.get("BITSTREAM_Download_URL", "").split("||") if link]
            if item["url"]:
                links.append(item["url"])
        elif (source == "openalex" and re.fullmatch(r"W\d+", identifier)) or DOI.fullmatch(doi):
            lookup = (
                identifier if source == "openalex" else "https://doi.org/" + quote(doi, safe="/")
            )
            try:
                record = self.openalex_record(lookup)
                item, links = openalex_work(record), public_links(record)
            except READ_ERRORS:
                if not DOI.fullmatch(doi):
                    raise
                item, links = work(f"doi:{doi}", doi, "DOI", url=lookup, doi=doi), []
        else:
            raise ValueError(INVALID_ID)

        checked: set[str] = set()
        passages = self.read_links(item, links, query, start, limit, checked)
        if passages is not None and passages["passages"]:
            return passages
        email = os.environ.get("UNPAYWALL_EMAIL")
        if email and DOI.fullmatch(item["doi"]):
            parameters = urlencode({"email": email})
            endpoint = f"https://api.unpaywall.org/v2/{quote(item['doi'], safe='/')}?{parameters}"
            try:
                record = json.loads(self.cached(endpoint))
                links.extend(
                    url for url in public_links(record, unpaywall=True) if url not in links
                )
            except READ_ERRORS:
                pass
            alternative = self.read_links(item, links, query, start, limit, checked)
            if alternative is not None and alternative["passages"]:
                return alternative
            passages = passages or alternative
        if passages is not None:
            return passages
        status = "Open the source link and add an authorized copy to the collection."
        return ReadResult(
            work=item,
            passages=[],
            next_start=None,
            links=links,
            handoff=None,
            message=(
                f"No readable copy was retrieved from the supported repositories. {status}"
                if links
                else "No open full-text link was found for this work."
            ),
        )

    def read_links(
        self,
        item: Work,
        links: list[str],
        query: str,
        start: int,
        limit: int,
        checked: set[str],
    ) -> ReadResult | None:
        empty: ReadResult | None = None
        for link in links:
            try:
                extra = None
                if item["id"].startswith(("internetarchive:", "worldbank:")):
                    extra = extra_document_suffix(link)
                target = link if extra else supported_target(link) or book_pdf(link)
                if target is None or target in checked:
                    continue
                checked.add(target)
                text: Iterable[tuple[str, str]]
                if extra == ".txt":
                    text = self.read_public_text(target, lambda body: list(sections(body, ".txt")))
                elif target.startswith("https://"):
                    text = self.read_url(target, extra or ".pdf")
                else:
                    _, text = self.remote_document(target)
                found = result(item, text, query, start, limit, [link])
                if found["passages"]:
                    return found
                empty = found
            except ExtractionError as error:
                empty = result(item, [], query, start, limit, [link])
                empty["message"] = str(error)
            except READ_ERRORS:
                continue
        return empty
