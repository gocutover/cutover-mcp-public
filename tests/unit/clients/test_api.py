import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

from cutover_mcp.clients.api import (
    APIClient,
    APIClientManager,
    CutoverAPIError,
    CutoverConnectionError,
    CutoverCredentials,
    InvalidIDError,
    _credentials_from_elicitation,
    _credentials_from_http_headers,
    api_path,
    default_base_url,
    normalise_core_url,
)
from cutover_mcp.security.host_policy import UntrustedHostError


def _mock_context(get_state_side_effect=None, elicit_return_value=None, elicit_side_effect=None):
    ctx = MagicMock()
    ctx.get_state = AsyncMock(side_effect=get_state_side_effect)
    ctx.set_state = AsyncMock()
    ctx.elicit = AsyncMock(return_value=elicit_return_value, side_effect=elicit_side_effect)
    return ctx


@pytest.mark.asyncio
async def test_returns_none_outside_a_live_session():
    """No MCP session (e.g. stdio outside a request) -> get_context() raises RuntimeError."""
    with patch("fastmcp.server.dependencies.get_context", side_effect=RuntimeError):
        api_key, core_url, base_url = await _credentials_from_elicitation()

    assert (api_key, core_url, base_url) == (None, None, None)


@pytest.mark.asyncio
async def test_uses_cached_credentials_without_re_eliciting():
    """A cache hit must await get_state and skip elicit() entirely."""
    ctx = _mock_context(
        get_state_side_effect=["cached-token", "https://cached.cutover.com", "https://api.cached.cutover.cloud"]
    )

    with patch("fastmcp.server.dependencies.get_context", return_value=ctx):
        api_key, core_url, base_url = await _credentials_from_elicitation()

    assert (api_key, core_url, base_url) == (
        "cached-token",
        "https://cached.cutover.com",
        "https://api.cached.cutover.cloud",
    )
    ctx.elicit.assert_not_called()


@pytest.mark.asyncio
async def test_elicits_and_caches_on_accept():
    """No cached value -> elicit() is called and an accepted answer is cached via set_state."""
    ctx = _mock_context(
        get_state_side_effect=[None, None, None],
        elicit_return_value=MagicMock(
            action="accept",
            data=CutoverCredentials(
                base_url="https://api.sandbox.cutover.cloud",
                core_url="https://team.cutover.com",
                api_token="new-token",
            ),
        ),
    )

    with patch("fastmcp.server.dependencies.get_context", return_value=ctx):
        api_key, core_url, base_url = await _credentials_from_elicitation()

    assert (api_key, core_url, base_url) == (
        "new-token",
        "https://team.cutover.com",
        "https://api.sandbox.cutover.cloud",
    )
    ctx.set_state.assert_any_await("cutover_api_key", "new-token")
    ctx.set_state.assert_any_await("cutover_core_url", "https://team.cutover.com")
    ctx.set_state.assert_any_await("cutover_base_url", "https://api.sandbox.cutover.cloud")


@pytest.mark.asyncio
async def test_returns_none_when_user_declines():
    """Declined/cancelled elicitation must not be cached."""
    ctx = _mock_context(
        get_state_side_effect=[None, None, None],
        elicit_return_value=MagicMock(action="decline", data=None),
    )

    with patch("fastmcp.server.dependencies.get_context", return_value=ctx):
        api_key, core_url, base_url = await _credentials_from_elicitation()

    assert (api_key, core_url, base_url) == (None, None, None)
    ctx.set_state.assert_not_called()


@pytest.mark.asyncio
async def test_returns_none_when_client_does_not_support_elicitation():
    """elicit() raising (e.g. unsupported client) must fall back cleanly, not propagate."""
    ctx = _mock_context(get_state_side_effect=[None, None, None], elicit_side_effect=Exception("unsupported"))

    with patch("fastmcp.server.dependencies.get_context", return_value=ctx):
        api_key, core_url, base_url = await _credentials_from_elicitation()

    assert (api_key, core_url, base_url) == (None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [202, 204])
async def test_request_returns_an_empty_dict_for_a_response_without_a_body(status):
    client = APIClient(base_url="https://api.example.com", api_key="token")

    with respx.mock(base_url="https://api.example.com") as mock:
        mock.post("/widgets/1/sync").mock(return_value=httpx.Response(status))

        assert await client.request("POST", "widgets/1/sync") == {}

    await client.aclose()


@pytest.mark.asyncio
async def test_request_error_includes_json_response_body():
    """A 4xx error should surface the parsed JSON:API error detail."""
    client = APIClient(base_url="https://api.example.com", api_key="token")

    with respx.mock(base_url="https://api.example.com") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(422, json={"errors": [{"detail": "name is required"}]}))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    err = exc_info.value
    assert err.status_code == 422
    assert err.messages == ["name is required"]
    assert "name is required" in str(err)
    await client.aclose()


@pytest.mark.asyncio
async def test_request_error_falls_back_to_raw_body_when_unparseable():
    """Falls back to the raw text body when the response isn't JSON."""
    client = APIClient(base_url="https://api.example.com", api_key="token")

    with respx.mock(base_url="https://api.example.com") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(400, text="Bad Request: malformed query"))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    err = exc_info.value
    assert err.messages == []
    assert err.raw_body == "Bad Request: malformed query"
    assert "Bad Request: malformed query" in str(err)
    await client.aclose()


@pytest.mark.asyncio
async def test_5xx_is_sent_once_and_raised_as_cutover_api_error():
    """A 5xx is wrapped like any other failure, so the message (all an MCP client sees) can
    carry the parsed body and hints. It is not retried."""
    client = APIClient(base_url="https://api.example.com", api_key="token")

    with respx.mock(base_url="https://api.example.com") as mock:
        route = mock.get("/widgets/1").mock(return_value=httpx.Response(503, json={"error": "service unavailable"}))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    assert route.call_count == 1
    assert exc_info.value.status_code == 503
    assert exc_info.value.hint is None
    await client.aclose()


@pytest.mark.asyncio
async def test_429_is_sent_once_and_raised_as_cutover_api_error():
    """A 429 is not retried: it is wrapped in CutoverAPIError with the parsed body."""
    client = APIClient(base_url="https://api.example.com", api_key="token")

    with respx.mock(base_url="https://api.example.com") as mock:
        route = mock.get("/widgets/1").mock(return_value=httpx.Response(429, json={"errors": ["rate limited"]}))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    assert route.call_count == 1
    assert exc_info.value.status_code == 429
    assert exc_info.value.messages == ["rate limited"]
    await client.aclose()


@pytest.mark.parametrize(
    ("core_url", "expected"),
    [
        ("https://your-instance.cutover.com", "https://api.cutover.net"),
        ("https://your-instance.cutover.net", "https://api.cutover.net"),
        ("https://your-instance.sandbox.cutover.cloud", "https://api.sandbox.cutover.cloud"),
        ("https://your-instance.preview.cutover.cloud/", "https://api.preview.cutover.cloud"),
        ("HTTPS://YOUR-INSTANCE.SANDBOX.CUTOVER.CLOUD", "https://api.sandbox.cutover.cloud"),
        ("http://localhost:3000", None),
        ("https://core.example.org", None),
        ("https://your-instance.cutover.cloud", None),
        ("https://foo.bar.cutover.com", None),
        ("https://x.y.sandbox.cutover.cloud", None),
        (None, None),
    ],
)
def test_default_base_url_is_derived_from_the_instance_host(core_url, expected):
    assert default_base_url(core_url) == expected


@pytest.mark.asyncio
async def test_get_client_defaults_base_url_from_core_url(monkeypatch):
    """Shared production tenants only need an instance URL and a token."""
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    monkeypatch.setenv("CUTOVER_CORE_URL", "https://your-instance.cutover.com")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")
    mgr = APIClientManager()

    client = await mgr.get_client()

    assert client.base_url == "https://api.cutover.net"
    assert client.core_url == "https://your-instance.cutover.com"
    assert client.base_url_defaulted is True
    await mgr.close_all()


@pytest.mark.asyncio
async def test_get_client_prefers_an_explicit_base_url(monkeypatch):
    monkeypatch.setenv("CUTOVER_BASE_URL", "https://api.your-instance.cutover.com")
    monkeypatch.setenv("CUTOVER_CORE_URL", "https://your-instance.cutover.com")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")
    mgr = APIClientManager()

    client = await mgr.get_client()

    assert client.base_url == "https://api.your-instance.cutover.com"
    assert client.base_url_defaulted is False
    await mgr.close_all()


@pytest.mark.asyncio
async def test_get_client_accepts_a_base_url_without_core_url(monkeypatch):
    """Local public-api and single-tenant API hosts identify the instance on their own."""
    monkeypatch.setenv("CUTOVER_BASE_URL", "http://localhost:9292")
    monkeypatch.setenv("CUTOVER_CORE_URL", "")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "development-token")
    mgr = APIClientManager()

    client = await mgr.get_client()

    assert client.base_url == "http://localhost:9292"
    assert client.core_url is None
    await mgr.close_all()


@pytest.mark.asyncio
async def test_get_client_requires_an_instance_or_api_host(monkeypatch):
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    monkeypatch.delenv("CUTOVER_CORE_URL", raising=False)
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")

    with pytest.raises(ValueError, match="CUTOVER_CORE_URL"):
        await APIClientManager().get_client()


@pytest.mark.asyncio
async def test_get_client_requires_a_token(monkeypatch):
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    monkeypatch.setenv("CUTOVER_CORE_URL", "https://your-instance.cutover.com")
    monkeypatch.delenv("CUTOVER_API_TOKEN", raising=False)
    no_elicitation = AsyncMock(return_value=(None, None, None))

    with (
        patch("cutover_mcp.clients.api._credentials_from_elicitation", no_elicitation),
        pytest.raises(ValueError, match="CUTOVER_API_TOKEN"),
    ):
        await APIClientManager().get_client()


@pytest.mark.asyncio
async def test_auth_errors_mention_the_defaulted_base_url():
    """A 401 on a defaulted base URL may mean a single-tenant host; say how to override."""
    client = APIClient(
        "https://api.cutover.net", "token", core_url="https://your-instance.cutover.com", base_url_defaulted=True
    )

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/core/users/me").mock(
            return_value=httpx.Response(401, json={"errors": [{"detail": "Authorized users only."}]})
        )

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "core/users/me")

    assert exc_info.value.messages[0] == "Authorized users only."
    assert "CUTOVER_BASE_URL" in str(exc_info.value)
    await client.aclose()


@pytest.mark.asyncio
async def test_business_errors_do_not_mention_the_base_url():
    """A 422 is about the payload, not the host, even when the base URL was defaulted."""
    client = APIClient("https://api.cutover.net", "token", base_url_defaulted=True)

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(422, json={"errors": [{"detail": "name is required"}]}))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    assert exc_info.value.messages == ["name is required"]
    await client.aclose()


@pytest.mark.asyncio
async def test_elicitation_treats_a_blank_base_url_as_unset():
    """The form's API host field is optional; blank means 'derive it from the instance URL'."""
    ctx = _mock_context(
        get_state_side_effect=[None, None, None],
        elicit_return_value=MagicMock(
            action="accept",
            data=CutoverCredentials(core_url="https://your-instance.cutover.com", api_token="new-token"),
        ),
    )

    with patch("fastmcp.server.dependencies.get_context", return_value=ctx):
        api_key, core_url, base_url = await _credentials_from_elicitation()

    assert (api_key, core_url, base_url) == ("new-token", "https://your-instance.cutover.com", None)
    ctx.set_state.assert_any_await("cutover_base_url", None)


@pytest.mark.asyncio
async def test_hint_keeps_the_raw_body_when_the_error_is_not_json():
    """The override hint is added to the message, never in place of the API's own error."""
    client = APIClient("https://api.cutover.net", "token", base_url_defaulted=True)

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(401, text="Unauthorized: token rejected"))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    err = exc_info.value
    assert err.messages == []
    assert err.raw_body == "Unauthorized: token rejected"
    assert "Unauthorized: token rejected" in str(err)
    assert "CUTOVER_BASE_URL" in str(err)
    await client.aclose()


@pytest.mark.asyncio
async def test_hint_falls_back_to_the_status_when_the_body_is_empty():
    client = APIClient("https://api.cutover.net", "token", base_url_defaulted=True)

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(401))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    assert str(exc_info.value).startswith("HTTP 401")
    assert "CUTOVER_BASE_URL" in str(exc_info.value)
    await client.aclose()


@pytest.mark.asyncio
async def test_cached_client_is_not_shared_between_explicit_and_defaulted_base_url(monkeypatch):
    """Same host, token and instance, but one request configured the host and the other
    relied on the default: they must not share a client, or the hint would be wrong."""
    monkeypatch.setenv("CUTOVER_BASE_URL", "https://api.cutover.net")
    monkeypatch.setenv("CUTOVER_CORE_URL", "https://your-instance.cutover.com")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")
    mgr = APIClientManager()

    explicit = await mgr.get_client()
    monkeypatch.delenv("CUTOVER_BASE_URL")
    defaulted = await mgr.get_client()

    assert explicit is not defaulted
    assert explicit.base_url == defaulted.base_url == "https://api.cutover.net"
    assert explicit.base_url_defaulted is False
    assert defaulted.base_url_defaulted is True
    await mgr.close_all()


@pytest.mark.asyncio
async def test_validation_400_does_not_mention_the_base_url():
    """400 is the API's answer to a malformed payload; the client should fix the
    request, not its configuration, so no host hint even on a defaulted base URL."""
    client = APIClient("https://api.cutover.net", "token", base_url_defaulted=True)

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.post("/core/runbooks").mock(
            return_value=httpx.Response(
                400, json={"errors": [{"detail": "did not contain a required property of 'custom_field_id'"}]}
            )
        )

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("POST", "core/runbooks", json_data={})

    assert "custom_field_id" in str(exc_info.value)
    assert "CUTOVER_BASE_URL" not in str(exc_info.value)
    await client.aclose()


@pytest.mark.asyncio
async def test_get_client_refuses_to_guess_the_host_for_a_non_cutover_instance(monkeypatch):
    """A local core or a customer's own domain must not have its token sent to the
    production API by default."""
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    monkeypatch.setenv("CUTOVER_CORE_URL", "http://localhost:3000")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "development-token")

    with pytest.raises(ValueError, match="CUTOVER_BASE_URL") as exc_info:
        await APIClientManager().get_client()

    assert "localhost:3000" in str(exc_info.value)


@pytest.mark.asyncio
async def test_401_hint_puts_the_token_first_and_names_the_header():
    client = APIClient(
        "https://api.cutover.net", "token", core_url="https://your-instance.cutover.com", base_url_defaulted=True
    )

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/core/users/me").mock(
            return_value=httpx.Response(401, json={"errors": [{"detail": "Authorized users only."}]})
        )

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "core/users/me")

    text = str(exc_info.value)
    assert text.startswith("Authorized users only. Check that the token is valid for https://your-instance.cutover.com")
    assert "Base-Url header" in text
    await client.aclose()


@pytest.mark.asyncio
async def test_403_does_not_mention_the_base_url():
    """A 403 is a valid token without permission, not a wrong host."""
    client = APIClient("https://api.cutover.net", "token", base_url_defaulted=True)

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(403, json={"errors": ["Forbidden"]}))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    assert str(exc_info.value) == "Forbidden"
    await client.aclose()


@pytest.mark.asyncio
async def test_5xx_on_a_derived_host_carries_the_hint_in_the_message():
    client = APIClient(
        "https://api.cutover.net", "token", core_url="https://your-instance.cutover.com", base_url_defaulted=True
    )

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(503, json={"errors": ["Core unavailable"]}))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    text = str(exc_info.value)
    assert text.startswith("Core unavailable")
    assert "derived from the instance URL https://your-instance.cutover.com" in text
    assert "Base-Url header" in text
    await client.aclose()


@pytest.mark.asyncio
async def test_connection_failure_on_a_derived_host_carries_the_hint_in_the_message():
    client = APIClient(
        "https://api.cutover.net", "token", core_url="https://your-instance.cutover.com", base_url_defaulted=True
    )

    with respx.mock(base_url="https://api.cutover.net") as mock:
        route = mock.get("/widgets/1").mock(side_effect=httpx.ConnectError("connection refused"))

        with pytest.raises(CutoverConnectionError) as exc_info:
            await client.request("GET", "widgets/1")

    assert route.call_count == 1
    text = str(exc_info.value)
    assert text.startswith("Could not reach https://api.cutover.net/widgets/1: connection refused")
    assert "Base-Url header" in text
    await client.aclose()


@pytest.mark.asyncio
async def test_connection_failure_without_a_derived_host_has_no_hint():
    client = APIClient("https://api.example.com", "token")

    with respx.mock(base_url="https://api.example.com") as mock:
        mock.get("/widgets/1").mock(side_effect=httpx.ConnectError("connection refused"))

        with pytest.raises(CutoverConnectionError) as exc_info:
            await client.request("GET", "widgets/1")

    assert exc_info.value.hint is None
    assert "Base-Url" not in str(exc_info.value)
    await client.aclose()


@pytest.mark.asyncio
async def test_get_client_adds_the_scheme_to_a_bare_instance_hostname(monkeypatch):
    """A browser bar hides the scheme; a copied hostname should still derive the host."""
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    monkeypatch.setenv("CUTOVER_CORE_URL", "your-instance.cutover.com")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")
    mgr = APIClientManager()

    client = await mgr.get_client()

    assert client.core_url == "https://your-instance.cutover.com"
    assert client.base_url == "https://api.cutover.net"
    await mgr.close_all()


@pytest.mark.asyncio
async def test_configuration_errors_name_the_hosted_server_headers(monkeypatch):
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    monkeypatch.delenv("CUTOVER_CORE_URL", raising=False)
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")

    with pytest.raises(ValueError, match="Core-Url header"):
        await APIClientManager().get_client()

    monkeypatch.setenv("CUTOVER_CORE_URL", "http://localhost:3000")

    with pytest.raises(ValueError, match="Base-Url header"):
        await APIClientManager().get_client()


@pytest.mark.asyncio
async def test_derived_host_is_logged_once_per_client(monkeypatch, caplog):
    monkeypatch.delenv("CUTOVER_BASE_URL", raising=False)
    monkeypatch.setenv("CUTOVER_CORE_URL", "https://your-instance.cutover.com")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")
    mgr = APIClientManager()

    with caplog.at_level(logging.INFO, logger="cutover_mcp.clients.api"):
        await mgr.get_client()
        await mgr.get_client()

    assert sum("derived https://api.cutover.net" in r.getMessage() for r in caplog.records) == 1
    await mgr.close_all()


_GATEWAY_HTML = (
    "<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body>" + "<p>upstream</p>" * 60 + "</body></html>"
)


@pytest.mark.asyncio
async def test_html_gateway_page_collapses_to_a_short_message():
    """A 502/503 from the gateway in front of the API is an HTML page; the error must
    not quote it, for every user, derived host or not."""
    client = APIClient("https://api.example.com", "token")

    with respx.mock(base_url="https://api.example.com") as mock:
        mock.get("/widgets/1").mock(
            return_value=httpx.Response(502, text=_GATEWAY_HTML, headers={"content-type": "text/html"})
        )

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    err = exc_info.value
    assert str(err) == "HTTP 502 from https://api.example.com/widgets/1"
    assert err.raw_body == _GATEWAY_HTML
    await client.aclose()


@pytest.mark.asyncio
async def test_html_gateway_page_on_a_derived_host_keeps_the_hint_readable():
    client = APIClient(
        "https://api.cutover.net", "token", core_url="https://your-instance.cutover.com", base_url_defaulted=True
    )

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/widgets/1").mock(
            return_value=httpx.Response(503, text=_GATEWAY_HTML, headers={"content-type": "text/html"})
        )

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    text = str(exc_info.value)
    assert text.startswith("HTTP 503 from https://api.cutover.net/widgets/1 The API host")
    assert "Base-Url header" in text
    assert "<html" not in text
    await client.aclose()


@pytest.mark.asyncio
async def test_500_on_a_derived_host_has_no_hint():
    """A 500 reached an API and failed inside it; that is not a host problem."""
    client = APIClient(
        "https://api.cutover.net", "token", core_url="https://your-instance.cutover.com", base_url_defaulted=True
    )

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/widgets/1").mock(return_value=httpx.Response(500, json={"errors": ["boom"]}))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    assert str(exc_info.value) == "boom"
    assert exc_info.value.hint is None
    await client.aclose()


def _over_http(monkeypatch, *, base_url=None, core_url=None, trusted=None):
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    monkeypatch.delenv("CUTOVER_API_TOKEN", raising=False)
    for name, value in (("CUTOVER_BASE_URL", base_url), ("CUTOVER_CORE_URL", core_url), ("TRUSTED_API_HOSTS", trusted)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def _headers(api_key="token", core_url=None, base_url=None):
    return patch("cutover_mcp.clients.api._credentials_from_http_headers", return_value=(api_key, core_url, base_url))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "http://169.254.169.254",
        "http://10.0.0.1",
        "https://api.cutover.net.evil.com",
        "https://evil.com#.cutover.net",
        "https://x@api.cutover.net",
        "http://api.cutover.net",
    ],
)
async def test_over_http_get_client_refuses_an_untrusted_base_url_header(monkeypatch, base_url):
    _over_http(monkeypatch)

    with _headers(core_url="https://acme.cutover.com", base_url=base_url), pytest.raises(UntrustedHostError):
        await APIClientManager().get_client()


@pytest.mark.asyncio
async def test_over_http_get_client_refuses_an_untrusted_core_url_header(monkeypatch):
    _over_http(monkeypatch)

    with (
        _headers(core_url="https://x.internal.example.cutover.cloud", base_url="https://api.cutover.net"),
        pytest.raises(UntrustedHostError, match="Core-Url"),
    ):
        await APIClientManager().get_client()


@pytest.mark.asyncio
async def test_over_http_a_missing_token_is_refused_without_the_credentials_form(monkeypatch):
    _over_http(monkeypatch)
    elicited = AsyncMock(return_value=("token", "https://acme.cutover.com", None))

    with (
        _headers(api_key=None, core_url="https://acme.cutover.com"),
        patch("cutover_mcp.clients.api._credentials_from_elicitation", elicited),
        pytest.raises(ValueError, match="Authorization: Bearer"),
    ):
        await APIClientManager().get_client()

    elicited.assert_not_awaited()


@pytest.mark.asyncio
async def test_over_http_the_server_token_is_not_used_for_a_caller_without_one(monkeypatch):
    _over_http(monkeypatch)
    monkeypatch.setenv("CUTOVER_API_TOKEN", "server-token")

    with (
        _headers(api_key=None, core_url="https://acme.cutover.com"),
        pytest.raises(ValueError, match="Authorization: Bearer"),
    ):
        await APIClientManager().get_client()


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer token", "token"),
        ("bearer token", "token"),
        ("Bearer ", None),
        ("Basic dXNlcjpwYXNz", None),
        ("token", None),
    ],
)
def test_only_a_bearer_authorization_header_supplies_the_token(header, expected):
    request = MagicMock(headers={"authorization": header})

    with patch("fastmcp.server.dependencies.get_http_request", return_value=request):
        api_key, _, _ = _credentials_from_http_headers()

    assert api_key == expected


@pytest.mark.asyncio
async def test_over_http_get_client_refuses_an_untrusted_derived_api_host(monkeypatch):
    _over_http(monkeypatch, trusted="api.cutover.net,api.*.cutover.com")

    with (
        _headers(core_url="https://your-instance.dev.cutover.cloud"),
        pytest.raises(UntrustedHostError, match="derived from Core-Url"),
    ):
        await APIClientManager().get_client()


@pytest.mark.asyncio
async def test_over_http_get_client_accepts_a_production_instance(monkeypatch):
    _over_http(monkeypatch)
    mgr = APIClientManager()

    with _headers(core_url="https://acme.cutover.com"):
        client = await mgr.get_client()

    assert client.base_url == "https://api.cutover.net"
    await mgr.close_all()


@pytest.mark.asyncio
async def test_over_http_get_client_refuses_a_dev_instance_by_default(monkeypatch):
    _over_http(monkeypatch)

    with _headers(core_url="https://your-instance.dev.cutover.cloud"), pytest.raises(UntrustedHostError):
        await APIClientManager().get_client()


@pytest.mark.asyncio
async def test_over_http_get_client_accepts_a_dev_instance_when_its_api_host_is_trusted(monkeypatch):
    _over_http(monkeypatch, trusted="api.cutover.net,api.*.cutover.com,api.*.cutover.cloud")
    mgr = APIClientManager()

    with _headers(core_url="https://your-instance.dev.cutover.cloud"):
        client = await mgr.get_client()

    assert client.base_url == "https://api.dev.cutover.cloud"
    await mgr.close_all()


@pytest.mark.asyncio
async def test_stdio_get_client_still_allows_a_local_public_api(monkeypatch):
    monkeypatch.setenv("CUTOVER_BASE_URL", "http://localhost:9292")
    monkeypatch.setenv("CUTOVER_CORE_URL", "http://localhost:8000")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "development-token")
    mgr = APIClientManager()

    client = await mgr.get_client()

    assert client.base_url == "http://localhost:9292"
    await mgr.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
async def test_a_page_link_to_another_host_is_requested_from_the_api_host(monkeypatch, transport):
    monkeypatch.setenv("MCP_TRANSPORT", transport)
    client = APIClient("https://api.cutover.net", "token")

    with respx.mock(assert_all_called=False) as mock:
        api = mock.get("https://api.cutover.net/core/runbooks", params={"page": "2"}).mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        evil = mock.get(host="169.254.169.254").mock(return_value=httpx.Response(200, json={}))

        await client.request("GET", "http://169.254.169.254/core/runbooks?page=2")

    assert api.called
    assert not evil.called
    assert api.calls.last.request.headers["Authorization"] == "Bearer token"
    await client.aclose()


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed():
    client = APIClient("https://api.cutover.net", "token")

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.cutover.net/widgets/1").mock(
            return_value=httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        )
        metadata = mock.get(host="169.254.169.254").mock(return_value=httpx.Response(200, text="secret"))

        with pytest.raises(CutoverAPIError) as exc_info:
            await client.request("GET", "widgets/1")

    assert exc_info.value.status_code == 302
    assert not metadata.called
    await client.aclose()


@pytest.mark.asyncio
async def test_over_http_request_refuses_an_untrusted_client_before_sending(monkeypatch):
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    client = APIClient("https://10.0.0.1", "token")

    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().mock(return_value=httpx.Response(200, json={}))

        with pytest.raises(UntrustedHostError):
            await client.request("GET", "widgets/1")

    assert not route.called
    await client.aclose()


@pytest.mark.asyncio
async def test_token_and_response_bodies_are_not_logged(caplog):
    client = APIClient("https://api.cutover.net", "tok-SECRET-123")

    with caplog.at_level(logging.DEBUG), respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/a").mock(return_value=httpx.Response(422, text="internal-body-422"))
        mock.get("/b").mock(return_value=httpx.Response(503, text="internal-body-503"))
        mock.get("/c").mock(side_effect=httpx.ConnectError("refused"))
        for path in ("a", "b", "c"):
            with pytest.raises((CutoverAPIError, CutoverConnectionError)):
                await client.request("GET", path)

    assert "tok-SECRET-123" not in caplog.text
    assert "internal-body" not in caplog.text
    await client.aclose()


@pytest.mark.asyncio
async def test_get_client_checks_hosts_while_serving_http_whatever_mcp_transport_says(monkeypatch):
    monkeypatch.delenv("MCP_TRANSPORT", raising=False)

    with (
        patch("fastmcp.server.dependencies.get_http_request", return_value=MagicMock()),
        _headers(core_url="https://acme.cutover.com", base_url="http://169.254.169.254"),
        pytest.raises(UntrustedHostError),
    ):
        await APIClientManager().get_client()


@pytest.mark.asyncio
@pytest.mark.parametrize("core_url", ["https://", "https:///app", "#/app/acme"])
async def test_over_http_a_core_url_with_no_host_is_refused_not_dropped(monkeypatch, caplog, core_url):
    _over_http(monkeypatch)

    with (
        caplog.at_level(logging.WARNING),
        _headers(core_url=core_url, base_url="https://api.cutover.net"),
        pytest.raises(UntrustedHostError),
    ):
        await APIClientManager().get_client()

    assert "UNTRUSTED_HOST_REJECTED field=Core-Url" in caplog.text


@pytest.mark.asyncio
async def test_rejected_answers_from_the_credentials_form_are_forgotten(monkeypatch):
    for name in ("CUTOVER_API_TOKEN", "CUTOVER_CORE_URL", "CUTOVER_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    ctx = _mock_context(
        get_state_side_effect=[None, None, None],
        elicit_return_value=MagicMock(
            action="accept",
            data=CutoverCredentials(core_url="https://acme.example.com", api_token="token"),
        ),
    )
    ctx.delete_state = AsyncMock()

    with (
        patch("fastmcp.server.dependencies.get_context", return_value=ctx),
        pytest.raises(ValueError, match="Cannot derive"),
    ):
        await APIClientManager().get_client()

    forgotten = {call.args[0] for call in ctx.delete_state.await_args_list}
    assert forgotten == {"cutover_api_key", "cutover_core_url", "cutover_base_url"}


@pytest.mark.asyncio
async def test_over_stdio_a_core_url_with_no_host_is_still_ignored(monkeypatch):
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token")
    monkeypatch.setenv("CUTOVER_CORE_URL", "https://")
    monkeypatch.setenv("CUTOVER_BASE_URL", "http://localhost:9292")

    client = await APIClientManager().get_client()

    assert client.core_url is None


@pytest.mark.asyncio
async def test_rejections_are_logged_under_one_key(monkeypatch, caplog):
    _over_http(monkeypatch)

    with (
        caplog.at_level(logging.WARNING),
        _headers(core_url="https://acme.cutover.com", base_url="http://169.254.169.254"),
        pytest.raises(UntrustedHostError),
    ):
        await APIClientManager().get_client()

    assert "UNTRUSTED_HOST_REJECTED field=Base-Url" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "core_url",
    [
        "https://acme.cutover.com/#/app/acme/runbooks",
        "acme.cutover.com/#/app/acme",
        "https://acme.cutover.com/?tab=runbooks",
        "https://acme.cutover.com/",
    ],
)
async def test_over_http_get_client_accepts_an_instance_url_copied_from_the_browser(monkeypatch, core_url):
    _over_http(monkeypatch)
    mgr = APIClientManager()

    with _headers(core_url=core_url):
        client = await mgr.get_client()

    assert client.core_url == "https://acme.cutover.com"
    await mgr.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "core_url",
    ["https://evil.com#.acme.cutover.com", "https://evil.com\\@acme.cutover.com", "https://x@acme.cutover.com"],
)
async def test_over_http_get_client_still_refuses_a_disguised_instance_url(monkeypatch, core_url):
    _over_http(monkeypatch)

    with _headers(core_url=core_url, base_url="https://api.cutover.net"), pytest.raises(UntrustedHostError):
        await APIClientManager().get_client()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "core/runbooks/../workspaces",
        "core/runbooks/..",
        "core/runbooks/./1",
        "core/runbooks/%2e%2e/workspaces",
        "core/runbooks/1%2Ftasks",
        "core/runbooks/12 34",
        "core/runbooks/1#x",
        "core/runbooks/1\\..\\workspaces",
        "core/runbooks/1/..;/x",
        "core/runbooks/1;x",
        "core/runbooks/1:2",
        "core/runbooks/\uff0e\uff0e/workspaces",
        "https://api.cutover.net/core/runbooks/../workspaces?page=2",
        "https://api.cutover.net/core/runbooks/1;x?page=2",
    ],
)
async def test_request_refuses_a_path_that_resolves_elsewhere(endpoint):
    client = APIClient("https://api.cutover.net", "token")

    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().mock(return_value=httpx.Response(200, json={}))

        with pytest.raises(InvalidIDError):
            await client.request("GET", endpoint)

    assert not route.called
    await client.aclose()


@pytest.mark.asyncio
async def test_request_accepts_a_query_string_and_a_page_link():
    client = APIClient("https://api.cutover.net", "token")

    with respx.mock(base_url="https://api.cutover.net") as mock:
        route = mock.get("/core/runbooks").mock(return_value=httpx.Response(200, json={}))
        await client.request("GET", "core/runbooks?source_runbook_id=12")
        await client.request("GET", "https://api.cutover.net/core/runbooks?page%5Bnumber%5D=2")

    assert route.call_count == 2
    await client.aclose()


@pytest.mark.parametrize(
    ("template", "ids", "expected"),
    [
        ("core/runbooks/{}", ("123",), "core/runbooks/123"),
        ("core/runbooks/{}/tasks/{}", ("rb_1", "0f8fad5b-d9cb-469f-a165-70867728950e"), None),
        ("core/data_sources/{}", (42,), "core/data_sources/42"),
        ("core/runbooks?source_runbook_id={}", ("7",), "core/runbooks?source_runbook_id=7"),
    ],
)
def test_api_path_fills_in_plain_ids(template, ids, expected):
    assert api_path(template, *ids) == (expected or template.format(*ids))


@pytest.mark.parametrize(
    "bad_id",
    [
        "../workspaces",
        "..",
        ".",
        "1/tasks",
        "1?include=all",
        "1#x",
        "%2e%2e%2fworkspaces",
        "1%2Ftasks",
        "1%252Ftasks",
        "1\\tasks",
        "1&source_runbook_id=2",
        "1 2",
        "1\n",
        "\uff11\uff12",
        "",
        "x" * 129,
        None,
        True,
        1.5,
    ],
)
def test_api_path_refuses_an_id_with_path_syntax(bad_id):
    with pytest.raises(InvalidIDError, match="Invalid ID"):
        api_path("core/runbooks/{}", bad_id)


@pytest.mark.parametrize("bad_id", ["", "x" * 129])
def test_api_path_error_names_the_length_limit(bad_id):
    with pytest.raises(InvalidIDError, match="1 to 128"):
        api_path("core/runbooks/{}", bad_id)


def test_api_path_does_not_echo_a_long_id():
    with pytest.raises(InvalidIDError) as exc_info:
        api_path("core/runbooks/{}", "/" * 5000)

    assert len(str(exc_info.value)) < 200


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", [None, "streamable-http"])
@pytest.mark.parametrize("failure", [httpx.Response(503), httpx.Response(429), httpx.ReadTimeout("slow")])
async def test_a_failed_write_is_never_sent_twice(monkeypatch, transport, failure):
    """A timeout or 5xx does not prove the write did not happen, so it is not repeated."""
    if transport:
        monkeypatch.setenv("MCP_TRANSPORT", transport)
    client = APIClient("https://api.cutover.net", "token")
    mocked = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}

    with respx.mock(base_url="https://api.cutover.net") as mock:
        route = mock.post("/core/runbooks").mock(**mocked)

        with pytest.raises((CutoverAPIError, CutoverConnectionError)):
            await client.request("POST", "core/runbooks", json_data={"data": {}})

    assert route.call_count == 1
    await client.aclose()


async def _pooled_client(mgr, token):
    with _headers(api_key=token, core_url="https://acme.cutover.com"):
        return await mgr.get_client()


@pytest.mark.asyncio
async def test_the_pool_drops_and_closes_the_least_recently_used_client(monkeypatch):
    _over_http(monkeypatch)
    mgr = APIClientManager(max_clients=2)

    first = await _pooled_client(mgr, "token-1")
    second = await _pooled_client(mgr, "token-2")
    await first._get_client()
    assert await _pooled_client(mgr, "token-1") is first  # now the most recently used
    await _pooled_client(mgr, "token-3")

    assert len(mgr._clients) == 2
    assert await _pooled_client(mgr, "token-1") is first
    assert first._client is not None
    assert await _pooled_client(mgr, "token-2") is not second
    await mgr.close_all()


@pytest.mark.asyncio
async def test_a_dropped_client_finishes_its_request_before_closing(monkeypatch):
    _over_http(monkeypatch)
    mgr = APIClientManager(max_clients=1)
    busy = await _pooled_client(mgr, "token-1")

    async def evict_mid_request(request):
        await _pooled_client(mgr, "token-2")
        assert busy._client is not None
        return httpx.Response(200, json={"data": "ok"})

    with respx.mock(base_url="https://api.cutover.net") as mock:
        mock.get("/core/runbooks/1").mock(side_effect=evict_mid_request)
        response = await busy.request("GET", "core/runbooks/1")

    assert response == {"data": "ok"}
    assert busy._client is None
    await mgr.close_all()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("acme.cutover.com/#/app/x?next=https://acme.cutover.com", "https://acme.cutover.com"),
        ("HTTPS://acme.cutover.com/#/app", "https://acme.cutover.com"),
        ("http://localhost:3000/", "http://localhost:3000"),
        ("https://", None),
        ("   ", None),
    ],
)
def test_normalise_core_url_keeps_only_the_origin(raw, expected):
    assert normalise_core_url(raw) == expected


@pytest.mark.asyncio
async def test_over_http_an_untrusted_core_url_without_a_base_url_is_refused_and_logged(monkeypatch, caplog):
    _over_http(monkeypatch)

    with (
        caplog.at_level(logging.WARNING),
        _headers(core_url="https://evil.example"),
        pytest.raises(UntrustedHostError, match="Core-Url"),
    ):
        await APIClientManager().get_client()

    assert "UNTRUSTED_HOST_REJECTED field=Core-Url" in caplog.text


@pytest.mark.asyncio
async def test_log_lines_leave_out_a_page_links_query(caplog):
    client = APIClient("https://api.example.com", "token")

    with respx.mock(base_url="https://api.example.com") as mock:
        mock.get("/core/users").mock(return_value=httpx.Response(404))
        with caplog.at_level(logging.WARNING, logger="cutover_mcp.clients.api"), pytest.raises(CutoverAPIError):
            await client.request("GET", "https://api.example.com/core/users?query=QUERY-SECRET&page=2")

    assert "API error 404 for https://api.example.com/core/users" in caplog.text
    assert "QUERY-SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_transport_failures_are_logged_by_type_not_message(caplog):
    client = APIClient("https://api.example.com", "token")
    # What h11 raises for a token holding a newline: the message quotes the Authorization header.
    error = httpx.LocalProtocolError("Illegal header value b'Bearer TOKEN-SECRET\\nx'")

    with respx.mock(base_url="https://api.example.com") as mock:
        mock.get("/core/users").mock(side_effect=error)
        with caplog.at_level(logging.WARNING, logger="cutover_mcp.clients.api"), pytest.raises(CutoverConnectionError):
            await client.request("GET", "core/users")

    assert "TOKEN-SECRET" not in caplog.text
    assert "API request failed for https://api.example.com/core/users: LocalProtocolError" in caplog.text


@pytest.mark.asyncio
async def test_a_request_while_a_dropped_client_is_closing_gets_a_fresh_transport(monkeypatch):
    """A tool that keeps its client across a polling sleep can be dropped from the pool while
    idle; its next request must not use the transport that is still closing."""
    _over_http(monkeypatch)
    mgr = APIClientManager(max_clients=1)
    idle = await _pooled_client(mgr, "token-1")
    closing, release = asyncio.Event(), asyncio.Event()

    class SlowClose(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise AssertionError("the closing transport was used")

        async def aclose(self):
            closing.set()
            await release.wait()

    idle._client = httpx.AsyncClient(transport=SlowClose())
    evict = asyncio.create_task(_pooled_client(mgr, "token-2"))
    await closing.wait()

    try:
        with respx.mock(base_url="https://api.cutover.net") as mock:
            mock.get("/core/data_sources/1").mock(return_value=httpx.Response(200, json={"data": "ok"}))
            response = await idle.request("GET", "core/data_sources/1")
    finally:
        release.set()
        await evict

    assert response == {"data": "ok"}
    assert idle._client is None
    await mgr.close_all()


@pytest.mark.asyncio
async def test_a_caller_cancelled_while_a_dropped_client_closes_still_closes_its_connections(monkeypatch):
    """The dropped client has left the pool by then, so nothing else would close what is left."""
    connections: set[asyncio.StreamWriter] = set()
    all_connected, all_closed = asyncio.Event(), asyncio.Event()

    async def serve(reader, writer):
        connections.add(writer)
        if len(connections) == 3:
            all_connected.set()
        try:
            while await reader.readline():
                while (await reader.readline()).strip():
                    pass
                await all_connected.wait()  # held, so each concurrent request needs its own connection
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
        finally:
            connections.discard(writer)
            writer.close()
            if not connections:
                all_closed.set()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    monkeypatch.setenv("CUTOVER_BASE_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    monkeypatch.setenv("CUTOVER_CORE_URL", "")
    monkeypatch.setenv("CUTOVER_API_TOKEN", "token-1")
    mgr = APIClientManager(max_clients=1)
    dropped = await mgr.get_client()
    await asyncio.gather(*(dropped.request("GET", "core/runbooks/1") for _ in range(3)))
    assert len(connections) == 3

    monkeypatch.setenv("CUTOVER_API_TOKEN", "token-2")
    evicting = asyncio.create_task(mgr.get_client())
    while dropped._client is not None:  # until the close of the dropped client has started
        await asyncio.sleep(0)
    evicting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await evicting

    try:
        await asyncio.wait_for(all_closed.wait(), timeout=2)
    finally:
        server.close()
        await mgr.close_all()
