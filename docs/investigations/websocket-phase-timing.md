# WebSocket connection phase timing

For [issue #176](https://github.com/ibasebcast/ha-alarmdotcom/issues/176), the existing event-reader log identifies an overall handshake timeout but does not identify where connection establishment stalled. The integration now provides an opt-in DEBUG logger:

```yaml
logger:
  logs:
    custom_components.alarmdotcom.websocket_timing: debug
```

The same logger can be enabled temporarily using Home Assistant's logger action. No timing logs are emitted at the default log level. Capture one naturally occurring failure and recovery, then return this logger to `warning`. No account sign-in, panel operation or network change is required to enable the logger.

Example timing line, with synthetic numeric values:

```text
[WS TIMING] attempt=12 phase=upgrade_response elapsed=9.802s total=10.001s outcome=cancelled
```

The attempt number is an in-process counter, not an account/device ID. `elapsed` measures time in the named phase; `total` measures time since this connection attempt began. Completed-phase lines precede a single final outcome. Multiple `connection_setup` lines can occur around DNS; each line measures its own segment rather than a cumulative stage total.

| Phase | Meaning |
|---|---|
| `request_start` | The wrapper has started but aiohttp has not started its HTTP request |
| `request_preparation` | HTTP request preparation before connector events |
| `connector_wait` | Waiting for a free connection slot |
| `dns` | Hostname resolution is in progress |
| `connection_setup` | Connection creation, including TCP/TLS; DNS has a separate phase when aiohttp emits its resolution hooks |
| `request_send` | A connection is ready and the upgrade request headers are being sent |
| `upgrade_response` | Request headers were sent; waiting for the HTTP upgrade response |
| `upgrade_validation` | Response headers arrived; aiohttp is checking the WebSocket upgrade |

TCP and TLS are combined because aiohttp's public trace hooks do not expose separate milestones. The logger does not infer that a connection setup stall is specifically TLS or TCP. DNS cache hits may not emit a DNS resolution phase.

Outcomes are `connected`, `failed` or `cancelled`. The event reader's outer connection timeout reaches this wrapper as cancellation, so correlate `outcome=cancelled` with its existing `WebSocket handshake failed ... (TimeoutError)` message. Cancellation can also come from unloading or stopping the integration. A connected outcome ends timing before the live event stream starts.

Only fixed phase/outcome labels, elapsed durations and a numeric counter are logged. Trace parameters, hostnames, URLs, query strings, headers, token values, payloads and exception messages are never inspected or printed by this logger. Other debug loggers have their own privacy characteristics; share only the timing lines and sanitized relevant event-reader lines. Ordinary REST requests on the shared session are excluded by a task-local attempt context, rather than identifying requests by URL.

This change adds observation without altering connection deadlines, token rotation, authentication, retry policy, heartbeat or session ownership. Synthetic loopback regressions verify DNS/connector/upgrade stalls, success, cancellation and privacy; no live outage was captured to establish the cause of #176.
