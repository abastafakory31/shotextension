// X Pistol 2.0 — background service worker (Phase 5).
//
// Responsibilities:
//  - token session (chrome.storage.local only; refresh rotation with
//    reuse detection -> session death, exactly like the backend rules);
//  - WebSocket client: one-time ticket per connect, heartbeat ping,
//    exponential backoff reconnect, resync handling, ack after render,
//    at-least-once dedup by event_id;
//  - notifications (chrome.notifications) + unread badge;
//  - message hub for popup and content script (shot intake, settings,
//    block/mute lists, logout).
//
// Privacy rules baked in: tweet_id is never stored client-side beyond
// the intake call, and notifications never contain tweet links (§8.1).

const API_BASE = "http://localhost:8000/v1";
const WS_BASE = "ws://localhost:8000/ws/v1/events";
const ACCESS_TTL_MS = 15 * 60 * 1000;
const HEARTBEAT_MS = 25_000;
const MAX_BACKOFF_MS = 5 * 60 * 1000;

// --- session -----------------------------------------------------------------

async function loadSession() {
  return (await chrome.storage.local.get(["session"])).session || null;
}

async function saveSession(session) {
  await chrome.storage.local.set({ session });
}

async function clearSession() {
  await chrome.storage.local.remove("session");
}

async function api(path, { method = "GET", body, auth = false } = {}) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (auth) headers.Authorization = "Bearer " + (await getAccess());
  const res = await fetch(API_BASE + path, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, data };
}

// Access token with proactive refresh (30s early). A failed refresh
// means the refresh token was revoked/reused — session dies everywhere.
async function getAccess() {
  const session = await loadSession();
  if (!session) return null;
  if (
    session.access_token &&
    Date.now() - session.access_issued_at < ACCESS_TTL_MS - 30_000
  ) {
    return session.access_token;
  }
  const { ok, data } = await api("/auth/refresh", {
    method: "POST",
    body: { refresh_token: session.refresh_token },
  });
  if (!ok) {
    await clearSession();
    teardownSocket();
    updateBadge(0);
    return null;
  }
  await saveSession({
    handle: data.handle,
    access_token: data.access_token,
    refresh_token: data.refresh_token,
    access_issued_at: Date.now(),
  });
  return data.access_token;
}

// --- websocket client ----------------------------------------------------------

let ws = null;
let heartbeatTimer = null;
let backoffMs = 1000;
let reconnectTimer = null;
const seenEventIds = new Set(); // at-least-once dedup (§8.5)

async function connectSocket() {
  const session = await loadSession();
  if (!session) return; // logged out; connectSocket re-run on login

  const access = await getAccess();
  if (!access) return;

  const { ok, data } = await api("/ws/ticket", { method: "POST", auth: true });
  if (!ok) {
    scheduleReconnect();
    return;
  }

  const socket = new WebSocket(`${WS_BASE}?ticket=${encodeURIComponent(data.ticket)}`);
  ws = socket;

  socket.onopen = () => {
    backoffMs = 1000;
    startHeartbeat();
  };

  socket.onmessage = (event) => {
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    handleServerMessage(msg);
  };

  socket.onclose = (event) => {
    stopHeartbeat();
    if (ws === socket) ws = null;
    // 4001 = bad/expired/used ticket: get a fresh one via reconnect.
    if (event.code !== 1000) scheduleReconnect();
  };

  socket.onerror = () => {
    try {
      socket.close();
    } catch {
      /* already closing */
    }
  };
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectSocket();
  }, backoffMs);
  backoffMs = Math.min(backoffMs * 2, MAX_BACKOFF_MS);
}

function startHeartbeat() {
  stopHeartbeat();
  heartbeatTimer = setInterval(() => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "ping" }));
    }
  }, HEARTBEAT_MS);
}

function stopHeartbeat() {
  if (heartbeatTimer) clearInterval(heartbeatTimer);
  heartbeatTimer = null;
}

function teardownSocket() {
  if (reconnectTimer) clearTimeout(reconnectTimer);
  reconnectTimer = null;
  stopHeartbeat();
  if (ws) {
    ws.onclose = null;
    try {
      ws.close(1000);
    } catch {
      /* ignore */
    }
    ws = null;
  }
}

// --- server message handling ----------------------------------------------------

async function handleServerMessage(msg) {
  const session = await loadSession();
  if (!session) return;

  if (msg.type === "resync") {
    // Everything undelivered since the last connection (§8.5). Badge
    // first, then notify for unread ones we have not seen yet.
    updateBadge(msg.unread);
    for (const ev of msg.events) {
      if (seenEventIds.has(ev.event_id)) continue;
      seenEventIds.add(ev.event_id);
      await deliverEvent(ev, { notify: false }); // resync = silent history
      await ackEvents([ev.event_id]);
    }
    await maybeMarkRead();
    return;
  }

  if (msg.type === "shot") {
    // Live push. Dedup guard (at-least-once server contract).
    if (seenEventIds.has(msg.event_id)) return;
    seenEventIds.add(msg.event_id);

    const { data: prefs } = await api("/settings", { auth: true });
    const ev = {
      event_id: msg.event_id,
      sender_handle: msg.sender_handle,
      weapon: msg.weapon,
      created_at: msg.created_at,
      read: false,
    };
    await deliverEvent(ev, { notify: prefs && prefs.notify !== false });
    await ackEvents([msg.event_id]);

    const { data: notif } = await api("/notifications?limit=1", { auth: true });
    if (notif && typeof notif.unread === "number") updateBadge(notif.unread);
    // Tell open x.com tabs so the content script can render the overlay.
    broadcastToTabs({
      type: "xp-shot",
      event: ev,
      prefs: { overlay: !prefs || prefs.overlay !== false, sound: !prefs || prefs.sound !== false },
    });
  }
}

async function deliverEvent(ev, { notify }) {
  const session = await loadSession();
  if (!session) return;
  if (notify) {
    // §8.1: no tweet link, no tweet id — just who and with what.
    chrome.notifications.create(`xp-${ev.event_id}`, {
      type: "basic",
      iconUrl: chrome.runtime.getURL("icons/icon128.png"),
      title: "💥 Incoming shot!",
      message: `@${ev.sender_handle} shot you with a ${ev.weapon}.`,
      priority: 2,
    });
  }
  // history cache for the popup (most recent 50)
  const { events = [] } = await chrome.storage.local.get("recentEvents");
  const next = [ev, ...events.filter((e) => e.event_id !== ev.event_id)].slice(0, 50);
  await chrome.storage.local.set({ recentEvents: next });
}

async function ackEvents(eventIds) {
  if (!eventIds.length || !ws || ws.readyState !== WebSocket.OPEN) return;
  ws.send(JSON.stringify({ type: "ack", event_ids: eventIds }));
}

// Auto-read: events delivered while the user had NO x.com tab open are
// considered seen (nothing to render). This mirrors the v1 behavior of
// "opened the app = read", kept conservative.
async function maybeMarkRead() {
  const tabs = await chrome.tabs.query({ url: ["https://x.com/*", "https://twitter.com/*"] });
  if (tabs.length === 0) {
    const { data } = await api("/notifications?limit=50", { auth: true });
    if (data && data.events && data.events.length) {
      const cutoff = Math.max(...data.events.map((e) => e.event_id));
      const read = data.events.filter((e) => !e.read);
      if (read.length) {
        await api("/notifications/read", {
          method: "POST",
          auth: true,
          body: { up_to_event_id: cutoff },
        });
        updateBadge(0);
      }
    }
  }
}

async function broadcastToTabs(message) {
  const tabs = await chrome.tabs.query({ url: ["https://x.com/*", "https://twitter.com/*"] });
  for (const tab of tabs) {
    chrome.tabs.sendMessage(tab.id, message).catch(() => {
      /* content script not injected there yet */
    });
  }
}

// --- badge -----------------------------------------------------------------------

async function updateBadge(count) {
  if (!count) {
    await chrome.action.setBadgeText({ text: "" });
    return;
  }
  await chrome.action.setBadgeBackgroundColor({ color: "#e0245e" });
  await chrome.action.setBadgeText({ text: String(Math.min(count, 99)) });
}

async function refreshBadgeFromServer() {
  const session = await loadSession();
  if (!session) return updateBadge(0);
  const { data } = await api("/notifications?limit=1", { auth: true });
  if (data && typeof data.unread === "number") await updateBadge(data.unread);
}

// --- message hub (popup + content script) -----------------------------------------

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    const session = await loadSession();
    switch (message.type) {
      case "xp-login": // popup saved a fresh session (register/verify or refresh)
        seenEventIds.clear();
        await chrome.storage.local.remove("recentEvents");
        connectSocket();
        refreshBadgeFromServer();
        sendResponse({ ok: true });
        break;

      case "xp-logout":
        teardownSocket();
        seenEventIds.clear();
        await chrome.storage.local.remove("recentEvents");
        updateBadge(0);
        sendResponse({ ok: true });
        break;

      case "xp-session":
        sendResponse({ session });
        break;

      case "xp-shot-send": {
        if (!session) return sendResponse({ ok: false, error: "logged_out" });
        const { ok, status, data } = await api("/shots", {
          method: "POST",
          auth: true,
          body: message.shot,
        });
        sendResponse({ ok, status, data });
        break;
      }

      case "xp-notifications": {
        const { ok, data } = await api(
          `/notifications?limit=${message.limit || 50}` +
            (message.before ? `&before=${message.before}` : ""),
          { auth: true },
        );
        sendResponse({ ok, data });
        break;
      }

      case "xp-mark-read": {
        const { ok, data } = await api("/notifications/read", {
          method: "POST",
          auth: true,
          body: { up_to_event_id: message.up_to_event_id },
        });
        if (ok) updateBadge(0);
        sendResponse({ ok, data });
        break;
      }

      case "xp-settings-get": {
        const { ok, data } = await api("/settings", { auth: true });
        sendResponse({ ok, data });
        break;
      }

      case "xp-settings-put": {
        const { ok, data } = await api("/settings", {
          method: "PUT",
          auth: true,
          body: message.prefs,
        });
        sendResponse({ ok, data });
        break;
      }

      case "xp-blocks-get": {
        const { ok, data } = await api("/blocks", { auth: true });
        sendResponse({ ok, data });
        break;
      }

      case "xp-block-add": {
        const { ok, status, data } = await api("/blocks", {
          method: "POST",
          auth: true,
          body: { handle: message.handle },
        });
        sendResponse({ ok, status, data });
        break;
      }

      case "xp-block-remove": {
        const { ok, data } = await api(`/blocks/${encodeURIComponent(message.handle)}`, {
          method: "DELETE",
          auth: true,
        });
        sendResponse({ ok, data });
        break;
      }

      case "xp-mutes-get": {
        const { ok, data } = await api("/mutes", { auth: true });
        sendResponse({ ok, data });
        break;
      }

      case "xp-mute-add": {
        const { ok, status, data } = await api("/mutes", {
          method: "POST",
          auth: true,
          body: { handle: message.handle },
        });
        sendResponse({ ok, status, data });
        break;
      }

      case "xp-mute-remove": {
        const { ok, data } = await api(`/mutes/${encodeURIComponent(message.handle)}`, {
          method: "DELETE",
          auth: true,
        });
        sendResponse({ ok, data });
        break;
      }

      default:
        sendResponse({ ok: false, error: "unknown_message" });
    }
  })();
  return true; // async sendResponse
});

// Notification click -> open x.com (the overlay plays there).
chrome.notifications.onClicked.addListener((notificationId) => {
  if (notificationId.startsWith("xp-")) {
    chrome.tabs.create({ url: "https://x.com/home" });
  }
});

// Badge on browser start / service worker wake.
chrome.runtime.onStartup.addListener(() => {
  refreshBadgeFromServer();
  connectSocket();
});

// Service worker wake (MV3 suspends us): reconnect if a session exists.
chrome.runtime.onInstalled.addListener(() => {
  refreshBadgeFromServer();
});

connectSocket(); // cold start of the worker
refreshBadgeFromServer();
