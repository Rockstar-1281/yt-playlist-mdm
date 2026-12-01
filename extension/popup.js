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

const quality = document.getElementById("quality");
const pageInfo = document.getElementById("pageInfo");
const appState = document.getElementById("appState");
const downloadButton = document.getElementById("download");
const fetchButton = document.getElementById("fetch");
const retryButton = document.getElementById("retry");
const statusEl = document.getElementById("status");

let playlistUrl = null;
let appReady = false;
let busy = false;

for (const [value, label] of FORMATS) {
  const option = document.createElement("option");
  option.value = value;
  option.textContent = label;
  quality.appendChild(option);
}

function setStatus(text, kind) {
  statusEl.textContent = text;
  statusEl.className = kind || "";
}

function setAppState(text, kind) {
  appState.textContent = text;
  appState.className = kind || "";
}

function updateButtons() {
  const enabled = Boolean(playlistUrl) && appReady && !busy;
  downloadButton.disabled = !enabled;
  fetchButton.disabled = !enabled;
}

function errorText(code) {
  switch (code) {
    case "app_not_running":
      return "YT Playlist MDM is not running. Start the desktop app and try again.";
    case "busy":
      return "The app is already downloading. Wait for it to finish.";
    case "not_a_playlist":
      return "Open a YouTube playlist tab first.";
    default:
      return "The app rejected the request.";
  }
}

function send(action) {
  if (!playlistUrl || busy) return;
  busy = true;
  updateButtons();
  setStatus("Contacting the app…", "");
  try {
    chrome.runtime.sendMessage(
      { type: "open", url: playlistUrl, action, format: quality.value },
      (response) => {
        busy = false;
        updateButtons();
        if (chrome.runtime.lastError || !response) {
          appReady = false;
          setAppState("App not running", "offline");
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
    busy = false;
    updateButtons();
    setStatus(errorText("app_not_running"), "error");
  }
}

function checkApp() {
  setAppState("Checking the app…", "");
  try {
    chrome.runtime.sendMessage({ type: "ping" }, (response) => {
      appReady = Boolean(response && response.ok);
      if (appReady) {
        setAppState("App ready", "ready");
      } else {
        setAppState("App not running", "offline");
      }
      updateButtons();
    });
  } catch {
    appReady = false;
    setAppState("App not running", "offline");
    updateButtons();
  }
}

function checkTab() {
  pageInfo.textContent = "Reading the active tab…";
  try {
    chrome.runtime.sendMessage({ type: "active-tab" }, (response) => {
      if (response && response.ok) {
        playlistUrl = response.url;
        pageInfo.textContent = response.title || "YouTube playlist";
        pageInfo.title = response.url;
      } else {
        playlistUrl = null;
        pageInfo.textContent = "Open a YouTube playlist tab first.";
        pageInfo.title = "";
      }
      updateButtons();
    });
  } catch {
    playlistUrl = null;
    pageInfo.textContent = "Open a YouTube playlist tab first.";
    updateButtons();
  }
}

downloadButton.addEventListener("click", () => send("download"));
fetchButton.addEventListener("click", () => send("fetch"));
retryButton.addEventListener("click", () => {
  checkApp();
  checkTab();
});
quality.addEventListener("change", () => {
  chrome.storage.local.set({ format: quality.value });
});

chrome.storage.local.get({ format: "best" }, (stored) => {
  if (stored && stored.format) quality.value = stored.format;
});

checkApp();
checkTab();
