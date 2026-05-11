"""
Unified Salesforce documentation scraper + mega-PDF generator.

Reads main (parent) URLs from a CSV file and for each URL:
  1. Crawls every sidebar link reachable from that page (top-level + nested
     sublinks recursively, expanding collapsed sidebar items as needed)
  2. Saves each discovered page as a clean per-page PDF
  3. Merges all per-page PDFs into ONE mega-PDF per parent URL
  4. Appends every URL's metadata to a single shared PDFs_Records.csv

Usage:
    python unified_scraper.py                    # reads INPUT_CSV defined below
    python unified_scraper.py links.csv          # override CSV path at runtime

Input CSV must have a column named "parent links" (case-insensitive).

Dependencies:
    pip install playwright pypdf
    playwright install chromium
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright, Browser, Page
from pypdf import PdfReader, PdfWriter


# ── Config ───────────────────────────────────────────────────────────────────
INPUT_CSV         = "your_parent_links.csv"   # CSV file containing the parent URLs
PARENT_COL        = "Parent URL"       # column name (case-insensitive match)
NUM_WORKERS       = 4
OUTPUT_DIR        = "output"
PDF_TEMP_SUBDIR   = "pdfs_pages"
INITIAL_WAIT_MS   = 3000      # wait after navigation before probing
POLL_INTERVAL_MS  = 1000
SMART_WAIT_MAX_MS = 15000     # give up smart-wait after this
EXPAND_WAIT_MS    = 2000      # wait after clicking expand buttons
PDF_SETTLE_MS     = 800       # wait after DOM cleanup before printing
PAGE_TIMEOUT_MS   = 60_000
COOLDOWN_SECS     = 180       # global pause when rate-limit detected
CSV_SAVE_EVERY    = 20        # checkpoint CSV every N processed pages
# ─────────────────────────────────────────────────────────────────────────────


# Each pattern is matched as a whole word (word-boundary regex) so that
# page titles like "For Loops" don't false-match the fragment "oops".
ERROR_TITLE_FRAGMENTS = [
    r'beep boop',
    r'that did not compute',
    r'page not found',
    r"we couldn't find that page",
    r'\boops\b',          # word-boundary: won't match "loops", "snoops" etc.
]
ERROR_DESC_FRAGMENTS = [r'reference id:']

NOISE_PHRASES = [
    "cookie", "consent", "privacy policy", "advertisement", "functional cookie",
    "tracking", "we use three kinds",
    "humans with agents drive", "boost pipeline", "cut service costs",
    "personalize every moment", "increase revenue", "empower every user",
    "bring your people", "find more customers", "bring together", "sustainability",
    "reach your goals", "get the most out of salesforce", "find pricing",
    "enter your company", "deliver connected education",
]
SKIP_CONTAINER_CLASSES = [
    'note', 'warning', 'tip', 'caution', 'important',
    'callout', 'alert', 'notice',
]


# ── JS: sidebar expansion + link extraction + content extraction ─────────────

JS_EXPAND_SIDEBAR = """
() => {
    let clicked = 0;
    function expandAll(root, depth) {
        if (!root || depth > 15) return;
        root.querySelectorAll('[aria-expanded="false"]').forEach(el => {
            try { el.click(); clicked++; } catch(e) {}
        });
        root.querySelectorAll('*').forEach(el => {
            if (el.shadowRoot) expandAll(el.shadowRoot, depth + 1);
        });
    }
    expandAll(document, 0);
    return clicked;
}
"""

JS_GET_LINKS = """
(guidePrefix) => {
    // Only collect <a> elements that live inside a sidebar/navigation container.
    // Inline content links inside <main> are filtered OUT — those are the
    // article's own cross-references and should be handled by the RAG pipeline,
    // not by this crawler.
    function isInsideNav(el) {
        let cur = el;
        while (cur) {
            const tag  = (cur.tagName || '').toLowerCase();
            const role = (cur.getAttribute && (cur.getAttribute('role') || '')).toLowerCase();
            const aria = (cur.getAttribute && (cur.getAttribute('aria-label') || '')).toLowerCase();
            const cls  = (typeof cur.className === 'string' ? cur.className : '').toLowerCase();

            if (tag === 'nav' || tag === 'aside')                       return true;
            if (role === 'navigation' || role === 'complementary')      return true;
            if (aria.includes('navigation') || aria.includes('table of contents')
                || aria.includes('guide')   || aria.includes('sidebar')
                || aria.includes('contents'))                           return true;
            if (cls.includes('sidebar') || cls.includes('toc')
                || cls.includes('nav-tree') || cls.includes('left-nav')
                || cls.includes('side-nav') || cls.includes('navigation'))
                return true;

            // Stop at <main> — anything beneath it is page content, not nav
            if (tag === 'main' || role === 'main') return false;

            cur = cur.parentElement;
        }
        return false;
    }

    function getLinks(root, depth) {
        let links = [];
        if (!root || depth > 15) return links;
        root.querySelectorAll('a[href]').forEach(a => {
            const href = a.href;
            if (!href || !href.startsWith(guidePrefix) || href.indexOf('#') !== -1) return;
            if (!isInsideNav(a)) return;       // skip inline content links
            links.push(href);
        });
        root.querySelectorAll('*').forEach(el => {
            if (el.shadowRoot) links = links.concat(getLinks(el.shadowRoot, depth + 1));
        });
        return links;
    }
    const all = getLinks(document, 0);
    return all.filter((v, i, a) => a.indexOf(v) === i);
}
"""

JS_GET_CONTENT = """
({NOISE, SKIP_CLASSES}) => {
    function isInSkipContainer(el) {
        let cur = el;
        while (cur) {
            const cls = (cur.className || '').toLowerCase();
            const tag = (cur.tagName || '').toLowerCase();
            for (const sc of SKIP_CLASSES) {
                if (cls.indexOf(sc) !== -1) return true;
            }
            if (tag === 'aside') return true;
            cur = cur.parentElement;
        }
        return false;
    }

    function firstDescriptionAfterH1(h1) {
        let container, txt, lower;

        // Priority 1: div.shortdesc anywhere in ancestor containers
        container = h1.parentElement;
        for (let i = 0; i < 5; i++) {
            if (!container) break;
            const sd = container.querySelector('div.shortdesc');
            if (sd) {
                txt = sd.innerText.trim();
                if (txt.length >= 40 && !NOISE.some(n => txt.toLowerCase().indexOf(n) !== -1)) {
                    return txt;
                }
            }
            container = container.parentElement;
        }

        // Priority 2: first non-noise <div> following h1
        container = h1.parentElement;
        for (let i = 0; i < 5; i++) {
            if (!container) break;
            const allDivs = container.querySelectorAll('div');
            for (const d of allDivs) {
                if (!(h1.compareDocumentPosition(d) & 4)) continue;
                if (isInSkipContainer(d)) continue;
                txt = d.innerText.trim();
                if (txt.length < 40) continue;
                lower = txt.toLowerCase();
                if (NOISE.some(n => lower.indexOf(n) !== -1)) continue;
                return txt;
            }
            container = container.parentElement;
        }

        // Priority 3: first non-noise <p> after h1
        container = h1.parentElement;
        for (let i = 0; i < 5; i++) {
            if (!container) break;
            const allP = container.querySelectorAll('p');
            for (const p of allP) {
                if (h1.compareDocumentPosition(p) & 2) continue;
                txt = p.innerText.trim();
                if (txt.length < 40) continue;
                lower = txt.toLowerCase();
                if (NOISE.some(n => lower.indexOf(n) !== -1)) continue;
                if (isInSkipContainer(p)) continue;
                return txt;
            }
            container = container.parentElement;
        }
        return '';
    }

    function findContent(root, depth) {
        if (!root || depth > 15) return {h1: '', p: ''};
        const data = {h1: '', p: ''};
        const h1 = root.querySelector('h1');
        if (h1 && h1.innerText.trim()) {
            data.h1 = h1.innerText.trim();
            data.p  = firstDescriptionAfterH1(h1);
            return data;
        }
        root.querySelectorAll('*').forEach(el => {
            if (el.shadowRoot && !data.h1) {
                const sub = findContent(el.shadowRoot, depth + 1);
                if (sub.h1) { data.h1 = sub.h1; data.p = sub.p; }
            }
        });
        return data;
    }
    return findContent(document, 0);
}
"""


# ── JS: PDF cleanup pipeline (verbatim from Download_pdfs_v1.py) ─────────────

CLEANUP_JS = """
(main) => {
    if (!main) return false;

    const ancestorPath = new Set();
    let cur = main;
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

    Array.from(main.children).forEach(child => {
        const tag  = child.tagName.toLowerCase();
        const role = (child.getAttribute('role') || '').toLowerCase();
        if (tag === 'aside' || tag === 'nav'
                || role === 'navigation' || role === 'complementary') {
            child.remove();
        }
    });

    main.style.setProperty('width',     '100%',             'important');
    main.style.setProperty('max-width', '100%',             'important');
    main.style.setProperty('margin',    '0',                'important');
    main.style.setProperty('padding',   '0 40px 40px 40px', 'important');
    main.style.setProperty('position',  'static',           'important');
    main.style.setProperty('float',     'none',             'important');
    main.style.setProperty('flex',      'none',             'important');

    document.body.style.setProperty('margin',      '0', 'important');
    document.body.style.setProperty('padding',     '0', 'important');
    document.body.style.setProperty('padding-top', '0', 'important');

    return true;
}
"""

HIDE_CHROME_CSS = """
body > *:not(script):not(style) {
    display: none !important;
}
"""

REMOVE_STICKY_JS = """
() => {
    function walk(root) {
        const all = Array.from(root.querySelectorAll('*'));
        for (const el of all) {
            if (!el.isConnected) continue;
            const pos = window.getComputedStyle(el).position;
            if (pos === 'fixed' || pos === 'sticky') {
                el.remove();
                continue;
            }
            if (el.shadowRoot) walk(el.shadowRoot);
        }
    }
    walk(document.documentElement);
}
"""

REBUILD_CODE_BLOCKS_JS = """
() => {
    const PROTECTED = new Set(['BODY', 'MAIN', 'ARTICLE', 'SECTION', 'HTML']);

    function decodeEntities(str) {
        // Use a textarea to decode HTML entities (&quot; → " etc.)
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
        // Walk up 3 levels removing toolbar/header siblings at each level.
        // This catches toolbars that sit alongside a wrapper div, not alongside
        // <pre> itself (e.g. div.toolbar is sibling of div.code-block-content).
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

    // ── Strategy 1: Salesforce dx-code-block ────────────────────────────────
    // The raw source code is stored in the `code-block` attribute — reading it
    // gives perfectly clean code with no line-number spans or icon elements.
    // We replace the entire outer wrapper (div.custom-code-block) with a plain
    // <pre> so the shadow DOM chrome (toolbar, theme button, copy button) is
    // gone entirely.
    document.querySelectorAll('dx-code-block').forEach(dxBlock => {
        if (!dxBlock.isConnected) return;
        const raw = dxBlock.getAttribute('code-block');
        if (!raw) return;
        const text = decodeEntities(raw).trim();
        if (!text) return;
        const cleanPre = buildCleanPre(text);
        // Prefer replacing the outer wrapper div (e.g. div.custom-code-block)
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

    // ── Strategy 2: Generic <pre> rebuild ───────────────────────────────────
    // For every remaining <pre> (non-Salesforce code blocks), replace it with
    // a clean block and then strip any adjacent toolbar elements.
    function processRoot(root, depth) {
        if (!root || depth > 15) return;

        Array.from(root.querySelectorAll('pre')).forEach(pre => {
            if (!pre.isConnected) return;
            const text = (pre.innerText || pre.textContent || '').trim();
            if (!text) return;

            const cleanPre = buildCleanPre(text);
            pre.replaceWith(cleanPre);

            // Remove toolbar/header siblings at parent + grandparent level
            removeAdjacentToolbars(cleanPre);
        });

        Array.from(root.querySelectorAll('*')).forEach(el => {
            if (el.shadowRoot) processRoot(el.shadowRoot, depth + 1);
        });
    }

    processRoot(document, 0);
}
"""

# Removes Salesforce-specific page chrome that survives CLEANUP_JS because it
# lives INSIDE <main> (or inside main's shadow tree).  Targets:
#   • Footer blocks (copyright / Legal / Terms of Service / Cookie Preferences)
#   • Feedback widgets ("Did this article solve your issue?", "Share your feedback")
#   • See Also / Related Links / Related Topics sections
# Walks every shadow root so it reaches LWC-rendered chrome.
EXTRA_CLEANUP_JS = """
() => {
    // Class/id substrings that mark removable page chrome.
    const KILL_PATTERNS = [
        'footer', 'site-footer', 'page-footer', 'global-footer',
        'feedback', 'article-feedback', 'article-rating',
        'rating', 'survey', 'helpfulness',
        'see-also', 'seealso',
        'related-links', 'related-topics', 'related-info', 'relinfo',
        'share-feedback',
    ];

    // Heading text (case-insensitive) that marks a section to remove
    const KILL_HEADINGS = [
        'see also',
        'did this article solve',
        'did this content help',
        'share your feedback',
        'related topics',
        'related information',
        'related links',
        'was this helpful',
        'was this article helpful',
    ];

    // Never delete these — would destroy the whole document
    const PROTECTED = new Set(['HTML', 'BODY', 'MAIN']);

    function isProtected(el) {
        if (!el) return true;
        if (PROTECTED.has(el.tagName)) return true;
        const role = (el.getAttribute && (el.getAttribute('role') || '')).toLowerCase();
        if (role === 'main') return true;
        return false;
    }

    function classOrIdMatches(el) {
        const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
        const id  = (el.id || '').toLowerCase();
        for (const pat of KILL_PATTERNS) {
            if (cls.indexOf(pat) !== -1) return true;
            if (id.indexOf(pat) !== -1) return true;
        }
        return false;
    }

    // Tags that mark the start of a new section — stop collecting siblings here
    const SECTION_STOP_TAGS = new Set(['H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'DOC-HEADING']);
    // Tags whose content belongs to a See-Also / feedback section
    const SECTION_CONTENT_TAGS = new Set(['UL', 'OL', 'P', 'DL', 'DIV']);

    function removeWithFollowingSectionContent(el) {
        // Remove el AND any immediately following <ul>/<ol>/<p> siblings that
        // belong to the same section (stop at next heading or major element).
        if (!el.isConnected) return;
        const toRemove = [el];
        let sib = el.nextElementSibling;
        while (sib) {
            if (SECTION_STOP_TAGS.has(sib.tagName)) break;
            if (SECTION_CONTENT_TAGS.has(sib.tagName)) {
                // Only collect small content blocks, not large article sections
                if ((sib.innerText || '').length < 1000) {
                    toRemove.push(sib);
                    sib = sib.nextElementSibling;
                    continue;
                }
            }
            break;
        }
        toRemove.forEach(e => { try { if (e.isConnected) e.remove(); } catch(_) {} });
    }

    function walk(root) {
        if (!root) return;

        // 1. Remove all <footer> elements and <hr> dividers
        Array.from(root.querySelectorAll('footer, hr')).forEach(el => {
            if (!isProtected(el) && el.isConnected) el.remove();
        });

        // Remove div/span elements that are purely decorative dividers
        Array.from(root.querySelectorAll(
            '[class*="divider" i], [class*="separator" i], [class*="rule" i], [class*="border-line" i]'
        )).forEach(el => {
            if (!isProtected(el) && el.isConnected) el.remove();
        });

        // 2. Remove elements whose class or id contains a kill pattern,
        //    AND their immediately following list/paragraph siblings (e.g. the
        //    <ul> that follows <doc-heading id="see-also">).
        Array.from(root.querySelectorAll('*')).forEach(el => {
            if (!el.isConnected || isProtected(el)) return;
            if (classOrIdMatches(el)) removeWithFollowingSectionContent(el);
        });

        // 3. Find headings whose text matches the kill list and remove the
        //    section they belong to.
        const HEADING_TAGS = 'h1, h2, h3, h4, h5, h6, strong, b';
        Array.from(root.querySelectorAll(HEADING_TAGS)).forEach(h => {
            if (!h.isConnected) return;
            const text = (h.innerText || '').toLowerCase().trim();
            if (!KILL_HEADINGS.some(t => text === t || text.startsWith(t))) return;

            // If this heading lives inside a shadow root, operate on the HOST
            // element in the light DOM — that way we also catch sibling <ul>
            // elements that follow the host (e.g. the list after <doc-heading>).
            const rootNode = h.getRootNode();
            if (rootNode !== document && rootNode.host) {
                removeWithFollowingSectionContent(rootNode.host);
                return;
            }

            // Strategy A: remove a small wrapping container (section/div)
            const parent = h.parentElement;
            if (parent && !isProtected(parent)) {
                const parentTextLen = (parent.innerText || '').length;
                if (parentTextLen < 2000) {
                    removeWithFollowingSectionContent(parent);
                    return;
                }
            }

            // Strategy B: remove heading + every following sibling until the
            // next heading at the same or higher level.
            const HEAD = new Set(['H1', 'H2', 'H3', 'H4', 'H5', 'H6']);
            const myLevel = HEAD.has(h.tagName) ? parseInt(h.tagName.substring(1), 10) : 99;
            const toRemove = [h];
            let sib = h.nextElementSibling;
            while (sib) {
                if (HEAD.has(sib.tagName)) {
                    const sibLevel = parseInt(sib.tagName.substring(1), 10);
                    if (sibLevel <= myLevel) break;
                }
                toRemove.push(sib);
                sib = sib.nextElementSibling;
            }
            toRemove.forEach(el => { try { el.remove(); } catch(_) {} });
        });

        // 4. Recurse into open shadow roots (LWC components)
        Array.from(root.querySelectorAll('*')).forEach(el => {
            if (el.shadowRoot) walk(el.shadowRoot);
        });
    }

    walk(document);
}
"""


# ── Helpers ──────────────────────────────────────────────────────────────────

def sanitize_filename(s: str, max_len: int = 80) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "", s)
    name = re.sub(r"\s+", "_", name.strip())
    name = re.sub(r"_+", "_", name).strip("_")
    return (name[:max_len] if len(name) > max_len else name) or "untitled"


def normalize_url(url: str) -> str:
    """Strip trailing slash + fragment so /foo/ and /foo aren't both queued."""
    url = url.split('#')[0].rstrip('/')
    return url


def get_guide_prefix(url: str) -> str:
    parsed = urlparse(url)
    parts = parsed.path.strip('/').split('/')
    prefix = '/'.join(parts[:3]) if len(parts) >= 3 else '/'.join(parts)
    return f"{parsed.scheme}://{parsed.netloc}/{prefix}"


def is_error_page(title: str, description: str) -> bool:
    t, d = title.lower(), description.lower()
    return (
        any(re.search(f, t) for f in ERROR_TITLE_FRAGMENTS) or
        any(re.search(f, d) for f in ERROR_DESC_FRAGMENTS)
    )


def compute_slug_map(urls: list[str]) -> dict[str, str]:
    """Map each URL to a unique filesystem-safe slug.

    Uses the shortest tail of the URL path that disambiguates the URL within
    the input set. URLs whose last path segment is unique among `urls` keep
    that segment as their slug (so already-scraped guides retain their
    existing filenames). URLs that share a last segment grow their slug by
    one more leading path component until uniqueness is reached. As a final
    safety net, a SHA1 suffix is appended if path-based growth doesn't
    converge.
    """
    norm = [normalize_url(u) for u in urls]
    parts_of: dict[str, list[str]] = {
        u: [p for p in urlparse(u).path.strip('/').split('/') if p] for u in norm
    }

    def slug_at(u: str, depth: int) -> str:
        ps = parts_of[u] or ['main']
        depth = max(1, min(depth, len(ps)))
        return sanitize_filename('_'.join(ps[-depth:]), 80)

    depths: dict[str, int] = {u: 1 for u in norm}

    for _ in range(20):
        slugs = {u: slug_at(u, depths[u]) for u in norm}
        groups: dict[str, list[str]] = defaultdict(list)
        for u, s in slugs.items():
            groups[s].append(u)
        progressed = False
        for s, us in groups.items():
            if len(us) > 1:
                for u in us:
                    if depths[u] < len(parts_of[u] or ['main']):
                        depths[u] += 1
                        progressed = True
        if not progressed:
            break

    final = {u: slug_at(u, depths[u]) for u in norm}
    groups = defaultdict(list)
    for u, s in final.items():
        groups[s].append(u)
    for s, us in groups.items():
        if len(us) > 1:
            for u in us:
                final[u] = f"{final[u]}_{hashlib.sha1(u.encode()).hexdigest()[:8]}"

    return final


def prune_main_url_from_csv(shared_csv: str, main_url: str) -> int:
    """Remove all rows where Main URL == main_url (normalized) from
    `shared_csv`. Called before re-scraping a URL so a fresh append doesn't
    duplicate sublink rows from a previous run. Returns rows removed.
    """
    if not os.path.exists(shared_csv):
        return 0
    target = normalize_url(main_url)
    kept: list[dict] = []
    removed = 0
    fieldnames: list[str] | None = None
    try:
        with open(shared_csv, newline='', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames
            for row in reader:
                if normalize_url(row.get('Main URL', '')) == target:
                    removed += 1
                else:
                    kept.append(row)
    except Exception as e:
        print(f"  WARN: could not read '{shared_csv}' for prune: {e}")
        return 0

    if removed == 0:
        return 0

    fieldnames = fieldnames or CSV_FIELDNAMES
    try:
        with open(shared_csv, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in kept:
                writer.writerow(row)
    except Exception as e:
        print(f"  WARN: could not rewrite '{shared_csv}' after prune: {e}")
        return 0

    return removed


FAILED_URLS_FILE = os.path.join(OUTPUT_DIR, "failed_urls.txt")


def record_failed_url(url: str, reason: str = "still error after cooldown"):
    """Append a failed URL to output/failed_urls.txt so it can be re-run later."""
    Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    with open(FAILED_URLS_FILE, "a", encoding="utf-8") as f:
        f.write(f"{url}  # {reason}\n")


def link_type_from_depth(depth: int) -> str:
    if depth == 0:
        return "main"
    if depth == 1:
        return "top-level"
    return f"nested-L{depth - 1}"


# ── Shared state ─────────────────────────────────────────────────────────────

class ScraperState:
    """All shared state across the 3 worker tasks."""

    def __init__(self):
        self.seen: set[str] = set()           # every URL ever queued or processed
        self.seen_lock = asyncio.Lock()

        self.queue: asyncio.Queue = asyncio.Queue()

        self.results: list[dict] = []         # rows in completion order
        self.results_lock = asyncio.Lock()

        self.order_counter = 0
        self.order_lock = asyncio.Lock()

        self.cooldown_event = asyncio.Event()
        self.cooldown_event.set()             # set = workers run; cleared = pause
        self.cooldown_lock = asyncio.Lock()

        self.processed_since_save = 0
        self.save_lock = asyncio.Lock()

    async def next_order(self) -> int:
        async with self.order_lock:
            self.order_counter += 1
            return self.order_counter

    async def maybe_enqueue(self, url: str, parent_url: str, depth: int) -> bool:
        """Add URL to queue iff never seen before. Returns True if enqueued."""
        url = normalize_url(url)
        async with self.seen_lock:
            if url in self.seen:
                return False
            self.seen.add(url)
        await self.queue.put((url, parent_url, depth))
        return True

    async def trigger_cooldown(self, log_prefix: str):
        """Pause every worker for COOLDOWN_SECS. Only first caller actually sleeps."""
        async with self.cooldown_lock:
            if not self.cooldown_event.is_set():
                return  # another worker already cooling down
            self.cooldown_event.clear()
        print(f"{log_prefix} rate-limit detected — pausing all workers {COOLDOWN_SECS}s…")
        await asyncio.sleep(COOLDOWN_SECS)
        self.cooldown_event.set()
        print(f"{log_prefix} cooldown done — resuming")


# ── Page operations ──────────────────────────────────────────────────────────

async def smart_wait(page: Page, guide_prefix: str):
    """Sleep + poll until guide-prefix links appear or timeout."""
    await page.wait_for_timeout(INITIAL_WAIT_MS)
    deadline = time.time() + (SMART_WAIT_MAX_MS - INITIAL_WAIT_MS) / 1000.0
    while time.time() < deadline:
        try:
            links = await page.evaluate(JS_GET_LINKS, guide_prefix)
            if links:
                return
        except Exception:
            pass
        await page.wait_for_timeout(POLL_INTERVAL_MS)


async def load_page(page: Page, url: str, guide_prefix: str) -> bool:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
    except Exception as e:
        print(f"  load error: {e}")
        return False
    await smart_wait(page, guide_prefix)
    return True


async def expand_sidebar(page: Page) -> int:
    try:
        clicked = await page.evaluate(JS_EXPAND_SIDEBAR)
        if clicked:
            await page.wait_for_timeout(EXPAND_WAIT_MS)
        return clicked or 0
    except Exception:
        return 0


async def get_links(page: Page, guide_prefix: str) -> list[str]:
    try:
        links = await page.evaluate(JS_GET_LINKS, guide_prefix)
        return list({normalize_url(l) for l in (links or [])})
    except Exception:
        return []


async def get_content(page: Page) -> tuple[str, str]:
    try:
        result = await page.evaluate(
            JS_GET_CONTENT,
            {"NOISE": NOISE_PHRASES, "SKIP_CLASSES": SKIP_CONTAINER_CLASSES},
        )
        title_fallback = (await page.title() or "").strip()
        if not result:
            return title_fallback, ""
        title = (result.get('h1') or '').strip() or title_fallback
        desc  = (result.get('p')  or '').strip()
        return title, desc
    except Exception:
        return (await page.title() or "").strip(), ""


async def save_pdf(page: Page, output_path: str) -> bool:
    """Save current page as a clean PDF (same pipeline as Download_pdfs_v1.py)."""
    try:
        await page.emulate_media(media="screen")

        # Playwright's locator pierces open shadow roots (querySelector does not)
        main_locator = page.locator("main, [role='main']").first
        try:
            main_handle = await main_locator.element_handle(timeout=5000)
        except Exception:
            main_handle = None

        if main_handle:
            cleaned = await page.evaluate(CLEANUP_JS, main_handle)
            if not cleaned:
                print("  WARN: cleanup JS returned false despite finding <main>")
        else:
            print("  WARN: <main> not found — applying CSS chrome-hide fallback")
            await page.add_style_tag(content=HIDE_CHROME_CSS)

        # Strip Salesforce chrome that survives CLEANUP_JS because it lives
        # INSIDE <main> — feedback widgets, See-Also blocks, page footers.
        await page.evaluate(EXTRA_CLEANUP_JS)

        # These walk the FULL shadow-DOM tree (recursing into every nested
        # shadowRoot), reaching elements a flat queryAll on `main` would miss.
        await page.evaluate(REMOVE_STICKY_JS)
        await page.evaluate(REBUILD_CODE_BLOCKS_JS)

        # Force all lazy-loaded images to fetch at full resolution before printing
        await page.evaluate("""
        async () => {
            // Remove lazy-loading so browser fetches every image
            document.querySelectorAll('img[loading="lazy"]').forEach(img => {
                img.removeAttribute('loading');
                img.setAttribute('loading', 'eager');
            });
            // Set high-quality rendering on all images
            document.querySelectorAll('img').forEach(img => {
                img.style.setProperty('image-rendering', 'high-quality', 'important');
                img.style.setProperty('max-width', '100%', 'important');
            });
            // Wait for any still-loading images to finish
            await Promise.all(Array.from(document.images).map(img => {
                if (img.complete && img.naturalWidth > 0) return Promise.resolve();
                return new Promise(resolve => {
                    img.onload = resolve;
                    img.onerror = resolve;
                    setTimeout(resolve, 5000);   // 5 s hard cap per image
                });
            }));
        }
        """)

        await page.wait_for_timeout(PDF_SETTLE_MS)

        await page.pdf(
            path=output_path,
            format="A4",
            print_background=True,
            margin={"top": "1.5cm", "bottom": "1.5cm", "left": "1.5cm", "right": "1.5cm"},
        )
        return True
    except Exception as e:
        print(f"  pdf error: {e}")
        return False


# ── Worker ───────────────────────────────────────────────────────────────────

async def worker(
    worker_id: int,
    browser: Browser,
    state: ScraperState,
    main_url: str,
    guide_prefix: str,
    pdf_dir: str,
    csv_path: str,
):
    log_prefix = f"[W{worker_id}]"
    context = await browser.new_context(
        viewport={"width": 1280, "height": 900},
        device_scale_factor=2,          # render at 2× DPI — doubles image sharpness in PDF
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
            url, parent_url, depth = await state.queue.get()
            try:
                await state.cooldown_event.wait()

                async with state.seen_lock:
                    seen_count = len(state.seen)
                print(f"{log_prefix} [{seen_count}] depth={depth} {url}")

                if not await load_page(page, url, guide_prefix):
                    continue

                # Expand collapsed sidebar items so nested links become discoverable
                await expand_sidebar(page)

                title, desc = await get_content(page)

                # Error page → trigger global cooldown + retry once
                if is_error_page(title, desc):
                    print(f"{log_prefix} error page: '{title[:50]}' — cooldown + retry")
                    await state.trigger_cooldown(log_prefix)
                    if await load_page(page, url, guide_prefix):
                        await expand_sidebar(page)
                        title, desc = await get_content(page)
                    if is_error_page(title, desc):
                        print(f"{log_prefix} still error after cooldown — skipping {url}")
                        record_failed_url(url)
                        continue

                # Discover sidebar links & enqueue any new ones
                sidebar_links = await get_links(page, guide_prefix)
                queued_count = 0
                for link in sorted(sidebar_links):
                    if await state.maybe_enqueue(link, url, depth + 1):
                        queued_count += 1

                # Save per-page PDF
                order = await state.next_order()
                pdf_filename = f"{order:04d}_{sanitize_filename(title)}.pdf"
                pdf_path = os.path.join(pdf_dir, pdf_filename)
                pdf_ok = await save_pdf(page, pdf_path)

                async with state.results_lock:
                    state.results.append({
                        'order':          order,
                        'main_url':       main_url,
                        'sublink_url':    url,
                        'sublink_title':  title,
                        'description':    desc,
                        'depth':          depth,
                        'parent_url':     parent_url,
                        'pdf_filename':   pdf_filename if pdf_ok else "",
                    })

                print(f"{log_prefix}   '{title[:60]}' — sidebar={len(sidebar_links)} new={queued_count}")

                # Periodic CSV checkpoint
                async with state.save_lock:
                    state.processed_since_save += 1
                    if state.processed_since_save >= CSV_SAVE_EVERY:
                        state.processed_since_save = 0
                        async with state.results_lock:
                            snap = list(state.results)
                        write_csv_checkpoint(snap, csv_path, main_url)
                        print(f"  [checkpoint] {len(snap)} rows saved")

            except Exception as e:
                print(f"{log_prefix} unexpected error on {url}: {e}")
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


# ── Tree sort + CSV + PDF merge ──────────────────────────────────────────────

def dfs_sort(rows: list[dict]) -> list[dict]:
    """Return rows in depth-first tree order: root → children → grandchildren.

    Root has parent_url == "" (only the main URL). Within siblings, preserve
    the order in which they were processed (the order column).
    """
    by_parent: dict[str, list[dict]] = {}
    for r in rows:
        by_parent.setdefault(r['parent_url'], []).append(r)
    for k in by_parent:
        by_parent[k].sort(key=lambda r: r['order'])

    out: list[dict] = []

    def visit(parent_key: str):
        for r in by_parent.get(parent_key, []):
            out.append(r)
            visit(r['sublink_url'])

    visit("")  # root
    # Append any orphans (parent never made it into rows — shouldn't happen
    # but guard against losing data)
    placed = {id(r) for r in out}
    for r in rows:
        if id(r) not in placed:
            out.append(r)
    return out


CSV_FIELDNAMES = ['Main URL', 'Sublink URL', 'Sublink Title', 'Description',
                  'Link Type', 'Depth', 'PDF Name']


def write_csv_checkpoint(rows: list[dict], path: str, main_url: str, mega_pdf_name: str = ""):
    """Overwrite a per-run checkpoint CSV (used for interim saves inside pdfs_pages/<slug>/)."""
    rows_sorted = dfs_sort(rows)
    with open(path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        w.writeheader()
        for r in rows_sorted:
            w.writerow({
                'Main URL':      main_url,
                'Sublink URL':   r['sublink_url'],
                'Sublink Title': r['sublink_title'],
                'Description':   r.get('description', ''),
                'Link Type':     link_type_from_depth(r['depth']),
                'Depth':         r['depth'],
                'PDF Name':      mega_pdf_name,
            })


def append_to_shared_csv(rows: list[dict], shared_csv_path: str, main_url: str, mega_pdf_name: str):
    """Append this run's rows to the single shared PDFs_Records.csv.

    Writes the header only when the file does not yet exist so multiple runs
    accumulate cleanly in one file without duplicate headers.
    """
    rows_sorted = dfs_sort(rows)
    file_exists = os.path.exists(shared_csv_path)
    with open(shared_csv_path, 'a', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        if not file_exists:
            w.writeheader()
        for r in rows_sorted:
            w.writerow({
                'Main URL':      main_url,
                'Sublink URL':   r['sublink_url'],
                'Sublink Title': r['sublink_title'],
                'Description':   r.get('description', ''),
                'Link Type':     link_type_from_depth(r['depth']),
                'Depth':         r['depth'],
                'PDF Name':      mega_pdf_name,
            })


def _pdf_basename(fname: str) -> str:
    """Strip the leading order prefix ('0001_') and return the base name.
    '0001_Lightning_Types_Reference.pdf' → 'Lightning_Types_Reference.pdf'
    """
    parts = fname.split('_', 1)
    return parts[1] if len(parts) == 2 and parts[0].isdigit() else fname


def merge_pdfs(rows_sorted: list[dict], pdf_dir: str, output_path: str):
    """Merge per-page PDFs into one mega-PDF in DFS order with bookmarks."""
    writer = PdfWriter()
    bookmark_stack: list[tuple[int, object]] = []  # (depth, outline_ref)
    seen_sub_urls: set[str] = set()                 # dedup by URL
    seen_pdf_names: set[str] = set()                # dedup by filename base name

    for r in rows_sorted:
        # ── Dedup check 1: same sublink URL ──────────────────────────────────
        sub_url = normalize_url(r.get('sublink_url', ''))
        if sub_url:
            if sub_url in seen_sub_urls:
                print(f"  skip duplicate sublink (URL): {sub_url}")
                continue
            seen_sub_urls.add(sub_url)

        fname = r.get('pdf_filename', '')
        if not fname:
            continue

        # ── Dedup check 2: same filename base name (e.g. 0001_ vs 0003_ but
        #    same title slug) — catches cases where URL dedup didn't fire ─────
        base = _pdf_basename(fname)
        if base in seen_pdf_names:
            print(f"  skip duplicate sublink (filename): {fname}")
            continue
        seen_pdf_names.add(base)

        pdf_path = os.path.join(pdf_dir, fname)
        if not os.path.exists(pdf_path):
            print(f"  skip missing PDF: {fname}")
            continue
        try:
            reader = PdfReader(pdf_path)
            start = len(writer.pages)
            for p in reader.pages:
                writer.add_page(p)

            # Pop bookmark stack to find correct parent for this depth
            while bookmark_stack and bookmark_stack[-1][0] >= r['depth']:
                bookmark_stack.pop()
            parent_ref = bookmark_stack[-1][1] if bookmark_stack else None

            title = r['sublink_title'] or fname
            outline = writer.add_outline_item(title, start, parent=parent_ref)
            bookmark_stack.append((r['depth'], outline))
        except Exception as e:
            print(f"  skip {fname}: {e}")

    with open(output_path, 'wb') as f:
        writer.write(f)


# ── Main ─────────────────────────────────────────────────────────────────────

async def run(main_url: str, main_slug: str):
    main_url     = normalize_url(main_url)
    guide_prefix = get_guide_prefix(main_url)

    out_root       = Path(OUTPUT_DIR)
    mega_pdfs_dir  = out_root / "Mega_PDFs"            # all mega PDFs together
    pdf_dir        = out_root / PDF_TEMP_SUBDIR / main_slug  # per-page temps
    checkpoint_csv = str(pdf_dir / "checkpoint.csv")   # interim saves (per run)
    shared_csv     = str(out_root / "PDFs_Records.csv") # single accumulated CSV
    mega_pdf_name  = f"{main_slug}_complete.pdf"
    mega_pdf_path  = str(mega_pdfs_dir / mega_pdf_name)

    out_root.mkdir(parents=True, exist_ok=True)
    mega_pdfs_dir.mkdir(parents=True, exist_ok=True)
    pdf_dir.mkdir(parents=True, exist_ok=True)

    pruned = prune_main_url_from_csv(shared_csv, main_url)
    if pruned:
        print(f"  [resume] removed {pruned} stale row(s) for this URL from {shared_csv}")

    print(f"Main URL     : {main_url}")
    print(f"Guide prefix : {guide_prefix}")
    print(f"Mega PDF dir : {mega_pdfs_dir}")
    print(f"Shared CSV   : {shared_csv}")
    print(f"Workers      : {NUM_WORKERS}")
    print()

    state = ScraperState()
    await state.maybe_enqueue(main_url, "", 0)  # root: parent_url == ""

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])
        workers = [
            asyncio.create_task(worker(
                i + 1, browser, state, main_url, guide_prefix,
                str(pdf_dir), checkpoint_csv,
            ))
            for i in range(NUM_WORKERS)
        ]

        try:
            await state.queue.join()
        except KeyboardInterrupt:
            print("\nInterrupted — saving progress…")

        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await browser.close()

    # Sort + final CSV (with mega PDF name filled in)
    async with state.results_lock:
        rows = list(state.results)
    rows_sorted = dfs_sort(rows)

    print(f"\nProcessed {len(rows_sorted)} pages.")
    print(f"Merging per-page PDFs into mega PDF…")
    merge_pdfs(rows_sorted, str(pdf_dir), mega_pdf_path)

    # Append this run's rows to the single shared CSV
    append_to_shared_csv(rows, shared_csv, main_url, mega_pdf_name)

    print(f"\nMega PDF  : {mega_pdf_path}")
    print(f"Shared CSV: {shared_csv}")
    print(f"Per-page  : {pdf_dir}/")
    print("Done.")


def read_parent_links(csv_path: str) -> list[str]:
    """Read unique parent URLs from the INPUT_CSV.

    Matches the column header case-insensitively against PARENT_COL so that
    'Parent Links', 'parent links', 'PARENT LINKS' all work.
    """
    if not os.path.exists(csv_path):
        print(f"ERROR: Input CSV not found: {csv_path}")
        sys.exit(1)

    urls: list[str] = []
    seen: set[str] = set()

    with open(csv_path, newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            print(f"ERROR: CSV '{csv_path}' appears to be empty.")
            sys.exit(1)

        # Find the column whose name matches PARENT_COL (case-insensitive)
        col_match = next(
            (h for h in reader.fieldnames if h.strip().lower() == PARENT_COL.lower()),
            None,
        )
        if col_match is None:
            print(f"ERROR: Column '{PARENT_COL}' not found in '{csv_path}'.")
            print(f"       Available columns: {', '.join(reader.fieldnames)}")
            sys.exit(1)

        for row in reader:
            url = (row[col_match] or "").strip()
            if url and url not in seen:
                urls.append(url)
                seen.add(url)

    return urls


def load_captured_sublink_urls(
    shared_csv: str,
    mega_pdfs_dir: Path,
    slug_map: dict[str, str] | None = None,
) -> set[str]:
    """Return normalized URLs already captured as non-root sublinks under a
    fully-completed guide (mega PDF exists on disk).

    Used in main() to skip input CSV entries whose content is already covered
    inside another guide's mega PDF — e.g. a reference page that appears both
    as its own parent link AND as a sidebar sublink of a broader guide.
    Only sublinks of guides whose mega PDF is confirmed on disk are included,
    so partially-scraped guides don't cause false skips.

    slug_map: pass compute_slug_map(urls) so the check uses the same unique
    slug the scraper will write — avoids false-negatives after collision PDFs
    are renamed/deleted by migrate_slugs.py.
    """
    if not os.path.exists(shared_csv):
        return set()

    by_main: dict[str, set[str]] = {}
    try:
        with open(shared_csv, newline='', encoding='utf-8') as f:
            for row in csv.DictReader(f):
                if (row.get('Link Type') or '').strip().lower() == 'main':
                    continue          # root row — not a sublink
                main = normalize_url(row.get('Main URL') or '')
                sub  = normalize_url(row.get('Sublink URL') or '')
                if main and sub and main != sub:
                    by_main.setdefault(main, set()).add(sub)
    except Exception as e:
        print(f"  WARN: could not read '{shared_csv}': {e}")
        return set()

    captured: set[str] = set()
    for main_url, sub_urls in by_main.items():
        if slug_map and main_url in slug_map:
            slug = slug_map[main_url]
        else:
            slug = sanitize_filename(
                urlparse(main_url).path.strip('/').split('/')[-1] or "main", 60
            )
        if (mega_pdfs_dir / f"{slug}_complete.pdf").exists():
            captured.update(sub_urls)
    return captured


def load_completed_main_urls(shared_csv: str) -> set[str]:
    """Return the set of Main URLs that already have rows in PDFs_Records.csv."""
    if not os.path.exists(shared_csv):
        return set()
    done: set[str] = set()
    try:
        with open(shared_csv, newline='', encoding='utf-8') as f:
            for row in csv.DictReader(f):
                u = (row.get('Main URL') or '').strip()
                if u:
                    done.add(normalize_url(u))
    except Exception as e:
        print(f"  WARN: could not read '{shared_csv}': {e}")
    return done


def is_guide_done(url: str, slug: str, mega_pdfs_dir: Path, completed_in_csv: set[str]) -> bool:
    """True only when BOTH signals agree the guide finished successfully:
       1. Its mega PDF exists on disk (written only after full merge).
       2. Its Main URL appears in PDFs_Records.csv.
    A guide that crashed mid-way may satisfy (2) but not (1) — we re-run it.
    """
    mega_path = mega_pdfs_dir / f"{slug}_complete.pdf"
    in_csv    = normalize_url(url) in completed_in_csv
    on_disk   = mega_path.exists()
    return in_csv and on_disk


def main():
    csv_path = sys.argv[1] if len(sys.argv) > 1 else INPUT_CSV
    urls = read_parent_links(csv_path)

    if not urls:
        print(f"No URLs found in '{csv_path}' under column '{PARENT_COL}'.")
        sys.exit(1)

    print(f"Found {len(urls)} parent URL(s) in '{csv_path}'")

    slug_map = compute_slug_map(urls)
    distinct_slugs = len(set(slug_map.values()))
    print(f"Slug map: {len(slug_map)} URLs → {distinct_slugs} distinct slugs")
    if distinct_slugs != len(slug_map):
        print("  WARN: slug map has duplicates — collisions will recur")

    def _slug_for(url: str) -> str:
        return slug_map[normalize_url(url)]

    # ── Resume: skip guides that are already fully done ───────────────────────
    mega_pdfs_dir    = Path(OUTPUT_DIR) / "Mega_PDFs"
    shared_csv       = str(Path(OUTPUT_DIR) / "PDFs_Records.csv")
    completed_in_csv = load_completed_main_urls(shared_csv)
    captured_subs    = load_captured_sublink_urls(shared_csv, mega_pdfs_dir, slug_map)

    done_urls    = [u for u in urls if     is_guide_done(u, _slug_for(u), mega_pdfs_dir, completed_in_csv)]
    pending_urls = [u for u in urls if not is_guide_done(u, _slug_for(u), mega_pdfs_dir, completed_in_csv)]

    # Skip main URLs whose content is already covered as a sublink of another
    # fully-completed guide — no need to scrape them again separately.
    sub_covered  = [u for u in pending_urls if normalize_url(u) in captured_subs]
    pending_urls = [u for u in pending_urls if normalize_url(u) not in captured_subs]

    print(f"Already completed (mega PDF + CSV) : {len(done_urls)}")
    print(f"Skipped (already a sublink of a completed guide) : {len(sub_covered)}")
    if sub_covered:
        for u in sub_covered:
            print(f"  {u}")
    print(f"Remaining to process               : {len(pending_urls)}")
    print("=" * 60)

    if not pending_urls:
        print("All guides already completed. Nothing to do.")
        return

    total_skipped_mid = 0
    i = 0
    while pending_urls:
        url = pending_urls.pop(0)
        i += 1

        # Re-check after every completed guide: a URL that wasn't a known
        # sublink at startup may now be covered by a guide just finished.
        captured_subs = load_captured_sublink_urls(shared_csv, mega_pdfs_dir, slug_map)
        if normalize_url(url) in captured_subs:
            print(f"\n[{i}] Skipping (now covered as sublink of completed guide): {url}")
            total_skipped_mid += 1
            continue

        print(f"\n[{i}/{i + len(pending_urls)}] Processing: {url}")
        print("-" * 60)
        try:
            asyncio.run(run(url, _slug_for(url)))
        except Exception as e:
            print(f"  ERROR on {url}: {e} — skipping, continuing with next URL")

    total_processed = i - total_skipped_mid
    print("\n" + "=" * 60)
    print(f"Done. {total_processed} guide(s) processed, "
          f"{len(done_urls) + len(sub_covered) + total_skipped_mid} skipped total.")


if __name__ == "__main__":
    main()
