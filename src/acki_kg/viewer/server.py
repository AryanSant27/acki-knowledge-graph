"""The viewer web app (Starlette) and ``acki view`` runner."""
from __future__ import annotations

import html
import json
import logging
import secrets
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Awaitable, Callable
from functools import wraps
from importlib import resources
from pathlib import Path
from typing import Any

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .. import review_actions
from ..config import Settings
from ..project import resolve_project
from ..retrieval import Retrieval
from ..store import Store
from . import api
from .security import IdleMonitor, SecurityMiddleware, csrf_token

log = logging.getLogger(__name__)

MAX_BODY = 64 * 1024
STATIC_TYPES = {
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    "cytoscape.min.js": "text/javascript; charset=utf-8",
}
STATUS_FOR = {"ok": 200, "not_found": 404, "wrong_project": 404, "refused": 409, "conflict": 409}


class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(code)
        self.status, self.code, self.message = status, code, message


def _error_response(exc: HttpError) -> Response:
    body: dict[str, Any] = {"error": exc.code}
    if exc.message:
        body["message"] = exc.message
    return JSONResponse(body, status_code=exc.status)


def _guard(fn: Callable[[Request], Response]) -> Callable[[Request], Response]:
    @wraps(fn)
    def inner(request: Request) -> Response:
        try:
            return fn(request)
        except HttpError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001 - the boundary: no trace, path or record text leaves the server
            log.error("viewer handler failed: %s", type(exc).__name__)
            return JSONResponse({"error": "internal_error"}, status_code=500)

    return inner


def _guard_async(fn: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
    @wraps(fn)
    async def inner(request: Request) -> Response:
        try:
            return await fn(request)
        except HttpError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            log.error("viewer handler failed: %s", type(exc).__name__)
            return JSONResponse({"error": "internal_error"}, status_code=500)

    return inner


def _static_text(name: str) -> str | None:
    try:
        return resources.files("acki_kg.viewer").joinpath("static", name).read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None


def create_app(db_path: Path, *, token: str, port: int, monitor: IdleMonitor,
               initial_project_id: str | None) -> Starlette:
    db_path = Path(db_path)
    csrf = csrf_token(token)

    def known_project(store: Store, project: str | None) -> str:
        if not project:
            raise HttpError(400, "bad_request", "project is required")
        known = {p.project_id for p in store.list_projects()} | set(store.project_ids_with_nodes())
        if project not in known:
            raise HttpError(404, "not_found", "unknown project")
        return project

    def read(request: Request, work: Callable[[Store, str], Any]) -> Response:
        store = Store(db_path)
        try:
            project = known_project(store, request.query_params.get("project"))
            out = work(store, project)
            if out is None:
                raise HttpError(404, "not_found", "not found")
            return JSONResponse(out)
        finally:
            store.close()

    @_guard
    def index(request: Request) -> Response:
        page = _static_text("index.html")
        if page is None:
            raise HttpError(404, "not_found")
        page = page.replace("__ACKI_CSRF__", csrf).replace("__ACKI_PROJECT__", html.escape(initial_project_id or ""))
        return HTMLResponse(page)

    @_guard
    def static(request: Request) -> Response:
        name = request.path_params["name"]
        text = _static_text(name) if name in STATIC_TYPES else None
        if text is None:
            raise HttpError(404, "not_found")
        return Response(text, media_type=STATIC_TYPES[name])

    @_guard
    def projects(request: Request) -> Response:
        store = Store(db_path)
        try:
            return JSONResponse(api.projects_payload(store))
        finally:
            store.close()

    @_guard
    def graph(request: Request) -> Response:
        flt = request.query_params.get("filter", "pending")
        history = request.query_params.get("history", "0")
        if flt not in ("pending", "all") or history not in ("0", "1"):
            raise HttpError(400, "bad_request", "bad filter or history value")
        return read(request, lambda s, p: api.graph_payload(s, p, filter=flt, history=history == "1"))  # type: ignore[arg-type]

    @_guard
    def record(request: Request) -> Response:
        rid = request.path_params["rid"]
        return read(request, lambda s, p: api.record_payload(s, Retrieval(s), p, rid))

    @_guard
    def edge(request: Request) -> Response:
        eid = request.path_params["eid"]
        return read(request, lambda s, p: api.edge_payload(s, p, eid))

    @_guard
    def path(request: Request) -> Response:
        kind = request.query_params.get("kind", "")
        rid = request.query_params.get("record", "")
        if kind not in ("why", "history", "affecting") or not rid:
            raise HttpError(400, "bad_request", "kind and record are required")
        return read(request, lambda s, p: api.path_payload(s, Retrieval(s), p, rid, kind))  # type: ignore[arg-type]

    @_guard
    def search(request: Request) -> Response:
        q = request.query_params.get("q", "")
        return read(request, lambda s, p: api.search_payload(s, p, q))

    async def body_json(request: Request) -> dict[str, Any]:
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_BODY:
            raise HttpError(413, "too_large")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HttpError(413, "too_large")
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HttpError(400, "bad_request", "body must be JSON") from None
        if not isinstance(data, dict):
            raise HttpError(400, "bad_request", "body must be a JSON object")
        return data

    def run_action(data: dict[str, Any], kind: str, rid: str, action: str) -> Response:
        store = Store(db_path)
        try:
            project = known_project(store, data.get("project") if isinstance(data.get("project"), str) else None)
            actor = "human:web"
            if kind == "match":
                mfn = {"confirm": review_actions.confirm_match, "reject": review_actions.reject_match}.get(action)
                if mfn is None:
                    raise HttpError(404, "not_found")
                result = mfn(store, project, rid, actor=actor)
            elif kind == "record":
                if action == "edit":
                    title, body = data.get("title"), data.get("body")
                    if not all(v is None or isinstance(v, str) for v in (title, body)):
                        raise HttpError(400, "bad_request", "title and body must be text")
                    result = review_actions.edit_node(store, project, rid, title, body, actor=actor)
                else:
                    fn = {"approve": review_actions.approve_node, "reject": review_actions.reject_node,
                          "validate": review_actions.validate_node, "unmerge": review_actions.unmerge}.get(action)
                    if fn is None:
                        raise HttpError(404, "not_found")
                    result = fn(store, project, rid, actor=actor)
            else:
                efn = {"approve": review_actions.approve_edge, "reject": review_actions.reject_edge,
                       "confirm-supersession": review_actions.confirm_supersession}.get(action)
                if efn is None:
                    raise HttpError(404, "not_found")
                result = efn(store, project, rid, actor=actor)
        finally:
            store.close()
        if result.ok:
            return JSONResponse({"ok": True, "message": result.message})
        return JSONResponse({"error": result.code, "message": result.message}, status_code=STATUS_FOR[result.code])

    @_guard_async
    async def act(request: Request) -> Response:
        data = await body_json(request)
        kind = request.url.path.split("/")[2]  # the routes allow only record, edge and match
        rid, action = request.path_params["rid"], request.path_params["action"]
        return await anyio.to_thread.run_sync(run_action, data, kind, rid, action)

    routes = [
        Route("/", index),
        Route("/static/{name}", static),
        Route("/api/projects", projects),
        Route("/api/graph", graph),
        Route("/api/record/{rid}", record),
        Route("/api/edge/{eid}", edge),
        Route("/api/path", path),
        Route("/api/search", search),
        Route("/api/record/{rid}/{action}", act, methods=["POST"]),
        Route("/api/edge/{rid}/{action}", act, methods=["POST"]),
        Route("/api/match/{rid}/{action}", act, methods=["POST"]),
    ]
    return Starlette(routes=routes, middleware=[
        Middleware(SecurityMiddleware, token=token, port=port, monitor=monitor)])


# ---- running --------------------------------------------------------------------------

def pick_free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def choose_initial_project(store: Store, cwd_project_id: str) -> str | None:
    """The cwd project if it has records, else the most recently active project, else the cwd
    project (the page then shows its empty state)."""
    if cwd_project_id in set(store.project_ids_with_nodes()):
        return cwd_project_id
    return store.latest_active_project_id() or cwd_project_id


def _port_in_use(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def run_view(settings: Settings, *, port: int | None, open_browser: bool, idle_timeout_min: int) -> int:
    if port is not None and _port_in_use(port):
        print(f"acki view: port {port} is in use; pick another with --port or omit it", file=sys.stderr)
        return 1
    port = port or pick_free_port()
    db_path = Path(settings.db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    cwd_project = resolve_project(Path.cwd())
    with Store(db_path) as store:
        store.upsert_project(cwd_project.project_id, cwd_project.name, str(cwd_project.root))
        initial = choose_initial_project(store, cwd_project.project_id)
    token = secrets.token_urlsafe(32)
    monitor = IdleMonitor(max(0, idle_timeout_min) * 60)
    app = create_app(db_path, token=token, port=port, monitor=monitor, initial_project_id=initial)
    url = f"http://127.0.0.1:{port}/?t={token}"
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    srv = uvicorn.Server(config)
    print(f"acki viewer: {url}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)

    def watch_idle() -> None:
        while not srv.should_exit:
            time.sleep(1)
            if monitor.expired():
                print("acki viewer: stopped after being idle", flush=True)
                srv.should_exit = True

    def open_when_ready() -> None:
        for _ in range(100):
            if srv.started:
                webbrowser.open(url)
                return
            time.sleep(0.1)

    if monitor.timeout_s > 0:
        threading.Thread(target=watch_idle, daemon=True).start()
    if open_browser:
        threading.Thread(target=open_when_ready, daemon=True).start()
    try:
        srv.run()
    except KeyboardInterrupt:
        pass
    return 0
