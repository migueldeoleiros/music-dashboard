import importlib
import pkgutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from music_dashboard.editor_auth import editor_auth
from music_dashboard.presentation.api import routes


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    editor_auth()  # load and validate credentials once, before any request is accepted
    yield


app = FastAPI(
    title="Music Dashboard", version="1.0.0", docs_url=None, redoc_url=None, lifespan=lifespan
)

# Each module exports router: adding a module never edits this shared registry.
for module in sorted(pkgutil.iter_modules(routes.__path__), key=lambda item: item.name):
    router_module = importlib.import_module(f"{routes.__name__}.{module.name}")
    if hasattr(router_module, "router"):
        app.include_router(router_module.router)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Never echo submitted values: validation errors may contain private user input.
    return JSONResponse(
        status_code=400,
        content={
            "code": "invalid_request",
            "message": "Invalid request parameters",
            "details": [".".join(str(v) for v in e["loc"]) + ": " + e["msg"] for e in exc.errors()],
        },
    )


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": "invalid_request",
            "message": str(exc.detail),
            "details": [],
        },
    )


@app.middleware("http")
async def private_event_cache_policy(request: Request, call_next: Any) -> Any:
    response = await call_next(request)
    path = request.url.path
    if (
        path == "/api/history"
        or path == "/api/artist-credits"
        or path == "/api/search"
        or path.startswith(("/api/artists/", "/api/genres/", "/api/merges/"))
    ):
        # Includes validation, disabled, not-found and restart responses.
        response.headers["Cache-Control"] = "no-store"
    return response


_original_openapi = app.openapi


def public_openapi() -> dict[str, Any]:
    schema = _original_openapi()
    for path in schema["paths"].values():
        for operation in path.values():
            if isinstance(operation, dict):
                operation.get("responses", {}).pop("422", None)
    # FastAPI's removed 422 response components are not part of the frozen contract.
    for name in ("HTTPValidationError", "ValidationError"):
        schema.get("components", {}).get("schemas", {}).pop(name, None)
    # FastAPI drops null values (exclude_none), so state the explicit null default here.
    schema["components"]["schemas"]["RankedEntity"]["properties"]["image_url"]["default"] = None
    # The commit body is parsed by hand (guard before body), so FastAPI never sees its model.
    from music_dashboard.presentation.api.schemas.merge import MergeCommitRequest

    request_schema = MergeCommitRequest.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    for name, definition in request_schema.pop("$defs", {}).items():
        schema["components"]["schemas"].setdefault(name, definition)
    schema["components"]["schemas"]["MergeCommitRequest"] = request_schema
    from music_dashboard.presentation.api.schemas.merge_items import ItemMergeCommitRequest

    item_schema = ItemMergeCommitRequest.model_json_schema(
        ref_template="#/components/schemas/{model}"
    )
    for name, definition in item_schema.pop("$defs", {}).items():
        schema["components"]["schemas"].setdefault(name, definition)
    schema["components"]["schemas"]["ItemMergeCommitRequest"] = item_schema
    return schema


app.openapi = public_openapi  # type: ignore[method-assign]
