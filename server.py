#!/usr/bin/env python3.11
"""Web entrypoint for envoy."""

from __future__ import annotations

import argparse
import base64
from collections import deque
import hashlib
import json
import logging
import os
import select
import signal
import socket
import struct
import threading
import time
from http.server import HTTPServer, SimpleHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, quote, urlparse

from app_core import STATIC_DIR, UPLOAD_DIR, EnvoyService, render_html


WEB_PREFIX = "/envoy"
DEFAULT_HTTP_PORT = int(os.environ.get("ENVOY_HTTP_PORT", "8080"))
MIME_TYPES = {
    ".css": "text/css",
    ".js": "application/javascript",
    ".json": "application/json",
    ".html": "text/html",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}

service = EnvoyService()


def normalize_app_path(raw_path: str) -> str:
    path = raw_path or "/"
    if not path.startswith("/"):
        path = "/" + path
    return path or "/"


def request_app_path(handler: SimpleHTTPRequestHandler) -> str:
    parsed = urlparse(handler.path)
    query_path = parse_qs(parsed.query).get("path", [""])[0]
    if query_path:
        return normalize_app_path(query_path)
    if parsed.path.startswith(WEB_PREFIX):
        return normalize_app_path(parsed.path[len(WEB_PREFIX):] or "/")
    return "/"


def json_response(handler: SimpleHTTPRequestHandler, code: int, obj: object) -> None:
    payload = json.dumps(obj).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OPCODE_CONT = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


MAX_WS_FRAME_SIZE = 32 * 1024 * 1024


class WSClient:
    """Blocking server-side WebSocket endpoint over a raw socket."""

    def __init__(self, sock, leftover=b""):
        self._sock = sock
        self.closed = False
        self._buf = bytearray(leftover)
        self._messages = deque()
        self._out = bytearray()
        self._partial = None

    def _flush(self):
        if not self._out:
            return
        payload = bytes(self._out)
        self._out.clear()
        try:
            self._sock.sendall(payload)
        except OSError:
            self.closed = True

    def _send_frame(self, opcode, payload):
        if self.closed:
            return
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        try:
            self._sock.sendall(bytes(header) + payload)
        except OSError:
            self.closed = True

    def send_text(self, text):
        self._send_frame(OPCODE_TEXT, text.encode("utf-8"))

    def send_binary(self, data):
        self._send_frame(OPCODE_BINARY, bytes(data))

    def send(self, payload):
        if isinstance(payload, (bytes, bytearray, memoryview)):
            self.send_binary(payload)
        else:
            self.send_text(str(payload))

    def _parse_frames(self):
        buf = self._buf
        while True:
            if len(buf) < 2:
                return
            head1 = buf[0]
            head2 = buf[1]
            fin = bool(head1 & 0x80)
            opcode = head1 & 0x0F
            masked = bool(head2 & 0x80)
            length = head2 & 0x7F
            index = 2
            if length == 126:
                if len(buf) < 4:
                    return
                length = struct.unpack("!H", bytes(buf[2:4]))[0]
                index = 4
            elif length == 127:
                if len(buf) < 10:
                    return
                length = struct.unpack("!Q", bytes(buf[2:10]))[0]
                index = 10
            if length > MAX_WS_FRAME_SIZE:
                self.closed = True
                return
            mask_key = b""
            if masked:
                if len(buf) < index + 4:
                    return
                mask_key = bytes(buf[index:index + 4])
                index += 4
            if len(buf) < index + length:
                return
            payload = bytes(buf[index:index + length])
            del buf[:index + length]
            if masked:
                payload = _unmask(payload, mask_key)
            self._handle_frame(fin, opcode, payload)
            if self.closed:
                return

    def _handle_frame(self, fin, opcode, payload):
        if opcode == OPCODE_CLOSE:
            self._send_frame(OPCODE_CLOSE, b"")
            self.closed = True
            return
        if opcode == OPCODE_PING:
            self._send_frame(OPCODE_PONG, payload)
            return
        if opcode == OPCODE_PONG:
            return
        if opcode not in (OPCODE_TEXT, OPCODE_BINARY, OPCODE_CONT):
            return
        if opcode == OPCODE_CONT:
            if self._partial is None:
                return
            self._partial[1].extend(payload)
            if fin:
                kind, data = self._partial
                self._partial = None
                self._deliver(kind, bytes(data))
            return
        if not fin:
            self._partial = (opcode, bytearray(payload))
            return
        self._deliver(opcode, payload)

    def _deliver(self, opcode, payload):
        if opcode == OPCODE_TEXT:
            self._messages.append(payload.decode("utf-8", "replace"))
        else:
            self._messages.append(payload)

    def recv(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._messages:
            if self.closed:
                raise ConnectionClosedError(None, None)
            if deadline is None:
                self._sock.settimeout(None)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("websocket recv timed out")
                self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                raise TimeoutError("websocket recv timed out") from None
            except OSError:
                self.closed = True
                break
            if not chunk:
                self.closed = True
                break
            self._buf.extend(chunk)
            self._parse_frames()
        if not self._messages:
            raise ConnectionClosedError(None, None)
        return self._messages.popleft()

    def close(self):
        if self.closed:
            try:
                self._sock.close()
            except OSError:
                pass
            return
        try:
            self._sock.sendall(bytes([0x80 | OPCODE_CLOSE, 0]))
        except OSError:
            pass
        self.closed = True
        # Half-close and drain briefly. Calling shutdown(SHUT_RDWR) immediately after
        # the close frame can reset the connection while unread data is queued, which
        # the browser reports as an error rather than a clean close.
        try:
            self._sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        try:
            self._sock.settimeout(0.2)
            while self._sock.recv(65536):
                pass
        except (OSError, ValueError):
            pass
        try:
            self._sock.close()
        except OSError:
            pass


def _unmask(payload, mask_key):
    if not payload:
        return payload
    repeated = (mask_key * (len(payload) // 4 + 1))[: len(payload)]
    return bytes(a ^ b for a, b in zip(payload, repeated))


def _data_waiting(sock) -> bool:
    try:
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    return bool(readable)


def accept_websocket(handler):
    """Finish the opening handshake and return a WSClient, or None."""
    key = (handler.headers.get("Sec-WebSocket-Key") or "").strip()
    upgrade = (handler.headers.get("Upgrade") or "").strip().lower()
    if upgrade != "websocket" or not key:
        return None
    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    )
    handler.close_connection = True
    try:
        handler.wfile.write(response.encode("ascii"))
        handler.wfile.flush()
        handler.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    except OSError:
        return None
    # Request line and headers were consumed through the buffered rfile. A browser
    # sends its first frame from onopen, which can land in that buffer before we
    # take the socket over; those bytes would be invisible to WSClient and the
    # request would sit until the recv timeout. Drain whatever is already buffered
    # (peek never consumes) without waiting for more to arrive.
    leftover = b""
    try:
        # Only peek when bytes are already buffered or immediately readable, so the
        # handshake never blocks waiting for a frame that has not been sent yet.
        if handler.rfile.peek(1) if _data_waiting(handler.connection) else b"":
            leftover = handler.rfile.peek()
    except (OSError, ValueError):
        leftover = b""
    return WSClient(handler.connection, leftover)


class SpeechMetaConn:
    """Attach speech routing metadata to every control message sent back."""

    def __init__(self, conn, meta):
        self._conn = conn
        self._meta = meta

    def send(self, payload):
        if isinstance(payload, str):
            try:
                payload = json.dumps({**json.loads(payload), **self._meta})
            except ValueError:
                pass
        self._conn.send(payload)

    def close(self):
        self._conn.close()


def read_json_body(handler: SimpleHTTPRequestHandler) -> dict[str, object]:
    length = int(handler.headers.get("Content-Length", "0"))
    if length <= 0:
        return {}
    data = handler.rfile.read(length)
    if not data:
        return {}
    return json.loads(data)


def content_disposition(kind: str, filename: str) -> str:
    safe = filename.replace("\\", "_").replace('"', '\\"')
    return f'{kind}; filename="{safe}"; filename*=UTF-8\'\'{quote(filename)}'


def make_handler():
    class Handler(SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/":
                self.send_response(302)
                self.send_header("Location", f"{WEB_PREFIX}/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if parsed.path.startswith(f"{WEB_PREFIX}/static/"):
                relpath = parsed.path[len(f"{WEB_PREFIX}/static/"):]
                filepath = os.path.realpath(os.path.join(STATIC_DIR, relpath))
                static_root = os.path.realpath(str(STATIC_DIR))
                if not filepath.startswith(static_root + os.sep) and filepath != static_root:
                    self.send_error(404)
                    return
                if not os.path.isfile(filepath):
                    self.send_error(404)
                    return
                ext = os.path.splitext(filepath)[1]
                with open(filepath, "rb") as handle:
                    body = handle.read()
                self.send_response(200)
                self.send_header("Content-Type", MIME_TYPES.get(ext, "application/octet-stream"))
                self.send_header("Content-Length", str(len(body)))
                if relpath == "sw.js":
                    self.send_header("Service-Worker-Allowed", f"{WEB_PREFIX}/")
                # Always revalidate: a stale app.js silently runs old code (it once
                # surfaced as "showToast is not defined"). The files are local and small.
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == f"{WEB_PREFIX}/ws/transcribe":
                if self.headers.get("Upgrade", "").lower() == "websocket":
                    conn = accept_websocket(self)
                    if conn is None:
                        return
                    from voice_chat import stream_transcribe_inworld
                    inworld_key = os.environ.get("INWORLD_API_KEY", "")
                    if not inworld_key:
                        conn.send(json.dumps({"error": "INWORLD_API_KEY is not set"}))
                        conn.close()
                        return
                    stream_transcribe_inworld(conn, inworld_key)
                    return
                self.send_error(400, "WebSocket upgrade required")
                return

            if parsed.path == f"{WEB_PREFIX}/ws/tts":
                if self.headers.get("Upgrade", "").lower() == "websocket":
                    conn = accept_websocket(self)
                    if conn is None:
                        # The 101 write itself failed, so nothing can be reported over
                        # the socket; leave a trace for a later browser report.
                        logging.warning("ws/tts handshake failed for %s", self.client_address)
                        return
                    try:
                        msg = conn.recv(timeout=10)
                        data = json.loads(msg) if isinstance(msg, str) else json.loads(msg.decode("utf-8"))
                    except Exception as e:
                        logging.warning("ws/tts request failed from %s: %s", self.client_address, e)
                        conn.send(json.dumps({"error": f"Invalid TTS request: {e}"}))
                        conn.close()
                        return

                    text = str(data.get("text") or "")
                    speech_meta = {
                        "speech_tab_id": str(data.get("speech_tab_id") or ""),
                        "speech_priority": bool(data.get("speech_priority")),
                    }
                    if not text.strip():
                        conn.send(json.dumps({"done": True, **speech_meta}))
                        conn.close()
                        return

                    from speech import stream_speech_ws
                    stream_speech_ws(SpeechMetaConn(conn, speech_meta), text, voice=str(data.get("voice") or ""))
                    return
                self.send_error(400, "WebSocket upgrade required")
                return

            if parsed.path == f"{WEB_PREFIX}/api/config":
                app_path = request_app_path(self)
                json_response(self, 200, service.get_config(app_path))
                return

            if parsed.path == f"{WEB_PREFIX}/api/sessions":
                qs = parse_qs(parsed.query)
                raw_path = qs.get("path", [None])[0]
                if raw_path is not None and raw_path not in ("all", "*", ""):
                    session_path = normalize_app_path(raw_path)
                else:
                    session_path = None
                json_response(self, 200, service.list_sessions(path=session_path))
                return

            if parsed.path == f"{WEB_PREFIX}/api/stream_all":
                qs = parse_qs(parsed.query)
                pairs = []
                for raw_pair in qs.get("pair", []):
                    if ":" not in raw_pair:
                        continue
                    session_id, client_id = raw_pair.split(":", 1)
                    if session_id and client_id:
                        pairs.append((session_id, client_id))
                if not pairs:
                    self.send_error(400)
                    return

                # `last` carries "<session>:<client>=<id>", the highest SSE event
                # id the browser already applied. A reconnecting stream uses it
                # to resend a frame that reached the socket but never reached the
                # browser.
                acked: dict[tuple[str, str], int] = {}
                for raw_ack in qs.get("last", []):
                    key, sep, raw_id = raw_ack.rpartition("=")
                    if not sep or ":" not in key or not raw_id.isdigit():
                        continue
                    ack_session, ack_client = key.split(":", 1)
                    acked[(ack_session, ack_client)] = int(raw_id)

                # A wakeup carries the client identity and, for notices that do
                # not come from the client's own output buffer (eviction,
                # shutdown), the frame to send. Otherwise the pending bytes stay
                # in the session buffer until the SSE write succeeds.
                wakeups: list[tuple[str, str, dict[str, object] | None]] = []
                ready = threading.Condition()
                registrations: list[tuple[object, str, object]] = []

                def notify_pair(session_id: str, client_id: str,
                                payload: dict[str, object] | None = None) -> None:
                    with ready:
                        wakeups.append((session_id, client_id, payload))
                        ready.notify()

                with service._lock:
                    sessions = {sid: service._sessions.get(sid) for sid, _cid in pairs}

                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()

                def encode_frame(session_id: str, client_id: str, seq: int,
                                 payload: dict[str, object]) -> bytes:
                    msg = {
                        "session_id": session_id,
                        "client_id": client_id,
                        "output": service._encode(payload.get("output", b"")),
                        "events": payload.get("events", []),
                        "alive": payload.get("alive", False),
                        "exit_code": payload.get("exit_code"),
                    }
                    if payload.get("evicted"):
                        msg["evicted"] = True
                    if payload.get("promoted"):
                        msg["promoted"] = True
                    if payload.get("resize"):
                        msg["resize"] = payload["resize"]
                    line = json.dumps(msg, separators=(",", ":"))
                    prefix = f"id: {seq}\n" if seq else ""
                    return f"{prefix}data: {line}\n\n".encode()

                def evicted_payload() -> dict[str, object]:
                    return {"output": b"", "events": [], "evicted": True,
                            "alive": False, "exit_code": -1}

                try:
                    # Resend anything a previous stream committed but the
                    # browser never acknowledged.
                    for session_id, client_id in pairs:
                        session = sessions.get(session_id)
                        if session is None:
                            continue
                        last_id = acked.get((session_id, client_id), 0)
                        for _seq, line in session.replay_after(client_id, last_id):
                            self.wfile.write(line.encode())
                    self.wfile.flush()

                    for session_id, client_id in pairs:
                        session = sessions.get(session_id)
                        if session is None:
                            notify_pair(session_id, client_id)
                            continue
                        session.last_seen = time.monotonic()

                        def callback(cid: str, payload: dict[str, object] | None = None,
                                     sid: str = session_id) -> None:
                            notify_pair(sid, cid, payload)

                        registrations.append((session, client_id, callback))
                        if session.register_push(client_id, callback) is not None:
                            notify_pair(session_id, client_id)

                    done_pairs: set[tuple[str, str]] = set()
                    last_ping = time.monotonic()
                    while True:
                        with ready:
                            if not wakeups:
                                # Notifications are normally immediate. Wake
                                # periodically as a fallback for takeovers that
                                # raced registration or a suspended mobile stream.
                                ready.wait(1)
                            pending = list(wakeups)
                            wakeups.clear()

                        # jobs: (session_id, client_id, payload_or_None)
                        jobs: list[tuple[str, str, dict[str, object] | None]] = []
                        notified: set[tuple[str, str]] = set()
                        for session_id, client_id, payload in pending:
                            pair = (session_id, client_id)
                            if pair in done_pairs or pair in notified:
                                continue
                            notified.add(pair)
                            jobs.append((session_id, client_id, payload))
                        for session_id, client_id in pairs:
                            pair = (session_id, client_id)
                            if pair in done_pairs or pair in notified:
                                continue
                            session = sessions.get(session_id)
                            if session is not None:
                                with session._lock:
                                    attached = client_id in session.clients
                                if attached:
                                    continue
                            notified.add(pair)
                            jobs.append((session_id, client_id, evicted_payload()))

                        wrote = False
                        for session_id, client_id, payload in jobs:
                            pair = (session_id, client_id)
                            session = sessions.get(session_id)
                            # `delivered` marks a payload snapshotted from the
                            # client's buffer, which must be committed after a
                            # successful write. Explicit notices (eviction,
                            # shutdown) carry no buffer state.
                            delivered = False
                            if payload is None:
                                if session is None:
                                    payload = evicted_payload()
                                else:
                                    if session.alive:
                                        session.last_seen = time.monotonic()
                                    payload = session.take_delivery(client_id)
                                    if payload is None:
                                        continue
                                    delivered = True
                            seq = session.next_delivery_seq(client_id) if session is not None else 0
                            frame = encode_frame(session_id, client_id, seq, payload)
                            try:
                                self.wfile.write(frame)
                                self.wfile.flush()
                            except (BrokenPipeError, ConnectionResetError, OSError):
                                if delivered:
                                    session.cancel_delivery(client_id)
                                raise
                            if delivered:
                                session.commit_delivery(client_id, payload, seq, frame.decode())
                            if payload.get("evicted") or not payload.get("alive", True):
                                # Terminal notice: the client is gone or the
                                # session ended, so nothing more will be sent.
                                done_pairs.add(pair)
                            wrote = True

                        if wrote:
                            continue
                        now = time.monotonic()
                        if now - last_ping < 10:
                            continue
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = now
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    for session, client_id, callback in registrations:
                        session.unregister_push(client_id, callback)
                return

            if parsed.path == f"{WEB_PREFIX}/api/settings":
                json_response(self, 200, service.get_settings())
                return

            if parsed.path == f"{WEB_PREFIX}/api/file":
                qs = parse_qs(parsed.query)
                session_id = qs.get("session_id", [""])[0]
                path = qs.get("path", [""])[0]
                download = qs.get("download", [""])[0] == "1"
                try:
                    info, body = service.read_file(session_id, path)
                except ValueError as exc:
                    json_response(self, 404, {"error": str(exc)})
                    return
                disposition = "attachment" if download or not info.get("is_previewable") else "inline"
                self.send_response(200)
                self.send_header("Content-Type", str(info["mime"]))
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Disposition", content_disposition(disposition, str(info["name"])))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
                return

            if not parsed.path.startswith(WEB_PREFIX):
                self.send_error(404)
                return

            body = render_html(web_prefix=WEB_PREFIX).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            try:
                if parsed.path == f"{WEB_PREFIX}/api/connect":
                    body = read_json_body(self)
                    app_path = normalize_app_path(str(body.get("path") or request_app_path(self)))
                    result = service.connect(
                        app_path,
                        str(body.get("session_id") or ""),
                        mode=str(body.get("mode") or "takeover"),
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/write":
                    body = read_json_body(self)
                    result = service.write(
                        str(body.get("session_id") or ""),
                        str(body.get("data") or ""),
                        client_id=str(body.get("client_id") or ""),
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/resize":
                    body = read_json_body(self)
                    result = service.resize(
                        str(body.get("session_id") or ""),
                        int(body.get("cols") or 0),
                        int(body.get("rows") or 0),
                        client_id=str(body.get("client_id") or ""),
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/upload":
                    body = read_json_body(self)
                    result = service.upload_file(
                        str(body.get("session_id") or ""),
                        str(body.get("name") or ""),
                        str(body.get("data") or ""),
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/resolve_files":
                    body = read_json_body(self)
                    raw_paths = body.get("paths") or []
                    if not isinstance(raw_paths, list):
                        raw_paths = []
                    result = service.resolve_files(
                        str(body.get("session_id") or ""),
                        [str(path) for path in raw_paths],
                    )
                    session_id = str(body.get("session_id") or "")
                    for item in result["files"]:
                        item["url"] = f"{WEB_PREFIX}/api/file?session_id={quote(session_id)}&path={quote(str(item['path']))}"
                        item["download_url"] = item["url"] + "&download=1"
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/text":
                    body = read_json_body(self)
                    agent_settings = {
                        k: body[k] for k in ("agent_persistence", "agent_lookback", "agent_turn_limit")
                        if k in body
                    }
                    result = service.send_text_message(
                        str(body.get("session_id") or ""),
                        str(body.get("text") or ""),
                        agent_settings=agent_settings or None,
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/voice":
                    length = int(self.headers.get("Content-Length", "0"))
                    audio = self.rfile.read(length)
                    mime = self.headers.get("Content-Type", "audio/webm").split(";", 1)[0]
                    session_id = self.headers.get("X-Session-Id", "")
                    agent_settings = {}
                    for hdr, key in [("X-Agent-Persistence", "agent_persistence"),
                                     ("X-Agent-Lookback", "agent_lookback"),
                                     ("X-Agent-Turn-Limit", "agent_turn_limit")]:
                        val = self.headers.get(hdr, "")
                        if val:
                            agent_settings[key] = int(val) if val.isdigit() else val
                    result = service.send_voice_message(
                        session_id, service._encode(audio), mime,
                        agent_settings=agent_settings or None,
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/voice/cancel":
                    body = read_json_body(self)
                    session_id = str(body.get("session_id") or self.headers.get("X-Session-Id", ""))
                    result = service.cancel_agent(session_id)
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/settings":
                    body = read_json_body(self)
                    result = service.save_settings({str(key): str(value or "") for key, value in body.items()})
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/rename_session":
                    body = read_json_body(self)
                    result = service.rename_session(
                        str(body.get("session_id") or ""),
                        str(body.get("title") or ""),
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/close_session":
                    body = read_json_body(self)
                    result = service.close_session(str(body.get("session_id") or ""))
                    json_response(self, 202, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/force_stop_session":
                    body = read_json_body(self)
                    result = service.force_stop_session(str(body.get("session_id") or ""))
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/resource_limits":
                    body = read_json_body(self)
                    result = service.update_resource_limits(
                        str(body.get("target") or ""),
                        str(body.get("session_id") or ""),
                        body.get("memory_high"),
                        body.get("memory_max"),
                        body.get("memory_swap_max"),
                    )
                    json_response(self, 200, result)
                    return

                if parsed.path == f"{WEB_PREFIX}/api/detach":
                    body = read_json_body(self)
                    service.mark_detached(
                        str(body.get("session_id") or ""),
                        client_id=str(body.get("client_id") or ""),
                    )
                    json_response(self, 200, {"ok": True})
                    return

            except BrokenPipeError:
                return
            except ValueError as exc:
                message = str(exc)
                if message == "Client was evicted":
                    json_response(self, 409, {"error": message, "evicted": True})
                else:
                    json_response(self, 400, {"error": message})
                return
            except Exception as exc:
                logging.exception("Error handling %s", parsed.path)
                try:
                    json_response(self, 500, {"error": str(exc)})
                except BrokenPipeError:
                    pass
                return

            self.send_error(404)

        def log_message(self, *args) -> None:
            pass

    return Handler


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # socketserver defaults to a backlog of 5, so a page load that reconnects a
    # dozen terminal streams at once (right after a restart) can overflow the SYN
    # queue and drop a WebSocket handshake. The kernel accepts up to somaxconn.
    request_queue_size = 128


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run envoy as a web app.")
    parser.add_argument("--port", type=int, default=DEFAULT_HTTP_PORT)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    server = ThreadedHTTPServer(("0.0.0.0", args.port), make_handler())

    def shutdown(*_args) -> None:
        threading.Thread(target=lambda: (service.shutdown(), server.shutdown()), daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print(f"envoy: http://localhost:{args.port}{WEB_PREFIX}/")
    try:
        server.serve_forever()
    finally:
        service.shutdown()


if __name__ == "__main__":
    main()
