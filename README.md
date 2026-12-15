# Brittle Index

A Python scraper and a local browser for paragraphs containing the whole word
`brittle` in GitHub pull requests. Requires Python 3.10 or newer with SQLite.
Run commands from the project directory. The public-web scraper uses Git,
lxml, and Qwen3 8B served locally by Ollama. It reads live GitHub pages using
the same SQLite index and local grader as the optional REST collector.

## Start, check, and stop the scraper and Ollama

Run these commands in PowerShell. On a new checkout, first install the
[web dependencies](#how-the-public-web-run-works).

### Start Ollama and the scraper

In one terminal, start the portable Ollama server and leave the window open.
If the server is already running, use the existing instance.

```powershell
Set-Location D:\Code\brittle_scraper
$env:OLLAMA_MODELS = (Resolve-Path .\data\ollama\models).Path
$env:OLLAMA_NO_CLOUD = '1'
.\data\ollama\ollama.exe serve
```

In a second terminal, start or resume a repository search. Replace
`apache/flink` with the repository you want to search.

```powershell
Set-Location D:\Code\brittle_scraper
.\data\web-venv\Scripts\python.exe -u search_prs.py apache/flink
```

### Check progress and server health

Run these commands from a separate terminal in the project directory. The
first prints saved scraper progress. Use the same repository, `--limit`, and
`--db` values you used to start the run. The second lists installed models
if the local Ollama server responds. Look for `qwen3:8b` in the output.

```powershell
.\data\web-venv\Scripts\python.exe search_prs.py apache/flink --status
(Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 5).models |
    Select-Object name
```

To see whether the scraper has a running process, check its command line.
This also finds the older `web_scraper.py` used for the pandas run.

```powershell
Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" |
    Where-Object { $_.CommandLine -match '\b(review_cases|search_prs|web_scraper|scraper)\.py\b' } |
    Format-List ProcessId, CommandLine
```

### Stop foreground or background processes

For a foreground run, press **Ctrl+C** in the scraper terminal. Then press
**Ctrl+C** in the Ollama terminal if you want to shut down the model server too.
Rerun the same scraper command to resume from saved progress.

For a background scraper, use the process listing above. Confirm the script
and repository in its command line, then enter that process ID at the prompt.
This stops the process immediately. Repeat the listing to verify it exited.

```powershell
Stop-Process -Id (Read-Host 'Enter the scraper ProcessId')
```

For background Ollama, find the portable server's process and stop it by ID.
If you started Ollama with the Windows tray app, use **Quit** from its tray
menu. Run the server health check again to verify it has shut down.

```powershell
Get-CimInstance Win32_Process -Filter "Name = 'ollama.exe'" |
    Format-List ProcessId, CommandLine
# Enter the ProcessId for the Ollama server shown above.
Stop-Process -Id (Read-Host 'Enter the Ollama server ProcessId')
```

## Search a repository for brittle first

### Present or reproduce a review

Open `data/reports/test-case-index.html` to filter saved passages. Select
**Python workflow and model prompts** to see the instructions. Select a row's
explanation to see the byline, highlighted source lines, location, reviewed
code and exact subject request.

**Subject** records what the word describes (Test, Production, Both, Unclear
or Unrelated). **Test verdict** checks whether the code supports a dependency
on a production detail. An order-dependent test can have subject Test while
falling outside the study definition. **Review disagreements** finds positive
test verdicts with a Production or Unrelated subject. **Text captured** lets
you inspect search excerpts separately from Markdown, files and rendered text.

The Python scripts call local Ollama at `127.0.0.1:11434/api/generate`.
The prompts live in `classify_subjects.py` and `case_prompts.py`. To print
the subject prompt and build a portable ZIP from SQLite, run these commands
from the project directory. Both work with Ollama stopped.

```powershell
.\data\web-venv\Scripts\python.exe classify_subjects.py --prompt
.\data\web-venv\Scripts\python.exe export_reviews.py
```

Share `data/reports/brittle-research.zip`. Extract the whole archive and open
`test-case-index.html`. From the extracted directory, inspect the request
for Flink PR #4376, case `3:15` in this dataset. Replace `python` with
`python3` on macOS.

```powershell
python python/classify_subjects.py --input data/results.json --case 3:15 --show-request
```

With Ollama serving `qwen3:8b`, replay the subject classification and the
initial test-dependency question. The second output precedes quote validation
and the conditional evidence audit. Older verdicts retain the initial grade
cache and rubric, but lack per-attempt transcripts.

```powershell
python python/classify_subjects.py --input data/results.json --case 3:15
python python/classify_subjects.py --input data/results.json --case 3:15 --verdict
```

The archive pairs `data/results.json` (one record per passage) with
`data/occurrences.json` (one record per keyword). In SQLite, inspect the same
locations with the `case_occurrences` view.

```sql
SELECT repo, source_url, author, original_author, text_basis, line_number,
       column_number, line_text, file_path, reviewed_line, subject, verdict
FROM case_occurrences
WHERE run_id = 3 AND entry_number = 15;
```

Lines and character columns start at 1. Tabs count as one character.
`line_number` refers to the captured comment, title, message or file.
`reviewed_line` refers to the diff and can be missing on outdated reviews.
Unverified excerpts have a position within the excerpt and a null source
line. Missing bylines stay null. Git blame identifies the last author of a
source line. An imported issue may have an original author and a GitHub
importer account. Automated bylines are labeled where identifiable.

### Update saved research data

New `review_cases.py` runs capture sources and both judgments. To revisit
older results, use these commands from the project directory. The first
refreshes bylines and positions from public GitHub pages. The second uses
local Qwen to classify the subject of each saved passage, reusing identical
requests. Either command accepts `--repo apache/flink` to narrow its scope.
Export again after making changes.

```powershell
.\data\web-venv\Scripts\python.exe refresh_sources.py
.\data\web-venv\Scripts\python.exe classify_subjects.py
.\data\web-venv\Scripts\python.exe export_reviews.py
```

For unresolved PR excerpts, the optional Scrapling pass uses installed Chrome
to render the public conversation and open available pagination controls.
It accepts only a unique phrase match around the keyword. GitHub can omit
the underlying thread. This path uses web pages and blocks REST and GraphQL
traffic. With `uv` installed, run the following from the project directory.

```powershell
uv run --no-project --with "scrapling[fetchers]==0.4.15" --with pygments python refresh_sources.py --scrapling
.\data\web-venv\Scripts\python.exe export_reviews.py
```

### Review brittle test cases across five categories

Start [local Ollama](#start-ollama-and-the-scraper), then run:

```powershell
.\data\web-venv\Scripts\python.exe -u review_cases.py apache/flink
.\data\web-venv\Scripts\python.exe -u review_cases.py apache/kafka
```

To repeat the same review on the two additional Java/Maven projects:

```powershell
.\data\web-venv\Scripts\python.exe -u review_cases.py apache/maven-surefire
.\data\web-venv\Scripts\python.exe -u review_cases.py SonarOpenCommunity/sonar-cxx
```

For further projects, GitHub's repository query `language:Java stars:>=50`
applies the language and star criteria. Check for a Maven `pom.xml` and
confirm the project uses it to build its Java modules.

`review_cases.py OWNER/REPO` searches Code, Issues, Pull requests, Discussions,
and Commits for the whole word `brittle`. For code, it searches a shallow Git
copy of the default branch and links to the exact revision and line. The other
categories use public GitHub pages. The command reuses the repository's saved
PR snapshot and grades. Add `--new-run` for a fresh PR snapshot.
Use `--recheck` to run the current grading rules on the last saved set of
mentions and code excerpts using just SQLite and local Ollama. The command
updates the HTML report and the `test_case_reviews` table.

Local Qwen reads the mention and available code. A relevant result identifies
a test that can break on an incidental production change or an assertion that
mechanically tracks a changing production value. Examples include exact
exception text, an extension count or a snapshot of a full JSON response.
The analyst can distinguish that susceptibility from a paired test and
production edit actually visible in a diff. A relevant verdict requires a
quote that the collector can find in the supplied code.

Open the standalone HTML report printed at the end under `data/reports`.
Open `data/reports/test-case-index.html` to filter mentions across completed
repositories by repository, source category, subject, test verdict, or captured text type.
It groups the findings by verdict and includes source links, matching text,
code and coverage notes. Inline-review excerpts show the reviewed lines.
For unanchored remarks, the collector looks for quoted code, linked changes
and candidate diff hunks using terms from the discussion. Search-index-only
excerpts and unloaded discussion text are labeled. Counts describe mentions,
and several mentions can refer to the same test.

### Review PR paragraph usage

Use `search_prs.py` to follow the repository-search workflow. It opens the
repository's Pull requests search with `is:pr "brittle" in:title,body,comments`,
across open and closed PRs, then visits the PRs on the results pages. This uses
the public GitHub website and consumes no REST or GraphQL API quota. GitHub
can still throttle website traffic.

Use the [PowerShell commands above](#start-check-and-stop-the-scraper-and-ollama)
to run a repository search or check its progress.

The collector freezes the distinct PR numbers returned by search and reads
their public discussions, including available paginated and inline reviews.
Python finds case-insensitive whole-word matches and preserves the full source
paragraph. Once collection finishes, Qwen interprets each hit using the PR
title, adjacent paragraphs, and the reviewed lines when available. The report
shows the original paragraph beside its interpretation and links to the source
and diff. For a discussion without an inline diff it links to the PR's Files
changed tab. The same source-specific grades appear in the match explorer.

The command prints the path to a standalone HTML discussion report in
`data/reports`. To choose a filename, pass `--report .\data\flink-review.html`.
Repeat the command after an interruption to resume the same candidate list and
interpret any pending paragraphs. Run it with `--new-run` to refresh the search.
`--limit 10` selects up to ten search candidates for a smaller run. Use the
same limit when checking status or resuming.

Coverage depends on what GitHub indexes and what the public pages expose.
The report shows the search count, how many PRs were selected, partial or
unavailable discussions, and candidates with no verified match. Diff text
provides context for a review comment. Mentions that appear exclusively in
changed files are outside the search.

## Monitor or resume the 10,000-PR pandas run

Open PowerShell in the project directory. To check the saved totals and the
running process:

```powershell
cd D:\Code\brittle_scraper
.\data\web-venv\Scripts\python.exe web_scraper.py pandas-dev/pandas --status
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
    Where-Object { $_.CommandLine -match '\bweb_scraper\.py\b' } |
    Format-List ProcessId, CommandLine
```

To watch the existing background run, follow its progress log. Each completed
PR gets a line, including PRs with zero matches:

```powershell
Get-Content .\data\pandas-web-10000.log -Tail 5 -Wait
```

Press **Ctrl+C** to stop watching. The background scraper keeps running.
Website throttle waits appear in the progress log. To inspect partial pages
and errors:

```powershell
Get-Content .\data\pandas-web-10000-errors.log -Tail 5
```

Once the pandas process has exited, start or resume the same run in the
foreground. After a reboot, [start Ollama](#start-ollama-and-the-scraper) first.

```powershell
cd D:\Code\brittle_scraper
.\data\web-venv\Scripts\python.exe -u web_scraper.py pandas-dev/pandas --limit 10000
```

The foreground run prints progress directly in that window. **Ctrl+C** stops
the scraper. Repeating the command resumes the frozen list and retries failed
pages. Add `--new-run` to select the newest 10,000 PRs as of a new start time.
To browse results while it runs, start [the match explorer](#browse-matches)
in another PowerShell window.

## How the public-web run works

The first launch lists public PR head refs using Git and freezes the highest
10,000 distinct PR numbers, across open, merged and closed PRs. If the repository
has fewer refs, the status shows the actual number selected. On a fresh checkout
install the web dependency once:

```powershell
python -m venv data/web-venv
.\data\web-venv\Scripts\python.exe -m pip install -r requirements-web.txt
```

Qwen calls a read-only tool for each assigned PR. The tool fetches the public
conversation page, follows discussion pagination, and reads GitHub's original
Markdown where available, with a visible-text fallback. It shortlists passages
containing the keyword and their neighbors. Qwen selects paragraph IDs; the
scraper verifies each selection against the source and stores the full paragraph
and permalink. Pages without any literal hits need only the initial model call.

The web worker issues serial requests at least two seconds apart and waits
on GitHub throttles. `complete` means the available public conversation and
recognized discussion fragments were read. `partial` means some text or
fragments could not be retrieved; visible matches are still saved. Deleted or
unavailable pages and parse failures are counted separately. Refresh the
[explorer](http://127.0.0.1:8765/) to see the latest totals.

## Optional REST collector

```powershell
python scraper.py 'pytest-dev/pytest#8555'
python scraper.py astral-sh/ruff pandas-dev/pandas --limit 100
python scraper.py pytest-dev/pytest --since 2025-01-01 --until 2025-12-31
```

A repository target visits open and closed PRs, newest creation date first.
`--limit` caps the number visited **per target**, including previously scanned
PRs. Omit it to scan the selected range. Both date bounds are inclusive UTC dates.
For larger runs, sign into GitHub CLI with `gh auth login` or supply a token
in `GITHUB_TOKEN` or `GH_TOKEN` before launch. Public repositories also work
anonymously. The collector follows pagination and waits when GitHub reports a
rate limit.

The collector checks PR titles, descriptions, conversation comments, review
summaries, and inline review comments. It splits raw Markdown at blank lines
and saves each matching block verbatim with its repository, PR, and source URLs.
A paragraph with two occurrences produces one row. A matching title is its own
row. Use a source filter in the explorer for comment-only analysis.

Each successfully scanned PR is saved in one SQLite transaction, including PRs
with zero matches. Re-run the same command after an interruption; completed PRs
with an unchanged GitHub update timestamp are skipped. Use `--refresh` to
re-read all selected discussions, including deletions or edits that do not move
the PR timestamp. A successful refresh replaces the previous matches for that PR.
Collection fetches the discussion endpoints per selected PR, so the number of
API requests grows with the number of PRs and pages of discussion.

## Grade paragraphs

After saving a matching PR and again at the end of a run, the scraper grades
pending matches through the local Ollama
server at `127.0.0.1:11434`. To grade an existing database or resume an
interrupted grading run, use `python grade.py`. Use `--no-grade` on the scraper
to collect while Ollama is offline. Collection commits before grading.

On this workstation the portable runtime and model are in `data/ollama`.
Follow the [Ollama startup commands](#start-ollama-and-the-scraper).

On another machine, install [Ollama](https://ollama.com/download), start it,
and run `ollama pull qwen3:8b` once. The collector, grader and UI all accept
`--db PATH` and use `data/brittle.sqlite3` by default.

| Grade | Meaning | Example |
|---|---|---|
| 2/2 · Code | The word describes implementation quality. | “The test exposes a brittle parser.” |
| 2/2 · Test | It describes a test, assertion, mock, or fixture. | “Matching the full error string makes this assertion brittle.” |
| 2/2 · Code and test | Both subjects are explicitly described as brittle. | “Both the parser and its tests are brittle.” |
| 1/2 · Unclear | A quality judgment is plausible, but its subject is unclear. | “That seems brittle.” |
| 0/2 · Unrelated | The term is incidental, an identifier, or refers to something outside code or test quality. | “Rename the variable brittle to enabled.” |

The grade measures relevance. A change that makes a test *less* brittle still
earns 2/2. Each grade includes a short reason. The grader uses only the paragraph
itself. For oversized paragraphs it examines context around every occurrence.
SQLite caches each validated result by exact text, model and rubric version.
Unchanged paragraphs reuse their grades, and edited text is graded on the next run.
Model failures leave paragraphs marked **Ungraded** and can be retried.

## Browse matches

```powershell
python ui.py
```

Open [the match explorer](http://127.0.0.1:8765/). Search paragraph text or an
exact PR number such as `#8555`, choose a repository, source, or usage grade, and apply the
filters. Expand long paragraphs to read their full text. Repository names, PR
numbers, and source labels link to GitHub. The totals at the top cover the full
index. The table count reflects the active filters.

The UI binds to loopback, supports `--port`, and reads newly committed data on
each page load. Stop it with Ctrl+C.
