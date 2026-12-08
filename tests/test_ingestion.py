import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ingestion import DocumentStore
from sandbox import ExtractionError


class IngestionTest(unittest.TestCase):
    def test_eviction_preserves_source_files_and_keeps_the_recently_used_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "permanent.pdf"
            original.write_bytes(b"%PDF-1.7\nFirst")
            store = DocumentStore(root / "cache", byte_limit=65)
            documents = [original.read_bytes(), b"%PDF-1.7\nSecond", b"%PDF-1.7\nThird"]
            with patch("ingestion.extract", return_value=[("Page 1", "Example text.")]):
                for number, body in enumerate(documents[:2]):
                    store.ingest(body, ".pdf", str(number))
                    key = hashlib.sha256(body).hexdigest()
                    os.utime(store.text_path(key), (number + 1, number + 1))
                self.assertIsNotNone(store.get("0"))
                store.ingest(documents[2], ".pdf", "2")

            self.assertEqual(original.read_bytes(), documents[0])
            self.assertIsNotNone(store.get("0"))
            self.assertIsNone(store.get("1"))
            self.assertIsNotNone(store.get("2"))

    def test_scanner_failure_only_keeps_a_quarantined_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = DocumentStore(Path(directory))
            body = b"%PDF-1.7\nSynthetic document"
            with (
                patch("ingestion.extract", side_effect=ExtractionError("Scanner failed.")),
                self.assertRaises(ExtractionError),
            ):
                store.ingest(body, ".pdf", "unsafe")

            self.assertIsNone(store.get("unsafe"))
            files = list((store.root / "quarantine").iterdir())
            self.assertEqual([file.read_bytes() for file in files], [body])
