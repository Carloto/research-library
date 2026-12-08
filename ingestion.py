import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import cast

from sandbox import EXTRACTOR_VERSION, ExtractionError, extract
from sources import MAX_DOWNLOAD

SectionList = list[tuple[str, str]]
DOCUMENT_TYPES = {".pdf", ".epub"}
CACHE_LIMIT = 2 * 1024**3


@contextmanager
def directory_at(root: Path, relative: Path) -> Iterator[int]:
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("The document directory is outside the library.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for part in relative.parts:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def bounded_file(name: str, directory: int) -> bytes:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_DOWNLOAD:
            raise ValueError("Use a regular file within the 96 MB input limit.")
        body = handle.read(MAX_DOWNLOAD + 1)
    if len(body) > MAX_DOWNLOAD:
        raise ValueError("The file exceeds the 96 MB input limit.")
    return body


def document_type(body: bytes) -> str:
    if b"%PDF-" in body[:1024]:
        return ".pdf"
    if body.startswith(b"PK\x03\x04"):
        return ".epub"
    raise ValueError("The download is neither a PDF nor an EPUB.")


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def atomic_write(path: Path, value: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(value)
            temporary.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


class DocumentStore:
    def __init__(self, cache: Path, byte_limit: int = CACHE_LIMIT) -> None:
        self.root = cache / "documents"
        self.byte_limit = byte_limit

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / "lock").open("ab") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def alias(self, key: str) -> Path:
        return self.root / "references" / digest(key.encode())

    def text_path(self, fingerprint: str) -> Path:
        return self.root / "text" / f"{EXTRACTOR_VERSION}-{fingerprint}.json"

    def read_text(self, fingerprint: str) -> SectionList | None:
        path = self.text_path(fingerprint)
        if not path.is_file():
            return None
        cached = cast(list[list[str]], json.loads(path.read_bytes()))
        os.utime(path, None)
        return [(location, text) for location, text in cached]

    def get(self, key: str) -> SectionList | None:
        with self.locked():
            reference = self.alias(key)
            if not reference.is_file():
                return None
            fingerprint = reference.read_text(encoding="ascii")
            if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                return None
            return self.read_text(fingerprint)

    def store_text(self, key: str, contents: SectionList) -> None:
        serialized = json.dumps(contents).encode()
        fingerprint = digest(b"text\x00" + serialized)
        with self.locked():
            atomic_write(self.text_path(fingerprint), serialized)
            atomic_write(self.alias(key), fingerprint.encode())
            self.evict()

    def ingest(
        self,
        body: bytes,
        suffix: str,
        key: str = "",
        expected_md5: str = "",
    ) -> SectionList:
        if len(body) > MAX_DOWNLOAD:
            raise ValueError("The file exceeds the 96 MB input limit.")
        if expected_md5 and hashlib.md5(body, usedforsecurity=False).hexdigest() != expected_md5:
            raise ValueError("The file does not match the MD5 of the requested edition.")
        if document_type(body) != suffix:
            raise ValueError("The file type does not match the requested format.")
        fingerprint = digest(body)
        with self.locked():
            previous = self.read_text(fingerprint)
            if previous is not None:
                if key:
                    atomic_write(self.alias(key), fingerprint.encode())
                return previous

        staging = self.root / "staging"
        staging.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=staging) as directory:
            snapshot = Path(directory) / f"input{suffix}"
            atomic_write(snapshot, body)
            try:
                contents = extract(snapshot, suffix)
            except ExtractionError:
                with self.locked():
                    quarantine = self.root / "quarantine"
                    quarantine.mkdir(mode=0o700, exist_ok=True)
                    snapshot.replace(quarantine / f"{fingerprint}{suffix}")
                    self.evict()
                raise

        with self.locked():
            atomic_write(self.text_path(fingerprint), json.dumps(contents).encode())
            if key:
                atomic_write(self.alias(key), fingerprint.encode())
            (self.root / "quarantine" / f"{fingerprint}{suffix}").unlink(missing_ok=True)
            self.evict()
        return contents

    def evict(self) -> None:
        entries = [
            (path.stat(), path)
            for folder in ("text", "quarantine")
            for path in (self.root / folder).glob("*")
            if path.is_file()
        ]
        remaining = sum(info.st_size for info, _ in entries)
        for info, path in sorted(entries, key=lambda entry: entry[0].st_mtime_ns):
            if remaining <= self.byte_limit:
                break
            path.unlink()
            remaining -= info.st_size
        expiration = time.time() - 3600
        for path in (self.root / "staging").glob("tmp*"):
            with suppress(FileNotFoundError):
                if path.is_dir() and not path.is_symlink() and path.stat().st_mtime < expiration:
                    shutil.rmtree(path)
