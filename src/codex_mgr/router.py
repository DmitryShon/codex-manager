from __future__ import annotations

import asyncio
import base64
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from codex_mgr.proxy import ParsedProxy

MAX_HEADER_BYTES = 65536
HEADER_TIMEOUT_SEC = 15.0
CONNECT_TIMEOUT_SEC = 15.0
PIPE_CHUNK_SIZE = 65536


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class UpstreamTarget:
    proxy: ParsedProxy
    alias: str | None = None
    country: str | None = None
    exit_ip: str | None = None
    verdict: str | None = None

    @property
    def basic_auth_header(self) -> str | None:
        if self.proxy.username is None:
            return None
        creds = f"{self.proxy.username}:{self.proxy.password or ''}".encode("utf-8")
        encoded = base64.b64encode(creds).decode("ascii")
        return f"Basic {encoded}"


async def _read_http_head(reader: asyncio.StreamReader, timeout: float = HEADER_TIMEOUT_SEC) -> bytes:
    buf = bytearray()
    while True:
        chunk = await asyncio.wait_for(reader.read(4096), timeout=timeout)
        if not chunk:
            break
        buf.extend(chunk)
        if b"\r\n\r\n" in buf:
            break
        if len(buf) > MAX_HEADER_BYTES:
            raise ValueError("HTTP header too large")
    return bytes(buf)


def _split_head_and_rest(raw: bytes) -> tuple[bytes, bytes]:
    idx = raw.find(b"\r\n\r\n")
    if idx == -1:
        return raw, b""
    return raw[:idx], raw[idx + 4 :]


def _rebuild_headers(
    head: bytes,
    *,
    auth_header: str | None,
    force_close: bool = False,
) -> tuple[str, str, bytes]:
    lines = head.split(b"\r\n")
    if not lines:
        raise ValueError("Empty HTTP request")
    request_line = lines[0].decode("latin-1", errors="replace").strip()
    parts = request_line.split(" ", 2)
    if len(parts) < 2:
        raise ValueError(f"Malformed HTTP request line: {request_line!r}")
    method = parts[0].upper()
    target = parts[1]
    version = parts[2] if len(parts) >= 3 else "HTTP/1.1"

    out_lines: list[bytes] = [f"{method} {target} {version}".encode("latin-1")]
    for raw_line in lines[1:]:
        if not raw_line:
            continue
        lower = raw_line.lower()
        if lower.startswith(b"proxy-authorization:"):
            continue
        if force_close and (lower.startswith(b"connection:") or lower.startswith(b"proxy-connection:")):
            continue
        out_lines.append(raw_line)

    if auth_header:
        out_lines.append(f"Proxy-Authorization: {auth_header}".encode("latin-1"))
    if force_close:
        out_lines.append(b"Connection: close")
        out_lines.append(b"Proxy-Connection: close")

    rebuilt = b"\r\n".join(out_lines) + b"\r\n\r\n"
    return method, target, rebuilt


class InMemoryProxyRouter:
    """Async fail-closed HTTP/CONNECT proxy router with instant in-memory upstream hot-swap."""

    def __init__(self, host: str = "127.0.0.1", port: int = 18088) -> None:
        self.host = host
        self.port = int(port)
        self._lock = threading.Lock()
        self._upstream: UpstreamTarget | None = None
        self._generation: int = 0
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.AbstractServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started_at: str | None = None
        self._last_switch_at: str | None = None
        self._stats: dict[str, int] = {
            "total_requests": 0,
            "connect_requests": 0,
            "http_requests": 0,
            "blocked_requests": 0,
            "upstream_errors": 0,
            "active_connections": 0,
            "closed_on_switch": 0,
            "bytes_tx": 0,
            "bytes_rx": 0,
        }

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    def _register_writer(self, writer: asyncio.StreamWriter) -> None:
        with self._lock:
            self._active_writers.add(writer)

    def _unregister_writer(self, writer: asyncio.StreamWriter | None) -> None:
        if writer is None:
            return
        with self._lock:
            self._active_writers.discard(writer)

    def close_active_connections(self) -> int:
        """Force-close all live client/upstream sockets so no tunnel outlives an upstream switch."""
        with self._lock:
            writers = list(self._active_writers)
            self._active_writers.clear()
            loop = self._loop
            count = len(writers)
            if count:
                self._stats["closed_on_switch"] = self._stats.get("closed_on_switch", 0) + count

        if not writers:
            return 0

        done = threading.Event()

        def _abort_writers() -> None:
            try:
                for w in writers:
                    try:
                        transport = w.transport
                        if transport is not None:
                            transport.abort()
                        else:
                            w.close()
                    except Exception:
                        try:
                            w.close()
                        except Exception:
                            pass
            finally:
                done.set()

        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                _abort_writers()
            else:
                try:
                    loop.call_soon_threadsafe(_abort_writers)
                    done.wait(timeout=0.5)
                except RuntimeError:
                    _abort_writers()
        else:
            _abort_writers()
        return count

    def set_upstream(
        self,
        proxy: ParsedProxy | None,
        alias: str | None = None,
        *,
        country: str | None = None,
        exit_ip: str | None = None,
        verdict: str | None = None,
    ) -> None:
        target = (
            UpstreamTarget(
                proxy=proxy,
                alias=alias,
                country=country,
                exit_ip=exit_ip,
                verdict=verdict,
            )
            if proxy is not None
            else None
        )
        changed = False
        with self._lock:
            prev = self._upstream
            if prev != target:
                changed = True
            self._upstream = target
            self._last_switch_at = _utc_now_iso()
            if changed or target is None:
                self._generation += 1
        if changed or target is None:
            self.close_active_connections()

    def clear_upstream(self) -> None:
        self.set_upstream(None, None)

    def get_upstream(self) -> UpstreamTarget | None:
        with self._lock:
            return self._upstream

    def _get_upstream_and_gen(self) -> tuple[UpstreamTarget | None, int]:
        with self._lock:
            return self._upstream, self._generation

    def _inc_stat(self, key: str, delta: int = 1) -> None:
        with self._lock:
            self._stats[key] = self._stats.get(key, 0) + delta

    def status(self) -> dict[str, Any]:
        with self._lock:
            up = self._upstream
            stats = dict(self._stats)
            started_at = self._started_at
            last_switch_at = self._last_switch_at
        return {
            "running": self.is_running,
            "host": self.host,
            "port": self.bound_port,
            "active_alias": up.alias if up else None,
            "upstream_masked": up.proxy.masked_url if up else None,
            "upstream_host": up.proxy.host if up else None,
            "upstream_port": up.proxy.port if up else None,
            "upstream_country": up.country if up else None,
            "upstream_exit_ip": up.exit_ip if up else None,
            "upstream_verdict": up.verdict if up else None,
            "fail_closed": up is None,
            "started_at": started_at,
            "last_switch_at": last_switch_at,
            "stats": stats,
        }

    async def start(self) -> None:
        if self.is_running:
            return
        running_loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        with self._lock:
            self._loop = running_loop
            self._started_at = _utc_now_iso()

    async def stop(self) -> None:
        with self._lock:
            self._generation += 1
        self.close_active_connections()
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def rebind(self, new_port: int) -> int:
        """Rebind the router to a new local port without losing active_upstream."""
        new_port = int(new_port)
        if not (1024 <= new_port <= 65535):
            raise ValueError(f"Invalid port: {new_port}")
        if self.is_running and self.bound_port == new_port:
            return self.bound_port
        old_port = self.port
        await self.stop()
        self.port = new_port
        try:
            await self.start()
        except Exception:
            self.port = old_port
            await self.start()
            raise
        return self.bound_port

    def start_in_thread(self) -> int:
        """Start the router in a dedicated daemon thread (convenient for sync callers & tests)."""
        ready = threading.Event()
        err_holder: list[BaseException] = []

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(self.start())
            except BaseException as exc:  # pragma: no cover
                err_holder.append(exc)
                ready.set()
                return
            ready.set()
            try:
                loop.run_forever()
            finally:
                try:
                    loop.run_until_complete(self.stop())
                except Exception:
                    pass
                loop.close()

        self._thread = threading.Thread(target=_runner, name=f"codex-router-{self.port}", daemon=True)
        self._thread.start()
        ready.wait(timeout=5.0)
        if err_holder:
            raise err_holder[0]
        return self.bound_port

    def stop_thread(self) -> None:
        loop = self._loop
        thread = self._thread
        self._thread = None
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self.stop(), loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=3.0)

    async def _pipe(
        self,
        src: asyncio.StreamReader,
        dst: asyncio.StreamWriter,
        stat_key: str,
    ) -> None:
        try:
            while True:
                data = await src.read(PIPE_CHUNK_SIZE)
                if not data:
                    break
                dst.write(data)
                await dst.drain()
                self._inc_stat(stat_key, len(data))
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
            pass
        finally:
            try:
                if dst.can_write_eof():
                    dst.write_eof()
            except Exception:
                pass

    @staticmethod
    async def _send_error(writer: asyncio.StreamWriter, status_code: int, reason: str, body: str) -> None:
        payload = body.encode("utf-8")
        resp = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + payload
        try:
            writer.write(resp)
            await writer.drain()
        except Exception:
            pass

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        self._inc_stat("total_requests", 1)
        self._inc_stat("active_connections", 1)
        self._register_writer(client_writer)
        up_writer: asyncio.StreamWriter | None = None
        try:
            raw = await _read_http_head(client_reader)
            if not raw:
                return

            head, rest = _split_head_and_rest(raw)
            upstream, gen = self._get_upstream_and_gen()
            if upstream is None:
                self._inc_stat("blocked_requests", 1)
                await self._send_error(
                    client_writer,
                    503,
                    "Service Unavailable",
                    "CodexManager router is fail-closed: no active account proxy configured.\n",
                )
                return

            first_line = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace").strip()
            is_connect = first_line.upper().startswith("CONNECT ")
            if is_connect:
                self._inc_stat("connect_requests", 1)
            else:
                self._inc_stat("http_requests", 1)

            try:
                method, _target, rebuilt = _rebuild_headers(
                    head,
                    auth_header=upstream.basic_auth_header,
                    force_close=not is_connect,
                )
            except ValueError as exc:
                await self._send_error(client_writer, 400, "Bad Request", f"{exc}\n")
                return

            try:
                up_reader, up_writer = await asyncio.wait_for(
                    asyncio.open_connection(upstream.proxy.host, upstream.proxy.port),
                    timeout=CONNECT_TIMEOUT_SEC,
                )
            except Exception as exc:
                self._inc_stat("upstream_errors", 1)
                await self._send_error(
                    client_writer,
                    502,
                    "Bad Gateway",
                    f"Upstream proxy unreachable ({type(exc).__name__}).\n",
                )
                return

            # Atomically verify upstream did not switch/clear while open_connection was in flight
            stale_connection = False
            with self._lock:
                if self._generation != gen or self._upstream != upstream or client_writer.is_closing():
                    stale_connection = True
                else:
                    self._active_writers.add(up_writer)
            if stale_connection:
                try:
                    if up_writer.transport is not None:
                        up_writer.transport.abort()
                    else:
                        up_writer.close()
                except Exception:
                    pass
                up_writer = None
                return

            up_writer.write(rebuilt)
            if rest:
                up_writer.write(rest)
            await up_writer.drain()
            self._inc_stat("bytes_tx", len(rebuilt) + len(rest))

            if method == "CONNECT":
                up_raw = await _read_http_head(up_reader)
                if not up_raw:
                    self._inc_stat("upstream_errors", 1)
                    await self._send_error(client_writer, 502, "Bad Gateway", "Upstream closed during CONNECT.\n")
                    return
                client_writer.write(up_raw)
                await client_writer.drain()
                self._inc_stat("bytes_rx", len(up_raw))

                up_status_line = up_raw.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
                if " 200 " not in up_status_line and not up_status_line.endswith(" 200"):
                    self._inc_stat("upstream_errors", 1)
                    return

                await asyncio.gather(
                    self._pipe(client_reader, up_writer, "bytes_tx"),
                    self._pipe(up_reader, client_writer, "bytes_rx"),
                    return_exceptions=True,
                )
            else:
                await asyncio.gather(
                    self._pipe(client_reader, up_writer, "bytes_tx"),
                    self._pipe(up_reader, client_writer, "bytes_rx"),
                    return_exceptions=True,
                )
        except (asyncio.TimeoutError, ValueError):
            await self._send_error(client_writer, 408, "Request Timeout", "Proxy request timed out.\n")
        except Exception:
            self._inc_stat("upstream_errors", 1)
        finally:
            self._inc_stat("active_connections", -1)
            for writer in (up_writer, client_writer):
                self._unregister_writer(writer)
                if writer is not None:
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except Exception:
                        pass
