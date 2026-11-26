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
        db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
    finally:
        db.close()
