"""Connection lifecycle regressions from the full Android/web comparison."""
# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from yarl import URL
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.websocket import client as ws

SECRET = "synthetic-private-value"


def client():
    """Create an isolated reader with no live network implementation."""
    return ws.WebSocketClient(MagicMock(initialized=True))


async def cleanup(instance, tasks=()):
    """Drain worker cancellation and delayed callbacks after a test."""
    pending = [*tasks, *instance._background_tasks]
    instance.stop()
    await asyncio.gather(*pending, return_exceptions=True)
    await asyncio.sleep(0)


async def test_token_query_encoding_preserves_endpoint_path_and_parameters():
    """Encode opaque tokens like the app URL builder, rather than interpolation."""
    instance = client()
    token = "opaque+token/&?=# %"
    endpoint = "wss://socket.example.test/events?region=synthetic"
    instance._bridge.get = AsyncMock(return_value=SimpleNamespace(value=token, metadata={"endpoint": endpoint}))
    attempted = []

    @contextlib.asynccontextmanager
    async def connect(url):
        attempted.append(URL(url))
        raise asyncio.CancelledError
        yield

    instance._bridge.ws_connect = connect
    with pytest.raises(asyncio.CancelledError):
        await instance._event_reader()
    assert attempted[0].path == "/events"
    assert attempted[0].query["auth"] == token
    assert attempted[0].query["region"] == "synthetic"
    assert attempted[0].query["f"] == "1"


@pytest.mark.parametrize("endpoint", ["not a URL", "file:///private", "wss://[bad", "wss://user:private@socket.example.test", "wss://socket.example.test/#private"])
async def test_invalid_endpoint_retries_without_handshake(endpoint, monkeypatch):
    """Treat unusable socket metadata as a response failure, without leaking it."""
    instance = client()
    instance._bridge.get = AsyncMock(side_effect=[SimpleNamespace(value=SECRET, metadata={"endpoint": endpoint}), asyncio.CancelledError()])
    instance._bridge.ws_connect.side_effect = AssertionError("No handshake expected")
    monkeypatch.setattr(ws.random, "random", lambda: 0)
    with pytest.raises(asyncio.CancelledError):
        await instance._event_reader()
    instance._bridge.ws_connect.assert_not_called()


async def test_old_worker_failure_cannot_stop_a_new_run():
    """A task finishing after stop/reinitialize belongs only to its old run."""
    instance = client()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    async def reader():
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.Event().wait()
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise RuntimeError(SECRET) from None

    async def blocked():
        await asyncio.Event().wait()

    instance._event_reader = reader
    instance._event_processor = blocked
    instance._keep_alive = blocked
    await instance.initialize()
    await started.wait()
    old = list(instance._background_tasks)
    instance.stop()
    await cancelled.wait()
    await instance.initialize()
    new = list(instance._background_tasks)
    try:
        release.set()
        await asyncio.gather(*old, return_exceptions=True)
        await asyncio.sleep(0)
        assert instance._initialized
        assert all(not task.done() for task in new)
    finally:
        release.set()
        await cleanup(instance, [*old, *new])


async def test_account_close_waits_for_socket_worker_cleanup():
    """Finish socket cleanup before detaching the account HTTP client."""
    instance = client()
    started = asyncio.Event()
    drained = asyncio.Event()

    async def reader():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            drained.set()

    async def blocked():
        await asyncio.Event().wait()

    instance._event_reader = reader
    instance._event_processor = blocked
    instance._keep_alive = blocked
    await instance.initialize()
    await started.wait()
    tasks = list(instance._background_tasks)
    bridge = AlarmBridge("synthetic", "synthetic")
    bridge._ws_controller = instance
    try:
        await bridge.close()
        assert drained.is_set()
        assert all(task.done() for task in tasks)
        assert instance._background_tasks == []
    finally:
        await cleanup(instance, tasks)


async def test_reconnect_notification_is_cancelled_on_state_change(monkeypatch):
    """An earlier socket must not publish stability for a replacement socket."""
    instance = client()
    gates = []

    async def pause(_delay):
        gate = asyncio.Event()
        gates.append(gate)
        await gate.wait()

    monkeypatch.setattr(ws, "asyncio", SimpleNamespace(sleep=pause, create_task=asyncio.create_task, Task=asyncio.Task, Queue=asyncio.Queue))
    instance._set_state(ws.WebSocketState.RECONNECTED)
    await asyncio.sleep(0)
    first = instance._background_tasks[-1]
    instance._set_state(ws.WebSocketState.DISCONNECTED)
    instance._set_state(ws.WebSocketState.RECONNECTED)
    await asyncio.sleep(0)
    second = instance._background_tasks[-1]
    try:
        assert first.cancelled()
        gates[-1].set()
        await second
        await asyncio.sleep(0)
        assert instance._background_tasks == []
        emitted = [call.args[0].current_state for call in instance._bridge.events.publish.call_args_list]
        assert emitted.count(ws.WebSocketState.RECONNECTED) == 1
    finally:
        await cleanup(instance, [first, second])


async def test_planned_rotation_is_not_connected_while_fetching_token(monkeypatch):
    """Do not claim a live transport while the replacement token is pending."""
    instance = client()
    pending = asyncio.Event()
    calls = 0

    async def get(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            pending.set()
            await asyncio.Event().wait()
        return SimpleNamespace(value="synthetic", metadata={"endpoint": "wss://socket.example.test"})

    @contextlib.asynccontextmanager
    async def connect(url):
        yield MagicMock()

    instance._bridge.get = get
    instance._bridge.ws_connect = connect
    async def read(_socket):
        await asyncio.Event().wait()
    instance._read_messages = read
    monkeypatch.setattr(ws, "WS_TOKEN_LIFETIME_S", 0.01)
    task = asyncio.create_task(instance._event_reader())
    try:
        await asyncio.wait_for(pending.wait(), timeout=1)
        assert not instance.connected
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_rotation_budget_includes_token_request_time(monkeypatch):
    """Count token age conservatively from the start of its retrieval."""
    instance = client()
    clock = [100.0]
    recorded = []
    real_timeout = asyncio.timeout

    def timeout(delay):
        recorded.append(delay)
        return real_timeout(delay)

    async def get(**kwargs):
        clock[0] += 20
        return SimpleNamespace(value="synthetic", metadata={"endpoint": "wss://socket.example.test"})

    @contextlib.asynccontextmanager
    async def connect(url):
        clock[0] += 30
        yield MagicMock()

    instance._bridge.get = get
    instance._bridge.ws_connect = connect
    instance._read_messages = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(ws, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ws, "asyncio", SimpleNamespace(timeout=timeout, sleep=asyncio.sleep, create_task=asyncio.create_task))
    monkeypatch.setattr(ws, "WS_TOKEN_LIFETIME_S", 100)
    with pytest.raises(asyncio.CancelledError):
        await instance._event_reader()
    assert recorded == [ws.WS_TOKEN_FETCH_TIMEOUT_S, 50]


@pytest.mark.parametrize("message", [aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, 1000, SECRET), aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, RuntimeError(SECRET), None), aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, SECRET.encode(), None)])
async def test_transport_logs_never_print_message_data(message, caplog):
    """Close reasons, binary data and error messages may all contain secrets."""
    instance = client()
    async def messages():
        yield message
    with caplog.at_level("DEBUG", logger=ws.__name__):
        await instance._read_messages(messages())
    assert SECRET not in caplog.text
    assert all(record.exc_info is None for record in caplog.records if record.name == ws.__name__)


@pytest.mark.parametrize("payload", [SECRET, json.dumps({"private": SECRET})])
async def test_processor_logs_never_print_payloads(payload, caplog):
    """Unknown and malformed events must not disclose source values."""
    instance = client()
    instance._event_queue.get = AsyncMock(side_effect=[payload, asyncio.CancelledError()])
    with caplog.at_level("DEBUG", logger=ws.__name__), pytest.raises(asyncio.CancelledError):
        await instance._event_processor()
    assert SECRET not in caplog.text
    assert all(record.exc_info is None for record in caplog.records if record.name == ws.__name__)


async def test_fatal_reader_error_log_is_private(caplog):
    """Propagate a fatal exception without logging its signed URL/message."""
    instance = client()
    instance._bridge.get = AsyncMock(side_effect=RuntimeError(SECRET))
    with caplog.at_level("DEBUG", logger=ws.__name__), pytest.raises(RuntimeError, match=SECRET):
        await instance._event_reader()
    assert SECRET not in caplog.text
    assert all(record.exc_info is None for record in caplog.records if record.name == ws.__name__)


async def test_late_token_response_cannot_replace_new_run_credentials():
    """Fence a successful token response from an invalidated run."""
    instance = client()
    entered, release = asyncio.Event(), asyncio.Event()

    async def old_response(**kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(value="old-token", metadata={"endpoint": "wss://old.example.test"})

    instance._bridge.get = old_response
    old = asyncio.create_task(instance._authenticate())
    await entered.wait()
    instance.stop()
    instance._bridge.get = AsyncMock(return_value=SimpleNamespace(
        value="new-token", metadata={"endpoint": "wss://new.example.test"}))
    await instance._authenticate()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await old
    assert instance._token == "new-token"
    assert instance._ws_endpoint == "wss://new.example.test"


async def test_stop_discards_pending_events():
    """Never replay queued events into a replacement run."""
    instance = client()
    instance._event_queue.put_nowait("old event")
    instance.stop()
    assert instance._event_queue.empty()


async def test_async_stop_drains_previously_cancelled_workers():
    """A prior synchronous stop must not hide in-flight cleanup from close."""
    instance = client()
    entered, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def worker():
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            await release.wait()
            drained.set()

    task = asyncio.create_task(worker())
    instance._background_tasks.append(task)
    await entered.wait()
    instance.stop()
    closing = asyncio.create_task(instance.async_stop())
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await closing
    assert drained.is_set()
    assert not instance._stopping_tasks
