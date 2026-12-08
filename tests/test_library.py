import json
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

from documents import sections
from library import Library


class LibraryTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.collection = self.root / "collection"
        self.collection.mkdir()
        self.library = Library(self.collection, self.root / "cache")

    def test_reads_epub_in_spine_order_and_finds_passages_offline(self) -> None:
        with ZipFile(self.collection / "Market History.epub", "w") as book:
            book.writestr(
                "META-INF/container.xml",
                """<container><rootfiles>
              <rootfile full-path="OPS/book.opf"/></rootfiles></container>""",
            )
            book.writestr(
                "OPS/book.opf",
                """<package><manifest>
              <item id="b" href="b.xhtml"/><item id="a" href="a.xhtml"/>
              </manifest><spine><itemref idref="a"/><itemref idref="b"/></spine></package>""",
            )
            book.writestr("OPS/b.xhtml", "<h1>Evidence</h1><p>Liquidity improved.</p>")
            book.writestr("OPS/a.xhtml", "<h1>Introduction</h1><p>Earlier markets.</p>")

        def extract(path: Path, suffix: str) -> list[tuple[str, str]]:
            return list(sections(path.read_bytes(), suffix))

        with (
            patch("library.fetch", side_effect=AssertionError("Network used for local work")),
            patch("ingestion.extract", side_effect=extract),
        ):
            result = self.library.search("market history")
            work_id = result["works"][0]["id"]
            first = self.library.read(work_id, limit=1)
            matched = self.library.read(work_id, query="liquidity")

        self.assertEqual(first["passages"][0]["location"], "Chapter 1: Introduction")
        self.assertEqual(matched["passages"][0]["location"], "Chapter 2: Evidence")
        self.assertIn("Liquidity improved.", matched["passages"][0]["text"])

    def test_local_ids_cannot_read_outside_collection(self) -> None:
        private = self.root / "private.txt"
        private.write_text("private", encoding="utf-8")
        (self.collection / "linked.txt").symlink_to(private)

        for work_id in ("local:../private.txt", "local:linked.txt"):
            with self.subTest(work_id=work_id), self.assertRaises(ValueError):
                self.library.read(work_id)

    def test_open_rejects_a_directory_swapped_after_local_path_validation(self) -> None:
        private = self.root / "private"
        private.mkdir()
        (private / "paper.txt").write_text("outside", encoding="utf-8")
        folder = self.collection / "folder"
        folder.symlink_to(private, target_is_directory=True)
        with (
            patch.object(self.library, "local_path", return_value=folder / "paper.txt"),
            self.assertRaises(OSError),
        ):
            self.library.read("local:folder/paper.txt")

    def test_downloaded_gutenberg_work_uses_shared_cache(self) -> None:
        body = (
            b"*** START OF THE PROJECT GUTENBERG EBOOK EXAMPLE ***\n\n"
            b"The book text.\n\n*** END OF THE PROJECT GUTENBERG EBOOK EXAMPLE ***"
        )
        with patch("library.fetch", return_value=body):
            first = self.library.read("gutenberg:1342")
        with patch("library.fetch", side_effect=AssertionError("Network used on cache hit")):
            repeated = self.library.read("gutenberg:1342")

        self.assertEqual(first, repeated)
        self.assertEqual(first["passages"][0]["text"], "The book text.")

    def test_unpaywall_open_location_is_returned_when_openalex_has_no_copy(self) -> None:
        record = json.dumps(
            {
                "id": "https://openalex.org/W42",
                "title": "Research",
                "doi": "https://doi.org/10.1234/x",
            }
        ).encode()
        link = "https://repository.example/research.pdf"
        unpaywall = json.dumps({"best_oa_location": {"url_for_pdf": link}}).encode()
        with patch.dict("os.environ", {"UNPAYWALL_EMAIL": "researcher@example.com"}):
            with patch("library.fetch", side_effect=[record, unpaywall]):
                result = self.library.read("openalex:W42")

        self.assertEqual(result["links"], [link])

    def test_a_missing_openalex_doi_still_checks_unpaywall(self) -> None:
        link = "https://repository.example/article.pdf"
        unpaywall = json.dumps({"best_oa_location": {"url_for_pdf": link}}).encode()
        with patch.dict("os.environ", {"UNPAYWALL_EMAIL": "researcher@example.com"}):
            missing = HTTPError("https://api.openalex.org", 404, "Not found", Message(), None)
            with patch("library.fetch", side_effect=[missing, unpaywall]):
                result = self.library.read("10.1234/missing")

        self.assertEqual(result["links"], [link])


if __name__ == "__main__":
    unittest.main()
