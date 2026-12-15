import importlib.util
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

if importlib.util.find_spec("lxml") is None:
    raise unittest.SkipTest("Install requirements-web.txt to test repository search")

from database import initialize, open_database
from grade import Grade
from github_web import search_numbers, search_url
from search_prs import collect, interpret, open_search, report
from ui import render
from web_scraper import current_run


REPO = "example/project"
PR = "https://github.com/example/project/pull/42"


def results(numbers, page, total, last):
    payload = {"repoPullsDashboardLayoutRoute": {"repository": {"ownerLogin": "example", "name": "project"}},
               "repoPullsDashboardContentRoute": {"currentPage": page, "totalCount": total, "totalPages": last,
                   "results": [{"number": n, "repoNameWithOwner": REPO} for n in numbers]}}
    return '<script data-target="react-app.embeddedData">' + json.dumps({"payload": payload}) + "</script>"


class SearchTests(unittest.TestCase):
    def test_search_paginates_deduplicates_and_limits(self):
        web = Mock()
        web.fetch.side_effect = [results([42, 41], 1, 4, 2), results([41, 40, 39], 2, 4, 2)]
        self.assertEqual(search_numbers(web, REPO, 3), ([42, 41, 40], 4))
        self.assertEqual([c.args[0] for c in web.fetch.call_args_list], [search_url(REPO), search_url(REPO, 2)])

    def test_empty_search_and_unrecognizable_page_are_distinct(self):
        web = Mock()
        web.fetch.side_effect = [results([], 1, 0, 0), "<h1>Sign in</h1>"]
        self.assertEqual(search_numbers(web, REPO, 10), ([], 0))
        with self.assertRaisesRegex(ValueError, "verify GitHub search"):
            search_numbers(web, REPO, 10)

    def test_report_and_ui_preserve_source_specific_evidence_on_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "index.sqlite3"
            initialize(path)
            with closing(open_database(path)) as db:
                self.check_snapshot(db, Path(folder) / "report.html")

    def check_snapshot(self, db, path):
        web = Mock()
        web.fetch.side_effect = [
            results([42], 1, 1, 1),
            '<script data-target="react-app.embeddedData">{"payload":{"pullRequestsLayoutRoute":'
            '{"pullRequest":{"title":"Refactor","number":42}}}}</script><div class="js-pull-discussion-timeline">'
            '<review-thread-collapsible><a href="/example/project/pull/42/files/aa..bb#diff-abc">Test.java</a>'
            '<table><tr><td data-line-number="111"></td><td class="blob-code blob-code-addition">expectMessage()</td></tr></table>'
            '<div id="discussion_r7"><a class="author" href="/reviewer">reviewer</a>'
            '<clipboard-copy data-dd-action-name="comment.copy_markdown" '
            'value="Some context.&#10;&#10;This is brittle &lt;here&gt;."></clipboard-copy></div>'
            '</review-thread-collapsible></div>',
        ]
        run_id = open_search(db, web, REPO, 10, False)
        self.assertIsNone(current_run(db, REPO, 10))
        collect(db, web, REPO, run_id)
        info = json.loads(db.execute("SELECT provenance FROM web_search_hits").fetchone()[0])
        self.assertEqual((info["author"], info["file_path"], info["reviewed_line"]), ("reviewer", "Test.java", 111))
        self.assertEqual(info["occurrences"][0]["line_number"], 3)
        self.assertEqual(json.loads(db.execute("SELECT provenance FROM brittle_matches").fetchone()[0]), info)
        with patch("search_prs.grade_paragraph", return_value=Grade("test", "Depends on message text.")) as model:
            interpret(db, run_id)
            self.assertEqual(open_search(db, web, REPO, 10, False), run_id)
            collect(db, web, REPO, run_id)
            interpret(db, run_id)
            model.assert_called_once()
            self.assertEqual(model.call_args.args, ("This is brittle <here>.",))
            context = model.call_args.kwargs["context"]
            self.assertEqual(context["reviewed lines"], "+expectMessage()")
            self.assertEqual(context["preceding paragraph"], "Some context.")
        self.assertEqual(web.fetch.call_count, 2)
        report(db, run_id, path)
        page = path.read_text("utf-8")
        for item in ("Test.java", "This is brittle &lt;here&gt;.", "Depends on message text.",
                     PR + "/files/aa..bb#diff-abc", PR + "#discussion_r7"):
            self.assertIn(item, page)
        self.assertIn("Showing 1–1 of 1", render(db, {"grade": "test", "source": "inline_comment"}, "index"))
