"""Web front end: a small authenticated API plus one static page over the same engine.

It runs either on the user's own computer (`faustyna`) or on a server (`faustyna serve`).
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets as random
import socket
import threading
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from factory import FactoryError, publish
from factory import secrets as secret_store
from factory.agent import has_model_access
from factory.engine import MAX_MOCKUP_CHARS, Engine, MissingEnv, Store, data_dir, public_view
from factory.secrets import KEY_HELP, PLATFORM, Secrets, parse_env

log = logging.getLogger("factory")
PAGE = Path(__file__).parent / "static" / "index.html"
MIN_TOKEN_LENGTH = 16
LOCAL_PORT = 4747
LOCAL_PORT_TRIES = 20
ENV_TEXT = Field(default="", max_length=100_000)


class NewProject(BaseModel):
    idea: str = Field(min_length=3, max_length=20_000)
    env: str = ENV_TEXT


class Answers(BaseModel):
    answers: dict[str, str]
    env: str = ENV_TEXT


class Values(BaseModel):
    env: str = ENV_TEXT


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    env: str = ENV_TEXT


class Mockup(BaseModel):
    option: str = Field(max_length=10)
    html: str | None = Field(default=None, max_length=MAX_MOCKUP_CHARS)


class Redesign(BaseModel):
    text: str = Field(default="", max_length=20_000)
    option: str | None = Field(default=None, max_length=10)
    html: str | None = Field(default=None, max_length=MAX_MOCKUP_CHARS)


class Keys(BaseModel):
    values: dict[str, str]


class Resume(BaseModel):
    env: str = ENV_TEXT
    max_usd: float | None = Field(default=None, gt=0, le=1000)


class Runner:
    """Owns the in-memory secrets and the worker threads."""

    def __init__(self, store: Store, workers: int):
        self.engine = Engine(store)
        self.store = store
        self.lock = threading.RLock()
        self.secrets: dict[str, Secrets] = {}
        self.queued: set[str] = set()
        self.pool = ThreadPoolExecutor(max_workers=workers)
        for job in store.all():
            if job["status"] in ("running", "ready"):
                job.update(status="failed", error="Serwer został uruchomiony ponownie. "
                           "Podaj ponownie zmienne środowiskowe i wznów projekt.")
                store.save(job)

    def add_env(self, project_id: str, text: str) -> Secrets:
        secrets = self.secrets.setdefault(project_id, Secrets())
        try:
            secrets.user.update(parse_env(text))
        except ValueError as error:
            raise FactoryError(f"Zmienne środowiskowe: {error}") from None
        return secrets

    def start(self, project_id: str) -> None:
        self.queued.add(project_id)
        self.pool.submit(self._work, project_id)

    def _work(self, project_id: str) -> None:
        with self.lock:
            if project_id not in self.queued:
                return  # cancelled while waiting for a free worker
            self.queued.discard(project_id)
            job = self.store.load(project_id)
        try:
            self.engine.advance(job, self.secrets.setdefault(project_id, Secrets()))
        except Exception:
            log.exception("project %s failed", project_id)
        if job["status"] == "done":
            self.secrets.pop(project_id, None)

    def close(self) -> None:
        """Stop all work so that the process can exit; projects stay resumable."""
        for job in self.store.all():
            if job["status"] in ("running", "ready"):
                self.cancel(job["id"])
        self.pool.shutdown()

    def cancel(self, project_id: str) -> None:
        with self.lock:
            job = self.store.load(project_id)
            if project_id in self.queued:
                self.queued.discard(project_id)
                job.update(status="failed", error="Zatrzymano na życzenie użytkownika.")
                self.store.save(job)
        self.engine.cancel(project_id)


def create_app(
    access_token: str, store: Store | None = None, workers: int = 1, local: bool = False,
) -> FastAPI:
    if len(access_token) < MIN_TOKEN_LENGTH:
        raise FactoryError(f"Ustaw FACTORY_ACCESS_TOKEN (min. {MIN_TOKEN_LENGTH} znaków).")
    runner = Runner(store or Store(), workers)
    app = FastAPI(title="Faustyna", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.runner = runner

    def authorize(request: Request) -> None:
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), f"Bearer {access_token}".encode()):
            raise HTTPException(401, "Nieprawidłowy kod dostępu.")

    def load(project_id: str) -> dict:
        try:
            return runner.store.load(project_id)
        except KeyError:
            raise HTTPException(404, "Nie ma takiego projektu.") from None

    def view(job: dict) -> dict:
        result = public_view(job)
        if job["status"] == "waiting" and job["phase"] in ("approval", "deploy"):
            secrets = runner.secrets.get(job["id"], Secrets())
            result["missing_env"] = runner.engine.missing_env(job, secrets)
        if job["phase"] == "done" and local:
            result["code_path"] = str(runner.store.path(job["id"]) / "repo")
        return result

    @app.exception_handler(FactoryError)
    async def factory_error(_: Request, error: FactoryError):
        body = {"detail": str(error)}
        if isinstance(error, MissingEnv):
            body["missing_env"] = error.names
        return JSONResponse(body, status_code=409)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            # Mockups run in sandboxed frames that inherit this policy; the fonts are for them.
            "default-src 'none'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
            "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def page():
        return FileResponse(PAGE)

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "app": "faustyna"}

    guarded = [Depends(authorize)]

    @app.get("/api/projects", dependencies=guarded)
    def projects():
        def row(job: dict) -> dict:
            title = job["brief"]["title"] if job["brief"] else job["idea"][:120]
            return {"id": job["id"], "title": title, "status": job["status"]}

        return {
            "model_ready": has_model_access(Secrets()),
            "preset": [name for name in PLATFORM if Secrets().platform(name)],
            "local": local,
            "key_help": KEY_HELP,
            "keys_persist": bool(local and secret_store.vault and secret_store.vault.persistent),
            "projects": [row(job) for job in runner.store.all()],
        }

    @app.post("/api/projects", dependencies=guarded, status_code=201)
    def create(body: NewProject):
        try:
            secrets = Secrets(parse_env(body.env))
        except ValueError as error:
            raise FactoryError(f"Zmienne środowiskowe: {error}") from None
        if not has_model_access(secrets):
            raise MissingEnv(["ANTHROPIC_API_KEY"])
        with runner.lock:
            job = runner.engine.create(body.idea, secrets)
            runner.secrets[job["id"]] = secrets
            runner.start(job["id"])
        return view(job)

    @app.get("/api/projects/{project_id}", dependencies=guarded)
    def project(project_id: str):
        return view(load(project_id))

    @app.get("/api/projects/{project_id}/code", dependencies=guarded)
    def code(project_id: str):
        if load(project_id)["phase"] != "done":
            raise HTTPException(409, "Kod będzie dostępny, gdy aplikacja będzie gotowa.")
        return Response(publish.archive(runner.store.path(project_id) / "repo"), media_type="application/zip")

    def act(project_id: str, env: str, action) -> dict:
        with runner.lock:
            job = load(project_id)
            action(job, runner.add_env(project_id, env))
            if job["status"] == "ready":
                runner.start(project_id)
            return view(job)

    @app.post("/api/projects/{project_id}/answers", dependencies=guarded)
    def answer(project_id: str, body: Answers):
        return act(project_id, body.env, lambda job, _: runner.engine.answer(job, body.answers))

    @app.post("/api/projects/{project_id}/approve", dependencies=guarded)
    def approve(project_id: str, body: Values):
        return act(project_id, body.env, runner.engine.approve)

    @app.get("/api/projects/{project_id}/mockups", dependencies=guarded)
    def mockups(project_id: str):
        load(project_id)
        return runner.store.mockups(project_id)

    @app.post("/api/projects/{project_id}/design", dependencies=guarded)
    def design(project_id: str, body: Mockup):
        return act(project_id, "", lambda job, _: runner.engine.choose_design(job, body.option, body.html))

    @app.post("/api/projects/{project_id}/redesign", dependencies=guarded)
    def redesign(project_id: str, body: Redesign):
        return act(project_id, "", lambda job, _: runner.engine.redesign(job, body.text, body.option, body.html))

    @app.post("/api/projects/{project_id}/design/reopen", dependencies=guarded)
    def reopen_design(project_id: str):
        return act(project_id, "", lambda job, _: runner.engine.reopen_design(job))

    @app.post("/api/projects/{project_id}/revise", dependencies=guarded)
    def revise(project_id: str, body: Message):
        return act(project_id, body.env, lambda job, _: runner.engine.revise(job, body.text))

    @app.post("/api/projects/{project_id}/change", dependencies=guarded)
    def change(project_id: str, body: Message):
        return act(project_id, body.env, lambda job, _: runner.engine.change(job, body.text))

    @app.post("/api/projects/{project_id}/supply", dependencies=guarded)
    def supply(project_id: str, body: Values):
        return act(project_id, body.env, runner.engine.supply)

    @app.post("/api/projects/{project_id}/resume", dependencies=guarded)
    def resume(project_id: str, body: Resume):
        return act(project_id, body.env, lambda job, _: runner.engine.resume(job, body.max_usd))

    @app.post("/api/projects/{project_id}/cancel", dependencies=guarded, status_code=204)
    def cancel(project_id: str):
        load(project_id)
        runner.cancel(project_id)

    if local:
        @app.post("/api/keys", dependencies=guarded, status_code=204)
        def keys(body: Keys):
            for name, value in body.values.items():
                if name not in PLATFORM:
                    raise HTTPException(422, "Nieznany klucz.")
                secret_store.vault.set(name, value.strip())

    return app


def serve(host: str, port: int) -> None:
    app = create_app(
        os.environ.get("FACTORY_ACCESS_TOKEN", ""),
        workers=int(os.environ.get("FACTORY_CONCURRENCY", 1)),
    )
    _run(app, host, port)


def _run(app: FastAPI, host: str, port: int, **options) -> None:
    try:
        uvicorn.run(app, host=host, port=port, **options)
    finally:
        app.state.runner.close()


def _local_token() -> str:
    """A stable token, so bookmarks and open tabs survive a restart. Readable by this user only."""
    path = data_dir() / "ui-token"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(random.token_urlsafe(32))
    except FileExistsError:
        pass
    return path.read_text().strip()


def _is_factory(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
            return json.loads(response.read()).get("app") == "faustyna"
    except (OSError, ValueError, AttributeError):
        return False


def _find_port() -> tuple[int, bool]:
    """The first usable port, and whether a factory is already running there."""
    for port in range(LOCAL_PORT, LOCAL_PORT + LOCAL_PORT_TRIES):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)):
                return port, False
        if _is_factory(port):
            return port, True
    raise FactoryError("Brak wolnego portu dla fabryki.")


def open_local() -> None:
    token = _local_token()
    port, running = _find_port()
    # The token travels in the fragment, which browsers do not send or log.
    address = f"http://127.0.0.1:{port}/#token={token}"
    print(f"Faustyna: {address}", flush=True)
    if running:
        webbrowser.open(address)
        return
    secret_store.open_vault()
    app = create_app(token, workers=int(os.environ.get("FACTORY_CONCURRENCY", 1)), local=True)
    threading.Timer(1, webbrowser.open, [address]).start()
    print("Zatrzymanie: Ctrl+C", flush=True)
    _run(app, "127.0.0.1", port, log_level="warning")
