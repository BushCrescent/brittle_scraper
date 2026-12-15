"""Read public GitHub PR conversation pages and their discussion fragments."""

import gzip
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from lxml import etree, html


SITE = "https://github.com/"
ANCHOR = re.compile(r"(pullrequest-|issuecomment-|pullrequestreview-|discussion_r)(\d+)$")
KINDS = {"pullrequest-": "pr_body", "issuecomment-": "conversation_comment",
         "pullrequestreview-": "review", "discussion_r": "inline_comment"}

SEARCH_QUERY = 'is:pr "brittle" in:title,body,comments'


def search_url(repo, page=1):
    return f"{SITE}{repo}/pulls?" + urlencode({"q": SEARCH_QUERY, "page": page})


def search_numbers(web, repo, limit):
    numbers = {}
    page = 1
    while True:
        url = search_url(repo, page)
        raw = web.fetch(url)
        try:
            doc = html.fromstring(raw)
            data = json.loads(doc.xpath('//script[@data-target="react-app.embeddedData"]/text()')[0])["payload"]
            result = data["repoPullsDashboardContentRoute"]
            owner = data["repoPullsDashboardLayoutRoute"]["repository"]
            if (f"{owner['ownerLogin']}/{owner['name']}".casefold() != repo.casefold()
                    or result["currentPage"] != page or not isinstance(result["results"], list)):
                raise ValueError("unexpected search page")
            total, last_page = result["totalCount"], result["totalPages"]
            if not all(type(n) is int and n >= 0 for n in (total, last_page)):
                raise ValueError("invalid result count")
            if page == 1:
                reported = total
            if total > 0 and not result["results"] and page == 1:
                raise ValueError("missing search results")
            for row in result["results"]:
                n = row["number"]
                if type(n) is not int or n < 1 or row["repoNameWithOwner"].casefold() != repo.casefold():
                    raise ValueError("invalid PR identity")
                numbers[n] = None
                if len(numbers) >= limit:
                    break
        except (KeyError, AttributeError, TypeError, ValueError, IndexError, etree.ParserError) as exc:
            raise ValueError(f"Could not verify GitHub search results at {url}") from exc
        if page >= last_page or len(numbers) >= limit or not result["results"]:
            return list(numbers), reported
        page += 1


def latest_numbers(repo, limit):
    result = subprocess.run(
        ["git", "ls-remote", "--refs", SITE + repo + ".git", "refs/pull/*/head"],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"Git could not list public PR refs: {result.stderr.strip()}")
    numbers = {int(n) for n in re.findall(r"\trefs/pull/(\d+)/head$", result.stdout, re.M)}
    if not numbers:
        raise RuntimeError("No public pull-request refs were returned.")
    return sorted(numbers, reverse=True)[:limit]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def retry_delay(header, default):
    if header:
        try:
            return max(default, int(header))
        except ValueError:
            try:
                return max(default, (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return default


class PublicPages:
    def __init__(self):
        self.opener = build_opener(NoRedirect)
        self.next_request = 0

    def fetch(self, url, parent=None):
        if urlsplit(url).scheme != "https" or urlsplit(url).netloc != "github.com":
            raise ValueError("Expected a public github.com page.")
        return self._fetch(url, parent, "text/html")

    def fetch_diff(self, repo, kind, ref):
        if kind == "pull" and re.fullmatch(r"[0-9]+", str(ref)):
            url = f"https://patch-diff.githubusercontent.com/raw/{repo}/pull/{ref}.diff"
        elif kind == "commit" and re.fullmatch(r"[a-f0-9]{40}", str(ref)):
            url = f"{SITE}{repo}/commit/{ref}.diff"
        else:
            raise ValueError("Invalid diff reference")
        return self._fetch(url, None, "text/plain")

    def _fetch(self, url, parent, content_type):
        headers = {"User-Agent": "BrittleIndex/1.0", "Accept": content_type, "Accept-Encoding": "gzip"}
        if parent:
            headers.update({"X-Requested-With": "XMLHttpRequest", "Referer": parent})
        failures = throttles = 0
        while True:
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + 2
            try:
                with self.opener.open(Request(url, headers=headers), timeout=45) as response:
                    if response.headers.get_content_type() != content_type:
                        raise ValueError("GitHub returned an unexpected content type")
                    data = response.read()
                    if response.headers.get("Content-Encoding") == "gzip":
                        data = gzip.decompress(data)
                    return data.decode("utf-8", errors="replace")
            except HTTPError as exc:
                body = exc.read(16000).lower()
                limited = exc.code == 429 or (exc.code == 403 and (
                    exc.headers.get("Retry-After") or b"rate limit" in body or b"too many requests" in body
                ))
                if not limited and exc.code not in (500, 502, 503, 504):
                    raise
                if limited:
                    delay = retry_delay(exc.headers.get("Retry-After"), min(3600, 60 * 2**min(throttles, 6)))
                    throttles += 1
                else:
                    failures += 1
                    delay = retry_delay(exc.headers.get("Retry-After"), 2**failures)
                reason = f"HTTP {exc.code}"
            except (URLError, TimeoutError, ConnectionError, HTTPException) as exc:
                failures += 1
                delay, reason = 2**failures, str(exc)
            if failures >= 6:
                raise RuntimeError(f"GitHub web retries exhausted for {url}: {reason}. Resume the same run later.")
            self.next_request = time.monotonic() + delay
            print(f"GitHub web: {reason}. Waiting {delay:.0f}s before another request.", flush=True)


def source_anchor(element):
    for parent in (element, *element.iterancestors()):
        match = ANCHOR.fullmatch(parent.get("id", ""))
        if match:
            return KINDS[match[1]], match[0]
    return None


def comment_author(container):
    """Only use the byline of this comment, never a nested reply or a mention."""
    for author in container.xpath('.//a[contains(concat(" ", normalize-space(@class), " "), " author ")]'):
        if source_anchor(author) != source_anchor(container):
            continue
        href = author.get("href", "")
        if re.fullmatch(r"/[\w-]+", href):
            return href[1:]
        if re.fullmatch(r"/apps/[\w-]+", href):
            return href.split("/")[-1] + "[bot]"
    return None


def review_file_link(thread, pr_url):
    links = thread.xpath('.//a[contains(@href,"#diff-")]')
    if links:
        link = urljoin(pr_url, links[0].get("href"))
        if re.fullmatch(re.escape(pr_url) + r"/files(?:/[a-fA-F0-9]+(?:\.\.[a-fA-F0-9]+)?)?"
                        r"#diff-[a-fA-F0-9]+(?:[LR][0-9]+)?", link):
            return links[0].get("title") or links[0].text_content().strip(), link
    return None, None


def read_sources(doc, pr_url, metadata=None):
    found = {}
    markdown = set()
    embedded_authors = {}
    issues = []
    for script in doc.xpath('//script[@data-target="react-partial.embeddedData"]'):
        try:
            props = json.loads(script.text or "{}").get("props", {})
        except ValueError:
            continue
        if not isinstance(props, dict) or props.get("anchorPrefix") != "discussion_r":
            continue
        comment = props.get("comment") or {}
        key = source_anchor(script)
        if not key or comment.get("url") != f"{pr_url}#{key[1]}" or not comment.get("body"):
            continue
        found[key] = comment["body"]
        markdown.add(key)
        embedded_authors[key] = ((comment.get("author") or {}).get("login"),
                                 bool(comment.get("automatedComment")))
    for copy in doc.xpath('//clipboard-copy[@value and ('
                          '@data-dd-action-name="comment.copy_markdown" or '
                          '@data-dd-action-name="pr.description.copy_markdown")]'):
        key = source_anchor(copy)
        if key:
            found[key] = copy.get("value")
            markdown.add(key)
        else:
            issues.append("unidentified Markdown source")
    for body in doc.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," js-comment-body ")]'):
        key = source_anchor(body)
        if key not in found and body.text_content().strip():
            # If GitHub omits its Markdown, record the visible paragraph boundaries.
            if key:
                blocks = body.xpath('.//p|.//pre|.//li[not(.//p) and not(.//li)]')
                found[key] = "\n\n".join(e.text_content() for e in blocks) or body.text_content()
            else:
                issues.append("unidentified discussion body")
    sources = {(kind, pr_url if kind == "pr_body" else f"{pr_url}#{anchor}"): text
               for (kind, anchor), text in found.items()}
    if metadata is not None:
        for node in doc.xpath('//*[@id]'):
            anchor = node.get("id")
            match = ANCHOR.fullmatch(anchor)
            if not match:
                continue
            kind = KINDS[match[1]]
            if (kind, anchor) not in found:
                continue
            url = pr_url if kind == "pr_body" else f"{pr_url}#{anchor}"
            info = {"author": comment_author(node),
                    "basis": "Markdown" if (kind, anchor) in markdown else "Rendered text"}
            if (kind, anchor) in embedded_authors:
                info["author"], info["automated"] = embedded_authors[kind, anchor]
            if kind == "inline_comment":
                thread = node.xpath("ancestor::review-thread-collapsible[1]")
                if thread:
                    numbers = thread[0].xpath('.//td[@data-line-number and @data-line-number!=""]')
                    if numbers and numbers[-1].get("data-line-number").isdigit():
                        cell = numbers[-1]
                        info["reviewed_line"] = int(cell.get("data-line-number"))
                        info["review_side"] = "LEFT" if "deletion" in cell.get("class", "") else "RIGHT"
                    info["file_path"], info["review_url"] = review_file_link(thread[0], pr_url)
            metadata[kind, url] = info
    return sources, issues


def discussion_links(doc, pr_url):
    pr_path = urlsplit(pr_url).path
    repo_path = pr_path.rsplit("/pull/", 1)[0]
    links = []
    for item in doc.xpath('//include-fragment[@src]|//turbo-frame[@src]|'
                          '//form[contains(@class,"ajax-pagination") and @action]'):
        if item.tag == "form" and item.get("method", "get").lower() != "get":
            continue
        url = urljoin(pr_url, item.get("src") or item.get("action"))
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc) != ("https", "github.com"):
            continue
        suffix = parsed.path.removeprefix(pr_path + "/")
        if (parsed.path.startswith(pr_path + "/") and re.fullmatch(
            r"timeline_more_items|reviews/\d+(?:/more_threads)?|review_comment/\d+|"
            r"(?:review_threads|threads)/[\w/-]+", suffix
        )) or re.fullmatch(re.escape(repo_path) + r"/issue_comments/\d+", parsed.path):
            links.append(url)
        elif item.tag == "form":
            # A newly introduced pagination route needs inspection before claiming coverage.
            raise ValueError(f"Unrecognized discussion pagination link: {parsed.path}")
    return links


def read_thread_context(doc, pr_url, context):
    for thread in doc.xpath('//review-thread-collapsible'):
        path, link = review_file_link(thread, pr_url)
        if not link:
            continue
        lines = []
        for cell in thread.xpath('.//td[contains(concat(" ",normalize-space(@class)," ")," blob-code ")]'):
            css = cell.get("class", "").split()
            marker = "+" if "blob-code-addition" in css else "-" if "blob-code-deletion" in css else " "
            inner = cell.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," blob-code-inner ")]')
            code = inner[0] if inner else cell
            lines.append(marker + code.text_content().rstrip("\r\n"))
        snippet = "\n".join(lines[-16:])
        for anchor in thread.xpath('.//*[@id and starts-with(@id,"discussion_r")]/@id'):
            if ANCHOR.fullmatch(anchor):
                context[f"{pr_url}#{anchor}"] = (path, link, snippet)


def read_pull_request(web, repo, number, context=None, metadata=None):
    pr_url = f"{SITE}{repo}/pull/{number}"
    try:
        doc = html.fromstring(web.fetch(pr_url))
    except etree.ParserError as exc:
        raise ValueError(f"Unreadable PR page at {pr_url}") from exc
    data = doc.xpath('//script[@data-target="react-app.embeddedData"]/text()')
    try:
        pr = json.loads(data[0])["payload"]["pullRequestsLayoutRoute"]["pullRequest"]
        if pr["number"] != number or not isinstance(pr["title"], str):
            raise ValueError("PR identity mismatch")
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Could not verify public PR metadata on {pr_url}") from exc
    sources, issues = read_sources(doc, pr_url, metadata)
    if context is not None:
        read_thread_context(doc, pr_url, context)
    sources["pr_title", pr_url] = pr["title"]
    if metadata is not None:
        owner = (pr.get("author") or {}).get("login")
        metadata["pr_title", pr_url] = {"basis": "Title", "author": owner}
        body = metadata.get(("pr_body", pr_url))
        if body and not body["author"]:
            body["author"] = owner
    if not doc.xpath('//*[contains(concat(" ", normalize-space(@class), " "), " js-pull-discussion-timeline ")]'):
        raise ValueError("GitHub did not return its discussion timeline")
    pending = discussion_links(doc, pr_url)
    seen = set()
    while pending:
        url = pending.pop()
        if url in seen:
            continue
        seen.add(url)
        try:
            raw = web.fetch(url, pr_url)
        except RuntimeError as exc:
            # The public timeline is still usable if one deferred fragment exhausts its retries.
            issues.append(str(exc))
            continue
        except HTTPError as exc:
            if exc.code not in (404, 410):
                raise
            issues.append(f"HTTP {exc.code} for {url}")
            continue
        try:
            fragment = html.fragment_fromstring(raw, create_parent=True)
        except etree.ParserError:
            issues.append(f"unreadable discussion fragment at {url}")
            continue
        if fragment.xpath('.//script[@data-target="react-app.embeddedData"]') or not len(fragment):
            issues.append(f"expected discussion fragment at {url}")
            continue
        extra, warnings = read_sources(fragment, pr_url, metadata)
        if context is not None:
            read_thread_context(fragment, pr_url, context)
        sources.update(extra)
        issues.extend(warnings)
        pending.extend(discussion_links(fragment, pr_url))
    return sources, issues
