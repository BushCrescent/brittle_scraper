"""Find public PRs through repository search and explain verified uses of 'brittle'."""

import argparse
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError

from database import DEFAULT_DB, GRADE_LABELS, GRADING_MODEL, ROOT, SOURCE_LABELS, initialize, open_database
from github_web import PublicPages, SITE, read_pull_request, search_numbers, search_url
from grade import grade_paragraph
from scraper import TARGET, TERM, paragraphs
from web_scraper import save_page, status_text


def current_search(db, repo, limit):
    return db.execute("""SELECT r.id FROM web_runs r JOIN web_search_runs s ON s.run_id=r.id
                         WHERE r.repo=? AND r.requested=? ORDER BY r.id DESC LIMIT 1""",
                      (repo, limit)).fetchone()


def open_search(db, web, repo, limit, fresh):
    existing = current_search(db, repo, limit)
    if existing and not fresh:
        return existing["id"]
    numbers, reported = search_numbers(web, repo, limit)
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = current_search(db, repo, limit)
        if existing and not fresh:
            return existing["id"]
        run_id = db.execute("INSERT INTO web_runs(repo,requested) VALUES (?,?)", (repo, limit)).lastrowid
        db.execute("INSERT INTO web_search_runs VALUES (?,?,?)", (run_id, search_url(repo), reported))
        db.executemany("INSERT INTO web_targets(run_id,number,pr_url) VALUES (?,?,?)",
                       ((run_id, n, f"{SITE}{repo}/pull/{n}") for n in numbers))
    print(f"GitHub search reported {reported} PRs. Saved {len(numbers)} distinct candidates.", flush=True)
    return run_id


def collect(db, web, repo, run_id, *, only_number=None):
    targets = db.execute("""SELECT * FROM web_targets WHERE run_id=? AND status IN ('pending','error')
                            AND (? IS NULL OR number=?) ORDER BY number DESC""",
                         (run_id, only_number, only_number)).fetchall()
    consecutive_errors = 0
    for target in targets:
        url, number = target["pr_url"], target["number"]
        context, metadata = {}, {}
        try:
            sources, issues = read_pull_request(web, repo, number, context, metadata)
        except HTTPError as exc:
            if exc.code not in (404, 410):
                raise
            status, detail = "unavailable", str(exc)
        except (ValueError, RuntimeError) as exc:
            status, detail = "error", str(exc)
        else:
            title = sources["pr_title", url]
            hits, matches = [], []
            for (kind, source), body in sources.items():
                if not TERM.search(body):
                    continue
                blocks = list(paragraphs(body))
                for i, (ordinal, paragraph) in enumerate(blocks):
                    if not TERM.search(paragraph):
                        continue
                    before = blocks[i - 1][1][-650:] if i else ""
                    after = blocks[i + 1][1][:650] if i + 1 < len(blocks) else ""
                    diff = context.get(source, ("", url + "/files", ""))
                    match = (kind, source, ordinal, paragraph)
                    matches.append(match)
                    hits.append((run_id, number, *match, title, before, after, *diff))
            status = save_page(db, run_id, repo, target, sources, matches, issues,
                               search_hits=hits, metadata=metadata)
            print(f"{url}  {status}, {len(hits)} verified paragraphs", flush=True)
            consecutive_errors = 0
            continue
        with db:
            db.execute("UPDATE web_targets SET status=?,detail=? WHERE run_id=? AND number=? AND status IN ('pending','error')",
                       (status, detail, run_id, number))
        print(f"{url}  {status}: {detail}", file=sys.stderr, flush=True)
        consecutive_errors = consecutive_errors + 1 if status == "error" else 0
        if consecutive_errors >= 3:
            raise RuntimeError("Three consecutive PR pages could not be parsed. The snapshot is saved.")


def interpret(db, run_id):
    rows = db.execute("""SELECT rowid, * FROM web_search_hits WHERE run_id=? AND category IS NULL
                         ORDER BY number, source_url, paragraph_number""", (run_id,)).fetchall()
    failures = 0
    for row in rows:
        context = {"PR title": row["pr_title"][:400], "preceding paragraph": row["before_text"],
                   "following paragraph": row["after_text"], "reviewed file": row["file_label"][:350],
                   "reviewed lines": row["diff_excerpt"][-1600:]}
        try:
            grade = grade_paragraph(row["paragraph_text"], context=context)
        except ValueError as exc:
            print(f"{row['source_url']} remains ungraded: {exc}", file=sys.stderr, flush=True)
            failures += 1
            continue
        with db:
            db.execute("UPDATE web_search_hits SET category=?,reason=? WHERE rowid=?",
                       (grade.category, grade.reason, row["rowid"]))
        print(f"#{row['number']}  interpreted as {grade.category}", flush=True)
    if failures:
        raise RuntimeError(f"{failures} interpretations are pending. Repeat the command to retry.")


def report(db, run_id, path):
    with db:
        db.execute("BEGIN")
        run = db.execute("""SELECT * FROM web_runs JOIN web_search_runs ON run_id=id WHERE id=?""",
                         (run_id,)).fetchone()
        hits = db.execute("""SELECT h.*, t.pr_url FROM web_search_hits h JOIN web_targets t USING(run_id, number)
                             WHERE run_id=? ORDER BY number DESC, source_url, paragraph_number""", (run_id,)).fetchall()
        exceptions = db.execute("""SELECT t.* FROM web_targets t WHERE run_id=? AND
            (status!='complete' OR NOT EXISTS (SELECT 1 FROM web_search_hits h WHERE h.run_id=t.run_id
             AND h.number=t.number)) ORDER BY number DESC""", (run_id,)).fetchall()
        status = status_text(db, run_id)
    def link(url, label):
        return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'
    total_prs = len({h["number"] for h in hits})
    categories = Counter(h["category"] for h in hits if h["category"] is not None)
    graded = sum(categories.values())
    summary = f"{len(hits)} verified paragraphs across {total_prs} PRs. {graded} interpreted by {GRADING_MODEL}."
    parts = ['<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">',
             '<title>Brittle discussion report</title><style>body{max-width:58rem;margin:2rem auto;padding:0 1rem;'
             'font:1rem/1.5 system-ui;color:#192d3d;overflow-wrap:anywhere}article{border-top:1px solid #bbb;padding:1rem 0}'
             'pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f5f6;padding:1rem}a{color:#07559c}'
             'small{color:#405567}</style><main>', f"<h1>{escape(run['repo'])} &middot; brittle</h1>",
             f"<p>{escape(summary)}</p><p>{link(run['search_url'], 'Repository search')} reported {run['reported']} PRs. "
             f"{escape(status)}</p>"]
    if categories:
        counts = " &middot; ".join(f"{escape(label)} ({categories[key]})" for key, label in GRADE_LABELS.items())
        parts.append(f"<p>{counts}</p>")
    for h in hits:
        title = link(h["pr_url"], f"#{h['number']} {h['pr_title']}")
        source = link(h["source_url"], SOURCE_LABELS[h["source_kind"]])
        assessment = escape(GRADE_LABELS.get(h["category"], "Pending interpretation"))
        parts.extend([f"<article><h2>{title}</h2><p>{source} &middot; Paragraph {h['paragraph_number']}</p>",
                      f"<pre>{escape(h['paragraph_text'])}</pre><p><strong>{assessment}</strong> "
                      f"{escape(h['reason'] or '')}</p>"])
        if h["diff_excerpt"]:
            parts.append(f"<details><summary>Reviewed lines</summary><pre>{escape(h['diff_excerpt'])}</pre></details>")
        parts.append(f"<p>{link(h['diff_url'], h['file_label'] or 'PR files changed')}</p></article>")
    if exceptions:
        parts.append("<h2>Coverage notes</h2><ul>")
        for t in exceptions:
            note = "No whole-word match in the retrieved text" if t["status"] == "complete" else t["status"]
            parts.append(f"<li>{link(t['pr_url'], '#' + str(t['number']))} &middot; "
                         f"{escape(note)} {escape(t['detail'])}</li>")
        parts.append("</ul>")
    parts.append("</main></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False) as out:
        out.write("\n".join(parts))
    try:
        os.replace(out.name, path)
    finally:
        Path(out.name).unlink(missing_ok=True)
    print(status, summary, f"Report: {path.resolve()}", sep="\n", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", help="public GitHub repository, OWNER/REPO")
    parser.add_argument("--limit", type=int, default=1000, help="maximum distinct search candidates (default 1000)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="show saved progress without making requests")
    group.add_argument("--new-run", action="store_true", help="search again and freeze a new result set")
    parser.add_argument("--report", type=Path, help="output HTML report path")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    valid = TARGET.fullmatch(args.repo)
    if not valid or valid[2] or any(p in (".", "..") for p in args.repo.split("/")) or args.limit < 1:
        parser.error("use OWNER/REPO and a positive --limit")
    if args.report and args.report.resolve() == args.db.resolve():
        parser.error("choose different paths for the discussion report and the database")
    initialize(args.db)
    with closing(open_database(args.db)) as db:
        if args.status:
            snapshot = current_search(db, args.repo, args.limit)
            if snapshot:
                print(status_text(db, snapshot["id"]))
                total, graded = db.execute("SELECT count(*),count(category) FROM web_search_hits WHERE run_id=?",
                                           (snapshot["id"],)).fetchone()
                print(f"{total} verified paragraphs, {graded} interpreted.")
            else:
                print("No matching repository search has started.")
            return
        web = PublicPages()
        run_id = open_search(db, web, args.repo, args.limit, args.new_run)
        path = args.report or ROOT / "data" / "reports" / f"{args.repo.replace('/', '-')}-brittle-{run_id}.html"
        try:
            collect(db, web, args.repo, run_id)
            interpret(db, run_id)
        finally:
            report(db, run_id, path)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
        sys.exit(str(exc))
