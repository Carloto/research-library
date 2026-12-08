import posixpath
import re
from collections.abc import Iterator
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

SUPPORTED_FILES = {".pdf", ".epub", ".txt", ".md"}


class ReadingLimitError(ValueError):
    pass


class ChapterParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.title: list[str] = []
        self.hidden = 0
        self.heading: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"head", "script", "style"}:
            self.hidden += 1
        if tag in {"h1", "h2", "h3"} and not self.hidden and not self.title:
            self.heading = tag
        if tag in {"p", "br", "div", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"head", "script", "style"} and self.hidden:
            self.hidden -= 1
        if tag == self.heading:
            self.heading = None
        if tag in {"p", "div", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)
            if self.heading:
                self.title.append(data)


def epub_sections(body: bytes) -> Iterator[tuple[str, str]]:
    with ZipFile(BytesIO(body)) as book:
        entries = book.infolist()
        remaining = 128 * 1024**2
        if len(entries) > 4096 or sum(entry.file_size for entry in entries) > remaining:
            raise ReadingLimitError("The EPUB exceeds the archive expansion limits.")
        if any(entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED} for entry in entries):
            raise ValueError("The EPUB uses an unsupported ZIP compression method.")

        def member(path: str, limit: int = 16 * 1024**2) -> bytes:
            nonlocal remaining
            size = book.getinfo(path).file_size
            if size > min(remaining, limit):
                raise ReadingLimitError("The EPUB exceeds the member expansion limits.")
            remaining -= size
            return book.read(path)

        container = ElementTree.fromstring(member("META-INF/container.xml", 4 * 1024**2))
        rootfile = container.find(".//{*}rootfile")
        if rootfile is None:
            raise ValueError("The EPUB has no package document.")
        package_path = rootfile.attrib["full-path"]
        package = ElementTree.fromstring(member(package_path, 4 * 1024**2))
        manifest = {item.attrib["id"]: item for item in package.findall("./{*}manifest/{*}item")}
        for number, reference in enumerate(package.findall("./{*}spine/{*}itemref"), 1):
            if reference.get("linear") == "no":
                continue
            item = manifest[reference.attrib["idref"]]
            href = unquote(item.attrib["href"].split("#", 1)[0])
            path = posixpath.normpath(posixpath.join(posixpath.dirname(package_path), href))
            page = ChapterParser()
            page.feed(member(path).decode("utf-8-sig", errors="replace"))
            title = " ".join("".join(page.title).split())
            location = f"Chapter {number}: {title}" if title else f"Chapter {number}"
            yield location, "".join(page.parts)


def sections(body: bytes, suffix: str) -> Iterator[tuple[str, str]]:
    if suffix == ".pdf":
        from pypdf import PdfReader

        document = PdfReader(BytesIO(body))
        if document.is_encrypted and not document.decrypt(""):
            raise ValueError("The PDF requires a password.")
        for number, page in enumerate(document.pages, 1):
            yield f"Page {number}", page.extract_text()
    elif suffix == ".epub":
        yield from epub_sections(body)
    else:
        yield "Text", body.decode("utf-8-sig", errors="replace")


def gutenberg_text(body: bytes) -> bytes:
    text = body.decode("utf-8-sig", errors="replace")
    start = re.search(r"^\*\*\* START OF .*?\*\*\*[ \t]*\r?$", text, re.MULTILINE)
    if start:
        text = text[start.end() :]
    end = re.search(r"^\*\*\* END OF .*?\*\*\*[ \t]*\r?$", text, re.MULTILINE)
    return (text[: end.start()] if end else text).strip().encode()


def file_title(path: Path) -> str:
    return path.stem.replace("_", " ")
