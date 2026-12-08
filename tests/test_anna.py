import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from library import Library

BODY = b"%PDF-1.7\nSynthetic handoff fixture"
MD5 = hashlib.md5(BODY, usedforsecurity=False).hexdigest()
ANNA_URL = f"https://annas-archive.gd/md5/{MD5}"


class AnnaTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.library = Library(self.root / "collection", self.root / "cache", self.root / "imports")

    def test_handoff_resumes_same_edition_with_no_network(self) -> None:
        with patch("library.fetch", side_effect=URLError("browser required")):
            pending = self.library.read(ANNA_URL)
        assert pending["handoff"] is not None
        self.assertEqual(pending["handoff"]["url"], ANNA_URL)
        imported = Path(pending["handoff"]["directory"]) / "book.pdf"

        with patch("library.fetch", side_effect=AssertionError("network on import")):
            self.assertEqual(self.library.read(ANNA_URL), pending)
            imported.write_bytes(b"%PDF-1.7\nIncorrect edition")
            with patch("ingestion.extract", side_effect=AssertionError("wrong edition extracted")):
                self.assertIn("does not match", self.library.read(ANNA_URL)["message"])
            imported.write_bytes(BODY)
            with patch("ingestion.extract", return_value=[("Page 7", "Verified passage.")]):
                resumed = self.library.read(f"anna:{MD5}")
        self.assertIsNone(resumed["handoff"])
        self.assertEqual(resumed["passages"][0]["location"], "Page 7")
        self.assertTrue(imported.exists())

    def test_automatic_anna_copy_is_extracted_once_and_read_offline_afterward(self) -> None:
        with patch("library.fetch", return_value=BODY):
            with patch("ingestion.extract", return_value=[("Page 1", "Text from direct link.")]):
                first = self.library.read(f"anna:{MD5}")
        with patch("library.fetch", side_effect=AssertionError("network on cache hit")):
            cached = self.library.read(f"anna:{MD5}")
        self.assertEqual(first, cached)
        self.assertEqual(cached["passages"][0]["text"], "Text from direct link.")

    def test_direct_url_cannot_target_an_unapproved_host(self) -> None:
        with patch("library.fetch", side_effect=AssertionError("sent unapproved URL")):
            with self.assertRaises(ValueError):
                self.library.read(f"anna:{MD5}", download_url="https://127.0.0.1/book.pdf")

    def test_handoff_retries_an_unavailable_download_after_the_retry_window(self) -> None:
        with patch("library.fetch", side_effect=URLError("temporary outage")):
            first = self.library.read(ANNA_URL)
        self.assertIsNotNone(first["handoff"])
        pending = self.library.documents.root / "pending" / MD5
        os.utime(pending, (1, 1))
        with (
            patch("library.fetch", return_value=BODY),
            patch("ingestion.extract", return_value=[("Page 1", "The route became available.")]),
        ):
            self.assertIsNone(self.library.read(ANNA_URL)["handoff"])
