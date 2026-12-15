-- One row per source paragraph containing the whole word "brittle".
CREATE TABLE IF NOT EXISTS brittle_matches (
    repo_url TEXT NOT NULL,
    pr_url TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_node_id TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN (
        'pr_title', 'pr_body', 'conversation_comment', 'review', 'inline_comment'
    )),
    -- One-based position in the original source, counting all paragraphs.
    paragraph_number INTEGER NOT NULL CHECK (paragraph_number >= 1),
    -- Verbatim GitHub Markdown, including line breaks within the paragraph.
    paragraph_text TEXT NOT NULL CHECK (length(paragraph_text) > 0),
    provenance TEXT,
    PRIMARY KEY (source_node_id, source_kind, paragraph_number)
);

CREATE INDEX IF NOT EXISTS brittle_matches_pr ON brittle_matches (pr_url);

-- Identical text receives the same grade wherever it occurs. Editing a
-- paragraph automatically makes it pending again without changing the raw match.
CREATE INDEX IF NOT EXISTS brittle_matches_text ON brittle_matches (paragraph_text);
CREATE TABLE IF NOT EXISTS paragraph_grades (
    paragraph_text TEXT NOT NULL,
    model TEXT NOT NULL,
    rubric_version INTEGER NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('code', 'test', 'both', 'unclear', 'unrelated')),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    PRIMARY KEY (paragraph_text, model, rubric_version)
);

-- A completed PR may have zero matches. Commit this row with its matching paragraphs.
CREATE TABLE IF NOT EXISTS scanned_prs (
    node_id TEXT PRIMARY KEY NOT NULL,
    pr_url TEXT NOT NULL UNIQUE,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS web_runs (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    requested INTEGER NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS web_targets (
    run_id INTEGER NOT NULL REFERENCES web_runs(id),
    number INTEGER NOT NULL,
    pr_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','complete','partial','unavailable','error')),
    detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, number)
);

CREATE TABLE IF NOT EXISTS web_search_runs (
    run_id INTEGER PRIMARY KEY REFERENCES web_runs(id),
    search_url TEXT NOT NULL,
    reported INTEGER NOT NULL
);

-- Freeze the evidence and its source-specific interpretation with the search snapshot.
CREATE TABLE IF NOT EXISTS web_search_hits (
    run_id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    source_kind TEXT NOT NULL,
    source_url TEXT NOT NULL,
    paragraph_number INTEGER NOT NULL,
    paragraph_text TEXT NOT NULL,
    pr_title TEXT NOT NULL,
    before_text TEXT NOT NULL,
    after_text TEXT NOT NULL,
    file_label TEXT NOT NULL,
    diff_url TEXT NOT NULL,
    diff_excerpt TEXT NOT NULL,
    provenance TEXT,
    category TEXT,
    reason TEXT,
    PRIMARY KEY (run_id, number, source_kind, source_url, paragraph_number),
    FOREIGN KEY (run_id, number) REFERENCES web_targets(run_id, number)
);
CREATE INDEX IF NOT EXISTS web_search_hit_source
ON web_search_hits(source_url, source_kind, paragraph_number, run_id DESC);

CREATE TABLE IF NOT EXISTS test_case_reviews (
    run_id INTEGER NOT NULL REFERENCES web_runs(id),
    entry_number INTEGER NOT NULL,
    category TEXT NOT NULL,
    item_url TEXT NOT NULL,
    source_url TEXT NOT NULL,
    mention TEXT NOT NULL,
    surrounding_text TEXT NOT NULL,
    evidence_origin TEXT NOT NULL,
    code_url TEXT NOT NULL,
    code_excerpt TEXT NOT NULL,
    verdict TEXT NOT NULL,
    code_quote TEXT NOT NULL,
    reason TEXT NOT NULL,
    provenance TEXT,
    subject TEXT,
    subject_reason TEXT,
    subject_request TEXT,
    PRIMARY KEY (run_id, entry_number)
);
CREATE TABLE IF NOT EXISTS test_case_report_runs (
    run_id INTEGER PRIMARY KEY REFERENCES web_runs(id),
    category_counts TEXT NOT NULL,
    coverage_notes TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_grades (
    digest TEXT PRIMARY KEY,
    result TEXT NOT NULL
);

-- Each paragraph may contain several matches, even on the same line.
CREATE VIEW IF NOT EXISTS case_occurrences AS
SELECT r.repo, t.run_id, t.entry_number, t.category, t.item_url,
       coalesce(json_extract(t.provenance,'$.verified_source_url'),t.source_url) AS source_url,
       t.subject, t.verdict,
       json_extract(t.provenance,'$.author') AS author,
       json_extract(t.provenance,'$.original_author') AS original_author,
       json_extract(t.provenance,'$.automated') AS automated,
       json_extract(t.provenance,'$.source_kind') AS source_kind,
       json_extract(t.provenance,'$.basis') AS text_basis,
       json_extract(t.provenance,'$.paragraph_number') AS paragraph_number,
       json_extract(t.provenance,'$.file_path') AS file_path,
       json_extract(t.provenance,'$.reviewed_line') AS reviewed_line,
       json_extract(t.provenance,'$.review_side') AS review_side,
       o.key + 1 AS occurrence,
       json_extract(o.value,'$.line_text') AS line_text,
       json_extract(o.value,'$.line_number') AS line_number,
       json_extract(o.value,'$.paragraph_line') AS paragraph_line,
       json_extract(o.value,'$.column_number') AS column_number,
       json_extract(o.value,'$.matched_text') AS matched_text
FROM test_case_reviews t JOIN web_runs r ON r.id=t.run_id,
     json_each(t.provenance,'$.occurrences') o;
