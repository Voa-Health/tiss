"""Integra a API HTTP e o endpoint MCP."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from functools import partial
from typing import Any

from fastapi import FastAPI, Request
from fastapi.background import BackgroundTasks
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import RequestResponseEndpoint
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import tiss

from ._context import CURRENT_CONTEXT, CallContext
from ._keys import KEY_PREFIXES, KEYS_URL, LIMITS, authenticate, bearer_key
from ._mcp import create_mcp
from ._oauth import resolve as resolve_oauth
from ._ops import OPS, call
from ._quota import seconds_until_reset
from ._rejection_map_http import register_rejection_map
from ._service import ServiceError, configured
from ._verification import openai_domain_challenge
from ._waitlist import register_waitlist

_logger = logging.getLogger("tiss.server")
_HTTP_SERVICE_UNAVAILABLE = 503
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_UNAUTHORIZED = 401
_HTTP_CONTENT_TOO_LARGE = 413
_DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
_MAX_MCP_BODY_BYTES = 4 * 1024 * 1024
_MCP_PATHS = frozenset({"/mcp", "/mcp/open-data"})
_DISCOVERY_PATHS = frozenset(
    {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc", "/v1/limits"}
)
_INVALID_KEY = {
    "erro": {
        "codigo": "chave_invalida",
        "mensagem": "A chave de acesso é inválida ou foi revogada.",
        "link": KEYS_URL,
    }
}
_KEYS_UNAVAILABLE = {
    "erro": {"codigo": "chaves_indisponiveis", "mensagem": "Validação de chaves indisponível."}
}


class _MCPApp:
    def __init__(self, manager: Any) -> None:
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.manager.handle_request(scope, receive, send)


class _BodyLimit:
    def __init__(self, app: ASGIApp, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.limit
        if scope["method"] == "POST" and scope["path"] in _MCP_PATHS:
            limit = min(limit, _MAX_MCP_BODY_BYTES)
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            part = message.get("body", b"")
            if len(body) + len(part) > limit:
                await _error(
                    _HTTP_CONTENT_TOO_LARGE,
                    "corpo_muito_grande",
                    "Corpo da requisição muito grande.",
                )(scope, receive, send)
                return
            body.extend(part)
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            raw = bytes(body)
            body.clear()
            return {"type": "http.request", "body": raw, "more_body": False}

        await self.app(scope, replay, send)


def _lifespan(*managers: Any) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def run(_: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for manager in managers:
                await stack.enter_async_context(manager.run())
            yield

    return run


def _quiet_external_loggers() -> None:
    prefixes = ("mcp", "uvicorn", "httpx", "httpcore", "h11")
    for name, candidate in logging.Logger.manager.loggerDict.items():
        if isinstance(candidate, logging.Logger) and name.startswith(prefixes):
            candidate.disabled = True
    for name in (
        "mcp",
        "uvicorn",
        "uvicorn.access",
        "uvicorn.error",
        "httpx",
        "httpcore",
        "h11",
    ):
        logging.getLogger(name).disabled = True


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"erro": {"codigo": code, "mensagem": message}},
        status_code=status,
    )


def _query_value(raw: str, schema: dict[str, Any]) -> Any:
    kind = schema.get("type")
    if kind == "integer":
        return int(raw)
    if kind == "number":
        return float(raw)
    if kind == "boolean":
        if raw.lower() not in {"true", "false"}:
            raise ValueError(f"Valor booleano inválido: {raw}")
        return raw.lower() == "true"
    return raw


def _background_tasks(path: str) -> BackgroundTasks | None:
    if path == "/mcp" or path.startswith("/mcp/"):
        return None
    return BackgroundTasks()


def _client_ip(request: Request) -> str:
    # A plataforma de hospedagem sobrescreve este header com o IP de origem.
    forwarded = request.headers.get("x-real-ip")
    return forwarded or (request.client.host if request.client else "")


async def _request_context(request: Request, call_next: Any, *, hosted: bool) -> Any:
    path = request.url.path
    if (path == "/.well-known/openai-apps-challenge" and request.method == "GET") or (
        hosted and request.method in {"GET", "HEAD"} and path in _DISCOVERY_PATHS
    ):
        return await call_next(request)
    header = request.headers.get("authorization")
    status, access = await asyncio.to_thread(authenticate, header, hosted=hosted)
    open_data = path == "/mcp/open-data"
    if open_data and configured() and not bearer_key(header).startswith(KEY_PREFIXES):
        try:
            access = await asyncio.to_thread(resolve_oauth, bearer_key(header))
            status = 200 if access is not None else _HTTP_UNAUTHORIZED
        except ServiceError:
            status = _HTTP_SERVICE_UNAVAILABLE
    if status == _HTTP_UNAUTHORIZED:
        _logger.info("op=auth status=401 ms=0.0")
        headers = None
        backend_url = os.environ.get("TISS_BACKEND_URL")
        if open_data and backend_url:
            metadata = backend_url.rstrip("/") + "/.well-known/oauth-protected-resource/tiss"
            headers = {
                "WWW-Authenticate": f'Bearer resource_metadata="{metadata}", scope="voa:tiss"'
            }
        return JSONResponse(_INVALID_KEY, status_code=status, headers=headers)
    auth_unavailable = status == _HTTP_SERVICE_UNAVAILABLE
    if auth_unavailable and not (hosted and path in _MCP_PATHS):
        _logger.info("op=auth status=503 ms=0.0")
        return JSONResponse(_KEYS_UNAVAILABLE, status_code=status, headers={"Retry-After": "1"})
    telemetry_off = request.headers.get("x-voa-telemetry", "").lower() == "off"
    context_token = CURRENT_CONTEXT.set(
        CallContext(
            telemetry_off=telemetry_off,
            background_tasks=_background_tasks(request.url.path),
            access=access,
            client_ip=_client_ip(request),
            key=bearer_key(header) if access is not None else "",
            hosted=hosted,
            auth_unavailable=auth_unavailable,
        )
    )
    try:
        return await call_next(request)
    finally:
        CURRENT_CONTEXT.reset(context_token)


async def _security_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


async def _input(request: Request, operation: Any) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/xml":
        raw_values = dict(request.query_params)
        properties = operation.input_schema.get("properties", {})
        entrada = {
            key: _query_value(value, properties[key]) if key in properties else value
            for key, value in raw_values.items()
        }
        entrada["xml"] = (await request.body()).decode("utf-8")
        return entrada
    if request.method == "GET":
        raw_values = {**request.path_params, **dict(request.query_params)}
    else:
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return {}
        if not isinstance(body, dict):
            return {"_entrada": body}
        raw_values = body
    properties = operation.input_schema.get("properties", {})
    return {
        key: _query_value(value, properties[key])
        if isinstance(value, str) and key in properties
        else value
        for key, value in raw_values.items()
    }


def _endpoint(operation: Any) -> Any:
    async def handle(request: Request) -> JSONResponse:
        start = time.perf_counter()
        try:
            entrada = await _input(request, operation)
        except (UnicodeDecodeError, ValueError) as exc:
            _logger.info(
                "op=%s status=422 ms=%.1f", operation.name, (time.perf_counter() - start) * 1000
            )
            return _error(422, "entrada_invalida", str(exc))
        context = CURRENT_CONTEXT.get() or CallContext()
        status, result = await asyncio.to_thread(call, operation, entrada, context)
        retry = {_HTTP_SERVICE_UNAVAILABLE: 1, _HTTP_TOO_MANY_REQUESTS: seconds_until_reset()}
        headers = {"Retry-After": str(retry[status])} if status in retry else None
        return JSONResponse(
            result,
            status_code=status,
            headers=headers,
            background=context.background_tasks,
        )

    return handle


def _operation_openapi_extra(operation: Any) -> dict[str, Any]:
    request_body = None
    properties = operation.input_schema.get("properties", {})
    if operation.method != "GET":
        content = {"application/json": {"schema": operation.input_schema}}
        if "xml" in properties:
            content["application/xml"] = {"schema": {"type": "string"}}
        request_body = {
            "required": True,
            "content": content,
        }
    extra: dict[str, Any] = {
        "responses": {
            "200": {
                "description": "Resultado da operação.",
                "content": {"application/json": {"schema": operation.output_schema}},
            },
            "422": {"description": "Entrada inválida."},
        }
    }
    if operation.name in {"rede", "operadora_rede"}:
        extra["responses"]["503"] = {"description": "Rede hospitalar indisponível."}
    if operation.name == "referencia":
        extra["responses"]["503"] = {"description": "Referência D-TISS indisponível."}
    if request_body is not None:
        extra["requestBody"] = request_body
    path_parameters = re.findall(r"\{([^}]+)\}", operation.route)
    parameters = [
        {
            "name": name,
            "in": "path",
            "required": True,
            "schema": properties.get(name, {"type": "string"}),
        }
        for name in path_parameters
    ]
    if operation.method == "GET":
        required = operation.input_schema.get("required", [])
        parameters.extend(
            {
                "name": name,
                "in": "query",
                "required": name in required,
                "schema": schema,
            }
            for name, schema in properties.items()
            if name not in path_parameters
        )
    if parameters:
        extra["parameters"] = parameters
    return extra


def _register_ops(app: FastAPI) -> None:
    for operation in OPS:
        app.add_api_route(
            operation.route,
            _endpoint(operation),
            methods=[operation.method],
            name=operation.name,
            openapi_extra=_operation_openapi_extra(operation),
        )


async def _limits() -> dict[str, Any]:
    _logger.info("op=limits status=200 ms=0.0")
    return LIMITS


def create_app(*, hosted: bool = False) -> FastAPI:
    """Crie a aplicação HTTP e MCP."""
    _quiet_external_loggers()
    mcp_manager, _ = create_mcp()
    open_data_manager, _ = create_mcp(open_data=True)
    app = FastAPI(
        title="tiss",
        description="API HTTP e MCP para documentos TISS.",
        version=tiss.__version__,
        lifespan=_lifespan(mcp_manager, open_data_manager),
    )
    app.middleware("http")(partial(_request_context, hosted=hosted))
    max_body = int(os.environ.get("TISS_MAX_BODY_BYTES", str(_DEFAULT_MAX_BODY_BYTES)))
    if max_body <= 0:
        raise ValueError("TISS_MAX_BODY_BYTES deve ser positivo.")
    app.add_middleware(_BodyLimit, limit=max_body)
    app.middleware("http")(_security_headers)
    _register_ops(app)
    register_waitlist(app)
    register_rejection_map(app)
    app.add_api_route("/v1/limits", _limits, methods=["GET"], name="limits")
    app.router.routes.append(Route("/mcp", _MCPApp(mcp_manager), methods=["GET", "POST", "DELETE"]))
    app.router.routes.append(
        Route("/mcp/open-data", _MCPApp(open_data_manager), methods=["GET", "POST", "DELETE"])
    )
    app.router.routes.append(
        Route(
            "/.well-known/openai-apps-challenge",
            openai_domain_challenge,
            methods=["GET"],
        )
    )
    return app


__all__ = ["create_app"]
