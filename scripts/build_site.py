# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pyyaml",
#   "rich",
# ]
# ///
"""Build the Japan Year Book Timelines static site from transcriptions/.

Concatenates every `transcriptions/<year>.md` into a master `transcription.md`,
then emits `timeline.db` (SQLite), `timeline.json` (for the browser),
`index.html`, `timeline.txt`, `timeline.csv`, and `timeline.pdf` from that
single source.

Each volume's frontmatter may include `source:` (default: "Japan Year Book").
The web UI provides toggles to show/hide events by source.

Usage:
    uv run scripts/build_site.py
    uv run scripts/build_site.py --only html  # skip PDF/TXT/CSV
"""

from __future__ import annotations

import argparse
import csv
import gzip
import html as html_lib
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterator

import yaml
from rich.console import Console

ROOT = Path(__file__).resolve().parent.parent
LOG_FILE = ROOT / "transcribe.log"
TRANSCRIPTIONS = ROOT / "transcriptions"
OUT_MD = ROOT / "transcription.md"
OUT_HTML = ROOT / "index.html"
OUT_TXT = ROOT / "timeline.txt"
OUT_CSV = ROOT / "timeline.csv"
OUT_PDF = ROOT / "timeline.pdf"
OUT_DB = ROOT / "timeline.db"
OUT_JSON = ROOT / "timeline.json"
OUT_EVENTS_JSON = ROOT / "events.json"
OUT_EVENTS_JSON_GZ = ROOT / "events.json.gz"
OUT_EVENTS_FULL_JSON = ROOT / "events-full.json"
OUT_EVENTS_FULL_JSON_GZ = ROOT / "events-full.json.gz"
IA_LINKS_FILE = ROOT / "ia-links.yaml"

DEFAULT_SOURCE = "Japan Year Book"


def load_ia_links() -> dict[str, dict]:
    """Return raw stem → {identifier, start?} mapping from ia-links.yaml."""
    if not IA_LINKS_FILE.exists():
        return {}
    raw = yaml.safe_load(IA_LINKS_FILE.read_text()) or {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("identifier")}


def ia_url_for(stem: str, meta: dict, links: dict[str, dict]) -> str:
    """Build the archive.org URL for a volume.

    Priority for start page:
      1. links[stem].start  (explicit override from ia-links.yaml)
      2. meta['pdf_pages'][0] - 1  (JYB: 1-indexed pdf page → 0-indexed viewer page)
      3. no start → landing page
    """
    info = links.get(stem)
    if not info:
        return meta.get("url") or ""
    ident = info["identifier"]
    start = info.get("start")
    if start is None:
        pages = meta.get("pdf_pages") or []
        if pages:
            start = int(pages[0]) - 1
    if start is not None:
        return f"https://archive.org/details/{ident}/page/n{start}/mode/2up"
    return f"https://archive.org/details/{ident}"

console = Console()

DATE_LINE_RE = re.compile(r"^\s*-?\s*(\d{4})\.(\d{2})\.(\d{2})\s*(?:[—–-]\s*(.*))?$")
SUB_BULLET_RE = re.compile(r"^\s*-\s+(.*)$")


def event_year_of(date: str) -> int:
    return int(date.split(".")[0])


def setup_logging() -> None:
    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def log(level: str, msg: str) -> None:
    getattr(logging, level.lower())(msg)
    style = {"INFO": "cyan", "WARNING": "yellow", "ERROR": "red"}.get(level, "white")
    console.print(f"[{style}]{level}[/] {msg}")


def read_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    fm = yaml.safe_load(parts[1]) or {}
    return fm, parts[2].lstrip("\n")


def parse_volume(md_path: Path) -> dict:
    """Parse one transcription markdown into {meta, entries}.

    entries = list of dicts:
        {"date": "YYYY.MM.DD", "lines": [text, ...]}  # 1 line = single; N lines = multi
    """
    text = md_path.read_text()
    meta, body = read_frontmatter(text)
    # Strip HTML comments (including multi-line) so placeholder examples don't
    # get parsed as entries.
    body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    entries: list[dict] = []
    current: dict | None = None
    for raw in body.splitlines():
        if not raw.strip():
            continue
        m = DATE_LINE_RE.match(raw)
        if m:
            if current:
                entries.append(current)
            date = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
            inline = (m.group(4) or "").strip()
            current = {"date": date, "lines": []}
            if inline:
                current["lines"].append(inline)
            continue
        sub = SUB_BULLET_RE.match(raw)
        if sub and current is not None:
            current["lines"].append(sub.group(1).strip())
            continue
        if current and current["lines"]:
            current["lines"][-1] += " " + raw.strip()
    if current:
        entries.append(current)
    return {"meta": meta, "entries": entries}


def iter_volumes() -> Iterator[dict]:
    """Yield parsed volumes sorted by year-key, only those with entries."""
    if not TRANSCRIPTIONS.exists():
        return
    for md in sorted(TRANSCRIPTIONS.glob("*.md")):
        vol = parse_volume(md)
        if vol["entries"]:
            yield vol


def build_master_md(volumes: list[dict]) -> None:
    """Write the master `transcription.md` (PDF source).

    Fully chronological: entries are merged across volumes/sources and
    ordered by date. Each date retains a markdown link to its source
    publication so pandoc emits clickable dates in the PDF. A year heading
    precedes each year's entries so the PDF TOC has useful anchors.
    """
    all_entries, _ = _collect_entries(volumes)
    parts = [
        "# Chronicles of the Japanese Empire\n\n",
        f"_Generated {datetime.now():%Y-%m-%d %H:%M}. Transcribed from scanned PDFs of "
        "The Japan Year Book, Contemporary Japan, The Japan Magazine, and the Nippon "
        "Times Weekly._\n\n",
    ]
    prev_year: int | None = None
    for e in all_entries:
        evy = event_year_of(e["date"])
        if evy != prev_year:
            parts.append(f"\n## {evy}\n\n")
            prev_year = evy
        url = e.get("url") or ""
        date_md = f"[{e['date']}]({url})" if url else e["date"]
        if len(e["lines"]) == 1:
            parts.append(f"{date_md} — {e['lines'][0]}\n\n")
        else:
            parts.append(f"{date_md}\n")
            for ln in e["lines"]:
                parts.append(f"- {ln}\n")
            parts.append("\n")
    OUT_MD.write_text("".join(parts))
    log("INFO", f"wrote {OUT_MD.name} ({len(all_entries)} dated entries)")


def build_txt(volumes: list[dict]) -> None:
    """Volume-grouped plain-text export. Section headers use the book title only
    (no file-stem prefix)."""
    parts: list[str] = ["Chronicles of the Japanese Empire\n", "=" * 34 + "\n\n"]
    for vol in volumes:
        meta = vol["meta"]
        source = meta.get("source") or DEFAULT_SOURCE
        if source == "Asahi Annual":
            continue
        book = meta.get("book") or str(meta.get("year", ""))
        parts.append(f"\n--- {book} ---\n")
        if meta.get("covers"):
            parts.append(f"(covers {meta['covers']})\n")
        parts.append("\n")
        for e in vol["entries"]:
            if len(e["lines"]) == 1:
                parts.append(f"{e['date']} — {e['lines'][0]}\n")
            else:
                parts.append(f"{e['date']}\n")
                for ln in e["lines"]:
                    parts.append(f"  - {ln}\n")
    OUT_TXT.write_text("".join(parts))
    log("INFO", f"wrote {OUT_TXT.name}")


def build_csv(volumes: list[dict]) -> None:
    ia_links = load_ia_links()
    with OUT_CSV.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "source", "volume", "url", "text"])
        for vol in volumes:
            meta = vol["meta"]
            title = meta.get("book", meta.get("year", ""))
            source = meta.get("source") or DEFAULT_SOURCE
            if source == "Asahi Annual":
                continue
            stem = str(meta.get("year", ""))
            url = ia_url_for(stem, meta, ia_links) or meta.get("url") or ""
            for e in vol["entries"]:
                for ln in e["lines"]:
                    w.writerow([e["date"], source, title, url, ln])
    log("INFO", f"wrote {OUT_CSV.name}")


def build_db(volumes: list[dict]) -> None:
    """Emit a SQLite database of sources, volumes, and entries.

    Schema:
        sources(id PK, name UNIQUE)
        volumes(id PK, source_id FK, year_key, book, covers, pdf_pages_json)
        entries(id PK, volume_id FK, date, event_year, pos, is_multi)
        entry_lines(entry_id FK, idx, text)  -- one row per line in a multi-entry
    """
    if OUT_DB.exists():
        OUT_DB.unlink()
    conn = sqlite3.connect(OUT_DB)
    c = conn.cursor()
    c.executescript(
        """
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE
        );
        CREATE TABLE volumes (
            id INTEGER PRIMARY KEY,
            source_id INTEGER NOT NULL REFERENCES sources(id),
            year_key TEXT NOT NULL,
            book TEXT NOT NULL,
            covers TEXT,
            pdf_pages_json TEXT
        );
        CREATE TABLE entries (
            id INTEGER PRIMARY KEY,
            volume_id INTEGER NOT NULL REFERENCES volumes(id),
            date TEXT NOT NULL,
            event_year INTEGER NOT NULL,
            pos INTEGER NOT NULL,
            is_multi INTEGER NOT NULL
        );
        CREATE TABLE entry_lines (
            entry_id INTEGER NOT NULL REFERENCES entries(id),
            idx INTEGER NOT NULL,
            text TEXT NOT NULL,
            PRIMARY KEY (entry_id, idx)
        );
        CREATE INDEX idx_entries_date ON entries(date);
        CREATE INDEX idx_entries_event_year ON entries(event_year);
        CREATE INDEX idx_entries_volume ON entries(volume_id);
        CREATE INDEX idx_volumes_source ON volumes(source_id);
        """
    )
    source_ids: dict[str, int] = {}
    for vol in volumes:
        meta = vol["meta"]
        source = meta.get("source") or DEFAULT_SOURCE
        if source == "Asahi Annual":
            continue
        if source not in source_ids:
            c.execute("INSERT INTO sources(name) VALUES(?)", (source,))
            source_ids[source] = c.lastrowid
        sid = source_ids[source]
        year_key = str(meta.get("year", "?"))
        book = meta.get("book") or f"{year_key} Japan Year Book"
        covers = meta.get("covers") or ""
        pdf_pages = json.dumps(meta.get("pdf_pages") or [])
        c.execute(
            "INSERT INTO volumes(source_id, year_key, book, covers, pdf_pages_json) VALUES(?,?,?,?,?)",
            (sid, year_key, book, covers, pdf_pages),
        )
        vid = c.lastrowid
        for pos, e in enumerate(vol["entries"]):
            evy = event_year_of(e["date"])
            is_multi = 1 if len(e["lines"]) > 1 else 0
            c.execute(
                "INSERT INTO entries(volume_id, date, event_year, pos, is_multi) VALUES(?,?,?,?,?)",
                (vid, e["date"], evy, pos, is_multi),
            )
            eid = c.lastrowid
            for idx, ln in enumerate(e["lines"]):
                c.execute(
                    "INSERT INTO entry_lines(entry_id, idx, text) VALUES(?,?,?)",
                    (eid, idx, ln),
                )
    conn.commit()
    conn.close()
    log("INFO", f"wrote {OUT_DB.name}")


def build_json(volumes: list[dict]) -> None:
    """Emit a single JSON file the browser consumes to render the timeline.

    `entry_count` counts individual events (one per bullet line), matching
    the HTML total. Asahi Annual is excluded for parity with the site.
    """
    sources: dict[str, dict] = {}
    data_volumes: list[dict] = []
    for vol in volumes:
        meta = vol["meta"]
        source = meta.get("source") or DEFAULT_SOURCE
        if source == "Asahi Annual":
            continue
        if source not in sources:
            sources[source] = {"name": source, "volume_count": 0, "entry_count": 0}
        sources[source]["volume_count"] += 1
        year_key = str(meta.get("year", "?"))
        book = meta.get("book") or f"{year_key} Japan Year Book"
        entries = []
        for e in vol["entries"]:
            sources[source]["entry_count"] += len(e["lines"]) or 1
            entries.append(
                {
                    "date": e["date"],
                    "event_year": event_year_of(e["date"]),
                    "lines": e["lines"],
                }
            )
        data_volumes.append(
            {
                "source": source,
                "year_key": year_key,
                "book": book,
                "covers": meta.get("covers", ""),
                "entries": entries,
            }
        )
    total_events = sum(s["entry_count"] for s in sources.values())
    payload = {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "sources": list(sources.values()),
        "volumes": data_volumes,
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    log("INFO", f"wrote {OUT_JSON.name} ({total_events} events)")


def build_events_full_json(volumes: list[dict]) -> None:
    """Emit a one-record-per-event JSON with full per-entry metadata.

    Each record carries: date, event_year, source, volume (book title),
    volume_year_key (frontmatter stem), covers range, url, lines.
    Written as pretty-printed JSON plus a gzipped copy for downloads.
    Asahi Annual excluded, matching the site.
    """
    ia_links = load_ia_links()
    records: list[dict] = []
    for vol in volumes:
        meta = vol["meta"]
        source = meta.get("source") or DEFAULT_SOURCE
        if source == "Asahi Annual":
            continue
        stem = str(meta.get("year", ""))
        book = meta.get("book") or stem
        url = ia_url_for(stem, meta, ia_links) or meta.get("url") or ""
        covers = meta.get("covers") or ""
        for e in vol["entries"]:
            records.append(
                {
                    "date": e["date"],
                    "event_year": event_year_of(e["date"]),
                    "source": source,
                    "volume": book,
                    "volume_year_key": stem,
                    "covers": covers,
                    "url": url,
                    "lines": e["lines"],
                }
            )
    records.sort(key=lambda r: (r["date"], r["source"], r["volume_year_key"]))
    pretty = json.dumps(records, ensure_ascii=False, indent=2)
    OUT_EVENTS_FULL_JSON.write_text(pretty)
    OUT_EVENTS_FULL_JSON_GZ.write_bytes(gzip.compress(pretty.encode(), 9))
    log(
        "INFO",
        f"wrote {OUT_EVENTS_FULL_JSON.name} ({OUT_EVENTS_FULL_JSON.stat().st_size:,} bytes, "
        f"{len(records)} entries) and {OUT_EVENTS_FULL_JSON_GZ.name} "
        f"({OUT_EVENTS_FULL_JSON_GZ.stat().st_size:,} bytes)",
    )


def build_pdf() -> None:
    """Use pandoc to render OUT_MD to PDF. Probes engines.

    Adds hyperref/link-coloring variables so date links are visibly clickable.
    """
    if not shutil.which("pandoc"):
        log("WARNING", "pandoc not found; skipping PDF")
        return
    engines = ["xelatex", "lualatex", "pdflatex"]
    chosen = next((e for e in engines if shutil.which(e)), None)
    cmd = [
        "pandoc",
        str(OUT_MD),
        "-o",
        str(OUT_PDF),
        "-V",
        "geometry:margin=1in",
        "-V",
        "colorlinks=true",
        "-V",
        "linkcolor=NavyBlue",
        "-V",
        "urlcolor=NavyBlue",
    ]
    if chosen:
        cmd += [f"--pdf-engine={chosen}"]
    else:
        log("WARNING", "no LaTeX engine found; trying pandoc default (may fail)")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        log("WARNING", f"pandoc PDF failed: {res.stderr.strip()[:400]}")
    else:
        log("INFO", f"wrote {OUT_PDF.name}")


# ----------------------------------------------------------------------------
# HTML template
# ----------------------------------------------------------------------------

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Chronicles of the Japanese Empire</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Faculty+Glyphic&family=EB+Garamond:ital,wght@0,400;0,600;1,400&display=swap');
*, *::before, *::after { box-sizing: border-box; }
:root {
  --bg: #f6efe4;
  --text: #2a1818;
  --accent: #8b1a1a;
  --accent-light: #b44040;
  --card-bg: #fbf6ea;
  --highlight: #f3ddc2;
  --border: #c8a68a;
  --controls-bg: #ecdcc5;
  --teal: #7a2323;
  --gold: #a66b2c;
  --src-jyb: #c23030;
  --src-jyb-bg: rgba(194,48,48,0.12);
  --src-jc: #2860a8;
  --src-jc-bg: rgba(40,96,168,0.12);
  --src-jm: #48b8e0;
  --src-jm-bg: rgba(72,184,224,0.12);
  --src-ntw: #5cae7c;
  --src-ntw-bg: rgba(92,174,124,0.12);
  --src-other: #6a6a6a;
  --src-other-bg: rgba(106,106,106,0.12);
  --font-base: 16px;
  --font-display: 'Faculty Glyphic', serif;
  --font-body: 'EB Garamond', Georgia, 'Times New Roman', serif;
  --font-ui: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif;
}
[data-theme="dark"] {
  --bg: #1a0608;
  --text: #f0d8d0;
  --accent: #e85c5c;
  --accent-light: #f08870;
  --card-bg: #2a0a0c;
  --highlight: #4a1014;
  --border: #5a1a1e;
  --controls-bg: #240608;
  --teal: #e8c474;
  --gold: #f0d890;
  --src-jyb: #f06060;
  --src-jyb-bg: rgba(240,96,96,0.15);
  --src-jc: #60a0f0;
  --src-jc-bg: rgba(96,160,240,0.15);
  --src-jm: #50c8e8;
  --src-jm-bg: rgba(80,200,232,0.15);
  --src-ntw: #6dc28c;
  --src-ntw-bg: rgba(109,194,140,0.15);
  --src-other: #a0a0a0;
  --src-other-bg: rgba(160,160,160,0.12);
}
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-body);
  font-size: var(--font-base);
  line-height: 1.6;
}
.container { max-width: 54rem; margin: 0 auto; padding: 0 1.2rem; }
.site-header {
  text-align: center;
  padding: 2.2rem 1rem 0.8rem;
  max-width: 800px;
  margin: 0 auto;
}
.site-header h1 {
  font-family: var(--font-display);
  font-size: 2.4rem;
  font-weight: 400;
  color: var(--accent);
  margin: 0 0 0.2rem;
  letter-spacing: 0.02em;
  white-space: nowrap;
}
.intro { font-size: 1rem; color: var(--text); line-height: 1.6; margin: 0.6rem 0 0.4rem; }
.intro-caveat { font-size: 0.9rem; color: var(--accent-light); line-height: 1.55; margin: 0.4rem 0 0.75rem; }
.intro-caveat a { color: var(--accent-light); text-decoration: underline; }
.intro-caveat a:hover { color: var(--accent); }
.controls {
  position: sticky;
  top: 0;
  z-index: 100;
  background: var(--controls-bg);
  border-bottom: 1px solid var(--border);
  padding: 0.5rem 1rem;
}
.controls-inner {
  max-width: 900px;
  margin: 0 auto;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.5rem;
  flex-wrap: wrap;
}
.controls-right { display: flex; gap: 0.3rem; align-items: center; }
.entry-count {
  font-family: var(--font-ui);
  font-size: 0.82rem;
  color: var(--accent);
  padding: 0.2rem 0.5rem;
  margin-right: 0.2rem;
  white-space: nowrap;
  opacity: 0.85;
}
.entry-count.filtered { color: var(--gold); opacity: 1; }
@media (max-width: 600px) { .entry-count { font-size: 0.75rem; padding: 0.15rem 0.35rem; } }
.controls select, .controls input {
  font-family: var(--font-ui);
  font-size: 0.85rem;
  padding: 0.35rem 0.5rem;
  border: 1px solid var(--border);
  border-radius: 4px;
  background: var(--card-bg);
  color: var(--text);
}
.controls input[type="search"] { width: 14rem; }
.btn {
  font-family: var(--font-ui);
  font-size: 0.85rem;
  padding: 0.3rem 0.6rem;
  border: 1px solid var(--border);
  border-radius: 4px;
  background: var(--card-bg);
  color: var(--text);
  cursor: pointer;
}
.btn:hover { background: var(--highlight); }
.stats-line {
  text-align: center;
  font-size: 0.88rem;
  color: var(--accent-light);
  margin: 0.6rem 0;
}
.download-link {
  display: inline-block;
  margin: 0 0.15rem;
  padding: 0.15rem 0.55rem;
  border: 1px solid var(--accent-light);
  border-radius: 3px;
  color: var(--accent);
  text-decoration: none;
  font-size: 0.78rem;
}
.download-link:hover { background: var(--accent); color: var(--bg); }
.tl-entry {
  padding: 0.3rem 0;
  line-height: 1.5;
  border-bottom: 1px solid rgba(128,128,128,0.08);
}
.tl-date {
  font-weight: 700;
  color: var(--teal);
  white-space: nowrap;
  text-decoration: none;
  cursor: pointer;
}
.tl-date:hover { text-decoration: underline; }
.tl-entry { scroll-margin-top: var(--header-offset, 5rem); }
.tl-entry:target { background: var(--highlight); }
.tl-multi .tl-date { display: inline; margin-right: 0.3em; }
.tl-sublist { margin: 0 0 0 0.5rem; padding: 0; list-style: none; }
.tl-sub-item {
  padding: 0.15rem 0;
  line-height: 1.5;
  padding-left: 1.1rem;
  position: relative;
}
.tl-sub-item::before {
  content: '\2013';
  position: absolute;
  left: 0;
  color: var(--accent-light);
}
/* Source tag pill — colored dot + tooltip */
.src-tag {
  display: inline-block;
  /* Whole-pixel dimensions (plus whole-pixel box-shadow gap/ring) so the
     ring stays crisp at any browser zoom level; em-based dimensions
     would produce fractional device-pixel sizes at 110%/125% zoom. */
  width: 7px;
  height: 7px;
  border-radius: 50%;
  margin-right: 0.35em;
  vertical-align: middle;
  position: relative;
  cursor: default;
  flex-shrink: 0;
}
.src-tag[data-src="Japan Year Book"] { background: var(--src-jyb); }
.src-tag[data-src="Contemporary Japan"] { background: var(--src-jc); }
.src-tag[data-src="Japan Magazine"] { background: var(--src-jm); }
.src-tag[data-src="Nippon Times Weekly"] { background: var(--src-ntw); }
a.src-tag {
  text-decoration: none;
  /* Let the outline grow outward without shrinking the colored fill. */
  box-sizing: content-box;
}
/* Linked tags get a ring in a slightly lighter shade of the dot color,
   to distinguish them from unlinked tags. Two layered `box-shadow`s
   produce the colored fill + transparent gap + colored ring; using a
   bg-colored shadow for the gap keeps the ring concentric at any font
   size (unlike `outline`, which was off-center on some browsers). */
a.src-tag[data-src="Japan Year Book"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #d85050; }
a.src-tag[data-src="Contemporary Japan"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #4a80c4; }
a.src-tag[data-src="Japan Magazine"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #6fccea; }
a.src-tag[data-src="Nippon Times Weekly"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #7dc498; }
a.src-tag:not([data-src="Japan Year Book"]):not([data-src="Contemporary Japan"]):not([data-src="Japan Magazine"]):not([data-src="Nippon Times Weekly"]) { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #8e8e8e; }
[data-theme="dark"] a.src-tag[data-src="Japan Year Book"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #f58888; }
[data-theme="dark"] a.src-tag[data-src="Contemporary Japan"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #85baf4; }
[data-theme="dark"] a.src-tag[data-src="Japan Magazine"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #75d6ee; }
[data-theme="dark"] a.src-tag[data-src="Nippon Times Weekly"] { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #8dd4a8; }
[data-theme="dark"] a.src-tag:not([data-src="Japan Year Book"]):not([data-src="Contemporary Japan"]):not([data-src="Japan Magazine"]):not([data-src="Nippon Times Weekly"]) { box-shadow: 0 0 0 1px var(--bg), 0 0 0 2px #b8b8b8; }
/* Give linked tags a bit more right margin so the ring has breathing room. */
a.src-tag { margin-right: 0.6em; margin-left: 3px; }
.src-tag:not([data-src="Japan Year Book"]):not([data-src="Contemporary Japan"]):not([data-src="Japan Magazine"]):not([data-src="Nippon Times Weekly"]) { background: var(--src-other); }
.loader-status {
  margin: 1rem 0;
  padding: 0.5rem 0.75rem;
  color: var(--accent);
  font-family: var(--font-ui);
  font-size: 0.9rem;
  opacity: 0.8;
}
.src-tag .src-tip {
  visibility: hidden;
  opacity: 0;
  position: absolute;
  bottom: 130%;
  left: 50%;
  transform: translateX(-50%);
  background: var(--card-bg);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 0.25rem 0.5rem;
  font-family: var(--font-ui);
  font-size: 0.72rem;
  white-space: nowrap;
  z-index: 10;
  box-shadow: 0 2px 8px rgba(0,0,0,0.2);
  pointer-events: none;
  transition: opacity 0.15s;
}
.src-tag:hover .src-tip { visibility: visible; opacity: 1; }
/* Year divider */
.year-divider {
  font-family: var(--font-display);
  font-size: 1.6rem;
  color: var(--accent);
  padding: 1rem 0 0.3rem;
  border-bottom: 2px solid var(--border);
  margin: 0.8rem 0 0.2rem;
  letter-spacing: 0.02em;
  scroll-margin-top: var(--header-offset, 5rem);
}
.year-divider:first-child { margin-top: 0; }
.search-highlight {
  background: #e8c84a;
  color: #1a1a1a;
  padding: 0 2px;
  border-radius: 2px;
}
[data-theme="dark"] .search-highlight { background: #e8c474; color: #1a0608; }
.filtered-hidden { display: none !important; }
.filter-status {
  text-align: center;
  font-size: 0.88rem;
  color: var(--gold);
  margin: 0.3rem 0;
  display: none;
}
.range-row {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  justify-content: center;
  flex-wrap: nowrap;
  padding: 0 0 0.2rem;
}
.range-row .range-track { flex: 1 1 auto; width: auto; min-width: 0; }
.source-row {
  display: flex;
  align-items: center;
  gap: 0.4rem 0.8rem;
  justify-content: center;
  flex-wrap: wrap;
  padding: 0.2rem 0 0.5rem;
  font-family: var(--font-ui);
  font-size: 0.82rem;
  color: var(--accent-light);
}
.source-row .source-row-label { color: var(--accent-light); }
.source-toggle {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
  padding: 0.15rem 0.55rem;
  border-radius: 999px;
  cursor: pointer;
  user-select: none;
  transition: background 0.12s, color 0.12s, border-color 0.12s, opacity 0.12s;
}
.source-toggle[data-src="Japan Year Book"] {
  border: 1px solid var(--src-jyb);
  color: var(--src-jyb);
  background: var(--src-jyb-bg);
}
.source-toggle[data-src="Contemporary Japan"] {
  border: 1px solid var(--src-jc);
  color: var(--src-jc);
  background: var(--src-jc-bg);
}
.source-toggle[data-src="Japan Magazine"] {
  border: 1px solid var(--src-jm);
  color: var(--src-jm);
  background: var(--src-jm-bg);
}
.source-toggle[data-src="Nippon Times Weekly"] {
  border: 1px solid var(--src-ntw);
  color: var(--src-ntw);
  background: var(--src-ntw-bg);
}
.source-toggle:not([data-src="Japan Year Book"]):not([data-src="Contemporary Japan"]):not([data-src="Japan Magazine"]):not([data-src="Nippon Times Weekly"]) {
  border: 1px solid var(--src-other);
  color: var(--src-other);
  background: var(--src-other-bg);
}
.source-toggle:has(input:not(:checked)) {
  opacity: 0.35;
  text-decoration: line-through;
}
.source-toggle:hover { opacity: 0.85; }
/* Custom-styled checkbox so the fill color is guaranteed to match the
   toggle's source color on every browser (Safari/Chrome otherwise darken
   light accent colors for contrast with the white checkmark). */
.source-toggle input[type="checkbox"] {
  -webkit-appearance: none;
  appearance: none;
  margin: 0;
  width: 16px;
  height: 16px;
  flex: 0 0 16px;
  border: 1.5px solid currentColor;
  border-radius: 3px;
  background: transparent;
  display: inline-grid;
  place-content: center;
  cursor: pointer;
  color: inherit; /* picks up the per-source text color */
}
.source-toggle input[type="checkbox"]::before {
  content: "";
  width: 10px;
  height: 10px;
  transform: scale(0);
  transition: transform 0.08s ease-in-out;
  background: currentColor;
  border-radius: 1px;
  clip-path: polygon(14% 44%, 0 65%, 50% 100%, 100% 16%, 80% 0, 43% 62%);
}
.source-toggle input[type="checkbox"]:checked::before { transform: scale(1); }
.source-dot {
  display: inline-block;
  width: 0.55em;
  height: 0.55em;
  border-radius: 50%;
}
.source-toggle[data-src="Japan Year Book"] .source-dot { background: var(--src-jyb); }
.source-toggle[data-src="Contemporary Japan"] .source-dot { background: var(--src-jc); }
.source-toggle[data-src="Japan Magazine"] .source-dot { background: var(--src-jm); }
.source-toggle[data-src="Nippon Times Weekly"] .source-dot { background: var(--src-ntw); }
.source-toggle:not([data-src="Japan Year Book"]):not([data-src="Contemporary Japan"]):not([data-src="Japan Magazine"]):not([data-src="Nippon Times Weekly"]) .source-dot { background: var(--src-other); }
.range-label { font-family: var(--font-ui); font-size: 0.82rem; color: var(--accent-light); }
.range-val { font-weight: 600; color: var(--teal); min-width: 2.4em; text-align: center; }
.range-track { position: relative; width: 16rem; height: 1.6rem; }
.range-track input[type="range"] {
  -webkit-appearance: none;
  appearance: none;
  position: absolute;
  width: 100%;
  height: 4px;
  top: 50%;
  transform: translateY(-50%);
  background: transparent;
  pointer-events: none;
  margin: 0;
}
.range-track input[type="range"]::-webkit-slider-thumb {
  -webkit-appearance: none;
  height: 18px; width: 18px;
  border-radius: 50%;
  background: var(--accent);
  border: 2px solid var(--card-bg);
  cursor: pointer;
  pointer-events: all;
  box-shadow: 0 1px 3px rgba(0,0,0,0.3);
}
.range-track input[type="range"]::-moz-range-thumb {
  height: 18px; width: 18px;
  border-radius: 50%;
  background: var(--accent);
  border: 2px solid var(--card-bg);
  cursor: pointer;
  pointer-events: all;
  box-shadow: 0 1px 3px rgba(0,0,0,0.3);
}
.range-bar {
  position: absolute;
  height: 4px;
  top: 50%;
  transform: translateY(-50%);
  background: var(--teal);
  border-radius: 2px;
  pointer-events: none;
}
.range-bg {
  position: absolute;
  height: 4px;
  width: 100%;
  top: 50%;
  transform: translateY(-50%);
  background: var(--border);
  border-radius: 2px;
  pointer-events: none;
}
/* Year distribution graph */
.year-dist {
  width: 100%;
  margin: 1rem 0 -0.4rem;
  position: relative;
  user-select: none;
}
.year-dist svg { display: block; width: 100%; height: 240px; overflow: visible; }
.year-dist .yd-col { cursor: pointer; }
.year-dist .yd-col:hover .yd-seg { opacity: 0.85; }
.year-dist .yd-col.yd-dim .yd-seg { opacity: 0.2; }
.year-dist .yd-seg { transition: opacity 0.12s; }
.year-dist .yd-seg.yd-hide { opacity: 0; }
.year-dist .yd-axis-tick {
  font-family: var(--font-ui);
  font-size: 11px;
  fill: var(--accent-light);
  opacity: 0.85;
}
.year-dist .yd-y-tick {
  font-family: var(--font-ui);
  font-size: 10px;
  fill: var(--accent-light);
  opacity: 0.7;
}
.year-dist .yd-axis-line {
  stroke: var(--border);
  stroke-width: 1;
}
.year-dist .yd-grid-line {
  stroke: var(--border);
  stroke-width: 1;
  stroke-dasharray: 2 3;
  opacity: 0.5;
}
.yd-tooltip {
  position: fixed;
  pointer-events: none;
  background: var(--card-bg);
  border: 1px solid var(--border);
  color: var(--text);
  padding: 0.4rem 0.7rem;
  border-radius: 4px;
  font-family: var(--font-ui);
  font-size: 0.8rem;
  line-height: 1.4;
  white-space: nowrap;
  opacity: 0;
  transition: opacity 0.12s;
  box-shadow: 0 4px 12px rgba(0,0,0,0.35);
  z-index: 200;
}
.yd-tooltip.visible { opacity: 1; }
.yd-tooltip .yd-tt-year { font-weight: 600; color: var(--accent); display: block; margin-bottom: 0.15rem; }
.yd-tooltip .yd-tt-total { color: var(--accent-light); font-size: 0.72rem; }
.yd-tooltip .yd-tt-row { display: flex; align-items: center; gap: 0.35rem; }
.yd-tooltip .yd-tt-dot { width: 0.55em; height: 0.55em; border-radius: 50%; display: inline-block; }
.back-to-top {
  position: fixed;
  bottom: 2rem;
  right: 2rem;
  width: 2.5rem;
  height: 2.5rem;
  border-radius: 50%;
  border: 1px solid var(--border);
  background: var(--card-bg);
  color: var(--accent);
  font-size: 1.2rem;
  cursor: pointer;
  display: none;
  z-index: 50;
  box-shadow: 0 2px 8px rgba(0,0,0,0.3);
}
.back-to-top.visible { display: block; }
.back-to-top:hover { background: var(--highlight); }
.site-footer {
  text-align: center;
  padding: 2rem 1rem 1rem;
  font-size: 0.85rem;
  color: var(--accent-light);
  border-top: 1px solid var(--border);
  margin-top: 2rem;
}
.site-footer a { color: var(--accent-light); text-decoration: underline; }
.site-footer a:hover { color: var(--accent); }
.site-footer .fiw-home { font-size: 0.95rem; margin: 0 0 0.9rem; }
.site-footer .fiw-resources {
  margin: 0.3rem auto 0;
  max-width: 780px;
  line-height: 1.6;
  font-size: 0.85rem;
}
.site-footer .fiw-resources .fiw-label {
  display: block;
  font-weight: 600;
  color: var(--accent);
  margin-bottom: 0.35rem;
}
.site-footer .fiw-resources .fiw-label + ul + .fiw-label { margin-top: 0.9rem; }
.site-footer .fiw-resources ul {
  list-style: none;
  padding: 0;
  margin: 0 0 0.5rem;
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 0.25rem 1rem;
}
.site-footer .fiw-resources li { margin: 0; }
.site-footer .fiw-spacer { height: 1.6rem; }
.site-footer .fiw-banner {
  margin-top: 1.5rem;
  opacity: 0.85;
}
.site-footer .fiw-banner img {
  max-width: min(520px, 80%);
  height: auto;
  display: block;
  margin: 0 auto;
}
.site-footer .fiw-banner:hover { opacity: 1; }
[data-theme="dark"] .site-footer .fiw-banner img {
  /* invert so the dark-on-transparent logo reads on the dark bg */
  filter: invert(0.92) hue-rotate(180deg);
}
@media (max-width: 768px) {
  .site-header h1 { font-size: 2.2rem; }
  .controls-inner { flex-direction: column; align-items: stretch; }
  .controls-right { justify-content: flex-end; }
  .controls select { max-width: 100%; }
  .controls input[type="search"] { width: auto; flex: 1; }
  .range-row .range-track { min-width: 0; }
  .stats-line { font-size: 0.82rem; }
}
@media (max-width: 480px) {
  .site-header h1 { font-size: 1.8rem; }
}
</style>
</head>
<body>

<header class="site-header">
  <h1>Chronicles of the Japanese Empire</h1>
</header>

<div class="controls">
  <div class="controls-inner">
    <select id="yearJump" onchange="jumpToYear(this.value)">
      <option value="">Jump to year&hellip;</option>
__YEAR_OPTIONS__
    </select>
    <input type="search" id="searchBox" placeholder="Search entries…" oninput="_doFilter()">
    <div class="controls-right">
      <span class="entry-count" id="entryCount" data-total="__TOTAL_ENTRIES_RAW__" title="Total entries (or matches / total when filtered)">__TOTAL_ENTRIES__ entries</span>
      <button class="btn" onclick="resetSearch()" title="Clear search">&times;</button>
      <button class="btn" onclick="adjustFont(-1)" title="Decrease font size">A&minus;</button>
      <button class="btn" onclick="adjustFont(1)" title="Increase font size">A+</button>
      <button class="btn" onclick="toggleTheme()" title="Toggle theme">&#9681;</button>
    </div>
  </div>
</div>

<div class="container">

  <div class="year-dist" id="yearDist">
__YEAR_DIST__
    <div class="yd-tooltip" id="ydTooltip"></div>
  </div>

  <div class="range-row">
    <span class="range-label">Event year:</span>
    <span class="range-val" id="rangeMinVal">__MIN_YEAR__</span>
    <div class="range-track">
      <div class="range-bg"></div>
      <div class="range-bar" id="rangeBar"></div>
      <input type="range" id="rangeMin" min="__MIN_YEAR__" max="__MAX_YEAR__" value="__MIN_YEAR__" oninput="onRange()">
      <input type="range" id="rangeMax" min="__MIN_YEAR__" max="__MAX_YEAR__" value="__MAX_YEAR__" oninput="onRange()">
    </div>
    <span class="range-val" id="rangeMaxVal">__MAX_YEAR__</span>
  </div>

  <div class="source-row">
    <span class="source-row-label">Sources:</span>
    __SOURCE_TOGGLES__
  </div>

  <p class="intro">This is not a neutral timeline. It is a chronicle of events in and beyond the Japanese Empire as reported in contemporary English-language publications that largely served, or at least was censored by, the Japanese state: <em>The Japan Year Book</em>, <em>Contemporary Japan</em>, <em>The Japan Magazine</em>, and the <em>Nippon Times Weekly</em>. In some years, these publications included &ldquo;diary&rdquo; or &ldquo;chronicle&rdquo; or other lists of recent events, and they have been reproduced here for the issues in which they were identified. Entries should be read critically, and always alongside other sources. Beyond the descriptions in the events themselves, it is interesting to explore what has been omitted and included here by the authors. Each event&rsquo;s coloured dot marks its publication &mdash; hover over the dot for the specific volume or issue. Open online sources have an extra circle around the dot and you may click on it to be taken to the relevant entry on Internet Archive.</p>

  <p class="intro-caveat">Transcribed from scanned PDFs using AI vision models. A partially automated review showed a small percentage of hallucinations, missing events, and some dates mis-identified, often due to difficult-to-read original text. Similarly, names of people and locations were occasionally mangled in the OCR process. Treat each entry as suggestive until you have corroborated it against the original. See the <a href="hallucination-check.html">hallucination &amp; accuracy report</a> for how these transcriptions were verified.</p>

  <p class="stats-line">__MIN_YEAR__&ndash;__MAX_YEAR__ &nbsp; <a href="timeline.txt" class="download-link" title="Download TXT">TXT</a> <a href="timeline.csv" class="download-link" title="Download CSV (includes Internet Archive links)">CSV</a> <a href="events-full.json" class="download-link" title="Download JSON (full metadata per entry)">JSON</a> <a href="timeline.pdf" class="download-link" title="Download PDF (clickable date links)">PDF</a></p>

  <main id="entries-main" data-events-url="events.json.gz">
    <p class="loader-status" id="loaderStatus">Loading events&hellip;</p>
  </main>
</div>

<button class="back-to-top" id="backToTop" onclick="window.scrollTo({top:0,behavior:'smooth'})" title="Back to top">&uarr;</button>

<footer class="site-footer">
  <p class="fiw-home">Created by Konrad M. Lawson and Claude Code Opus 4.7. A project of <a href="https://www.froginawell.net/frog/" target="_blank" rel="noopener">Frog in a Well</a>. <a href="https://github.com/kmlawson/chronicles-of-japanese-empire" target="_blank" rel="noopener">Source on GitHub</a>.</p>
  <div class="fiw-resources">
    <span class="fiw-label">Linked Tables of Contents</span>
    <ul>
      <li><a href="https://froginawell.net/chinese-literature/" target="_blank" rel="noopener"><em>Chinese Literature</em></a></li>
      <li><a href="https://froginawell.net/frog/sources/primary-source-nuggets/contemporary-japan/" target="_blank" rel="noopener"><em>Contemporary Japan: A Review of Far Eastern Affairs</em></a></li>
      <li><a href="https://froginawell.net/tokyo-gazette/" target="_blank" rel="noopener"><em>Tokyo Gazette</em></a></li>
      <li><a href="https://froginawell.net/indexes/japan-magazine/" target="_blank" rel="noopener"><em>The Japan Magazine</em></a></li>
      <li><a href="https://froginawell.net/azad-hind/" target="_blank" rel="noopener"><em>Azad Hind</em></a></li>
    </ul>
    <span class="fiw-label">Other Frog in a Well Resources</span>
    <ul>
      <li><a href="https://froginawell.net/frog/sources/" target="_blank" rel="noopener">Primary Sources &amp; other resources</a></li>
    </ul>
    <ul class="fiw-spacer" aria-hidden="true"></ul>
  </div>
  <a class="fiw-banner" href="https://www.froginawell.net/frog/" target="_blank" rel="noopener" aria-label="Frog in a Well">
    <img src="frog-in-a-well-banner.png" alt="Frog in a Well">
  </a>
</footer>

<script>
function toggleTheme() {
  var t = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', t);
  localStorage.setItem('jyb-theme', t);
}
(function() {
  var saved = localStorage.getItem('jyb-theme');
  if (saved) document.documentElement.setAttribute('data-theme', saved);
})();

function adjustFont(delta) {
  var root = document.documentElement;
  var current = parseFloat(getComputedStyle(root).getPropertyValue('--font-base')) || 16;
  var next = Math.min(24, Math.max(12, current + delta));
  root.style.setProperty('--font-base', next + 'px');
  // Also set html font-size so that `rem`-based elements (intro paragraphs,
  // chart labels, etc.) scale in lockstep with the event text.
  root.style.fontSize = next + 'px';
  localStorage.setItem('jyb-font', next);
}
(function() {
  var saved = localStorage.getItem('jyb-font');
  if (saved) {
    document.documentElement.style.setProperty('--font-base', saved + 'px');
    document.documentElement.style.fontSize = saved + 'px';
  }
})();

// Measure sticky header height and expose as --header-offset so scroll-margin
// on entries/dividers tracks the actual bar size (changes with font size,
// viewport width, etc.).
function updateHeaderOffset() {
  var h = document.querySelector('.controls');
  if (!h) return;
  var px = h.getBoundingClientRect().height + 12;
  document.documentElement.style.setProperty('--header-offset', px + 'px');
}
window.addEventListener('load', updateHeaderOffset);
window.addEventListener('resize', updateHeaderOffset);

function jumpToYear(id) {
  if (!id) return;
  var el = document.getElementById(id);
  if (!el) return;
  el.scrollIntoView({ behavior: 'smooth', block: 'start' });
  document.getElementById('yearJump').value = '';
}

var _filterTimer;
function _doFilter() {
  clearTimeout(_filterTimer);
  _filterTimer = setTimeout(applyFilters, 250);
}
function resetSearch() {
  document.getElementById('searchBox').value = '';
  applyFilters();
}

function onRange() {
  var minInput = document.getElementById('rangeMin');
  var maxInput = document.getElementById('rangeMax');
  var lo = parseInt(minInput.value);
  var hi = parseInt(maxInput.value);
  if (lo > hi) { var t = lo; lo = hi; hi = t; minInput.value = lo; maxInput.value = hi; }
  document.getElementById('rangeMinVal').textContent = lo;
  document.getElementById('rangeMaxVal').textContent = hi;
  updateRangeBar();
  applyFilters();
}
function updateRangeBar() {
  var minInput = document.getElementById('rangeMin');
  var maxInput = document.getElementById('rangeMax');
  var lo = parseInt(minInput.value), hi = parseInt(maxInput.value);
  var mn = parseInt(minInput.min), mx = parseInt(minInput.max);
  var span = mx - mn || 1;
  var bar = document.getElementById('rangeBar');
  bar.style.left = ((lo - mn) / span * 100) + '%';
  bar.style.width = ((hi - lo) / span * 100) + '%';
}
updateRangeBar();

function activeSources() {
  var set = {};
  var any = false;
  document.querySelectorAll('.source-chk').forEach(function(cb) {
    any = true;
    if (cb.checked) set[cb.value] = true;
  });
  if (!any) return null;
  return set;
}

function applyFilters() {
  var q = (document.getElementById('searchBox').value || '').trim().toLowerCase();
  var lo = parseInt(document.getElementById('rangeMin').value);
  var hi = parseInt(document.getElementById('rangeMax').value);
  if (lo > hi) { var t = lo; lo = hi; hi = t; }
  var entries = document.querySelectorAll('.tl-entry');
  var dividers = document.querySelectorAll('.year-divider');
  var statusEl = document.getElementById('filterStatus');
  var countEl  = document.getElementById('entryCount');
  var count = 0;
  var rangeActive = lo > parseInt(document.getElementById('rangeMin').min) ||
                    hi < parseInt(document.getElementById('rangeMax').max);
  var srcActive = activeSources();
  var srcFilterOn = false;
  if (srcActive) {
    var total = document.querySelectorAll('.source-chk').length;
    var on = document.querySelectorAll('.source-chk:checked').length;
    srcFilterOn = on < total;
    try { localStorage.setItem('jyb-sources', JSON.stringify(srcActive)); } catch (e) {}
  }

  entries.forEach(function(e) {
    var spans = e.querySelectorAll('.tl-text, .tl-sub-item');
    spans.forEach(function(span) {
      if (span._orig) span.innerHTML = span._orig;
      span.classList.remove('filtered-hidden');
    });
  });

  // When searching, tally matching-entry line counts per (year, source)
  // for live bar-graph rescaling.
  var searchCounts = q ? {} : null;
  entries.forEach(function(e) {
    var evYear = parseInt(e.getAttribute('data-year'));
    var src = e.getAttribute('data-source') || '';
    if (srcActive && !srcActive[src]) {
      e.classList.add('filtered-hidden');
      return;
    }
    if (evYear < lo || evYear > hi) {
      e.classList.add('filtered-hidden');
      return;
    }
    var lineCount = parseInt(e.getAttribute('data-lines')) || 1;
    if (!q) {
      e.classList.remove('filtered-hidden');
      count += lineCount;
      return;
    }
    // Count the specific bullets that match `q` (not the whole entry).
    // Date-only match (e.g. searching "1904.02") still counts every line
    // in the entry since the whole date block is a match.
    var dateText = (e.querySelector('.tl-date') || {}).textContent || '';
    var dateMatches = dateText.toLowerCase().indexOf(q) >= 0;
    var spans = e.querySelectorAll('.tl-text, .tl-sub-item');
    var matchingLines = 0;
    var esc = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    var re = new RegExp('(' + esc + ')', 'gi');
    spans.forEach(function(span) {
      var txt = (span.textContent || '').toLowerCase();
      var hit = dateMatches || txt.indexOf(q) >= 0;
      if (hit) {
        matchingLines++;
        if (!span._orig) span._orig = span.innerHTML;
        span.innerHTML = span._orig.replace(re, '<mark class="search-highlight">$1</mark>');
        span.classList.remove('filtered-hidden');
      } else {
        // Hide non-matching sub-items in multi-line entries (single-line
        // .tl-text isn't hidden: it's the whole entry and gets hidden
        // at the entry level below when matchingLines is 0).
        if (span.classList.contains('tl-sub-item')) {
          span.classList.add('filtered-hidden');
        }
      }
    });
    if (matchingLines > 0) {
      e.classList.remove('filtered-hidden');
      count += matchingLines;
      if (!searchCounts[evYear]) searchCounts[evYear] = {};
      searchCounts[evYear][src] = (searchCounts[evYear][src] || 0) + matchingLines;
    } else {
      e.classList.add('filtered-hidden');
    }
  });

  if (!q && srcFilterOn) {
    // No search, but some sources are hidden: keep each visible segment's
    // bake-time height and restack them from the zero baseline upward, so
    // hidden sources don't leave a floating gap under the visible ones.
    rescaleDist(null);  // restore originals first
    reflowOnSourceToggle(srcActive);
  } else {
    rescaleDist(searchCounts);
  }

  // Show/hide year dividers based on whether they have visible entries
  dividers.forEach(function(d) {
    var yr = d.getAttribute('data-year');
    var next = d.nextElementSibling;
    var hasVisible = false;
    while (next && !next.classList.contains('year-divider')) {
      if (next.classList.contains('tl-entry') && !next.classList.contains('filtered-hidden')) {
        hasVisible = true;
        break;
      }
      next = next.nextElementSibling;
    }
    if (hasVisible || (!q && !rangeActive && !srcFilterOn)) {
      d.classList.remove('filtered-hidden');
    } else {
      d.classList.add('filtered-hidden');
    }
  });

  if (countEl) {
    var total = parseInt(countEl.getAttribute('data-total')) || 0;
    var totalStr = total.toLocaleString();
    if (q || rangeActive || srcFilterOn) {
      countEl.textContent = count.toLocaleString() + '/' + totalStr + ' entries';
      countEl.classList.add('filtered');
    } else {
      countEl.textContent = totalStr + ' entries';
      countEl.classList.remove('filtered');
    }
  }
  if (statusEl) {
    // Legacy target kept for compatibility; no longer shown.
    statusEl.style.display = 'none';
  }

  updateYearDist(lo, hi, srcActive);
}

// Cache original segment geometry (set on first call).
function _cacheOriginalSegs() {
  var segs = document.querySelectorAll('#yearDist .yd-seg');
  segs.forEach(function(seg) {
    if (seg.getAttribute('data-orig-y') === null) {
      seg.setAttribute('data-orig-y', seg.getAttribute('y'));
      seg.setAttribute('data-orig-h', seg.getAttribute('height'));
    }
  });
}

// After bake-time heights are restored, reposition visible segments so
// they stack from the zero baseline upward. Keeps each segment's original
// height (so absolute bar sizes match the baked chart) and only removes
// the vertical gap left by toggled-off sources.
function reflowOnSourceToggle(srcActive) {
  var svg = document.querySelector('#yearDist svg');
  if (!svg || !srcActive) return;
  var baseline = parseFloat(svg.getAttribute('data-baseline-y'));
  svg.querySelectorAll('.yd-col').forEach(function(col) {
    var yCursor = baseline;
    // Iterate children in DOM order (baked bottom-to-top stacking order).
    col.querySelectorAll('.yd-seg').forEach(function(seg) {
      var src = seg.getAttribute('data-src') || '';
      var origH = parseFloat(seg.getAttribute('data-orig-h')) || 0;
      if (!srcActive[src] || origH <= 0) {
        seg.setAttribute('height', '0');
        seg.setAttribute('y', baseline.toFixed(2));
        return;
      }
      yCursor -= origH;
      seg.setAttribute('y', yCursor.toFixed(2));
      seg.setAttribute('height', origH.toFixed(2));
    });
  });
}

// Recompute segment heights from `searchCounts` (year -> {src: n}).
// Pass null to restore the original chart.
// Cache the bake-time ticks group HTML the first time we touch it, so
// `rescaleDist` can restore the original y-axis labels when filters clear.
function _cacheOriginalTicks() {
  var grp = document.getElementById('yd-ticks');
  if (grp && grp.getAttribute('data-orig-html') === null) {
    grp.setAttribute('data-orig-html', grp.innerHTML);
  }
}

// Redraw the gridlines + y-tick labels for a given axis top using the
// provided y_for() callback. Pass top=null to restore bake-time ticks.
function _redrawTicks(top, y_for) {
  var grp = document.getElementById('yd-ticks');
  if (!grp) return;
  _cacheOriginalTicks();
  if (top === null) {
    var orig = grp.getAttribute('data-orig-html');
    if (orig !== null) grp.innerHTML = orig;
    return;
  }
  var svg = document.querySelector('#yearDist svg');
  if (!svg) return;
  var padL = parseFloat(svg.getAttribute('data-pad-l'));
  var chartW = parseFloat(svg.getAttribute('data-chart-w'));
  // Pick tick values covering [0, top] inclusive so the tallest bars have
  // a reference line near their peak.
  var candidates = [1, 2, 3, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000, 10000];
  var ticks = candidates.filter(function(v) { return v > 0 && v <= top; });
  // Thin to about 3-4 ticks, always keeping the highest.
  while (ticks.length > 4) {
    // Drop the value closest to another remaining one (ratio-wise),
    // but never drop the last (highest) tick.
    var bestIdx = 1, bestRatio = Infinity;
    for (var i = 1; i < ticks.length - 1; i++) {
      var r = ticks[i] / ticks[i-1];
      if (r < bestRatio) { bestRatio = r; bestIdx = i; }
    }
    ticks.splice(bestIdx, 1);
  }
  var html = '';
  ticks.forEach(function(tv) {
    var gy = y_for(tv);
    html += '<line class="yd-grid-line" x1="' + padL + '" y1="' + gy.toFixed(2)
         + '" x2="' + (padL + chartW) + '" y2="' + gy.toFixed(2) + '"/>';
    html += '<text class="yd-y-tick" x="' + (padL - 6) + '" y="' + (gy + 3).toFixed(2)
         + '" text-anchor="end">' + tv.toLocaleString() + '</text>';
  });
  grp.innerHTML = html;
}

function rescaleDist(searchCounts) {
  var svg = document.querySelector('#yearDist svg');
  if (!svg) return;
  _cacheOriginalSegs();
  var cols = svg.querySelectorAll('.yd-col');
  if (!searchCounts) {
    // Restore originals.
    cols.forEach(function(col) {
      col.querySelectorAll('.yd-seg').forEach(function(seg) {
        seg.setAttribute('y', seg.getAttribute('data-orig-y'));
        seg.setAttribute('height', seg.getAttribute('data-orig-h'));
        // data-count is left as the original bake-time value (read back by tooltip).
        seg.removeAttribute('data-filter-count');
      });
      col.removeAttribute('data-filter-total');
    });
    _redrawTicks(null);
    return;
  }
  // Compute new top = nice ceiling of max filtered total, unless the caller
  // asked to keep the bake-time axis.
  var maxTotal = 0;
  cols.forEach(function(col) {
    var yr = col.getAttribute('data-year');
    var perSrc = searchCounts[yr] || {};
    var t = 0;
    Object.keys(perSrc).forEach(function(s) { t += perSrc[s]; });
    if (t > maxTotal) maxTotal = t;
  });
  if (maxTotal === 0) {
    // No matches: zero out all bars.
    cols.forEach(function(col) {
      col.setAttribute('data-filter-total', '0');
      col.querySelectorAll('.yd-seg').forEach(function(seg) {
        seg.setAttribute('y', svg.getAttribute('data-baseline-y'));
        seg.setAttribute('height', '0');
        seg.setAttribute('data-filter-count', '0');
      });
    });
    return;
  }
  var baseline = parseFloat(svg.getAttribute('data-baseline-y'));
  var chartH = parseFloat(svg.getAttribute('data-chart-h'));
  var scaleExp = parseFloat(svg.getAttribute('data-scale-exp'));
  var lowCompress = parseFloat(svg.getAttribute('data-low-compress'));
  var top = _niceCeiling(maxTotal);
  var topScaled = Math.pow(top, scaleExp);
  var hundredScaled = Math.pow(100, scaleExp);
  // The low-value compression band only makes sense when the chart top is
  // comfortably above 100. When search filters the data down to <=100
  // max, switch to a plain linear scale across [0, top] so a bar for 3
  // events looks like ~3% of the chart, not ~42% as fourth-root would give.
  var useLowBand = top > 100;
  var lowFrac = useLowBand ? (hundredScaled / topScaled) * lowCompress : 0;
  function y_for(v) {
    if (v <= 0) return baseline;
    var frac;
    if (!useLowBand) {
      frac = v / top;  // linear
    } else if (v <= 100) {
      frac = (Math.pow(v, scaleExp) / hundredScaled) * lowFrac;
    } else {
      var rem = (Math.pow(v, scaleExp) - hundredScaled) / (topScaled - hundredScaled);
      frac = lowFrac + rem * (1 - lowFrac);
    }
    return baseline - frac * chartH;
  }
  _redrawTicks(top, y_for);
  cols.forEach(function(col) {
    var yr = col.getAttribute('data-year');
    var perSrc = searchCounts[yr] || {};
    var total = 0;
    Object.keys(perSrc).forEach(function(s) { total += perSrc[s]; });
    col.setAttribute('data-filter-total', total);
    var totalH = total > 0 ? (baseline - y_for(total)) : 0;
    var yCursor = baseline;
    col.querySelectorAll('.yd-seg').forEach(function(seg) {
      var src = seg.getAttribute('data-src');
      var c = perSrc[src] || 0;
      var segH = total > 0 ? totalH * (c / total) : 0;
      yCursor -= segH;
      seg.setAttribute('y', yCursor.toFixed(2));
      seg.setAttribute('height', segH.toFixed(2));
      seg.setAttribute('data-filter-count', c);
    });
  });
}

function _niceCeiling(v) {
  if (v <= 0) return 1;
  var mag = Math.pow(10, Math.floor(Math.log10(v)));
  var steps = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];
  for (var i = 0; i < steps.length; i++) {
    if (v <= steps[i] * mag) return Math.round(steps[i] * mag);
  }
  return Math.round(10 * mag);
}

// Year distribution graph: dim bars outside range / from hidden sources.
function updateYearDist(lo, hi, srcActive) {
  var dist = document.getElementById('yearDist');
  if (!dist) return;
  var cols = dist.querySelectorAll('.yd-col');
  cols.forEach(function(col) {
    var yr = parseInt(col.getAttribute('data-year'));
    if (yr < lo || yr > hi) {
      col.classList.add('yd-dim');
    } else {
      col.classList.remove('yd-dim');
    }
    col.querySelectorAll('.yd-seg').forEach(function(seg) {
      var src = seg.getAttribute('data-src');
      if (srcActive && !srcActive[src]) {
        seg.classList.add('yd-hide');
      } else {
        seg.classList.remove('yd-hide');
      }
    });
  });
}

// Tooltip + click handlers for the distribution graph.
(function() {
  var dist = document.getElementById('yearDist');
  if (!dist) return;
  var tip = document.getElementById('ydTooltip');

  function hideTip() { tip.classList.remove('visible'); }

  function showTip(col, evt) {
    var yr = col.getAttribute('data-year');
    var segs = col.querySelectorAll('.yd-seg');
    if (!segs.length) { hideTip(); return; }
    var total = 0;
    var rows = [];
    segs.forEach(function(seg) {
      if (seg.classList.contains('yd-hide')) return;
      var src = seg.getAttribute('data-src');
      var filt = seg.getAttribute('data-filter-count');
      var c = parseInt(filt !== null ? filt : seg.getAttribute('data-count')) || 0;
      if (c <= 0) return;
      total += c;
      rows.push(
        '<div class="yd-tt-row">'
        + '<span class="yd-tt-dot" style="background:' + (getComputedStyle(seg).fill || '#888') + '"></span>'
        + '<span>' + src + ': <strong>' + c.toLocaleString() + '</strong></span>'
        + '</div>'
      );
    });
    if (total === 0) { hideTip(); return; }
    tip.innerHTML =
      '<span class="yd-tt-year">' + yr + '</span>'
      + '<span class="yd-tt-total">' + total.toLocaleString() + ' event' + (total === 1 ? '' : 's') + '</span>'
      + rows.join('');
    tip.classList.add('visible');
    // Position-fixed tooltip: use viewport coordinates directly.
    var x = evt.clientX + 12;
    var y = evt.clientY + 14;
    var tw = tip.offsetWidth, th = tip.offsetHeight;
    var vw = window.innerWidth, vh = window.innerHeight;
    if (x + tw > vw - 8) x = evt.clientX - tw - 12;
    if (y + th > vh - 8) y = evt.clientY - th - 12;
    if (x < 8) x = 8;
    if (y < 8) y = 8;
    tip.style.left = x + 'px';
    tip.style.top = y + 'px';
  }

  dist.addEventListener('mousemove', function(evt) {
    var col = evt.target.closest('.yd-col');
    if (col) showTip(col, evt); else hideTip();
  });
  dist.addEventListener('mouseleave', hideTip);

  dist.addEventListener('click', function(evt) {
    var col = evt.target.closest('.yd-col');
    if (!col) return;
    var yr = col.getAttribute('data-year');
    // Jump only when the year has events (in either the original bake-time
    // data OR the current search-filtered data).
    var origTotal = parseInt(col.getAttribute('data-total')) || 0;
    var filtTotalAttr = col.getAttribute('data-filter-total');
    var currentTotal = filtTotalAttr !== null ? (parseInt(filtTotalAttr) || 0) : origTotal;
    if (currentTotal === 0) return;
    var target = document.getElementById('year-' + yr);
    if (target) target.scrollIntoView({behavior: 'smooth', block: 'start'});
  });
})();

// Events loader: fetches gzipped events.json, decompresses in the browser,
// renders year-by-year on idle ticks. Produces the exact markup the legacy
// baked-HTML emitted so existing CSS + applyFilters DOM queries still work.
(function() {
  var main = document.getElementById('entries-main');
  var statusEl = document.getElementById('loaderStatus');
  if (!main) return;
  var url = main.getAttribute('data-events-url') || 'events.json.gz';

  function escHtml(s) {
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#x27;');
  }

  function renderEntry(entry, idx, sources, vols) {
    // entry = [date, srcIdx, volIdx, [line, line...]]
    var date = entry[0];
    var src  = sources[entry[1]];
    var vol  = vols[entry[2]];
    var lines = entry[3];
    var id = 'e-' + idx;
    var evy = date.slice(0, 4);
    var url = vol && vol.u ? vol.u : '';
    var book = vol && vol.v ? vol.v : src;
    var tagOpen, tagClose;
    if (url) {
      tagOpen = '<a class="src-tag" data-src="' + escHtml(src) + '" title="' + escHtml(book)
                + '" href="' + escHtml(url) + '" target="_blank" rel="noopener">';
      tagClose = '</a>';
    } else {
      tagOpen = '<span class="src-tag" data-src="' + escHtml(src) + '" title="' + escHtml(book) + '">';
      tagClose = '</span>';
    }
    var tag = tagOpen + '<span class="src-tip">' + escHtml(book) + '</span>' + tagClose;
    var dateLink = '<a class="tl-date" href="#' + id + '" title="Permalink to this entry">'
                 + escHtml(date) + '</a>';
    var nLines = lines.length || 1;
    if (lines.length === 1) {
      var text = lines[0];
      var search = text.toLowerCase().replace(/\s+/g, ' ');
      return '<div class="tl-entry" id="' + id + '" data-year="' + evy + '"'
           + ' data-source="' + escHtml(src) + '" data-lines="' + nLines + '"'
           + ' data-search="' + escHtml(search) + '">'
           + tag + dateLink + ' &mdash; '
           + '<span class="tl-text">' + escHtml(text) + '</span></div>';
    } else {
      var joined = lines.join(' ').toLowerCase().replace(/\s+/g, ' ');
      var subs = lines.map(function(ln) {
        return '<li class="tl-sub-item">' + escHtml(ln) + '</li>';
      }).join('');
      return '<div class="tl-entry tl-multi" id="' + id + '" data-year="' + evy + '"'
           + ' data-source="' + escHtml(src) + '" data-lines="' + nLines + '"'
           + ' data-search="' + escHtml(joined) + '">'
           + tag + dateLink
           + '<ul class="tl-sublist">' + subs + '</ul></div>';
    }
  }

  function restoreSourceToggles() {
    try {
      var saved = JSON.parse(localStorage.getItem('jyb-sources') || 'null');
      if (!saved) return;
      document.querySelectorAll('.source-chk').forEach(function(cb) {
        if (Object.prototype.hasOwnProperty.call(saved, cb.value)) {
          cb.checked = !!saved[cb.value];
        }
      });
    } catch (e) {}
  }

  // Decompress a gzipped ArrayBuffer via the native DecompressionStream API.
  function decompressGzip(buf) {
    var stream = new Response(buf).body.pipeThrough(new DecompressionStream('gzip'));
    return new Response(stream).text();
  }

  function onIdle(fn) {
    if (typeof window.requestIdleCallback === 'function') {
      return window.requestIdleCallback(fn, { timeout: 200 });
    }
    return setTimeout(fn, 0);
  }

  function renderAll(data) {
    var sources = data.sources || [];
    var vols = data.vols || [];
    var entries = data.entries || [];
    // Group by year while preserving the already-sorted order.
    var byYear = []; // [{year, entries:[...]}]
    var currentYear = null;
    var bucket = null;
    for (var i = 0; i < entries.length; i++) {
      var evy = entries[i][0].slice(0, 4);
      if (evy !== currentYear) {
        bucket = { year: evy, entries: [] };
        byYear.push(bucket);
        currentYear = evy;
      }
      bucket.entries.push(i);
    }

    if (statusEl) statusEl.remove();
    var total = entries.length;
    var entryIdx = 0;
    var yearCursor = 0;

    function renderNextYear(deadline) {
      // Budget: use either idle time or a fixed ~10ms chunk.
      var start = performance.now();
      while (yearCursor < byYear.length) {
        var yb = byYear[yearCursor];
        var html = '<div class="year-divider" id="year-' + yb.year + '" data-year="'
                 + yb.year + '">' + yb.year + '</div>';
        var parts = [html];
        for (var j = 0; j < yb.entries.length; j++) {
          entryIdx++;
          parts.push(renderEntry(entries[yb.entries[j]], entryIdx, sources, vols));
        }
        // One innerHTML append per year keeps parse cost down.
        main.insertAdjacentHTML('beforeend', parts.join(''));
        yearCursor++;
        // Yield back if out of idle time.
        if (deadline && typeof deadline.timeRemaining === 'function') {
          if (deadline.timeRemaining() <= 1) break;
        } else if (performance.now() - start > 12) {
          break;
        }
      }
      if (yearCursor < byYear.length) {
        // Re-run filters mid-stream so search/range/source results stay
        // current as more years arrive.
        if (typeof applyFilters === 'function') applyFilters();
        onIdle(renderNextYear);
      } else {
        // All rendered: wire up filter state and run once.
        restoreSourceToggles();
        if (typeof applyFilters === 'function') applyFilters();
      }
    }

    // Render the first chunk synchronously so users see content immediately
    // instead of waiting for the first idle callback.
    renderNextYear();
  }

  function showError(msg) {
    if (statusEl) {
      statusEl.textContent = msg;
      statusEl.style.color = 'var(--accent)';
    }
  }

  fetch(url)
    .then(function(r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.arrayBuffer();
    })
    .then(decompressGzip)
    .then(function(txt) {
      var data = JSON.parse(txt);
      renderAll(data);
    })
    .catch(function(err) {
      // Fall back: try the uncompressed file if the gz path failed.
      var alt = url.replace(/\.gz$/, '');
      if (alt !== url) {
        fetch(alt)
          .then(function(r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.text(); })
          .then(function(txt) { renderAll(JSON.parse(txt)); })
          .catch(function(e2) { showError('Failed to load events: ' + e2.message); });
      } else {
        showError('Failed to load events: ' + err.message);
      }
    });
})();

window.addEventListener('scroll', function() {
  document.getElementById('backToTop').classList.toggle('visible', window.scrollY > 600);
});
</script>
</body>
</html>
"""


def esc(s: str) -> str:
    return html_lib.escape(s, quote=True)


# Maps known source names to their CSS colour variable suffix.
# Unknown sources fall back to --src-other.
SOURCE_VAR_KEY = {
    "Japan Year Book": "jyb",
    "Contemporary Japan": "jc",
    "Japan Magazine": "jm",
    "Nippon Times Weekly": "ntw",
}


def source_css_var(source: str) -> str:
    return f"--src-{SOURCE_VAR_KEY.get(source, 'other')}"


def build_year_dist_svg(
    all_entries: list[dict], sources_seen: list[str], min_y: int, max_y: int
) -> str:
    """Build an SVG of stacked per-year bars coloured by source.

    Uses a fixed pixel coordinate system with preserveAspectRatio="xMidYMid meet"
    so bars and text scale uniformly rather than stretching.
    """
    counts: dict[int, dict[str, int]] = {}
    for e in all_entries:
        y = event_year_of(e["date"])
        counts.setdefault(y, {})
        counts[y][e["source"]] = counts[y].get(e["source"], 0) + len(e["lines"])

    if not counts:
        return ""

    years = list(range(min_y, max_y + 1))
    max_total = max(sum(d.values()) for d in counts.values()) or 1

    # Pixel-based viewBox. Width scales via CSS (width: 100%), height fixed at 240px.
    vb_w = 1200
    vb_h = 240
    pad_l = 40  # y-axis label gutter
    pad_r = 10
    pad_t = 10
    pad_b = 30  # x-axis label gutter

    chart_w = vb_w - pad_l - pad_r
    chart_h = vb_h - pad_t - pad_b
    baseline_y = pad_t + chart_h

    col_w = chart_w / max(len(years), 1)
    gap = col_w * 0.15
    bar_w = col_w - gap

    # Fourth-root scale — stronger compression than sqrt, so short bars grow
    # visibly while tall bars stay in frame. y = v^0.25 / top^0.25 * h.
    import math

    SCALE_EXP = 0.25

    def nice_ceiling(v: float) -> int:
        if v <= 0:
            return 1
        mag = 10 ** math.floor(math.log10(v))
        for m in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
            if v <= m * mag:
                return int(m * mag)
        return int(10 * mag)

    top = nice_ceiling(max_total)

    # Sparse ticks (no top tick — avoids a near-peak label that crowds the
    # tallest bars).
    candidate_ticks = [100, 500, 1000, 2000]
    y_ticks = [t for t in candidate_ticks if t < top]

    top_scaled = top**SCALE_EXP
    # Under a pure fourth-root, 0-100 occupies ~45% of the vertical space for
    # a ~2200 top. We compress that lower band to half its natural height so
    # small counts don't dominate the chart. Values >=100 keep their normal
    # fourth-root spacing from 100 up.
    LOW_COMPRESS = 0.5
    low_frac_raw = (100**SCALE_EXP) / top_scaled  # 0-100 share of height, uncompressed
    low_frac = low_frac_raw * LOW_COMPRESS  # after compression

    def y_for(v: float) -> float:
        if v <= 0:
            return baseline_y
        if v <= 100:
            frac = (v**SCALE_EXP / (100**SCALE_EXP)) * low_frac
        else:
            # Remaining (1 - low_frac) of the height carries values 100..top.
            remainder_raw = (v**SCALE_EXP - 100**SCALE_EXP) / (top_scaled - 100**SCALE_EXP)
            frac = low_frac + remainder_raw * (1 - low_frac)
        return baseline_y - frac * chart_h

    parts: list[str] = [
        f'<svg class="yd-svg" viewBox="0 0 {vb_w} {vb_h}" preserveAspectRatio="xMidYMid meet" '
        f'xmlns="http://www.w3.org/2000/svg" '
        f'data-top="{top}" data-chart-h="{chart_h}" data-baseline-y="{baseline_y}" '
        f'data-scale-exp="{SCALE_EXP}" data-low-compress="{LOW_COMPRESS}" '
        f'data-pad-l="{pad_l}" data-chart-w="{chart_w}" '
        f'aria-label="Events per year by source (scaled)">'
    ]

    # Horizontal gridlines + y-axis tick labels, wrapped in a group so
    # client-side rescaleDist can regenerate them when searching changes
    # the effective axis top.
    parts.append('<g id="yd-ticks">')
    for tv in y_ticks:
        gy = y_for(tv)
        parts.append(
            f'<line class="yd-grid-line" x1="{pad_l}" y1="{gy:.2f}" '
            f'x2="{pad_l + chart_w}" y2="{gy:.2f}"/>'
        )
        parts.append(
            f'<text class="yd-y-tick" x="{pad_l - 6}" y="{gy + 3:.2f}" '
            f'text-anchor="end">{tv:,}</text>'
        )
    parts.append("</g>")

    # Baseline
    parts.append(
        f'<line class="yd-axis-line" x1="{pad_l}" y1="{baseline_y}" '
        f'x2="{pad_l + chart_w}" y2="{baseline_y}"/>'
    )
    # Zero tick label
    parts.append(
        f'<text class="yd-y-tick" x="{pad_l - 6}" y="{baseline_y + 3}" '
        f'text-anchor="end">0</text>'
    )

    # Columns
    for i, y in enumerate(years):
        x = pad_l + i * col_w + gap / 2
        col_counts = counts.get(y, {})
        total = sum(col_counts.values())
        parts.append(
            f'<g class="yd-col" data-year="{y}" data-total="{total}" '
            f'data-x="{x:.2f}" data-bar-w="{bar_w:.2f}">'
        )
        parts.append(
            f'<rect class="yd-hit" x="{x:.2f}" y="{pad_t}" width="{bar_w:.2f}" '
            f'height="{chart_h}" fill="transparent"/>'
        )
        # Always emit one segment per source, even count=0, so JS can resize
        # any of them during live filtering without having to inject new DOM.
        total_h = baseline_y - y_for(total) if total > 0 else 0
        y_cursor = baseline_y
        for src in sources_seen:
            c = col_counts.get(src, 0)
            seg_h = total_h * (c / total) if total > 0 else 0
            y_cursor -= seg_h
            var = source_css_var(src)
            parts.append(
                f'<rect class="yd-seg" data-src="{esc(src)}" data-count="{c}" '
                f'x="{x:.2f}" y="{y_cursor:.2f}" width="{bar_w:.2f}" '
                f'height="{seg_h:.2f}" fill="var({var})"/>'
            )
        parts.append("</g>")

    # Decade ticks along the bottom
    for y in years:
        if y % 10 == 0:
            idx = y - min_y
            tick_x = pad_l + idx * col_w + col_w / 2
            parts.append(
                f'<text class="yd-axis-tick" x="{tick_x:.2f}" y="{vb_h - 10:.2f}" '
                f'text-anchor="middle">{y}</text>'
            )

    parts.append("</svg>")
    return "".join(parts)


def _collect_entries(volumes: list[dict]) -> tuple[list[dict], list[str]]:
    """Flatten and group volume entries. Returns (grouped_entries, sources_seen)."""
    all_entries: list[dict] = []
    sources_seen: list[str] = []
    ia_links = load_ia_links()

    for vol in volumes:
        meta = vol["meta"]
        book = meta.get("book") or f"{meta.get('year', '?')} Japan Year Book"
        source = meta.get("source") or DEFAULT_SOURCE
        if source == "Asahi Annual":
            continue
        if source not in sources_seen:
            sources_seen.append(source)
        stem = str(meta.get("year", ""))
        url = ia_url_for(stem, meta, ia_links) or meta.get("url") or ""
        for e in vol["entries"]:
            clean_lines = [ln.replace("*", "") for ln in e["lines"]]
            all_entries.append(
                {
                    "date": e["date"],
                    "lines": clean_lines,
                    "source": source,
                    "book": book,
                    "url": url,
                }
            )

    all_entries.sort(key=lambda x: (x["date"], x["source"]))
    grouped: list[dict] = []
    for e in all_entries:
        if (
            grouped
            and grouped[-1]["date"] == e["date"]
            and grouped[-1]["source"] == e["source"]
            and grouped[-1]["book"] == e["book"]
        ):
            grouped[-1]["lines"].extend(e["lines"])
        else:
            grouped.append({**e, "lines": list(e["lines"])})
    return grouped, sources_seen


def build_events_json(all_entries: list[dict], sources_seen: list[str]) -> None:
    """Write the compact events.json + events.json.gz that the browser fetches.

    Schema:
      {"sources": [...], "vols": [{"v": book_title, "u": url}, ...],
       "entries": [[date_str, src_idx, vol_idx, [line, line, ...]], ...]}
    """
    src_map: dict[str, int] = {s: i for i, s in enumerate(sources_seen)}
    vols: dict[tuple[str, str], int] = {}
    vol_list: list[dict] = []

    def vol_idx(book: str, url: str) -> int:
        k = (book, url)
        if k not in vols:
            vols[k] = len(vol_list)
            vol_list.append({"v": book, "u": url})
        return vols[k]

    entries_compact: list[list] = [
        [
            e["date"],
            src_map.get(e["source"], 0),
            vol_idx(e["book"], e.get("url", "")),
            e["lines"],
        ]
        for e in all_entries
    ]
    payload = {
        "sources": list(sources_seen),
        "vols": vol_list,
        "entries": entries_compact,
    }
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    OUT_EVENTS_JSON.write_bytes(blob)
    OUT_EVENTS_JSON_GZ.write_bytes(gzip.compress(blob, 9))
    log(
        "INFO",
        f"wrote {OUT_EVENTS_JSON.name} ({len(blob):,} bytes) and "
        f"{OUT_EVENTS_JSON_GZ.name} ({OUT_EVENTS_JSON_GZ.stat().st_size:,} bytes)",
    )


def build_html(volumes: list[dict]) -> None:
    all_entries, sources_seen = _collect_entries(volumes)

    total_entries = sum(len(e["lines"]) or 1 for e in all_entries)
    all_event_years = [event_year_of(e["date"]) for e in all_entries]
    if not all_event_years:
        all_event_years = [1900, 1946]
    min_y = min(all_event_years)
    max_y = max(all_event_years)

    seen_years: list[int] = sorted(set(all_event_years))
    year_options = "\n".join(
        f'      <option value="year-{y}">{y}</option>' for y in seen_years
    )

    source_toggles = "".join(
        f'<label class="source-toggle" data-src="{esc(s)}">'
        f'<input type="checkbox" class="source-chk" value="{esc(s)}" checked onchange="applyFilters()"> '
        f'<span class="source-dot"></span> <span>{esc(s)}</span></label>'
        for s in sources_seen
    )

    year_dist_svg = build_year_dist_svg(all_entries, sources_seen, min_y, max_y)

    out = (
        HTML_TEMPLATE.replace("__YEAR_OPTIONS__", year_options)
        .replace("__SOURCE_TOGGLES__", source_toggles)
        .replace("__YEAR_DIST__", year_dist_svg)
        .replace("__MIN_YEAR__", str(min_y))
        .replace("__MAX_YEAR__", str(max_y))
        .replace("__TOTAL_ENTRIES_RAW__", str(total_entries))
        .replace("__TOTAL_ENTRIES__", f"{total_entries:,}")
    )
    OUT_HTML.write_text(out)
    log(
        "INFO",
        f"wrote {OUT_HTML.name} shell ({total_entries} entries will be fetched client-side)",
    )

    build_events_json(all_entries, sources_seen)


def main() -> None:
    setup_logging()
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--only",
        choices=["html", "txt", "csv", "pdf", "md", "db", "json", "events-full"],
        help="Build just one output",
    )
    args = ap.parse_args()

    console.rule(f"[bold]build_site[/] {datetime.now():%Y-%m-%d %H:%M:%S}")

    volumes = list(iter_volumes())
    if not volumes:
        log("WARNING", "no transcriptions found with entries; writing empty site")

    if args.only in (None, "md"):
        build_master_md(volumes)
    if args.only in (None, "db"):
        build_db(volumes)
    if args.only in (None, "json"):
        build_json(volumes)
    if args.only in (None, "events-full"):
        build_events_full_json(volumes)
    if args.only in (None, "html"):
        build_html(volumes)
    if args.only in (None, "txt"):
        build_txt(volumes)
    if args.only in (None, "csv"):
        build_csv(volumes)
    if args.only in (None, "pdf"):
        build_pdf()

    log("INFO", "build complete")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("[yellow]interrupted[/]")
        sys.exit(130)
