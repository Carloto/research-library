import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import extra_sources


class ExtraSourcesTest(unittest.TestCase):
    def test_archive_reads_public_files_and_rejects_private_or_encrypted_variants(self) -> None:
        data = {
            "metadata": {"identifier": "open_book", "title": "An Open Book", "mediatype": "texts"},
            "files": [
                {"name": "book_djvu.txt", "format": "DjVuTXT"},
                {"name": "book scan.pdf", "format": "Text PDF"},
                {"name": "private.pdf", "format": "Text PDF", "private": "true"},
                {"name": "locked.pdf", "format": "ACS Encrypted PDF"},
                {"name": "../escape.pdf", "format": "Text PDF"},
            ],
        }
        with patch("extra_sources.fetch", return_value=json.dumps(data).encode()):
            item, links = extra_sources.source_work("internetarchive:open_book")

        self.assertEqual(item["title"], "An Open Book")
        self.assertEqual(
            links,
            [
                "https://archive.org/download/open_book/book%20scan.pdf",
                "https://archive.org/download/open_book/book_djvu.txt",
                "https://archive.org/details/open_book",
            ],
        )
        self.assertEqual(extra_sources.extra_document_suffix(links[0]), ".pdf")
        self.assertEqual(extra_sources.extra_document_suffix(links[1]), ".txt")

    def test_archive_restricted_item_exposes_item_page_only(self) -> None:
        data = {
            "metadata": {
                "identifier": "closed_book",
                "title": "A Closed Book",
                "mediatype": "texts",
                "access-restricted-item": "true",
            },
            "files": [{"name": "book.pdf", "format": "Text PDF"}],
        }
        with patch("extra_sources.fetch", return_value=json.dumps(data).encode()):
            _, links = extra_sources.source_work("internetarchive:closed_book")

        self.assertEqual(links, ["https://archive.org/details/closed_book"])

    def test_archive_search_limits_query_to_texts_and_quotes_terms(self) -> None:
        def fetch(url: str) -> bytes:
            params = parse_qs(urlsplit(url).query)
            self.assertIn("mediatype:texts", params["q"][0])
            self.assertNotIn("OR *:*", params["q"][0])
            self.assertEqual(params["rows"], ["2"])
            return json.dumps(
                {"response": {"docs": [{"identifier": "open_book", "title": "An Open Book"}]}}
            ).encode()

        with patch("extra_sources.fetch", side_effect=fetch):
            works = extra_sources.find_works("internetarchive", 'book") OR *:*', "book", 2)

        self.assertEqual([item["id"] for item in works], ["internetarchive:open_book"])

    def test_world_bank_exact_lookup_converts_official_pdf_to_https(self) -> None:
        def fetch(url: str) -> bytes:
            self.assertEqual(parse_qs(urlsplit(url).query)["id"], ["42"])
            return json.dumps(
                {
                    "documents": {
                        "D42": {
                            "id": "42",
                            "display_title": "A public\n report",
                            "authors": {"0": {"author": "Sam Researcher"}},
                            "url": "http://documents.worldbank.org/curated/en/5678/report",
                            "pdfurl": "http://documents.worldbank.org/curated/en/5678/pdf/report.pdf",
                        },
                        "facets": {},
                    }
                }
            ).encode()

        with patch("extra_sources.fetch", side_effect=fetch):
            item, links = extra_sources.source_work("worldbank:42")

        self.assertEqual((item["title"], item["authors"]), ("A public report", "Sam Researcher"))
        self.assertEqual(
            links,
            [
                "https://documents.worldbank.org/curated/en/5678/pdf/report.pdf",
                "https://documents.worldbank.org/curated/en/5678/report",
            ],
        )
        self.assertEqual(extra_sources.extra_document_suffix(links[0]), ".pdf")

    def test_textbook_search_paginates_with_the_original_query(self) -> None:
        def fetch(url: str) -> bytes:
            request = urlsplit(url)
            self.assertEqual(request.hostname, "open.umn.edu")
            self.assertEqual(request.path, "/opentextbooks/textbooks.json")
            params = parse_qs(request.query)
            self.assertEqual(params["q"], ["Applied Calculus"])
            page = int(params["page"][0])
            return json.dumps(
                {
                    "data": [{"id": page, "title": "Applied Calculus", "volume": f"Volume {page}"}],
                    "links": {"total_pages": 2, "next": "https://unrelated.example/"},
                }
            ).encode()

        with patch("extra_sources.fetch", side_effect=fetch):
            works = extra_sources.find_works("opentextbook", "Applied Calculus", "book", 2)

        self.assertEqual(
            [(item["id"], item["title"]) for item in works],
            [
                ("opentextbook:1", "Applied Calculus, Volume 1"),
                ("opentextbook:2", "Applied Calculus, Volume 2"),
            ],
        )

    def test_textbook_returns_free_publisher_links_without_marking_them_as_downloads(self) -> None:
        data = {
            "data": {
                "id": 42,
                "title": "A Textbook",
                "isbn13": "9781938168024",
                "contributors": [
                    {"contribution": "Author", "first_name": "Sam", "last_name": "Author"}
                ],
                "url": "https://open.umn.edu/opentextbooks/textbooks/a-textbook",
                "formats": [
                    {"type": "PDF", "url": "https://publisher.example/a-textbook/"},
                    {"type": "Online", "url": "https://publisher.example/a-textbook/"},
                    {
                        "type": "Hardcopy",
                        "url": "https://shop.example/a-textbook",
                        "price": {"cents": 2999, "currency_iso": "USD"},
                    },
                    {"type": "Online", "url": "file:///secret"},
                ],
            }
        }
        with patch("extra_sources.fetch", return_value=json.dumps(data).encode()):
            item, links = extra_sources.source_work("opentextbook:42")

        self.assertEqual((item["authors"], item["isbn"]), ("Sam Author", "9781938168024"))
        self.assertEqual(links, ["https://publisher.example/a-textbook/", item["url"]])
        self.assertIsNone(extra_sources.extra_document_suffix(links[0]))

    def test_only_known_document_paths_are_downloadable(self) -> None:
        for url in (
            "https://archive.org.example/download/open_book/book.pdf",
            "\x00https://archive.org/download/open_book/book.pdf",
            "https://archive.org/download/open_book/%2e%2e/book.pdf",
            "https://archive.org/download/open_book/%2fbook.pdf",
            "https://user@archive.org/download/open_book/book.pdf",
            "https://archive.org:81/download/open_book/book.pdf",
            "https://archive.org/details/open_book.pdf",
            "https://documents.worldbank.org/other/report.pdf",
            "https://publisher.example/curated/en/5678/pdf/report.pdf",
        ):
            with self.subTest(url=url):
                self.assertIsNone(extra_sources.extra_document_suffix(url))
