import importlib.util
import sqlite3
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

if importlib.util.find_spec("lxml") is None:
    raise unittest.SkipTest("Install requirements-web.txt to test the web scraper")

from database import ROOT
from github_web import PublicPages, latest_numbers, read_pull_request
from web_scraper import extract, open_run, request_read, run, save_page


PR = "https://github.com/example/project/pull/42"
PAGE = """
<script data-target="react-app.embeddedData">{"payload":{"pullRequestsLayoutRoute":{
"pullRequest":{"title":"Fix the brittle parser","number":42}}}}</script>
<div class="js-pull-discussion-timeline"><div id="pullrequest-100"><clipboard-copy
 data-dd-action-name="pr.description.copy_markdown" value="No hits here"></clipboard-copy></div>
<div id="issuecomment-123"><clipboard-copy data-dd-action-name="comment.copy_markdown"
 value="Earlier paragraph.&#10;&#10;This BRITTLE assertion&#10;uses &lt;clock&gt;."></clipboard-copy></div>
<form class="js-ajax-pagination" method="get" action="/example/project/pull/42/timeline_more_items?after=1"></form>
<include-fragment src="/example/project/pull/42/reviews/888"></include-fragment>
<include-fragment src="/example/project/issues/42/edit_form"></include-fragment></div>
"""


class WebScraperTests(unittest.TestCase):
    def test_unavailable_prs_do_not_stop_the_next_scan(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript((ROOT / "schema.sql").read_text())
        pages = [HTTPError(PR, 404, "Not found", {}, None) for _ in range(3)]
        pages.append(({("pr_title", PR): "Readable title"}, []))
        with (patch("web_scraper.latest_numbers", return_value=[45, 44, 43, 42]),
              patch("web_scraper.request_read", return_value=[]),
              patch("web_scraper.read_pull_request", side_effect=pages)):
            run(db, "example/project", 4, False)
        self.assertEqual(dict(db.execute("SELECT status,count(*) FROM web_targets GROUP BY status")),
                         {"unavailable": 3, "complete": 1})

    def test_only_local_assignment_can_trigger_the_read_tool(self):
        def call(n):
            return {"tool_calls": [{"function": {"name": "read_public_pull_request", "arguments": {"number": n}}}]}
        with patch("web_scraper.local_chat", side_effect=[call(99), call(42)]):
            self.assertEqual(request_read("example/project", 42)[-1], call(42))

    def test_public_sources_and_partial_pagination(self):
        def fetch(url, parent=None):
            if url == PR:
                return PAGE
            self.assertEqual(parent, PR)
            if url.endswith("/reviews/888"):
                raise HTTPError(url, 404, "Not found", {}, None)
            self.assertEqual(url, PR + "/timeline_more_items?after=1")
            return '<div id="discussion_r124"><clipboard-copy data-dd-action-name="comment.copy_markdown" value="brittle in review"></clipboard-copy></div>'
        sources, issues = read_pull_request(Mock(fetch=fetch), "example/project", 42)
        self.assertEqual(sources["inline_comment", PR + "#discussion_r124"], "brittle in review")
        self.assertEqual(sources["pr_title", PR], "Fix the brittle parser")
        self.assertIn("HTTP 404", issues[0])
        # A fabricated model index gets a retry. Only source text is saved.
        with patch("web_scraper.local_chat", side_effect=[
            {"content": '{"ids":[99]}'}, {"content": '{"ids":[2,3,4]}'},
        ]):
            rows = extract([], sources)
        self.assertIn(("conversation_comment", PR + "#issuecomment-123", 2,
                       "This BRITTLE assertion\nuses <clock>."), rows)
        self.assertEqual(len(rows), 3)

    def test_snapshot_is_numeric_frozen_and_partial_saves_preserve_missing_sources(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript((ROOT / "schema.sql").read_text())
        listing = Mock(returncode=0, stdout="sha\trefs/pull/9/head\nsha\trefs/pull/42/head\nsha\trefs/pull/10/head\n")
        with patch("github_web.subprocess.run", return_value=listing):
            self.assertEqual(latest_numbers("example/project", 2), [42, 10])
        with patch("web_scraper.latest_numbers", return_value=[42, 10]) as refs:
            run_id = open_run(db, "example/project", 2, False)
            self.assertEqual(run_id, open_run(db, "example/project", 2, False))
            refs.assert_called_once()
        target = db.execute("SELECT * FROM web_targets WHERE number=42").fetchone()
        old = ("review", PR + "#pullrequestreview-123", 1, "old brittle discussion")
        save_page(db, run_id, "example/project", target, {}, [old], [])
        title = ("pr_title", PR, 1, "brittle code")
        save_page(db, run_id, "example/project", target, {("pr_title", PR): title[3]}, [title], ["404"])
        self.assertEqual(db.execute("SELECT count(*) FROM brittle_matches").fetchone()[0], 2)
        self.assertEqual(db.execute("SELECT status FROM web_targets WHERE number=42").fetchone()[0], "partial")
        save_page(db, run_id, "example/project", target, {}, [], [])
        self.assertEqual(db.execute("SELECT count(*) FROM brittle_matches").fetchone()[0], 0)

    def test_throttle_waits_for_retry_after(self):
        client = PublicPages()
        failure = HTTPError(PR, 429, "rate limited", {"Retry-After": "90"}, None)
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b"<html></html>"
        response.headers.get_content_type.return_value = "text/html"
        client.opener.open = Mock(side_effect=[failure, response])
        with patch("github_web.time.sleep") as sleep, patch("github_web.time.monotonic", return_value=10):
            self.assertEqual(client.fetch(PR), "<html></html>")
            self.assertEqual(sleep.call_args.args, (90,))
