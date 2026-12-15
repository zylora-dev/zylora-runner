"""HTTP server that wraps a user function for invocation.

Runtime contract (see docs/specs/017_launch_reliability_plan.md, section 4.2):

* ``GET /healthz`` (alias ``/health``) — 200 ``{"status":"ok"}`` once the function is loaded,
  503 ``{"status":"loading"}`` while bootstrapping, 500 ``{"status":"failed","error":...}`` if
  bootstrapping or importing the user code failed. Never requires auth.
* ``POST /invoke`` — JSON (or msgpack) body in, ``{"result":..., "duration_ms":...}`` out.
  User exceptions return 500 ``{"error":{"code":"function_error","message":...,"traceback":...}}``.
* ``POST /invoke/stream`` — Server-Sent Events for generator functions.
* When a runtime token is configured every ``/invoke*`` request must carry
  ``Authorization: Bearer <token>``.
"""

from __future__ import annotations

import asyncio
import hmac
import importlib
import inspect
import json
import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

import msgpack

# ── Constants ─────────────────────────────────────────────────────────────────

CONTENT_TYPE_JSON = "application/json"
CONTENT_TYPE_MSGPACK = "application/x-msgpack"
DEFAULT_MAX_BODY_BYTES = 32 * 1024 * 1024


class BootstrapError(Exception):
    """The user's code could not be loaded (bad module, bad requirements, ...)."""


# ── Function loader ───────────────────────────────────────────────────────────


def load_user_function(module_name: str, func_name: str) -> Callable[..., Any]:
    """Import the user's module and return the target callable.

    Raises :class:`BootstrapError` with a user-facing message instead of exiting, so the
    HTTP server can report the failure on ``/healthz``.
    """
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        raise BootstrapError(f"Cannot import module '{module_name}': {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - user code may raise anything at import time
        raise BootstrapError(
            f"Importing '{module_name}' failed: {exc.__class__.__name__}: {exc}\n"
            f"{traceback.format_exc()}"
        ) from exc

    fn = getattr(module, func_name, None)
    if fn is None:
        raise BootstrapError(f"Module '{module_name}' has no attribute '{func_name}'")
    if not callable(fn):
        raise BootstrapError(f"'{module_name}:{func_name}' is not callable")
    return fn


# ── Shared state ──────────────────────────────────────────────────────────────


@dataclass
class RunnerState:
    """Lifecycle of the runner. ``fn`` is set once bootstrapping finished."""

    status: str = "loading"  # loading | ready | failed
    error: str | None = None
    fn: Callable[..., Any] | None = None
    phase: str = "starting"
    extra: dict[str, Any] = field(default_factory=dict)

    def set_ready(self, fn: Callable[..., Any]) -> None:
        self.fn = fn
        self.status = "ready"
        self.phase = "ready"

    def set_failed(self, message: str) -> None:
        self.error = message
        self.status = "failed"
        self.phase = "failed"


# ── ASGI application ─────────────────────────────────────────────────────────


class _OutputCapture:
    """Keeps the last bytes the function printed (stdout and stderr) so a failed run can show them.

    Installed once; output still reaches the real streams. A run reads what was written since it
    started, so concurrent runs may see each other's lines (acceptable for debugging output).
    """

    LIMIT = 64 * 1024

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._size = 0
        self.total = 0  # characters ever written, used as a cursor

    def write(self, text: str) -> None:
        if not text:
            return
        self._chunks.append(text)
        self._size += len(text)
        self.total += len(text)
        while self._size > self.LIMIT and len(self._chunks) > 1:
            self._size -= len(self._chunks.pop(0))

    def since(self, cursor: int) -> str:
        text = "".join(self._chunks)
        wanted = self.total - cursor
        return text[-wanted:] if 0 < wanted <= len(text) else (text if wanted > len(text) else "")


class _Tee:
    def __init__(self, stream: Any, capture: _OutputCapture) -> None:  # noqa: ANN401
        self._stream = stream
        self._capture = capture

    def write(self, text: str) -> int:
        self._capture.write(text)
        return self._stream.write(text)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._stream, name)


OUTPUT = _OutputCapture()


def _install_capture() -> None:
    if not isinstance(sys.stdout, _Tee):
        sys.stdout = _Tee(sys.stdout, OUTPUT)  # type: ignore[assignment]
    if not isinstance(sys.stderr, _Tee):
        sys.stderr = _Tee(sys.stderr, OUTPUT)  # type: ignore[assignment]


def create_app(
    user_fn: Callable[..., Any] | RunnerState | None,
    token: str | None = None,
    max_body_bytes: int | None = None,
) -> Callable[..., Any]:
    """Create the ASGI app. ``user_fn`` may be a callable (already ready) or a RunnerState."""
    _install_capture()
    if isinstance(user_fn, RunnerState):
        state = user_fn
    else:
        state = RunnerState()
        if user_fn is not None:
            state.set_ready(user_fn)
    if token is None:
        token = os.environ.get("ZY_RUNTIME_TOKEN") or None
    if max_body_bytes is None:
        max_body_bytes = int(os.environ.get("ZY_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES))

    async def app(scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return

        method = scope.get("method", "GET")
        path = scope.get("path", "/")

        if path in ("/healthz", "/health") and method == "GET":
            if state.status == "ready":
                await _send_json(send, 200, {"status": "ok"})
            elif state.status == "failed":
                await _send_json(send, 500, {"status": "failed", "error": state.error})
            else:
                await _send_json(send, 503, {"status": "loading", "phase": state.phase})
            return

        if path in ("/invoke", "/invoke/stream") and method == "POST":
            if token and not _authorized(scope, token):
                await _send_json(send, 401, _err("unauthorized", "Missing or invalid runtime token"))
                return
            if state.status != "ready" or state.fn is None:
                code = 500 if state.status == "failed" else 503
                await _send_json(
                    send,
                    code,
                    _err(
                        "bootstrap_failed" if state.status == "failed" else "not_ready",
                        state.error or "Function is still starting",
                    ),
                )
                return
            try:
                body = await _read_body(receive, max_body_bytes)
            except _BodyTooLarge:
                await _send_json(send, 413, _err("payload_too_large", "Request body is too large"))
                return
            content_type = _get_header(scope, b"content-type", CONTENT_TYPE_JSON)
            try:
                payload = _deserialize(body, content_type)
            except (ValueError, msgpack.UnpackException):
                await _send_json(send, 400, _err("invalid_body", "Request body is not valid JSON"))
                return

            fn = state.fn
            if path == "/invoke":
                await _handle_invoke(send, fn, payload, inspect.iscoroutinefunction(fn))
            else:
                is_gen = inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn)
                if not is_gen:
                    await _send_json(send, 400, _err("not_streamable", "Function is not a generator"))
                    return
                await _handle_stream(send, fn, payload, inspect.isasyncgenfunction(fn))
            return

        await _send_json(send, 404, _err("not_found", "Not found"))

    return app


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, **extra}}


def _authorized(scope: dict[str, Any], token: str) -> bool:
    supplied = _get_header(scope, b"authorization", "")
    prefix = "bearer "
    if not supplied.lower().startswith(prefix):
        return False
    return hmac.compare_digest(supplied[len(prefix) :].strip().encode(), token.encode())


# ── Argument dispatch ─────────────────────────────────────────────────────────
#
# The SDK builds the request body from the call (`zylora.fn(...)(...).remote(*args, **kwargs)`):
#   no args            -> null
#   one positional     -> that value
#   several positional -> a JSON list
#   keyword only       -> a JSON object of the keywords
#   both               -> {"args": [...], "kwargs": {...}}
# A handler may also simply take the whole payload as its single parameter (`def predict(payload)`).


def split_payload(fn: Callable[..., Any], payload: Any) -> tuple[tuple, dict]:  # noqa: ANN401
    """Decide how to call ``fn`` for a request body. Returns ``(args, kwargs)``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return (() if payload is None else (payload,)), {}
    params = list(sig.parameters.values())
    named = [p for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    has_var_kw = any(p.kind is p.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind is p.VAR_POSITIONAL for p in params)

    def accepts_none() -> bool:
        return all(
            p.default is not p.empty or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in params
        )

    if payload is None:
        return ((), {}) if accepts_none() else ((None,), {})
    if isinstance(payload, dict):
        if set(payload) == {"args", "kwargs"} and isinstance(payload["args"], list) and isinstance(
            payload["kwargs"], dict
        ):
            return tuple(payload["args"]), dict(payload["kwargs"])
        names = {p.name for p in named}
        if payload and all(isinstance(k, str) for k in payload):
            if has_var_kw or set(payload) <= names:
                # A lone parameter that is not named by the keys receives the whole dict.
                if not (len(positional) == 1 and not has_var_kw and set(payload) != {positional[0].name} and not set(payload) <= names):
                    return (), dict(payload)
        if not payload and accepts_none():
            return (), {}
        return (payload,), {}
    if isinstance(payload, list) and len(positional) >= 2 and not has_var_pos and len(payload) <= len(positional):
        return tuple(payload), {}
    return (payload,), {}


def _call_sync(fn: Callable[..., Any], payload: Any) -> Any:  # noqa: ANN401
    args, kwargs = split_payload(fn, payload)
    return fn(*args, **kwargs)


async def call_user_fn(fn: Callable[..., Any], payload: Any) -> Any:  # noqa: ANN401
    args, kwargs = split_payload(fn, payload)
    return await fn(*args, **kwargs)


# ── Invoke handlers ───────────────────────────────────────────────────────────


async def _handle_invoke(
    send: Callable,
    user_fn: Callable[..., Any],
    payload: Any,
    is_async: bool,
) -> None:
    start = time.monotonic()
    cursor = OUTPUT.total
    try:
        if is_async:
            result = await call_user_fn(user_fn, payload)
        else:
            result = await asyncio.to_thread(_call_sync, user_fn, payload)
        duration_ms = round((time.monotonic() - start) * 1000, 2)
        try:
            body = json.dumps(
                {"result": result, "duration_ms": duration_ms, "logs": OUTPUT.since(cursor)}
            ).encode()
        except (TypeError, ValueError) as exc:
            await _send_json(
                send,
                500,
                _err("result_not_serializable", f"Return value is not JSON serializable: {exc}"),
            )
            return
        await _send_raw(send, 200, body)
    except Exception as exc:  # noqa: BLE001 - report any user error
        tb = traceback.format_exc()
        print(tb, file=sys.stderr, flush=True)
        await _send_json(
            send,
            500,
            {
                **_err(
                    "function_error",
                    f"{exc.__class__.__name__}: {exc}",
                    traceback=tb,
                    logs=OUTPUT.since(cursor),
                ),
                "duration_ms": round((time.monotonic() - start) * 1000, 2),
            },
        )


async def _handle_stream(
    send: Callable,
    user_fn: Callable[..., Any],
    payload: Any,
    is_async_gen: bool,
) -> None:
    """Stream results as Server-Sent Events."""
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                [b"content-type", b"text/event-stream"],
                [b"cache-control", b"no-cache"],
            ],
        }
    )

    try:
        args, kwargs = split_payload(user_fn, payload)
        gen = user_fn(*args, **kwargs) if is_async_gen else _sync_gen_to_async(user_fn, args, kwargs)
        async for chunk in gen:
            data = json.dumps(chunk) if not isinstance(chunk, str) else chunk
            await send(
                {
                    "type": "http.response.body",
                    "body": f"data: {data}\n\n".encode(),
                    "more_body": True,
                }
            )
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        print(tb, file=sys.stderr, flush=True)
        payload_err = json.dumps({"message": f"{exc.__class__.__name__}: {exc}", "traceback": tb})
        await send(
            {
                "type": "http.response.body",
                "body": f"event: error\ndata: {payload_err}\n\n".encode(),
                "more_body": True,
            }
        )

    await send({"type": "http.response.body", "body": b"", "more_body": False})


# ── Helpers ───────────────────────────────────────────────────────────────────


async def _sync_gen_to_async(fn: Callable[..., Any], args: tuple, kwargs: dict) -> Any:  # noqa: ANN401
    """Run a sync generator in a thread and yield results asynchronously."""
    loop = asyncio.get_running_loop()
    gen = await loop.run_in_executor(None, lambda: fn(*args, **kwargs))
    sentinel = object()
    while True:
        item = await loop.run_in_executor(None, next, gen, sentinel)
        if item is sentinel:
            break
        yield item


class _BodyTooLarge(Exception):
    pass


async def _read_body(receive: Callable, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            raise _BodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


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
    await _send_raw(send, status, json.dumps(data).encode())


async def _send_raw(send: Callable, status: int, body: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                [b"content-type", b"application/json"],
                [b"content-length", str(len(body)).encode()],
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
