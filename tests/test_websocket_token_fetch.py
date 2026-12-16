"""Token retrieval must succeed before a WebSocket handshake can begin."""
from __future__ import annotations

# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from _pyalarmdotcomajax.exceptions import AuthenticationFailed, OtpRequired, ServiceUnavailable, UnexpectedResponse
from _pyalarmdotcomajax.websocket import client as ws_module
from _pyalarmdotcomajax.websocket.client import WebSocketClient, WebSocketState

ENDPOINT = "wss://socket.example.test"
TOKEN = "synthetic-fresh-token"
BAD_RESPONSES = [
    SimpleNamespace(value=value, metadata={"endpoint": ENDPOINT})
    for value in [None, "", " \t\n", False, 123, [], {}]
] + [
    SimpleNamespace(value=TOKEN, metadata=metadata)
    for metadata in [None, {}, {"endpoint": None}, {"endpoint": ""}, {"endpoint": "  "}, {"endpoint": 123}]
]


def make_client():
    """Seed stale credentials to ensure a failure cannot reuse them."""
    client = WebSocketClient(MagicMock())
    client._token = "synthetic-stale-token"
    client._ws_endpoint = "wss://stale.example.test"
    return client


@pytest.mark.parametrize("response", BAD_RESPONSES)
async def test_invalid_token_response_never_connects_and_retries(response, monkeypatch):
    """Drive the real reader from invalid metadata to one fresh handshake."""
    await assert_reader_recovers(response, monkeypatch)


@pytest.mark.parametrize("failure", [ServiceUnavailable("synthetic-secret"), UnexpectedResponse("synthetic-secret")])
async def test_failed_token_fetch_never_connects_and_retries(failure, monkeypatch, caplog):
    """Transient token failures use backoff and do not become fatal errors."""
    with caplog.at_level("DEBUG", logger=ws_module.__name__):
        await assert_reader_recovers(failure, monkeypatch)
    assert "synthetic-secret" not in caplog.text
    assert "Fatal Error" not in caplog.text
    assert "token fetch failed" in caplog.text


async def assert_reader_recovers(first_result, monkeypatch):
    """Keep rejected tokens out of the connection context."""
    client = make_client()
    valid = SimpleNamespace(value=TOKEN, metadata={"endpoint": ENDPOINT})
    client._bridge.get = AsyncMock(side_effect=[first_result, valid])
    client._set_state = MagicMock(wraps=client._set_state)
    monkeypatch.setattr(ws_module.random, "random", lambda: 0.0)
    connections = []

    @contextlib.asynccontextmanager
    async def connect(url):
        connections.append(url)
        # A handshake is permitted only after the second, valid token fetch.
        assert client._bridge.get.await_count == 2
        yield MagicMock()

    client._bridge.ws_connect = connect
    client._read_messages = AsyncMock(side_effect=asyncio.CancelledError)
    try:
        with pytest.raises(asyncio.CancelledError):
            await client._event_reader()
    finally:
        pending = list(client._background_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    assert connections == [f"{ENDPOINT}/?f=1&auth={TOKEN}"]
    states = [call.args[0] for call in client._set_state.call_args_list]
    assert WebSocketState.DISCONNECTED in states
    assert WebSocketState.WAITING in states
    assert states[-1] == WebSocketState.RECONNECTED


@pytest.mark.parametrize("failure", [ServiceUnavailable("synthetic"), UnexpectedResponse("synthetic"), asyncio.CancelledError()])
async def test_authentication_clears_stale_state_on_failure(failure):
    """No credentials from the previous socket survive a failed fetch."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=failure)
    with pytest.raises(type(failure)):
        await client._authenticate()
    assert client._token is None
    assert client._ws_endpoint is None
    client._bridge.ws_connect.assert_not_called()


async def test_valid_token_and_endpoint_are_committed_together():
    """Keep opaque successful token data unchanged."""
    client = make_client()
    client._bridge.get = AsyncMock(return_value=SimpleNamespace(value=TOKEN, metadata={"endpoint": ENDPOINT}))
    await client._authenticate()
    assert client._token == TOKEN
    assert client._ws_endpoint == ENDPOINT
    client._bridge.get.assert_awaited_once_with(path="websockets/token", id=None, mini_response=True)


async def test_otp_required_still_propagates_without_a_connection():
    """A missing user verification step must not enter the ordinary retry loop."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=OtpRequired([]))
    with pytest.raises(OtpRequired):
        await client._event_reader()
    client._bridge.ws_connect.assert_not_called()
    assert client._token is None
    assert client._ws_endpoint is None


async def test_authentication_rejection_does_not_start_a_connection(monkeypatch):
    """Preserve the existing auth retry path without attempting an invalid socket."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=[AuthenticationFailed("synthetic"), asyncio.CancelledError()])
    monkeypatch.setattr(ws_module.random, "random", lambda: 0.0)
    with pytest.raises(asyncio.CancelledError):
        await client._event_reader()
    client._bridge.ws_connect.assert_not_called()


async def test_repeated_failed_fetches_never_open_a_socket(monkeypatch):
    """Keep retrying token retrieval without using cached socket credentials."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=[
        ServiceUnavailable("synthetic"), BAD_RESPONSES[0],
        UnexpectedResponse("synthetic"), asyncio.CancelledError(),
    ])
    monkeypatch.setattr(ws_module.random, "random", lambda: 0.0)
    with pytest.raises(asyncio.CancelledError):
        await client._event_reader()
    assert client._bridge.get.await_count == 4
    client._bridge.ws_connect.assert_not_called()
    assert client._token is None
    assert client._ws_endpoint is None
