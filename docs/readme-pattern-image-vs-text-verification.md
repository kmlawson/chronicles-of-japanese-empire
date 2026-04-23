# Pattern: image-vs-text verification page

A two-pane (+ optional raw-LLM side-by-side) HTML layout used whenever we
need to eyeball proposed markdown text against the page images it came
from. Used by:

- `scripts/retranscribe_jm_052.py` → `jm-052-retranscription/index.html`
- `scripts/build_cj_verification.py` → `contemporary-japan-verification/…`
- `scripts/build_manual_verification.py` → `manual-verification/…`

Use this pattern whenever you&rsquo;re asking a human to compare a
text output to scanned source pages. The defaults below are what works;
deviate only with a reason.

## Layout

```
┌──────────────────────────────────────────────────────────────────┐
│ header (sticky): title · subtitle · [Fit pane] [Fit width]       │
├──────────────────────────────┬───────────────────────────────────┤
│                              │  proposed markdown  (top, ~60%)   │
│   source page images         │───────────────────────────────────│
│   (scrollable stack, left)   │  Gemini raw   │   GPT raw         │
│                              │  (bottom, split 50/50)            │
└──────────────────────────────┴───────────────────────────────────┘
```

- **Left pane**: page images stacked vertically with their filenames as
  subheaders. One scroll container.
- **Right pane**: the proposed markdown on top (primary review target);
  below it, the raw per-tool transcriptions side by side for when the
  markdown looks wrong and you need to see which tool caused it.
- **Header** is sticky, thin, and holds the two image-fit toggles.

## Image-fit toggle

Two buttons at the right of the header, state stored in `localStorage`
under a descriptive key (e.g. `cjv-fit-mode`, `retrans-fit-mode`).

- **Fit pane** (default): image&rsquo;s CSS is
  `max-width: 100%; max-height: calc(100vh − <header+padding>); object-fit: contain;`
  so the whole page always fits in view without scrolling.
- **Fit width**: image&rsquo;s CSS is `width: 100%; height: auto;` —
  fills the pane width and scrolls vertically to reveal the rest. Good
  for reading dense columns at native resolution.

Toggle implementation (body class):

```css
body.fit-pane .page-row img { max-width: 100%; max-height: calc(100vh - 7rem);
  width: auto; height: auto; margin: 0 auto; object-fit: contain; }
body.fit-width .page-row img { width: 100%; max-width: 100%; height: auto; }
```

```js
function apply(mode) {
  document.body.classList.remove("fit-pane", "fit-width");
  document.body.classList.add("fit-" + mode);
  document.querySelectorAll(".btn[data-fit]").forEach(b =>
    b.classList.toggle("active", b.getAttribute("data-fit") === mode));
}
apply(localStorage.getItem(KEY) || "pane");
document.querySelectorAll(".btn[data-fit]").forEach(b =>
  b.addEventListener("click", () => {
    const m = b.getAttribute("data-fit");
    localStorage.setItem(KEY, m);
    apply(m);
  })
);
```

## Viewport sizing

- Full-viewport height: `.layout { height: calc(100vh - <header-height>); }`.
- Each column is a flex column (`display: flex; flex-direction: column`)
  with `min-height: 0` so flex children can shrink and scroll inside.
- Long scroll containers must have their own `overflow: auto` **and** the
  parent must have `min-height: 0` or flexbox won&rsquo;t shrink them.

## Responsive behaviour

- Two-column grid at ≥1100px width.
- Single column below 1100px (`.layout { grid-template-columns: 1fr; height: auto; }`).
- Image fit is still respected; in single-column mode the image pane no
  longer constrains height, so Fit-pane uses `max-height: ~80vh` instead
  of the full viewport.

## Image handling

- Copy images into the output folder alongside the HTML so the
  `<img src="page-NNN.png">` reference is a sibling. Avoids
  `file://` cross-directory security issues in browsers.
- Atomic copy pattern: `if dst doesn't exist or size mismatches, copy`.
  Cheap idempotency.
- Lazy-load images with `loading="lazy"` when there are more than a
  handful of them.

## Theme / colours

All these pages share the site palette:

```css
:root {
  --bg: #fbf5e5; --fg: #1a0608; --muted: #7a5440; --accent: #8b1a1a;
  --border: #d9c9a6; --panel: #fffdf5;
  --mono: ui-monospace, SF Mono, Menlo, Consolas, monospace;
}
```

Panels are `--panel` with `1px solid --border`, border-radius `6px`.
Accent red (`--accent`) for headings and active state.

## When to deviate

- Drop the raw-LLM strip when there&rsquo;s only one source of proposed
  text (e.g. `build_cj_verification.py` shows only the editable
  `chronicle-transcripts-clean/<issue>.md` on the right).
- Add a *third* column (source text between image and proposal) when
  verifying a post-hoc correction of an existing file; the old text
  goes in the middle.
- Add prev/next navigation in the header when the page is one of a
  series (issue N of M).
- Add a Save button + dirty tracking when the right pane is editable
  (see `cj-verify-server` pattern).

## Related scripts

- `scripts/retranscribe_jm_052.py` &mdash; generates this page for a
  single JM issue, runs Gemini + GPT, writes draft md.
- `scripts/rebuild_jm_052_html.py` &mdash; regenerates only the HTML
  from cached tool outputs (no API calls).
- `scripts/build_cj_verification.py` &mdash; static variant across
  every CJ issue, editable right pane.
- `scripts/build_manual_verification.py` &mdash; JYB variant, three
  tool columns + full volume transcript.
