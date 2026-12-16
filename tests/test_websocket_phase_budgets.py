"""Separate connection/read deadlines match the app without an aggregate cutoff."""
# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
import contextlib
import socket
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
import _pyalarmdotcomajax as library
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.websocket import client as ws_module
from aiohttp import web
from aiohttp.abc import AbstractResolver

from custom_components.alarmdotcom import hub as hub_module


class DelayedResolver(AbstractResolver):
    """Delay resolution without contacting an external resolver."""

    def __init__(self, delay):
        self.delay = delay

    async def resolve(self, host, port=0, family=socket.AF_INET):
        """Resolve the synthetic host to loopback."""
        await asyncio.sleep(self.delay)
        return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

    async def close(self):
        """No external resolver resources are owned."""


@pytest.mark.enable_socket
@pytest.mark.parametrize("kind", ["base", "ha"])
@pytest.mark.parametrize("case", ["combined", "connect_stall", "read_stall", "cancel", "stream_idle"])
async def test_socket_phase_budgets_and_shared_session_lifecycle(hass, monkeypatch, kind, case):
    """Accept individually bounded phases and preserve the owning REST client."""
    budget = 0.3
    for module in [library, hub_module]:
        monkeypatch.setattr(module, "WS_CONNECT_TIMEOUT_S", budget)
        monkeypatch.setattr(module, "WS_UPGRADE_READ_TIMEOUT_S", budget)
    monkeypatch.setattr(ws_module, "WS_CONNECT_TIMEOUT_S", budget)
    monkeypatch.setattr(ws_module.random, "random", lambda: 0.0)
    release = asyncio.Event()
    sent = asyncio.Event()
    observed = []

    async def upgrade(request):
        observed.append((request.headers.get("X-Synthetic"), request.cookies.get("session")))
        sent.set()
        if case in {"read_stall", "cancel"}:
            await release.wait()
        elif case == "combined":
            await asyncio.sleep(0.2)
        response = web.WebSocketResponse()
        try:
            await response.prepare(request)
        except (ConnectionResetError, AssertionError):
            return web.Response(status=499)
        if case == "stream_idle":
            await asyncio.sleep(0.45)
            await response.send_str("synthetic-event")
        await response.close()
        return response

    async def health(request):
        return web.Response(text="healthy")

    app = web.Application()
    app.router.add_get("/", upgrade)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    connector = aiohttp.TCPConnector(resolver=DelayedResolver(0.6 if case == "connect_stall" else 0.2 if case == "combined" else 0))
    borrowed = []
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        endpoint = f"http://synthetic.invalid:{runner.addresses[0][1]}"
        jar = aiohttp.CookieJar(unsafe=True)
        jar.update_cookies({"session": "synthetic-cookie"})
        async with aiohttp.ClientSession(connector=connector, cookie_jar=jar, headers={"X-Synthetic": "synthetic-header"}, timeout=aiohttp.ClientTimeout(total=7), trust_env=False) as source:
            bridge = AlarmBridge("synthetic", "synthetic") if kind == "base" else hub_module._AlarmBridgeWithHeartbeat("synthetic", "synthetic", hass=hass)
            bridge._websession = source
            bridge.request_reconcile = MagicMock()
            if kind == "ha":
                def create(_hass, **options):
                    assert options.pop("auto_cleanup") is False
                    session = aiohttp.ClientSession(connector=source.connector, **options)
                    borrowed.append(session)
                    return session
                monkeypatch.setattr(hub_module, "async_create_clientsession", create)
            if case == "combined":
                # Exercise the actual reader too: the old aggregate deadline
                # would abort this 0.4-second handshake at 0.3 seconds.
                bridge.get = AsyncMock(return_value=SimpleNamespace(value="synthetic-token", metadata={"endpoint": endpoint}))
                reader = ws_module.WebSocketClient(bridge)
                reader._read_messages = AsyncMock(side_effect=asyncio.CancelledError)
                started = time.monotonic()
                with pytest.raises(asyncio.CancelledError):
                    async with asyncio.timeout(2):
                        await reader._event_reader()
                assert time.monotonic() - started > budget
                assert bridge.get.await_count == 1
                reader._read_messages.assert_awaited_once()
            elif case == "stream_idle":
                async with asyncio.timeout(2), bridge.ws_connect(endpoint + "/") as response:
                    assert await response.receive_str() == "synthetic-event"
            elif case == "cancel":
                async def connect():
                    async with bridge.ws_connect(endpoint + "/"):
                        pass
                task = asyncio.create_task(connect())
                await sent.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(2), bridge.ws_connect(endpoint + "/"):
                        pass
            assert source.closed is False
            assert connector.closed is False
            assert source.timeout.total == 7
            assert all(session.closed for session in borrowed)
            async with source.get(endpoint + "/health") as response:
                assert await response.text() == "healthy"
            if case != "connect_stall":
                assert observed == [("synthetic-header", "synthetic-cookie")]
    finally:
        release.set()
        await runner.cleanup()
        await connector.close()


async def test_ha_socket_session_borrows_actual_ha_connector(hass, monkeypatch):
    """Retain HA middleware/factory handling and leave the owning client open."""
    from_factory = hub_module.async_create_clientsession(hass, connector_owner=False)
    bridge = hub_module._AlarmBridgeWithHeartbeat("synthetic", "synthetic", hass=hass)
    bridge._websession = from_factory
    captured = []

    @contextlib.asynccontextmanager
    async def timed(session, url, **kwargs):
        captured.append(session)
        assert session.connector is from_factory.connector
        assert session.cookie_jar is from_factory.cookie_jar
        assert dict(session.headers) == dict(from_factory.headers)
        assert session.timeout.connect == 10
        assert session.timeout.sock_read == 10
        assert session.timeout.total is None
        yield "synthetic-socket"

    monkeypatch.setattr(hub_module, "timed_websocket_connect", timed)
    try:
        async with bridge.ws_connect("wss://synthetic.invalid/") as response:
            assert response == "synthetic-socket"
        assert captured[0].closed
        assert not from_factory.closed
        assert not from_factory.connector.closed
    finally:
        from_factory.detach()
