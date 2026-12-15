"""Collect GitHub PR paragraphs containing the whole word 'brittle'."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import date
from http.client import IncompleteRead
from itertools import islice
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from database import DEFAULT_DB, initialize, open_database
from grade import grade_pending
from provenance import locate, paragraph_locations


TERM = re.compile(r"\bbrittle\b", re.IGNORECASE)
TARGET = re.compile(r"([\w.-]+/[\w.-]+)(?:#([1-9]\d*))?", re.ASCII)
API = "https://api.github.com"


def github_token():
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        return token
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


class GitHub:
    def __init__(self, token):
        self.headers = {"Accept": "application/vnd.github+json", "User-Agent": "brittle-index"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def wait_for_quota(self, delay):
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if "Authorization" not in self.headers:
                token = github_token()
                if token:
                    self.headers["Authorization"] = f"Bearer {token}"
                    print("Using authenticated GitHub quota.", flush=True)
                    return
            time.sleep(min(60, max(0, deadline - time.monotonic())))

    def get(self, url):
        if urlsplit(url).netloc != "api.github.com" or urlsplit(url).scheme != "https":
            raise ValueError("Unexpected GitHub API URL")
        for attempt in range(5):
            try:
                with urlopen(Request(url, headers=self.headers), timeout=40) as response:
                    return json.load(response), response.headers.get("Link", "")
            except HTTPError as error:
                detail = error.read().decode(errors="replace")[:1000]
                delay = 2 ** attempt
                if error.code in (403, 429):
                    if "Retry-After" in error.headers:
                        delay = max(1, int(error.headers["Retry-After"]))
                    elif error.headers.get("x-ratelimit-remaining") == "0":
                        delay = max(1, int(error.headers["x-ratelimit-reset"]) - int(time.time()) + 1)
                    elif error.code == 429 or "secondary rate limit" in detail.lower():
                        delay = 60 * 2 ** attempt
                    else:
                        raise RuntimeError(f"GitHub returned {error.code} for {url}: {detail}") from error
                elif error.code not in (500, 502, 503, 504):
                    raise RuntimeError(f"GitHub returned {error.code} for {url}: {detail}") from error
                reason = f"HTTP {error.code}"
            except (URLError, TimeoutError, IncompleteRead, ConnectionError) as error:
                reason, delay = str(error), 2 ** attempt
            if attempt < 4:
                print(f"{reason}. Retrying in {delay}s.", file=sys.stderr, flush=True)
                self.wait_for_quota(delay)
        raise RuntimeError(f"Could not fetch {url} after 5 attempts: {reason}")

    def items(self, path):
        url = API + path + ("&" if "?" in path else "?") + "per_page=100"
        while url:
            items, links = self.get(url)
            yield from items
            next_page = re.search(r'<([^>]+)>;\s*rel="next"', links)
            url = next_page.group(1) if next_page else None


def paragraphs(body):
    for number, text, _ in paragraph_locations(body or ""):
        yield number, text


def matching_paragraphs(body):
    return ((position, text) for position, text in paragraphs(body) if TERM.search(text))


def sources(api, pr):
    repo = pr["base"]["repo"]["full_name"]
    number = pr["number"]
    yield "pr_title", pr, pr["title"]
    yield "pr_body", pr, pr["body"]
    endpoints = [
        ("conversation_comment", f"/repos/{repo}/issues/{number}/comments", "comments"),
        ("review", f"/repos/{repo}/pulls/{number}/reviews", None),
        ("inline_comment", f"/repos/{repo}/pulls/{number}/comments", "review_comments"),
    ]
    for kind, endpoint, count_field in endpoints:
        if count_field and pr.get(count_field) == 0:
            continue
        for item in api.items(endpoint):
            yield kind, item, item["body"]


def scan_pr(db, api, pr, refresh):
    node, url, updated = pr["node_id"], pr["html_url"], pr["updated_at"]
    previous = db.execute("SELECT updated_at FROM scanned_prs WHERE node_id = ?", (node,)).fetchone()
    if previous and previous[0] == updated and not refresh:
        return None
    repo_url = pr["base"]["repo"]["html_url"]
    rows = {}
    for kind, source, body in sources(api, pr):
        for number, paragraph, first in paragraph_locations(body or ""):
            if not TERM.search(paragraph):
                continue
            key = source["node_id"], kind, number
            provenance = locate(
                paragraph, source_kind=kind, basis="Title" if kind == "pr_title" else "Markdown",
                author=(source.get("user") or {}).get("login"), paragraph_number=number,
                start_line=first, file_path=source.get("path"),
                reviewed_line=source.get("line") or source.get("original_line"), review_side=source.get("side"),
            )
            rows[key] = (repo_url, url, source["html_url"], *key, paragraph, json.dumps(provenance))
    # Network failures leave the last complete snapshot intact. Re-fetching also
    # removes matches from edited or deleted sources for this PR.
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT pr_url, updated_at FROM scanned_prs WHERE node_id = ?", (node,)).fetchone()
        if old and old["updated_at"] > updated:
            return None
        db.execute("DELETE FROM brittle_matches WHERE pr_url = ?", (url,))
        if old and old["pr_url"] != url:
            db.execute("DELETE FROM brittle_matches WHERE pr_url = ?", (old["pr_url"],))
        db.executemany(
            """INSERT INTO brittle_matches
               (repo_url, pr_url, source_url, source_node_id, source_kind, paragraph_number, paragraph_text, provenance)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            rows.values(),
        )
        db.execute(
            """INSERT INTO scanned_prs (node_id, pr_url, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(node_id) DO UPDATE SET pr_url=excluded.pr_url, updated_at=excluded.updated_at""",
            (node, url, updated),
        )
    return len(rows)


def pull_requests(api, repo, number, since, until):
    if number:
        pr, _ = api.get(f"{API}/repos/{repo}/pulls/{number}")
        yield pr
        return
    for pr in api.items(f"/repos/{repo}/pulls?state=all&sort=created&direction=desc"):
        created = date.fromisoformat(pr["created_at"][:10])
        if since and created < since:
            return
        if not until or created <= until:
            yield pr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="+", help="OWNER/REPO or OWNER/REPO#123")
    parser.add_argument("--limit", type=int, help="maximum PRs visited per repository in this run")
    parser.add_argument("--since", type=date.fromisoformat, help="earliest PR creation date, YYYY-MM-DD")
    parser.add_argument("--until", type=date.fromisoformat, help="latest PR creation date, YYYY-MM-DD")
    parser.add_argument("--refresh", action="store_true", help="re-fetch even when the PR timestamp is unchanged")
    parser.add_argument("--no-grade", action="store_true", help="collect only; run grade.py later")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    targets = [TARGET.fullmatch(value) for value in args.targets]
    if not all(targets):
        parser.error("each target must be OWNER/REPO or OWNER/REPO#123")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.since and args.until and args.since > args.until:
        parser.error("--since must be on or before --until")
    if (args.since or args.until) and any(target[2] for target in targets):
        parser.error("date ranges apply to repository targets only")

    initialize(args.db)
    db = open_database(args.db)
    api = GitHub(github_token())
    stats = Counter()
    try:
        for target in targets:
            repo, number = target.groups()
            candidates = pull_requests(api, repo, number, args.since, args.until)
            for pr in islice(candidates, args.limit):
                count = scan_pr(db, api, pr, args.refresh)
                if count is None:
                    stats["skipped"] += 1
                else:
                    stats["scanned"] += 1
                    stats["matches"] += count
                    print(f"{pr['html_url']}  {count} matching paragraphs", flush=True)
                    if count and not args.no_grade:
                        try:
                            grade_pending(db)
                        except RuntimeError as exc:
                            print(f"Grading deferred; collection will continue. {exc}", file=sys.stderr, flush=True)
        print(f"Scanned {stats['scanned']} PRs, skipped {stats['skipped']} unchanged, "
              f"found {stats['matches']} matching paragraphs in this run.", flush=True)
        if not args.no_grade:
            print(f"Grading complete. {grade_pending(db)} new grades.")
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, sqlite3.Error, ValueError) as exc:
        sys.exit(str(exc))
