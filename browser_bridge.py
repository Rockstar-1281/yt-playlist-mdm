"""Localhost bridge between the browser extension and the desktop app.

The extension talks to ``http://127.0.0.1:<port>``.  Only requests carrying
the pinned extension origin are allowed to start downloads, so a web page
cannot drive the app.  The server binds to loopback only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Optional, Protocol
from urllib.parse import parse_qs, urlparse

from PyQt6.QtCore import QObject
from PyQt6.QtNetwork import QHostAddress, QTcpServer, QTcpSocket

from version import APP_VERSION

APP_NAME = "YTPlaylistMDM"

# Derived from the public key in extension/manifest.json.  Keep both in sync;
# test_main.py checks that the key still derives this id.
EXTENSION_ID = "lnfcgakdimjhmckikefcpcaogfeffmei"

FORMAT_KEYS = (
    "best",
    "1080",
    "720",
    "360",
    "240",
    "144",
    "audio_original",
    "audio",
    "audio_opus",
    "audio_flac",
)

DEFAULT_PORT = 8765
PORT_COUNT = 11
MAX_HEADER_BYTES = 8 * 1024
MAX_BODY_BYTES = 16 * 1024

LOG = logging.getLogger(f"{APP_NAME}.bridge")


class BridgeWindow(Protocol):
    def open_playlist(
        self, url: str, action: str = "download", format_key: Optional[str] = None
    ) -> str: ...

    def bridge_snapshot(self) -> dict: ...

    def bridge_mode(self) -> str: ...


def extension_id_from_key(key_b64: str) -> str:
    """Chrome/Chromium extension id for a base64 DER public key."""
    raw = base64.b64decode(key_b64, validate=True)
    digest = hashlib.sha256(raw).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


def is_youtube_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def parse_open_payload(payload) -> tuple[Optional[dict], Optional[str]]:
    if not isinstance(payload, dict):
        return None, "body must be a JSON object"
    url = str(payload.get("url") or "").strip()
    if not is_youtube_url(url):
        return None, "only YouTube playlist or video links are accepted"
    action = str(payload.get("action") or "download").strip().lower()
    if action not in ("fetch", "download"):
        return None, "action must be fetch or download"
    fmt = payload.get("format")
    if fmt is not None:
        fmt = str(fmt).strip() or None
        if fmt is not None and fmt not in FORMAT_KEYS:
            return None, "unknown quality preset"
    return {"url": url, "action": action, "format": fmt}, None


def parse_protocol_url(raw: str) -> Optional[dict]:
    """Parse ``ytplmdm://open?url=...&action=...&format=...``."""
    if not raw:
        return None
    try:
        parsed = urlparse(str(raw).strip().strip('"'))
    except ValueError:
        return None
    if parsed.scheme.lower() != "ytplmdm":
        return None
    if parsed.netloc.lower() not in ("open", "") and parsed.path.lower() not in ("/open", ""):
        return None
    query = parse_qs(parsed.query)
    payload = {
        "url": (query.get("url") or [""])[0],
        "action": (query.get("action") or ["download"])[0],
        "format": (query.get("format") or [None])[0],
    }
    request, _error = parse_open_payload(payload)
    return request


class BridgeServer(QObject):
    """Minimal HTTP/1.1 server for ``/ping``, ``/status`` and ``/open``."""

    def __init__(
        self,
        window: BridgeWindow,
        allowed_origins: set[str],
        app_version: str = APP_VERSION,
        start_port: int = DEFAULT_PORT,
        port_count: int = PORT_COUNT,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._window = window
        self._allowed_origins = {origin.rstrip("/") for origin in allowed_origins}
        self._app_version = app_version
        self._start_port = start_port
        self._port_count = port_count
        self._server = QTcpServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        self._buffers: dict[QTcpSocket, bytearray] = {}
        self._handled: set[QTcpSocket] = set()
        self.port: Optional[int] = None

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> Optional[int]:
        address = QHostAddress("127.0.0.1")
        for offset in range(self._port_count):
            port = self._start_port + offset
            if self._server.listen(address, port):
                self.port = port
                LOG.info("Browser bridge listening on 127.0.0.1:%s", port)
                return port
        LOG.warning(
            "Browser bridge could not bind any port in %s-%s",
            self._start_port,
            self._start_port + self._port_count - 1,
        )
        return None

    def stop(self) -> None:
        self._server.close()
        for socket in list(self._buffers):
            socket.abort()
        self._buffers.clear()
        self._handled.clear()
        self.port = None

    # -- sockets ------------------------------------------------------------
    def _on_new_connection(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            self._buffers[socket] = bytearray()
            socket.readyRead.connect(lambda s=socket: self._on_ready_read(s))
            socket.disconnected.connect(lambda s=socket: self._cleanup(s))

    def _cleanup(self, socket: QTcpSocket) -> None:
        self._buffers.pop(socket, None)
        self._handled.discard(socket)
        socket.deleteLater()

    def _on_ready_read(self, socket: QTcpSocket) -> None:
        if socket in self._handled:
            return
        buffer = self._buffers.get(socket)
        if buffer is None:
            return
        buffer.extend(bytes(socket.readAll()))
        if len(buffer) > MAX_HEADER_BYTES + MAX_BODY_BYTES:
            self._handled.add(socket)
            self._send(socket, 413, {"ok": False, "error": "request too large"})
            return
        header_end = buffer.find(b"\r\n\r\n")
        if header_end < 0:
            if len(buffer) > MAX_HEADER_BYTES:
                self._handled.add(socket)
                self._send(socket, 431, {"ok": False, "error": "headers too large"})
            return
        if header_end > MAX_HEADER_BYTES:
            self._handled.add(socket)
            self._send(socket, 431, {"ok": False, "error": "headers too large"})
            return
        head = bytes(buffer[:header_end]).decode("iso-8859-1", "replace")
        lines = head.split("\r\n")
        try:
            method, target, _version = lines[0].split(" ", 2)
        except ValueError:
            self._handled.add(socket)
            self._send(socket, 400, {"ok": False, "error": "bad request line"})
            return
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        try:
            length = int(headers.get("content-length", "0") or "0")
        except ValueError:
            self._handled.add(socket)
            self._send(socket, 400, {"ok": False, "error": "bad content length"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._handled.add(socket)
            self._send(socket, 413, {"ok": False, "error": "request body too large"})
            return
        body_start = header_end + 4
        body = bytes(buffer[body_start:body_start + length])
        if len(body) < length:
            return  # wait for the rest of the body
        self._handled.add(socket)
        self._handle(socket, method.upper(), target, headers, body)

    # -- routing ------------------------------------------------------------
    def _handle(
        self,
        socket: QTcpSocket,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        try:
            path = urlparse(target).path or "/"
        except ValueError:
            self._send(socket, 400, {"ok": False, "error": "bad target"})
            return
        origin = headers.get("origin", "").rstrip("/")
        LOG.info("Bridge %s %s", method, path)

        if method == "OPTIONS":
            if origin and origin not in self._allowed_origins:
                self._send(socket, 403, {"ok": False, "error": "origin not allowed"})
                return
            self._send(socket, 204, None, origin=origin, preflight=True)
            return

        if path == "/ping" and method == "GET":
            snapshot = self._window.bridge_snapshot()
            self._send(
                socket,
                200,
                {
                    "app": APP_NAME,
                    "version": self._app_version,
                    "port": self.port,
                    "mode": self._window.bridge_mode(),
                    "state": snapshot.get("state", "idle"),
                },
                origin=origin,
            )
            return

        if path == "/status" and method == "GET":
            self._send(socket, 200, self._window.bridge_snapshot(), origin=origin)
            return

        if path == "/open":
            if method != "POST":
                self._send(socket, 405, {"ok": False, "error": "use POST"})
                return
            if not origin or origin not in self._allowed_origins:
                self._send(socket, 403, {"ok": False, "error": "origin not allowed"})
                return
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(socket, 400, {"ok": False, "error": "invalid JSON"})
                return
            request, error = parse_open_payload(payload)
            if request is None:
                self._send(socket, 400, {"ok": False, "error": error})
                return
            result = self._window.open_playlist(
                request["url"], request["action"], request["format"]
            )
            ok = result != "busy"
            self._send(
                socket,
                200 if ok else 409,
                {"ok": ok, "result": result, "reason": "" if ok else "busy"},
                origin=origin,
            )
            return

        self._send(socket, 404, {"ok": False, "error": "not found"})

    # -- responses ----------------------------------------------------------
    def _send(
        self,
        socket: QTcpSocket,
        status: int,
        payload: Optional[dict],
        origin: str = "",
        preflight: bool = False,
    ) -> None:
        reasons = {
            200: "OK",
            204: "No Content",
            400: "Bad Request",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            409: "Conflict",
            413: "Payload Too Large",
            431: "Request Header Fields Too Large",
        }
        reason = reasons.get(status, "Error")
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        headers = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Connection: close",
            "Cache-Control: no-store",
        ]
        if origin and origin in self._allowed_origins:
            headers.append(f"Access-Control-Allow-Origin: {origin}")
            headers.append("Vary: Origin")
        elif status == 200:
            headers.append("Access-Control-Allow-Origin: *")
        if preflight:
            headers.append("Access-Control-Allow-Methods: GET, POST, OPTIONS")
            headers.append("Access-Control-Allow-Headers: Content-Type")
            headers.append("Access-Control-Max-Age: 600")
        raw = ("\r\n".join(headers) + "\r\n\r\n").encode("iso-8859-1") + body
        try:
            socket.write(raw)
            socket.flush()
            socket.disconnectFromHost()
        except (OSError, RuntimeError):
            socket.abort()
