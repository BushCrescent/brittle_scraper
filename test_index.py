import sqlite3
import unittest
from unittest.mock import Mock

from database import ROOT
from scraper import GitHub, matching_paragraphs, scan_pr
from ui import render


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((ROOT / "schema.sql").read_text())
        self.repo = "https://github.com/example/project"
        self.url = self.repo + "/pull/42"
        self.pr = {
            "node_id": "PR42", "number": 42, "html_url": self.url, "updated_at": "2025-06-01",
            "title": "New test", "body": None,
            "base": {"repo": {"full_name": "example/project", "html_url": self.repo}},
        }
        self.source = {"node_id": "I2", "body": "A brittle check.", "html_url": self.url + "#issuecomment-2"}
        self.api = Mock()
        self.api.items.side_effect = lambda path: [self.source] if "/issues/" in path else []

    def test_paragraph_boundaries(self):
        text = "brittleness\r\n \r\n  A BRITTLE check.\r\nStill the same paragraph.  \r\n\r\nbrittle/brittle"
        self.assertEqual(list(matching_paragraphs(text)), [
            (2, "  A BRITTLE check.\r\nStill the same paragraph.  "), (3, "brittle/brittle"),
        ])

    def test_failed_refresh_preserves_snapshot_and_success_removes_stale_matches(self):
        self.assertEqual(scan_pr(self.db, self.api, self.pr, False), 1)
        self.assertIsNone(scan_pr(self.db, self.api, self.pr, False))
        self.pr["updated_at"] = "2025-06-02"
        self.api.items.side_effect = RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):
            scan_pr(self.db, self.api, self.pr, False)
        self.assertEqual(self.db.execute("SELECT count(*) FROM brittle_matches").fetchone()[0], 1)
        self.api.items.side_effect = lambda path: []
        self.assertEqual(scan_pr(self.db, self.api, self.pr, False), 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM brittle_matches").fetchone()[0], 0)

    def test_filters_pagination_and_literal_html(self):
        self.source["body"] = "\n\n".join(f"<example> brittle {n}" for n in range(23))
        scan_pr(self.db, self.api, self.pr, False)
        filters = {"q": "#42", "repo": self.repo, "source": "conversation_comment", "page": "2"}
        page = render(self.db, filters, "test.db")
        self.assertIn("Showing 21–23 of 23", page)
        self.assertIn("&lt;example&gt; <mark>brittle</mark> 22", page)
        self.assertNotIn("<example>", page)
        self.assertIn(self.source["html_url"], page)
        self.assertIn("Showing 1–1 of 1", render(self.db, {"q": "BRITTLE 22"}, "test.db"))
        for change in [{"source": "review"}, {"repo": "missing"}, {"q": "#420"}, {"q": "%"}]:
            self.assertIn("Showing 0 results", render(self.db, filters | change, "test.db"))

    def test_github_pagination(self):
        api = GitHub(None)
        next_url = "https://api.github.com/repos/x/y/issues/1/comments?page=2"
        api.get = Mock(side_effect=[([1, 2], f'<{next_url}>; rel="next"'), ([3], "")])
        self.assertEqual(list(api.items("/repos/x/y/issues/1/comments")), [1, 2, 3])
        self.assertEqual(api.get.call_args.args, (next_url,))


if __name__ == "__main__":
    unittest.main()
