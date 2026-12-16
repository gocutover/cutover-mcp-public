"""Tool-call telemetry and JSON logging for the HTTP transports.

Over HTTP each tool call logs one ``TOOL_CALL`` line: tool, outcome, duration, target instance,
MCP client, and how many API requests it took. The line never carries the token,
the call's arguments or anything from a response. Exceptions are logged by type and stack
frames only, because their messages can quote arguments and responses. Over stdio no line is
logged per call.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import traceback
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from cutover_mcp.clients.api import CutoverAPIError, RequestStats, request_stats, requested_core_url
from cutover_mcp.security import host_policy

logger = logging.getLogger(__name__)

# Tool and client names come from the caller: keep them to one short token.
_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._:/+-]")
_MAX_TOOL_NAME = 100
_MAX_CLIENT_NAME = 64
_MAX_CLIENT_VERSION = 32
_USER_AGENT_RE = re.compile(r"^([A-Za-z0-9._-]+)(?:/([A-Za-z0-9._+-]+))?")

_HEALTH_PATH = "/health"
# Loggers that would otherwise write their own Rich or plain-text lines.
_LIBRARY_LOGGERS = ("fastmcp", "uvicorn", "uvicorn.error", "uvicorn.access")
# INFO lines to drop: httpx logs every request URL with its query string, and the stateless
# transport logs "Terminating session: None" after every request.
_QUIET_LOGGERS = ("httpx", "mcp.server.streamable_http")
# Innermost frames kept from a traceback; the outer ones are FastMCP's dispatch.
_MAX_TRACEBACK_FRAMES = 4


def _safe(value: object, limit: int) -> str:
    return _UNSAFE_NAME_RE.sub("_", str(value))[:limit]


class ToolCallTelemetry(Middleware):
    """Logs one ``TOOL_CALL`` line for every tool call served over HTTP."""

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        if not host_policy.enforced():
            return await call_next(context)

        stats = RequestStats()
        token = request_stats.set(stats)
        started = time.perf_counter()
        # Stays "cancelled" when the call ends without a result or an Exception, e.g. a disconnect.
        outcome = "cancelled"
        error: Exception | None = None
        try:
            result = await call_next(context)
            outcome = "error" if getattr(result, "is_error", False) else "ok"
            return result
        except Exception as exc:
            outcome, error = "error", exc
            raise
        finally:
            request_stats.reset(token)
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            try:
                _log_tool_call(context, outcome, duration_ms, stats, error)
            except Exception:
                # Telemetry must never change what the caller gets back.
                logger.warning("TOOL_CALL telemetry failed", exc_info=True)


def _log_tool_call(
    context: MiddlewareContext[Any], outcome: str, duration_ms: float, stats: RequestStats, error: Exception | None
) -> None:
    fields: dict[str, Any] = {
        "event": "tool_call",
        "tool": _safe(getattr(context.message, "name", ""), _MAX_TOOL_NAME),
        "outcome": outcome,
        "duration_ms": duration_ms,
        **_target(),
        **_client(context),
        "api_host": stats.api_host,
        "api_requests": stats.requests,
        **_error_fields(error),
    }
    fields = {key: value for key, value in fields.items() if value is not None}
    summary = " ".join(f"{key}={value}" for key, value in fields.items() if key != "event")
    logger.info("TOOL_CALL %s", summary, extra={"fields": fields})


def _target() -> dict[str, str]:
    """The instance the call targets, once its URL passes the Core-Url rule.

    ``tenant`` is the host's first label.
    """
    core_url = requested_core_url()
    try:
        host_policy.check_core_url(core_url)
    except host_policy.UntrustedHostError:
        return {}
    host = (urlsplit(core_url).hostname or "").lower()
    return {"tenant": host.split(".")[0], "core_url_host": host}


def _request_target() -> dict[str, str]:
    """``_target()`` while an HTTP request is being served, else nothing."""
    try:
        get_http_request()
    except RuntimeError:
        return {}
    return _target()


def _client(context: MiddlewareContext[Any]) -> dict[str, str]:
    """The MCP client's name and version.

    The request's clientInfo when it has one, else the User-Agent's first product token: a
    stateless server never sees ``initialize``, where older protocol versions send clientInfo.
    """
    try:
        info = context.fastmcp_context.session.client_params.client_info
        name, version = info.name, info.version
    except (AttributeError, RuntimeError):
        name = version = None
    if not name:
        try:
            match = _USER_AGENT_RE.match(get_http_request().headers.get("user-agent", ""))
        except RuntimeError:
            match = None
        if match is None:
            return {}
        name, version = match.groups()
    fields = {"client": _safe(name, _MAX_CLIENT_NAME)}
    if version:
        fields["client_version"] = _safe(version, _MAX_CLIENT_VERSION)
    return fields


def _error_fields(error: Exception | None) -> dict[str, Any]:
    """The failure's type, and the API's status code when the API refused the call."""
    if error is None:
        return {}
    # FastMCP wraps what a tool raised in a ToolError; the cause is the tool's own exception.
    cause = error.__cause__ or error
    fields: dict[str, Any] = {"error_type": type(cause).__name__}
    if isinstance(cause, CutoverAPIError):
        fields["status_code"] = cause.status_code
    return fields


class JsonFormatter(logging.Formatter):
    """One JSON object per record; ``fields`` passed in ``extra`` become top-level keys.

    A record logged while serving a request also gets the request's ``tenant`` and
    ``core_url_host``, so a log pipeline that filters by tenant catches every line of a call.
    An exception is reduced to its type and stack frames. Its message is left out.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in {**_request_target(), **(getattr(record, "fields", None) or {})}.items():
            entry.setdefault(key, value)
        exc = record.exc_info[1] if record.exc_info else None
        if exc is not None:
            entry.setdefault("error_type", type(exc).__name__)
            entry["traceback"] = "".join(traceback.format_tb(exc.__traceback__)[-_MAX_TRACEBACK_FRAMES:])
        return json.dumps(entry, default=str)


def _keep_access_record(record: logging.LogRecord) -> bool:
    """Filter for uvicorn's access lines: drops the query string, and the whole line for a
    ``/health`` request that returned 200. Every other record passes untouched."""
    args = record.args
    if record.name != "uvicorn.access" or not isinstance(args, tuple) or len(args) != 5:
        return True
    client, method, target, http_version, status = args
    path = str(target).partition("?")[0]
    record.args = (client, method, path, http_version, status)
    return not (path == _HEALTH_PATH and status == 200)


def configure_json_logging() -> None:
    """Send every log record to stderr as one JSON line. Access lines lose their query string,
    and successful health probes are dropped.

    Run uvicorn with ``log_config=None`` as well, or it installs its own handlers again.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(_keep_access_record)
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in _LIBRARY_LOGGERS:
        library_logger = logging.getLogger(name)
        library_logger.handlers.clear()
        library_logger.propagate = True
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
