"""
Salesforce Help Article scraper (help.salesforce.com/s/articleView?...).

Reads URLs from a CSV (column "Link") and produces ONE clean PDF per article.
Unlike unified_scraper_v1.py — which crawls developer.salesforce.com guides
via sidebar navigation — this script:
  • Treats every URL as a standalone target (NO sidebar/sublink crawling).
  • Pierces help.salesforce.com's nested LWC shadow DOM
    (<c-hc-article-viewer> → <c-hc-documentation-article> → article body).
  • Strips the LWC chrome around the article — top bar, TOC sidebar, feedback
    widget, right-side column, overlay layer, global C360 nav — while
    preserving the entire article body (h1, paragraphs, tables, code blocks,
    images, lists, breadcrumb, See-Also references).
  • Names PDFs after the article ID from the `?id=` query param.

Usage:
    python article_scraper_v1.py                       # uses INPUT_CSV below
    python article_scraper_v1.py path/to/file.csv      # override at runtime

Dependencies:
    pip install playwright
    playwright install chromium
"""

from __future__ import annotations

import asyncio
import csv
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from playwright.async_api import async_playwright, Browser, Page


# ── Config ───────────────────────────────────────────────────────────────────
INPUT_CSV         = "your_input_links.csv"
LINK_COL          = "Link"       # column name (case-insensitive match)
NUM_WORKERS       = 3
OUTPUT_DIR        = "output_articles"
PDFS_SUBDIR       = "PDFs"
RECORDS_CSV       = "Articles_Records.csv"
PAGE_TIMEOUT_MS   = 90_000
H1_WAIT_MS        = 30_000           # wait this long for h1 to appear in shadow
SETTLE_MS         = 1500             # extra render-settle wait after h1 attach
PDF_SETTLE_MS     = 800              # wait after DOM cleanup before printing
COOLDOWN_SECS     = 180              # global pause when error page detected
# ─────────────────────────────────────────────────────────────────────────────


# Title fragments that signal an error/rate-limit page (whole-word matched).
ERROR_TITLE_FRAGMENTS = [
    r'beep boop',
    r'that did not compute',
    r'page not found',
    r"we couldn't find that page",
    r'\boops\b',
]


# ── JS pipeline ──────────────────────────────────────────────────────────────

# (1) Strip the LWC chrome from inside <c-hc-article-viewer> by walking every
#     shadow root. Also kills the global C360 nav and any Aura overlay/error
#     boxes left in the light DOM.
SHADOW_CLEANUP_JS = """
() => {
    // Selectors to remove anywhere in the (shadow-piercing) tree
    const KILL_SELECTORS = [
        'c-hc-article-top-bar',
        'c-hc-table-of-content',
        'c-hc-article-feedback',
        '.table-of-content',
        '.right-side',
        '.overlay',
    ];

    function deepRemove(root, selectors, depth) {
        if (!root || depth > 15) return;
        for (const sel of selectors) {
            try {
                root.querySelectorAll(sel).forEach(el => {
                    if (el.isConnected) el.remove();
                });
            } catch(_) {}
        }
        const els = root.querySelectorAll ? root.querySelectorAll('*') : [];
        els.forEach(el => {
            if (el.shadowRoot) deepRemove(el.shadowRoot, selectors, depth + 1);
        });
    }

    deepRemove(document, KILL_SELECTORS, 0);

    // Heading text (case-insensitive) whose entire section should be removed.
    const KILL_HEADING_TEXTS = [
        'see also',
        'related links',
        'related topics',
        'related information',
        'was this helpful',
        'was this article helpful',
        'share your feedback',
        'did this article solve',
        'did this content help',
    ];

    function removeSeeAlsoSections(root, depth) {
        if (!root || depth > 15) return;
        try {
            Array.from(root.querySelectorAll('h1,h2,h3,h4,h5,h6,p,strong,b,div')).forEach(h => {
                if (!h.isConnected) return;
                const text = (h.innerText || '').toLowerCase().trim();
                if (!KILL_HEADING_TEXTS.some(t => text === t || text.startsWith(t + ' '))) return;

                // Prefer removing a small wrapping container over the heading alone
                const parent = h.parentElement;
                if (parent && !['BODY','MAIN','HTML'].includes(parent.tagName)
                        && (parent.innerText || '').length < 2000) {
                    parent.remove();
                    return;
                }
                // Fall back: remove heading + every following sibling
                const toRemove = [h];
                let sib = h.nextElementSibling;
                while (sib) { toRemove.push(sib); sib = sib.nextElementSibling; }
                toRemove.forEach(el => { try { el.remove(); } catch(_) {} });
            });
        } catch(_) {}
        const els = root.querySelectorAll ? root.querySelectorAll('*') : [];
        els.forEach(el => {
            if (el.shadowRoot) removeSeeAlsoSections(el.shadowRoot, depth + 1);
        });
    }

    removeSeeAlsoSections(document, 0);

    // Strip top-level light-DOM page chrome (header, loaders, error masks)
    document.querySelectorAll(
        '#c360-wrapper, hgf-c360nav, hgf-c360contextnav, ' +
        '#auraLoadingBox, #auraErrorMask'
    ).forEach(e => { try { e.remove(); } catch(_) {} });

    return true;
}
"""

# (2) Light-DOM ancestor isolation around <c-hc-article-viewer> — same
#     pattern as unified_scraper_v1.py's CLEANUP_JS but anchored on the
#     Help-page LWC root instead of <main>. Falls back to <main> if the
#     viewer isn't present (defensive: type=1 articles or other layouts).
ISOLATE_VIEWER_JS = """
() => {
    let anchor = document.querySelector('c-hc-article-viewer');
    if (!anchor) {
        // Fallback: any <main> that has real content (not the modal stub)
        const candidates = Array.from(document.querySelectorAll('main, [role=main]'));
        anchor = candidates.find(m => (m.innerText || '').length > 200) || null;
    }
    if (!anchor) return false;

    const ancestorPath = new Set();
    let cur = anchor;
    while (cur && cur !== document.body) {
        ancestorPath.add(cur);
        cur = cur.parentElement;
    }

    ancestorPath.forEach(ancestor => {
        const parent = ancestor.parentElement;
        if (!parent) return;
        Array.from(parent.children).forEach(child => {
            if (child !== ancestor) child.remove();
        });
        parent.style.setProperty('display',   'block',   'important');
        parent.style.setProperty('position',  'static',  'important');
        parent.style.setProperty('width',     '100%',    'important');
        parent.style.setProperty('max-width', '100%',    'important');
        parent.style.setProperty('overflow',  'visible', 'important');
        parent.style.setProperty('padding',   '0',       'important');
        parent.style.setProperty('margin',    '0',       'important');
    });

    anchor.style.setProperty('width',     '100%',           'important');
    anchor.style.setProperty('max-width', '100%',           'important');
    anchor.style.setProperty('margin',    '0',              'important');
    anchor.style.setProperty('padding',   '20px 32px 32px', 'important');
    anchor.style.setProperty('display',   'block',          'important');
    anchor.style.setProperty('float',     'none',           'important');
    anchor.style.setProperty('flex',      'none',           'important');

    document.body.style.setProperty('margin',      '0', 'important');
    document.body.style.setProperty('padding',     '0', 'important');
    document.body.style.setProperty('padding-top', '0', 'important');

    return true;
}
"""

# (2.5) Scroll through the whole page to trigger any intersection-observer /
#       lazy-loaded content, then return to the top.  Must run BEFORE cleanup
#       so content is rendered into the DOM before we print.
SCROLL_TO_EXPAND_JS = """
async () => {
    const delay = ms => new Promise(r => setTimeout(r, ms));
    const fullH = () => Math.max(
        document.body.scrollHeight,
        document.documentElement.scrollHeight
    );
    const step = window.innerHeight || 900;
    let pos = 0;
    while (pos <= fullH()) {
        window.scrollTo(0, pos);
        await delay(150);
        pos += step;
    }
    window.scrollTo(0, 0);
    await delay(400);
}
"""

# (2.6) After the viewer is isolated, clear every height / overflow constraint
#       on block-level elements throughout the shadow tree.
#       The Salesforce article layout uses a scroll container like:
#           div.content.with-toc { height: calc(100vh - 60px); overflow-y: auto }
#       which clips the article body to one viewport in the PDF output.
#       We reset height/max-height to 'auto' and overflow to 'visible' on any
#       element that combines a non-auto height with hidden/auto/scroll overflow,
#       skipping tiny inline/media elements where clipping is intentional.
EXPAND_CONTENT_JS = """
() => {
    // Tags where we should NOT touch overflow/height (intentional clipping).
    const SKIP_TAGS = new Set([
        'button','input','select','textarea','img','svg','video','canvas',
        'audio','iframe','embed','object','picture','source','track',
        'span','a','code','em','strong','b','i','s','u','br','hr',
        'label','abbr','cite','kbd','mark','small','sub','sup','time',
    ]);

    function expand(root, depth) {
        if (!root || depth > 15) return;
        const els = root.querySelectorAll ? Array.from(root.querySelectorAll('*')) : [];
        for (const el of els) {
            if (!el.isConnected) continue;
            const tag = (el.tagName || '').toLowerCase();
            if (SKIP_TAGS.has(tag)) continue;

            const cs = window.getComputedStyle(el);
            const overflow  = cs.overflow;
            const overflowY = cs.overflowY;
            const height    = cs.height;
            const maxHeight = cs.maxHeight;

            // Target: element has a concrete height AND clips/scrolls overflow
            const clipsOverflow = overflow === 'hidden' || overflowY === 'hidden'
                               || overflow === 'auto'   || overflowY === 'auto'
                               || overflow === 'scroll' || overflowY === 'scroll';
            const hasConcreteH  = height    && height    !== 'auto' && height    !== '0px';
            const hasConcreteMax= maxHeight  && maxHeight !== 'none' && maxHeight !== '0px';

            if (clipsOverflow && (hasConcreteH || hasConcreteMax)) {
                el.style.setProperty('height',     'auto',    'important');
                el.style.setProperty('max-height', 'none',    'important');
                el.style.setProperty('overflow',   'visible', 'important');
                el.style.setProperty('overflow-y', 'visible', 'important');
                el.style.setProperty('overflow-x', 'visible', 'important');
            }

            if (el.shadowRoot) expand(el.shadowRoot, depth + 1);
        }
    }
    expand(document.documentElement, 0);
}
"""

# (3) Remove every fixed/sticky element across the full shadow-DOM tree —
#     same as unified_scraper_v1.py.
# (3.5) Make wide tables fit within the A4 page width.
#   - Counts columns per table; applies font-size 9px for > 6 cols, 11px for > 4.
#   - Forces table-layout:fixed + width:100% so columns share space evenly.
#   - Allows cell text to wrap (word-break:break-word) instead of overflowing.
#   - Clears overflow-x:scroll/auto on any wrapper divs that would otherwise
#     create horizontal scroll containers invisible in the PDF output.
#   Walks shadow roots so it reaches LWC-hosted tables.
FIX_TABLES_JS = """
() => {
    function fixTablesIn(root, depth) {
        if (!root || depth > 15) return;

        // Un-clip any horizontal scroll wrappers around tables
        root.querySelectorAll('div, section, figure').forEach(el => {
            const cs = window.getComputedStyle(el);
            if (cs.overflowX === 'auto' || cs.overflowX === 'scroll') {
                el.style.setProperty('overflow-x', 'visible', 'important');
            }
        });

        root.querySelectorAll('table').forEach(table => {
            if (!table.isConnected) return;

            // Count columns from first row
            const firstRow = table.querySelector('thead tr, tr');
            const colCount = firstRow ? firstRow.querySelectorAll('th, td').length : 0;

            // Base table reset: fill page width, let layout engine divide cols equally
            table.style.setProperty('width',           '100%',     'important');
            table.style.setProperty('table-layout',    'fixed',    'important');
            table.style.setProperty('border-collapse', 'collapse', 'important');
            table.style.setProperty('overflow',        'visible',  'important');

            // Strip explicit widths from <col> elements (they block table-layout:fixed)
            table.querySelectorAll('col').forEach(col => {
                col.style.removeProperty('width');
                col.removeAttribute('width');
            });

            // Choose font-size based on column density
            let fontSize = null;
            let cellPad  = null;
            if (colCount > 6) {
                fontSize = '8.5px';
                cellPad  = '3px 5px';
            } else if (colCount > 4) {
                fontSize = '11px';
                cellPad  = '4px 8px';
            }

            table.querySelectorAll('th, td').forEach(cell => {
                cell.style.setProperty('word-break',    'break-word', 'important');
                cell.style.setProperty('overflow-wrap', 'break-word', 'important');
                cell.style.setProperty('white-space',   'normal',     'important');
                cell.style.setProperty('overflow',      'visible',    'important');
                if (fontSize) cell.style.setProperty('font-size', fontSize, 'important');
                if (cellPad)  cell.style.setProperty('padding',   cellPad,  'important');
            });

            if (fontSize) table.style.setProperty('font-size', fontSize, 'important');
        });

        root.querySelectorAll('*').forEach(el => {
            if (el.shadowRoot) fixTablesIn(el.shadowRoot, depth + 1);
        });
    }
    fixTablesIn(document, 0);
}
"""

REMOVE_STICKY_JS = """
() => {
    function walk(root, depth) {
        if (depth > 15) return;
        const all = Array.from(root.querySelectorAll('*'));
        for (const el of all) {
            if (!el.isConnected) continue;
            const pos = window.getComputedStyle(el).position;
            if (pos === 'fixed' || pos === 'sticky') {
                el.remove();
                continue;
            }
            if (el.shadowRoot) walk(el.shadowRoot, depth + 1);
        }
    }
    walk(document.documentElement, 0);
}
"""

# (4) Clean rebuild of code blocks (handles dx-code-block + plain <pre>).
#     Lifted from unified_scraper_v1.py's REBUILD_CODE_BLOCKS_JS.
REBUILD_CODE_BLOCKS_JS = """
() => {
    const PROTECTED = new Set(['BODY', 'MAIN', 'ARTICLE', 'SECTION', 'HTML']);

    function decodeEntities(str) {
        const el = document.createElement('textarea');
        el.innerHTML = str;
        return el.value;
    }

    function buildCleanPre(text) {
        const pre = document.createElement('pre');
        const styles = {
            'font-family':   '"Courier New", Courier, monospace',
            'font-size':     '12.5px',
            'line-height':   '1.6',
            'white-space':   'pre-wrap',
            'word-break':    'break-word',
            'overflow-wrap': 'break-word',
            'overflow':      'visible',
            'background':    '#f5f5f5',
            'color':         '#1a1a1a',
            'padding':       '16px 20px',
            'border-radius': '4px',
            'border':        '1px solid #ddd',
            'max-width':     '100%',
            'box-sizing':    'border-box',
            'margin':        '12px 0',
            'display':       'block',
        };
        for (const [k, v] of Object.entries(styles)) {
            pre.style.setProperty(k, v, 'important');
        }
        pre.textContent = text;
        return pre;
    }

    function isToolbarEl(el) {
        const tag = el.tagName.toLowerCase();
        const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
        const aria = (el.getAttribute && (el.getAttribute('aria-label') || '')).toLowerCase();
        return (
            cls.includes('toolbar') || cls.includes('header') ||
            cls.includes('actions') || tag === 'button' || tag === 'svg' ||
            aria.includes('copy')   || aria.includes('clipboard')
        );
    }

    function removeAdjacentToolbars(el) {
        let cur = el;
        for (let i = 0; i < 3; i++) {
            const parent = cur.parentElement;
            if (!parent || PROTECTED.has(parent.tagName)) break;
            Array.from(parent.children).forEach(sib => {
                if (sib === cur || !sib.isConnected) return;
                if (isToolbarEl(sib)) sib.remove();
            });
            cur = parent;
        }
    }

    document.querySelectorAll('dx-code-block').forEach(dxBlock => {
        if (!dxBlock.isConnected) return;
        const raw = dxBlock.getAttribute('code-block');
        if (!raw) return;
        const text = decodeEntities(raw).trim();
        if (!text) return;
        const cleanPre = buildCleanPre(text);
        const parent = dxBlock.parentElement;
        const parentCls = parent
            ? (typeof parent.className === 'string' ? parent.className : '').toLowerCase()
            : '';
        if (parent && !PROTECTED.has(parent.tagName) && parentCls.includes('code')) {
            parent.replaceWith(cleanPre);
        } else {
            dxBlock.replaceWith(cleanPre);
        }
    });

    function processRoot(root, depth) {
        if (!root || depth > 15) return;
        Array.from(root.querySelectorAll('pre')).forEach(pre => {
            if (!pre.isConnected) return;
            const text = (pre.innerText || pre.textContent || '').trim();
            if (!text) return;
            const cleanPre = buildCleanPre(text);
            pre.replaceWith(cleanPre);
            removeAdjacentToolbars(cleanPre);
        });
        Array.from(root.querySelectorAll('*')).forEach(el => {
            if (el.shadowRoot) processRoot(el.shadowRoot, depth + 1);
        });
    }
    processRoot(document, 0);
}
"""

# (5) Force every lazy-loaded image to fetch at full resolution before printing.
FORCE_IMAGES_JS = """
async () => {
    document.querySelectorAll('img[loading="lazy"]').forEach(img => {
        img.removeAttribute('loading');
        img.setAttribute('loading', 'eager');
    });
    document.querySelectorAll('img').forEach(img => {
        img.style.setProperty('image-rendering', 'high-quality', 'important');
        img.style.setProperty('max-width', '100%', 'important');
    });
    await Promise.all(Array.from(document.images).map(img => {
        if (img.complete && img.naturalWidth > 0) return Promise.resolve();
        return new Promise(resolve => {
            img.onload = resolve;
            img.onerror = resolve;
            setTimeout(resolve, 5000);
        });
    }));
}
"""

# (5.5) Force a consistent white background on the document and every
#       ancestor element of the article viewer.  The Experience Cloud shell
#       (div.cHCPortalTheme, div.ht-body, etc.) carries a light-gray surface
#       colour that shows through as a tinted background in the PDF.
FORCE_WHITE_BG_JS = """
() => {
    // White out html + body unconditionally
    ['html', 'body'].forEach(sel => {
        const el = document.querySelector(sel);
        if (el) {
            el.style.setProperty('background',       'white', 'important');
            el.style.setProperty('background-color', 'white', 'important');
        }
    });

    // Walk every light-DOM ancestor of the article viewer and clear its bg
    const viewer = document.querySelector('c-hc-article-viewer');
    if (viewer) {
        let cur = viewer;
        while (cur && cur !== document.documentElement) {
            cur.style.setProperty('background',       'white', 'important');
            cur.style.setProperty('background-color', 'white', 'important');
            cur = cur.parentElement;
        }
    }

    // Also clear backgrounds on every remaining light-DOM element so no
    // stray grey panels bleed through
    document.querySelectorAll('*').forEach(el => {
        const cs = window.getComputedStyle(el);
        const bg = cs.backgroundColor;
        // Keep white / transparent; zero out everything else
        if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent'
                && bg !== 'rgb(255, 255, 255)') {
            el.style.setProperty('background-color', 'white', 'important');
        }
    });
}
"""

# (6) Extract title (h1) and short description (first <p> after h1) from
#     anywhere in the document — including inside nested shadow roots.
GET_CONTENT_JS = """
() => {
    function deepFind(root, sel, depth) {
        if (!root || depth > 15) return null;
        try { const f = root.querySelector(sel); if (f) return f; } catch(_) {}
        const els = root.querySelectorAll ? root.querySelectorAll('*') : [];
        for (const el of els) {
            if (el.shadowRoot) {
                const r = deepFind(el.shadowRoot, sel, depth + 1);
                if (r) return r;
            }
        }
        return null;
    }

    const h1 = deepFind(document, 'h1', 0);
    if (!h1) return { title: '', desc: '' };
    const title = (h1.innerText || '').trim();

    let desc = '';
    const root = h1.getRootNode();
    const paras = (root.querySelectorAll ? root.querySelectorAll('p') : []) || [];
    for (const p of paras) {
        if (!(h1.compareDocumentPosition(p) & 4)) continue;   // p must come AFTER h1
        const txt = (p.innerText || '').trim();
        if (txt.length >= 40) {
            desc = txt.substring(0, 800);
            break;
        }
    }
    return { title, desc };
}
"""


# ── Helpers ──────────────────────────────────────────────────────────────────

def sanitize_filename(s: str, max_len: int = 120) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "", s)
    name = re.sub(r"\s+", "_", name.strip())
    name = re.sub(r"_+", "_", name).strip("_")
    return (name[:max_len] if len(name) > max_len else name) or "untitled"


def slug_from_url(url: str) -> str:
    """Slug from `?id=` query param (e.g., 'mktg.mc_pers_etl_..._data_feed').

    Falls back to last path segment if `id` is absent.
    """
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if qs.get('id'):
        article_id = qs['id'][0].strip()
        article_id = re.sub(r'\.html?$', '', article_id, flags=re.I)
        return sanitize_filename(article_id, 120)
    parts = [p for p in parsed.path.strip('/').split('/') if p]
    return sanitize_filename(parts[-1] if parts else "article", 120)


def is_error_page(title: str) -> bool:
    t = (title or '').lower()
    return any(re.search(f, t) for f in ERROR_TITLE_FRAGMENTS)


def read_links(csv_path: str) -> list[str]:
    """Read the LINK_COL column (case-insensitive) — preserves CSV order, dedups."""
    if not os.path.exists(csv_path):
        print(f"ERROR: Input CSV not found: {csv_path}")
        sys.exit(1)

    out: list[str] = []
    seen: set[str] = set()

    with open(csv_path, newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            print(f"ERROR: CSV '{csv_path}' is empty.")
            sys.exit(1)

        col_match = next(
            (h for h in reader.fieldnames if h.strip().lower() == LINK_COL.lower()),
            None,
        )
        if col_match is None:
            print(f"ERROR: Column '{LINK_COL}' not found in '{csv_path}'.")
            print(f"       Available columns: {', '.join(reader.fieldnames)}")
            sys.exit(1)

        for row in reader:
            url = (row.get(col_match) or "").strip()
            if not url:
                continue
            url = url.split('#')[0].strip()  # drop fragment
            if url in seen:
                continue
            seen.add(url)
            out.append(url)

    return out


# ── Shared state ─────────────────────────────────────────────────────────────

class State:
    """Shared queue + cooldown gate across worker tasks."""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.results: list[dict] = []
        self.results_lock = asyncio.Lock()
        self.cooldown_event = asyncio.Event()
        self.cooldown_event.set()                   # set = run; cleared = pause
        self.cooldown_lock = asyncio.Lock()
        self.failed: list[tuple[str, str]] = []     # (url, reason)
        self.failed_lock = asyncio.Lock()

    async def trigger_cooldown(self, log_prefix: str):
        async with self.cooldown_lock:
            if not self.cooldown_event.is_set():
                return
            self.cooldown_event.clear()
        print(f"{log_prefix} rate-limit detected — pausing all workers {COOLDOWN_SECS}s…")
        await asyncio.sleep(COOLDOWN_SECS)
        self.cooldown_event.set()
        print(f"{log_prefix} cooldown done — resuming")


# ── Page operations ──────────────────────────────────────────────────────────

async def load_and_extract(page: Page, url: str, log_prefix: str) -> tuple[str, str, bool]:
    """Navigate to URL, wait for h1 to appear, return (title, desc, ok)."""
    try:
        await page.goto(url, wait_until='networkidle', timeout=PAGE_TIMEOUT_MS)
    except Exception as e:
        print(f"{log_prefix}   nav error: {e}")
        return '', '', False

    try:
        await page.locator('h1').first.wait_for(state='attached', timeout=H1_WAIT_MS)
    except Exception:
        print(f"{log_prefix}   no h1 within {H1_WAIT_MS}ms")

    await page.wait_for_timeout(SETTLE_MS)

    try:
        info = await page.evaluate(GET_CONTENT_JS)
    except Exception as e:
        print(f"{log_prefix}   content extract error: {e}")
        return '', '', False

    title = (info.get('title') or '').strip()
    desc  = (info.get('desc')  or '').strip()
    return title, desc, True


async def save_pdf(page: Page, pdf_path: str, log_prefix: str) -> bool:
    """Run the cleanup pipeline + print the PDF."""
    try:
        await page.emulate_media(media='screen')

        # Step 1: scroll full page to trigger any lazy/intersection-observer content
        await page.evaluate(SCROLL_TO_EXPAND_JS)

        # Step 2: remove LWC chrome (top-bar, TOC sidebar, feedback, global nav)
        await page.evaluate(SHADOW_CLEANUP_JS)

        # Step 3: isolate the article viewer in the light DOM
        ok = await page.evaluate(ISOLATE_VIEWER_JS)
        if not ok:
            print(f"{log_prefix}   WARN: <c-hc-article-viewer> not found (no fallback hit)")

        # Step 4: clear height/overflow constraints so full article content renders
        await page.evaluate(EXPAND_CONTENT_JS)

        # Step 4.5: fix wide tables — equal column widths, word-wrap, smaller font
        await page.evaluate(FIX_TABLES_JS)

        # Step 5: remove sticky/fixed chrome that survived earlier steps
        await page.evaluate(REMOVE_STICKY_JS)

        # Step 6: rebuild code blocks, force images
        await page.evaluate(REBUILD_CODE_BLOCKS_JS)
        await page.evaluate(FORCE_IMAGES_JS)

        # Step 7: force consistent white background everywhere
        await page.evaluate(FORCE_WHITE_BG_JS)
        await page.wait_for_timeout(PDF_SETTLE_MS)

        await page.pdf(
            path=pdf_path,
            format='A4',
            print_background=True,
            margin={'top': '1.5cm', 'bottom': '1.5cm', 'left': '1.5cm', 'right': '1.5cm'},
        )
        return True
    except Exception as e:
        print(f"{log_prefix}   pdf error: {e}")
        return False


# ── Worker ───────────────────────────────────────────────────────────────────

async def worker(worker_id: int, browser: Browser, state: State, pdf_dir: str):
    log_prefix = f"[W{worker_id}]"
    context = await browser.new_context(
        viewport={'width': 1280, 'height': 900},
        device_scale_factor=2,
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    )
    page = await context.new_page()
    page.set_default_timeout(PAGE_TIMEOUT_MS)
    print(f"{log_prefix} ready")

    try:
        while True:
            try:
                idx, total, url, slug = state.queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            try:
                await state.cooldown_event.wait()
                pdf_filename = f"{slug}.pdf"
                pdf_path = os.path.join(pdf_dir, pdf_filename)

                # Resume: skip if a real PDF already exists for this URL
                if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 1024:
                    print(f"{log_prefix} [{idx}/{total}] skip (PDF exists): {slug}")
                    continue

                print(f"{log_prefix} [{idx}/{total}] {url}")

                title, desc, ok = await load_and_extract(page, url, log_prefix)
                if not ok:
                    async with state.failed_lock:
                        state.failed.append((url, "navigation/extract failed"))
                    continue

                # Error page → cooldown + retry once
                if is_error_page(title):
                    print(f"{log_prefix}   error page: '{title[:50]}' — cooldown + retry")
                    await state.trigger_cooldown(log_prefix)
                    title, desc, ok = await load_and_extract(page, url, log_prefix)
                    if is_error_page(title) or not ok:
                        print(f"{log_prefix}   still error after cooldown — skipping")
                        async with state.failed_lock:
                            state.failed.append((url, "error page after cooldown"))
                        continue

                pdf_ok = await save_pdf(page, pdf_path, log_prefix)
                if not pdf_ok:
                    async with state.failed_lock:
                        state.failed.append((url, "pdf save failed"))
                    continue

                async with state.results_lock:
                    state.results.append({
                        'url':           url,
                        'title':         title,
                        'description':   desc,
                        'pdf_filename':  pdf_filename,
                    })
                print(f"{log_prefix}   ✓ '{title[:60]}' → {pdf_filename}")

            except Exception as e:
                print(f"{log_prefix} unexpected error on {url}: {e}")
                async with state.failed_lock:
                    state.failed.append((url, f"unexpected: {e}"))
            finally:
                state.queue.task_done()

    except asyncio.CancelledError:
        pass
    finally:
        try:
            await context.close()
        except Exception:
            pass
        print(f"{log_prefix} closed")


# ── CSV writers ──────────────────────────────────────────────────────────────

CSV_FIELDNAMES = ['URL', 'Title', 'Description', 'PDF File']


def append_records_csv(rows: list[dict], csv_path: str):
    """Append new rows to the records CSV. Writes header only on first create."""
    if not rows:
        return
    file_exists = os.path.exists(csv_path)
    # Don't double-write rows already in the CSV (resume-safe)
    existing_urls: set[str] = set()
    if file_exists:
        try:
            with open(csv_path, newline='', encoding='utf-8') as f:
                for row in csv.DictReader(f):
                    u = (row.get('URL') or '').strip()
                    if u:
                        existing_urls.add(u)
        except Exception:
            pass

    new_rows = [r for r in rows if r['url'] not in existing_urls]
    if not new_rows:
        return

    with open(csv_path, 'a', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        if not file_exists:
            w.writeheader()
        for r in new_rows:
            w.writerow({
                'URL':         r['url'],
                'Title':       r['title'],
                'Description': r['description'],
                'PDF File':    r['pdf_filename'],
            })


def write_failed_log(failed: list[tuple[str, str]], path: str):
    if not failed:
        return
    with open(path, 'a', encoding='utf-8') as f:
        for url, reason in failed:
            f.write(f"{url}  # {reason}\n")


# ── Main ─────────────────────────────────────────────────────────────────────

async def run(urls: list[str], pdf_dir: str, records_csv: str, failed_log: str):
    state = State()

    total = len(urls)
    for i, url in enumerate(urls, start=1):
        slug = slug_from_url(url)
        await state.queue.put((i, total, url, slug))

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=['--disable-blink-features=AutomationControlled'],
        )
        workers = [
            asyncio.create_task(worker(i + 1, browser, state, pdf_dir))
            for i in range(NUM_WORKERS)
        ]

        try:
            await asyncio.gather(*workers)
        except KeyboardInterrupt:
            print("\nInterrupted — saving progress…")

        await browser.close()

    append_records_csv(state.results, records_csv)
    write_failed_log(state.failed, failed_log)

    print()
    print("=" * 60)
    print(f"Successful : {len(state.results)}")
    print(f"Failed     : {len(state.failed)} (logged to {failed_log})")
    print(f"Records    : {records_csv}")
    print(f"PDFs       : {pdf_dir}")


def main():
    csv_path_in = sys.argv[1] if len(sys.argv) > 1 else INPUT_CSV
    urls = read_links(csv_path_in)
    if not urls:
        print(f"No URLs found in '{csv_path_in}' under column '{LINK_COL}'.")
        sys.exit(1)

    out_root    = Path(OUTPUT_DIR)
    pdf_dir     = out_root / PDFS_SUBDIR
    records_csv = out_root / RECORDS_CSV
    failed_log  = out_root / "failed_urls.txt"
    out_root.mkdir(parents=True, exist_ok=True)
    pdf_dir.mkdir(parents=True, exist_ok=True)

    print(f"Found {len(urls)} URL(s) in '{csv_path_in}'")
    print(f"PDF output : {pdf_dir}")
    print(f"Records CSV: {records_csv}")
    print(f"Workers    : {NUM_WORKERS}")
    print("=" * 60)

    asyncio.run(run(urls, str(pdf_dir), str(records_csv), str(failed_log)))
    print("Done.")


if __name__ == "__main__":
    main()
