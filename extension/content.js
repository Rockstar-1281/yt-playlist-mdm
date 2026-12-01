(() => {
  const HOST_ID = "ytplmdm-panel-host";
  const FORMATS = [
    ["best", "Best quality"],
    ["1080", "Up to 1080p"],
    ["720", "Up to 720p"],
    ["360", "Up to 360p"],
    ["240", "Up to 240p"],
    ["144", "Up to 144p"],
    ["audio_original", "Audio only (Original)"],
    ["audio", "Audio only (MP3 320)"],
    ["audio_opus", "Audio only (Opus)"],
    ["audio_flac", "Audio only (FLAC)"],
  ];

  let panelHost = null;
  let shadow = null;
  let panel = null;
  let pill = null;
  let statusEl = null;
  let selectEl = null;
  let busy = false;
  let manuallyClosed = false;
  let lastUrl = "";

  function hasPlaylist() {
    try {
      const url = new URL(location.href);
      if (!/(^|\.)youtube\.com$/.test(url.hostname)) return false;
      const list = url.searchParams.get("list");
      return Boolean(
        list && /^[A-Za-z0-9_-]{10,}$/.test(list) && !list.startsWith("RD")
      );
    } catch {
      return false;
    }
  }

  function errorText(code) {
    switch (code) {
      case "app_not_running":
        return "Start YT Playlist MDM first.";
      case "busy":
        return "The app is already downloading.";
      case "not_a_playlist":
        return "This page is not a playlist.";
      default:
        return "The app rejected the request.";
    }
  }

  function setStatus(text, kind) {
    if (!statusEl) return;
    statusEl.textContent = text;
    statusEl.dataset.kind = kind || "";
  }

  function setBusy(value) {
    busy = value;
    if (!shadow) return;
    shadow.querySelectorAll("button, select").forEach((element) => {
      element.disabled = value;
    });
  }

  function send(action) {
    if (busy || !selectEl) return;
    setBusy(true);
    setStatus("Contacting the app…", "");
    try {
      chrome.runtime.sendMessage(
        { type: "open", url: location.href, action, format: selectEl.value },
        (response) => {
          setBusy(false);
          if (chrome.runtime.lastError || !response) {
            setStatus(errorText("app_not_running"), "error");
            return;
          }
          if (!response.ok) {
            setStatus(errorText(response.error), "error");
            return;
          }
          if (response.result === "queued") {
            setStatus("Queued behind the current fetch.", "ok");
          } else if (action === "fetch") {
            setStatus("Loaded in the app.", "ok");
          } else {
            setStatus("Download started.", "ok");
          }
        }
      );
    } catch {
      setBusy(false);
      setStatus(errorText("app_not_running"), "error");
    }
  }

  function ensurePanel() {
    if (panelHost) return;
    const existing = document.getElementById(HOST_ID);
    if (existing) {
      panelHost = existing;
      return;
    }
    panelHost = document.createElement("div");
    panelHost.id = HOST_ID;
    shadow = panelHost.attachShadow({ mode: "open" });
    shadow.innerHTML = `
      <style>
        :host { all: initial; display: block; }
        .panel {
          position: fixed; right: 18px; bottom: 18px; z-index: 2147483647;
          width: 292px; box-sizing: border-box; padding: 14px;
          background: #10141c; color: #e8eef7;
          border: 1px solid #2a3546; border-radius: 14px;
          box-shadow: 0 18px 50px rgba(0, 0, 0, .45);
          font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
          font-size: 13px; line-height: 1.35;
        }
        .head { display: flex; align-items: center; gap: 9px; margin-bottom: 10px; }
        .dot {
          width: 9px; height: 9px; border-radius: 50%;
          background: #ef4444; box-shadow: 0 0 0 4px rgba(239, 68, 68, .16);
          flex: none;
        }
        .title { display: flex; flex-direction: column; min-width: 0; }
        .title strong { font-size: 13px; letter-spacing: .1px; }
        .title span { color: #94a3b8; font-size: 11px; }
        .close {
          margin-left: auto; border: 0; background: transparent; color: #94a3b8;
          font-size: 18px; line-height: 1; cursor: pointer; padding: 2px 4px;
          border-radius: 6px;
        }
        .close:hover { background: #1c2533; color: #e8eef7; }
        .label { display: block; color: #94a3b8; font-size: 11px; margin-bottom: 4px; }
        select {
          width: 100%; box-sizing: border-box; margin-bottom: 10px; padding: 7px 8px;
          background: #0b0f15; color: #e8eef7; border: 1px solid #2a3546;
          border-radius: 8px; font: inherit;
        }
        .row { display: flex; gap: 8px; }
        .row button {
          flex: 1; padding: 8px 10px; border-radius: 8px; border: 1px solid #2a3546;
          background: #17202d; color: #e8eef7; font: inherit; font-weight: 600;
          cursor: pointer;
        }
        .row button.primary { background: #ef4444; border-color: #ef4444; color: #fff; }
        .row button:hover:not(:disabled) { filter: brightness(1.08); }
        button:disabled, select:disabled { opacity: .55; cursor: default; }
        .status { margin-top: 9px; min-height: 16px; color: #94a3b8; font-size: 11px; }
        .status[data-kind="error"] { color: #fca5a5; }
        .status[data-kind="ok"] { color: #86efac; }
        .pill {
          position: fixed; right: 18px; bottom: 18px; z-index: 2147483647;
          display: none; padding: 8px 12px; border-radius: 999px;
          border: 1px solid #ef4444; background: #ef4444; color: #fff;
          font: 600 12px system-ui, -apple-system, "Segoe UI", sans-serif;
          cursor: pointer; box-shadow: 0 10px 30px rgba(0, 0, 0, .4);
        }
        @media (max-width: 640px) {
          .panel { right: 12px; bottom: 76px; width: calc(100vw - 24px); }
          .pill { right: 12px; bottom: 76px; }
        }
      </style>
      <div class="panel" role="region" aria-label="YT Playlist MDM">
        <div class="head">
          <span class="dot"></span>
          <div class="title"><strong>YT Playlist MDM</strong><span>Send this playlist</span></div>
          <button class="close" type="button" aria-label="Hide panel">×</button>
        </div>
        <label class="label" for="ytplmdm-quality">Quality</label>
        <select id="ytplmdm-quality"></select>
        <div class="row">
          <button type="button" data-action="fetch">Open list</button>
          <button type="button" class="primary" data-action="download">Download</button>
        </div>
        <div class="status" role="status" aria-live="polite">Ready.</div>
      </div>
      <button class="pill" type="button" aria-label="Open YT Playlist MDM panel">MDM</button>
    `;
    panel = shadow.querySelector(".panel");
    pill = shadow.querySelector(".pill");
    statusEl = shadow.querySelector(".status");
    selectEl = shadow.querySelector("#ytplmdm-quality");
    for (const [value, label] of FORMATS) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      selectEl.appendChild(option);
    }
    try {
      chrome.storage.local.get({ format: "best" }, (stored) => {
        if (stored && stored.format) selectEl.value = stored.format;
      });
    } catch {
      /* storage unavailable */
    }
    selectEl.addEventListener("change", () => {
      try {
        chrome.storage.local.set({ format: selectEl.value });
      } catch {
        /* storage unavailable */
      }
    });
    shadow.querySelector('[data-action="download"]').addEventListener("click", () => send("download"));
    shadow.querySelector('[data-action="fetch"]').addEventListener("click", () => send("fetch"));
    shadow.querySelector(".close").addEventListener("click", () => {
      manuallyClosed = true;
      panel.style.display = "none";
      pill.style.display = "block";
    });
    pill.addEventListener("click", () => {
      manuallyClosed = false;
      pill.style.display = "none";
      panel.style.display = "block";
    });
    document.documentElement.appendChild(panelHost);
  }

  function sync() {
    if (location.href !== lastUrl) {
      lastUrl = location.href;
      manuallyClosed = false;
    }
    if (!hasPlaylist()) {
      if (panelHost) panelHost.style.display = "none";
      return;
    }
    ensurePanel();
    if (!panelHost || !panel || !pill) return;
    panelHost.style.display = "block";
    panel.style.display = manuallyClosed ? "none" : "block";
    pill.style.display = manuallyClosed ? "block" : "none";
  }

  sync();
  window.addEventListener("yt-navigate-finish", sync);
  window.addEventListener("popstate", sync);
  setInterval(sync, 1500);
})();
