/* Localhost bridge client. The desktop app listens on 127.0.0.1:8765-8775. */
const APP_NAME = "YTPlaylistMDM";
const START_PORT = 8765;
const PORT_COUNT = 11;

let cachedPort = null;
let cachedAt = 0;

function appPorts() {
  return Array.from({ length: PORT_COUNT }, (_, index) => START_PORT + index);
}

async function fetchWithTimeout(url, options = {}, timeoutMs = 900) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function findApp(force = false) {
  if (!force && cachedPort && Date.now() - cachedAt < 30000) {
    return cachedPort;
  }
  for (const port of appPorts()) {
    try {
      const response = await fetchWithTimeout(`http://127.0.0.1:${port}/ping`);
      if (!response.ok) continue;
      const data = await response.json();
      if (data && data.app === APP_NAME) {
        cachedPort = port;
        cachedAt = Date.now();
        return port;
      }
    } catch {
      /* Port closed or not the app. */
    }
  }
  cachedPort = null;
  return null;
}

async function postOpen(port, body) {
  const response = await fetchWithTimeout(
    `http://127.0.0.1:${port}/open`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
    1800
  );
  let data = {};
  try {
    data = await response.json();
  } catch {
    /* Non-JSON response. */
  }
  return { status: response.status, data };
}

async function sendOpen(url, action, format) {
  let port = await findApp();
  if (!port) return { ok: false, error: "app_not_running" };
  try {
    let result = await postOpen(port, { url, action, format });
    if (result.status === 403 || result.status === 404) {
      port = await findApp(true);
      if (port) result = await postOpen(port, { url, action, format });
    }
    if (result.data && result.data.ok) {
      return { ok: true, result: result.data.result, port };
    }
    return {
      ok: false,
      error:
        (result.data && (result.data.error || result.data.reason)) ||
        "request_failed",
      status: result.status,
    };
  } catch {
    cachedPort = null;
    return { ok: false, error: "app_not_running" };
  }
}

function normalizePlaylistUrl(raw) {
  let url;
  try {
    url = new URL(String(raw || ""));
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  const host = url.hostname.toLowerCase();
  if (
    host !== "youtube.com" &&
    host !== "youtu.be" &&
    !host.endsWith(".youtube.com")
  ) {
    return null;
  }
  const list = url.searchParams.get("list");
  if (!list || !/^[A-Za-z0-9_-]{10,}$/.test(list)) return null;
  if (list.startsWith("RD")) return null; // endless auto-radio mix
  const music = host === "music.youtube.com";
  return `https://${music ? "music.youtube.com" : "www.youtube.com"}/playlist?list=${encodeURIComponent(list)}`;
}

function getActiveTab() {
  return new Promise((resolve) => {
    chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
      resolve(tabs && tabs[0] ? tabs[0] : null);
    });
  });
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;

  if (message.type === "ping") {
    findApp().then((port) => sendResponse({ ok: Boolean(port), port }));
    return true;
  }

  if (message.type === "active-tab") {
    getActiveTab().then((tab) => {
      const playlist = tab ? normalizePlaylistUrl(tab.url || "") : null;
      sendResponse({
        ok: Boolean(playlist),
        url: playlist,
        title: tab ? tab.title || "" : "",
      });
    });
    return true;
  }

  if (message.type === "open") {
    const playlist = normalizePlaylistUrl(message.url);
    if (!playlist) {
      sendResponse({ ok: false, error: "not_a_playlist" });
      return false;
    }
    const action = message.action === "fetch" ? "fetch" : "download";
    const format = typeof message.format === "string" ? message.format : null;
    sendOpen(playlist, action, format).then(sendResponse);
    return true;
  }

  return false;
});
