# build_site.py

Builds the **Chronicles of the Japanese Empire** static site and its companion data exports (SQLite, JSON, CSV, TXT, PDF) from a directory of per-volume transcription markdown files.

The script is idempotent — it regenerates every output file from the current contents of `transcriptions/` and `ia-links.yaml`.

## Usage

Run from the repository root:

```bash
uv run scripts/build_site.py
```

Build just one output:

```bash
uv run scripts/build_site.py --only html
uv run scripts/build_site.py --only pdf
```

Valid `--only` choices: `md`, `db`, `json`, `events-full`, `html`, `txt`, `csv`, `pdf`.

When no `--only` flag is given, the steps run in this order: `md` → `db` → `json` → `events-full` → `html` → `txt` → `csv` → `pdf`.

## Dependencies

### Python

The script is designed to be invoked via [`uv`](https://docs.astral.sh/uv/), which resolves dependencies from the project's `pyproject.toml` / lockfile automatically.

Direct imports used:

- `pyyaml` — parsing volume frontmatter and `ia-links.yaml`
- `rich` — console logging

Everything else (`argparse`, `csv`, `gzip`, `html`, `json`, `logging`, `re`, `shutil`, `sqlite3`, `subprocess`, `pathlib`, `datetime`) is standard library.

### External tools (PDF step only)

The PDF step is optional — if the tools below are missing, `build_site.py` logs a warning and skips the PDF, but all other outputs are produced normally.

- `pandoc` — converts `transcription.md` to PDF.
- A LaTeX engine — probed in this order: `xelatex`, `lualatex`, `pdflatex`. If none is found, pandoc's default engine is attempted and will usually fail.

On macOS: `brew install pandoc` and a TeX distribution such as BasicTeX or MacTeX.

## Inputs

Paths are relative to the repository root.

| Path | Required? | Description |
| --- | --- | --- |
| `transcriptions/*.md` | **yes** | One markdown file per source volume (e.g. `1905.md`, `1908-9.md`). Each file has YAML frontmatter and dated entries. Files without entries are silently skipped. |
| `ia-links.yaml` | optional | Maps each volume stem (e.g. `1905`) to an Internet Archive identifier and optional `start:` page. Used to build per-volume `archive.org` links in the CSV and the full-events JSON. Missing file → no IA links are emitted. |
| `frog-in-a-well-banner.png` | needed at serve time | Referenced by the generated `index.html` footer. Not read by the build itself, but must be present alongside `index.html` when the site is served. |

### Transcription file format

Each volume markdown file looks roughly like:

```markdown
---
year: 1907
book: The 1907 Japan Year Book
source: Japan Year Book        # optional; defaults to "Japan Year Book"
covers: 1905–1906              # optional range string
pdf_pages: [123, 456]          # optional; first entry used when ia-links has no explicit start
url: https://...               # optional fallback used when ia-links.yaml has no match
---

1905.08.27 — Single-line event.

1905.09.01
- First line of a multi-line event.
- Second line.
```

Parser rules:

- HTML comments (including multi-line) are stripped before parsing.
- A line matching `YYYY.MM.DD` (optionally prefixed by `-` and optionally followed by `— text`) starts a new entry.
- Sub-bullets (`-` indented under a date) become additional lines of the same entry.
- Any other non-blank line is appended to the most recent entry line (handles wrapped markdown).
- The special source `"Asahi Annual"` is accepted in frontmatter but excluded from all downstream outputs for parity with the live site.

### `ia-links.yaml` format

```yaml
1905:
  identifier: japanyearbook1905
  start: 42         # optional; 0-indexed viewer page
1906:
  identifier: japanyearbook1906
```

URL resolution priority per volume:

1. `links[stem].start` from this file.
2. `meta.pdf_pages[0] - 1` from the frontmatter (1-indexed → 0-indexed).
3. No start — the IA landing page URL is used.

## Outputs

All outputs are written to the repository root and overwrite any existing files.

| File | Produced by step | Description |
| --- | --- | --- |
| `transcription.md` | `md` | Single master markdown, fully chronological across all volumes, with year headings. Used as the pandoc source for the PDF. |
| `timeline.db` | `db` | SQLite database. Schema: `sources`, `volumes`, `entries`, `entry_lines`, with indexes on `date`, `event_year`, `volume_id`, and `source_id`. Deleted and recreated each build. |
| `timeline.json` | `json` | Compact JSON grouped by volume — consumed by the browser to render the timeline. Includes `generated` timestamp, per-source summary counts, and per-volume entries. |
| `events.json` | `html` | Flat per-event JSON used by the site's client-side search/filter. Written by `build_events_json`. |
| `events.json.gz` | `html` | Gzip of `events.json` (level 9). |
| `events-full.json` | `events-full` | Pretty-printed, one-record-per-event JSON with full metadata (source, volume, covers, url, lines). Useful for bulk download / external tools. |
| `events-full.json.gz` | `events-full` | Gzip of `events-full.json` (level 9). |
| `index.html` | `html` | The static site. Self-contained shell that loads `events.json(.gz)` client-side; references `frog-in-a-well-banner.png` in the footer. |
| `timeline.txt` | `txt` | Volume-grouped plain-text export. |
| `timeline.csv` | `csv` | One row per event line: `date, source, volume, url, text`. |
| `timeline.pdf` | `pdf` | Rendered from `transcription.md` via pandoc + LaTeX. Skipped with a warning if the tools aren't available. |
| `transcribe.log` | every run | Rolling INFO/WARNING/ERROR log. Appended to on every run. |

## Exit behaviour

- Missing `transcriptions/` → a warning is logged and an empty site is still written.
- Missing `pandoc` or LaTeX engines → PDF is skipped; every other output is produced.
- `KeyboardInterrupt` is caught and reported; partial outputs on disk are left in place.

## Quick reference

```bash
# full rebuild
uv run scripts/build_site.py

# fast dev loop — skip PDF / TXT / CSV
uv run scripts/build_site.py --only html
uv run scripts/build_site.py --only events-full

# inspect progress
tail -f transcribe.log
```
