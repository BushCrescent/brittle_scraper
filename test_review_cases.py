import importlib.util
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

if any(importlib.util.find_spec(name) is None for name in ("lxml", "pygments")):
    raise unittest.SkipTest("Install requirements-web.txt to test case reviews")

from lxml import html

from case_index import render_code
from classify_subjects import classify, SUBJECT_PROMPT
from provenance import locate, paragraph_locations
from refresh_sources import recover
from review_cases import Case, assess, candidate_hunks, check_test_evidence, other_cases


class CaseReviewTests(unittest.TestCase):
    def test_all_occurrences_keep_exact_lines_and_one_based_offsets(self):
        body = "\r\nFirst paragraph.\r\n \r\nExample\r\n\tBRITTLE <brittle>  \r\nbrittleness"
        ordinal, text, start = list(paragraph_locations(body))[1]
        hits = locate(text, source_kind="inline_comment", basis="Markdown", start_line=start)["occurrences"]
        self.assertEqual(ordinal, 2)
        self.assertEqual([hit["column_number"] for hit in hits], [2, 11])
        self.assertEqual([hit["line_number"] for hit in hits], [5, 5])
        self.assertEqual(hits[0]["line_text"], "\tBRITTLE <brittle>  ")

    def test_recovery_requires_unique_source_and_retains_original_text(self):
        row = {"surrounding_text": "GitHub search excerpt only", "mention": "This is a brittle check"}
        source = ("https://github.com/a/b/pull/1#discussion_r1", "This is a brittle check.", {"author": "alice"})
        self.assertIsNone(recover(row, [source, source]))
        self.assertIsNone(recover(row, []))
        info = recover(row, [source])
        self.assertEqual(info["author"], "alice")
        self.assertEqual(info["verified_source_url"], source[0])
        self.assertEqual(info["source_paragraph"], source[1])

    @patch("grade.HTTPConnection")
    def test_subject_has_own_cached_python_request(self, connection):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE case_grades(digest TEXT PRIMARY KEY,result TEXT)")
        response = Mock(status=200)
        response.read.return_value = json.dumps({
            "done": True, "response": json.dumps({"subject": "Production", "reason": "The parser fails."}),
        }).encode()
        connection.return_value.getresponse.return_value = response
        args = (db, "The parser is brittle. Add tests.", "", "Candidate PR diff hunks", "assertTrue(ok);")
        result = classify(*args)
        self.assertEqual(result["subject"], "Production")
        self.assertEqual(classify(*args), result)
        connection.assert_called_once_with("127.0.0.1", 11434, timeout=180)
        method, url, body, _ = connection.return_value.request.call_args.args
        self.assertEqual((method, url), ("POST", "/api/generate"))
        self.assertEqual(json.loads(body), json.loads(result["subject_request"]))
        self.assertEqual(json.loads(body)["system"], SUBJECT_PROMPT)

    def test_color_preserves_diff_values_and_each_versions_comment_state(self):
        code = '-/*\n+// <header>\n assertTrue(true);\n-*/\n-assertEquals(3, x);\n+assertEquals(4, x);'
        fragment = html.fragment_fromstring(render_code(code, "Inline review diff · ExampleTest.java"), create_parent=True)
        before, after = fragment.xpath('.//section/pre')
        self.assertIn("assertTrue(true);", before.xpath('.//span[@class="syn-comment"]/text()'))
        self.assertIn("assertTrue", after.xpath('.//span[@class="syn-call"]/text()'))
        self.assertEqual(before.xpath('.//span[@class="diff-removed"]//b/text()'), ["3"])
        self.assertEqual(after.xpath('.//span[@class="diff-added"]//b/text()'), ["4"])
        self.assertEqual(fragment.xpath('.//header'), [])
        self.assertEqual(fragment.xpath('.//details/pre')[0].text_content(), code)

    def test_a_positive_needs_source_evidence_for_a_test(self):
        case = Case(
            "Pull requests",
            "PR",
            "comment",
            "This static method is brittle.",
            "",
            "Inline review diff",
            "diff",
            "public static Archiver[] getArchivers()",
        )
        proposed = {"verdict": "Relevant", "code_quote": case.code, "reason": "An imagined test could break."}
        self.assertEqual(check_test_evidence(None, case, proposed)["verdict"], "Insufficient evidence")

    def test_a_warning_about_test_order_alone_does_not_establish_production_coupling(self):
        case = Case(
            "Code",
            "file",
            "line",
            "This test is brittle. Do not re-order test cases.",
            "",
            "Source lines",
            "file",
            "assertEquals(2, value);",
        )
        proposed = {"verdict": "Relevant", "code_quote": case.code, "reason": "An assertion appears nearby."}
        self.assertEqual(check_test_evidence(None, case, proposed)["verdict"], "Insufficient evidence")

    def test_candidate_hunk_retains_old_and_new_expected_values(self):
        diff = """diff --git a/Test.java b/Test.java
@@ -1,1 +1,1 @@
-assertEquals(58, plugin.getExtensions().size());
+assertEquals(61, plugin.getExtensions().size());
"""
        self.assertIn("-assertEquals(58", candidate_hunks(diff, "The getExtensions count is brittle."))

    def test_grader_requires_real_code_and_recovers_after_invalid_quote(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE case_grades(digest TEXT PRIMARY KEY,result TEXT)")
        case = Case(
            "Code",
            "file",
            "line",
            "This test is brittle.",
            "",
            "Source lines",
            "file",
            "assertEquals(61, plugin.getExtensions().size());",
        )
        reason = "The assertion must be edited whenever another extension is registered."

        def response(excerpt):
            return json.dumps({"verdict": "YES", "code_quote": excerpt, "reason": reason})

        with patch(
            "review_cases.local_generate", side_effect=[response("wrong()"), response(case.code)]
        ) as model:
            self.assertEqual(assess(db, case)["verdict"], "Relevant")
            self.assertEqual(assess(db, case)["code_quote"], case.code)
            self.assertEqual(model.call_count, 2)

    def test_issue_mentions_use_comment_permalink_and_raw_paragraph(self):
        url = "https://github.com/example/project/issues/3"
        comment = {
            "__typename": "IssueComment",
            "url": url + "#issuecomment-44",
            "body": "First.\n\nA brittle test.",
        }
        issue = {
            "number": 3,
            "title": "Example",
            "body": "Issue summary",
            "timelineItems": {"edges": [{"node": comment}]},
        }
        payload = {"payload": {"issueViewerRoute": {"data": {"repository": {"issue": issue}}}}}
        web = Mock()
        web.fetch.return_value = (
            '<script data-target="react-app.embeddedData">' + json.dumps(payload) + "</script>"
        )
        cases = list(other_cases(web, "example/project", "issues", {3: "indexed snippet"}, []))
        self.assertEqual([(c.source, c.mention) for c in cases], [(comment["url"], "A brittle test.")])
