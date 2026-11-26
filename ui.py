"""Serve the local brittle match explorer."""

import argparse
import math
import re
import sqlite3
from contextlib import closing
from functools import partial
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlencode, urlsplit

from database import DEFAULT_DB, GRADE_LABELS, GRADING_MODEL, ROOT, RUBRIC_VERSION, SOURCE_LABELS, initialize, open_database


PAGE_SIZE = 20
WEB = ROOT / "web"
TEMPLATE = Template((WEB / "index.html").read_text(encoding="utf-8"))
HIGHLIGHT = re.compile(r"(\bbrittle\b)", re.IGNORECASE)


def highlight(text):
    return HIGHLIGHT.sub(r"<mark>\1</mark>", escape(text))


def link(url, label):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "github.com":
        return escape(label)
    return f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{escape(label)}</a>'


def options(choices, selected):
    return "".join(
        f'<option value="{escape(value)}"{" selected" if value == selected else ""}>{escape(label)}</option>'
        for value, label in choices
    )


def display_row(row):
    body = row["paragraph_text"]
    if len(body) > 360:
        # Center the preview on the hit even when a very long paragraph ends with it.
        hit = HIGHLIGHT.search(body)
        start = max(0, hit.start() - 65) if hit else 0
        excerpt = ("…" if start else "") + body[start:start + 200]
        if start + 200 < len(body):
            excerpt += "…"
        paragraph = (
            '<details><summary><span class="excerpt">' + highlight(excerpt)
            + '</span><span class="expand">Full paragraph</span></summary>'
            + '<div class="verbatim">' + highlight(body) + '</div></details>'
        )
    else:
        paragraph = '<div class="verbatim">' + highlight(body) + '</div>'
    repo = urlsplit(row["repo_url"]).path.strip("/")
    number = row["pr_url"].rstrip("/").rsplit("/", 1)[-1]
    kind = row["source_kind"]
    source = link(row["source_url"], SOURCE_LABELS[kind])
    category = row["category"]
    if category is None:
        assessment = '<span class="grade pending">Ungraded</span>'
    else:
        assessment = (
            f'<span class="grade {escape(category)}">{escape(GRADE_LABELS[category])}</span>'
            f'<span class="reason">{escape(row["reason"])}</span>'
        )
    return (
        f'<tr><td class="paragraph">{paragraph}<div class="assessment">{assessment}</div></td>'
        f'<td class="repository" data-label="Repository">{link(row["repo_url"], repo)}</td>'
        f'<td class="pull" data-label="Pull request">{link(row["pr_url"], "#" + number)}</td>'
        f'<td data-label="Source"><span class="tag {escape(kind)}">{source}</span></td></tr>'
    )


def render(db, params, db_name):
    q = params.get("q", "").strip()
    repo = params.get("repo", "")
    kind = params.get("source", "")
    grade = params.get("grade", "")
    filters, values = [], []
    if q:
        if re.fullmatch(r"#\d+", q):
            filters.append("pr_url LIKE ?")
            values.append("%/pull/" + q[1:])
        else:
            filters.append("instr(lower(m.paragraph_text), lower(?)) > 0")
            values.append(q)
    if repo:
        filters.append("repo_url = ?")
        values.append(repo)
    if kind:
        filters.append("m.source_kind = ?")
        values.append(kind)
    category = "COALESCE(s.category, g.category)"
    if grade == "pending":
        filters.append(f"{category} IS NULL")
    elif grade == "relevant":
        filters.append(f"{category} IN ('code', 'test', 'both')")
    elif grade:
        filters.append(f"{category} = ?")
        values.append(grade)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    joined = """ FROM brittle_matches m LEFT JOIN paragraph_grades g
                 ON g.paragraph_text = m.paragraph_text AND g.model = ? AND g.rubric_version = ?
                 LEFT JOIN web_search_hits s ON s.rowid = (
                     SELECT h.rowid FROM web_search_hits h WHERE h.source_url=m.source_url
                     AND h.source_kind=m.source_kind AND h.paragraph_number=m.paragraph_number
                     AND h.paragraph_text=m.paragraph_text ORDER BY h.run_id DESC LIMIT 1)"""
    values = [GRADING_MODEL, RUBRIC_VERSION, *values]
    db.execute("BEGIN")
    totals = db.execute(
        "SELECT count(*), count(DISTINCT pr_url), count(DISTINCT repo_url) FROM brittle_matches"
    ).fetchone()
    scanned = db.execute("""SELECT count(*) FROM (
        SELECT pr_url FROM scanned_prs UNION SELECT pr_url FROM web_targets WHERE status IN ('complete','partial')
    )""").fetchone()[0]
    web_run = db.execute("SELECT id, repo FROM web_runs ORDER BY id DESC LIMIT 1").fetchone()
    progress = ""
    if web_run:
        counts = dict(db.execute("SELECT status,count(*) FROM web_targets WHERE run_id=? GROUP BY status",
                                 (web_run["id"],)))
        progress = (f'<p>Latest web run · {escape(web_run["repo"])} · {sum(counts.values()):,} selected · '
                    f'{counts.get("complete", 0):,} complete · {counts.get("partial", 0):,} partial · '
                    f'{counts.get("pending", 0):,} pending · '
                    f'{counts.get("unavailable", 0) + counts.get("error", 0):,} unavailable or failed</p>')
    repos = [r[0] for r in db.execute("SELECT DISTINCT repo_url FROM brittle_matches ORDER BY repo_url")]
    count = db.execute("SELECT count(*)" + joined + where, values).fetchone()[0]
    pages = max(1, math.ceil(count / PAGE_SIZE))
    raw_page = params.get("page", "1")
    page = min(pages, max(1, int(raw_page))) if re.fullmatch(r"[0-9]{1,9}", raw_page) else 1
    offset = (page - 1) * PAGE_SIZE
    rows = db.execute(
        f"SELECT m.*, {category} AS category, COALESCE(s.reason, g.reason) AS reason" + joined + where +
        " ORDER BY m.repo_url, m.pr_url, m.source_kind, m.source_node_id, m.paragraph_number LIMIT ? OFFSET ?",
        [*values, PAGE_SIZE, offset],
    ).fetchall()
    db.commit()

    def page_link(n, label):
        if not 1 <= n <= pages:
            return f'<span class="page-button disabled" aria-disabled="true">{label}</span>'
        args = {k: v for k, v in [("q", q), ("repo", repo), ("source", kind), ("grade", grade)] if v}
        args["page"] = n
        return f'<a class="page-button" href="/?{escape(urlencode(args))}">{label}</a>'

    if rows:
        table_rows = "".join(display_row(row) for row in rows)
        showing = f"Showing {offset + 1:,}–{offset + len(rows):,} of {count:,}"
    else:
        hint = "Try another search or clear your filters." if filters else "Run the scraper to add matching paragraphs."
        table_rows = f'<tr><td colspan="4" class="empty"><strong>No matching paragraphs</strong>{hint}</td></tr>'
        showing = "Showing 0 results"
    return TEMPLATE.substitute(
        db_name=escape(db_name), paragraphs=f"{totals[0]:,}", prs=f"{totals[1]:,}",
        repos=f"{totals[2]:,}", scanned=f"{scanned:,}", progress=progress, q=escape(q),
        repo_options=options([(r, urlsplit(r).path.strip("/")) for r in repos], repo),
        source_options=options(SOURCE_LABELS.items(), kind),
        grade_options=options([("relevant", "2/2 · All relevant"), *GRADE_LABELS.items(), ("pending", "Ungraded")], grade),
        clear='<a class="clear" href="/">Clear filters</a>' if filters else "",
        count=f"{count:,}", rows=table_rows, showing=showing,
        previous=page_link(page - 1, "Previous"), following=page_link(page + 1, "Next"),
    )


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, db_path, **kwargs):
        self.db_path = db_path
        super().__init__(*args, **kwargs)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            params = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                with closing(open_database(self.db_path)) as db:
                    content = render(db, params, self.db_path.name).encode("utf-8")
            except sqlite3.Error:
                self.send_error(503, "The index is unavailable. Try again shortly.")
                return
            mime = "text/html; charset=utf-8"
        elif url.path == "/style.css":
            content, mime = (WEB / "style.css").read_bytes(), "text/css; charset=utf-8"
        elif url.path == "/favicon.svg":
            content, mime = (WEB / "favicon.svg").read_bytes(), "image/svg+xml"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    initialize(args.db)
    with ThreadingHTTPServer(("127.0.0.1", args.port), partial(Handler, db_path=args.db)) as server:
        print(f"Match explorer: http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
