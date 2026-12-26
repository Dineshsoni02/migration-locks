"""The web page: a form, live progress and the report."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as AnyHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from migration_locks import check, view, wording
from migration_locks.errors import InputError
from migration_locks.examples import EXAMPLES
from migration_locks.jobs import Job, Jobs
from migration_locks.samples import USUAL_ROWS
from migration_locks.sandbox import VERSIONS
from migration_locks.sqltext import created_tables, split
from migration_locks.text import as_json

_HERE = Path(__file__).parent
_MOST_BYTES = 1_000_000
_SIZES = (10_000, 100_000, 1_000_000, 10_000_000, 100_000_000, 1_000_000_000)

_HEADERS = {
    # The page shows pasted text, so the browser is told to run nothing but the own files.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@dataclass(frozen=True)
class Input:
    """What is in the form, right or wrong."""

    schema: str = ""
    migration: str = ""
    version: int = VERSIONS[0]
    in_one_transaction: bool = False
    sizes: Mapping[str, int] = field(default_factory=dict)

    def tables(self) -> list[tuple[str, int]]:
        """Return the tables of the schema with their sizes, as far as it can be read."""
        try:
            names = created_tables(self.schema)
        except InputError:
            return list(self.sizes.items())
        return [(name, self.sizes.get(name, USUAL_ROWS)) for name in names]


def create_app(jobs: Jobs | None = None) -> FastAPI:
    jobs = jobs or Jobs()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        jobs.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.middleware("http")(_protect)
    # Other names could be used by a foreign page to reach this server through DNS.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")
    templates = _templates()

    def show_form(request: Request, content: Input, error: str = "", example: str = "") -> Response:
        context = {
            "input": content,
            "error": error,
            "example": example,
            "examples": EXAMPLES,
            "versions": VERSIONS,
            "size_choices": _SIZES,
        }
        return templates.TemplateResponse(
            request, "form.html", context, status_code=422 if error else 200
        )

    def find(job_id: str) -> Job:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, "This check doesn't exist any more. Checks are kept in memory."
            )
        return job

    @app.get("/")
    def form(request: Request, example: str = "", again: str = "") -> Response:
        if job := jobs.get(again):
            return show_form(request, _input_of(job.request))
        for known in EXAMPLES:
            if known.key == example:
                content = Input(
                    known.schema,
                    known.migration,
                    in_one_transaction=known.in_one_transaction,
                    sizes=known.sizes,
                )
                return show_form(request, content, example=example)
        return show_form(request, Input())

    @app.post("/sizes")
    async def sizes(request: Request) -> Response:
        """Update the list of tables while somebody types the schema."""
        context = {"input": await _read_form(request), "size_choices": _SIZES}
        return templates.TemplateResponse(request, "_sizes.html", context)

    @app.post("/checks")
    async def start(request: Request) -> Response:
        content = await _read_form(request)
        if error := _find_error(content):
            return show_form(request, content, error)
        job = jobs.submit(
            check.Request(
                content.schema,
                content.migration,
                content.version,
                dict(content.tables()),
                content.in_one_transaction,
            )
        )
        return RedirectResponse(f"/checks/{job.id}", status_code=303)

    @app.get("/checks/{job_id}.json")
    def as_file(job_id: str) -> Response:
        job = find(job_id)
        if job.report is None:
            raise HTTPException(404, "This check has no report.")
        headers = {"Content-Disposition": 'attachment; filename="migration-locks.json"'}
        return JSONResponse(as_json(job.report), headers=headers)

    @app.get("/checks/{job_id}")
    def show(request: Request, job_id: str) -> Response:
        job = find(job_id)
        name = "report.html" if job.report else "progress.html"
        safer = {way.number: way for way in job.report.safer} if job.report else {}
        context = {"job": job, "ahead": jobs.ahead_of(job), "safer": safer}
        return templates.TemplateResponse(request, name, context)

    @app.get("/checks/{job_id}/progress")
    def progress(request: Request, job_id: str) -> Response:
        job = find(job_id)
        if job.is_finished:
            return Response(headers={"HX-Refresh": "true"})
        context = {"job": job, "ahead": jobs.ahead_of(job)}
        return templates.TemplateResponse(request, "_progress.html", context)

    @app.post("/checks/{job_id}/stop")
    def stop(job_id: str) -> Response:
        find(job_id).stop()
        return RedirectResponse(f"/checks/{job_id}", status_code=303)

    @app.exception_handler(AnyHTTPException)
    async def show_error(request: Request, error: AnyHTTPException) -> Response:
        context = {"message": error.detail}
        return templates.TemplateResponse(
            request, "error.html", context, status_code=error.status_code
        )

    return app


async def _protect(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Refuse requests from other sites and very large ones."""
    if request.method == "POST":
        origin = request.headers.get("origin")
        if origin is not None and urlsplit(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("This request came from another site.", status_code=403)
        if int(request.headers.get("content-length", _MOST_BYTES + 1)) > _MOST_BYTES:
            return PlainTextResponse("The text is too long.", status_code=413)
    response = await call_next(request)
    response.headers.update(_HEADERS)
    if not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


async def _read_form(request: Request) -> Input:
    form = await request.form()
    names, counts = form.getlist("table"), form.getlist("rows")
    version = str(form.get("version", ""))
    return Input(
        schema=str(form.get("schema", "")).replace("\r\n", "\n"),
        migration=str(form.get("migration", "")).replace("\r\n", "\n"),
        version=int(version) if version in map(str, VERSIONS) else VERSIONS[0],
        in_one_transaction="together" in form,
        sizes={
            str(name): int(str(count))
            for name, count in zip(names, counts, strict=False)
            if str(count) in map(str, _SIZES)
        },
    )


def _find_error(content: Input) -> str:
    """Find what can be found without starting a database."""
    if not content.migration.strip():
        return "Paste a migration first."
    try:
        split(content.schema)
    except InputError as error:
        return f"The schema can't be read. {error}"
    try:
        if not split(content.migration):
            return "There is no statement in the migration."
    except InputError as error:
        return f"The migration can't be read. {error}"
    return ""


def _input_of(request: check.Request) -> Input:
    return Input(
        request.schema,
        request.migration,
        request.version,
        request.in_one_transaction,
        request.sizes,
    )


def _templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=_HERE / "templates")
    templates.env.trim_blocks = templates.env.lstrip_blocks = True
    templates.env.globals.update(view=view, wording=wording)
    return templates
