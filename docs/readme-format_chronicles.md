# format_chronicles.py

Converts raw Chronicle of Current Events transcripts into timeline-formatted entries for the build pipeline.

## Usage

```bash
# Process all transcripts and write japan-chronicle.md
uv run scripts/format_chronicles.py

# Show available transcripts and output status
uv run scripts/format_chronicles.py --status
```

## How it works

1. Reads all raw transcripts from `chronicle-transcripts/*.txt`
2. Parses date-event structure (e.g., "April 21 Japanese forces...")
3. Resolves informal dates to full YYYY.MM.DD format using each issue's known date range
4. Writes a single `transcriptions/japan-chronicle.md` with YAML frontmatter

## Output format

The output markdown uses the same format as existing Japan Year Book transcriptions:

```yaml
---
year: japan-chronicle
book: "Contemporary Japan — Chronicle of Current Events"
source: Japan Chronicle
covers: "1941-04 to 1945-03"
status: done
---
```

Entries are in `YYYY.MM.DD — Event description.` format, sorted chronologically.

The `source: Japan Chronicle` field allows `build_site.py` to distinguish these events from "Japan Year Book" events, enabling the color-coded source toggles in the web UI.
