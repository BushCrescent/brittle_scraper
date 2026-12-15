"""Recover bylines and locations for saved reviews without changing their model inputs."""

import argparse
from collections import Counter
from contextlib import closing
from itertools import groupby
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit

from lxml import html

from database import DEFAULT_DB, initialize, open_database
from github_web import PublicPages, read_pull_request, read_sources
from grade import TERM
from provenance import locate, paragraph_locations
from review_cases import blame_author, get_patch, other_cases, resolve_file_path, saved_case


def pr_sources(web, repo, number):
    metadata = {}
    sources, _ = read_pull_request(web, repo, number, metadata=metadata)
    yield from matching_sources(sources, metadata)


def matching_sources(sources, metadata):
    for (kind, url), body in sources.items():
        for ordinal, text, first in paragraph_locations(body):
            if TERM.search(text):
                yield url, text, locate(text, source_kind=kind, start_line=first,
                                        paragraph_number=ordinal, **metadata[kind, url])


def public_page_only(page):
    """Keep the isolated browser on GitHub's website and static assets."""
    def restrict(route):
        req = route.request
        url = urlsplit(req.url)
        if (req.method == "GET" and url.scheme == "https"
                and url.hostname in ("github.com", "github.githubassets.com")
                and not url.path.startswith("/api/") and "graphql" not in url.path.lower()
                and req.resource_type not in ("image", "media", "font")):
            route.continue_()
        else:
            route.abort()
    page.route("**/*", restrict)


def expand_threads(page):
    page.wait_for_selector(".js-pull-discussion-timeline", state="attached", timeout=8000)
    more = page.locator('form.js-ajax-pagination button.ajax-pagination-btn:visible')
    # Buttons disappear as their forms are replaced. Re-query after each click.
    for _ in range(12):
        if not more.count():
            break
        button = more.first
        form = button.locator("xpath=ancestor::form[1]")
        action = form.get_attribute("action") or ""
        if not re.search(r"/(?:timeline_more_items|reviews/\d+/more_threads)(?:\?|$)", action):
            break
        button.click(timeout=4000)
        page.wait_for_timeout(2000)
        if more.count() and more.first.locator("xpath=ancestor::form[1]").get_attribute("action") == action:
            break


def scrapling_refresh(db, repo=None):
    """Retry only unresolved PR excerpts using a JavaScript-rendered public page."""
    from scrapling.fetchers import DynamicSession

    rows = db.execute("""
        SELECT t.*,r.repo FROM test_case_reviews t JOIN web_runs r ON t.run_id=r.id
        WHERE (? IS NULL OR r.repo=?) AND t.category='Pull requests'
        AND t.surrounding_text='GitHub search excerpt only'
        AND json_extract(t.provenance,'$.verified_source_url') IS NULL
        AND t.run_id IN (SELECT max(id) FROM web_runs JOIN test_case_report_runs ON run_id=id GROUP BY repo)
        ORDER BY t.run_id, t.entry_number
    """, (repo, repo)).fetchall()
    recovered = 0
    with DynamicSession(real_chrome=True, headless=True, google_search=False, timeout=30000,
                        page_setup=public_page_only, page_action=expand_threads,
                        additional_args={"service_workers": "block"}) as browser:
        for i, row in enumerate(rows, 1):
            url = row["item_url"]
            if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", url):
                raise ValueError("Unexpected saved PR URL")
            if i > 1:
                time.sleep(2)
            response = browser.fetch(url)
            if response.status in (429, 403):
                raise RuntimeError("GitHub throttled the browser. Run again later to resume.")
            if response.status != 200 or response.url != url:
                print(f"{i}/{len(rows)}  unavailable  {url}", flush=True)
                continue
            metadata = {}
            sources, _ = read_sources(html.fromstring(response.body.decode("utf-8")), url, metadata)
            info = recover(row, list(matching_sources(sources, metadata)))
            if info:
                info["retrieved_by"] = "Scrapling"
                update(db, row, info)
                recovered += 1
            print(f"{i}/{len(rows)}  {recovered} recovered  {url}", flush=True)
    print(f"Recovered {recovered} of {len(rows)} unresolved excerpts.")


def candidates(web, repo, row):
    category = row["category"]
    ref = row["item_url"].rsplit("/", 1)[1]
    if category == "Pull requests":
        yield from pr_sources(web, repo, int(ref))
    else:
        key = ref if category == "Commits" else int(ref)
        for case in other_cases(web, repo, category.lower(), {key: ""}, [], with_code=False):
            yield case.source, case.mention, case.provenance


def recover(row, sources):
    """Never attribute an excerpt to the PR owner just because it links to the PR."""
    if row["surrounding_text"] == "GitHub search excerpt only":
        # GitHub search wraps lines and strips punctuation. Require a unique matching
        # phrase around the keyword before linking the original full paragraph.
        words = re.findall(r"\w+", row["mention"].casefold())
        if "brittle" not in words:
            return None
        index = words.index("brittle")
        window = words[max(0, index - 5):index + 6]
        if len(window) < 5:
            return None
        phrase = " " + " ".join(window) + " "
        found = [(url, text, info) for url, text, info in sources
                 if phrase in " " + " ".join(re.findall(r"\w+", text.casefold())) + " "]
        if len(found) == 1:
            url, text, info = found[0]
            return {**info, "verified_source_url": url, "source_paragraph": text}
        return None
    matches = [info for url, text, info in sources
               if url == row["source_url"] and text == row["mention"]]
    if len(matches) == 1:
        return matches[0]
    return None


def update(db, row, info):
    raw = json.dumps(info, ensure_ascii=False)
    with db:
        changed = db.execute("""
            UPDATE test_case_reviews SET provenance=?
            WHERE run_id=? AND entry_number=? AND source_url=? AND mention=?
        """, (raw, row["run_id"], row["entry_number"], row["source_url"], row["mention"]))
        if not changed.rowcount:
            raise RuntimeError("Review changed while refreshing sources. Retry the command.")
        if row["category"] == "Pull requests" and info.get("paragraph_number"):
            key = (row["source_url"], info["source_kind"], info["paragraph_number"], row["mention"])
            db.execute("""UPDATE web_search_hits SET provenance=? WHERE run_id=? AND source_url=?
                          AND source_kind=? AND paragraph_number=? AND paragraph_text=?""",
                       (raw, row["run_id"], *key))
            db.execute("""UPDATE brittle_matches SET provenance=? WHERE source_url=? AND source_kind=?
                          AND paragraph_number=? AND paragraph_text=?""", (raw, *key))


def refresh(db, web, repo=None):
    rows = db.execute("""
        SELECT t.*,r.repo FROM test_case_reviews t JOIN web_runs r ON t.run_id=r.id
        WHERE (? IS NULL OR r.repo=?) AND t.run_id IN (
            SELECT max(id) FROM web_runs JOIN test_case_report_runs ON run_id=id GROUP BY repo
        ) ORDER BY t.run_id,t.item_url,t.entry_number
    """, (repo, repo)).fetchall()
    totals = Counter()
    for item, group in groupby(rows, key=lambda row: row["item_url"]):
        records = list(group)
        first = records[0]
        sources = []
        if first["category"] != "Code":
            try:
                sources = list(candidates(web, first["repo"], first))
            except (HTTPError, ValueError, RuntimeError) as exc:
                print(item, exc, flush=True)
        patch = None
        for row in records:
            case = saved_case(row)
            if case.category == "Code":
                number = int(case.source.rsplit("#L", 1)[1])
                author, link = blame_author(web, item, number, case.mention)
                info = locate(case.mention, source_kind="code", basis="Source file", file_path=case.context,
                              author=author, blame_url=link, start_line=number)
            else:
                info = recover(row, sources)
            if not info or (case.provenance.get("author") and not info["author"]):
                info = case.provenance
            if case.category == "Pull requests" and (info.get("file_path") or "").startswith("..."):
                if patch is None:
                    patch = get_patch(web, first["repo"], "pull", item.rsplit("/", 1)[1], [])
                resolve_file_path(info, info.get("review_url") or case.code_link, patch)
                if (info.get("file_path") or "").startswith("...") and case.provenance.get("file_path"):
                    info["file_path"] = case.provenance["file_path"]
            update(db, row, info)
            totals[info["basis"]] += 1
            if info["author"]:
                totals["With author"] += 1
    print(dict(totals))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--repo")
    parser.add_argument("--scrapling", action="store_true", help="render unresolved PRs with Scrapling and Chrome")
    args = parser.parse_args()
    initialize(args.db)
    with closing(open_database(args.db)) as db:
        if args.scrapling:
            scrapling_refresh(db, args.repo)
        else:
            refresh(db, PublicPages(), args.repo)
