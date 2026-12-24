"""Single-tree local editor. No service discovery, hardware or arbitrary file routes."""

from __future__ import annotations

import secrets
import socket
import webbrowser
from importlib.resources import files

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .store import ConfigConflict, PersistentConfigStore


def create_app(store: PersistentConfigStore, token: str):
    """Bind one store. Requests cannot select another directory, tree or device."""
    from qulab.cli.agent import parse
    from qulab.cli.config_ops import CONFIG

    if not token:
        raise ValueError("Missing editor token")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    assets = files("qulab.config").joinpath("static")
    routes = {
        "": ("index.html", "text/html"),
        "style.css": ("style.css", "text/css"),
        "app.js": ("app.js", "application/javascript"),
    }

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers.update(
            {
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            }
        )
        return response

    @app.get("/{asset}")
    @app.get("/")
    def page(asset: str = ""):
        if asset not in routes:
            return Response(status_code=404)
        filename, kind = routes[asset]
        return Response(assets.joinpath(filename).read_bytes(), media_type=kind)

    @app.post("/api/{operation}")
    async def invoke(operation: str, request: Request):
        if not secrets.compare_digest(
            request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()
        ):
            return Response(status_code=403)
        if operation not in {"get", "history", "diff", "commit", "rollback"}:
            return Response(status_code=404)
        if operation in {"commit", "rollback"} and store.storage.read_only:
            return JSONResponse({"error": "只读模式"}, status_code=403)
        try:
            args = parse_body(await request.body())
            op = CONFIG["config." + operation]
            model = op.params.model_validate(
                dict(args, root=str(store.storage.base_path), name=store.name)
            )
            # Reuse the store and its connection pool. Never take a path from the request.
            from starlette.concurrency import run_in_threadpool

            result = await run_in_threadpool(call, operation, model)
            return JSONResponse({**result, "read_only": store.storage.read_only})
        except ConfigConflict as exc:
            return JSONResponse(
                {"error": str(exc), "current": exc.actual, "paths": exc.paths}, status_code=409
            )
        except (KeyError, TypeError, ValueError, ValidationError, OverflowError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

    def parse_body(raw):
        if not raw.lstrip().startswith(b"{"):
            raise ValueError("Expected a JSON object")
        args = parse(raw.decode("utf-8"))
        if "root" in args or "name" in args:
            raise ValueError("Fixed configuration")
        return args

    def call(operation, model):
        from qulab.cli.config_ops import apply_to_store

        return apply_to_store(store, operation, model)

    return app


def serve(root, name, *, port=0, read_only=False, open_browser=True):
    """Bind loopback before opening the first tab. Token stays in the URL fragment."""
    import uvicorn

    store = PersistentConfigStore(root, name, read_only)
    token = secrets.token_urlsafe(32)
    app = create_app(store, token)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen()
        address = f"http://127.0.0.1:{sock.getsockname()[1]}/#{token}"
        print(address, flush=True)
        if open_browser:
            webbrowser.open(address)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        server.run(sockets=[sock])
