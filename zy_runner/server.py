"""HTTP server that wraps a user function for invocation."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sys
import time
import traceback
from typing import Any, Callable

import msgpack

# ── Constants ─────────────────────────────────────────────────────────────────

CONTENT_TYPE_JSON = "application/json"
CONTENT_TYPE_MSGPACK = "application/x-msgpack"

# ── Function loader ───────────────────────────────────────────────────────────


def load_user_function(module_name: str, func_name: str) -> Callable[..., Any]:
    """Import the user's module and return the target callable."""
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        print(f"ERROR: Cannot import module '{module_name}': {exc}", file=sys.stderr)
        sys.exit(1)

    fn = getattr(module, func_name, None)
    if fn is None:
        print(
            f"ERROR: Module '{module_name}' has no attribute '{func_name}'",
            file=sys.stderr,
        )
        sys.exit(1)

    if not callable(fn):
        print(
            f"ERROR: '{module_name}:{func_name}' is not callable",
            file=sys.stderr,
        )
        sys.exit(1)

    return fn


# ── ASGI application ─────────────────────────────────────────────────────────


def create_app(user_fn: Callable[..., Any]) -> Callable[..., Any]:
    """Create a minimal ASGI application wrapping the user function."""
    is_async = asyncio.iscoroutinefunction(user_fn)
    is_generator = inspect.isgeneratorfunction(user_fn) or inspect.isasyncgenfunction(user_fn)
    is_async_gen = inspect.isasyncgenfunction(user_fn)

    async def app(scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            return

        method = scope.get("method", "GET")
        path = scope.get("path", "/")

        if path == "/health" and method == "GET":
            await _send_json(send, 200, {"status": "ok"})
            return

        if path == "/invoke" and method == "POST":
            body = await _read_body(receive)
            content_type = _get_header(scope, b"content-type", CONTENT_TYPE_JSON)
            payload = _deserialize(body, content_type)
            await _handle_invoke(send, user_fn, payload, is_async)
            return

        if path == "/invoke/stream" and method == "POST":
            if not is_generator:
                await _send_json(send, 400, {
                    "error": {"code": "not_streamable", "message": "Function is not a generator"}
                })
                return
            body = await _read_body(receive)
            content_type = _get_header(scope, b"content-type", CONTENT_TYPE_JSON)
            payload = _deserialize(body, content_type)
            await _handle_stream(send, user_fn, payload, is_async_gen)
            return

        await _send_json(send, 404, {"error": {"code": "not_found", "message": "Not found"}})

    return app


# ── Invoke handlers ───────────────────────────────────────────────────────────


async def _handle_invoke(
    send: Callable,
    user_fn: Callable[..., Any],
    payload: Any,
    is_async: bool,
) -> None:
    start = time.monotonic()
    try:
        if is_async:
            result = await user_fn(payload)
        else:
            result = await asyncio.to_thread(user_fn, payload)

        duration_ms = (time.monotonic() - start) * 1000
        await _send_json(send, 200, {
            "result": result,
            "duration_ms": round(duration_ms, 2),
        })
    except Exception:
        duration_ms = (time.monotonic() - start) * 1000
        await _send_json(send, 500, {
            "error": {
                "code": "invocation_error",
                "message": traceback.format_exc(),
            },
            "duration_ms": round(duration_ms, 2),
        })


async def _handle_stream(
    send: Callable,
    user_fn: Callable[..., Any],
    payload: Any,
    is_async_gen: bool,
) -> None:
    """Stream results as Server-Sent Events."""
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [
            [b"content-type", b"text/event-stream"],
            [b"cache-control", b"no-cache"],
        ],
    })

    try:
        if is_async_gen:
            gen = user_fn(payload)
        else:
            # Wrap sync generator to iterate in a thread
            gen = _sync_gen_to_async(user_fn, payload)

        async for chunk in gen:
            data = json.dumps(chunk) if not isinstance(chunk, str) else chunk
            event = f"data: {data}\n\n"
            await send({
                "type": "http.response.body",
                "body": event.encode(),
                "more_body": True,
            })
    except Exception:
        error_event = f"event: error\ndata: {json.dumps({'message': traceback.format_exc()})}\n\n"
        await send({
            "type": "http.response.body",
            "body": error_event.encode(),
            "more_body": True,
        })

    await send({"type": "http.response.body", "body": b"", "more_body": False})


# ── Helpers ───────────────────────────────────────────────────────────────────


async def _sync_gen_to_async(fn: Callable[..., Any], payload: Any) -> Any:  # noqa: ANN401
    """Run a sync generator in a thread and yield results asynchronously."""
    loop = asyncio.get_running_loop()
    gen = await loop.run_in_executor(None, fn, payload)
    # We need to iterate in chunks via an executor since sync generators
    # can't be directly awaited
    sentinel = object()
    while True:
        item = await loop.run_in_executor(None, next, gen, sentinel)
        if item is sentinel:
            break
        yield item


async def _read_body(receive: Callable) -> bytes:
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body", False):
            break
    return body


def _get_header(scope: dict[str, Any], name: bytes, default: str) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode()
    return default


def _deserialize(body: bytes, content_type: str) -> Any:  # noqa: ANN401
    if not body:
        return None
    if CONTENT_TYPE_MSGPACK in content_type:
        return msgpack.unpackb(body, raw=False)
    return json.loads(body)


async def _send_json(send: Callable, status: int, data: Any) -> None:
    body = json.dumps(data).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            [b"content-type", b"application/json"],
            [b"content-length", str(len(body)).encode()],
        ],
    })
    await send({"type": "http.response.body", "body": body})
