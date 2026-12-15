import io
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import scrape_twinmind_memories as scraper


class CrawlerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "ledger.db"
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.first = scraper.APP_ORIGIN + "/m/one"
        self.second = scraper.APP_ORIGIN + "/m/two"

    def test_queue_survives_interruption_and_skips_success(self):
        with scraper.open_memory_database(self.path) as db:
            scraper.enqueue_memories(db, [
                (self.first, "One"), (self.first, "Duplicate"), (self.second, "Two")
            ])
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)
            self.assertEqual(scraper.pending_memories(db), [(self.first, "One"), (self.second, "Two")])
            with patch.object(scraper, "copy_section_text", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    scraper.MemoryCrawler(db, self.root).visit(Mock(url=self.first), self.first, "One")
            self.assertEqual(db.execute("SELECT successful_download FROM memories").fetchone(), (0,))

        with scraper.open_memory_database(self.path) as db:
            page = Mock(url=self.first)
            crawler = scraper.MemoryCrawler(db, self.root, limit=1)
            with patch.object(scraper, "copy_section_text", return_value="text"):
                crawler.resume(page)
            self.assertEqual(crawler.written, [self.root / "One.md"])
            self.assertEqual(scraper.pending_memories(db), [(self.second, "Two")])
            self.assertTrue(scraper.was_successfully_downloaded(db, self.first))
            scraper.enqueue_memories(db, [(self.first, "Already done")])
            scraper.record_download(db, self.first, "One", False)
            self.assertEqual(scraper.pending_memories(db), [(self.second, "Two")])

    def test_existing_ledger_recovers_only_unfinished_twinmind_links(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE memories (link TEXT PRIMARY KEY, title TEXT, successful_download INTEGER)")
            db.executemany("INSERT INTO memories VALUES (?, ?, ?)", [
                (self.first + "?from=sidebar", "Done", 1),
                (self.second, "Interrupted", 0),
                ("https://example.org/m/other", "Unrelated", 0),
            ])
            db.commit()
        with scraper.open_memory_database(self.path) as db:
            scraper.enqueue_memories(db, [(self.first, "Done")])
            self.assertEqual(scraper.pending_memories(db), [(self.second, "Interrupted")])
            self.assertTrue(scraper.was_successfully_downloaded(db, self.first))
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone(), (3,))

    def test_failed_link_does_not_starve_queue_or_retry_in_same_run(self):
        with scraper.open_memory_database(self.path) as db:
            scraper.enqueue_memories(db, [(self.first, "One"), (self.second, "Two")])
            page = Mock()

            def navigate(url, **kwargs):
                page.url = url
                if url == self.first:
                    raise TimeoutError()

            page.goto.side_effect = navigate
            crawler = scraper.MemoryCrawler(db, self.root)
            with patch.object(scraper, "copy_section_text", return_value="text") as copy:
                crawler.resume(page)
                crawler.visit(page, self.first, "One")
            self.assertEqual(copy.call_count, len(scraper.SECTIONS))
            self.assertEqual(crawler.written, [self.root / "Two.md"])
            self.assertEqual(scraper.pending_memories(db), [(self.first, "One")])
            self.assertEqual(crawler.failures, 1)

    def test_crawl_only_follows_valid_memory_routes_and_checks_redirects(self):
        with scraper.open_memory_database(self.path) as db:
            invalid = [
                "https://other.test/m/one", scraper.APP_ORIGIN + "/m/../login",
                scraper.APP_ORIGIN + "/m/", scraper.APP_ORIGIN + "/m/one/edit",
                scraper.APP_ORIGIN + "/login?next=/m/two",
            ]
            scraper.enqueue_memories(db, [(url, "Bad") for url in invalid])
            self.assertEqual(scraper.pending_memories(db), [])
            scraper.enqueue_memories(db, [(self.first, "One")])
            page = Mock(url=self.second)
            with patch.object(scraper, "copy_section_text") as copy:
                scraper.MemoryCrawler(db, self.root).resume(page)
            copy.assert_not_called()
            self.assertEqual(scraper.pending_memories(db), [(self.first, "One")])

    def test_duplicate_links_only_attempted_once_even_with_overwrite(self):
        with scraper.open_memory_database(self.path) as db:
            crawler = scraper.MemoryCrawler(db, self.root, overwrite=True)
            with patch.object(scraper, "copy_section_text", return_value="text") as copy:
                crawler.visit(Mock(url=self.first), self.first, "One")
                crawler.visit(Mock(url=self.first), self.first + "?from=list#notes", "Other")
            self.assertEqual(copy.call_count, len(scraper.SECTIONS))
            self.assertEqual(crawler.written, [self.root / "One.md"])
