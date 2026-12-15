"""Publish a filterable local index of the latest completed test-case reviews."""

from html import escape
from tempfile import NamedTemporaryFile
from pathlib import Path
import re
from difflib import SequenceMatcher
from itertools import groupby
import json
from urllib.parse import unquote, urlsplit

from code_syntax import SYNTAX_CSS, highlight_code, render_tokens, syntax_lines
from case_prompts import VERDICT_PROMPTS
from classify_subjects import SUBJECT_PROMPT
from database import GRADING_MODEL, SOURCE_LABELS
from provenance import saved_provenance


PROMPTS = (("Subject of the word brittle", SUBJECT_PROMPT), *VERDICT_PROMPTS)
SOURCE_NAMES = {
    **SOURCE_LABELS, "issue_title": "Issue title", "issue_body": "Issue description",
    "issue_comment": "Issue comment", "discussion_comment": "Discussion comment",
    "discussion": "Discussion", "commit_message": "Commit message", "code": "Source file",
    "search_excerpt": "Search excerpt",
}


def methods():
    prompts = "".join(f"<details><summary>{escape(title)}</summary><pre>{escape(text)}</pre></details>"
                      for title, text in PROMPTS)
    return (
        '<details class="methods"><summary>Python workflow and model prompts</summary>'
        f'<p>Python calls local {escape(GRADING_MODEL)} through Ollama. The subject identifies what the author '
        'calls brittle. The verdict asks whether a test depends on a production detail or mirrors a changing '
        'value. These independent model judgments can disagree. Review the original lines before drawing conclusions.</p>'
        '<p>Open a result for its saved subject request. The test verdict uses the rules below. '
        'The historical verdicts have no per-call log of which conditional prompts ran.</p>'
        '<p>Line and column numbers start at 1. Columns count characters, including spaces and tabs. '
        'Comment lines refer to the captured text. Reviewed lines refer to the file in the diff. '
        'Search excerpts may omit wording, authors and line breaks.</p>' + prompts + '</details>'
    )


def byline(info):
    if info.get("original_author"):
        return f'{info["original_author"]} (via {info["author"]})'
    if not info.get("author"):
        return "Unavailable"
    return info["author"] + (" (automated)" if info.get("automated") else "")


def evidence_html(info, source):
    kind = SOURCE_NAMES.get(info["source_kind"], info["source_kind"])
    source = info.get("verified_source_url", source)
    parts = [f'<a href="{escape(source)}">{escape(kind)}</a>', escape(byline(info))]
    if info.get("basis") != kind:
        parts.append(escape(info["basis"]))
    if info.get("paragraph_number"):
        parts.append(f'Paragraph {info["paragraph_number"]}')
    if info.get("file_path"):
        location = info["file_path"]
        if info.get("reviewed_line"):
            side = {"LEFT": "before", "RIGHT": "after"}.get(info.get("review_side"), "")
            location += f' · reviewed line {info["reviewed_line"]} {side}'
        if info.get("review_url"):
            parts.append(f'<a href="{escape(info["review_url"])}">{escape(location)}</a>')
        else:
            parts.append(escape(location))
    if info.get("blame_url"):
        parts.append(f'<a href="{escape(info["blame_url"])}">Last change to this line</a>')
    lines = []
    for occurrence in info["occurrences"]:
        line = occurrence["line_text"]
        pos = occurrence["column_number"] - 1
        end = pos + len(occurrence["matched_text"])
        label = (f'Line {occurrence["line_number"]}' if occurrence["line_number"] is not None
                 else f'{info["basis"]} line {occurrence["paragraph_line"]}')
        lines.append(f'<div><small>{escape(label)}, column {pos+1}</small>'
                     f'<pre class="matching-line">{escape(line[:pos])}<mark>{escape(line[pos:end])}</mark>'
                     f'{escape(line[end:])}</pre></div>')
    return '<div class="location">' + " · ".join(parts) + '</div>' + "".join(lines)


def latest_reviews(db):
    rows = db.execute("""
        WITH latest AS (
            SELECT r.repo, max(r.id) AS run_id FROM web_runs r
            JOIN test_case_report_runs summary ON summary.run_id=r.id GROUP BY r.repo
        )
        SELECT * FROM latest JOIN test_case_reviews USING(run_id)
        ORDER BY repo, entry_number
    """)
    for row in rows:
        item = dict(row)
        item["subject"] = item.get("subject") or "Ungraded"
        item["subject_request"] = json.loads(item["subject_request"]) if item.get("subject_request") else None
        if item.get("provenance"):
            item["provenance"] = json.loads(item["provenance"])
        else:
            item["provenance"] = saved_provenance(item["category"], item["mention"], item["surrounding_text"])
        yield item


def changed_line(line, tokens, alternatives, kind):
    """Emphasize the edited value when a nearby replacement closely matches this line."""
    text = line[1:]
    edits = []
    if text.strip() and alternatives:
        match = max((SequenceMatcher(None, text, other[1:], autojunk=False) for other in alternatives),
                    key=lambda candidate: candidate.ratio())
        if match.ratio() >= 0.72:
            edits = [(i, j) for tag, i, j, _, _ in match.get_opcodes() if tag != "equal" and i < j]
    return f'<span class="diff-{kind}">{line[0]}{render_tokens(tokens, edits)}</span>'


def render_hunk(path, lines):
    def version_tokens(exclude):
        source = [line[1:] if line.startswith((" ", "+", "-")) else line
                  for line in lines if not line.startswith(exclude)]
        return iter(syntax_lines(source, path))

    old, new = version_tokens("+"), version_tokens("-")
    before, after, unified = [], [], []
    for changed, group in groupby(lines, key=lambda line: line.startswith(("+", "-"))):
        block = list(group)
        if changed:
            removed = [line for line in block if line.startswith("-")]
            added = [line for line in block if line.startswith("+")]
            for line in block:
                if line.startswith("-"):
                    rendered = changed_line(line, next(old), added, "removed")
                    before.append(rendered)
                else:
                    rendered = changed_line(line, next(new), removed, "added")
                    after.append(rendered)
                unified.append(rendered)
        else:
            for line in block:
                prefix = " " if line.startswith(" ") else ""
                before.append(prefix + render_tokens(next(old)))
                after.append(prefix + render_tokens(next(new)))
                unified.append(after[-1])
    return before, after, unified


def code_panel(path, lines):
    label = f'<div class="file-path">{escape(path)}</div>' if path else ""
    return label + "<pre>" + "\n".join(lines) + "</pre>"


def render_code(code, origin, code_url=""):
    if not code:
        return "<p>No attributable code available.</p>"
    if origin.startswith("Inline review diff"):
        prefix = ""
        hunks = [(origin.partition(" · ")[2], "", code)]
    elif origin.startswith("Candidate "):
        sections = re.split(r"(^diff --git a/[^\n]*? b/([^\n]+)\n@@ [^\n]*(?:\n|$))", code, flags=re.M)
        prefix = sections[0]
        hunks = [(path, header, body) for header, path, body in zip(sections[1::3], sections[2::3], sections[3::3])]
    else:
        path = unquote(urlsplit(code_url).path) if origin == "Source lines" else ""
        return code_panel("", [highlight_code(code, path)])
    parts = []
    original = [highlight_code(prefix)]
    if prefix.strip():
        parts.append(code_panel("", original))
    groups = {"test": [], "production": [], "other": []}
    for path, header, body in hunks:
        before, after, unified = render_hunk(path, body.splitlines())
        original.extend((escape(header), "\n".join(unified), "\n" if body.endswith("\n") else ""))
        if re.search(r"(?:^|/)(?:tests?|it|integration-tests?|testFixtures)/|(?:Tests?|TestBase|ITCase|IT)\.(?:java|scala|kt)$", path, re.I):
            role = "test"
        elif "/src/main/" in "/" + path:
            role = "production"
        else:
            role = "other"
        groups[role].append((path, before, after, unified))
    def comparison(title, hunks):
        before, after = [], []
        for path, old, new, _ in hunks:
            before.append(code_panel(path, old) if old else '<p class="empty">No before lines in this excerpt.</p>')
            after.append(code_panel(path, new) if new else '<p class="empty">No after lines in this excerpt.</p>')
        return [f'<section><h3>{title} before</h3>{"".join(before)}</section>',
                f'<section><h3>{title} after</h3>{"".join(after)}</section>']
    if groups["test"]:
        panels = comparison("Test code", groups["test"])
        if groups["production"]:
            production = "".join(code_panel(path, unified) for path, _, _, unified in groups["production"])
            panels.append(f'<section><h3>Production changes in this diff</h3>{production}</section>')
        parts.append('<div class="comparison">' + "".join(panels) + "</div>")
    elif groups["production"]:
        parts.append('<div class="comparison">' + "".join(comparison("Production code", groups["production"])) + "</div>")
    if groups["other"]:
        parts.append('<div class="comparison">' + "".join(comparison("Code", groups["other"])) + "</div>")
    if hunks:
        parts.append('<details class="original"><summary>Original excerpt</summary><pre>' +
                     "".join(original) + '</pre></details>')
    return "".join(parts)


def publish_index(db, folder):
    rows = list(latest_reviews(db))

    def choices(field):
        values = {row["provenance"]["basis"] if field == "basis" else row[field] for row in rows}
        return '<option value="">All</option>' + "".join(
            f"<option>{escape(value)}</option>" for value in sorted(values)
        )

    parts = [
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">',
        "<title>Brittle test cases</title><style>body{font:16px/1.5 system-ui;max-width:82rem;margin:2rem auto;padding:0 1rem;color:#213040}"
        "label{display:inline-block;margin:0 1rem 1rem 0}select{font:inherit}table{border-collapse:collapse;width:100%}"
        "th,td{border-bottom:1px solid #ccc;padding:.6rem;text-align:left;vertical-align:top}summary{cursor:pointer}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f2f4f5;padding:1rem}a{color:#075799}"
        ".diff-added{background:#cef3d8;color:#124525}.diff-removed{background:#ffd9db;color:#711e28}"
        ".diff-added,.diff-removed{box-decoration-break:clone;-webkit-box-decoration-break:clone}"
        ".toggle{font:inherit;text-align:left;cursor:pointer;border:0;background:none;color:inherit;padding:0}"
        ".toggle::before{content:'▸ ';color:#075799}.toggle[aria-expanded=true]::before{content:'▾ '}"
        ".comparison{display:grid;grid-auto-columns:minmax(0,1fr);grid-auto-flow:column;gap:1px;"
        "background:#cbd5df;border:1px solid #cbd5df;margin:.65rem 0}"
        ".comparison section{min-width:0;background:white}.comparison h3{margin:0;background:#203850;"
        "color:white;font-size:1rem;padding:.55rem .75rem}.file-path{font:12px/1.4 monospace;"
        "color:#496174;padding:.55rem .75rem 0;overflow-wrap:anywhere}.comparison pre{margin:0;background:white;"
        "tab-size:4;padding:.65rem .75rem;font:13px/1.5 monospace}.diff-added b{background:#91e3ab}"
        ".diff-removed b{background:#ffb2ba}" + SYNTAX_CSS +
        ".empty,.original{margin:.75rem}.case-detail>td{padding:1rem}"
        ".methods{margin:0 0 1rem;border-bottom:1px solid #ced8e1;padding-bottom:.75rem}"
        ".methods>summary{color:#075799;font-weight:600}.methods details{margin:.5rem 0}"
        ".matching-line{margin:.25rem 0 .75rem;padding:.65rem .85rem;border-left:3px solid #4279a8}"
        ".location{overflow-wrap:anywhere;margin:.4rem 0}.subject{font-weight:600}"
        ".flag{display:block;color:#904200;font-size:.85rem}small{color:#496174}.byline{display:block;overflow-wrap:anywhere}"
        ".case-detail details{margin:.75rem 0}.case-detail pre{max-width:100%}mark{background:#ffe393}"
        "[hidden]{display:none!important}@media(max-width:800px){.comparison{grid-auto-flow:row}"
        "th,td{padding:.3rem;overflow-wrap:anywhere}.case-detail>td{padding:.4rem}}</style>",
        "<h1>Brittle test cases</h1><p>Each row is a matching passage. Select its explanation to inspect the source and code.</p>",
        methods(),
    ]
    for field, label in (("repo", "Repository"), ("category", "Source"), ("subject", "Subject"),
                         ("verdict", "Test verdict"), ("basis", "Text captured")):
        parts.append(f'<label>{label} <select id="{field}">{choices(field)}</select></label>')
    parts.append('<label><input id="conflicts" type="checkbox"> Review disagreements</label>')
    parts.append(
        f'<p><span id="count">{len(rows)} passages</span> · <span class="diff-added">+ Added</span> '
        '<span class="diff-removed">− Removed</span></p><table><thead><tr><th>Repository</th><th>Source</th>'
        "<th>Subject</th><th>Test verdict</th><th>Evidence</th></tr></thead><tbody>"
    )
    for index, r in enumerate(rows):
        repo, category, verdict = (escape(r[f]) for f in ("repo", "category", "verdict"))
        origin = r["evidence_origin"]
        info = r["provenance"]
        subject = escape(r["subject"])
        source = escape(info.get("verified_source_url", r["source_url"]))
        conflict = r["verdict"] == "Relevant" and r["subject"] in ("Production", "Unrelated")
        flag = '<span class="flag">Review disagreement</span>' if conflict else ""
        request = ""
        if r["subject_request"]:
            payload = json.dumps(r["subject_request"], ensure_ascii=False, indent=2)
            request = f'<details><summary>Exact Python request for subject classification</summary><pre>{escape(payload)}</pre></details>'
        heading = "Inline review diff" if origin.startswith("Inline review diff") else origin
        report_name = repo.replace("/", "-") + f"-test-cases-{r['run_id']}.html"
        parts.append(
            f'<tr data-repo="{repo}" data-category="{category}" data-verdict="{verdict}" '
            f'data-subject="{subject}" data-basis="{escape(info["basis"])}" data-conflict="{int(conflict)}">'
            f'<td><a href="{report_name}">{repo}</a></td><td><a href="{source}">{category}</a>'
            f'<small class="byline">{escape(byline(info))}</small></td>'
            f'<td class="subject">{subject}</td><td>{verdict}{flag}</td><td><button class="toggle" type="button" aria-expanded="false" '
            f'aria-controls="case-{index}">{escape(r["reason"])}</button></td></tr>'
            f'<tr class="case-detail" id="case-{index}" hidden><td colspan="5">'
            f'<strong>Case {r["run_id"]}:{r["entry_number"]}</strong> · {subject} · {escape(r.get("subject_reason") or "")}'
            f'{evidence_html(info, r["source_url"])}'
            f'<strong>{escape(heading)}</strong> · '
            f'<a href="{escape(r["code_url"])}">Open code or diff</a>'
            f'{render_code(r["code_excerpt"], origin, r["code_url"])}'
            f'<details><summary>Matching paragraph</summary><pre>{escape(info.get("source_paragraph", r["mention"]))}</pre></details>'
            f'{request}</td></tr>'
        )
    parts.append("""</tbody></table><script>
const filters = Array.from(document.querySelectorAll("select"));
const conflicts = document.getElementById("conflicts");
function filter() {
  let count = 0;
  for (const row of document.querySelectorAll("tr[data-repo]")) {
    row.hidden = (conflicts.checked && row.dataset.conflict !== "1") ||
      filters.some(f => f.value && row.dataset[f.id] !== f.value);
    row.nextElementSibling.hidden = row.hidden || row.querySelector(".toggle").getAttribute("aria-expanded") !== "true";
    if (!row.hidden) count++;
  }
  document.getElementById("count").textContent = count + (count === 1 ? " passage" : " passages");
}
filters.forEach(f => f.addEventListener("change", filter));
conflicts.addEventListener("change", filter);
document.querySelector("tbody").addEventListener("click", event => {
  const button = event.target.closest(".toggle");
  if (!button) return;
  const expanded = button.getAttribute("aria-expanded") !== "true";
  button.setAttribute("aria-expanded", String(expanded));
  document.getElementById(button.getAttribute("aria-controls")).hidden = !expanded;
});
</script></html>""")
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=folder, delete=False) as stream:
        temp = Path(stream.name)
        stream.write("\n".join(parts))
    try:
        temp.replace(folder / "test-case-index.html")
    finally:
        temp.unlink(missing_ok=True)
