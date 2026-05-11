# SME RAG Ingestion Scripts

Scrape Salesforce documentation into clean PDFs, then push them (and any URLs) to the Vulcan API so they're searchable in the SME RAG knowledge base.

## Structure

```
sme-rag-ingestion-scripts/
├── Scrappers/                                            ← Stage 1: docs → PDFs
│   ├── Developer_links_scrapper_and_PDF_creator.py       crawls developer.salesforce.com guides
│   ├── Help_documentation_pdf_creator.py                 prints help.salesforce.com articles
│   └── *_guide.md                                        deep technical notes for each script
└── Ingestion_Scripts/                                    ← Stage 2: upload to Vulcan API
    ├── .env.example
    ├── upload_files.py                                   posts local files
    └── upload_urls.py                                    posts URLs
```

The two stages are independent — run whichever you need.

## Setup

```bash
cd sme-rag-ingestion-scripts
python3 -m venv .venv && source .venv/bin/activate

# Stage 1 (scrapers):
pip install playwright pypdf
playwright install chromium

# Stage 2 (ingestion):
pip install requests python-dotenv
cp Ingestion_Scripts/.env.example Ingestion_Scripts/.env   # then add your VULCAN_API_KEY
```

## Running the scrapers

Each scraper reads a CSV of URLs and produces PDFs under `Scrappers/output/` or `Scrappers/output_articles/`. Both are resumable — just re-run.

**Developer guides** (URLs with a sidebar TOC, e.g. `developer.salesforce.com/docs/...`):

```bash
cd Scrappers
python Developer_links_scrapper_and_PDF_creator.py [path/to/links.csv]
```

Set `INPUT_CSV` in the script to your CSV path, or pass it as an argument. CSV needs a column named `Parent URL`. Output is one merged mega-PDF per parent URL.

**Help articles** (standalone pages, e.g. `help.salesforce.com/s/articleView?id=...`):

```bash
cd Scrappers
python Help_documentation_pdf_creator.py [path/to/links.csv]
```

Set `INPUT_CSV` in the script to your CSV path, or pass it as an argument. CSV needs a column named `Link`. Output is one PDF per article.

For internals, config knobs, and the PDF-cleanup pipeline, see the `*_guide.md` next to each script.

## Running the ingestion scripts

Both scripts need `VULCAN_API_KEY` in `.env`. They batch 5 uploads per minute (the API limit), persist progress to JSON, and skip already-uploaded rows on re-run.

**Upload local files:**

```bash
cd Ingestion_Scripts
python upload_files.py
```

Before running, open `upload_files.py` and set:
- `CSV_PATH` — your CSV with columns `File Name`, `SME ID`, `Document Name`, `Document Description`, `Tags`.
- `FILES_DIR` — the folder containing the files referenced by `File Name`.

**Upload URLs:**

```bash
cd Ingestion_Scripts
python upload_urls.py
```

Before running, set `CSV_PATH` in `upload_urls.py`. Your CSV needs columns `URL`, `SME ID`, optional `Link Name`, `Description`, `Tags`.

Both scripts write a `*_progress.json` and `*_log.txt` next to themselves. To force a re-upload, delete the relevant entry (or the whole progress file).
