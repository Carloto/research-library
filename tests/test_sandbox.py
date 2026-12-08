import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile

import sandbox


class SandboxTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.snapshot = self.root / "snapshot"
        self.snapshot.write_bytes(b"document")

    def test_unavailable_clamav_fails_closed(self) -> None:
        with patch("sandbox.shutil.which", return_value=None):
            with self.assertRaises(sandbox.ExtractionError):
                sandbox.extract(self.snapshot, ".epub")

    def test_rejected_scan_does_not_start_extraction(self) -> None:
        with (
            patch("sandbox._scan", side_effect=sandbox.ExtractionError("Rejected by scan.")),
            patch("sandbox._extract", side_effect=AssertionError("Extraction ran after rejection")),
            self.assertRaises(sandbox.ExtractionError),
        ):
            sandbox.extract(self.snapshot, ".epub")

    def test_extractor_rejects_malformed_output(self) -> None:
        with (
            patch("sandbox._scan"),
            patch("sandbox._extract", return_value=b'[["Page 1", {"text": "hello"}]]'),
            self.assertRaises(sandbox.ExtractionError),
        ):
            sandbox.extract(self.snapshot, ".pdf")

    def test_worker_extracts_epub_in_spine_order(self) -> None:
        self.write_epub("<h1>Evidence</h1><p>First chapter.</p>")
        completed = self.run_worker()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            json.loads(completed.stdout),
            [["Chapter 1: Evidence", "\nEvidence\n\nFirst chapter.\n"]],
        )

    def test_worker_rejects_oversized_decompressed_member(self) -> None:
        self.write_epub("a" * (16 * 1024**2 + 1))
        completed = self.run_worker()
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, b"")

    def test_worker_bounds_chapter_location_length(self) -> None:
        self.write_epub(f"<h1>{'a' * 300}</h1><p>Chapter text.</p>")
        completed = self.run_worker()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)[0][0], "Chapter 1: " + "a" * 229)

    def test_worker_rejects_non_epub_compression(self) -> None:
        self.write_epub("<p>Chapter with unsupported compression.</p>", ZIP_BZIP2)
        completed = self.run_worker()
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, b"")

    def write_epub(self, chapter: str, compression: int = ZIP_DEFLATED) -> None:
        with ZipFile(self.snapshot, "w", compression=compression) as book:
            book.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>',
            )
            book.writestr(
                "book.opf",
                '<package><manifest><item id="a" href="a.xhtml"/></manifest>'
                '<spine><itemref idref="a"/></spine></package>',
            )
            book.writestr("a.xhtml", chapter)

    def run_worker(self) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "extraction_worker", ".epub", str(self.snapshot)],
            capture_output=True,
            timeout=5,
        )
