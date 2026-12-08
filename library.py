import csv
import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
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
from sources import (
    ARXIV_ID,
    CATALOGS,
    DOI,
    Work,
    book_pdf,
    fetch,
    fetch_catalog,
    openalex_url,
    openalex_work,
    pmc_sections,
    public_links,
    supported_target,
    work,
)

Kind = Literal["all", "paper", "book"]
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, PyPdfError, BadZipFile, ParseError)
INVALID_ID = "Use an ID from search_works, an arXiv ID, a PMCID, or a DOI."


class SearchResult(TypedDict):
    works: list[Work]
    source_errors: list[str]


class Passage(TypedDict):
    number: int
    location: str
    text: str


class ReadResult(TypedDict):
    work: Work
    passages: list[Passage]
    next_start: int | None
    links: list[str]
    message: str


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
        Passage(number=number, location=location, text=text)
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
    def __init__(self, collection: Path, cache: Path) -> None:
        self.collection = collection.resolve()
        self.cache = cache.resolve()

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
            return SearchResult(works=local, source_errors=[])

        sources = ["openalex"] if kind == "paper" else ["openalex", *CATALOGS]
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
        return SearchResult(works=list(islice(matches.values(), limit)), source_errors=errors)

    def remote_document(self, work_id: str) -> tuple[Work, Iterable[tuple[str, str]]]:
        source, _, identifier = work_id.partition(":")
        if source == "arxiv" and ARXIV_ID.fullmatch(identifier):
            url = f"https://arxiv.org/abs/{identifier}"
            data = self.cached(f"https://arxiv.org/pdf/{identifier}")
            return work(work_id, f"arXiv {identifier}", "arXiv", url=url), sections(data, ".pdf")
        if source == "pmc" and re.fullmatch(r"PMC\d+", identifier):
            url = f"https://pmc.ncbi.nlm.nih.gov/articles/{identifier}/"
            endpoint = f"https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_json/{identifier}/unicode"
            article = pmc_sections(self.cached(endpoint))
            titles = (text for label, text in article if label.startswith("TITLE,"))
            title = next(titles, identifier)
            return work(work_id, title, "PubMed Central", url=url), article
        if source == "gutenberg" and re.fullmatch(r"[1-9]\d{0,7}", identifier):
            data = self.cached(
                f"https://mirror.cs.odu.edu/gutenberg-epub/{identifier}/pg{identifier}.txt"
            )
            url = f"https://www.gutenberg.org/ebooks/{identifier}"
            item = work(work_id, f"Project Gutenberg #{identifier}", "Project Gutenberg", url=url)
            return item, sections(gutenberg_text(data), ".txt")
        raise ValueError(INVALID_ID)

    def read(self, work_id: str, query: str = "", start: int = 1, limit: int = 5) -> ReadResult:
        if not 1 <= limit <= 20 or start < 1 or len(query) > 300 or len(work_id) > 600:
            raise ValueError(
                "Use a positive start, limit of 1 to 20, and query up to 300 characters."
            )
        source, _, identifier = work_id.partition(":")
        doi = work_id.removeprefix("doi:").removeprefix("https://doi.org/")
        text: Iterable[tuple[str, str]]
        if source == "local":
            path = self.local_path(identifier)
            item = work(work_id, file_title(path), "Local collection")
            text = sections(path.read_bytes(), path.suffix.lower())
            return result(item, text, query, start, limit)
        if source in {"arxiv", "pmc", "gutenberg"}:
            item, text = self.remote_document(work_id)
            return result(item, text, query, start, limit, [item["url"]])
        if source in {"oapen", "doab"}:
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
                target = supported_target(link) or book_pdf(link)
                if target is None or target in checked:
                    continue
                checked.add(target)
                text: Iterable[tuple[str, str]]
                if target.startswith("https://"):
                    text = sections(self.cached(target), ".pdf")
                else:
                    _, text = self.remote_document(target)
                found = result(item, text, query, start, limit, [link])
                if found["passages"]:
                    return found
                empty = found
            except READ_ERRORS:
                continue
        return empty
