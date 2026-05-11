# Help Documentation PDF Creator — Technical Guide

## What this script does

[Help_documentation_pdf_creator.py](Help_documentation_pdf_creator.py) scrapes **Salesforce Help articles** (`help.salesforce.com/s/articleView?id=...`) and produces **one clean PDF per article**.

Unlike the developer-docs scraper, this script:

- Treats every URL as a **standalone** target. There is **no** sidebar / sublink crawling and **no** mega-PDF merge.
- Pierces help.salesforce.com's nested LWC (Lightning Web Components) shadow DOM to reach the actual article body.
- Strips the heavy Experience Cloud chrome (top bar, TOC sidebar, feedback widget, right-side rail, overlay layer, global C360 nav) while preserving the full article: h1, paragraphs, tables, code blocks, images, lists, breadcrumb.
- Names each PDF after the article ID from the `?id=` query param.

---

## Inputs and outputs

### Input
A CSV file (default: `SME Asset List - URL List - Playright copy.csv`) with a column named **`SME Name`** (case-insensitive — this is the column that actually holds the URLs; the name is historical). Override at runtime: `python Help_documentation_pdf_creator.py my_links.csv`.

### Output (rooted at `output_articles/`)

```
output_articles/
├── PDFs/
│   ├── <article_id>.pdf
│   └── ...
├── Articles_Records.csv     ← metadata for every successful article
└── failed_urls.txt          ← URLs that failed (with reason)
```

`Articles_Records.csv` columns: `URL`, `Title`, `Description`, `PDF File`.

---

## High-level architecture

```
┌──────────────┐    ┌────────────────┐    ┌────────────────┐
│ main()       │───▶│ run(urls)      │───▶│ NUM_WORKERS    │
│ - read CSV   │    │  - build queue │    │ worker tasks   │
│ - mkdirs     │    │  - one browser │    │ pull URLs from │
│ - call run() │    │  - gather()    │    │ queue, scrape  │
└──────────────┘    └────────────────┘    └───────┬────────┘
                            │                     │
                            ▼                     │
                    ┌────────────────┐            │
                    │ append_records │◀───────────┘
                    │ write_failed   │
                    └────────────────┘
```

One headless Chromium, **3** concurrent worker tasks (default `NUM_WORKERS`), each with its own browser context. The queue is pre-loaded with every URL up front and drained cooperatively.

---

## Step-by-step technical flow

### 1. Startup ([main()](Help_documentation_pdf_creator.py#L902))

1. Read URLs from the CSV ([read_links](Help_documentation_pdf_creator.py#L596)) — case-insensitive column match, dedup preserves CSV order, fragments stripped.
2. Create `output_articles/` and `output_articles/PDFs/`.
3. Call `run(urls, pdf_dir, records_csv, failed_log)`.

### 2. Queue construction ([run()](Help_documentation_pdf_creator.py#L866))

Every URL is enqueued as a `(idx, total, url, slug)` tuple. The slug is derived once up front so the worker can decide whether to skip the URL **before** opening the page:

- [slug_from_url](Help_documentation_pdf_creator.py#L576) parses the URL, extracts the `?id=...` query param, strips any `.html` suffix, and sanitizes. Falls back to the last path segment if no `id` query param is present.

Then a single Chromium is launched and `NUM_WORKERS` workers run via `asyncio.gather()`.

### 3. Per-URL work in a worker ([worker()](Help_documentation_pdf_creator.py#L734))

For every queued tuple:

1. **Cooldown gate** — `state.cooldown_event.wait()` blocks if another worker has triggered a global pause.
2. **Resume check** — if `<pdf_dir>/<slug>.pdf` already exists and is larger than 1 KB, skip immediately. Re-running the script never re-prints articles that already have a real PDF on disk.
3. **Navigate** ([load_and_extract](Help_documentation_pdf_creator.py#L661)):
   - `page.goto(url, wait_until='networkidle')` with a 90 s timeout.
   - Wait up to 30 s for an `<h1>` to attach to the DOM (`page.locator('h1').first.wait_for(state='attached')`).
   - 1.5 s render-settle.
   - Run `GET_CONTENT_JS` to extract title + first qualifying paragraph (≥ 40 chars, ≤ 800 chars).
4. **Error-page detection** ([is_error_page](Help_documentation_pdf_creator.py#L591)) — if the title matches patterns like `beep boop`, `that did not compute`, `oops` (whole word), trigger a global 180 s cooldown ([State.trigger_cooldown](Help_documentation_pdf_creator.py#L648)) and retry once. If it still fails, log to `failed_urls.txt` and skip.
5. **Save the PDF** ([save_pdf](Help_documentation_pdf_creator.py#L687)) — the full cleanup pipeline below. On any failure, record `(url, reason)` in `state.failed`.
6. **Record the row** in `state.results` (under `results_lock`).

### 4. The PDF cleanup pipeline ([save_pdf](Help_documentation_pdf_creator.py#L687))

This is the part that makes help.salesforce.com PDFs look clean. The page is heavily Lightning Web Components (LWC) — most content lives **inside shadow roots** that `document.querySelectorAll` cannot reach. Every step recurses into open shadow roots.

| Stage | Function | Purpose |
|---|---|---|
| 1 | `page.emulate_media('screen')` | Print in screen mode so visible styles survive. |
| 2 | `SCROLL_TO_EXPAND_JS` | Scroll from top to bottom in viewport-height steps, then back to top. Triggers any intersection-observer / lazy-loaded content **before** cleanup starts so it's present in the DOM. |
| 3 | `SHADOW_CLEANUP_JS` | Walk every shadow root and remove the LWC chrome: `c-hc-article-top-bar`, `c-hc-table-of-content`, `c-hc-article-feedback`, `.table-of-content`, `.right-side`, `.overlay`. Also remove See-Also / "Was this helpful" / "Related Topics" sections by heading-text match. Finally strip top-level light-DOM page chrome: `#c360-wrapper`, `hgf-c360nav`, `hgf-c360contextnav`, `#auraLoadingBox`, `#auraErrorMask`. |
| 4 | `ISOLATE_VIEWER_JS` | Find `<c-hc-article-viewer>` in the light DOM (fallback: any `<main>` with ≥ 200 chars of text). Walk from the anchor up to `<body>` and remove every sibling at every level; force width/padding to fill the page. Same pattern as the developer-docs scraper's `CLEANUP_JS` but anchored on the Help-page LWC root. |
| 5 | `EXPAND_CONTENT_JS` | The Help layout uses `div.content.with-toc { height: calc(100vh - 60px); overflow-y: auto }`, which clips the article body to one viewport in print output. This stage walks every block-level element, detects "has a concrete height AND clips overflow", and resets `height: auto`, `max-height: none`, `overflow: visible`. Skips intentionally-clipped elements (buttons, inputs, media, inline tags). |
| 6 | `FIX_TABLES_JS` | Wide Help tables don't fit A4 width. Counts columns per table, applies `font-size: 9px / 11px` and tighter padding above thresholds, forces `table-layout: fixed; width: 100%`, removes explicit `<col width>` constraints, sets `word-break: break-word` on cells, and clears `overflow-x: auto/scroll` on table wrappers. |
| 7 | `REMOVE_STICKY_JS` | Walk the full shadow tree and remove every element with `position: fixed` or `position: sticky` (floating chat widgets, banners). |
| 8 | `REBUILD_CODE_BLOCKS_JS` | Replace `<dx-code-block>` (reads clean text from the `code-block` HTML attribute — no line-number spans, no toolbar) and generic `<pre>` with styled clones. Strip adjacent toolbar/header/button siblings up to 3 ancestor levels. |
| 9 | `FORCE_IMAGES_JS` | Strip `loading="lazy"`, force `loading="eager"`, set `image-rendering: high-quality`, then `await` every `<img>` (5 s hard cap per image). |
| 10 | `FORCE_WHITE_BG_JS` | Experience Cloud's wrapper divs (`div.cHCPortalTheme`, `div.ht-body`, etc.) carry a light-gray surface color that bleeds through as a tinted PDF background. This stage whites out `html` + `body`, walks every ancestor of the article viewer, and clears any non-white / non-transparent backgrounds across the document. |
| 11 | `page.wait_for_timeout(PDF_SETTLE_MS)` | 800 ms render-settle. |
| 12 | `page.pdf(...)` | A4, 1.5 cm margins, `print_background=True`. Context uses `device_scale_factor=2`. |

### 5. After the queue drains ([run()](Help_documentation_pdf_creator.py#L866) tail)

1. **Close** the browser.
2. **Append results** to `Articles_Records.csv` ([append_records_csv](Help_documentation_pdf_creator.py#L822)) — header is written only on first create; rows whose URL already appears in the CSV are skipped (resume-safe).
3. **Write failures** to `failed_urls.txt` ([write_failed_log](Help_documentation_pdf_creator.py#L856)) — appended.
4. Print summary: successful count, failure count, output paths.

---

## Concurrency model

`State` ([line 635](Help_documentation_pdf_creator.py#L635)) holds:

| Field | Lock | Purpose |
|---|---|---|
| `queue` | (internal) | Pre-populated with every URL before workers start. |
| `results` | `results_lock` | Successful rows accumulated by all workers. |
| `failed` | `failed_lock` | `(url, reason)` tuples for write_failed_log. |
| `cooldown_event` | `cooldown_lock` | Cooperative global pause when rate-limit detected. |

Workers loop until `queue.get_nowait()` raises `QueueEmpty`. `task_done()` is called in `finally`. The script does not call `queue.join()` because `asyncio.gather(*workers)` already waits for every worker to exit.

---

## Configuration knobs

At the top of the file ([lines 38-50](Help_documentation_pdf_creator.py#L38-L50)):

| Constant | Default | Effect |
|---|---|---|
| `INPUT_CSV` | `SME Asset List - URL List - Playright copy.csv` | Default input. |
| `LINK_COL` | `SME Name` | Column name holding the URLs (case-insensitive). |
| `NUM_WORKERS` | `3` | Concurrent workers. |
| `OUTPUT_DIR` | `output_articles` | Root of all artifacts. |
| `PDFS_SUBDIR` | `PDFs` | Where per-article PDFs land. |
| `RECORDS_CSV` | `Articles_Records.csv` | Filename inside `OUTPUT_DIR`. |
| `PAGE_TIMEOUT_MS` | `90_000` | Per-page Playwright timeout (higher than dev-docs because Experience Cloud is slow). |
| `H1_WAIT_MS` | `30_000` | Maximum wait for `<h1>` to attach. |
| `SETTLE_MS` | `1500` | Pause after h1 attach before content extraction. |
| `PDF_SETTLE_MS` | `800` | Pause after DOM cleanup before printing. |
| `COOLDOWN_SECS` | `180` | Global pause when rate-limit detected. |

---

## Resume / re-run behavior

- **PDF on disk = done.** If `<slug>.pdf` already exists and is > 1 KB, the worker skips that URL entirely — no network call, no scraping. Delete the file to force a re-scrape.
- **`Articles_Records.csv`** is appended, not rewritten. The existing-URL check inside `append_records_csv` prevents duplicate rows.
- **`failed_urls.txt`** is appended each run — re-runs may add new entries; old entries are not cleared. Manage manually.
- **Interrupt with Ctrl+C** — the `KeyboardInterrupt` handler inside `run()` falls through to `append_records_csv` + `write_failed_log`, so progress is saved.

---

## Why this script needs its own pipeline (vs the developer-docs scraper)

The two sites are technically very different even though they belong to the same vendor:

| | developer.salesforce.com docs | help.salesforce.com articles |
|---|---|---|
| Renderer | Mostly static HTML inside `<main>` | LWC shadow DOM inside `<c-hc-article-viewer>` |
| Content discovery | Sidebar TOC + nested children | Each URL is a standalone article |
| Chrome to strip | nav, aside, feedback, footer | C360 wrapper, top bar, TOC, feedback, right rail, overlay |
| Background | Already white | Light-gray Experience Cloud surface — must be forced white |
| Lazy content | Mostly eager | Intersection-observer driven — must scroll first |
| Table sizing | Usually fits A4 | Often very wide — must be shrunk and word-wrapped |
| Output | One mega-PDF per guide | One PDF per article |

That's why both scripts exist instead of one configurable script — the cleanup pipelines diverge enough that merging them would obscure both flows.

See [Developer_links_scrapper_and_PDF_creator_guide.md](Developer_links_scrapper_and_PDF_creator_guide.md) for the developer-docs flow.
