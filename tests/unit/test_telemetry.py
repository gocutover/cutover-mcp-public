"""Over HTTP every tool call logs one TOOL_CALL line, and it never carries what the call sent or got back."""

import asyncio
import io
import json
import logging
import sys
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx
from fastmcp import Client

from cutover_mcp import telemetry
from cutover_mcp.server import mcp  # server, not app: importing it registers the tools

_TOKEN = "TOKEN-SECRET"
_HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
    "authorization": f"Bearer {_TOKEN}",
    "core-url": "https://acme.cutover.com",
    "user-agent": "claude-code/2.1.0 (cli)",
}
_FOLDERS = {"data": [], "meta": {"page": {"number": 1, "total": 0}}, "links": {"self": "core/workspaces/1/folders"}}


@pytest.fixture
def over_http(monkeypatch, caplog):
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    monkeypatch.delenv("CUTOVER_CORE_URL", raising=False)
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    caplog.set_level(logging.INFO)
    return caplog


async def _call(tool: str, arguments: dict, **headers: str) -> httpx.Response:
    """Call a tool on a fresh app. Its lifespan closes the API clients the call opened."""
    app = mcp.http_app(stateless_http=True)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://server") as client,
    ):
        return await client.post("/mcp", json=body, headers={**_HEADERS, **headers})


def _tool_call_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "fields", {}).get("event") == "tool_call"]


def _tool_call(caplog) -> dict:
    (record,) = _tool_call_records(caplog)
    return record.fields


@pytest.mark.asyncio
async def test_a_tool_call_logs_tool_outcome_target_and_client(over_http):
    with respx.mock(base_url="https://api.cutover.net") as api:
        api.get("/core/workspaces/1/folders").mock(return_value=httpx.Response(200, json=_FOLDERS))
        response = await _call("list_folders", {"workspace_id": "1"})

    assert '"isError":false' in response.text
    fields = _tool_call(over_http)
    assert fields.pop("duration_ms") >= 0
    assert fields == {
        "event": "tool_call",
        "tool": "list_folders",
        "outcome": "ok",
        "tenant": "acme",
        "core_url_host": "acme.cutover.com",
        "client": "claude-code",
        "client_version": "2.1.0",
        "api_host": "api.cutover.net",
        "api_requests": 1,
    }


@pytest.mark.asyncio
async def test_an_api_error_logs_its_status_but_no_token_argument_or_response(over_http):
    with respx.mock(base_url="https://api.cutover.net") as api:
        api.get("/core/workspaces/ARGUMENT-SECRET/folders").mock(
            return_value=httpx.Response(422, json={"errors": [{"detail": "RESPONSE-SECRET"}]})
        )
        response = await _call("list_folders", {"workspace_id": "ARGUMENT-SECRET"})

    assert "RESPONSE-SECRET" in response.text
    (record,) = _tool_call_records(over_http)
    assert record.fields["outcome"] == "error"
    assert record.fields["error_type"] == "CutoverAPIError"
    assert record.fields["status_code"] == 422
    logged = telemetry.JsonFormatter().format(record)
    for secret in (_TOKEN, "ARGUMENT-SECRET", "RESPONSE-SECRET"):
        assert secret not in logged


@pytest.mark.asyncio
async def test_a_failed_api_request_is_sent_and_counted_once(over_http):
    with respx.mock(base_url="https://api.cutover.net") as api:
        route = api.get("/core/workspaces/1/folders").mock(return_value=httpx.Response(503))
        await _call("list_folders", {"workspace_id": "1"})

    fields = _tool_call(over_http)
    assert route.call_count == 1
    assert (fields["outcome"], fields["api_requests"], fields["status_code"]) == ("error", 1, 503)
    assert "api_retries" not in fields


@pytest.mark.asyncio
async def test_invalid_arguments_log_an_error_without_reaching_the_api(over_http):
    await _call("list_folders", {})

    fields = _tool_call(over_http)
    assert (fields["outcome"], fields["error_type"], fields["api_requests"]) == ("error", "ValidationError", 0)
    assert "api_host" not in fields


@pytest.mark.asyncio
async def test_an_untrusted_core_url_names_no_tenant(over_http):
    await _call("list_folders", {"workspace_id": "1"}, **{"core-url": "https://acme.example.com"})

    fields = _tool_call(over_http)
    assert fields["error_type"] == "UntrustedHostError"
    assert "tenant" not in fields
    assert "core_url_host" not in fields


@pytest.mark.asyncio
async def test_an_unknown_tool_name_is_reduced_to_one_token(over_http):
    await _call("no such\ntool=x", {})

    (record,) = _tool_call_records(over_http)
    assert record.fields["tool"] == "no_such_tool_x"
    assert record.fields["error_type"] == "NotFoundError"
    assert "\n" not in record.getMessage()


@pytest.mark.asyncio
async def test_the_message_repeats_the_fields_for_plain_text_logs(over_http):
    await _call("list_folders", {})

    (record,) = _tool_call_records(over_http)
    assert record.getMessage().startswith("TOOL_CALL tool=list_folders outcome=error duration_ms=")
    assert "tenant=acme" in record.getMessage()


@pytest.mark.asyncio
async def test_stdio_logs_no_tool_call(caplog, mock_client_manager):
    caplog.set_level(logging.INFO)
    mock_client_manager.request.return_value = _FOLDERS

    async with Client(mcp) as client:
        await client.call_tool("list_folders", {"workspace_id": "1"})

    assert _tool_call_records(caplog) == []


@pytest.mark.asyncio
async def test_a_telemetry_failure_does_not_fail_the_call(over_http):
    with (
        patch.object(telemetry, "_target", side_effect=RuntimeError("boom")),
        respx.mock(base_url="https://api.cutover.net") as api,
    ):
        api.get("/core/workspaces/1/folders").mock(return_value=httpx.Response(200, json=_FOLDERS))
        response = await _call("list_folders", {"workspace_id": "1"})

    assert '"isError":false' in response.text
    assert "TOOL_CALL telemetry failed" in over_http.text


@pytest.mark.asyncio
async def test_a_call_that_is_cancelled_is_logged_as_cancelled(over_http):
    async def cancelled(_context):
        raise asyncio.CancelledError

    context = _context()
    context.message.name = "list_folders"
    with pytest.raises(asyncio.CancelledError):
        await telemetry.ToolCallTelemetry().on_call_tool(context, cancelled)

    assert _tool_call(over_http)["outcome"] == "cancelled"


def _context(client_info=None):
    context = MagicMock()
    context.fastmcp_context.session.client_params.client_info = client_info
    return context


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    [
        ("Cursor/1.2.3 (darwin arm64)", {"client": "Cursor", "client_version": "1.2.3"}),
        ("node", {"client": "node"}),
        ("", {}),
        ("(compatible)", {}),
    ],
)
def test_client_falls_back_to_the_user_agent(user_agent, expected):
    request = MagicMock(headers={"user-agent": user_agent})
    with patch.object(telemetry, "get_http_request", return_value=request):
        assert telemetry._client(_context()) == expected


def test_client_prefers_client_info():
    info = MagicMock(version="0.9")
    info.name = "Claude Desktop"
    request = MagicMock(headers={"user-agent": "node"})
    with patch.object(telemetry, "get_http_request", return_value=request):
        assert telemetry._client(_context(info)) == {"client": "Claude_Desktop", "client_version": "0.9"}


def _record(message="hello", *, name="cutover_mcp.test", args=(), exc_info=None, **extra) -> logging.LogRecord:
    record = logging.LogRecord(name, logging.WARNING, __file__, 1, message, args, exc_info)
    record.__dict__.update(extra)
    return record


def test_json_formatter_writes_one_object_with_the_fields_on_top():
    line = telemetry.JsonFormatter().format(_record("hi %s", args=("there",), fields={"tool": "x", "level": "FAKE"}))

    assert "\n" not in line
    entry = json.loads(line)
    assert entry["timestamp"].endswith("+00:00")
    assert {k: entry[k] for k in ("level", "logger", "message", "tool")} == {
        "level": "WARNING",
        "logger": "cutover_mcp.test",
        "message": "hi there",
        "tool": "x",
    }


def test_json_formatter_logs_an_exception_without_its_message():
    message = "MESSAGE" + "-SECRET"  # built here so the traceback's source line does not spell it
    try:
        raise ValueError(message)
    except ValueError:
        line = telemetry.JsonFormatter().format(_record("failed", exc_info=sys.exc_info()))

    entry = json.loads(line)
    assert entry["error_type"] == "ValueError"
    assert "test_json_formatter_logs_an_exception_without_its_message" in entry["traceback"]
    assert message not in line


@pytest.mark.parametrize(
    ("name", "args", "dropped"),
    [
        ("uvicorn.access", ("10.0.0.1:1", "GET", "/health", "1.1", 200), True),
        ("uvicorn.access", ("10.0.0.1:1", "GET", "/health", "1.1", 503), False),
        ("uvicorn.access", ("10.0.0.1:1", "POST", "/mcp", "1.1", 200), False),
        ("cutover_mcp.app", (), False),
    ],
)
def test_only_successful_health_probes_are_dropped(name, args, dropped):
    record = _record('%s - "%s %s HTTP/%s" %d' if args else "x", name=name, args=args)
    assert telemetry._keep_access_record(record) is not dropped


@pytest.fixture
def _restore_logging():
    loggers = [logging.getLogger(name) for name in ("", *telemetry._LIBRARY_LOGGERS, *telemetry._QUIET_LOGGERS)]
    saved = [(lg, lg.handlers[:], lg.propagate, lg.level) for lg in loggers]
    yield
    for lg, handlers, propagate, level in saved:
        lg.handlers[:] = handlers
        lg.propagate = propagate
        lg.setLevel(level)


@pytest.mark.usefixtures("_restore_logging")
def test_configure_json_logging_routes_every_logger_through_one_json_handler():
    telemetry.configure_json_logging()

    (handler,) = logging.getLogger().handlers
    assert isinstance(handler.formatter, telemetry.JsonFormatter)
    assert handler.stream is sys.stderr
    for name in telemetry._LIBRARY_LOGGERS:
        assert logging.getLogger(name).handlers == []
        assert logging.getLogger(name).propagate is True
    # httpx logs each request URL, query string included, at INFO.
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert handler.filter(_record(name="uvicorn.access", args=("c", "GET", "/health", "1.1", 200))) is False


@pytest.mark.usefixtures("_restore_logging")
def test_access_lines_leave_out_the_query_string():
    telemetry.configure_json_logging()
    (handler,) = logging.getLogger().handlers
    record = _record(
        '%s - "%s %s HTTP/%s" %d', name="uvicorn.access", args=("c", "POST", "/mcp?query=QUERY-SECRET", "1.1", 200)
    )

    assert handler.filter(record)
    line = handler.format(record)
    assert "QUERY-SECRET" not in line
    assert "POST /mcp HTTP/1.1" in line


@pytest.mark.asyncio
async def test_every_line_logged_during_a_call_names_the_tenant(over_http):
    """A log pipeline that filters by tenant only catches a line that names one."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(telemetry.JsonFormatter())
    fastmcp_logger = logging.getLogger("fastmcp")  # does not propagate to the root logger in tests
    logging.getLogger().addHandler(handler)
    fastmcp_logger.addHandler(handler)
    try:
        with respx.mock(base_url="https://api.cutover.net") as api:
            api.get("/core/workspaces/1/folders").mock(return_value=httpx.Response(404))
            await _call("list_folders", {"workspace_id": "1"})
    finally:
        logging.getLogger().removeHandler(handler)
        fastmcp_logger.removeHandler(handler)

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    during_call = [
        line for line in lines if line["message"].startswith(("API error 404", "Error calling tool", "TOOL_CALL"))
    ]
    assert len(during_call) == 3
    assert [line.get("tenant") for line in during_call] == ["acme"] * 3
    assert [line.get("core_url_host") for line in during_call] == ["acme.cutover.com"] * 3


def test_a_line_logged_outside_a_request_names_no_tenant(monkeypatch):
    monkeypatch.setenv("CUTOVER_CORE_URL", "https://acme.cutover.com")

    assert "tenant" not in json.loads(telemetry.JsonFormatter().format(_record()))
