import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

from database import GRADING_MODEL, ROOT, RUBRIC_VERSION
from grade import Grade, ask_qwen, grade_paragraph, grade_pending
from ui import render


class GradeTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((ROOT / "schema.sql").read_text())
        self.repo = "https://github.com/example/project"
        self.url = self.repo + "/pull/1"
        self.body = "The parser is brittle."

    def match(self, node, paragraph):
        with self.db:
            self.db.execute(
                "INSERT INTO brittle_matches (repo_url,pr_url,source_url,source_node_id,source_kind,"
                "paragraph_number,paragraph_text) VALUES (?, ?, ?, ?, 'pr_body', 1, ?)",
                (self.repo, self.url, self.url, node, paragraph),
            )

    @patch("grade.ask_qwen")
    def test_current_grades_are_cached_by_text_and_edits_become_pending(self, ask):
        self.match("1", self.body)
        self.match("2", self.body)
        with self.db:
            self.db.execute("INSERT INTO paragraph_grades VALUES (?, ?, ?, 'unrelated', 'old grade')",
                            (self.body, GRADING_MODEL, RUBRIC_VERSION - 1))
        ask.return_value = Grade("code", "The <parser> depends on field order.")
        self.assertEqual(grade_pending(self.db), 1)
        self.assertEqual(grade_pending(self.db), 0)
        ask.assert_called_once_with(self.body)
        page = render(self.db, {"grade": "code", "q": "parser"}, "db")
        self.assertIn("Showing 1–2 of 2", page)
        self.assertIn("&lt;parser&gt;", page)
        with self.db:
            self.db.execute("UPDATE brittle_matches SET paragraph_text = ? WHERE source_node_id = '2'",
                            ("The variable is named brittle.",))
        self.assertIn("Showing 1–1 of 1", render(self.db, {"grade": "pending"}, "db"))
        ask.return_value = Grade("unrelated", "A variable name.")
        self.assertEqual(grade_pending(self.db), 1)
        self.assertIn("0/2 · Unrelated", render(self.db, {"grade": "unrelated"}, "db"))
        self.assertIn("Showing 1–1 of 1", render(self.db, {"grade": "relevant"}, "db"))

    @patch("grade.ask_qwen", side_effect=ValueError("invalid response"))
    def test_invalid_response_leaves_match_retryable(self, ask):
        self.match("1", self.body)
        with self.assertRaisesRegex(RuntimeError, "remain ungraded"):
            grade_pending(self.db)
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM paragraph_grades").fetchone()[0], 0)

    @patch("grade.ask_qwen")
    def test_long_paragraph_includes_distant_occurrences(self, ask):
        def classify(window):
            self.assertLessEqual(len(window.encode("utf-8")), 5200)
            if "parser is brittle" in window:
                return Grade("code", "A brittle parser.")
            self.assertIn("assertion is BRITTLE", window)
            return Grade("test", "A brittle assertion.")
        ask.side_effect = classify
        text = "The parser is brittle. " + "測定" * 2000 + " The assertion is BRITTLE."
        self.assertEqual(grade_paragraph(text).category, "both")
        self.assertEqual(ask.call_count, 2)

    @patch("grade.HTTPConnection")
    def test_unsupported_evidence_is_rejected(self, connection):
        response = Mock(status=200)
        response.read.return_value = json.dumps({
            "done": True, "message": {"content": json.dumps({
                "quote": "This is a brittle assertion.", "category": "test", "reason": "It describes an assertion.",
            })},
        }).encode()
        connection.return_value.getresponse.return_value = response
        with self.assertRaisesRegex(ValueError, "copied exactly"):
            ask_qwen(self.body)

    @patch("grade.local_chat")
    def test_context_cannot_supply_the_matching_quote(self, chat):
        neighbor = "The helper imports brittle."
        chat.return_value = {"content": json.dumps({"quote": neighbor, "category": "unrelated",
                                                    "reason": "The helper imports a name."})}
        with self.assertRaisesRegex(ValueError, "copied exactly"):
            ask_qwen(self.body, context={"preceding paragraph": neighbor})
        evidence = json.loads(chat.call_args.args[0]["messages"][1]["content"])
        self.assertEqual(evidence, {"preceding paragraph": neighbor, "quote_to_classify": self.body})
