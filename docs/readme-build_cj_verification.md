# CJ visual-verification site

Static site for visually comparing the scanned pages of *Contemporary Japan*
against the working transcription, with an editable right pane that saves
edits back to the source file.

## Quick start

```bash
# 1. Generate / refresh the site (after new -L/-R images or transcription edits)
uv run scripts/build_cj_verification.py

# 2. Run the save-capable HTTP server
uv run scripts/cj_verify_server.py         # defaults to port 8765
# or:
uv run scripts/cj_verify_server.py --port 9000

# 3. Open http://127.0.0.1:8765/
```

The server must be running for the **Save** button to work — without it the
right pane is still fully editable but `POST /api/save` has nowhere to land.
Opening the static `index.html` directly in the browser (`file://…`) will not
save.

## What the two scripts do

### `scripts/build_cj_verification.py`

Builds `contemporary-japan-verification/` as a tree of static pages:

```
contemporary-japan-verification/
├── index.html                       # all 83 issues, card per volume
└── issues/<issue>/
    ├── page-000-L.html, page-000-L.png
    ├── page-000-R.html, page-000-R.png
    ├── page-001-L.html, …
    └── …
```

For each issue under `chronicle-pages/`:

1. Picks **`-L` and `-R` split halves** when both exist (typical for the
   later double-page scans). Falls back to the **full-spread `page-NNN.png`**
   when the splits don't exist.
2. Copies each selected image into the per-issue output folder (no
   sibling-dir `../` references — avoids `file://` security issues).
3. Renders one HTML page per image, with:
   - **Left pane**: the page image, in one of two fit modes (see below).
   - **Right pane**: the issue's full `chronicle-transcripts-clean/<issue>.md`
     as an editable `<textarea>` + **Save** button.
4. Writes the top-level `index.html` with one card per issue listing every
   page.

Idempotent — rerun any time. Existing output files with matching size are
left alone; only changed content is rewritten.

### `scripts/cj_verify_server.py`

Small `http.server` subclass that:

- Serves static files out of `contemporary-japan-verification/`.
- Accepts `POST /api/save` with JSON body `{"stem": "1941.6", "content": "…"}`
  and writes to `chronicle-transcripts-clean/<stem>.md` atomically
  (write-temp, rename).
- Rejects any stem that doesn't already exist as a clean file — the endpoint
  can only overwrite, never create.
- Logs every save to stdout: `[save] 1941.6.md (NN,NNN chars)`.

Binds to `127.0.0.1` only (not network-accessible).

## UI behaviour

### Image fit

Two buttons above the image, state persisted in `localStorage`:

- **Fit pane** (default) — whole page scales to fit both width and height;
  no scrolling.
- **Fit width** — image fills the pane width; scroll vertically to see the
  rest.

### Keyboard

- **← / →** — previous / next page within the current issue. Disabled while
  typing in the textarea so cursor motion works normally.
- **⌘S / Ctrl-S** — save the right pane. Browser's native "save page" prompt
  is intercepted.

### Save flow

The right pane tracks dirty state:

- "unsaved changes" (amber) while the textarea differs from the last-saved
  content.
- "saving…" while the POST is in flight.
- "saved ✓" (green) for two seconds after a successful save, then clears.
- "save failed: …" (red) if the server rejects the write.

`beforeunload` fires a generic browser warning before you navigate away with
unsaved changes.

Per-issue scroll position in the textarea is preserved across page
navigations via `sessionStorage` so you can scan through pages of an issue
without losing your place in the transcription.

## Pipeline after editing

1. Edit the right pane → Save.
2. `uv run scripts/format_chronicles.py` — regenerates
   `transcriptions/cj-<issue>.md` from the edited `chronicle-transcripts-clean/`.
3. `uv run scripts/build_site.py` — rebuilds the public timeline HTML.

## Stopping the server

`Ctrl-C` in the terminal, or:

```bash
pkill -f cj_verify_server
```
