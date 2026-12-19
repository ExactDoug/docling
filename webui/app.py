"""Lightweight web UI: upload a PDF, convert it with Docling, get HTML back.

Run it with ``webui/run.sh``. See ``webui/README.md`` for the options.

Conversions are CPU-bound and memory-hungry, so one worker thread runs them
one at a time. Uploaded files and results live in a temporary directory that
is deleted when the server stops.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from docling_core.transforms.serializer.html import (
    HTMLDocSerializer,
    HTMLOutputStyle,
    HTMLParams,
)
from docling_core.transforms.visualizer.layout_visualizer import LayoutVisualizer
from docling_core.types.doc import ImageRefMode
from docling_core.types.doc.document import ContentLayer, DoclingDocument
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from docling.datamodel.accelerator_options import AcceleratorOptions
from docling.datamodel.base_models import ConversionStatus, InputFormat
from docling.datamodel.pipeline_options import (
    OcrAutoOptions,
    PdfPipelineOptions,
    TableFormerMode,
    TableStructureOptions,
)
from docling.datamodel.progress import (
    ConversionProgressEvent,
    EnrichmentProgress,
    PageCompletedProgress,
    PhaseStartedProgress,
)
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling.utils.locks import pypdfium2_lock

logging.basicConfig(
    level=logging.WARNING, format="%(levelname)s: %(name)s: %(message)s"
)
_log = logging.getLogger("docling.webui")
_log.setLevel(logging.INFO)

_STATIC_DIR = Path(__file__).parent / "static"


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    return int(value) if value else default


MAX_UPLOAD_MB = _env_int("DOCLING_WEBUI_MAX_MB", 200)
MAX_PAGES = _env_int("DOCLING_WEBUI_MAX_PAGES", 500)
KEEP_JOBS = _env_int("DOCLING_WEBUI_KEEP_JOBS", 20)
DOCUMENT_TIMEOUT_S = _env_int("DOCLING_WEBUI_TIMEOUT_S", 1800)
# Docling's PDF pipeline runs its layout, table and OCR models at the same time,
# and each model uses `num_threads` threads. Giving each one nearly every core
# oversubscribes the CPU: on a 10-core host, 8 threads per model made a 9-page
# conversion 1.4-1.6x slower than 2-4 threads, with twice the system time and
# identical output (issue #3). So the cores are split across the three models.
_MODEL_STAGES = 3
NUM_THREADS = _env_int(
    "DOCLING_WEBUI_THREADS", max(1, (os.cpu_count() or 4) // _MODEL_STAGES)
)
CONVERTER_CACHE_SIZE = 2
# OCR detection. Counts are non-whitespace characters in a page's text layer.
MIN_TEXT_CHARS = 32  # fewer: the page has no text layer
SPARSE_TEXT_CHARS = 300  # fewer, and mostly image: a scan with stamped text
SCAN_IMAGE_COVER = 0.8  # share of the page that images cover on a scan

# Every served result is a self-contained file: inline styles, data: images.
# This policy blocks scripts and every network load, as a second barrier
# behind the sandboxed iframe that shows the result.
_RESULT_CSP = (
    "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
    "font-src data:; frame-ancestors 'self'"
)


# --- Request guard -----------------------------------------------------------

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _host_name(value: str) -> str | None:
    """The host of a ``host[:port]`` value: lower case, IPv6 without brackets."""
    value = value.strip()
    if value.count(":") > 1 and not value.startswith("["):
        value = f"[{value}]"  # a bare IPv6 address
    try:
        return urlsplit(f"//{value}").hostname
    except ValueError:
        return None


def _allowed_hosts(extra: str) -> frozenset[str] | None:
    """Loopback names plus a comma-separated list; None if it contains ``*``."""
    names = set(_LOOPBACK_HOSTS)
    for item in extra.split(","):
        if item.strip() == "*":
            return None
        if name := _host_name(item):
            names.add(name)
    return frozenset(names)


ALLOWED_HOSTS = _allowed_hosts(os.environ.get("DOCLING_WEBUI_ALLOWED_HOSTS", ""))


def _refusal(method: str, headers: Headers) -> tuple[int, str] | None:
    """Why `RequestGuard` refuses a request, or None to let it through."""
    host = headers.get("host", "")
    if ALLOWED_HOSTS is not None and _host_name(host) not in ALLOWED_HOSTS:
        return 400, (
            "Unknown host name. To serve it, add it to DOCLING_WEBUI_ALLOWED_HOSTS."
        )
    if method in _SAFE_METHODS:
        return None
    site = headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return 403, "Requests from other sites are refused."
    origin = headers.get("origin")
    if origin is not None:
        try:
            origin_host = urlsplit(origin).netloc.lower()
        except ValueError:
            origin_host = None
        if origin_host != host.lower():
            return 403, "Requests from other origins are refused."
    return None


class RequestGuard:
    """Refuses the requests a web page on another site can make a browser send.

    The app has no login, so whoever reaches it can upload and read results.
    Binding to 127.0.0.1 keeps other machines out, but not the browser on
    this one, which other sites can use in two ways:

    - DNS rebinding: a page points its own domain name at 127.0.0.1 and then
      reads the app's answers as if it were the same origin. Its requests
      carry its own name in the Host header, so only the names in
      ALLOWED_HOSTS are served.
    - Cross-site upload: any page can post a form to the app. Browsers tell
      where such a request comes from (Origin, Sec-Fetch-Site), so a request
      that changes state must come from the app's own page. Clients that send
      neither header, such as curl, are not browsers and are let through.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            refusal = _refusal(scope["method"], Headers(scope=scope))
            if refusal is not None:
                status, detail = refusal
                _log.warning(
                    "refused %s %r: %s", scope["method"], scope["path"], detail
                )
                response = JSONResponse({"detail": detail}, status_code=status)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# --- Options -----------------------------------------------------------------


class OutputStyle(str, Enum):
    SINGLE_COLUMN = "single_column"
    SPLIT_PAGE = "split_page"


class OcrMode(str, Enum):
    DETECT = "detect"  # OFF if every page has a text layer, else AUTO
    AUTO = "auto"  # OCR only bitmap areas of the page
    OFF = "off"  # trust the PDF text layer
    FULL_PAGE = "full_page"  # OCR every page, ignore the text layer


class ConvertOptions(BaseModel, frozen=True):
    """What the user picked in the form."""

    output_style: OutputStyle = OutputStyle.SINGLE_COLUMN
    show_layout: bool = False
    ocr: OcrMode = OcrMode.DETECT
    table_mode: TableFormerMode = TableFormerMode.FAST
    images_scale: Annotated[float, Field(ge=1.0, le=4.0)] = 2.0
    formula_enrichment: bool = False
    code_enrichment: bool = False
    include_furniture: bool = False

    def pipeline_key(self) -> tuple[object, ...]:
        """The fields that change the pipeline, so the converter cache key."""
        return (
            self.ocr,
            self.table_mode,
            self.images_scale,
            self.formula_enrichment,
            self.code_enrichment,
            self.output_style is OutputStyle.SPLIT_PAGE,
        )


def _page_scan_reason(page: pdfium.PdfPage) -> str | None:
    """Say why a page needs OCR, or return None when its text layer suffices."""
    textpage = page.get_textpage()
    try:
        chars = sum(1 for c in textpage.get_text_range() if not c.isspace())
    finally:
        textpage.close()
    if chars < MIN_TEXT_CHARS:
        return "has no text layer"
    if chars >= SPARSE_TEXT_CHARS:
        return None
    # A scan can carry a little real text: a Bates number, a header, a
    # watermark. Such a page is mostly image, so OCR still has to read it.
    # Object bounds are in the page's unrotated frame, like get_bbox() (the
    # visible box); get_size() is rotated, so it would clip the wrong sides.
    box_l, box_b, box_r, box_t = page.get_bbox()
    covered = 0.0
    for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]):
        left, bottom, right, top = obj.get_bounds()
        # Inside a Form XObject the bounds are in the form's space: map them
        # through each enclosing form's matrix to reach the page.
        form = obj.container
        while form is not None:
            left, bottom, right, top = form.get_matrix().on_rect(
                left, bottom, right, top
            )
            form = form.container
        covered += max(0.0, min(right, box_r) - max(left, box_l)) * max(
            0.0, min(top, box_t) - max(bottom, box_b)
        )
    area = (box_r - box_l) * (box_t - box_b)
    cover = covered / area if area > 0 else 0.0
    if cover >= SCAN_IMAGE_COVER:
        return (
            f"looks scanned: images cover {min(cover, 1.0):.0%} of it and its "
            f"text layer has only {chars} characters"
        )
    return None


def _detect_ocr(pdf_path: Path) -> tuple[OcrMode, str]:
    """Choose OFF when every page has a usable text layer, else AUTO.

    Docling's auto OCR also runs on born-digital pages: it OCRs every region
    that touches a vector shape, such as a table border (upstream issue
    docling-project/docling#4489). Skipping OCR when the text layer is complete
    avoids that cost. A wrong OFF loses text, a wrong AUTO only costs time, so
    every doubt resolves to AUTO. The check stops at the first page that needs
    OCR.
    """
    try:
        with pypdfium2_lock:
            pdf = pdfium.PdfDocument(pdf_path)
            try:
                n_pages = len(pdf)
                if n_pages == 0:
                    return OcrMode.AUTO, "the PDF has no pages"
                if n_pages > MAX_PAGES:
                    # Docling rejects the file with the page-limit message.
                    return OcrMode.AUTO, "page count is over the limit"
                for index in range(n_pages):
                    page = pdf[index]
                    try:
                        reason = _page_scan_reason(page)
                    finally:
                        page.close()
                    if reason is not None:
                        return OcrMode.AUTO, f"page {index + 1} {reason}"
            finally:
                pdf.close()
    except Exception as exc:  # a pre-check must never fail the job
        _log.warning("text layer check failed for %s", pdf_path, exc_info=True)
        return OcrMode.AUTO, f"text layer check failed: {exc}"
    return OcrMode.OFF, f"all {n_pages} pages have a text layer"


def _build_converter(opts: ConvertOptions) -> DocumentConverter:
    if opts.ocr is OcrMode.DETECT:
        raise ValueError("Resolve OcrMode.DETECT before building a converter.")
    pipeline = PdfPipelineOptions(
        do_ocr=opts.ocr is not OcrMode.OFF,
        ocr_options=OcrAutoOptions(
            force_full_page_ocr=opts.ocr is OcrMode.FULL_PAGE,
        ),
        do_table_structure=True,
        table_structure_options=TableStructureOptions(
            mode=opts.table_mode,
            do_cell_matching=True,
        ),
        do_formula_enrichment=opts.formula_enrichment,
        do_code_enrichment=opts.code_enrichment,
        images_scale=opts.images_scale,
        generate_picture_images=True,
        # Page images are needed only to draw the original page next to the
        # extracted content. At scale 2 they cost ~6 MB of memory per page.
        generate_page_images=opts.output_style is OutputStyle.SPLIT_PAGE,
        document_timeout=DOCUMENT_TIMEOUT_S,
        accelerator_options=AcceleratorOptions(num_threads=NUM_THREADS),
    )
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline)},
    )


def _render_html(doc: DoclingDocument, opts: ConvertOptions) -> str:
    layers = {ContentLayer.BODY}
    if opts.include_furniture:
        layers.add(ContentLayer.FURNITURE)
    split = opts.output_style is OutputStyle.SPLIT_PAGE
    serializer = HTMLDocSerializer(
        doc=doc,
        params=HTMLParams(
            image_mode=ImageRefMode.EMBEDDED,
            output_style=(
                HTMLOutputStyle.SPLIT_PAGE if split else HTMLOutputStyle.SINGLE_COLUMN
            ),
            layers=layers,
        ),
    )
    if split and opts.show_layout:
        visualizer = LayoutVisualizer()
        visualizer.params.show_label = False
        return serializer.serialize(visualizer=visualizer).text
    return serializer.serialize().text


# --- Jobs --------------------------------------------------------------------


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class JobView(BaseModel):
    """What the browser sees of a job."""

    id: str
    filename: str
    options: ConvertOptions
    state: JobState
    phase: str | None = None
    pages_done: int = 0
    pages_total: int | None = None
    queue_position: int | None = None
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None
    status: ConversionStatus | None = None
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    html_bytes: int | None = None
    ocr_used: OcrMode | None = None
    ocr_reason: str | None = None


class Job:
    def __init__(self, job_dir: Path, filename: str, options: ConvertOptions) -> None:
        self.dir = job_dir
        self.view = JobView(
            id=job_dir.name,
            filename=filename,
            options=options,
            state=JobState.QUEUED,
            created_at=time.time(),
        )

    @property
    def pdf_path(self) -> Path:
        return self.dir / "input.pdf"

    @property
    def html_path(self) -> Path:
        return self.dir / "output.html"

    @property
    def json_path(self) -> Path:
        return self.dir / "output.json"

    def on_progress(self, event: ConversionProgressEvent) -> None:
        if isinstance(event, PhaseStartedProgress):
            self.view.phase = event.phase.value
        elif isinstance(event, PageCompletedProgress):
            self.view.pages_done = event.completed_pages
            self.view.pages_total = event.total_pages
        elif isinstance(event, EnrichmentProgress):
            self.view.phase = (
                f"enrich: {event.label} {event.completed_items}/{event.total_items}"
            )


class JobStore:
    """In-memory job index over a temporary directory. One worker thread."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="convert")
        self._converters: OrderedDict[tuple[object, ...], DocumentConverter] = (
            OrderedDict()
        )
        self.ready = threading.Event()
        self.warmup_error: str | None = None

    # Converter cache, used only from the worker thread.
    def _converter(self, opts: ConvertOptions) -> DocumentConverter:
        key = opts.pipeline_key()
        conv = self._converters.pop(key, None)
        if conv is None:
            _log.info("building converter for %s", key)
            conv = _build_converter(opts)
        self._converters[key] = conv
        while len(self._converters) > CONVERTER_CACHE_SIZE:
            self._converters.popitem(last=False)
        return conv

    def warm_up(self) -> None:
        """Download and load the default models before the first upload."""

        def _run() -> None:
            try:
                # Born-digital PDFs are the common case; the OCR pipeline is
                # built when the first scanned PDF arrives.
                opts = ConvertOptions(ocr=OcrMode.OFF)
                self._converter(opts).initialize_pipeline(InputFormat.PDF)
            except Exception as exc:  # report it in the UI, keep serving
                _log.exception("warm-up failed")
                self.warmup_error = f"{type(exc).__name__}: {exc}"
            finally:
                self.ready.set()

        self._executor.submit(_run)

    def new_job_dir(self) -> Path:
        job_dir = self.root / uuid.uuid4().hex
        job_dir.mkdir()
        return job_dir

    def submit(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.view.id] = job
            self._prune()
        self._executor.submit(self._run, job)

    def get(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Unknown or expired job.")
        return job

    def views(self) -> list[JobView]:
        """All jobs, newest first, with fresh queue positions."""
        with self._lock:
            jobs = list(self._jobs.values())
            queued = [j for j in jobs if j.view.state is JobState.QUEUED]
            for pos, j in enumerate(queued):
                j.view.queue_position = pos
        return [j.view for j in reversed(jobs)]

    def _prune(self) -> None:
        finished = [
            jid
            for jid, j in self._jobs.items()
            if j.view.state in (JobState.DONE, JobState.FAILED)
        ]
        for jid in finished[: max(0, len(self._jobs) - KEEP_JOBS)]:
            job = self._jobs.pop(jid)
            shutil.rmtree(job.dir, ignore_errors=True)

    def _run(self, job: Job) -> None:
        view = job.view
        view.state = JobState.RUNNING
        view.queue_position = None
        view.started_at = time.time()
        try:
            opts = view.options
            if opts.ocr is OcrMode.DETECT:
                view.phase = "text layer check"
                started = time.perf_counter()
                resolved, reason = _detect_ocr(job.pdf_path)
                took_ms = (time.perf_counter() - started) * 1000
                view.ocr_reason = f"{reason} ({took_ms:.0f} ms check)"
                opts = opts.model_copy(update={"ocr": resolved})
            view.ocr_used = opts.ocr
            conv = self._converter(opts)
            result = conv.convert(
                job.pdf_path,
                raises_on_error=False,
                max_num_pages=MAX_PAGES,
                max_file_size=MAX_UPLOAD_MB * 1024 * 1024,
                progress_callback=job.on_progress,
            )
            view.status = result.status
            view.warnings = [e.error_message for e in result.errors]
            if result.status not in (
                ConversionStatus.SUCCESS,
                ConversionStatus.PARTIAL_SUCCESS,
            ):
                raise RuntimeError(
                    "; ".join(view.warnings) or f"Conversion {result.status.value}."
                )
            view.phase = "export"
            doc = result.document
            doc.name = Path(view.filename).stem
            job.html_path.write_text(_render_html(doc, opts), encoding="utf-8")
            doc.save_as_json(job.json_path, image_mode=ImageRefMode.EMBEDDED)
            view.html_bytes = job.html_path.stat().st_size
            view.state = JobState.DONE
        except Exception as exc:
            _log.exception("job %s failed", view.id)
            view.error = f"{type(exc).__name__}: {exc}"
            view.state = JobState.FAILED
        finally:
            view.finished_at = time.time()
            # The upload is no longer needed; the results stay for download.
            job.pdf_path.unlink(missing_ok=True)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


# --- App ---------------------------------------------------------------------

_store: JobStore | None = None


def store() -> JobStore:
    if _store is None:
        raise RuntimeError("The app is not started.")
    return _store


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    global _store
    with tempfile.TemporaryDirectory(prefix="docling-webui-") as tmp:
        _store = JobStore(Path(tmp))
        _store.warm_up()
        _log.info("job files in %s; %d threads per model stage", tmp, NUM_THREADS)
        _log.info(
            "serving host names: %s",
            "any (DOCLING_WEBUI_ALLOWED_HOSTS has *)"
            if ALLOWED_HOSTS is None
            else ", ".join(sorted(ALLOWED_HOSTS)),
        )
        try:
            yield
        finally:
            _store.shutdown()
            _store = None


app = FastAPI(title="Docling PDF to HTML", lifespan=lifespan)
app.add_middleware(RequestGuard)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, object]:
    s = store()
    return {
        "ready": s.ready.is_set(),
        "warmup_error": s.warmup_error,
        "max_upload_mb": MAX_UPLOAD_MB,
        "max_pages": MAX_PAGES,
        "threads": NUM_THREADS,
    }


@app.post("/api/jobs", status_code=202)
async def create_job(
    request: Request,
    file: UploadFile,
    output_style: Annotated[OutputStyle, Form()] = OutputStyle.SINGLE_COLUMN,
    show_layout: Annotated[bool, Form()] = False,
    ocr: Annotated[OcrMode, Form()] = OcrMode.DETECT,
    table_mode: Annotated[TableFormerMode, Form()] = TableFormerMode.FAST,
    images_scale: Annotated[float, Form(ge=1.0, le=4.0)] = 2.0,
    formula_enrichment: Annotated[bool, Form()] = False,
    code_enrichment: Annotated[bool, Form()] = False,
    include_furniture: Annotated[bool, Form()] = False,
) -> JobView:
    limit = MAX_UPLOAD_MB * 1024 * 1024
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit + 64 * 1024:
        raise HTTPException(413, f"The file is over {MAX_UPLOAD_MB} MB.")
    s = store()
    options = ConvertOptions(
        output_style=output_style,
        show_layout=show_layout,
        ocr=ocr,
        table_mode=table_mode,
        images_scale=images_scale,
        formula_enrichment=formula_enrichment,
        code_enrichment=code_enrichment,
        include_furniture=include_furniture,
    )
    filename = Path(file.filename or "document.pdf").name
    job = Job(s.new_job_dir(), filename, options)

    # Copy the upload to the job directory with a size limit and a
    # magic-byte check.
    written = 0
    try:
        with job.pdf_path.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                if written == 0 and not chunk.startswith(b"%PDF-"):
                    raise HTTPException(415, "The file is not a PDF.")
                written += len(chunk)
                if written > limit:
                    raise HTTPException(413, f"The file is over {MAX_UPLOAD_MB} MB.")
                out.write(chunk)
        if written == 0:
            raise HTTPException(400, "The file is empty.")
    except HTTPException:
        shutil.rmtree(job.dir, ignore_errors=True)
        raise

    s.submit(job)
    return job.view


@app.get("/api/jobs")
def list_jobs() -> list[JobView]:
    return store().views()


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> JobView:
    s = store()
    s.views()  # refreshes the queue positions
    return s.get(job_id).view


def _result_file(job_id: str, kind: str) -> tuple[Job, Path]:
    job = store().get(job_id)
    if job.view.state is not JobState.DONE:
        raise HTTPException(409, "The job has no result yet.")
    path = job.html_path if kind == "html" else job.json_path
    return job, path


@app.get("/jobs/{job_id}/view")
def view_result(job_id: str) -> FileResponse:
    _, path = _result_file(job_id, "html")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={"Content-Security-Policy": _RESULT_CSP},
    )


@app.get("/jobs/{job_id}/download/{kind}")
def download_result(job_id: str, kind: str) -> FileResponse:
    if kind not in ("html", "json"):
        raise HTTPException(404, "Use html or json.")
    job, path = _result_file(job_id, kind)
    stem = Path(job.view.filename).stem or "document"
    return FileResponse(
        path,
        media_type="text/html" if kind == "html" else "application/json",
        filename=f"{stem}.{kind}",
        headers={"Content-Security-Policy": _RESULT_CSP},
    )
