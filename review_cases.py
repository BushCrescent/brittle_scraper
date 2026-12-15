"""Find and assess mentions of brittle across five public GitHub search categories."""

import argparse
import json
import re
import subprocess
import sys
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import quote, urlencode

from lxml import html

from case_index import evidence_html, methods, publish_index
from case_prompts import (ALTERNATIVE, AUDIT, LINE_SELECTION, OLDER_CHECK, RETRY, RUBRIC,
                          SUBJECT_CHECK, verdict_input, verdict_request)
from classify_subjects import classify
from database import DEFAULT_DB, GRADING_MODEL, ROOT, initialize, open_database
from github_web import SITE, PublicPages, comment_author
from grade import TERM, local_generate
from provenance import locate, paragraph_locations, saved_provenance
from scraper import TARGET
from search_prs import collect, open_search

VERDICTS = ("Relevant", "Outside definition", "Insufficient evidence")


@dataclass
class Case:
    category: str
    item: str
    source: str
    mention: str
    context: str
    origin: str
    code_link: str
    code: str
    provenance: dict | None = None

    def __post_init__(self):
        if self.provenance is None:
            self.provenance = saved_provenance(self.category, self.mention, self.context)


def embedded(doc):
    return json.loads(doc.xpath('//script[@data-target="react-app.embeddedData"]/text()')[0])["payload"]


def visible(fragment):
    return html.fragment_fromstring(fragment or "", create_parent=True).text_content().strip()


def search(web, repo, kind, notes):
    page, rows = 1, {}
    while True:
        url = SITE + "search?" + urlencode({"q": f"repo:{repo} brittle", "type": kind, "p": page})
        data = embedded(html.fromstring(web.fetch(url)))["blackbirdSearchRoute"]
        if data["errors"] or data["type"] != kind or data["page"] != page:
            raise ValueError(f"Unverified search response at {url}")
        for row in data["results"]:
            owner = (row.get("repo") or row.get("repository"))["repository"]
            if f"{owner['owner_login']}/{owner['name']}".lower() != repo.lower():
                raise ValueError("Unexpected repository in search results")
            key = row["sha"] if kind == "commits" else int(row["number"])
            rows[key] = visible(row.get("hl_text") or row.get("hl_body"))
        if page >= data["page_count"]:
            if len(rows) != data["result_count"] or data.get("warn_limited_results"):
                notes.append(
                    f"{kind}: collected {len(rows)} distinct links, GitHub reported {data['result_count']}."
                )
            return rows
        page += 1


def git(folder, *args):
    return subprocess.check_output(["git", "-C", str(folder), *args]).decode("utf-8", "replace")


def blame_author(web, url, number, text):
    """Resolve the last change of this line, rather than the author of the branch tip."""
    blame = url.replace("/blob/", "/blame/", 1)
    try:
        payload = embedded(html.fromstring(web.fetch(blame)))
        lines = payload["codeViewBlobLayoutRoute.StyledBlob"]["rawLines"]
        if number < 1 or lines[number - 1] != text:
            return None, None
        ranges = payload["codeViewBlameRoute"]["blame"]["ranges"].values()
        oid = next(r["commitOid"] for r in ranges if r["start"] <= number <= r["end"])
        link = url.split("/blob/")[0] + "/commit/" + oid
        commit = embedded(html.fromstring(web.fetch(link)))["commitRoute"]["commit"]
        if commit["oid"] == oid:
            return commit_author(commit), link
    except (StopIteration, KeyError, IndexError, ValueError, RuntimeError, HTTPError):
        pass
    return None, None


def commit_author(commit):
    authors = commit.get("authors") or []
    if authors:
        return authors[0].get("login") or authors[0].get("displayName")
    return None


def code_cases(repo, folder, web):
    if not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--bare", "--depth=1", SITE + repo + ".git", str(folder)], check=True)
    if git(folder, "remote", "get-url", "origin").strip().lower() != (SITE + repo + ".git").lower():
        raise ValueError("The local Git cache points to a different repository")
    git(folder, "fetch", "--depth=1", "origin", "HEAD")
    ref = git(folder, "rev-parse", "FETCH_HEAD").strip()
    paths = subprocess.run(
        ["git", "-C", str(folder), "grep", "-I", "-i", "-l", "-z", "-w", "brittle", ref],
        stdout=subprocess.PIPE,
    )
    if paths.returncode not in (0, 1):
        paths.check_returncode()
    for entry in paths.stdout.decode("utf-8").split("\0"):
        if not entry:
            continue
        path = entry.split(":", 1)[1]
        url = f"{SITE}{repo}/blob/{ref}/{quote(path)}"
        lines = git(folder, "show", entry).splitlines()
        for index, line in enumerate(lines):
            if TERM.search(line):
                start, end = max(0, index - 10), min(len(lines), index + 75)
                author, link = blame_author(web, url, index + 1, line)
                yield Case(
                    "Code",
                    url,
                    f"{url}#L{index + 1}",
                    line,
                    path,
                    "Source lines",
                    f"{url}#L{start + 1}-L{end}",
                    "\n".join(lines[start:end])[:7500],
                    locate(line, source_kind="code", basis="Source file", author=author,
                           start_line=index + 1, file_path=path, blame_url=link),
                )


def candidate_hunks(diff, text):
    """Choose bounded excerpts by identifier and vocabulary overlap with the actual comment."""
    tokens = set(re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", text.lower()))
    tokens -= set(
        "that this brittle with should would from have which tests test using could function code".split()
    )
    sections = []
    path = ""
    for part in re.split(r"(?=^diff --git |^@@ )", diff, flags=re.MULTILINE):
        if part.startswith("diff --git "):
            path = part.splitlines()[0]
        elif part.startswith("@@ "):
            lines = part.splitlines()
            for i in range(1, len(lines), 16):
                snippet = "\n".join(lines[max(1, i - 2) : i + 18])
                common = tokens.intersection(
                    re.findall(r"[a-z][a-z0-9_]{3,}", (path + " " + snippet).lower())
                )
                score = sum(min(18, len(t)) ** 2 for t in common)
                if score:
                    sections.append((score, path + "\n" + lines[0] + "\n" + snippet))
    return "\n\n".join(s for _, s in sorted(sections, key=lambda x: -x[0])[:3])[:6500]


def assess(db, case, *, rubric=RUBRIC):
    # Author names and capture metadata are for verification, outside the model input.
    data = verdict_input(case.category, case.item, case.source, case.mention, case.context,
                         case.origin, case.code_link, case.code)
    key = sha256(json.dumps([GRADING_MODEL, rubric, data], sort_keys=True).encode()).hexdigest()
    cached = db.execute("SELECT result FROM case_grades WHERE digest=?", (key,)).fetchone()
    if cached:
        return json.loads(cached[0])
    for retry in range(3):
        prompt = rubric
        if retry:
            prompt += RETRY
        try:
            response = local_generate(verdict_request(data, prompt))
            raw = response.strip()
            if raw.startswith("```"):
                raw = raw.partition("\n")[2].removesuffix("```").strip()
            result = json.loads(raw)
            excerpt = result["code_quote"].strip()
            v = dict(zip(("YES", "NO", "UNCLEAR"), VERDICTS))[result["verdict"].upper().strip()]
            if len(result["reason"].split()) < 4 or (
                v == "Relevant" and excerpt and excerpt not in case.code
            ):
                continue
            if v != "Relevant":
                excerpt = ""
            if v == "Relevant" and (len(excerpt) < 5 or not re.search(r"[a-zA-Z]{3}", excerpt)):
                if retry < 2 and case.code:
                    continue
                v = "Insufficient evidence"
                result["reason"] = (
                    "The supplied code does not establish the test dependency claimed in the mention."
                )
            result.update(verdict=v, code_quote=excerpt)
            with db:
                db.execute("INSERT OR IGNORE INTO case_grades VALUES (?,?)", (key, json.dumps(result)))
            return result
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    # Line selection avoids transcription errors in escaped Java strings or multiline diffs.
    lines = case.code.splitlines()
    numbered = {**data, "code": "\n".join(f"{n}: {line}" for n, line in enumerate(lines, 1))}
    response = local_generate(
        {
            "model": GRADING_MODEL,
            "stream": False,
            "think": False,
            "format": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["YES", "NO", "UNCLEAR"]},
                    "code_line": {"type": "integer", "minimum": 0, "maximum": len(lines)},
                },
                "required": ["reason", "verdict", "code_line"],
                "additionalProperties": False,
            },
            "options": {"temperature": 0, "seed": 42, "num_ctx": 12288, "num_predict": 2700},
            "system": rubric + LINE_SELECTION,
            "prompt": json.dumps(numbered),
        }
    )
    raw = response.strip()
    if raw.startswith("```"):
        raw = raw.partition("\n")[2].removesuffix("```").strip()
    result = json.loads(raw)
    verdict = {"YES": "Relevant", "NO": "Outside definition", "UNCLEAR": "Insufficient evidence"}.get(
        str(result.get("verdict")).upper()
    )
    reason = result.get("reason", "")
    if not verdict or not isinstance(reason, str) or len(reason.split()) < 4:
        raise ValueError("Qwen did not return a verifiable assessment")
    line = result.get("code_line")
    excerpt = lines[line - 1].strip() if type(line) is int and 1 <= line <= len(lines) else ""
    if verdict == "Relevant" and not re.search(r"[a-zA-Z]{3}", excerpt):
        verdict, reason = (
            "Insufficient evidence",
            "Qwen could not identify a supporting test line in the supplied code.",
        )
    result = {"verdict": verdict, "reason": reason, "code_quote": excerpt if verdict == "Relevant" else ""}
    with db:
        db.execute("INSERT OR IGNORE INTO case_grades VALUES (?,?)", (key, json.dumps(result)))
    return result


def check_test_evidence(db, case, result):
    if (
        result["verdict"] == "Outside definition"
        and re.search(
            r"(?i)\b(less|avoid\w*|rather than|instead of|no longer|used to|previously)\b", case.mention
        )
        and re.search(r"(?i)\b(assert\w*|expect\w*|verify|mock\w*)\b", case.code)
    ):
        # Reviewers often describe the fragile alternative while recommending a robust check.
        alternative = replace(
            case,
            context=case.context + OLDER_CHECK,
        )
        result = assess(db, alternative)
    if (
        result["verdict"] == "Outside definition"
        and re.search(
            r"(?i)\b(original|prior|previous|old) (?:test|assertion|check|approach)|reduc\w* (?:the )?(?:test )?brittleness",
            result["reason"],
        )
        and re.search(r"(?i)\b(?:assert\w*|expect\w*|verify|mock\w*)", case.code)
    ):
        result = assess(
            db,
            case,
            rubric=ALTERNATIVE,
        )
    if result["verdict"] != "Relevant":
        return result
    if re.search(r"(?is)\b(?:add|write|need|more)\b[^.]{0,70}\btests?\b", case.mention):
        # A request to add coverage is easy to misread as criticism of the tests themselves.
        subject_prompt = SUBJECT_CHECK
        key = sha256(json.dumps([GRADING_MODEL, subject_prompt, case.mention]).encode()).hexdigest()
        cached = db.execute("SELECT result FROM case_grades WHERE digest=?", (key,)).fetchone()
        if cached:
            subject = json.loads(cached[0])
        else:
            answer = local_generate(
                {
                    "model": GRADING_MODEL,
                    "think": True,
                    "stream": False,
                    "options": {"num_ctx": 12288, "temperature": 0, "num_predict": 1100},
                    "system": subject_prompt,
                    "prompt": case.mention,
                }
            )
            subject = answer.strip().upper().rstrip(".")
            if subject in ("PRODUCTION", "TEST", "UNCLEAR"):
                with db:
                    db.execute("INSERT OR IGNORE INTO case_grades VALUES (?,?)", (key, json.dumps(subject)))
        if subject == "PRODUCTION":
            return {
                "verdict": "Outside definition",
                "code_quote": "",
                "reason": "The author describes the production feature as brittle and asks for tests to protect against regressions.",
            }
    # Only show the hunk containing the cited line to avoid borrowing support from unrelated files.
    cited = next(
        (
            h
            for h in re.split(r"(?=^diff --git )", case.code, flags=re.MULTILINE)
            if result["code_quote"] in h
        ),
        "",
    )
    if re.search(r"(?i)re-?order(?:ing)? (?:the )?test(?: case)?s", case.mention) and not re.search(
        r"(?i)production|implementation|refactor|version|catalog|serializ", case.mention
    ):
        return {
            "verdict": "Insufficient evidence",
            "code_quote": "",
            "reason": "The author warns about test ordering. The cited text does not tie that warning to a change in production code.",
        }
    if not re.search(
        r"(?i)\b(?:test\w*|assert\w*|expect\w*|verify|mock\w*|fixture\w*)\b", case.mention + "\n" + cited
    ):
        return {
            "verdict": "Insufficient evidence",
            "code_quote": "",
            "reason": "The mention and cited hunk do not identify the test or check that would break.",
        }
    evidence = {
        "mention": case.mention[:4200],
        "original_context": case.context[:1600],
        "location": case.origin,
        "source": case.source,
        "code": cited[:6700],
    }
    key = sha256(json.dumps([GRADING_MODEL, AUDIT, evidence, result], sort_keys=True).encode()).hexdigest()
    cached = db.execute("SELECT result FROM case_grades WHERE digest=?", (key,)).fetchone()
    if cached:
        return json.loads(cached[0])
    for attempt in range(2):
        try:
            answer = local_generate(
                {
                    "model": GRADING_MODEL,
                    "think": True,
                    "stream": False,
                    "options": {"temperature": 0, "num_ctx": 12288, "num_predict": 1500},
                    "system": AUDIT,
                    "prompt": json.dumps(evidence),
                }
            )
            raw = answer.strip()
            if raw.startswith("```"):
                raw = raw.partition("\n")[2].removesuffix("```").strip()
            check = json.loads(raw)
            verdict = {
                "KEEP": "Relevant",
                "OUTSIDE": "Outside definition",
                "UNCLEAR": "Insufficient evidence",
            }[check["decision"].upper()]
            if len(check["rationale"].split()) < 4:
                continue
            audited = (
                result
                if verdict == "Relevant"
                else {"verdict": verdict, "reason": check["rationale"], "code_quote": ""}
            )
            with db:
                db.execute("INSERT OR IGNORE INTO case_grades VALUES (?,?)", (key, json.dumps(audited)))
            return audited
        except (KeyError, ValueError, AttributeError, TypeError):
            continue
    raise ValueError("Qwen could not verify the link between the quoted code and the mention")


def get_patch(web, repo, kind, ref, notes):
    try:
        return web.fetch_diff(repo, kind, ref)
    except (HTTPError, ValueError, RuntimeError) as exc:
        notes.append(f"{kind}/{ref}: diff unavailable ({exc})")
        return ""


def resolve_file_path(info, link, patch):
    """Expand shortened GitHub labels only when the full path matches the diff anchor."""
    anchor = re.search(r"#diff-([0-9a-f]{64})", link)
    if not anchor:
        return
    for path in re.findall(r"^diff --git a/.+? b/(.+)$", patch, re.M):
        if sha256(path.encode()).hexdigest() == anchor[1]:
            info["file_path"] = path
            return


def linked_evidence(web, repo, case, body, notes):
    """Follow an explicit GitHub source-line or patch reference in the author's text."""
    prefix = re.escape(SITE + repo + "/")
    blob = re.search(prefix + r"blob/[^\s)#<>]+#L(\d+)(?:-L(\d+))?", body, re.IGNORECASE)
    if blob:
        url = blob.group(0)
        try:
            payload = embedded(html.fromstring(web.fetch(url.split("#")[0])))
            stack = [payload]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    lines = node.get("rawLines")
                    if isinstance(lines, list) and all(isinstance(line, str) for line in lines):
                        start = max(0, int(blob[1]) - 7)
                        end = min(len(lines), int(blob[2] or blob[1]) + 8, start + 90)
                        excerpt = "\n".join(lines[start:end])[:6500]
                        if excerpt:
                            case.code_link, case.code, case.origin = url, excerpt, "Linked source lines"
                            return
                    stack.extend(v for v in node.values() if isinstance(v, dict))
        except (HTTPError, ValueError, IndexError, KeyError) as exc:
            notes.append(f"{url} — linked source unavailable ({exc})")
    patch = re.search(prefix + r"(?:pull/(\d+)|commit/([a-f0-9]{40}))\b", body, re.IGNORECASE)
    if patch and not case.code:
        kind, ref = ("pull", patch[1]) if patch[1] else ("commit", patch[2])
        excerpt = candidate_hunks(get_patch(web, repo, kind, ref, notes), case.mention)
        if excerpt:
            case.code, case.code_link, case.origin = (
                excerpt,
                patch.group(0) + ".diff",
                "Candidate hunks from linked change",
            )


def pr_cases(db, web, repo, run, indexed, notes):
    targets = {r["number"]: r for r in db.execute("SELECT * FROM web_targets WHERE run_id=?", (run,))}
    for number in sorted(set(indexed) | set(targets)):
        url = f"{SITE}{repo}/pull/{number}"
        if number not in targets:
            # A repository search can change between the two listings.
            with db:
                db.execute(
                    "INSERT OR IGNORE INTO web_targets(run_id,number,pr_url) VALUES (?,?,?)",
                    (run, number, url),
                )
        collect(db, web, repo, run, only_number=number)
        target = db.execute(
            "SELECT status FROM web_targets WHERE run_id=? AND number=?", (run, number)
        ).fetchone()
        if target[0] != "complete":
            notes.append(f"{url} — discussion coverage: {target[0]}")
        rows = db.execute(
            "SELECT * FROM web_search_hits WHERE run_id=? AND number=? ORDER BY source_url,paragraph_number",
            (run, number),
        ).fetchall()
        cases = [
            Case(
                "Pull requests",
                url,
                r["source_url"],
                r["paragraph_text"],
                "\n".join([r["pr_title"], r["before_text"], r["after_text"]]),
                "Inline review diff · " + r["file_label"] if r["file_label"] else "Inline review diff",
                r["diff_url"],
                r["diff_excerpt"],
                json.loads(r["provenance"]) if r["provenance"] else locate(
                    r["paragraph_text"], source_kind=r["source_kind"], basis="Saved paragraph",
                    paragraph_number=r["paragraph_number"], file_path=r["file_label"] or None),
            )
            for r in rows
        ]
        if not rows:
            snippet = indexed.get(number, "")
            if TERM.search(snippet):
                saved = db.execute(
                    """SELECT provenance FROM test_case_reviews WHERE run_id=? AND item_url=?
                       AND mention=? AND surrounding_text='GitHub search excerpt only'""",
                    (run, url, snippet),
                ).fetchone()
                cases.append(
                    Case(
                        "Pull requests",
                        url,
                        url,
                        snippet,
                        "GitHub search excerpt only",
                        "Search excerpt",
                        url + "/files",
                        "",
                        json.loads(saved[0]) if saved and saved[0] else None,
                    )
                )
            else:
                notes.append(f"{url} — no verifiable occurrence in accessible text or search excerpt")
        patch = None
        for c in cases:
            if (c.provenance.get("file_path") or "").startswith("..."):
                if patch is None:
                    patch = get_patch(web, repo, "pull", number, notes)
                resolve_file_path(c.provenance, c.code_link, patch)
            if not c.code:
                linked_evidence(web, repo, c, c.mention, notes)
            if not c.code:
                if patch is None:
                    patch = get_patch(web, repo, "pull", number, notes)
                c.origin = "Candidate PR diff hunks" + (" · search excerpt only" if not rows else "")
                c.code = candidate_hunks(patch, c.mention + " " + c.context)
                fences = re.findall(r"```[^\n`]*\n([\s\S]*?)```", c.mention + "\n" + c.context)
                if fences:
                    c.code = "Quoted code in discussion:\n" + "\n".join(fences)[:2200] + "\n\n" + c.code
            yield c


def other_cases(web, repo, kind, rows, notes, *, with_code=True):
    route = {"commits": "commit", "issues": "issues", "discussions": "discussions"}[kind]
    for ref, snippet in rows.items():
        url = f"{SITE}{repo}/{route}/{ref}"
        try:
            doc = html.fromstring(web.fetch(url))
            if kind == "issues":
                issue = embedded(doc)["issueViewerRoute"]["data"]["repository"]["issue"]
                if issue["number"] != ref:
                    raise ValueError("Unexpected issue number")
                owner = (issue.get("author") or {}).get("login")
                sources = {(url, "issue_title"): (issue["title"], owner),
                           (url, "issue_body"): (issue.get("body") or "", owner)}
                for key in ("timelineItems", "backTimelineItems"):
                    timeline = issue.get(key) or {}
                    for edge in timeline.get("edges") or []:
                        node = edge.get("node") or {}
                        if node.get("__typename") == "IssueComment" and node.get("url", "").startswith(
                            url + "#issuecomment-"
                        ):
                            sources[node["url"], "issue_comment"] = (
                                node.get("body") or "", (node.get("author") or {}).get("login"))
                    if any(
                        timeline.get("pageInfo", {}).get(flag) for flag in ("hasNextPage", "hasPreviousPage")
                    ):
                        notes.append(f"{url} — GitHub paginated the issue timeline")
                matched = False
                for (source, source_kind), (body, author) in sources.items():
                    for number, p, first in paragraph_locations(body):
                        if not TERM.search(p):
                            continue
                        matched = True
                        code = "\n".join(re.findall(r"```[^\n`]*\n([\s\S]*?)```", body))[:6500]
                        case = Case(
                            "Issues", url, source, p, issue["title"], "Code quoted in issue", source, code,
                            locate(p, source_kind=source_kind, author=author, paragraph_number=number,
                                   start_line=first, basis="Title" if source_kind == "issue_title" else "Markdown"),
                        )
                        if author == "jira-importer":
                            byline = re.match(r"\*\*\[([^\]\r\n]+)\]\(https://issues\.apache\.org/jira/[^)]+\)\*\* commented", body)
                            if byline:
                                case.provenance["original_author"] = byline[1]
                            case.provenance["automated"] = True
                        if with_code:
                            linked_evidence(web, repo, case, body, notes)
                        yield case
                if not matched and TERM.search(snippet):
                    yield Case(
                        "Issues", url, url, snippet, "GitHub search excerpt only", "Search excerpt", url, ""
                    )
                elif not matched:
                    notes.append(f"{url} — no visible whole-word occurrence")
                continue
            if kind == "commits":
                commit = embedded(doc)["commitRoute"]["commit"]
                if commit["oid"] != ref:
                    raise ValueError("Wrong commit returned")
                body = "\n\n".join(
                    visible(commit.get(k)) for k in ("shortMessageMarkdown", "bodyMessageHtml")
                )
                patch = get_patch(web, repo, "commit", ref, notes) if with_code else ""
                for number, paragraph, first in paragraph_locations(body):
                    if not TERM.search(paragraph):
                        continue
                    yield Case(
                        "Commits",
                        url,
                        url,
                        paragraph,
                        body[:1200],
                        "Candidate commit diff hunks",
                        url + ".diff",
                        candidate_hunks(patch, body),
                        locate(paragraph, source_kind="commit_message", author=commit_author(commit),
                               basis="Rendered text", paragraph_number=number, start_line=first),
                    )
                if not TERM.search(body):
                    notes.append(f"{url} — no literal match in commit message")
                continue
            seen = set()
            for block in doc.xpath(
                '//h1|//*[contains(concat(" ",normalize-space(@class)," ")," markdown-body ")]'
            ):
                anchor = block.xpath('ancestor-or-self::*[@id and contains(@id,"comment")][1]/@id')
                source = url + "#" + quote(anchor[0]) if anchor else url
                container = block.xpath('ancestor-or-self::*[@id and contains(@id,"comment")][1]')
                author = comment_author(container[0]) if container else None
                for number, p, first in paragraph_locations(block.text_content()):
                    if not TERM.search(p) or (p, source, number) in seen:
                        continue
                    seen.add((p, source, number))
                    case = Case(
                        kind.title(),
                        url,
                        source,
                        p,
                        "",
                        "Code quoted in discussion",
                        source,
                        "\n".join(block.xpath(".//pre//text()"))[:6500],
                        locate(p, source_kind="discussion_comment" if anchor else "discussion",
                               author=author, basis="Rendered text", paragraph_number=number, start_line=first),
                    )
                    if with_code:
                        linked_evidence(web, repo, case, p + "\n" + "\n".join(block.xpath(".//a/@href")), notes)
                    yield case
            if not seen and TERM.search(snippet):
                yield Case(
                    kind.title(), url, url, snippet, "GitHub search excerpt only", "Search excerpt", url, ""
                )
            notes.append(f"{url} — checked visible discussion text; additional comments may be unloaded")
        except (KeyError, IndexError, HTTPError, ValueError) as exc:
            notes.append(f"{url} — could not verify item ({exc})")


def report(path, repo, items, counts, notes):
    def link(url, label):
        return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'

    totals = Counter(r["verdict"] for _, r in items)
    parts = [
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Brittle test review</title>',
        "<style>body{font:16px/1.5 system-ui;max-width:62rem;margin:2rem auto;padding:0 1rem;color:#213040}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f1f4f6;padding:1rem}article{border-top:1px solid #aaa}"
        "a{color:#075799}</style>",
        f"<h1>{escape(repo)} · Brittle test review</h1>",
        "<p>Relevant means a test can break on an incidental production change, or an assertion must mechanically track a changing production value while its testing objective stays the same.</p>",
        "<p>" + escape(" · ".join(f"{k}: {v}" for k, v in counts.items())) + "</p>",
        methods(),
    ]
    for verdict in (*VERDICTS, "Ungraded"):
        parts.append(f"<h2>{verdict} ({totals[verdict]})</h2>")
        for c, r in items:
            if r["verdict"] != verdict:
                continue
            parts.extend(
                [
                    f"<article><h3>{escape(c.category)} · {link(c.item, c.item.split(repo + '/')[-1])}</h3>",
                    f'<p><strong>{escape(r.get("subject") or "Ungraded")}</strong> · {escape(r.get("subject_reason") or "")}</p>',
                    evidence_html(c.provenance, c.source),
                    "<details><summary>Matching paragraph</summary><pre>"
                    + escape(c.provenance.get("source_paragraph", c.mention)) + "</pre></details>",
                    "<p>" + escape(r["reason"]) + "</p>",
                ]
            )
            if r.get("code_quote"):
                parts.append("<pre>" + escape(r["code_quote"]) + "</pre>")
            parts.append(
                "<details><summary>"
                + escape(c.origin)
                + "</summary><pre>"
                + escape(c.code or "No attributable code available")
                + "</pre></details>"
            )
            parts.append("<p>" + link(c.code_link, "Open source or diff") + "</p></article>")
    parts.append("<h2>Coverage notes</h2><ul>")
    for note in dict.fromkeys(notes):
        target, _, detail = note.partition(" ")
        content = link(target, target) + " " + escape(detail) if target.startswith(SITE) else escape(note)
        parts.append("<li>" + content + "</li>")
    parts.append("</ul></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        out.write("\n".join(parts))
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def saved_case(row):
    return Case(
        row["category"], row["item_url"], row["source_url"], row["mention"],
        row["surrounding_text"], row["evidence_origin"], row["code_url"], row["code_excerpt"],
        json.loads(row["provenance"]) if row["provenance"] else None,
    )


def grade_case(db, case):
    subject = classify(db, case.mention, case.context, case.origin, case.code)
    verdict = check_test_evidence(db, case, assess(db, case))
    return {**verdict, **subject}


def recheck(db, repo):
    """Replay saved evidence after a rubric change without fetching any GitHub pages."""
    run = db.execute(
        """SELECT max(r.id) FROM web_runs r WHERE r.repo=? AND
           (r.id IN (SELECT run_id FROM test_case_report_runs) OR r.id IN (SELECT run_id FROM test_case_reviews))""",
        (repo,),
    ).fetchone()[0]
    if run is None:
        raise ValueError("No saved case review for this repository")
    path = ROOT / "data" / "reports" / f"{repo.replace('/', '-')}-test-cases-{run}.html"
    meta = db.execute(
        "SELECT category_counts,coverage_notes FROM test_case_report_runs WHERE run_id=?", (run,)
    ).fetchone()
    if meta:
        counts, notes = map(json.loads, meta)
    else:
        doc = html.parse(str(path), parser=html.HTMLParser(encoding="utf-8"))
        counts = dict(
            part.rsplit(": ", 1)
            for part in doc.xpath("//h1/following-sibling::p[2]")[0].text_content().split(" · ")
        )
        notes = [n.text_content() for n in doc.xpath("//ul/li")]
    items = []
    updates = []
    for row in db.execute(
        "SELECT * FROM test_case_reviews WHERE run_id=? ORDER BY entry_number", (run,)
    ).fetchall():
        case = saved_case(row)
        result = grade_case(db, case)
        updates.append((result["verdict"], result["reason"], result["code_quote"], result["subject"],
                        result["subject_reason"], result["subject_request"], run, row["entry_number"],
                        row["source_url"], row["mention"], row["code_excerpt"]))
        items.append((case, result))
    with db:
        updated = db.executemany(
            """UPDATE test_case_reviews SET verdict=?,reason=?,code_quote=?,subject=?,subject_reason=?,subject_request=?
               WHERE run_id=? AND entry_number=? AND source_url=? AND mention=? AND code_excerpt=?""",
            updates,
        )
        if updated.rowcount != len(updates):
            raise RuntimeError("Saved cases changed during grading. Run the review again.")
        db.execute(
            "INSERT OR REPLACE INTO test_case_report_runs VALUES (?,?,?)",
            (run, json.dumps(counts), json.dumps(notes)),
        )
    report(path, repo, items, counts, notes)
    publish_index(db, path.parent)
    print(path, Counter(r["verdict"] for c, r in items), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo")
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--recheck",
        action="store_true",
        help="regrade the latest saved case evidence offline with local Qwen",
    )
    action.add_argument(
        "--new-run", action="store_true", help="refresh the PR snapshot as well as the category searches"
    )
    parser.add_argument("--git-cache", type=Path, help="bare clone of this repository")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    valid = TARGET.fullmatch(args.repo)
    if not valid or valid[2] or any(p in (".", "..") for p in args.repo.split("/")):
        parser.error("use OWNER/REPO")
    repo = args.repo
    name = repo.replace("/", "-")
    web = PublicPages()
    initialize(args.db)
    with closing(open_database(args.db)) as db:
        if args.recheck:
            recheck(db, repo)
            return
        notes, items, counts = [], [], {}
        run = open_search(db, web, repo, 1000, args.new_run)
        path = ROOT / "data" / "reports" / f"{name}-test-cases-{run}.html"

        def grade_one(case):
            with closing(open_database(args.db)) as grade_db:
                try:
                    return grade_case(grade_db, case)
                except ValueError as exc:
                    return {"verdict": "Ungraded", "reason": str(exc)}

        def process(cases):
            # GitHub requests stay serial while a separate worker grades the previous item locally.
            with ThreadPoolExecutor(max_workers=1) as grader:
                pending = deque()

                def record():
                    case, future = pending.popleft()
                    result = future.result()
                    items.append((case, result))
                    print(len(items), case.category, result["verdict"], case.source, flush=True)

                for case in cases:
                    pending.append((case, grader.submit(grade_one, case)))
                    while pending and (pending[0][1].done() or len(pending) >= 8):
                        record()
                while pending:
                    record()

        try:
            codes = list(code_cases(repo, args.git_cache or ROOT / "data" / (name + ".git"), web))
            counts["Code files"] = len({c.item for c in codes})
            process(codes)
            for kind in ("issues", "discussions", "commits", "pullrequests"):
                rows = search(web, repo, kind, notes)
                counts[kind] = len(rows)
                if kind == "pullrequests":
                    process(pr_cases(db, web, repo, run, rows, notes))
                else:
                    process(other_cases(web, repo, kind, rows, notes))
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO test_case_report_runs VALUES (?,?,?)",
                    (run, json.dumps(counts), json.dumps(notes)),
                )
                db.execute("DELETE FROM test_case_reviews WHERE run_id=?", (run,))
                db.executemany(
                    """INSERT INTO test_case_reviews
                    (run_id,entry_number,category,item_url,source_url,mention,surrounding_text,
                     evidence_origin,code_url,code_excerpt,verdict,code_quote,reason,
                     provenance,subject,subject_reason,subject_request)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        (
                            run,
                            i,
                            c.category,
                            c.item,
                            c.source,
                            c.mention,
                            c.context,
                            c.origin,
                            c.code_link,
                            c.code,
                            r["verdict"],
                            r.get("code_quote", ""),
                            r["reason"],
                            json.dumps(c.provenance, ensure_ascii=False),
                            r.get("subject"),
                            r.get("subject_reason"),
                            r.get("subject_request"),
                        )
                        for i, (c, r) in enumerate(items, 1)
                    ),
                )
        except (Exception, KeyboardInterrupt):
            report(
                path.with_suffix(".incomplete.html"),
                repo,
                items,
                counts,
                notes + ["Run interrupted. Coverage is incomplete."],
            )
            raise
        report(path, repo, items, counts, notes)
        publish_index(db, path.parent)
        print(path, counts, Counter(r["verdict"] for c, r in items), flush=True)
        if any(r["verdict"] == "Ungraded" for c, r in items):
            sys.exit("Some assessments require retry")


if __name__ == "__main__":
    main()
