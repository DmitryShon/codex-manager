import asyncio
import base64
import json
import time

import pytest

from codex_mgr.proxy import parse_proxy
from codex_mgr.router import InMemoryProxyRouter


async def _start_mock_upstream(name: str, expected_user: str, expected_pass: str):
    expected_auth = "Basic " + base64.b64encode(f"{expected_user}:{expected_pass}".encode()).decode()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        target_writer = None
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            lines = raw.decode("latin-1").split("\r\n")
            req_line = lines[0]
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("proxy-authorization") != expected_auth:
                writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return

            method, target, _ = req_line.split(" ", 2)
            if method == "CONNECT":
                host, port_s = target.rsplit(":", 1)
                t_reader, target_writer = await asyncio.open_connection(host, int(port_s))
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()

                async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                    while True:
                        chunk = await src.read(4096)
                        if not chunk:
                            break
                        dst.write(chunk)
                        await dst.drain()
                    if dst.can_write_eof():
                        dst.write_eof()

                await asyncio.gather(pipe(reader, target_writer), pipe(t_reader, writer), return_exceptions=True)
            else:
                body = json.dumps({"upstream": name, "target": target}).encode("utf-8")
                resp = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii") + body
                writer.write(resp)
                await writer.drain()
        finally:
            for w in (target_writer, writer):
                if w is not None:
                    try:
                        w.close()
                        await w.wait_closed()
                    except Exception:
                        pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


async def _start_tcp_echo():
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.read(4096)
            writer.write(b"ECHO:" + data)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


async def _raw_http_via_proxy(proxy_port: int, url: str) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    try:
        req = f"GET {url} HTTP/1.1\r\nHost: example.test\r\nConnection: close\r\n\r\n".encode("ascii")
        writer.write(req)
        await writer.drain()
        raw = await reader.read()
        head, _, body = raw.partition(b"\r\n\r\n")
        status_code = int(head.split(b" ", 2)[1])
        return status_code, body
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_router_fail_closed_hotswap_connect_and_secret_masking():
    up_a_srv, up_a_port = await _start_mock_upstream("upstream-A", "userA", "superSecretPassA")
    up_b_srv, up_b_port = await _start_mock_upstream("upstream-B", "userB", "ultraSecretPassB")
    echo_srv, echo_port = await _start_tcp_echo()

    router = InMemoryProxyRouter(host="127.0.0.1", port=0)
    await router.start()
    try:
        r_port = router.bound_port

        # 1. Fail-closed when no upstream is set
        code, body = await _raw_http_via_proxy(r_port, "http://example.test/ping")
        assert code == 503
        assert b"fail-closed" in body.lower()
        assert router.status()["fail_closed"] is True
        assert router.status()["stats"]["blocked_requests"] == 1

        # 2. Route HTTP through upstream-A with Basic Auth
        proxy_a = parse_proxy(f"http://userA:superSecretPassA@127.0.0.1:{up_a_port}")
        proxy_b = parse_proxy(f"http://userB:ultraSecretPassB@127.0.0.1:{up_b_port}")

        router.set_upstream(proxy_a, alias="acc01", country="US", exit_ip="1.2.3.4", verdict="good")
        code, body = await _raw_http_via_proxy(r_port, "http://example.test/one")
        assert code == 200
        assert json.loads(body.decode())["upstream"] == "upstream-A"

        # 3. Instant in-memory hot-swap to upstream-B (< 50 ms)
        t0 = time.perf_counter()
        router.set_upstream(proxy_b, alias="acc02", country="DE", exit_ip="5.6.7.8", verdict="good")
        swap_ms = (time.perf_counter() - t0) * 1000.0
        assert swap_ms < 50.0

        code, body = await _raw_http_via_proxy(r_port, "http://example.test/two")
        assert code == 200
        assert json.loads(body.decode())["upstream"] == "upstream-B"

        # 4. HTTPS CONNECT tunneling through upstream-B to local TCP echo server
        reader, writer = await asyncio.open_connection("127.0.0.1", r_port)
        try:
            connect_req = f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode()
            writer.write(connect_req)
            await writer.drain()
            resp_head = await reader.readuntil(b"\r\n\r\n")
            assert b"200 Connection Established" in resp_head

            writer.write(b"hello-tunnel")
            await writer.drain()
            echoed = await reader.read(1024)
            assert echoed == b"ECHO:hello-tunnel"
        finally:
            writer.close()
            await writer.wait_closed()

        # 5. Status JSON never leaks proxy passwords
        st = router.status()
        st_json = json.dumps(st)
        assert "superSecretPassA" not in st_json
        assert "ultraSecretPassB" not in st_json
        assert st["active_alias"] == "acc02"
        assert st["upstream_masked"] == f"http://userB:***@{proxy_b.host}:{proxy_b.port}"
        assert st["stats"]["connect_requests"] == 1
        assert st["stats"]["http_requests"] == 2

        # 6. Clearing upstream restores fail-closed
        router.clear_upstream()
        code, _ = await _raw_http_via_proxy(r_port, "http://example.test/after-clear")
        assert code == 503
    finally:
        await router.stop()
        for srv in (up_a_srv, up_b_srv, echo_srv):
            srv.close()
            await srv.wait_closed()


@pytest.mark.asyncio
async def test_router_drops_active_connect_tunnel_on_switch_and_clear():
    # Persistent bidirectional TCP server (stays open until client or router drops it)
    async def persistent_echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await reader.read(1024)
                if not chunk:
                    break
                writer.write(b"OK:" + chunk)
                await writer.drain()
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    persist_srv = await asyncio.start_server(persistent_echo, "127.0.0.1", 0)
    persist_port = persist_srv.sockets[0].getsockname()[1]
    up_a_srv, up_a_port = await _start_mock_upstream("up-A", "uA", "pA")
    up_b_srv, up_b_port = await _start_mock_upstream("up-B", "uB", "pB")

    router = InMemoryProxyRouter(host="127.0.0.1", port=0)
    await router.start()
    try:
        r_port = router.bound_port
        proxy_a = parse_proxy(f"http://uA:pA@127.0.0.1:{up_a_port}")
        proxy_b = parse_proxy(f"http://uB:pB@127.0.0.1:{up_b_port}")

        router.set_upstream(proxy_a, alias="acc01")

        # Open a long-lived CONNECT tunnel through proxy_a
        reader, writer = await asyncio.open_connection("127.0.0.1", r_port)
        try:
            writer.write(
                f"CONNECT 127.0.0.1:{persist_port} HTTP/1.1\r\nHost: 127.0.0.1:{persist_port}\r\n\r\n".encode()
            )
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            assert b"200 Connection Established" in head

            writer.write(b"ping1")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(64), timeout=2.0) == b"OK:ping1"

            # Switching upstream MUST forcefully tear down the existing tunnel
            router.set_upstream(proxy_b, alias="acc02")
            dropped = False
            try:
                more = await asyncio.wait_for(reader.read(64), timeout=1.5)
                if more == b"":
                    dropped = True
            except (ConnectionResetError, BrokenPipeError, OSError):
                dropped = True
            assert dropped is True, "Old CONNECT tunnel survived upstream switch!"
            assert router.status()["stats"]["closed_on_switch"] >= 1
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

        # Open a new tunnel on proxy_b, then clear_upstream() -> must also drop immediately
        reader2, writer2 = await asyncio.open_connection("127.0.0.1", r_port)
        try:
            writer2.write(
                f"CONNECT 127.0.0.1:{persist_port} HTTP/1.1\r\nHost: 127.0.0.1:{persist_port}\r\n\r\n".encode()
            )
            await writer2.drain()
            head2 = await reader2.readuntil(b"\r\n\r\n")
            assert b"200 Connection Established" in head2
            writer2.write(b"ping2")
            await writer2.drain()
            assert await asyncio.wait_for(reader2.read(64), timeout=2.0) == b"OK:ping2"

            router.clear_upstream()
            dropped2 = False
            try:
                more2 = await asyncio.wait_for(reader2.read(64), timeout=1.5)
                if more2 == b"":
                    dropped2 = True
            except (ConnectionResetError, BrokenPipeError, OSError):
                dropped2 = True
            assert dropped2 is True, "Active CONNECT tunnel survived clear_upstream!"
        finally:
            writer2.close()
            try:
                await writer2.wait_closed()
            except Exception:
                pass
    finally:
        await router.stop()
        for srv in (up_a_srv, up_b_srv, persist_srv):
            srv.close()
            await srv.wait_closed()


@pytest.mark.asyncio
async def test_router_aborts_stale_open_connection_race_and_cross_thread_switch(monkeypatch):
    import threading

    up_a_srv, up_a_port = await _start_mock_upstream("up-A", "uA", "pA")
    up_b_srv, up_b_port = await _start_mock_upstream("up-B", "uB", "pB")

    router = InMemoryProxyRouter(host="127.0.0.1", port=0)
    await router.start()
    try:
        r_port = router.bound_port
        proxy_a = parse_proxy(f"http://uA:pA@127.0.0.1:{up_a_port}")
        proxy_b = parse_proxy(f"http://uB:pB@127.0.0.1:{up_b_port}")
        router.set_upstream(proxy_a, alias="acc01")

        orig_open = asyncio.open_connection
        entered_open = asyncio.Event()
        release_open = asyncio.Event()
        sent_to_a = {"flag": False}

        async def slow_open(host, port, *args, **kwargs):
            if port == up_a_port:
                entered_open.set()
                await release_open.wait()
            return await orig_open(host, port, *args, **kwargs)

        monkeypatch.setattr(asyncio, "open_connection", slow_open)

        # Start request while proxy_a is active; pause during open_connection(proxy_a)
        req_task = asyncio.create_task(_raw_http_via_proxy(r_port, "http://example.test/race"))
        await asyncio.wait_for(entered_open.wait(), timeout=2.0)

        # Trigger upstream switch from ANOTHER THREAD (like FastAPI sync endpoint) while open_connection is in flight
        t = threading.Thread(target=lambda: router.set_upstream(proxy_b, alias="acc02"))
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive()

        release_open.set()
        try:
            code, body = await asyncio.wait_for(req_task, timeout=2.0)
            if code == 200 and b"up-A" in body:
                sent_to_a["flag"] = True
        except Exception:
            # Connection aborted/closed before returning any upstream-A response — expected!
            pass

        assert sent_to_a["flag"] is False, "Stale open_connection leaked request to old upstream!"

        # Fresh request now cleanly goes to upstream-B
        monkeypatch.setattr(asyncio, "open_connection", orig_open)
        code_b, body_b = await _raw_http_via_proxy(r_port, "http://example.test/after-race")
        assert code_b == 200
        assert json.loads(body_b.decode())["upstream"] == "up-B"
    finally:
        await router.stop()
        for srv in (up_a_srv, up_b_srv):
            srv.close()
            await srv.wait_closed()
