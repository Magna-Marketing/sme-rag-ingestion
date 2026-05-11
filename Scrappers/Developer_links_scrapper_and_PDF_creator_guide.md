# Developer Links Scraper & PDF Creator — Technical Guide

## What this script does

[Developer_links_scrapper_and_PDF_creator.py](Developer_links_scrapper_and_PDF_creator.py) is the end-to-end pipeline for scraping **Salesforce developer documentation guides** (sites under `developer.salesforce.com`, `architect.salesforce.com`, etc. that render a sidebar table-of-contents).

For each parent URL in the input CSV, it:

1. **Crawls** every link reachable from that page's sidebar — top-level entries plus nested children, recursively, automatically expanding any collapsed sidebar items.
2. **Saves** each discovered page as a clean per-page PDF (page chrome / nav / feedback widgets stripped out).
3. **Merges** all per-page PDFs into a single "mega-PDF" for that parent URL, with a bookmark tree mirroring the sidebar hierarchy.
4. **Appends** a metadata row for every captured page to a single shared `PDFs_Records.csv`.

The script is **idempotent** — re-running it after a crash, interruption, or partial input picks up where it left off and never reprocesses a fully-completed guide.

---

## Inputs and outputs

### Input
A CSV file (default: `Parent_links.csv`) with a column named **`Parent URL`** (case-insensitive). Override the path at runtime: `python Developer_links_scrapper_and_PDF_creator.py my_links.csv`.

Each row's URL is treated as the **root** of one documentation guide. The script discovers everything else by crawling that page's sidebar.

### Output (rooted at `output/`)

```
output/
├── Mega_PDFs/
│   ├── <slug>_complete.pdf              ← one merged PDF per parent URL
│   └── ...
├── pdfs_pages/
│   └── <slug>/
│       ├── 0001_<Page_Title>.pdf        ← per-page PDFs (kept for resume)
│       ├── 0002_<Page_Title>.pdf
│       ├── ...
│       └── checkpoint.csv               ← interim per-run save
├── PDFs_Records.csv                     ← accumulated metadata across all runs
└── failed_urls.txt                      ← URLs the scraper gave up on
```

`PDFs_Records.csv` columns: `Main URL`, `Sublink URL`, `Sublink Title`, `Description`, `Link Type` (`main` / `top-level` / `nested-L1`+), `Depth`, `PDF Name`.

---

## High-level architecture

```
┌──────────────┐    ┌──────────────────┐    ┌────────────────┐
│ main()       │───▶│ run(main_url)    │───▶│ NUM_WORKERS    │
│ - read CSV   │    │  per parent URL  │    │ worker tasks   │
│ - resume     │    │  - spin browser  │    │ pull from      │
│   filter     │    │  - seed queue    │    │ shared queue,  │
│ - loop URLs  │    │  - wait for join │    │ scrape pages   │
└──────────────┘    └──────────────────┘    └───────┬────────┘
                            │                       │
                            ▼                       │
                    ┌──────────────────┐            │
                    │ dfs_sort +       │◀───────────┘
                    │ merge_pdfs +     │  (results posted to state)
                    │ append_to_shared │
                    └──────────────────┘
```

- One Playwright browser is launched per parent URL.
- `NUM_WORKERS` async worker tasks (default **4**) share a single `asyncio.Queue` and a `ScraperState` object.
- Each worker owns its own browser context + page, so requests are isolated but the browser process is shared.
- Workers cooperatively scrape until the queue drains, then the main coroutine merges per-page PDFs into the mega-PDF.

---

## Step-by-step technical flow

### 1. Startup and resume check ([main()](Developer_links_scrapper_and_PDF_creator.py#L1340))

1. Read parent URLs from the CSV ([read_parent_links](Developer_links_scrapper_and_PDF_creator.py#L1226)).
2. Compute a **slug map** ([compute_slug_map](Developer_links_scrapper_and_PDF_creator.py#L1623)) — each URL gets a unique, filesystem-safe identifier derived from its path. Collisions are resolved by growing the slug from the tail of the URL path; a SHA1 suffix is the last-resort tie-breaker.
3. Determine what's already done:
   - **Fully completed** ([is_guide_done](Developer_links_scrapper_and_PDF_creator.py#L1328)): the mega PDF exists on disk **and** the Main URL appears in `PDFs_Records.csv`. Both signals must agree — a guide that crashed mid-merge will not be skipped.
   - **Already covered as a sublink** ([load_captured_sublink_urls](Developer_links_scrapper_and_PDF_creator.py#L1264)): if URL `X` was discovered as a sublink inside a completed guide `Y`, the script skips scraping `X` separately because its content is already inside `Y`'s mega PDF.
4. Loop the remaining URLs sequentially. Between each guide, the sublink-coverage check is re-evaluated so a URL that wasn't covered at startup may become covered after another guide finishes.

### 2. Per-guide setup ([run()](Developer_links_scrapper_and_PDF_creator.py#L1158))

1. Create output dirs: `output/Mega_PDFs/`, `output/pdfs_pages/<slug>/`.
2. **Prune stale rows** from `PDFs_Records.csv` for this Main URL ([prune_main_url_from_csv](Developer_links_scrapper_and_PDF_creator.py#L673)) — prevents duplicate rows when a previously-failed guide is re-scraped.
3. Initialize `ScraperState` and seed the queue with the root URL (depth=0, parent_url="").
4. Launch headless Chromium with the `--disable-blink-features=AutomationControlled` flag (reduces bot-detection signals).
5. Spawn `NUM_WORKERS` `worker()` tasks, then `await state.queue.join()` to wait for the queue to drain.

### 3. Per-page work in a worker ([worker()](Developer_links_scrapper_and_PDF_creator.py#L913))

For every `(url, parent_url, depth)` pulled from the queue:

1. **Wait** for any active cooldown to clear (`state.cooldown_event.wait()`).
2. **Load the page** ([load_page](Developer_links_scrapper_and_PDF_creator.py#L799)) — `page.goto()` with `domcontentloaded`, then [smart_wait](Developer_links_scrapper_and_PDF_creator.py#L785) polls until guide-prefix links become visible or it times out.
3. **Expand the sidebar** ([expand_sidebar](Developer_links_scrapper_and_PDF_creator.py#L809)) — clicks every element with `aria-expanded="false"`, recursing into open shadow roots. Repeat-safe.
4. **Extract title + description** ([get_content](Developer_links_scrapper_and_PDF_creator.py#L827)) via `JS_GET_CONTENT`. Looks for `<h1>` anywhere in the document (including shadow DOM), then finds the first non-noise description in three priority orders: `div.shortdesc` → first qualifying `<div>` after the h1 → first qualifying `<p>` after the h1. "Noise" phrases (cookie banners, marketing copy) are filtered out via `NOISE_PHRASES`.
5. **Error-page detection** ([is_error_page](Developer_links_scrapper_and_PDF_creator.py#L615)) — if the title/description matches patterns like `beep boop`, `that did not compute`, `oops` (whole-word), or contains `reference id:`, treat as a rate-limit signal:
   - Trigger a global 180-second cooldown ([trigger_cooldown](Developer_links_scrapper_and_PDF_creator.py#L771)) that pauses **all** workers. Only the first caller actually sleeps; other workers see `cooldown_event` cleared and block at step 1.
   - Retry the page once. If it still fails, write the URL to `failed_urls.txt` and move on.
6. **Discover sidebar links** ([get_links](Developer_links_scrapper_and_PDF_creator.py#L819)) via `JS_GET_LINKS`. Critical filtering:
   - Only `<a>` elements inside a sidebar/navigation container (detected by tag/role/aria/class). Inline content links inside `<main>` are **excluded** — those are cross-references the RAG pipeline can resolve later.
   - Only same-guide URLs (start with the guide prefix — first three path segments).
   - URL fragments (`#...`) are stripped.
   - Walks every shadow root, so LWC-hosted nav links are reached.
7. **Enqueue new links** ([maybe_enqueue](Developer_links_scrapper_and_PDF_creator.py#L761)) — atomic check-and-add via `seen_lock` ensures no URL is queued twice.
8. **Save per-page PDF** ([save_pdf](Developer_links_scrapper_and_PDF_creator.py#L843)) — see the PDF cleanup pipeline below.
9. **Record the result** in `state.results` (under `results_lock`). Each entry carries enough info to reconstruct the tree later: `order`, `main_url`, `sublink_url`, `sublink_title`, `description`, `depth`, `parent_url`, `pdf_filename`.
10. **Periodic checkpoint** — every `CSV_SAVE_EVERY` (default 20) pages, write a snapshot to `checkpoint.csv` inside `pdfs_pages/<slug>/`. Survives crashes.

### 4. PDF cleanup pipeline ([save_pdf](Developer_links_scrapper_and_PDF_creator.py#L843))

A multi-stage DOM transformation runs **before** the page is printed:

| Stage | Function | Purpose |
|---|---|---|
| 1 | `page.emulate_media("screen")` | Print in screen mode (preserves styles that print mode would strip). |
| 2 | `CLEANUP_JS` | Locate `<main>` (Playwright's locator pierces open shadow roots; `querySelector` does not). Isolate it: walk up to `<body>` and remove every sibling at every ancestor level, then strip nav/aside children inside `<main>`. Force width/padding so the article fills the page. |
| 2b | `HIDE_CHROME_CSS` fallback | If `<main>` isn't found, hide every top-level body child with CSS. |
| 3 | `EXTRA_CLEANUP_JS` | Remove Salesforce-specific chrome that survives stage 2 because it lives **inside** `<main>`: footer blocks, feedback widgets (`Did this article solve your issue?`), See-Also / Related-Links sections. Two strategies: (a) class/id pattern match → remove element + small trailing list/paragraph siblings; (b) heading-text match (e.g. "See Also") → remove the heading's wrapper or fall back to removing every following sibling until the next same-level heading. Walks every shadow root. |
| 4 | `REMOVE_STICKY_JS` | Walk the full shadow tree and remove every element with `position: fixed` or `position: sticky` (floating navs, banners, cookie bars). |
| 5 | `REBUILD_CODE_BLOCKS_JS` | Replace `<dx-code-block>` and generic `<pre>` elements with clean `<pre>` clones. For `dx-code-block`, the source is read from the `code-block` HTML attribute (perfectly clean — no line-number spans, no toolbar). For each cleaned block, walk up three levels removing adjacent toolbar/header/button siblings. |
| 6 | Image preload | Strip `loading="lazy"`, force `loading="eager"`, set `image-rendering: high-quality`, then await every `<img>` to finish loading (5 s hard cap per image). |
| 7 | `page.wait_for_timeout(PDF_SETTLE_MS)` | 800 ms render-settle. |
| 8 | `page.pdf(...)` | Print as A4, 1.5 cm margins, `print_background=True`. Browser context uses `device_scale_factor=2` so images render at 2× DPI. |

### 5. After the queue drains ([run()](Developer_links_scrapper_and_PDF_creator.py#L1158) tail)

1. **DFS-sort** the results ([dfs_sort](Developer_links_scrapper_and_PDF_creator.py#L1020)): root → children → grandchildren. Within siblings, completion order is preserved.
2. **Merge** ([merge_pdfs](Developer_links_scrapper_and_PDF_creator.py#L1103)):
   - Two-layer dedup: by normalized sublink URL **and** by PDF basename (strips the `0001_` prefix). Catches the same article surfacing twice in the sidebar under different orderings.
   - For each unique row, concatenate its per-page PDF into the mega-PDF and emit a hierarchical PDF bookmark. A `bookmark_stack` tracks the current parent-by-depth so bookmarks form a true tree.
3. **Append** all rows for this guide to `output/PDFs_Records.csv` ([append_to_shared_csv](Developer_links_scrapper_and_PDF_creator.py#L1071)) — header is written only when the file is first created.

---

## Concurrency model

`ScraperState` holds all shared mutable state. Every field that's read-modify-written has a dedicated `asyncio.Lock`:

| Field | Lock | Purpose |
|---|---|---|
| `seen` (set of URLs) | `seen_lock` | Dedup at enqueue time. |
| `results` (list) | `results_lock` | Final row storage. |
| `order_counter` (int) | `order_lock` | Monotonic per-page order number (used for filename prefix and DFS sibling order). |
| `cooldown_event` (Event) | `cooldown_lock` | Cooperative global pause for rate-limit handling. |
| `processed_since_save` (int) | `save_lock` | Triggers periodic CSV checkpoint. |

The queue itself (`asyncio.Queue`) is internally locked. Workers call `task_done()` in their `finally` block so `queue.join()` is reliable even on exception paths.

---

## Configuration knobs

All at the top of the file ([lines 39-53](Developer_links_scrapper_and_PDF_creator.py#L39-L53)):

| Constant | Default | Effect |
|---|---|---|
| `INPUT_CSV` | `Parent_links.csv` | Default CSV path when no CLI arg is passed. |
| `PARENT_COL` | `Parent URL` | Case-insensitive column-name match. |
| `NUM_WORKERS` | `4` | Number of concurrent scraping workers. Drop to 3 if you see frequent rate-limits. |
| `OUTPUT_DIR` | `output` | Root of all artifacts. |
| `INITIAL_WAIT_MS` | `3000` | Quiet period after `goto` before probing for links. |
| `SMART_WAIT_MAX_MS` | `15000` | Maximum total wait for sidebar links to appear. |
| `EXPAND_WAIT_MS` | `2000` | Pause after clicking sidebar-expand toggles so animations settle. |
| `PDF_SETTLE_MS` | `800` | Pause after DOM cleanup before printing. |
| `PAGE_TIMEOUT_MS` | `60_000` | Per-page Playwright timeout. |
| `COOLDOWN_SECS` | `180` | Global pause when an error page is detected. |
| `CSV_SAVE_EVERY` | `20` | Pages between `checkpoint.csv` writes. |

---

## Resume / re-run behavior

- **Interrupting with Ctrl+C** — the `KeyboardInterrupt` handler in `run()` falls through, workers are cancelled, the partial results are written, and the mega-PDF is built from whatever has been printed so far. Re-running the script finishes the unfinished guide because `is_guide_done()` returns False (no mega PDF yet).
- **Crashed mid-guide** — same recovery path. `prune_main_url_from_csv` removes stale CSV rows from the previous attempt before the new run appends fresh ones.
- **Already-done guides** — completely skipped at startup based on the two-signal check (mega PDF on disk + Main URL in `PDFs_Records.csv`).
- **Per-page PDFs** in `pdfs_pages/<slug>/` are not currently consulted for resume — a re-run re-scrapes the pages and overwrites them. This is intentional because page content can drift between runs.

---

## When to use this script vs the Help script

Use **this script** when:
- The target is a Salesforce developer / architect documentation guide (`developer.salesforce.com/docs/...`, `architect.salesforce.com/...`).
- The page has a sidebar table-of-contents you want to crawl in full.
- You want a single bookmarked PDF per guide.

Use [Help_documentation_pdf_creator.py](Help_documentation_pdf_creator.py) when:
- Each URL is a standalone Help article (`help.salesforce.com/s/articleView?id=...`).
- There is no sidebar to crawl — every link is independent.
- You want one PDF per article (no merging).

See [Help_documentation_pdf_creator_guide.md](Help_documentation_pdf_creator_guide.md) for that flow.
