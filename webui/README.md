# Docling PDF to HTML web UI

A small local web page around this repository's Docling source. Upload a PDF,
Docling converts it with its layout, table and OCR models, and the page shows
the HTML result and offers it for download, together with the lossless
`DoclingDocument` JSON.

## Run it

```bash
webui/run.sh                  # http://127.0.0.1:8766
webui/run.sh --port 9000      # another port
DOCLING_WEBUI_ALLOWED_HOSTS=mybox.lan,192.168.1.5 \
  webui/run.sh --host 0.0.0.0 # reachable from the LAN (no authentication!)
```

From another machine, open the page by a name or address listed in
`DOCLING_WEBUI_ALLOWED_HOSTS` (see [Security](#security)). A specific address
given with `--host` is added to the list for you.

The first run creates `webui/.venv` (about 1.6 GB). It installs this
repository's `docling` as an editable package, so local changes to `docling/`
take effect on the next server start. It installs a CPU-only `torch`; set
`DOCLING_WEBUI_TORCH=auto` before the first run to let `uv` choose a GPU build.
The server then downloads the layout, table and OCR models (about 0.5 GB) into
the Hugging Face cache. The status pill shows "Ready" when they are loaded.

## Output views

| View | What you get |
|---|---|
| Document (reflowed HTML) | One HTML file in reading order: headings, paragraphs, lists with their original markers, tables with row and column spans and header cells, figures as embedded PNG images with captions, links. |
| Side by side with the PDF pages | For each page, the rendered PDF page on the left and the extracted HTML on the right. Optionally with the detected layout boxes drawn on the page. Use it to check the conversion. |

Both views are self-contained files: images are embedded as `data:` URIs.

Docling's HTML is structural, not positional. It keeps the document's
semantics and reading order, but it does not place text at the original page
coordinates, keep fonts, or keep multi-column flow. Use the side-by-side view
when you need to compare with the original page.

## Options

| Option | Effect |
|---|---|
| OCR: Detect | The default. Before conversion the server checks each page with pypdfium2 (about 30 ms a page). A page needs OCR when its text layer has fewer than 32 non-whitespace characters, or when images cover at least 80% of it and its text layer has fewer than 300 (a scan with a stamped Bates number, header or watermark). If no page needs OCR, OCR is off; otherwise it runs on bitmap areas. The job shows which mode it chose and why. Trade-offs: in a born-digital PDF, text inside embedded raster images (screenshots, scanned figures) is not read, and these pages are read as born-digital: a scan whose stamped or invisible text layer has 300 or more characters, a scan with wide margins where images cover less than 80% of the page, and a page whose text layer is broken (fonts that map glyphs to junk characters). The job card shows the reason; pick "Bitmap areas" or "Full page" for those. |
| OCR: Bitmap areas of every page | Docling's auto OCR: OCR runs on bitmap areas and the text layer is used for the rest. On born-digital PDFs it also OCRs regions that touch vector shapes such as table borders, which is slow (upstream issue `docling-project/docling#4489`). |
| OCR: Off | Use only the PDF text layer. Faster. Scanned pages come out empty. |
| OCR: Full page | OCR every page and ignore the text layer. For scanned PDFs or broken text layers. |
| Tables: Fast | TableFormer fast mode, the default. About twice as fast as Accurate. |
| Tables: Accurate | TableFormer accurate mode. Better on headers that span several lines or columns; worse on some row groups. See issue #2 for the comparison. |
| Image resolution | `images_scale` for figures and page images. 2 is sharp on most screens. |
| Keep page headers and footers | Include the furniture content layer in the HTML. |
| Formulas to MathML | Run the code and formula model, then write formulas as MathML. Extra model download; slow on CPU. |
| Code blocks | Run the same model on code blocks. |

## Limits and settings

Set these environment variables before you start the server.

| Variable | Default | Meaning |
|---|---|---|
| `DOCLING_WEBUI_MAX_MB` | 200 | Largest upload in MB. |
| `DOCLING_WEBUI_MAX_PAGES` | 500 | Largest page count. |
| `DOCLING_WEBUI_TIMEOUT_S` | 1800 | Docling `document_timeout` per document. |
| `DOCLING_WEBUI_THREADS` | CPU count ÷ 3 | Threads for each model stage. The layout, table and OCR models run at the same time, so each gets a third of the cores. More is slower: 8 threads per stage on 10 cores was 1.4–1.6× slower than 2–4 (issue #3). |
| `DOCLING_WEBUI_KEEP_JOBS` | 20 | Finished jobs kept for download. |
| `DOCLING_WEBUI_ALLOWED_HOSTS` | (none) | More host names to serve, comma-separated, besides `127.0.0.1`, `localhost` and `::1`. `*` serves any name. |

One worker converts one PDF at a time; other uploads wait in a queue. The
server keeps uploads and results in a temporary directory and deletes it when
it stops. On a 10-core CPU with the defaults, a 9-page paper with five tables
takes about 60 seconds (about 7 seconds a page).

## Security

- The server binds to `127.0.0.1` by default and has no authentication.
- Binding to `127.0.0.1` does not keep out the browser on the same machine, so
  the server also refuses what another web site can make that browser send:
  - Requests whose `Host` header is not `127.0.0.1`, `localhost`, `::1` or a
    name in `DOCLING_WEBUI_ALLOWED_HOSTS` get a 400. This stops DNS rebinding,
    where a page points its own domain name at your machine to read the
    results.
  - Uploads whose `Origin` or `Sec-Fetch-Site` header shows another origin get
    a 403. Clients that send neither header, such as `curl`, are not browsers
    and are let through.

  Behind a reverse proxy, pass the original `Host` header on to the app and
  list the public name in `DOCLING_WEBUI_ALLOWED_HOSTS`.
- It accepts only files that start with `%PDF-` and enforces the size and page
  limits above.
- The result is shown in an `<iframe sandbox>` and served with a
  `Content-Security-Policy` that blocks scripts and all network loads.

## Tests

The tests need no models.

```bash
uv pip install --python webui/.venv pytest
webui/.venv/bin/python -m pytest webui/tests
```
