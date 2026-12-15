import json
import sqlite3
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "brittle.sqlite3"
GRADING_MODEL = "qwen3:8b"
RUBRIC_VERSION = 3
# The score measures relevance to code/test quality, independent of severity.
GRADE_LABELS = {
    "code": "2/2 · Code",
    "test": "2/2 · Test",
    "both": "2/2 · Code and test",
    "unclear": "1/2 · Unclear",
    "unrelated": "0/2 · Unrelated",
}
SOURCE_LABELS = {
    "pr_title": "PR title",
    "pr_body": "PR description",
    "conversation_comment": "Conversation",
    "review": "Review summary",
    "inline_comment": "Inline review",
}


def open_database(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = open_database(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        # Upgrade existing snapshots before creating the view that reads these fields.
        with db:
            db.execute("BEGIN IMMEDIATE")
            for table, columns in (
                ("brittle_matches", ("provenance",)),
                ("web_search_hits", ("provenance",)),
                ("test_case_reviews", ("provenance", "subject", "subject_reason", "subject_request")),
            ):
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                if existing:
                    for column in columns:
                        if column not in existing:
                            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        # Even before a web refresh, older snapshots can locate every word
        # within the saved paragraph. Absolute positions require a source.
        legacy = db.execute("""SELECT run_id, entry_number, category, mention, surrounding_text
                               FROM test_case_reviews WHERE provenance IS NULL""").fetchall()
        if legacy:
            from provenance import saved_provenance
            with db:
                db.executemany(
                    """UPDATE test_case_reviews SET provenance=?
                       WHERE run_id=? AND entry_number=? AND provenance IS NULL AND mention=?""",
                    ((json.dumps(saved_provenance(r["category"], r["mention"], r["surrounding_text"])),
                      r["run_id"], r["entry_number"], r["mention"]) for r in legacy),
                )
    finally:
        db.close()
