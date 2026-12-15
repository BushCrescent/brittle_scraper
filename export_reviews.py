"""Rebuild the offline reports and create a shareable archive from saved reviews."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from case_index import PROMPTS, latest_reviews, publish_index
from case_prompts import RUBRIC, verdict_input
from database import DEFAULT_DB, GRADING_MODEL, ROOT, initialize, open_database
from review_cases import report, saved_case


def guide(example):
    return f"""Brittle test review

Extract the whole ZIP and open test-case-index.html in a browser.
Filter by repository, source, subject or test verdict. Select an explanation
to inspect the matching lines, author, linked evidence and highlighted code.
GitHub links require internet access. The reports and data work offline.

Subject identifies what the author calls brittle. Test verdict checks the
narrower question of whether a test depends on a production detail. Both
are model judgments. Review disagreements and missing sources manually.

data/results.json contains the matching passages and the saved subject requests.
data/occurrences.json has one entry per whole-word occurrence, including repeated
matches on a line. Positions start at one. A missing original line number means
only the saved excerpt or paragraph could be located. Rendered text and search
excerpts can differ from the author's Markdown. Reviewed lines are diff locations.
For source files the author is the last contributor to the line according to Git
blame. For imported issues the original author is shown when the import names one.

prompts.txt contains the subject and test-dependency prompts, including conditional
instructions. The initial verdict prompt and evidence can be checked against the
saved grade cache digest. Per-retry transcripts were not recorded for older verdicts.
The Python folder contains the collection and review scripts for inspection.
The replay examples below use only the Python standard library.

Optional Python demonstration

Run from the extracted folder with Python 3.10 or newer. On macOS use python3.
Inspect the saved subject request with no model running.

python python/classify_subjects.py --input data/results.json --case {example} --show-request

To replay the example, start local Ollama with {GRADING_MODEL} installed.

python python/classify_subjects.py --input data/results.json --case {example}
python python/classify_subjects.py --input data/results.json --case {example} --verdict

The second command reproduces the initial dependency question before validation,
retries and evidence audits. Its answer may differ from the published final verdict.
You can use another case ID shown in the report. The replay writes to the terminal.
"""


def export(db, folder):
    folder.mkdir(parents=True, exist_ok=True)
    with db:
        db.execute("BEGIN")
        rows = list(latest_reviews(db))
        if not rows:
            raise ValueError("No saved reports to export")
        occurrences = []
        files = []
        for run in sorted({row["run_id"] for row in rows}):
            meta = db.execute("""SELECT repo,category_counts,coverage_notes FROM test_case_report_runs
                                 JOIN web_runs ON id=run_id WHERE run_id=?""", (run,)).fetchone()
            repo = meta["repo"]
            name = f"{repo.replace('/', '-')}-test-cases-{run}.html"
            items = [(saved_case(row), dict(row)) for row in db.execute(
                "SELECT * FROM test_case_reviews WHERE run_id=? ORDER BY entry_number", (run,)
            )]
            report(folder / name, repo, items, json.loads(meta["category_counts"]), json.loads(meta["coverage_notes"]))
            files.append(name)
        for row in rows:
            info = row["provenance"]
            for n, hit in enumerate(info["occurrences"], 1):
                occurrences.append({
                    "repo": row["repo"], "run_id": row["run_id"], "entry_number": row["entry_number"],
                    "occurrence": n, "subject": row["subject"], "verdict": row["verdict"],
                    "category": row["category"], "item_url": row["item_url"],
                    "source_url": info.get("verified_source_url", row["source_url"]), "code_url": row["code_url"],
                    **{k: v for k, v in info.items() if k not in ("occurrences", "source_paragraph")},
                    **hit,
                })
            data = verdict_input(row["category"], row["item_url"], row["source_url"], row["mention"],
                                 row["surrounding_text"], row["evidence_origin"], row["code_url"], row["code_excerpt"])
            digest = sha256(json.dumps([GRADING_MODEL, RUBRIC, data], sort_keys=True).encode()).hexdigest()
            cached = db.execute("SELECT result FROM case_grades WHERE digest=?", (digest,)).fetchone()
            row["initial_verdict_digest"] = digest if cached else None
            row["initial_verdict"] = json.loads(cached[0]) if cached else None
        publish_index(db, folder)
    example = next((r for r in rows if r["source_url"].endswith("/4376#discussion_r130052646")), rows[0])
    prompts = "\n\n".join(f"{title}\n{'-' * len(title)}\n{prompt}" for title, prompt in PROMPTS)
    (folder / "prompts.txt").write_text(prompts + "\n", encoding="utf-8")
    archive = folder / "brittle-research.zip"
    with NamedTemporaryFile(dir=folder, delete=False) as stream:
        temp = Path(stream.name)
    try:
        with ZipFile(temp, "w", compression=ZIP_DEFLATED) as bundle:
            for name in ["test-case-index.html", *files]:
                bundle.write(folder / name, name)
            bundle.writestr("README.txt", guide(f"{example['run_id']}:{example['entry_number']}"))
            bundle.write(folder / "prompts.txt", "prompts.txt")
            bundle.writestr("data/results.json", json.dumps(rows, ensure_ascii=False, indent=2))
            bundle.writestr("data/occurrences.json", json.dumps(occurrences, ensure_ascii=False, indent=2))
            for name in (
                "classify_subjects.py", "case_prompts.py", "grade.py", "database.py", "schema.sql",
                "review_cases.py", "refresh_sources.py", "github_web.py", "provenance.py",
                "case_index.py", "code_syntax.py", "search_prs.py", "web_scraper.py", "scraper.py",
                "export_reviews.py", "requirements-web.txt",
            ):
                bundle.write(ROOT / name, "python/" + name)
        temp.replace(archive)
    finally:
        temp.unlink(missing_ok=True)
    print(f"{len(rows)} passages, {len(occurrences)} occurrences. {archive.resolve()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--folder", type=Path, default=ROOT / "data" / "reports")
    args = parser.parse_args()
    initialize(args.db)
    with closing(open_database(args.db)) as connection:
        export(connection, args.folder)
