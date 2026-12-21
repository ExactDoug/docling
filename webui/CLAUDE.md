# webui: brief for agents

Status is not tracked here: see `webui/PLAN.md`. Running, options, settings
and the security model are in `webui/README.md`. The repo root's `AGENTS.md` is
upstream docling's guide; it applies to `docling/`, not to this directory.

## What this is

A local web UI around this checkout's Docling source: one FastAPI process
(`app.py`) and one static page (`static/index.html`). It exists only on the
ExactDoug fork and is not meant for upstream.

## Fork rules (this directory is the fork's only addition)

- `gh` defaults to the upstream parent repo. Pass `--repo ExactDoug/docling` to
  every `gh pr` and `gh issue` command, or the web UI lands on upstream.
- Keep every tracked file outside `webui/` identical to upstream (`.worktrees/`
  is excluded through `.git/info/exclude` for that reason). Ask the owner
  before adding a file elsewhere, such as deploy config at the repo root.
- Cite upstream issues in a code span (`docling-project/docling#4489`) so
  GitHub adds no backlink on the upstream issue.
- No CI runs on the fork: upstream's workflows are present but never execute.
  Run the tests below before every PR.
- Merge stacked PRs with merge commits; a squash makes each upper PR re-show
  the lower PR's commits. Merging is the owner's.
- The fork is public. Issues and PRs describe security findings by type and
  file only, and never name internal hosts.

## Architecture

- `JobStore` owns a temporary directory and one worker thread, so conversions
  run one at a time. Converters are cached by `ConvertOptions.pipeline_key()`
  (`CONVERTER_CACHE_SIZE` of them).
- `RequestGuard` is pure ASGI middleware in front of every route: a Host
  allow-list (400), then for unsafe methods an Origin / Sec-Fetch-Site check
  (403). Keep new routes behind it.
- Results are served with `_RESULT_CSP` (no scripts, no network loads) and
  shown in a sandboxed iframe. docling-core's `HTMLDocSerializer` escapes text
  and drops unsafe link schemes (checked 2026-12-19); the CSP is the second
  layer.
- OCR mode "detect" runs `_detect_ocr` before conversion: a page needs OCR when
  its text layer has fewer than `MIN_TEXT_CHARS` characters, or when images
  cover at least `SCAN_IMAGE_COVER` of it and the text layer has fewer than
  `SPARSE_TEXT_CHARS`.

## Gotchas

- pdfium coordinate frames: `PdfPageObject.get_bounds()` and
  `PdfPage.get_bbox()` are in the page's unrotated frame; `get_size()` is the
  rotated visible size. Compare bounds with `get_bbox()`, never `get_size()`.
  A child of a Form XObject reports bounds in the form's space: map them
  through each enclosing `obj.container.get_matrix().on_rect(...)`.
  `obj.container` needs pypdfium2 5.x.
- `run.sh` must work on bash 3.2 (macOS): expand a possibly empty array as
  `${args[@]+"${args[@]}"}`.
- `webui/.venv` belongs to one checkout: it installs that checkout's `docling`
  as editable, so a venv inside a worktree stops working when the worktree is
  removed. Make a fresh one per checkout (`run.sh` does on first run; uv's
  cache keeps that cheap on disk).
- CPU-only torch (`--torch-backend cpu`) keeps the venv near 1.6 GB; the
  default wheels pull CUDA (about 5 GB). Check real disk headroom before
  building an image.
- More threads per stage is slower. The layout, table and OCR models run at
  the same time, so the default is CPU count ÷ `_MODEL_STAGES` (3). Benchmarks
  are in issue #3.
- Port 8766 by default, because another local service holds 8765.

## Tests

The tests need no models (29 tests, about 35 s):

```bash
uv pip install --python webui/.venv pytest
webui/.venv/bin/python -m pytest webui/tests
ruff format --check webui && ruff check webui
```
