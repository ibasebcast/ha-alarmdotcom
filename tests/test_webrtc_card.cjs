// Exercise the real card lifecycle without a camera or browser credentials.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");

function loadCard() {
  const timers = new Map();
  const delays = new Map();
  const clock = { now: 1000000 };
  let serial = 0;
  let Card;
  const listeners = new Map();
  const document = {
    addEventListener: (name, fn) => listeners.set(name, fn),
    removeEventListener: (name, fn) => { if (listeners.get(name) === fn) listeners.delete(name); },
  };
  const context = {
    HTMLElement: class {}, document, console,
    Date: class extends Date { static now() { return clock.now; } },
    performance: { now: () => clock.now },
    setTimeout: (fn, delay) => { timers.set(++serial, fn); delays.set(serial, delay); return serial; },
    clearTimeout: (id) => timers.delete(id),
    clearInterval: () => {},
    customElements: { get: () => undefined, define: (_name, cls) => { Card = cls; } },
  };
  vm.runInNewContext(fs.readFileSync("custom_components/alarmdotcom/www/alarm-webrtc-card.js", "utf8"), context);
  const card = new Card();
  card.isConnected = true;
  return { card, timers, delays, clock, document, context, listeners };
}

test("rotation preserves the current stream and resumes the same video", () => {
  const { card, timers } = loadCard();
  let played = 0;
  const video = { srcObject: {}, paused: true, play: () => { played++; return Promise.resolve(); } };
  card.querySelector = () => video;
  card.pc = { close: () => assert.fail("rotation must not close the peer") };
  card.disconnectedCallback();
  assert.equal(timers.size, 1);
  card.connectedCallback();
  assert.equal(timers.size, 0);
  assert.equal(played, 1);
});

test("actual card removal closes transports and invalidates outstanding credentials", () => {
  const { card, timers } = loadCard();
  let closed = 0;
  card.pc = { close: () => { closed++; } };
  card.ws = { close: () => { closed++; } };
  card._secureConfig = { private: "token" };
  card.isConnected = false;
  card.disconnectedCallback();
  [...timers.values()][0]();
  assert.equal(closed, 2);
  assert.equal(card._secureConfig, null);
  assert.equal(card._requestSerial, 1);
});

test("fullscreen uses standard API and falls back to the iPhone player", async () => {
  const { card, document } = loadCard();
  let entered = 0;
  card.querySelector = (name) => name === "ha-card" ? { requestFullscreen: async () => { entered++; } } : {};
  await card._toggleFullscreen();
  assert.equal(entered, 1);
  let exited = 0;
  document.fullscreenElement = {};
  document.exitFullscreen = async () => { exited++; };
  await card._toggleFullscreen();
  assert.equal(exited, 1);
  document.fullscreenElement = null;
  card.querySelector = (name) => name === "video" ? { webkitEnterFullscreen: () => { entered++; } } : {};
  await card._toggleFullscreen();
  assert.equal(entered, 2);
});

test("Janus websocket opening resolves after an open event", async () => {
  const { card, context } = loadCard();
  let socket;
  context.WebSocket = class { constructor() { socket = this; } close() {} };
  const connection = card._connectJanusWebSocket("wss://example.test");
  socket.onopen();
  assert.equal(await connection, socket);
});

test("late Janus connection cannot replace the current stream", async () => {
  const { card, context } = loadCard();
  context.RTCPeerConnection = class {};
  card.querySelector = () => ({});
  let resolveSocket;
  card._openJanusWebSocket = () => new Promise((resolve) => { resolveSocket = resolve; });
  const opening = card._startJanus({});
  card._streamGeneration++;
  let closed = false;
  resolveSocket({ close: () => { closed = true; } });
  await opening;
  assert.equal(closed, true);
  assert.equal(card.ws, null);
});


test("legacy token rejection closes transports and retries with newly requested credentials", async () => {
  const { card, context, timers } = loadCard();
  let closed = 0;
  context.RTCPeerConnection = class { close() { closed++; } };
  let socket;
  context.WebSocket = class { constructor() { socket = this; } close() { closed++; } };
  card.querySelector = () => ({});
  card.renderPlaceholder = () => {};
  card.config = { entity: "camera.test" };
  const oldConfig = { signallingServerUrl: "wss://example.test", signallingServerToken: "old", cameraAuthToken: "old" };
  card._secureConfig = oldConfig;
  card._currentConfig = oldConfig;
  card._connecting = true;
  await card._startLegacy(oldConfig);
  const lateMessage = socket.onmessage;
  await socket.onmessage({ data: JSON.stringify({ error: "Invalid token!" }) });
  assert.equal(closed, 2);
  assert.equal(card._secureConfig, null);
  assert.equal(card._currentConfig, null);
  assert.equal(card._connecting, false);
  assert.equal(timers.size, 1);
  // A queued close/error from the old stream must not consume another retry.
  await lateMessage({ data: JSON.stringify({ error: "Invalid token!" }) });
  assert.equal(card._retryCount, 1);
  let requested = 0;
  card._requestTokens = () => { requested++; };
  [...timers.values()][0]();
  assert.equal(requested, 1);
});

test("identical refreshed configuration can restart a closed stream", () => {
  const { card } = loadCard();
  const config = { signallingServerUrl: "wss://example.test", signallingServerToken: "same", cameraAuthToken: "same" };
  card.config = { entity: "camera.test" };
  card._secureConfig = config;
  card._currentConfig = config;
  card.renderVideo = () => {};
  let started = 0;
  card.startStream = () => { started++; };
  card.hass = { states: { "camera.test": {} } };
  assert.equal(started, 1);
});

test("dashboard return requests credentials and ignores the removed card's pending response", async () => {
  const { card, timers } = loadCard();
  card.config = { entity: "camera.test" };
  card.renderPlaceholder = () => {};
  card.querySelector = () => null;
  let resolveOld;
  let calls = 0;
  const hass = { states: { "camera.test": {} }, connection: { sendMessagePromise: () => {
    calls++;
    return new Promise((resolve) => { resolveOld = resolve; });
  } } };
  card.hass = hass;
  const staleResolve = resolveOld;
  card.isConnected = false;
  card.disconnectedCallback();
  timers.get(card._disconnectGrace)();
  // HA state updates while absent must not start new sessions.
  card.hass = hass;
  assert.equal(calls, 1);
  card.isConnected = true;
  card.connectedCallback();
  assert.equal(calls, 2);
  staleResolve({ signallingServerUrl: "wss://example.test", signallingServerToken: "stale", cameraAuthToken: "stale" });
  await Promise.resolve();
  assert.equal(card._secureConfig, null);
  assert.equal(card._requesting, true);
});

test("retry budget survives state updates and stops repeated token failures", () => {
  const { card, timers } = loadCard();
  card.config = { entity: "camera.test" };
  card.renderPlaceholder = () => {};
  let exhausted = 0;
  card._showReconnectButton = () => { exhausted++; };
  card._retryCount = card._maxRetries;
  card._scheduleRetry("Signaling rejected session");
  card._hass = { states: { "camera.test": {} }, connection: { sendMessagePromise: () => assert.fail("retry budget exhausted") } };
  card.hass = card._hass;
  assert.equal(exhausted, 1);
  assert.equal(timers.size, 0);
});


test("Janus rejection also discards credentials before retrying", async () => {
  const { card, context, timers } = loadCard();
  context.RTCPeerConnection = class { close() {} };
  context.WebSocket = { OPEN: 1 };
  const socket = { readyState: 1, send() {}, close() {} };
  card._openJanusWebSocket = async () => socket;
  card.querySelector = () => ({});
  card.renderPlaceholder = () => {};
  card._secureConfig = { janusToken: "synthetic-old" };
  await card._startJanus(card._secureConfig);
  await socket.onmessage({ data: JSON.stringify({ janus: "error", error: { code: 403, reason: "synthetic" } }) });
  assert.equal(card._secureConfig, null);
  assert.equal(card.ws, null);
  assert.equal(card.pc, null);
  assert.equal(timers.size, 1);
});

test("brief connections cannot renew the retry budget indefinitely", () => {
  const { card, timers } = loadCard();
  card.config = { entity: "camera.test" };
  card.renderPlaceholder = () => {};
  let exhausted = 0;
  card._showReconnectButton = () => { exhausted++; };
  for (let attempt = 0; attempt < 6; attempt++) {
    card.pc = { iceConnectionState: "connected", close() {} };
    card._markConnected();
    card._scheduleRetry("Stream ended");
    if (card._retryTimer) {
      clearTimeout(card._retryTimer);
      timers.delete(card._retryTimer);
      card._retryTimer = null;
    }
  }
  assert.equal(card._retryCount, 5);
  assert.equal(exhausted, 1);
  assert.equal(card._stableTimer, null);
});

test("retry count resets only after a stable live connection", async () => {
  const { card, timers, clock } = loadCard();
  const video = { currentTime: 0, paused: false };
  card.querySelector = () => video;
  card._startLegacy = async () => {};
  await card.startStream({});
  card._retryCount = 3;
  card.pc = { iceConnectionState: "connected", close() {} };
  card._markConnected();
  assert.equal(card._retryCount, 3);
  for (let i = 0; i < 6; i++) {
    clock.now += 5000;
    video.currentTime += 5;
    timers.get(card._mediaTimer)();
  }
  timers.get(card._stableTimer)();
  assert.equal(card._retryCount, 0);
  card._teardownStream();
});

test("late stability callback cannot reset a replacement stream's budget", () => {
  const { card, timers } = loadCard();
  card._retryCount = 3;
  card.pc = { iceConnectionState: "connected", close() {} };
  card._markConnected();
  const stale = timers.get(card._stableTimer);
  card._teardownStream();
  card._retryCount = 4;
  stale();
  assert.equal(card._retryCount, 4);
});

test("frequent recoveries have a rolling cap even after stable periods", () => {
  const { card, timers } = loadCard();
  card.renderPlaceholder = () => {};
  let exhausted = 0;
  card._showReconnectButton = () => { exhausted++; };
  for (let attempt = 0; attempt < 11; attempt++) {
    card._retryCount = 0; // Simulate each connection surviving the stability period.
    card._scheduleRetry("Stream ended");
    if (card._retryTimer) {
      timers.delete(card._retryTimer);
      card._retryTimer = null;
    }
  }
  assert.equal(card._retryWindow.length, 10);
  assert.equal(exhausted, 1);
});

test("brief dashboard reparenting cannot reset an exhausted retry budget", () => {
  const { card } = loadCard();
  card.querySelector = () => null;
  card._retryCount = 5;
  card.disconnectedCallback();
  card.connectedCallback();
  assert.equal(card._retryCount, 5);
});


test("Janus candidates arriving before the offer are retained and applied after it", async () => {
  const { card } = loadCard();
  const events = [];
  const pc = { remoteDescription: null,
    setRemoteDescription: async function(description) { this.remoteDescription = description; events.push("offer"); },
    addIceCandidate: async function(candidate) { assert.ok(this.remoteDescription); events.push(candidate); },
  };
  card.pc = pc;
  const generation = card._streamGeneration;
  const candidate = { candidate: "candidate:fixture", sdpMid: "v", sdpMLineIndex: 0 };
  await card._addRemoteCandidate(pc, candidate, generation);
  assert.equal(events.length, 0);
  await card._setRemoteDescription(pc, { type: "offer", sdp: "fixture" }, generation);
  assert.equal(events[0], "offer");
  assert.equal(events[1], candidate);
  assert.equal(card._remoteCandidates.has(pc), false);
});

test("Janus completion markers become browser end-of-candidates after the offer", async () => {
  const { card } = loadCard();
  const received = [];
  const pc = { remoteDescription: null,
    setRemoteDescription: async function(value) { this.remoteDescription = value; },
    addIceCandidate: async (candidate) => received.push(candidate),
  };
  card.pc = pc;
  await card._addRemoteCandidate(pc, { completed: true }, card._streamGeneration);
  await card._setRemoteDescription(pc, { type: "offer", sdp: "fixture" }, card._streamGeneration);
  assert.deepEqual(received, [null]);
});

test("remote candidates from a replaced stream cannot reach its replacement", async () => {
  const { card } = loadCard();
  const oldPc = { remoteDescription: {}, addIceCandidate: () => assert.fail("stale candidate applied") };
  const oldGeneration = card._streamGeneration;
  card._streamGeneration++;
  card.pc = {};
  await card._addRemoteCandidate(oldPc, { candidate: "stale" }, oldGeneration);
});

test("a rejected queued candidate does not discard the remaining candidates", async () => {
  const { card } = loadCard();
  const received = [];
  const pc = { remoteDescription: null,
    setRemoteDescription: async function(value) { this.remoteDescription = value; },
    addIceCandidate: async (candidate) => { if (candidate.bad) throw new Error("fixture"); received.push(candidate); },
  };
  card.pc = pc;
  await card._addRemoteCandidate(pc, { bad: true }, card._streamGeneration);
  const good = { candidate: "valid" };
  await card._addRemoteCandidate(pc, good, card._streamGeneration);
  await card._setRemoteDescription(pc, { type: "offer", sdp: "fixture" }, card._streamGeneration);
  assert.equal(received[0], good);
});

test("manual and bundled camera cards ship the same retry behavior", () => {
  assert.equal(
    fs.readFileSync("www/alarm-webrtc-card.js", "utf8"),
    fs.readFileSync("custom_components/alarmdotcom/www/alarm-webrtc-card.js", "utf8"),
  );
});


for (const transport of ["legacy", "janus"]) {
  test(`${transport} connected but frozen video requests a fresh bounded session`, async () => {
    const { card, timers, clock } = loadCard();
    const video = { currentTime: 1, paused: false };
    card.querySelector = () => video;
    card._startLegacy = card._startJanus = async () => {};
    let retries = [];
    card._scheduleRetry = (reason) => retries.push(reason);
    await card.startStream({ streamType: transport });
    card._connected = true;
    clock.now += 35000;
    timers.get(card._mediaTimer)();
    assert.deepEqual(retries, ["Video stalled"]);
  });
}

test("signaling open without media has a bounded startup deadline", async () => {
  const { card, timers, clock } = loadCard();
  card.querySelector = () => ({ currentTime: 0, paused: true });
  card._startLegacy = async () => {};
  let reason;
  card._scheduleRetry = (value) => { reason = value; };
  await card.startStream({});
  clock.now += 35000;
  timers.get(card._mediaTimer)();
  assert.equal(reason, "Stream startup timeout");
});

test("advancing decoded frames keep a healthy long-running stream open", async () => {
  const { card, timers, clock } = loadCard();
  let frames = 0;
  card.querySelector = () => ({ paused: false, getVideoPlaybackQuality: () => ({ totalVideoFrames: frames }) });
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("healthy media must not reconnect");
  await card.startStream({});
  card._connected = true;
  for (let i = 0; i < 120; i++) {
    clock.now += 5000;
    frames++;
    timers.get(card._mediaTimer)();
  }
});

test("background tabs and paused video do not consume the media retry budget", async () => {
  const { card, timers, clock, document } = loadCard();
  const video = { currentTime: 1, paused: false };
  card.querySelector = () => video;
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("suspended rendering is not transport failure");
  await card.startStream({});
  card._connected = true;
  document.hidden = true;
  clock.now += 100000;
  timers.get(card._mediaTimer)();
  document.hidden = false;
  clock.now += 100000;
  timers.get(card._mediaTimer)();
  video.paused = true;
  clock.now += 100000;
  timers.get(card._mediaTimer)();
});

test("teardown cancels media monitoring and old callbacks cannot retry a replacement", async () => {
  const { card, timers, clock } = loadCard();
  card.querySelector = () => ({ currentTime: 1, paused: false });
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("retired stream must stay retired");
  await card.startStream({});
  const id = card._mediaTimer;
  const stale = timers.get(id);
  card._teardownStream();
  assert.equal(timers.has(id), false);
  clock.now += 100000;
  stale();
});


test("frozen media closes old transports and requests new credentials through bounded retry", async () => {
  const { card, timers, clock } = loadCard();
  card.config = { entity: "camera.synthetic" };
  card._secureConfig = { private: "old-secret" };
  card.querySelector = () => ({ currentTime: 1, paused: false });
  card.renderPlaceholder = () => {};
  card._startLegacy = async () => {};
  let closed = 0;
  let requested = 0;
  card._hass = { connection: { sendMessagePromise: () => { requested++; return new Promise(() => {}); } } };
  await card.startStream({});
  card.pc = { close: () => { closed++; } };
  card.ws = { close: () => { closed++; } };
  card._connected = true;
  clock.now += 35000;
  timers.get(card._mediaTimer)();
  assert.equal(closed, 2);
  assert.equal(card._secureConfig, null);
  assert.equal(card._retryCount, 1);
  assert.equal(card._mediaTimer, null);
  timers.get(card._retryTimer)();
  assert.equal(requested, 1);
});

for (const transport of ["legacy", "janus"]) {
  test(`${transport} SDP rejection is consumed privately and retires the session`, async () => {
    const { card, context } = loadCard();
    let ws;
    context.WebSocket = class {
      static OPEN = 1;
      constructor() { ws = this; this.readyState = 1; }
      close() {}
      send() {}
    };
    context.RTCPeerConnection = class {
      async setRemoteDescription(description) { this.remoteDescription = description; }
      async createAnswer() { throw new Error("synthetic-secret-sdp"); }
      close() {}
    };
    card.querySelector = () => ({});
    card._isAppleClient = () => false;
    const messages = [];
    context.console = { debug: (...args) => messages.push(args.join(" ")) };
    card.config = { debug: true };
    card.renderPlaceholder = () => {};
    if (transport === "janus") {
      card._openJanusWebSocket = async () => new context.WebSocket();
      await card._startJanus({});
    } else {
      await card._startLegacy({});
    }
    const description = { type: "offer", sdp: "synthetic-secret-sdp" };
    await ws.onmessage({ data: JSON.stringify(transport === "janus" ? { jsep: description } : { sdp: description }) });
    assert.equal(card.pc, null);
    assert.equal(card.ws, null);
    assert.equal(card._retryCount, 1);
    assert(!messages.join(" ").includes("synthetic-secret-sdp"));
  });
}


test("teardown releases displayed remote tracks and the video attachment", () => {
  const { card } = loadCard();
  let stopped = 0;
  let paused = 0;
  const video = { srcObject: { getTracks: () => [{ stop: () => { stopped++; } }] }, pause: () => { paused++; } };
  card.querySelector = () => video;
  card._teardownStream();
  assert.equal(stopped, 1);
  assert.equal(paused, 1);
  assert.equal(video.srcObject, null);
});

test("teardown cancels a Janus socket before it opens and clears its timeout", async () => {
  const { card, context, timers } = loadCard();
  let socket;
  let closed = 0;
  context.WebSocket = class { constructor() { socket = this; } close() { closed++; } };
  const opening = card._connectJanusWebSocket("wss://synthetic.test");
  const rejected = assert.rejects(opening);
  card._teardownStream();
  await rejected;
  assert.equal(closed, 1);
  assert.equal(timers.size, 0);
  assert.equal(socket.onopen, null);
});

test("successful Janus opening clears its establishment timeout", async () => {
  const { card, context, timers } = loadCard();
  let socket;
  context.WebSocket = class { constructor() { socket = this; } close() {} };
  const opening = card._connectJanusWebSocket("wss://synthetic.test");
  socket.onopen();
  await opening;
  assert.equal(timers.size, 0);
});

test("a hidden tab that resumes between timer samples gets a fresh observation window", async () => {
  const { card, timers, clock, document, listeners } = loadCard();
  card.querySelector = () => ({ currentTime: 1, paused: false });
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("tab resume must not immediately retry");
  await card.startStream({});
  card._connected = true;
  document.hidden = true;
  listeners.get("visibilitychange")();
  clock.now += 100000;
  document.hidden = false;
  listeners.get("visibilitychange")();
  timers.get(card._mediaTimer)();
  card._teardownStream();
  assert.equal(listeners.size, 0);
});

test("a peer without media progress cannot reset its retry budget", () => {
  const { card, timers } = loadCard();
  card.pc = { iceConnectionState: "connected", close() {} };
  card._retryCount = 3;
  card._markConnected();
  timers.get(card._stableTimer)();
  assert.equal(card._retryCount, 3);
});


for (const outcome of ["teardown", "timeout", "complete"]) {
  test(`legacy ICE gathering ${outcome} releases its listener and timer`, async () => {
    const { card, context, timers } = loadCard();
    const listeners = new Map();
    let peer;
    let socket;
    const sent = [];
    context.RTCPeerConnection = class {
      constructor() { peer = this; this.iceGatheringState = "gathering"; }
      async setRemoteDescription(description) { this.remoteDescription = description; }
      async createAnswer() { return { type: "answer", sdp: "synthetic" }; }
      async setLocalDescription(answer) { this.localDescription = answer; }
      addEventListener(name, fn) { listeners.set(name, fn); }
      removeEventListener(name, fn) { if (listeners.get(name) === fn) listeners.delete(name); }
      close() {}
    };
    context.WebSocket = class { constructor() { socket = this; } send(value) { sent.push(value); } close() {} };
    card.querySelector = () => ({});
    card._isAppleClient = () => false;
    await card._startLegacy({});
    const handling = socket.onmessage({ data: JSON.stringify({ sdp: { type: "offer", sdp: "synthetic" } }) });
    for (let i = 0; i < 20 && !listeners.size; i++) await Promise.resolve();
    assert.equal(listeners.size, 1);
    if (outcome === "teardown") card._teardownStream();
    else if (outcome === "timeout") [...timers.values()][0]();
    else { peer.iceGatheringState = "complete"; listeners.get("icegatheringstatechange")(); }
    await handling;
    assert.equal(listeners.size, 0);
    assert.equal(timers.size, 0);
    assert.equal(card._cancelIceGather, null);
    assert.equal(sent.length, outcome === "teardown" ? 0 : 1);
  });
}
