import json
import re
from html import unescape
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import SplitResult, quote, unquote, urlencode, urlsplit

from sources import Work, fetch, work

EXTRA_SOURCES = {
    "internetarchive": "Internet Archive",
    "worldbank": "World Bank Documents & Reports",
    "opentextbook": "Open Textbook Library",
}
ARCHIVE = "https://archive.org"
ARCHIVE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
ARCHIVE_FORMATS = (".pdf", ".epub", ".txt")
WORLD_BANK = "https://search.worldbank.org/api/v3/wds"
WORLD_BANK_HOSTS = {"documents.worldbank.org", "documents1.worldbank.org"}
WORLD_BANK_PAPERS = (
    "Journal Article^Policy Research Working Paper^Working Paper^Staff Working Paper"
)
TEXTBOOKS = "https://open.umn.edu/opentextbooks/textbooks"
NUMERIC_ID = re.compile(r"[1-9][0-9]{0,19}")


def _record(url: str) -> dict[str, Any]:
    data = json.loads(fetch(url))
    if not isinstance(data, dict):
        raise ValueError("The catalog returned an unexpected response.")
    return data


def _text(value: object) -> str:
    return " ".join(unescape(value).split()) if isinstance(value, str) else ""


def _public_url(value: object) -> SplitResult | None:
    if not isinstance(value, str) or re.search(r"[\x00-\x20\x7f\\]|\s", value):
        return None
    try:
        target = urlsplit(value)
        if (
            target.scheme in {"http", "https"}
            and target.hostname
            and target.username is None
            and target.password is None
            and target.port in (None, 80 if target.scheme == "http" else 443)
        ):
            return target
    except ValueError:
        return None
    return None


def _safe_path(path: str) -> bool:
    return all(
        part not in {"", ".", ".."}
        and not any(character in part for character in "/\\%")
        and not any(ord(character) < 32 or ord(character) == 127 for character in part)
        for part in map(unquote, path.split("/"))
    )


def extra_document_suffix(url: str) -> str | None:
    target = _public_url(url)
    if target is None or target.scheme != "https" or target.query or target.fragment:
        return None
    path = target.path
    if not path.startswith("/") or not _safe_path(path[1:]):
        return None
    suffix = PurePosixPath(unquote(path)).suffix.lower()
    if (
        target.hostname == "archive.org"
        and suffix in ARCHIVE_FORMATS
        and re.fullmatch(rf"/download/{ARCHIVE_ID.pattern}/.+", path)
    ):
        return suffix
    if (
        target.hostname in WORLD_BANK_HOSTS
        and suffix == ".pdf"
        and re.fullmatch(r"/curated/[a-z-]+/[0-9]+/pdf/[^/]+", path)
    ):
        return suffix
    return None


def _archive_work(identifier: str, record: dict[str, Any]) -> Work:
    creators = record.get("creator")
    if isinstance(creators, list):
        creators = "; ".join(filter(None, map(_text, creators)))
    isbns = record.get("isbn")
    if isinstance(isbns, list):
        valid_isbns = [isbn for isbn in map(_text, isbns) if isbn]
        isbns = next((isbn for isbn in valid_isbns if len(isbn) == 13), next(iter(valid_isbns), ""))
    return work(
        f"internetarchive:{identifier}",
        _text(record.get("title")) or identifier,
        EXTRA_SOURCES["internetarchive"],
        authors=_text(creators),
        url=f"{ARCHIVE}/details/{identifier}",
        isbn=_text(isbns),
    )


def _archive_flag(value: object) -> bool:
    return bool(value) and str(value).strip().lower() not in {"false", "0"}


def _archive_links(identifier: str, data: dict[str, Any]) -> list[str]:
    restricted = "access-restricted-item"
    if any(
        _archive_flag(value)
        for value in (data.get("is_dark"), data.get(restricted), data["metadata"].get(restricted))
    ):
        return []
    links = []
    for entry in data.get("files") or []:
        filename = entry.get("name")
        if not isinstance(filename, str) or _archive_flag(entry.get("private")):
            continue
        format_name = _text(entry.get("format")).lower()
        if "encrypted" in format_name:
            continue
        link = f"{ARCHIVE}/download/{identifier}/{quote(filename)}"
        suffix = extra_document_suffix(link)
        if suffix:
            links.append((ARCHIVE_FORMATS.index(suffix), link))
    return [url for _, url in sorted(links)]


def _archive_search(query: str, limit: int) -> list[Work]:
    isbn = re.sub(r"[-\s]", "", query).upper().removeprefix("ISBN:")
    if re.fullmatch(r"(?:[0-9]{13}|[0-9]{9}[0-9X])", isbn):
        search = f'isbn:"{isbn}"'
    else:
        terms = " AND ".join(f'"{term}"' for term in re.findall(r"[^\W_]+", query))
        if not terms:
            return []
        search = f"(title:({terms}) OR creator:({terms}))"
    params = urlencode(
        {
            "q": f'mediatype:texts AND (format:PDF OR format:EPUB OR format:"DjVuTXT") '
            f"AND -access-restricted-item:true AND {search}",
            "fl[]": ["identifier", "title", "creator", "isbn"],
            "output": "json",
            "rows": limit,
        },
        doseq=True,
    )
    rows = _record(f"{ARCHIVE}/advancedsearch.php?{params}")["response"]["docs"]
    return [
        _archive_work(identifier, row)
        for row in rows[:limit]
        if isinstance(identifier := row.get("identifier"), str) and ARCHIVE_ID.fullmatch(identifier)
    ]


def _world_bank_url(value: object) -> str:
    target = _public_url(value)
    if target and target.hostname in WORLD_BANK_HOSTS:
        return target._replace(scheme="https", netloc=target.hostname).geturl()
    return ""


def _world_bank_rows(**parameters: str | int) -> dict[str, Any]:
    query = urlencode({"format": "json", "fl": "id,display_title,url,pdfurl,authr", **parameters})
    return _record(f"{WORLD_BANK}?{query}").get("documents") or {}


def _world_bank_work(row: dict[str, Any]) -> Work:
    authors = (_text(author.get("author")) for author in (row.get("authors") or {}).values())
    return work(
        f"worldbank:{row['id']}",
        _text(row.get("display_title")) or str(row["id"]),
        EXTRA_SOURCES["worldbank"],
        authors="; ".join(filter(None, authors)),
        url=_world_bank_url(row.get("url")),
    )


def _textbook_work(row: dict[str, Any]) -> Work:
    identifier = row["id"]
    title = ", ".join(filter(None, (_text(row.get(key)) for key in ("title", "volume"))))
    authors = []
    for person in row.get("contributors") or []:
        if person.get("contribution") == "Author":
            names = (_text(person.get(part)) for part in ("first_name", "middle_name", "last_name"))
            authors.append(" ".join(filter(None, names)))
    url = _public_url(row.get("url"))
    return work(
        f"opentextbook:{identifier}",
        title or str(identifier),
        EXTRA_SOURCES["opentextbook"],
        authors="; ".join(filter(None, authors)),
        url=url.geturl() if url and url.hostname == "open.umn.edu" else f"{TEXTBOOKS}/{identifier}",
        isbn=_text(row.get("isbn13")) or _text(row.get("isbn10")),
    )


def find_works(source: str, query: str, kind: str, limit: int) -> list[Work]:
    if source == "internetarchive":
        return _archive_search(query, limit) if kind != "paper" else []
    if source == "worldbank":
        if kind == "book":
            return []
        filters = {"docty_exact": WORLD_BANK_PAPERS} if kind == "paper" else {}
        rows = _world_bank_rows(qterm=query, rows=limit, **filters)
        return [
            _world_bank_work(row)
            for key, row in rows.items()
            if re.fullmatch(r"D[0-9]+", key) and NUMERIC_ID.fullmatch(str(row.get("id")))
        ][:limit]
    if source != "opentextbook" or kind == "paper":
        return []
    works: list[Work] = []
    for page in range(1, limit + 1):
        params = urlencode({"q": query, "page": page})
        data = _record(f"{TEXTBOOKS}.json?{params}")
        if not data["data"]:
            break
        works.extend(
            _textbook_work(row) for row in data["data"] if NUMERIC_ID.fullmatch(str(row.get("id")))
        )
        if len(works) >= limit or page >= data["links"]["total_pages"]:
            break
    return works[:limit]


def source_work(work_id: str) -> tuple[Work, list[str]]:
    source, _, identifier = work_id.partition(":")
    links: list[str] = []
    if source == "internetarchive" and ARCHIVE_ID.fullmatch(identifier):
        data = _record(f"{ARCHIVE}/metadata/{identifier}")
        row = data.get("metadata") or {}
        if row.get("identifier") != identifier or row.get("mediatype") != "texts":
            raise ValueError("That text item is unavailable at the Internet Archive.")
        item = _archive_work(identifier, row)
        links = _archive_links(identifier, data)
    elif source == "worldbank" and NUMERIC_ID.fullmatch(identifier):
        row = _world_bank_rows(id=identifier, rows=1).get(f"D{identifier}") or {}
        if str(row.get("id")) != identifier:
            raise ValueError("That document is unavailable at the World Bank.")
        item = _world_bank_work(row)
        pdf = _world_bank_url(row.get("pdfurl"))
        if extra_document_suffix(pdf):
            links.append(pdf)
    elif source == "opentextbook" and NUMERIC_ID.fullmatch(identifier):
        row = _record(f"{TEXTBOOKS}/{identifier}.json")["data"]
        if str(row.get("id")) != identifier:
            raise ValueError("That book is unavailable at the Open Textbook Library.")
        item = _textbook_work(row)
        for book_format in row.get("formats") or []:
            price = book_format.get("price") or {}
            if book_format.get("type") == "Hardcopy" or price.get("cents"):
                continue
            if target := _public_url(book_format.get("url")):
                links.append(target.geturl())
    else:
        raise ValueError("Use a catalog ID returned by search_works.")
    if item["url"]:
        links.append(item["url"])
    return item, list(dict.fromkeys(links))
