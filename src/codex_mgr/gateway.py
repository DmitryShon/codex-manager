from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import uvicorn
from curl_cffi import requests as curl_requests
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

from codex_mgr.checker import (
    CheckResult,
    _as_float,
    _parse_window_reset_at,
    compute_escalated_cooldown_hours,
    is_capacity_overload_error,
    parse_sse_events,
    quota_updates_from_result,
)
from codex_mgr.config import Settings, account_dir
from codex_mgr.db import VaultDB, utc_now_iso
from codex_mgr.oauth import decode_jwt_exp, extract_account_id_from_jwt, load_codex_auth_file
from codex_mgr.settings_store import DEFAULT_GATEWAY_PORT, SettingsStore
from codex_mgr.switcher import _ensure_account_installation_id, detect_active_alias, sync_live_auth_for_alias

UPSTREAM_CHATGPT_ORIGIN = "https://chatgpt.com"
UPSTREAM_CHATGPT_WS_ORIGIN = "wss://chatgpt.com"
TOP_START_MARKER = "# >>> codex-mgr gateway top start >>>"
TOP_END_MARKER = "# <<< codex-mgr gateway top end <<<"
PROVIDER_START_MARKER = "# >>> codex-mgr gateway provider start >>>"
PROVIDER_END_MARKER = "# <<< codex-mgr gateway provider end <<<"
ORIG_COMMENT_PREFIX = "# [codex-mgr-orig] "

STICKY_TTL_SEC = 6 * 3600.0
STICKY_TOUCH_DB_INTERVAL_SEC = 30.0
DEFAULT_429_BLOCK_SEC = 300.0
MAX_FAILOVER_ATTEMPTS = 3
MAX_FAILOVER_ATTEMPTS_CAP = 20
MIN_TOKEN_TTL_SEC = 60.0
UPSTREAM_TIMEOUT_SEC = 300.0
UPSTREAM_WS_MAX_MESSAGE_BYTES = 32 * 1024 * 1024
WINDOW_ACCOUNT_RESERVE_PCT = 95.0
RESET_GRACE_SEC = 5.0

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "accept-encoding",
        "authorization",
        "chatgpt-account-id",
        "cookie",
    }
)

_RESP_SKIP_HEADERS = frozenset(
    {
        "content-length",
        "content-encoding",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "set-cookie",
        "date",
        "server",
    }
)

_CONTENT_SSE_TYPES = frozenset(
    {
        "response.output_text.delta",
        "response.output_text.done",
        "response.output_item.added",
        "response.output_item.done",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_part.added",
        "response.function_call_arguments.delta",
        "response.completed",
    }
)


_WS_STRIP_HEADERS = frozenset(
    {
        "sec-websocket-key",
        "sec-websocket-version",
        "sec-websocket-extensions",
        "sec-websocket-protocol",
    }
)


def _pop_complete_sse_events(buffer: str) -> tuple[list[dict[str, Any]], str]:
    """Extract complete SSE JSON event blocks terminated by a blank line; return (events, remainder)."""
    norm = buffer.replace("\r\n", "\n")
    if "\n\n" not in norm:
        return [], norm
    parts = norm.split("\n\n")
    remainder = parts.pop()
    events: list[dict[str, Any]] = []
    for block in parts:
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        payload_str = "\n".join(data_lines).strip()
        if not payload_str or payload_str == "[DONE]":
            continue
        try:
            obj = json.loads(payload_str)
            if isinstance(obj, dict):
                events.append(obj)
        except Exception:
            continue
    return events, remainder


def _effective_quota_pct(raw_pct: Any, reset_at_iso: Any, now_utc: datetime) -> float:
    """Return effective used_pct, treating an already-elapsed reset_at window as freshly reset (0%)."""
    pct = float(raw_pct) if raw_pct is not None else 0.0
    if pct <= 0.0 or not reset_at_iso:
        return pct
    try:
        reset_dt = datetime.fromisoformat(str(reset_at_iso).replace("Z", "+00:00"))
        if reset_dt.tzinfo is None:
            reset_dt = reset_dt.replace(tzinfo=timezone.utc)
        if now_utc >= reset_dt + timedelta(seconds=RESET_GRACE_SEC):
            return 0.0
    except Exception:
        pass
    return pct


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    os.chmod(path, mode)


# ---------------------------------------------------------------------------
# Safe ~/.codex/config.toml integration (with automatic backup & 1-click revert)
# ---------------------------------------------------------------------------


def _strip_marker_block(text: str, start_marker: str, end_marker: str) -> str:
    pattern = re.compile(
        rf"(?:^|\n){re.escape(start_marker)}\n.*?{re.escape(end_marker)}\n?",
        flags=re.DOTALL,
    )
    cleaned = pattern.sub("\n", text)
    return cleaned.lstrip("\n")


def _restore_commented_orig_lines(text: str) -> str:
    out_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith(ORIG_COMMENT_PREFIX):
            out_lines.append(line[len(ORIG_COMMENT_PREFIX) :])
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if text.endswith("\n") or out_lines else "")


def _split_toml_root_and_tables(text: str) -> tuple[str, str]:
    """Split TOML into root key-value section (before first `[table]`) and the rest."""
    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("[") and not stripped.startswith("[[") or stripped.startswith("[["):
            if re.match(r"^\s*\[{1,2}[^\]]+\]{1,2}\s*(?:#.*)?$", line):
                return "".join(lines[:idx]), "".join(lines[idx:])
    return text, ""


def _comment_conflicting_root_keys(root_text: str) -> str:
    out: list[str] = []
    for line in root_text.splitlines():
        if re.match(r"^\s*(?:model_provider|openai_base_url)\s*=", line):
            out.append(f"{ORIG_COMMENT_PREFIX}{line}")
        else:
            out.append(line)
    joined = "\n".join(out)
    return (joined + "\n") if joined.strip() else ""


def inspect_codex_gateway_config(codex_dir: Path | None = None) -> dict[str, Any]:
    cdir = Path(codex_dir) if codex_dir is not None else (Path.home() / ".codex")
    cfg_path = cdir / "config.toml"
    bak_path = cdir / "config.toml.codex-mgr.bak"
    applied = False
    configured_port: int | None = None
    has_legacy_chatgpt_base_url = False
    missing_openai_base_url = False
    passthrough_provider = False
    if cfg_path.exists():
        try:
            text = cfg_path.read_text(encoding="utf-8")
            applied = TOP_START_MARKER in text and PROVIDER_START_MARKER in text
            m = re.search(
                r'(?:base_url|openai_base_url|chatgpt_base_url)\s*=\s*"http://127\.0\.0\.1:(\d+)/backend-api',
                text,
            )
            if m:
                configured_port = int(m.group(1))
            if applied and 'chatgpt_base_url = "http://127.0.0.1:' in text:
                has_legacy_chatgpt_base_url = True
            if applied and 'openai_base_url = "http://127.0.0.1:' not in text:
                missing_openai_base_url = True
            if (
                not applied
                and PROVIDER_START_MARKER in text
                and f'base_url = "{UPSTREAM_CHATGPT_ORIGIN}/backend-api/codex"' in text
            ):
                passthrough_provider = True
        except OSError:
            pass
    return {
        "applied": applied,
        "port": configured_port,
        "config_path": str(cfg_path),
        "backup_exists": bak_path.exists(),
        "backup_path": str(bak_path),
        "needs_upgrade": has_legacy_chatgpt_base_url or missing_openai_base_url,
        "passthrough_provider": passthrough_provider,
    }


def apply_gateway_to_codex_config(
    port: int,
    *,
    host: str = "127.0.0.1",
    codex_dir: Path | None = None,
) -> dict[str, Any]:
    """Idempotently add codex-mgr gateway block to ~/.codex/config.toml with one-time backup."""
    cdir = Path(codex_dir) if codex_dir is not None else (Path.home() / ".codex")
    cdir.mkdir(parents=True, exist_ok=True)
    cfg_path = cdir / "config.toml"
    bak_path = cdir / "config.toml.codex-mgr.bak"

    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""

    # Create one-time backup of original user config before first modification
    if cfg_path.exists() and not bak_path.exists() and TOP_START_MARKER not in existing:
        _atomic_write_text(bak_path, existing, mode=0o600)

    # First strip any previous codex-mgr blocks & restore commented originals so re-applying is clean
    base = _strip_marker_block(existing, TOP_START_MARKER, TOP_END_MARKER)
    base = _strip_marker_block(base, PROVIDER_START_MARKER, PROVIDER_END_MARKER)
    base = _restore_commented_orig_lines(base)

    root_part, tables_part = _split_toml_root_and_tables(base)
    root_clean = _comment_conflicting_root_keys(root_part).strip("\n")
    tables_clean = tables_part.strip("\n")

    top_block = "\n".join(
        [
            TOP_START_MARKER,
            'model_provider = "codex_mgr"',
            f'openai_base_url = "http://{host}:{int(port)}/backend-api/codex"',
            TOP_END_MARKER,
        ]
    )
    provider_block = "\n".join(
        [
            PROVIDER_START_MARKER,
            "[model_providers.codex_mgr]",
            'name = "openai"',
            f'base_url = "http://{host}:{int(port)}/backend-api/codex"',
            'wire_api = "responses"',
            "supports_websockets = true",
            "requires_openai_auth = true",
            PROVIDER_END_MARKER,
        ]
    )

    sections: list[str] = [top_block]
    if root_clean:
        sections.append(root_clean)
    if tables_clean:
        sections.append(tables_clean)
    sections.append(provider_block)

    final_text = "\n\n".join(sections) + "\n"
    _atomic_write_text(cfg_path, final_text, mode=0o600)
    return inspect_codex_gateway_config(cdir)


def revert_gateway_from_codex_config(
    codex_dir: Path | None = None,
    *,
    keep_passthrough_provider: bool = True,
) -> dict[str, Any]:
    """Disable codex-mgr gateway routing in ~/.codex/config.toml and restore original root keys.

    By default (`keep_passthrough_provider=True`), keeps `[model_providers.codex_mgr]` pointing
    directly to `https://chatgpt.com/backend-api/codex` so existing Codex chats created while the
    gateway was enabled continue working without the "Провайдер модели недоступен" error.
    """
    cdir = Path(codex_dir) if codex_dir is not None else (Path.home() / ".codex")
    cfg_path = cdir / "config.toml"
    if not cfg_path.exists():
        return inspect_codex_gateway_config(cdir)

    existing = cfg_path.read_text(encoding="utf-8")
    had_gateway_block = (TOP_START_MARKER in existing) or (PROVIDER_START_MARKER in existing)
    cleaned = _strip_marker_block(existing, TOP_START_MARKER, TOP_END_MARKER)
    cleaned = _strip_marker_block(cleaned, PROVIDER_START_MARKER, PROVIDER_END_MARKER)
    cleaned = _restore_commented_orig_lines(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip("\n")

    if keep_passthrough_provider and had_gateway_block:
        passthrough_block = "\n".join(
            [
                PROVIDER_START_MARKER,
                "[model_providers.codex_mgr]",
                'name = "openai"',
                f'base_url = "{UPSTREAM_CHATGPT_ORIGIN}/backend-api/codex"',
                'wire_api = "responses"',
                "supports_websockets = true",
                "requires_openai_auth = true",
                PROVIDER_END_MARKER,
            ]
        )
        final_text = ((cleaned + "\n\n") if cleaned else "") + passthrough_block + "\n"
    else:
        final_text = (cleaned + "\n") if cleaned else ""

    _atomic_write_text(cfg_path, final_text, mode=0o600)
    return inspect_codex_gateway_config(cdir)


# ---------------------------------------------------------------------------
# Payload & Header Sanitization (zero cross-account leakage)
# ---------------------------------------------------------------------------


def _hash_blob(blob: str) -> str:
    return hashlib.sha256(blob.encode("utf-8", errors="replace")).hexdigest()[:24]


def _deterministic_uuid(namespace: str, alias: str, original: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"codex-mgr:{namespace}:{alias}:{original}"))


def extract_encrypted_fingerprints(payload: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Collect encrypted_content hashes and reasoning/compaction item IDs from Responses `input`."""
    hashes: set[str] = set()
    item_ids: set[str] = set()
    inp = payload.get("input")
    if not isinstance(inp, list):
        return hashes, item_ids
    for item in inp:
        if not isinstance(item, dict):
            continue
        enc = item.get("encrypted_content")
        if isinstance(enc, str) and enc:
            hashes.add(_hash_blob(enc))
            if item.get("id"):
                item_ids.add(str(item["id"]))
        elif item.get("type") == "compaction" and item.get("id"):
            item_ids.add(str(item["id"]))
    return hashes, item_ids


def sanitize_responses_payload(
    payload: dict[str, Any],
    *,
    mapped_cache_key: str,
    strip_all_encrypted: bool,
    foreign_hashes: set[str],
    foreign_item_ids: set[str],
    inject_cache_key: bool = True,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Return a deep-copied payload safe to send to target account without cross-account artifacts."""
    out = copy.deepcopy(payload)
    stats = {
        "stripped_reasoning_encrypted": 0,
        "stripped_compaction": 0,
        "stripped_previous_response_id": 0,
    }

    if "prompt_cache_key" in out or (inject_cache_key and mapped_cache_key):
        out["prompt_cache_key"] = mapped_cache_key

    if (strip_all_encrypted or foreign_hashes or foreign_item_ids) and "previous_response_id" in out:
        out.pop("previous_response_id", None)
        stats["stripped_previous_response_id"] = 1

    inp = out.get("input")
    if isinstance(inp, list):
        new_input: list[Any] = []
        for item in inp:
            if not isinstance(item, dict):
                new_input.append(item)
                continue

            item_type = str(item.get("type") or "")
            item_id = str(item.get("id") or "")
            enc = item.get("encrypted_content")
            enc_hash = _hash_blob(enc) if isinstance(enc, str) and enc else None

            is_foreign = strip_all_encrypted or (
                (enc_hash is not None and enc_hash in foreign_hashes)
                or (item_id != "" and item_id in foreign_item_ids)
            )

            if item_type == "compaction":
                if is_foreign or enc is not None:
                    stats["stripped_compaction"] += 1
                    continue
                new_input.append(item)
                continue

            if enc is not None and is_foreign:
                item.pop("encrypted_content", None)
                stats["stripped_reasoning_encrypted"] += 1
                if item_type == "reasoning":
                    summary = item.get("summary")
                    content = item.get("content")
                    has_summary = isinstance(summary, list) and len(summary) > 0
                    has_content = isinstance(content, list) and len(content) > 0
                    if not has_summary and not has_content:
                        # Drop empty reasoning stub so OpenAI doesn't reject with 400
                        continue

            new_input.append(item)
        out["input"] = new_input

    return out, stats


def _rewrite_window_id(raw_window_id: str, mapped_session_id: str) -> str:
    if ":" in raw_window_id:
        _, suffix = raw_window_id.rsplit(":", 1)
        return f"{mapped_session_id}:{suffix}"
    return mapped_session_id


def build_upstream_headers(
    incoming_headers: dict[str, str],
    *,
    access_token: str,
    account_id: str | None,
    installation_id: str,
    mapped_session_id: str,
    mapped_thread_id: str,
    switched: bool,
) -> dict[str, str]:
    """Build clean upstream headers bound strictly to target account's identity and installation_id."""
    out: dict[str, str] = {}
    for raw_k, raw_v in incoming_headers.items():
        k_low = raw_k.lower()
        if k_low in _HOP_BY_HOP_HEADERS:
            continue
        if switched and k_low == "x-codex-turn-state":
            continue
        if k_low == "session-id":
            out[raw_k] = mapped_session_id
        elif k_low == "thread-id":
            out[raw_k] = mapped_thread_id
        elif k_low == "x-client-request-id":
            out[raw_k] = str(uuid.uuid4()) if switched else mapped_session_id
        elif k_low == "x-codex-window-id":
            out[raw_k] = _rewrite_window_id(raw_v, mapped_session_id)
        elif k_low == "x-codex-turn-metadata":
            try:
                meta = json.loads(raw_v)
                if isinstance(meta, dict):
                    meta["installation_id"] = installation_id
                    if "session_id" in meta:
                        meta["session_id"] = mapped_session_id
                    if "thread_id" in meta:
                        meta["thread_id"] = mapped_thread_id
                    if "window_id" in meta and isinstance(meta["window_id"], str):
                        meta["window_id"] = _rewrite_window_id(meta["window_id"], mapped_session_id)
                    if switched:
                        if "context_window_id" in meta:
                            meta["context_window_id"] = _deterministic_uuid(
                                "ctxwin", installation_id, str(meta["context_window_id"])
                            )
                        if "root_turn_id" in meta:
                            meta["root_turn_id"] = _deterministic_uuid(
                                "rootturn", installation_id, str(meta["root_turn_id"])
                            )
                        if "turn_id" in meta:
                            meta["turn_id"] = str(uuid.uuid4())
                    out[raw_k] = json.dumps(meta, separators=(",", ":"), ensure_ascii=False)
                else:
                    out[raw_k] = raw_v
            except Exception:
                out[raw_k] = raw_v
        else:
            out[raw_k] = raw_v

    out["Authorization"] = f"Bearer {access_token}"
    if account_id:
        out["ChatGPT-Account-Id"] = str(account_id)
    return out


# ---------------------------------------------------------------------------
# Upstream Stream Abstraction (curl_cffi async + mockable for tests)
# ---------------------------------------------------------------------------


@dataclass
class UpstreamResponse:
    status_code: int
    headers: dict[str, str]
    chunks: AsyncIterator[bytes]
    close_fn: Callable[[], Any] | None = None

    async def aclose(self) -> None:
        if self.close_fn is None:
            return
        res = self.close_fn()
        if asyncio.iscoroutine(res):
            await res


UpstreamStreamFn = Callable[
    [str, str, dict[str, str], bytes | None, str, float],
    Any,  # Awaitable[UpstreamResponse]
]


async def _curl_cffi_upstream_stream(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    proxy_url: str,
    timeout: float,
) -> UpstreamResponse:
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for gateway upstream request (fail-closed)")

    session = curl_requests.AsyncSession(impersonate="chrome")
    session.trust_env = False
    proxies = {"http": proxy_url, "https": proxy_url}
    try:
        resp = await session.request(
            method=method.upper(),
            url=url,
            headers=headers,
            data=body if body else None,
            proxies=proxies,
            timeout=timeout,
            stream=True,
            default_headers=False,
            discard_cookies=True,
        )
    except Exception:
        await session.close()
        raise

    resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
    closed = False

    async def _close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            await resp.aclose()
        except Exception:
            pass
        try:
            await session.close()
        except Exception:
            pass

    async def _iter_chunks() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_content():
                if chunk:
                    yield chunk
        finally:
            await _close()

    return UpstreamResponse(
        status_code=int(resp.status_code),
        headers=resp_headers,
        chunks=_iter_chunks(),
        close_fn=_close,
    )


def _extract_usage_from_response_obj(obj: Any) -> dict[str, int] | None:
    """Extract token usage (including prompt cache hits) from a Responses object or event."""
    if not isinstance(obj, dict):
        return None
    resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else obj
    usage = resp_obj.get("usage")
    if not isinstance(usage, dict):
        return None

    def _as_int(val: Any) -> int:
        try:
            return max(0, int(val))
        except Exception:
            return 0

    input_tokens = _as_int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    output_tokens = _as_int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)

    cached_tokens = 0
    in_details = usage.get("input_tokens_details")
    if isinstance(in_details, dict) and in_details.get("cached_tokens") is not None:
        cached_tokens = _as_int(in_details.get("cached_tokens"))
    elif usage.get("cached_input_tokens") is not None:
        cached_tokens = _as_int(usage.get("cached_input_tokens"))
    if input_tokens > 0:
        cached_tokens = min(cached_tokens, input_tokens)

    reasoning_tokens = 0
    out_details = usage.get("output_tokens_details")
    if isinstance(out_details, dict) and out_details.get("reasoning_tokens") is not None:
        reasoning_tokens = _as_int(out_details.get("reasoning_tokens"))

    if input_tokens == 0 and output_tokens == 0 and cached_tokens == 0 and reasoning_tokens == 0:
        return None

    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
    }


@dataclass
class UpstreamWebSocket:
    send_text_fn: Callable[[str], Any]
    recv_text_fn: Callable[[], Any]
    close_fn: Callable[[], Any] | None = None
    headers: dict[str, str] = field(default_factory=dict)

    async def send_text(self, text: str) -> None:
        res = self.send_text_fn(text)
        if asyncio.iscoroutine(res):
            await res

    async def recv_text(self) -> str | None:
        res = self.recv_text_fn()
        if asyncio.iscoroutine(res):
            res = await res
        return res

    async def aclose(self) -> None:
        if self.close_fn is None:
            return
        res = self.close_fn()
        if asyncio.iscoroutine(res):
            await res


UpstreamWsConnectFn = Callable[
    [str, dict[str, str], str, float],
    Any,  # Awaitable[UpstreamWebSocket]
]


async def _curl_cffi_upstream_ws_connect(
    url: str,
    headers: dict[str, str],
    proxy_url: str,
    timeout: float,
) -> UpstreamWebSocket:
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for gateway upstream WebSocket (fail-closed)")

    session = curl_requests.AsyncSession(impersonate="chrome")
    session.trust_env = False
    ws_headers = {
        k: v
        for k, v in headers.items()
        if k.lower() not in ("accept", "content-type")
    }
    try:
        ws = await session.ws_connect(
            url,
            headers=ws_headers,
            proxy=proxy_url,
            timeout=timeout,
            default_headers=False,
            max_message_size=UPSTREAM_WS_MAX_MESSAGE_BYTES,
        )
    except Exception:
        await session.close()
        raise

    closed = False

    async def _send_text(text: str) -> None:
        await ws.send_str(text)

    async def _recv_text() -> str | None:
        try:
            msg = await ws.recv_str()
            return str(msg) if msg is not None else None
        except Exception:
            if getattr(ws, "closed", False):
                return None
            raise

    async def _close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            await ws.close()
        except Exception:
            pass
        try:
            await session.close()
        except Exception:
            pass

    return UpstreamWebSocket(
        send_text_fn=_send_text,
        recv_text_fn=_recv_text,
        close_fn=_close,
        headers={},
    )


# ---------------------------------------------------------------------------
# Sticky Sessions, Candidate Selection & Failover Engine
# ---------------------------------------------------------------------------


@dataclass
class StickySession:
    chat_key: str
    alias: str
    mapped_session_id: str
    mapped_thread_id: str
    mapped_cache_key: str
    foreign_hashes: set[str] = field(default_factory=set)
    foreign_item_ids: set[str] = field(default_factory=set)
    last_used_monotonic: float = field(default_factory=time.monotonic)
    last_persisted_monotonic: float = field(default_factory=time.monotonic)
    switch_count: int = 0
    created_at: str = field(default_factory=_utc_now_iso)


@dataclass
class CandidateAccount:
    alias: str
    account_id_db: int
    proxy_url: str
    proxy_country: str | None
    access_token: str
    chatgpt_account_id: str | None
    installation_id: str
    quota_5h: float
    quota_weekly: float
    is_active: bool
    post_jail: bool = False


def _extract_error_from_json_bytes(raw: bytes) -> tuple[str, str]:
    try:
        obj = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return "", raw.decode("utf-8", errors="replace")[:500]
    if not isinstance(obj, dict):
        return "", str(obj)[:500]
    err = obj.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or ""), str(err.get("message") or "")
    detail = obj.get("detail")
    if isinstance(detail, dict):
        return str(detail.get("code") or ""), str(detail.get("message") or "")
    if isinstance(detail, str):
        return "", detail
    return "", str(obj.get("message") or "")


def _classify_sse_error_event(ev: dict[str, Any]) -> tuple[str | None, str]:
    """Return ('quota' | 'jail' | 'auth' | None, message) if SSE event signals a retryable/breaker error."""
    ev_type = str(ev.get("type") or "")
    err_obj: dict[str, Any] = {}
    if ev_type == "error":
        err_obj = ev.get("error") if isinstance(ev.get("error"), dict) else ev
    elif ev_type == "response.failed":
        resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else {}
        err_obj = resp_obj.get("error") if isinstance(resp_obj.get("error"), dict) else {}
    else:
        return None, ""

    code = str(err_obj.get("code") or err_obj.get("type") or "")
    msg = str(err_obj.get("message") or "")
    combined = f"{code} {msg}".lower()
    if is_capacity_overload_error(combined) or "403" in combined:
        return "jail", msg or code or "capacity_overload"
    if (
        "usage_limit_reached" in combined
        or "usage limit" in combined
        or "rate_limit" in combined
        or "quota" in combined
        or "429" in combined
    ):
        return "quota", msg or code or "usage_limit_reached"
    if "invalid_api_key" in combined or "token_expired" in combined or "unauthorized" in combined or "401" in combined:
        return "auth", msg or code or "session_expired"
    return None, msg or code


class CodexGatewayEngine:
    """L7 OpenAI Codex proxy with 1:1:1 per-account proxies, sticky sessions, sanitization & failover."""

    def __init__(
        self,
        settings: Settings,
        db: VaultDB,
        settings_store: SettingsStore,
        *,
        codex_dir: Path | None = None,
        upstream_stream_fn: UpstreamStreamFn | None = None,
        upstream_ws_connect_fn: UpstreamWsConnectFn | None = None,
        on_overview_changed: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.settings_store = settings_store
        self.codex_dir = codex_dir
        self._upstream_stream_fn = upstream_stream_fn or _curl_cffi_upstream_stream
        if upstream_ws_connect_fn is not None:
            self._upstream_ws_connect_fn: UpstreamWsConnectFn | None = upstream_ws_connect_fn
        elif upstream_stream_fn is None:
            self._upstream_ws_connect_fn = _curl_cffi_upstream_ws_connect
        else:
            # Custom HTTP stream mock supplied without WS mock (e.g. unit tests) -> stay on HTTP fallback
            self._upstream_ws_connect_fn = None
        self._on_overview_changed = on_overview_changed

        self._lock = threading.Lock()
        self._sticky: dict[str, StickySession] = {}
        self._temp_blocked: dict[str, tuple[float, str]] = {}
        self._recent_failovers: deque[dict[str, Any]] = deque(maxlen=25)
        self._recent_requests: deque[dict[str, Any]] = deque(maxlen=30)
        self._stats: dict[str, int] = {
            "total_requests": 0,
            "responses_requests": 0,
            "failovers": 0,
            "circuit_breaks": 0,
            "sanitized_requests": 0,
            "compaction_stripped": 0,
            "blocked_no_accounts": 0,
            "analytics_dropped": 0,
            "upstream_errors": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "usage_tracked_responses": 0,
            "ws_native_turns": 0,
            "ws_fallback_turns": 0,
        }
        self._load_sticky_from_db()

    def _load_sticky_from_db(self) -> None:
        rows = self.db.list_gateway_sticky_sessions()
        if not rows:
            return
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        stale_keys: list[str] = []
        loaded: dict[str, StickySession] = {}
        for row in rows:
            chat_key = str(row.get("chat_key") or "").strip()
            alias = str(row.get("alias") or "").strip()
            if not chat_key or not alias:
                continue
            age_sec = 0.0
            last_used_raw = row.get("last_used_at")
            if last_used_raw:
                try:
                    lu_dt = datetime.fromisoformat(str(last_used_raw).replace("Z", "+00:00"))
                    if lu_dt.tzinfo is None:
                        lu_dt = lu_dt.replace(tzinfo=timezone.utc)
                    age_sec = max(0.0, (now_utc - lu_dt).total_seconds())
                except Exception:
                    age_sec = 0.0
            if age_sec > STICKY_TTL_SEC:
                stale_keys.append(chat_key)
                continue
            try:
                f_hashes = set(json.loads(row.get("foreign_hashes_json") or "[]"))
            except Exception:
                f_hashes = set()
            try:
                f_ids = set(json.loads(row.get("foreign_item_ids_json") or "[]"))
            except Exception:
                f_ids = set()
            loaded[chat_key] = StickySession(
                chat_key=chat_key,
                alias=alias,
                mapped_session_id=str(row.get("mapped_session_id") or _deterministic_uuid("session", alias, chat_key)),
                mapped_thread_id=str(row.get("mapped_thread_id") or _deterministic_uuid("thread", alias, chat_key)),
                mapped_cache_key=str(row.get("mapped_cache_key") or _deterministic_uuid("cache", alias, chat_key)),
                foreign_hashes=f_hashes,
                foreign_item_ids=f_ids,
                last_used_monotonic=now_mono - age_sec,
                last_persisted_monotonic=now_mono,
                switch_count=int(row.get("switch_count") or 0),
                created_at=str(row.get("created_at") or _utc_now_iso()),
            )
        with self._lock:
            self._sticky.update(loaded)
        if stale_keys:
            self.db.delete_gateway_sticky_sessions(stale_keys)

    def _persist_sticky(self, sticky: StickySession) -> None:
        try:
            self.db.upsert_gateway_sticky_session(
                chat_key=sticky.chat_key,
                alias=sticky.alias,
                mapped_session_id=sticky.mapped_session_id,
                mapped_thread_id=sticky.mapped_thread_id,
                mapped_cache_key=sticky.mapped_cache_key,
                foreign_hashes=sticky.foreign_hashes,
                foreign_item_ids=sticky.foreign_item_ids,
                switch_count=sticky.switch_count,
                created_at=sticky.created_at,
                last_used_at=_utc_now_iso(),
            )
            with self._lock:
                sticky.last_persisted_monotonic = time.monotonic()
        except Exception:
            pass

    def _inc(self, key: str, delta: int = 1) -> None:
        with self._lock:
            self._stats[key] = self._stats.get(key, 0) + delta

    def _record_usage(
        self,
        usage: dict[str, int] | None,
        *,
        trace_entry: dict[str, Any] | None = None,
    ) -> None:
        if not usage:
            return
        in_tok = int(usage.get("input_tokens") or 0)
        cached_tok = int(usage.get("cached_input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        reas_tok = int(usage.get("reasoning_tokens") or 0)
        hit_pct = round((cached_tok / in_tok) * 100.0, 1) if in_tok > 0 else None
        with self._lock:
            self._stats["input_tokens"] = self._stats.get("input_tokens", 0) + in_tok
            self._stats["cached_input_tokens"] = self._stats.get("cached_input_tokens", 0) + cached_tok
            self._stats["output_tokens"] = self._stats.get("output_tokens", 0) + out_tok
            self._stats["reasoning_tokens"] = self._stats.get("reasoning_tokens", 0) + reas_tok
            self._stats["usage_tracked_responses"] = self._stats.get("usage_tracked_responses", 0) + 1
            if trace_entry is not None:
                trace_entry["input_tokens"] = in_tok
                trace_entry["cached_input_tokens"] = cached_tok
                trace_entry["output_tokens"] = out_tok
                if hit_pct is not None:
                    trace_entry["cache_hit_pct"] = hit_pct

    def _notify_changed(self, payload: dict[str, Any]) -> None:
        if self._on_overview_changed is not None:
            try:
                self._on_overview_changed(payload)
            except Exception:
                pass

    def _prune_stale(self) -> None:
        now = time.monotonic()
        with self._lock:
            stale_chats = [k for k, v in self._sticky.items() if (now - v.last_used_monotonic) > STICKY_TTL_SEC]
            for k in stale_chats:
                self._sticky.pop(k, None)
            expired_blocks = [a for a, (until_m, _) in self._temp_blocked.items() if now >= until_m]
            for a in expired_blocks:
                self._temp_blocked.pop(a, None)
        if stale_chats:
            self.db.delete_gateway_sticky_sessions(stale_chats)

    def _is_temp_blocked(self, alias: str) -> bool:
        now = time.monotonic()
        with self._lock:
            entry = self._temp_blocked.get(alias)
            if not entry:
                return False
            if now >= entry[0]:
                self._temp_blocked.pop(alias, None)
                return False
            return True

    def _mark_temp_blocked(self, alias: str, duration_sec: float, reason: str) -> None:
        with self._lock:
            self._temp_blocked[alias] = (time.monotonic() + max(30.0, duration_sec), reason)

    def _record_request_trace(
        self,
        *,
        method: str,
        path: str,
        alias: str | None,
        status: int,
        latency_ms: int,
        kind: str,
        usage: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "timestamp": _utc_now_iso(),
            "method": method,
            "path": path[:120],
            "alias": alias,
            "status": status,
            "latency_ms": latency_ms,
            "kind": kind,
        }
        with self._lock:
            self._recent_requests.appendleft(entry)
        if usage is not None:
            self._record_usage(usage, trace_entry=entry)
        return entry

    def _build_candidate_from_row(
        self,
        acc: dict[str, Any],
        *,
        active_alias: str | None,
        now_utc: datetime,
        cdir: Path,
    ) -> CandidateAccount | None:
        alias = str(acc["alias"])
        if not acc.get("proxy_id"):
            return None
        proxy_row = self.db.get_proxy(acc["proxy_id"])
        if not proxy_row or not proxy_row.get("raw_url"):
            return None
        if proxy_row.get("verdict") in ("dead", "burned"):
            return None

        acc_path = account_dir(self.settings, alias)
        auth_doc = load_codex_auth_file(acc_path)
        if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
            return None
        tokens = auth_doc["tokens"]
        access_token = str(tokens.get("access_token") or "").strip()
        if not access_token:
            return None
        exp_dt = decode_jwt_exp(access_token)
        if exp_dt is not None and (exp_dt - now_utc).total_seconds() <= MIN_TOKEN_TTL_SEC:
            return None

        chatgpt_acc_id = (
            tokens.get("account_id")
            or extract_account_id_from_jwt(tokens.get("id_token"))
            or extract_account_id_from_jwt(access_token)
        )
        inst_id = _ensure_account_installation_id(self.settings, alias, cdir)
        q5h = _effective_quota_pct(acc.get("quota_5h_used_pct"), acc.get("quota_5h_reset_at"), now_utc)
        qwk = _effective_quota_pct(acc.get("quota_weekly_used_pct"), acc.get("quota_weekly_reset_at"), now_utc)
        return CandidateAccount(
            alias=alias,
            account_id_db=int(acc["id"]),
            proxy_url=str(proxy_row["raw_url"]),
            proxy_country=proxy_row.get("country"),
            access_token=access_token,
            chatgpt_account_id=str(chatgpt_acc_id) if chatgpt_acc_id else None,
            installation_id=inst_id,
            quota_5h=q5h,
            quota_weekly=qwk,
            is_active=(alias == active_alias),
            post_jail=bool(int(acc.get("post_jail") or 0)),
        )

    def _find_service_candidate(
        self,
        incoming_account_id: str | None,
        *,
        exclude: set[str],
    ) -> CandidateAccount | None:
        """Select account for non-chat workspace/account/settings endpoints.

        Must match the desktop app's signed-in ChatGPT-Account-Id (or active_alias) so
        `/wham/accounts/check` and `/wham/settings/user` never fail workspace verification.
        """
        self._prune_stale()
        active_alias = detect_active_alias(self.settings, self.db, self.settings_store, codex_dir=self.codex_dir)
        if active_alias:
            try:
                sync_live_auth_for_alias(self.settings, self.db, active_alias, codex_dir=self.codex_dir)
            except Exception:
                pass

        now_utc = datetime.now(timezone.utc)
        cdir = Path(self.codex_dir) if self.codex_dir is not None else (Path.home() / ".codex")
        active_cand: CandidateAccount | None = None
        fallback_ready: list[CandidateAccount] = []

        for acc in self.db.list_accounts():
            alias = str(acc["alias"])
            if alias in exclude or acc.get("status") == "deactivated":
                continue
            cand = self._build_candidate_from_row(acc, active_alias=active_alias, now_utc=now_utc, cdir=cdir)
            if cand is None:
                continue
            if incoming_account_id and cand.chatgpt_account_id == incoming_account_id:
                return cand
            if alias == active_alias:
                active_cand = cand
            if acc.get("status") == "codex_ready" and not self.db.is_in_cooldown(acc)[0]:
                fallback_ready.append(cand)

        if active_cand is not None:
            return active_cand
        if fallback_ready:
            fallback_ready.sort(key=lambda c: (c.quota_5h, c.quota_weekly, c.alias))
            return fallback_ready[0]
        return None

    def _list_candidates(self, *, exclude: set[str] | None = None) -> list[CandidateAccount]:
        self._prune_stale()
        excluded = exclude or set()
        active_alias = detect_active_alias(self.settings, self.db, self.settings_store, codex_dir=self.codex_dir)
        if active_alias:
            try:
                sync_live_auth_for_alias(self.settings, self.db, active_alias, codex_dir=self.codex_dir)
            except Exception:
                pass

        now_utc = datetime.now(timezone.utc)
        cdir = Path(self.codex_dir) if self.codex_dir is not None else (Path.home() / ".codex")
        out: list[CandidateAccount] = []
        for acc in self.db.list_accounts():
            alias = str(acc["alias"])
            if alias in excluded or self._is_temp_blocked(alias):
                continue
            # Respect user's auto-switch pool checkbox (default enabled=1 when unset)
            if acc.get("auto_switch_enabled") is not None and not int(acc.get("auto_switch_enabled")):
                continue
            # Strictly only codex_ready accounts (never deactivated, jailed_403, probation, cooldown, session_expired)
            if acc.get("status") != "codex_ready":
                continue
            if self.db.is_in_cooldown(acc)[0]:
                continue
            cand = self._build_candidate_from_row(acc, active_alias=active_alias, now_utc=now_utc, cdir=cdir)
            if cand is not None:
                out.append(cand)
        return out

    def _has_other_pool_accounts(self, active_alias: str | None) -> bool:
        """Return True if at least one non-deactivated account other than active_alias is in the auto-switch pool."""
        if not active_alias:
            return False
        for acc in self.db.list_accounts():
            alias = str(acc["alias"])
            if alias == active_alias:
                continue
            if acc.get("status") == "deactivated":
                continue
            if acc.get("auto_switch_enabled") is not None and not int(acc.get("auto_switch_enabled")):
                continue
            return True
        return False

    def _window_reserve_cap(self, fail_thresh: float, *, protect_window: bool) -> float:
        if not protect_window:
            return fail_thresh
        return min(fail_thresh, WINDOW_ACCOUNT_RESERVE_PCT)

    def _pick_best_candidate(
        self,
        candidates: list[CandidateAccount],
        *,
        is_new_chat: bool,
        protect_window: bool | None = None,
    ) -> CandidateAccount | None:
        cfg = self.settings_store.load()
        new_thresh = float(cfg.gateway_new_chat_threshold_pct)
        fail_thresh = float(cfg.gateway_failover_threshold_pct)

        if protect_window is None:
            active_cands = [c for c in candidates if c.is_active]
            active_alias = active_cands[0].alias if active_cands else detect_active_alias(
                self.settings, self.db, self.settings_store, codex_dir=self.codex_dir
            )
            protect_window = len(candidates) > 1 or self._has_other_pool_accounts(active_alias)

        window_cap = self._window_reserve_cap(fail_thresh, protect_window=protect_window)

        # Tier 1 & 2: non-window accounts (healthy first, post-jail strictly 2nd priority).
        # Window account (is_active) is kept in reserve as Tier 3 and capped at WINDOW_ACCOUNT_RESERVE_PCT (85%)
        # whenever other pool accounts exist, so ChatGPT.app never sees 100% and locks input.
        non_window_viable = [
            c for c in candidates if not c.is_active and max(c.quota_5h, c.quota_weekly) < fail_thresh
        ]
        window_viable = [
            c for c in candidates if c.is_active and max(c.quota_5h, c.quota_weekly) < window_cap
        ]

        if non_window_viable:
            primary = [c for c in non_window_viable if not c.post_jail]
            tier = primary if primary else non_window_viable
        elif window_viable:
            tier = window_viable
        else:
            return None

        # Sequential drain:
        # 1) Finish an already-started 5h window (highest quota_5h first).
        # 2) If all 5h windows are at 0%, finish an account already started this week (highest quota_weekly first)
        #    so we drain accounts one-by-one to 100% instead of spreading weekly quota evenly across the pool.
        # 3) Otherwise pick deterministically by alias.
        def _drain_key(c: CandidateAccount) -> tuple[int, float, int, float, str]:
            return (
                0 if c.quota_5h > 0.0 else 1,
                -c.quota_5h if c.quota_5h > 0.0 else 0.0,
                0 if c.quota_weekly > 0.0 else 1,
                -c.quota_weekly if c.quota_weekly > 0.0 else 0.0,
                c.alias,
            )

        fresh = [c for c in tier if max(c.quota_5h, c.quota_weekly) < new_thresh]
        if fresh:
            fresh.sort(key=_drain_key)
            return fresh[0]
        # All accounts in this tier are already >= new_thresh (but < fail_thresh):
        # finish the one closest to completion first instead of bouncing between them.
        pool = list(tier)
        pool.sort(key=lambda c: (-c.quota_5h, -c.quota_weekly, c.alias))
        return pool[0]

    def _resolve_candidate_for_chat(
        self,
        chat_key: str,
        *,
        incoming_payload: dict[str, Any] | None,
        exclude: set[str],
        force_switch_reason: str | None = None,
    ) -> tuple[CandidateAccount | None, StickySession | None, bool]:
        """Select candidate account + StickySession. Returns (candidate, sticky, switched_now)."""
        candidates = self._list_candidates(exclude=exclude)
        by_alias = {c.alias: c for c in candidates}
        cfg = self.settings_store.load()
        fail_thresh = float(cfg.gateway_failover_threshold_pct)
        active_alias = detect_active_alias(self.settings, self.db, self.settings_store, codex_dir=self.codex_dir)
        protect_window = len(candidates) > 1 or self._has_other_pool_accounts(active_alias)
        window_cap = self._window_reserve_cap(fail_thresh, protect_window=protect_window)

        with self._lock:
            existing = self._sticky.get(chat_key)

        if existing is not None and existing.alias in by_alias and force_switch_reason is None:
            cand = by_alias[existing.alias]
            max_q = max(cand.quota_5h, cand.quota_weekly)
            # Keep live/sticky chat pinned to its account until its threshold is actually reached
            # (fail_thresh for normal pool accounts, window_cap=min(fail_thresh, 95%) for the window account).
            limit = window_cap if (cand.is_active and protect_window) else fail_thresh
            if max_q < limit:
                now_mono = time.monotonic()
                should_persist = False
                with self._lock:
                    existing.last_used_monotonic = now_mono
                    if (now_mono - existing.last_persisted_monotonic) >= STICKY_TOUCH_DB_INTERVAL_SEC:
                        should_persist = True
                if should_persist:
                    self._persist_sticky(existing)
                return cand, existing, False
            force_switch_reason = (
                f"window_reserve_{int(max_q)}%"
                if (cand.is_active and protect_window)
                else f"threshold_{int(max_q)}%"
            )
            candidates = [c for c in candidates if c.alias != existing.alias]

        picked = self._pick_best_candidate(
            candidates,
            is_new_chat=(existing is None),
            protect_window=protect_window,
        )
        if picked is None:
            return None, existing, False

        switched = existing is not None and existing.alias != picked.alias
        prev_alias = existing.alias if existing is not None else None

        foreign_hashes = set(existing.foreign_hashes) if existing else set()
        foreign_ids = set(existing.foreign_item_ids) if existing else set()
        if switched and incoming_payload is not None:
            h_set, id_set = extract_encrypted_fingerprints(incoming_payload)
            foreign_hashes |= h_set
            foreign_ids |= id_set

        new_sticky = StickySession(
            chat_key=chat_key,
            alias=picked.alias,
            mapped_session_id=_deterministic_uuid("session", picked.alias, chat_key),
            mapped_thread_id=_deterministic_uuid("thread", picked.alias, chat_key),
            mapped_cache_key=_deterministic_uuid("cache", picked.alias, chat_key),
            foreign_hashes=foreign_hashes,
            foreign_item_ids=foreign_ids,
            last_used_monotonic=time.monotonic(),
            switch_count=(existing.switch_count + 1) if switched and existing else 0,
            created_at=existing.created_at if existing else _utc_now_iso(),
        )
        with self._lock:
            self._sticky[chat_key] = new_sticky
            if switched:
                self._stats["failovers"] = self._stats.get("failovers", 0) + 1
                self._recent_failovers.appendleft(
                    {
                        "timestamp": _utc_now_iso(),
                        "from_alias": prev_alias,
                        "to_alias": picked.alias,
                        "reason": force_switch_reason or "account_unavailable",
                        "chat_key": chat_key[:16],
                    }
                )
        self._persist_sticky(new_sticky)
        if switched:
            self.db.log_event(
                picked.account_id_db,
                "gateway_failover",
                "ok",
                {
                    "from_alias": prev_alias,
                    "to_alias": picked.alias,
                    "reason": force_switch_reason or "account_unavailable",
                    "chat_key": chat_key[:16],
                },
            )
            self._notify_changed({"source": "gateway_failover", "from": prev_alias, "to": picked.alias})
        return picked, new_sticky, switched

    def _record_account_failure(
        self,
        cand: CandidateAccount,
        kind: str,
        reason: str,
        retry_after_sec: int | None = None,
    ) -> None:
        if kind == "jail":
            self._inc("circuit_breaks", 1)
            cfg = self.settings_store.load()
            cd_hours = compute_escalated_cooldown_hours(
                self.db,
                cand.account_id_db,
                steps=cfg.jail_cooldown_steps_hours,
            )
            cd_sec = max(cd_hours * 3600, retry_after_sec if (retry_after_sec and retry_after_sec > 60) else 0)
            cd_until = (datetime.now(timezone.utc) + timedelta(seconds=cd_sec)).isoformat()
            self.db.update_account(
                cand.alias,
                status="jailed_403",
                cooldown_until=cd_until,
                post_jail=1,
                auto_switch_enabled=0,
            )
            self.db.log_event(
                cand.account_id_db,
                "gateway_circuit_breaker",
                "jailed_403",
                {"reason": reason[:300], "cooldown_hours": cd_hours},
            )
            self._mark_temp_blocked(cand.alias, float(cd_sec), "jailed_403")
            self._notify_changed({"source": "gateway_circuit_breaker", "alias": cand.alias})
        elif kind == "quota":
            block_sec = float(retry_after_sec) if (retry_after_sec and retry_after_sec > 0) else DEFAULT_429_BLOCK_SEC
            self._mark_temp_blocked(cand.alias, block_sec, "quota_429")
            quota_fields: dict[str, Any] = {"quota_checked_at": utc_now_iso()}
            if "weekly" in reason.lower():
                quota_fields["quota_weekly_used_pct"] = 100.0
            else:
                quota_fields["quota_5h_used_pct"] = 100.0
            self.db.update_account(cand.alias, **quota_fields)
            self.db.log_event(
                cand.account_id_db,
                "gateway_quota_limit",
                "quota_exhausted",
                {"reason": reason[:300], "retry_after_sec": retry_after_sec},
            )
            self._notify_changed({"source": "gateway_quota_limit", "alias": cand.alias})
        elif kind == "auth":
            self._mark_temp_blocked(cand.alias, 600.0, "session_expired")
            self.db.update_account(cand.alias, status="session_expired")
            self.db.log_event(
                cand.account_id_db,
                "gateway_auth_error",
                "session_expired",
                {"reason": reason[:300]},
            )
            self._notify_changed({"source": "gateway_auth_error", "alias": cand.alias})

    def _update_quota_from_response_headers(
        self,
        cand: CandidateAccount,
        headers: dict[str, str],
    ) -> tuple[float | None, float | None]:
        """Parse live x-codex-*-used-percent / reset-at headers from /codex/responses and update vault.db."""
        lower = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        q5h = _as_float(lower.get("x-codex-primary-used-percent"))
        qwk = _as_float(lower.get("x-codex-secondary-used-percent"))
        if q5h is None and qwk is None:
            return None, None

        def _parse_reset(at_key: str, after_key: str) -> str | None:
            raw_at = lower.get(at_key)
            if raw_at:
                try:
                    ts = float(raw_at)
                    if ts > 1_000_000_000:
                        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                except ValueError:
                    pass
            raw_after = lower.get(after_key)
            if raw_after:
                try:
                    sec = float(raw_after)
                    if sec >= 0:
                        return (datetime.now(timezone.utc) + timedelta(seconds=sec)).isoformat()
                except ValueError:
                    pass
            return None

        q5h_reset = _parse_reset("x-codex-primary-reset-at", "x-codex-primary-reset-after-seconds")
        qwk_reset = _parse_reset("x-codex-secondary-reset-at", "x-codex-secondary-reset-after-seconds")
        plan_type = lower.get("x-codex-plan-type") or None

        updates = quota_updates_from_result(
            CheckResult(
                status="healthy",
                plan_type=plan_type,
                quota_5h_used_pct=q5h,
                quota_weekly_used_pct=qwk,
                quota_5h_reset_at=q5h_reset,
                quota_weekly_reset_at=qwk_reset,
            ),
            now_iso=utc_now_iso(),
        )
        if updates:
            self.db.update_account(cand.alias, **updates)
        if q5h is not None:
            cand.quota_5h = q5h
        if qwk is not None:
            cand.quota_weekly = qwk
        return q5h, qwk

    def _sanitize_quota_response_headers(
        self,
        resp_hdrs: dict[str, str],
        cand: CandidateAccount,
    ) -> dict[str, str]:
        """Avoid leaking 95-100% single-account quota headers to Codex app-server while spare pool exists."""
        cfg = self.settings_store.load()
        mask_threshold = min(float(cfg.gateway_failover_threshold_pct), 95.0)
        q5h_hdr = _as_float(resp_hdrs.get("x-codex-primary-used-percent"))
        qwk_hdr = _as_float(resp_hdrs.get("x-codex-secondary-used-percent"))
        max_hdr = max(
            q5h_hdr if q5h_hdr is not None else -1.0,
            qwk_hdr if qwk_hdr is not None else -1.0,
        )
        if max_hdr < mask_threshold:
            return resp_hdrs

        spare_pool = self._list_candidates(exclude={cand.alias})
        spare = self._pick_best_candidate(spare_pool, is_new_chat=False)
        if spare is None:
            return resp_hdrs

        out = dict(resp_hdrs)
        if "x-codex-primary-used-percent" in out:
            out["x-codex-primary-used-percent"] = str(int(round(spare.quota_5h)))
        if "x-codex-secondary-used-percent" in out:
            out["x-codex-secondary-used-percent"] = str(int(round(spare.quota_weekly)))
        return out

    def _update_quota_from_usage_body(self, cand: CandidateAccount, raw_body: bytes) -> None:
        try:
            u_body = json.loads(raw_body.decode("utf-8", errors="replace"))
        except Exception:
            return
        if not isinstance(u_body, dict):
            return
        rate_limit = u_body.get("rate_limit")
        if not isinstance(rate_limit, dict):
            return
        primary = rate_limit.get("primary_window")
        secondary = rate_limit.get("secondary_window")
        q5h = _as_float(primary.get("used_percent")) if isinstance(primary, dict) else (
            0.0 if (primary is None and rate_limit.get("allowed") is not False and rate_limit.get("limit_reached") is not True) else None
        )
        qwk = _as_float(secondary.get("used_percent")) if isinstance(secondary, dict) else None
        q5h_reset = _parse_window_reset_at(primary) if isinstance(primary, dict) else None
        qwk_reset = _parse_window_reset_at(secondary) if isinstance(secondary, dict) else None
        plan_type = str(u_body["plan_type"]) if u_body.get("plan_type") is not None else None
        updates = quota_updates_from_result(
            CheckResult(
                status="healthy",
                plan_type=plan_type,
                quota_5h_used_pct=q5h,
                quota_weekly_used_pct=qwk,
                quota_5h_reset_at=q5h_reset,
                quota_weekly_reset_at=qwk_reset,
            ),
            now_iso=utc_now_iso(),
        )
        if updates:
            self.db.update_account(cand.alias, **updates)

    def status(self) -> dict[str, Any]:
        self._prune_stale()
        cfg = self.settings_store.load()
        all_accounts = self.db.list_accounts()
        pool_selected_aliases = [
            str(a["alias"])
            for a in all_accounts
            if a.get("auto_switch_enabled") is None or bool(int(a.get("auto_switch_enabled")))
        ]
        candidates = self._list_candidates()
        active_alias = detect_active_alias(self.settings, self.db, self.settings_store, codex_dir=self.codex_dir)
        protect_window = len(candidates) > 1 or self._has_other_pool_accounts(active_alias)
        active_row = next((a for a in all_accounts if str(a["alias"]) == active_alias), None) if active_alias else None
        suggested_cand = self._pick_best_candidate(
            [c for c in candidates if not c.is_active],
            is_new_chat=True,
            protect_window=False,
        )
        window_account_info: dict[str, Any] | None = None
        now_utc = datetime.now(timezone.utc)
        if active_alias and active_row is not None:
            win_q5h = _effective_quota_pct(active_row.get("quota_5h_used_pct"), active_row.get("quota_5h_reset_at"), now_utc)
            win_qwk = _effective_quota_pct(active_row.get("quota_weekly_used_pct"), active_row.get("quota_weekly_reset_at"), now_utc)
            window_account_info = {
                "alias": active_alias,
                "status": active_row.get("status"),
                "quota_5h": win_q5h,
                "quota_weekly": win_qwk,
                "reserve_pct": int(WINDOW_ACCOUNT_RESERVE_PCT),
                "protected": protect_window,
                "locked_by_quota": bool(
                    max(win_q5h, win_qwk) >= 99.0 and suggested_cand is not None
                ),
                "suggested_alias": suggested_cand.alias if suggested_cand is not None else None,
            }

        with self._lock:
            sticky_list = [
                {
                    "chat_key": s.chat_key[:16],
                    "alias": s.alias,
                    "switch_count": s.switch_count,
                    "created_at": s.created_at,
                }
                for s in sorted(self._sticky.values(), key=lambda x: x.last_used_monotonic, reverse=True)[:15]
            ]
            stats = dict(self._stats)
            recent_failovers = list(self._recent_failovers)
            recent_requests = list(self._recent_requests)
            temp_blocked = list(self._temp_blocked.keys())

        in_tok = int(stats.get("input_tokens") or 0)
        cached_tok = int(stats.get("cached_input_tokens") or 0)
        cache_stats = {
            "input_tokens": in_tok,
            "cached_input_tokens": cached_tok,
            "uncached_input_tokens": max(0, in_tok - cached_tok),
            "output_tokens": int(stats.get("output_tokens") or 0),
            "reasoning_tokens": int(stats.get("reasoning_tokens") or 0),
            "responses": int(stats.get("usage_tracked_responses") or 0),
            "cache_hit_pct": round((cached_tok / in_tok) * 100.0, 1) if in_tok > 0 else None,
            "ws_native_turns": int(stats.get("ws_native_turns") or 0),
            "ws_fallback_turns": int(stats.get("ws_fallback_turns") or 0),
        }

        return {
            "enabled": cfg.gateway_enabled,
            "port": cfg.gateway_port,
            "new_chat_threshold_pct": cfg.gateway_new_chat_threshold_pct,
            "failover_threshold_pct": cfg.gateway_failover_threshold_pct,
            "window_reserve_pct": int(WINDOW_ACCOUNT_RESERVE_PCT),
            "window_account": window_account_info,
            "healthy_candidates": len(candidates),
            "candidate_aliases": [c.alias for c in candidates],
            "pool_selected_count": len(pool_selected_aliases),
            "pool_total_count": len(all_accounts),
            "pool_selected_aliases": pool_selected_aliases,
            "temp_blocked_aliases": temp_blocked,
            "sticky_sessions": sticky_list,
            "recent_failovers": recent_failovers,
            "recent_requests": recent_requests,
            "stats": stats,
            "cache_stats": cache_stats,
            "codex_config": inspect_codex_gateway_config(self.codex_dir),
        }

    def _extract_chat_key(self, headers: dict[str, str], payload: dict[str, Any] | None) -> str:
        for k in ("session-id", "thread-id", "x-client-request-id"):
            for hk, hv in headers.items():
                if hk.lower() == k and hv.strip():
                    return hv.strip()
        if isinstance(payload, dict) and payload.get("prompt_cache_key"):
            return str(payload["prompt_cache_key"]).strip()
        return "default"

    async def _handle_service_request(
        self,
        *,
        method: str,
        upstream_path: str,
        upstream_url: str,
        incoming_headers: dict[str, str],
        raw_body: bytes,
        is_usage: bool,
    ) -> Response:
        """Forward non-chat workspace/account/settings/models requests strictly on the signed-in account."""
        t0 = time.monotonic()
        incoming_acc_id = next(
            (v.strip() for k, v in incoming_headers.items() if k.lower() == "chatgpt-account-id" and v.strip()),
            None,
        )
        cand = self._find_service_candidate(incoming_acc_id, exclude=set())
        if cand is None:
            self._inc("blocked_no_accounts", 1)
            self._record_request_trace(
                method=method,
                path=upstream_path,
                alias=None,
                status=503,
                latency_ms=int((time.monotonic() - t0) * 1000),
                kind="service",
            )
            return JSONResponse(
                {
                    "error": {
                        "message": "CodexManager gateway: no active account with valid proxy available.",
                        "type": "codex_mgr_no_accounts",
                    }
                },
                status_code=503,
            )

        # Preserve original headers cleanly, swapping only auth + account_id + hop-by-hop headers
        up_headers: dict[str, str] = {}
        for k, v in incoming_headers.items():
            if k.lower() in _HOP_BY_HOP_HEADERS:
                continue
            up_headers[k] = v
        up_headers["Authorization"] = f"Bearer {cand.access_token}"
        if cand.chatgpt_account_id:
            up_headers["ChatGPT-Account-Id"] = cand.chatgpt_account_id

        try:
            up_resp = await self._upstream_stream_fn(
                method,
                upstream_url,
                up_headers,
                raw_body if raw_body else None,
                cand.proxy_url,
                60.0,
            )
        except Exception as exc:
            self._inc("upstream_errors", 1)
            self._record_request_trace(
                method=method,
                path=upstream_path,
                alias=cand.alias,
                status=502,
                latency_ms=int((time.monotonic() - t0) * 1000),
                kind="service",
            )
            return JSONResponse(
                {"error": {"message": f"CodexManager gateway proxy error ({type(exc).__name__})"}},
                status_code=502,
            )

        status_code = up_resp.status_code
        ctype = up_resp.headers.get("content-type", "").lower()
        resp_hdrs = {k: v for k, v in up_resp.headers.items() if k.lower() not in _RESP_SKIP_HEADERS}
        resp_hdrs["X-CodexMgr-Account"] = cand.alias

        if "text/event-stream" in ctype:
            self._record_request_trace(
                method=method,
                path=upstream_path,
                alias=cand.alias,
                status=status_code,
                latency_ms=int((time.monotonic() - t0) * 1000),
                kind="service_sse",
            )
            return StreamingResponse(
                up_resp.chunks,
                status_code=status_code,
                headers=resp_hdrs,
                media_type="text/event-stream",
            )

        buf = bytearray()
        try:
            async for ch in up_resp.chunks:
                buf.extend(ch)
        finally:
            await up_resp.aclose()
        raw_resp = bytes(buf)

        if is_usage and status_code == 200:
            self._update_quota_from_usage_body(cand, raw_resp)
            # If signed-in window account hit limit, keep UI unlocked while healthy pool accounts exist
            try:
                u_obj = json.loads(raw_resp.decode("utf-8", errors="replace"))
                if isinstance(u_obj, dict) and isinstance(u_obj.get("rate_limit"), dict):
                    rl = u_obj["rate_limit"]
                    if rl.get("limit_reached") is True or rl.get("allowed") is False:
                        pool = self._list_candidates(exclude={cand.alias})
                        if self._pick_best_candidate(pool, is_new_chat=False) is not None:
                            rl["allowed"] = True
                            rl["limit_reached"] = False
                            raw_resp = json.dumps(u_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            except Exception:
                pass

        self._record_request_trace(
            method=method,
            path=upstream_path,
            alias=cand.alias,
            status=status_code,
            latency_ms=int((time.monotonic() - t0) * 1000),
            kind="usage" if is_usage else "service",
        )
        return Response(content=raw_resp, status_code=status_code, headers=resp_hdrs)

    def _max_failover_attempts(self) -> int:
        """Allow failover to traverse the full healthy pool (not stop at 3 when several accounts expire/429)."""
        pool_size = len(self._list_candidates())
        return max(MAX_FAILOVER_ATTEMPTS, min(MAX_FAILOVER_ATTEMPTS_CAP, pool_size + 1))

    async def handle_request(self, request: Request, full_path: str) -> Response:
        t0 = time.monotonic()
        self._inc("total_requests", 1)
        method = request.method.upper()
        query = request.url.query
        upstream_path = f"/{full_path.lstrip('/')}"
        upstream_url = f"{UPSTREAM_CHATGPT_ORIGIN}{upstream_path}" + (f"?{query}" if query else "")

        # Drop telemetry analytics locally (zero leakage of local workspace paths / git remotes)
        if "analytics-events" in upstream_path:
            self._inc("analytics_dropped", 1)
            return JSONResponse({"ok": True}, status_code=202)

        raw_body = await request.body()
        incoming_headers = {k: v for k, v in request.headers.items()}
        clean_path = upstream_path.rstrip("/")
        is_compact = method == "POST" and clean_path.endswith("/codex/responses/compact")
        is_responses = method == "POST" and (clean_path.endswith("/codex/responses") or is_compact)
        is_usage = method == "GET" and clean_path.endswith("/wham/usage")

        # Non-chat workspace/account/settings/models endpoints must match the app's signed-in account
        if not is_responses:
            return await self._handle_service_request(
                method=method,
                upstream_path=upstream_path,
                upstream_url=upstream_url,
                incoming_headers=incoming_headers,
                raw_body=raw_body,
                is_usage=is_usage,
            )

        parsed_payload: dict[str, Any] | None = None
        if raw_body:
            self._inc("responses_requests", 1)
            try:
                decoded = json.loads(raw_body.decode("utf-8"))
                if isinstance(decoded, dict):
                    parsed_payload = decoded
            except Exception:
                parsed_payload = None

        chat_key = self._extract_chat_key(incoming_headers, parsed_payload)
        tried_aliases: set[str] = set()
        force_reason: str | None = None
        last_error_status = 503
        last_error_body: dict[str, Any] = {
            "error": {
                "message": "CodexManager gateway: no healthy accounts with quota available.",
                "type": "codex_mgr_no_accounts",
            }
        }

        max_attempts = self._max_failover_attempts()
        for _attempt in range(max_attempts):
            cand, sticky, switched = self._resolve_candidate_for_chat(
                chat_key,
                incoming_payload=parsed_payload,
                exclude=tried_aliases,
                force_switch_reason=force_reason,
            )
            if cand is None or sticky is None:
                self._inc("blocked_no_accounts", 1)
                if not tried_aliases:
                    all_cands = self._list_candidates()
                    win_info = self.status().get("window_account")
                    if (
                        isinstance(win_info, dict)
                        and win_info.get("protected")
                        and win_info.get("alias")
                        and max(float(win_info.get("quota_5h") or 0.0), float(win_info.get("quota_weekly") or 0.0))
                        >= WINDOW_ACCOUNT_RESERVE_PCT
                    ):
                        # Return 429 (not 503) so Codex does NOT loop "Reconnecting 1/5..5/5"
                        last_error_status = 429
                        last_error_body = {
                            "error": {
                                "code": "usage_limit_reached",
                                "message": (
                                    f"CodexManager gateway: all pool accounts are exhausted; "
                                    f"window account '{win_info['alias']}' is held at {int(WINDOW_ACCOUNT_RESERVE_PCT)}% "
                                    f"reserve to keep ChatGPT.app unlocked."
                                ),
                                "type": "codex_mgr_window_reserve",
                            }
                        }
                    elif all_cands:
                        # Pool has healthy accounts, all currently at/above quota threshold -> 429 without reconnect loop
                        last_error_status = 429
                        last_error_body = {
                            "error": {
                                "code": "usage_limit_reached",
                                "message": "CodexManager gateway: all pool accounts reached quota limits.",
                                "type": "codex_mgr_pool_exhausted",
                            }
                        }
                return JSONResponse(last_error_body, status_code=last_error_status)

            tried_aliases.add(cand.alias)
            send_body = raw_body
            if is_responses and parsed_payload is not None:
                clean_payload, san_stats = sanitize_responses_payload(
                    parsed_payload,
                    mapped_cache_key=sticky.mapped_cache_key,
                    strip_all_encrypted=switched,
                    foreign_hashes=sticky.foreign_hashes,
                    foreign_item_ids=sticky.foreign_item_ids,
                    inject_cache_key=not is_compact,
                )
                if (
                    san_stats["stripped_reasoning_encrypted"] > 0
                    or san_stats["stripped_compaction"] > 0
                    or san_stats["stripped_previous_response_id"] > 0
                ):
                    self._inc("sanitized_requests", 1)
                if san_stats["stripped_compaction"] > 0:
                    self._inc("compaction_stripped", san_stats["stripped_compaction"])
                send_body = json.dumps(clean_payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

            up_headers = build_upstream_headers(
                incoming_headers,
                access_token=cand.access_token,
                account_id=cand.chatgpt_account_id,
                installation_id=cand.installation_id,
                mapped_session_id=sticky.mapped_session_id,
                mapped_thread_id=sticky.mapped_thread_id,
                switched=switched,
            )

            try:
                up_resp = await self._upstream_stream_fn(
                    method,
                    upstream_url,
                    up_headers,
                    send_body if send_body else None,
                    cand.proxy_url,
                    UPSTREAM_TIMEOUT_SEC,
                )
            except Exception as exc:
                self._inc("upstream_errors", 1)
                force_reason = f"proxy_error:{type(exc).__name__}"
                last_error_status = 502
                last_error_body = {
                    "error": {
                        "message": f"CodexManager gateway upstream error on {cand.alias}: {type(exc).__name__}",
                        "type": "codex_mgr_upstream_error",
                    }
                }
                continue

            status_code = up_resp.status_code
            ctype = up_resp.headers.get("content-type", "").lower()
            accept_hdr = next(
                (v.lower() for k, v in incoming_headers.items() if k.lower() == "accept"),
                "",
            )
            wants_stream = bool(isinstance(parsed_payload, dict) and parsed_payload.get("stream") is True)
            is_sse = "text/event-stream" in ctype or (
                is_responses
                and status_code == 200
                and "application/json" not in ctype
                and (wants_stream or "text/event-stream" in accept_hdr)
            )

            # Handle non-200 responses before streaming anything to Codex
            if status_code in (401, 403, 429) or (status_code >= 500 and not is_sse):
                err_buf = bytearray()
                try:
                    async for ch in up_resp.chunks:
                        err_buf.extend(ch)
                        if len(err_buf) > 32768:
                            break
                finally:
                    await up_resp.aclose()

                raw_err_bytes = bytes(err_buf)
                code_str, msg_str = _extract_error_from_json_bytes(raw_err_bytes)
                retry_after_raw = up_resp.headers.get("retry-after")
                retry_after_sec: int | None = None
                if retry_after_raw and retry_after_raw.strip().isdigit():
                    retry_after_sec = int(retry_after_raw.strip())

                if status_code == 403 or "cf-mitigated" in up_resp.headers or is_capacity_overload_error(msg_str):
                    self._record_account_failure(cand, "jail", msg_str or f"http_{status_code}", retry_after_sec)
                    force_reason = f"jailed_{status_code}"
                elif status_code == 429:
                    self._update_quota_from_response_headers(cand, up_resp.headers)
                    self._record_account_failure(cand, "quota", msg_str or "http_429", retry_after_sec)
                    force_reason = "quota_429"
                elif status_code == 401:
                    self._record_account_failure(cand, "auth", msg_str or "http_401")
                    force_reason = "session_expired_401"
                else:
                    force_reason = f"http_{status_code}"

                last_error_status = status_code
                try:
                    parsed_err = json.loads(raw_err_bytes.decode("utf-8", errors="replace"))
                    if isinstance(parsed_err, dict):
                        last_error_body = parsed_err
                except Exception:
                    last_error_body = {"error": {"message": msg_str or f"HTTP {status_code}"}}
                continue

            # Update live quota in vault.db immediately from OpenAI response headers
            if is_responses and status_code == 200:
                self._update_quota_from_response_headers(cand, up_resp.headers)

            # For SSE responses: buffer initial events until first real content so we can failover
            # transparently if OpenAI returns HTTP 200 with an immediate SSE error (at capacity / 429).
            if is_responses and is_sse:
                pre_chunks: list[bytes] = []
                sse_text_acc = ""
                retry_kind: str | None = None
                retry_msg = ""
                stream_exhausted = False
                it = up_resp.chunks.__aiter__()

                while True:
                    try:
                        chunk = await it.__anext__()
                    except StopAsyncIteration:
                        stream_exhausted = True
                        break
                    pre_chunks.append(chunk)
                    sse_text_acc += chunk.decode("utf-8", errors="replace")
                    events = parse_sse_events(sse_text_acc)
                    has_content = False
                    for ev in events:
                        rk, rm = _classify_sse_error_event(ev)
                        if rk is not None:
                            retry_kind, retry_msg = rk, rm
                            break
                        if str(ev.get("type") or "") in _CONTENT_SSE_TYPES:
                            has_content = True
                            break
                    if retry_kind is not None or has_content or len(sse_text_acc) > 16384:
                        break

                if retry_kind is not None:
                    await up_resp.aclose()
                    self._record_account_failure(cand, retry_kind, retry_msg)
                    force_reason = f"sse_{retry_kind}"
                    last_error_status = 429 if retry_kind == "quota" else (403 if retry_kind == "jail" else 401)
                    last_error_body = {"error": {"message": retry_msg}}
                    continue

                trace_entry = self._record_request_trace(
                    method=method,
                    path=upstream_path,
                    alias=cand.alias,
                    status=status_code,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    kind="responses_sse",
                )

                async def _stream_sse(
                    initial: list[bytes],
                    rest_it: AsyncIterator[bytes],
                    exhausted: bool,
                    resp_ref: UpstreamResponse,
                    trace_ref: dict[str, Any],
                ) -> AsyncIterator[bytes]:
                    usage_recorded = False
                    sse_scan_buf = ""

                    def _scan_usage(raw_chunk: bytes) -> None:
                        nonlocal usage_recorded, sse_scan_buf
                        if usage_recorded:
                            return
                        sse_scan_buf += raw_chunk.decode("utf-8", errors="replace")
                        evs, sse_scan_buf = _pop_complete_sse_events(sse_scan_buf)
                        if len(sse_scan_buf) > 131072:
                            sse_scan_buf = sse_scan_buf[-32768:]
                        for ev in evs:
                            if str(ev.get("type") or "") == "response.completed":
                                u = _extract_usage_from_response_obj(ev)
                                if u:
                                    self._record_usage(u, trace_entry=trace_ref)
                                    usage_recorded = True
                                    break

                    try:
                        for c in initial:
                            _scan_usage(c)
                            yield c
                        if not exhausted:
                            async for c in rest_it:
                                _scan_usage(c)
                                yield c
                        if not usage_recorded and sse_scan_buf.strip():
                            tail_evs, _ = _pop_complete_sse_events(sse_scan_buf + "\n\n")
                            for ev in tail_evs:
                                if str(ev.get("type") or "") == "response.completed":
                                    u = _extract_usage_from_response_obj(ev)
                                    if u:
                                        self._record_usage(u, trace_entry=trace_ref)
                                        usage_recorded = True
                                        break
                    finally:
                        await resp_ref.aclose()

                resp_hdrs = {k: v for k, v in up_resp.headers.items() if k.lower() not in _RESP_SKIP_HEADERS}
                resp_hdrs = self._sanitize_quota_response_headers(resp_hdrs, cand)
                resp_hdrs["X-CodexMgr-Account"] = cand.alias
                resp_hdrs.setdefault("cache-control", "no-cache")
                resp_hdrs["x-accel-buffering"] = "no"
                return StreamingResponse(
                    _stream_sse(pre_chunks, it, stream_exhausted, up_resp, trace_entry),
                    status_code=status_code,
                    headers=resp_hdrs,
                    media_type="text/event-stream",
                )

            # Standard non-SSE response
            buf = bytearray()
            try:
                async for ch in up_resp.chunks:
                    buf.extend(ch)
            finally:
                await up_resp.aclose()
            raw_resp = bytes(buf)
            json_usage: dict[str, int] | None = None
            if is_responses and status_code == 200 and raw_resp:
                try:
                    parsed_resp = json.loads(raw_resp.decode("utf-8", errors="replace"))
                    json_usage = _extract_usage_from_response_obj(parsed_resp)
                except Exception:
                    json_usage = None
            resp_hdrs = {k: v for k, v in up_resp.headers.items() if k.lower() not in _RESP_SKIP_HEADERS}
            resp_hdrs = self._sanitize_quota_response_headers(resp_hdrs, cand)
            resp_hdrs["X-CodexMgr-Account"] = cand.alias
            self._record_request_trace(
                method=method,
                path=upstream_path,
                alias=cand.alias,
                status=status_code,
                latency_ms=int((time.monotonic() - t0) * 1000),
                kind="responses_json",
                usage=json_usage,
            )
            return Response(content=raw_resp, status_code=status_code, headers=resp_hdrs)

        return JSONResponse(last_error_body, status_code=last_error_status)

    async def handle_websocket(self, websocket: WebSocket, upstream_path: str = "/backend-api/codex/responses") -> None:
        """Native WebSocket passthrough with per-account proxy, seamless failover, and HTTP SSE fallback."""
        await websocket.accept()
        base_headers: dict[str, str] = {
            k: v
            for k, v in websocket.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS and k.lower() not in _WS_STRIP_HEADERS
        }
        base_headers["Accept"] = "text/event-stream"
        base_headers["Content-Type"] = "application/json"

        ws_history: dict[str, list[Any]] = {}
        ws_history_order: deque[str] = deque()
        last_resp_id: str | None = None
        last_create_template: dict[str, Any] | None = None
        native_ws: UpstreamWebSocket | None = None
        native_alias: str | None = None
        native_ws_initialized = False
        native_known_resp_ids: set[str] = set()
        ws_transport_disabled = self._upstream_ws_connect_fn is None

        async def _close_native_ws() -> None:
            nonlocal native_ws, native_alias, native_ws_initialized
            if native_ws is not None:
                try:
                    await native_ws.aclose()
                except Exception:
                    pass
                native_ws = None
                native_alias = None
                native_ws_initialized = False
                native_known_resp_ids.clear()

        def _remember_ws_history(resp_id: str, items: list[Any]) -> None:
            nonlocal last_resp_id
            if not resp_id:
                return
            last_resp_id = resp_id
            if resp_id not in ws_history:
                ws_history_order.append(resp_id)
            ws_history[resp_id] = copy.deepcopy(items)
            while len(ws_history_order) > 20:
                old = ws_history_order.popleft()
                ws_history.pop(old, None)

        upstream_url = f"{UPSTREAM_CHATGPT_ORIGIN}/{upstream_path.lstrip('/')}"
        ws_upstream_url = f"{UPSTREAM_CHATGPT_WS_ORIGIN}/{upstream_path.lstrip('/')}"

        try:
            while True:
                raw_text = await websocket.receive_text()
                try:
                    msg = json.loads(raw_text)
                except Exception:
                    await websocket.send_text(
                        json.dumps({"type": "error", "error": {"message": "Invalid JSON in WebSocket request"}})
                    )
                    continue
                if not isinstance(msg, dict):
                    continue

                turn_headers = dict(base_headers)
                client_meta = msg.get("client_metadata")
                if isinstance(client_meta, dict):
                    for mk, hk in (
                        ("session_id", "session-id"),
                        ("thread_id", "thread-id"),
                        ("x-codex-window-id", "x-codex-window-id"),
                        ("x-codex-turn-metadata", "x-codex-turn-metadata"),
                        ("turn_id", "x-client-request-id"),
                    ):
                        val = client_meta.get(mk)
                        if isinstance(val, str) and val.strip():
                            turn_headers[hk] = val.strip()

                msg_type = str(msg.get("type") or "")
                if msg_type == "response.create":
                    tpl = {
                        k: copy.deepcopy(v)
                        for k, v in msg.items()
                        if k not in ("input", "previous_response_id", "generate", "client_metadata")
                    }
                    tpl["type"] = "response.create"
                    last_create_template = tpl

                # Prewarm (`generate: false`): forward natively over upstream WS when available so OpenAI
                # warms KV prompt cache; fall back to instant local prewarm if WS upstream is unavailable.
                if msg.get("generate") is False:
                    pre_inp = msg.get("input") if isinstance(msg.get("input"), list) else []
                    native_prewarm_ok = False
                    if not ws_transport_disabled and self._upstream_ws_connect_fn is not None:
                        pre_chat_key = self._extract_chat_key(turn_headers, msg)
                        cand, sticky, switched = self._resolve_candidate_for_chat(
                            pre_chat_key,
                            incoming_payload=msg,
                            exclude=set(),
                            force_switch_reason=None,
                        )
                        if cand is not None and sticky is not None:
                            if native_ws is not None and (native_alias != cand.alias or switched):
                                await _close_native_ws()
                            try:
                                if native_ws is None:
                                    up_headers = build_upstream_headers(
                                        turn_headers,
                                        access_token=cand.access_token,
                                        account_id=cand.chatgpt_account_id,
                                        installation_id=cand.installation_id,
                                        mapped_session_id=sticky.mapped_session_id,
                                        mapped_thread_id=sticky.mapped_thread_id,
                                        switched=switched,
                                    )
                                    native_ws = await self._upstream_ws_connect_fn(
                                        ws_upstream_url,
                                        up_headers,
                                        cand.proxy_url,
                                        UPSTREAM_TIMEOUT_SEC,
                                    )
                                    native_alias = cand.alias
                                pre_frame = copy.deepcopy(msg)
                                if not native_ws_initialized and pre_frame.get("type") != "response.create":
                                    pre_frame["type"] = "response.create"
                                pre_frame["prompt_cache_key"] = sticky.mapped_cache_key
                                await native_ws.send_text(
                                    json.dumps(pre_frame, separators=(",", ":"), ensure_ascii=False)
                                )
                                pre_events: list[dict[str, Any]] = []
                                pre_resp_id: str | None = None
                                pre_failed = False
                                while True:
                                    ev_raw = await native_ws.recv_text()
                                    if ev_raw is None:
                                        pre_failed = True
                                        break
                                    try:
                                        ev_obj = json.loads(ev_raw)
                                    except Exception:
                                        continue
                                    if not isinstance(ev_obj, dict):
                                        continue
                                    et = str(ev_obj.get("type") or "")
                                    rk, _ = _classify_sse_error_event(ev_obj)
                                    if rk is not None or et in ("error", "response.failed"):
                                        pre_failed = True
                                        break
                                    pre_events.append(ev_obj)
                                    if et in ("response.created", "response.completed") and isinstance(
                                        ev_obj.get("response"), dict
                                    ):
                                        rid = ev_obj["response"].get("id")
                                        if rid:
                                            pre_resp_id = str(rid)
                                    if et == "response.completed":
                                        break
                                if not pre_failed and pre_events:
                                    native_ws_initialized = True
                                    if pre_resp_id:
                                        _remember_ws_history(pre_resp_id, pre_inp)
                                        native_known_resp_ids.add(pre_resp_id)
                                    for ev_obj in pre_events:
                                        await websocket.send_text(
                                            json.dumps(ev_obj, separators=(",", ":"), ensure_ascii=False)
                                        )
                                    native_prewarm_ok = True
                                else:
                                    await _close_native_ws()
                            except Exception:
                                await _close_native_ws()

                    if not native_prewarm_ok:
                        pre_id = f"resp_pw_{uuid.uuid4().hex[:16]}"
                        _remember_ws_history(pre_id, pre_inp)
                        await websocket.send_text(
                            json.dumps(
                                {"type": "response.created", "response": {"id": pre_id, "status": "in_progress", "output": []}},
                                separators=(",", ":"),
                                ensure_ascii=False,
                            )
                        )
                        await websocket.send_text(
                            json.dumps(
                                {"type": "response.completed", "response": {"id": pre_id, "status": "completed", "output": []}},
                                separators=(",", ":"),
                                ensure_ascii=False,
                            )
                        )
                    continue

                t0 = time.monotonic()
                self._inc("total_requests", 1)
                self._inc("responses_requests", 1)

                # Build clean HTTP Responses payload from WS `response.create` / `response.append` envelope
                is_append_frame = msg_type == "response.append"
                http_payload: dict[str, Any] = {}
                if is_append_frame and isinstance(last_create_template, dict):
                    for k, v in last_create_template.items():
                        if k not in ("type", "client_metadata", "generate"):
                            http_payload[k] = copy.deepcopy(v)
                for k, v in msg.items():
                    if k not in ("type", "client_metadata", "generate"):
                        http_payload[k] = v
                http_payload["stream"] = True
                http_payload["store"] = False

                # Stitch incremental WebSocket input when referencing a previous_response_id
                # (or implicit last_resp_id on `response.append`)
                cur_input = http_payload.get("input")
                cur_items: list[Any] = list(cur_input) if isinstance(cur_input, list) else []
                prev_id = http_payload.pop("previous_response_id", None)
                lookup_prev_id = (
                    prev_id
                    if isinstance(prev_id, str) and prev_id
                    else (last_resp_id if is_append_frame else None)
                )
                if isinstance(lookup_prev_id, str) and lookup_prev_id in ws_history:
                    full_input = copy.deepcopy(ws_history[lookup_prev_id]) + cur_items
                else:
                    full_input = cur_items
                http_payload["input"] = full_input

                chat_key = self._extract_chat_key(turn_headers, http_payload)
                tried_aliases: set[str] = set()
                force_reason: str | None = None
                last_error_msg = "CodexManager gateway: no healthy accounts with quota available."
                last_error_type = "codex_mgr_no_accounts"
                delivered = False

                max_attempts = self._max_failover_attempts()
                for _attempt in range(max_attempts):
                    cand, sticky, switched = self._resolve_candidate_for_chat(
                        chat_key,
                        incoming_payload=http_payload,
                        exclude=tried_aliases,
                        force_switch_reason=force_reason,
                    )
                    if cand is None or sticky is None:
                        self._inc("blocked_no_accounts", 1)
                        if not tried_aliases:
                            all_cands = self._list_candidates()
                            win_info = self.status().get("window_account")
                            if (
                                isinstance(win_info, dict)
                                and win_info.get("protected")
                                and win_info.get("alias")
                                and max(
                                    float(win_info.get("quota_5h") or 0.0),
                                    float(win_info.get("quota_weekly") or 0.0),
                                )
                                >= WINDOW_ACCOUNT_RESERVE_PCT
                            ):
                                last_error_msg = (
                                    f"CodexManager gateway: all pool accounts are exhausted; "
                                    f"window account '{win_info['alias']}' is held at "
                                    f"{int(WINDOW_ACCOUNT_RESERVE_PCT)}% reserve to keep ChatGPT.app unlocked."
                                )
                                last_error_type = "usage_limit_reached"
                            elif all_cands:
                                last_error_msg = "CodexManager gateway: all pool accounts reached quota limits."
                                last_error_type = "usage_limit_reached"
                        break

                    tried_aliases.add(cand.alias)
                    up_headers = build_upstream_headers(
                        turn_headers,
                        access_token=cand.access_token,
                        account_id=cand.chatgpt_account_id,
                        installation_id=cand.installation_id,
                        mapped_session_id=sticky.mapped_session_id,
                        mapped_thread_id=sticky.mapped_thread_id,
                        switched=switched,
                    )

                    # ---- Path 1: Native upstream WebSocket passthrough (preserves previous_response_id & KV cache) ----
                    if not ws_transport_disabled and self._upstream_ws_connect_fn is not None:
                        if native_ws is not None and (native_alias != cand.alias or switched):
                            await _close_native_ws()

                        ws_connect_failed_kind: str | None = None
                        ws_connect_err_msg = ""
                        if native_ws is None:
                            try:
                                native_ws = await self._upstream_ws_connect_fn(
                                    ws_upstream_url,
                                    up_headers,
                                    cand.proxy_url,
                                    UPSTREAM_TIMEOUT_SEC,
                                )
                                native_alias = cand.alias
                            except Exception as exc:
                                err_text = str(exc)
                                low = err_text.lower()
                                if "403" in low or "cf-mitigated" in low or is_capacity_overload_error(err_text):
                                    ws_connect_failed_kind = "jail"
                                    ws_connect_err_msg = err_text or "ws_403"
                                elif "429" in low:
                                    ws_connect_failed_kind = "quota"
                                    ws_connect_err_msg = err_text or "ws_429"
                                elif "401" in low:
                                    ws_connect_failed_kind = "auth"
                                    ws_connect_err_msg = err_text or "ws_401"
                                else:
                                    # Proxy/transport cannot upgrade WS -> transparently fall back to HTTP SSE
                                    ws_transport_disabled = True
                                    await _close_native_ws()

                        if ws_connect_failed_kind is not None:
                            await _close_native_ws()
                            self._record_account_failure(cand, ws_connect_failed_kind, ws_connect_err_msg)
                            force_reason = f"ws_{ws_connect_failed_kind}"
                            last_error_msg = ws_connect_err_msg
                            last_error_type = f"ws_{ws_connect_failed_kind}"
                            continue

                        if native_ws is not None and not ws_transport_disabled:
                            can_native_append = (
                                is_append_frame
                                and native_ws_initialized
                                and not switched
                                and native_alias == cand.alias
                                and (lookup_prev_id is None or lookup_prev_id in native_known_resp_ids)
                            )
                            can_incremental = (
                                not is_append_frame
                                and native_ws_initialized
                                and not switched
                                and isinstance(prev_id, str)
                                and prev_id in native_known_resp_ids
                                and native_alias == cand.alias
                            )
                            can_native_passthrough_other = (
                                msg_type not in ("response.create", "response.append")
                                and native_ws_initialized
                                and not switched
                                and native_alias == cand.alias
                            )
                            if can_native_passthrough_other:
                                ws_payload = copy.deepcopy(msg)
                            elif can_native_append:
                                ws_payload = copy.deepcopy(msg)
                                if "input" in ws_payload:
                                    ws_payload["input"] = cur_items
                            elif can_incremental:
                                ws_payload = copy.deepcopy(msg)
                                ws_payload["type"] = "response.create"
                                ws_payload["input"] = cur_items
                                ws_payload["previous_response_id"] = prev_id
                            else:
                                # Fresh upstream WS (account switch, failover, reconnect, or first turn):
                                # OpenAI requires `response.create` as the first websocket event.
                                ws_payload = (
                                    copy.deepcopy(last_create_template)
                                    if (is_append_frame and isinstance(last_create_template, dict))
                                    else {}
                                )
                                for k, v in msg.items():
                                    if k not in ("type", "previous_response_id"):
                                        ws_payload[k] = copy.deepcopy(v)
                                ws_payload["type"] = "response.create"
                                ws_payload.pop("previous_response_id", None)
                                ws_payload["input"] = full_input

                            clean_ws_payload, san_stats = sanitize_responses_payload(
                                ws_payload,
                                mapped_cache_key=sticky.mapped_cache_key,
                                strip_all_encrypted=switched,
                                foreign_hashes=sticky.foreign_hashes,
                                foreign_item_ids=sticky.foreign_item_ids,
                                inject_cache_key=not (can_native_append or can_native_passthrough_other),
                            )
                            if can_incremental and isinstance(prev_id, str) and not switched:
                                # Preserve server-owned previous_response_id on same account
                                clean_ws_payload["previous_response_id"] = prev_id
                            if (
                                san_stats["stripped_reasoning_encrypted"] > 0
                                or san_stats["stripped_compaction"] > 0
                                or san_stats["stripped_previous_response_id"] > 0
                            ):
                                self._inc("sanitized_requests", 1)
                            if san_stats["stripped_compaction"] > 0:
                                self._inc("compaction_stripped", san_stats["stripped_compaction"])

                            try:
                                await native_ws.send_text(
                                    json.dumps(clean_ws_payload, separators=(",", ":"), ensure_ascii=False)
                                )
                            except Exception:
                                await _close_native_ws()
                                ws_transport_disabled = True

                            if native_ws is not None and not ws_transport_disabled:
                                initial_events: list[dict[str, Any]] = []
                                retry_kind: str | None = None
                                retry_msg = ""
                                ws_ended = False
                                ws_dropped_before_content = False
                                ws_protocol_error_before_content = False

                                while True:
                                    try:
                                        ev_raw = await native_ws.recv_text()
                                    except Exception:
                                        ev_raw = None
                                    if ev_raw is None:
                                        ws_ended = True
                                        ws_dropped_before_content = len(initial_events) == 0
                                        break
                                    try:
                                        ev_obj = json.loads(ev_raw)
                                    except Exception:
                                        continue
                                    if not isinstance(ev_obj, dict):
                                        continue
                                    rk, rm = _classify_sse_error_event(ev_obj)
                                    if rk is not None:
                                        retry_kind, retry_msg = rk, rm
                                        break
                                    initial_events.append(ev_obj)
                                    et = str(ev_obj.get("type") or "")
                                    if et in ("response.completed", "response.failed", "response.incomplete", "error"):
                                        if et in ("error", "response.failed") and not any(
                                            str(e.get("type") or "") in _CONTENT_SSE_TYPES
                                            for e in initial_events[:-1]
                                        ):
                                            err_obj = ev_obj.get("error")
                                            if not isinstance(err_obj, dict) and isinstance(ev_obj.get("response"), dict):
                                                err_obj = ev_obj["response"].get("error")
                                            err_text = (
                                                str(err_obj.get("message") or "")
                                                if isinstance(err_obj, dict)
                                                else ""
                                            ).lower()
                                            if (
                                                et == "error"
                                                or "websocket" in err_text
                                                or "unknown parameter" in err_text
                                                or "previous_response_id" in err_text
                                            ):
                                                ws_protocol_error_before_content = True
                                        ws_ended = True
                                        break
                                    if et in _CONTENT_SSE_TYPES:
                                        break

                                if retry_kind is not None:
                                    await _close_native_ws()
                                    self._record_account_failure(cand, retry_kind, retry_msg)
                                    force_reason = f"ws_{retry_kind}"
                                    last_error_msg = retry_msg
                                    last_error_type = f"ws_{retry_kind}"
                                    continue

                                if ws_dropped_before_content:
                                    await _close_native_ws()
                                    ws_transport_disabled = True
                                elif ws_protocol_error_before_content:
                                    # Close desynced/rejected WS and transparently rescue this turn via HTTP SSE
                                    await _close_native_ws()
                                else:
                                    native_ws_initialized = True
                                    completed_resp_id: str | None = None
                                    completed_output: list[Any] | None = None
                                    completed_usage: dict[str, int] | None = None
                                    done_items: list[Any] = []

                                    async def _emit_native(ev_obj: dict[str, Any]) -> None:
                                        nonlocal completed_resp_id, completed_output, completed_usage
                                        et = str(ev_obj.get("type") or "")
                                        if et == "response.output_item.done" and isinstance(ev_obj.get("item"), dict):
                                            done_items.append(ev_obj["item"])
                                        elif et == "response.completed" and isinstance(ev_obj.get("response"), dict):
                                            r_obj = ev_obj["response"]
                                            if r_obj.get("id"):
                                                completed_resp_id = str(r_obj["id"])
                                            if isinstance(r_obj.get("output"), list) and r_obj["output"]:
                                                completed_output = list(r_obj["output"])
                                            u = _extract_usage_from_response_obj(ev_obj)
                                            if u:
                                                completed_usage = u
                                        await websocket.send_text(
                                            json.dumps(ev_obj, separators=(",", ":"), ensure_ascii=False)
                                        )

                                    for ev in initial_events:
                                        await _emit_native(ev)
                                    if not ws_ended:
                                        while True:
                                            try:
                                                ev_raw = await native_ws.recv_text()
                                            except Exception:
                                                ev_raw = None
                                            if ev_raw is None:
                                                await _close_native_ws()
                                                break
                                            try:
                                                ev_obj = json.loads(ev_raw)
                                            except Exception:
                                                continue
                                            if not isinstance(ev_obj, dict):
                                                continue
                                            await _emit_native(ev_obj)
                                            et = str(ev_obj.get("type") or "")
                                            if et in ("response.completed", "response.failed", "response.incomplete", "error"):
                                                break

                                    if completed_resp_id:
                                        out_items = completed_output if completed_output is not None else done_items
                                        _remember_ws_history(completed_resp_id, full_input + out_items)
                                        native_known_resp_ids.add(completed_resp_id)

                                    self._inc("ws_native_turns", 1)
                                    self._record_request_trace(
                                        method="WS",
                                        path=upstream_path,
                                        alias=cand.alias,
                                        status=200,
                                        latency_ms=int((time.monotonic() - t0) * 1000),
                                        kind="responses_ws_native",
                                        usage=completed_usage,
                                    )
                                    delivered = True
                                    break

                    # ---- Path 2: HTTP SSE fallback ----
                    clean_payload, san_stats = sanitize_responses_payload(
                        http_payload,
                        mapped_cache_key=sticky.mapped_cache_key,
                        strip_all_encrypted=switched,
                        foreign_hashes=sticky.foreign_hashes,
                        foreign_item_ids=sticky.foreign_item_ids,
                    )
                    if (
                        san_stats["stripped_reasoning_encrypted"] > 0
                        or san_stats["stripped_compaction"] > 0
                        or san_stats["stripped_previous_response_id"] > 0
                    ):
                        self._inc("sanitized_requests", 1)
                    if san_stats["stripped_compaction"] > 0:
                        self._inc("compaction_stripped", san_stats["stripped_compaction"])

                    send_body = json.dumps(clean_payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

                    try:
                        http_up_headers = {
                            k: v for k, v in up_headers.items() if k.lower() != "openai-beta"
                        }
                        up_resp = await self._upstream_stream_fn(
                            "POST",
                            upstream_url,
                            http_up_headers,
                            send_body,
                            cand.proxy_url,
                            UPSTREAM_TIMEOUT_SEC,
                        )
                    except Exception as exc:
                        self._inc("upstream_errors", 1)
                        force_reason = f"proxy_error:{type(exc).__name__}"
                        last_error_msg = f"CodexManager gateway upstream error on {cand.alias}: {type(exc).__name__}"
                        last_error_type = "codex_mgr_upstream_error"
                        continue

                    status_code = up_resp.status_code
                    if status_code in (401, 403, 429) or status_code >= 500:
                        err_buf = bytearray()
                        try:
                            async for ch in up_resp.chunks:
                                err_buf.extend(ch)
                                if len(err_buf) > 32768:
                                    break
                        finally:
                            await up_resp.aclose()

                        _, msg_str = _extract_error_from_json_bytes(bytes(err_buf))
                        retry_after_raw = up_resp.headers.get("retry-after")
                        retry_after_sec = (
                            int(retry_after_raw.strip())
                            if retry_after_raw and retry_after_raw.strip().isdigit()
                            else None
                        )
                        if status_code == 403 or "cf-mitigated" in up_resp.headers or is_capacity_overload_error(msg_str):
                            self._record_account_failure(cand, "jail", msg_str or f"http_{status_code}", retry_after_sec)
                            force_reason = f"jailed_{status_code}"
                        elif status_code == 429:
                            self._update_quota_from_response_headers(cand, up_resp.headers)
                            self._record_account_failure(cand, "quota", msg_str or "http_429", retry_after_sec)
                            force_reason = "quota_429"
                        elif status_code == 401:
                            self._record_account_failure(cand, "auth", msg_str or "http_401")
                            force_reason = "session_expired_401"
                        else:
                            force_reason = f"http_{status_code}"
                        last_error_msg = msg_str or f"HTTP {status_code}"
                        last_error_type = f"http_{status_code}"
                        continue

                    if status_code == 200:
                        self._update_quota_from_response_headers(cand, up_resp.headers)

                    # Buffer initial SSE events until first content or retryable SSE error
                    sse_buf = ""
                    initial_events = []
                    retry_kind = None
                    retry_msg = ""
                    stream_exhausted = False
                    it = up_resp.chunks.__aiter__()

                    while True:
                        try:
                            chunk = await it.__anext__()
                        except StopAsyncIteration:
                            stream_exhausted = True
                            if sse_buf.strip():
                                tail_evs, sse_buf = _pop_complete_sse_events(sse_buf + "\n\n")
                                initial_events.extend(tail_evs)
                            break
                        sse_buf += chunk.decode("utf-8", errors="replace")
                        new_evs, sse_buf = _pop_complete_sse_events(sse_buf)
                        initial_events.extend(new_evs)
                        has_content = False
                        for ev in initial_events:
                            rk, rm = _classify_sse_error_event(ev)
                            if rk is not None:
                                retry_kind, retry_msg = rk, rm
                                break
                            if str(ev.get("type") or "") in _CONTENT_SSE_TYPES:
                                has_content = True
                                break
                        if retry_kind is not None or has_content or len(sse_buf) > 16384:
                            break

                    if retry_kind is not None:
                        await up_resp.aclose()
                        self._record_account_failure(cand, retry_kind, retry_msg)
                        force_reason = f"sse_{retry_kind}"
                        last_error_msg = retry_msg
                        last_error_type = f"sse_{retry_kind}"
                        continue

                    # Stream all initial + subsequent SSE events over WebSocket
                    completed_resp_id = None
                    completed_output = None
                    completed_usage = None
                    done_items = []

                    async def _emit(ev_obj: dict[str, Any]) -> None:
                        nonlocal completed_resp_id, completed_output, completed_usage
                        et = str(ev_obj.get("type") or "")
                        if et == "response.output_item.done" and isinstance(ev_obj.get("item"), dict):
                            done_items.append(ev_obj["item"])
                        elif et == "response.completed" and isinstance(ev_obj.get("response"), dict):
                            r_obj = ev_obj["response"]
                            if r_obj.get("id"):
                                completed_resp_id = str(r_obj["id"])
                            if isinstance(r_obj.get("output"), list) and r_obj["output"]:
                                completed_output = list(r_obj["output"])
                            u = _extract_usage_from_response_obj(ev_obj)
                            if u:
                                completed_usage = u
                        await websocket.send_text(
                            json.dumps(ev_obj, separators=(",", ":"), ensure_ascii=False)
                        )

                    try:
                        for ev in initial_events:
                            await _emit(ev)
                        if not stream_exhausted:
                            async for chunk in it:
                                sse_buf += chunk.decode("utf-8", errors="replace")
                                new_evs, sse_buf = _pop_complete_sse_events(sse_buf)
                                for ev in new_evs:
                                    await _emit(ev)
                            if sse_buf.strip():
                                tail_evs, _ = _pop_complete_sse_events(sse_buf + "\n\n")
                                for ev in tail_evs:
                                    await _emit(ev)
                    finally:
                        await up_resp.aclose()

                    if completed_resp_id:
                        out_items = completed_output if completed_output is not None else done_items
                        _remember_ws_history(completed_resp_id, full_input + out_items)

                    self._inc("ws_fallback_turns", 1)
                    self._record_request_trace(
                        method="WS",
                        path=upstream_path,
                        alias=cand.alias,
                        status=status_code,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        kind="responses_ws",
                        usage=completed_usage,
                    )
                    delivered = True
                    break

                if not delivered:
                    err_status = 429 if last_error_type == "usage_limit_reached" else 503
                    self._record_request_trace(
                        method="WS",
                        path=upstream_path,
                        alias=None,
                        status=err_status,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        kind="responses_ws_err",
                    )
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "error",
                                "error": {
                                    "code": last_error_type,
                                    "type": last_error_type,
                                    "message": last_error_msg,
                                },
                            },
                            separators=(",", ":"),
                            ensure_ascii=False,
                        )
                    )
        except WebSocketDisconnect:
            return
        finally:
            await _close_native_ws()


def create_gateway_app(engine: CodexGatewayEngine) -> FastAPI:
    gw = FastAPI(title="CodexManager L7 Gateway", version="1.0.0")

    @gw.get("/health")
    async def gw_health() -> dict[str, Any]:
        return {"ok": True, **engine.status()}

    @gw.websocket("/backend-api/codex/responses")
    async def gw_ws_responses(websocket: WebSocket) -> None:
        await engine.handle_websocket(websocket, "/backend-api/codex/responses")

    @gw.websocket("/responses")
    async def gw_ws_responses_short(websocket: WebSocket) -> None:
        await engine.handle_websocket(websocket, "/backend-api/codex/responses")

    @gw.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    async def gw_proxy(request: Request, full_path: str) -> Response:
        return await engine.handle_request(request, full_path)

    return gw


class GatewayServerManager:
    """Lifecycle wrapper running FastAPI gateway on 127.0.0.1:<port> inside existing asyncio loop."""

    def __init__(self, engine: CodexGatewayEngine, host: str = "127.0.0.1") -> None:
        self.engine = engine
        self.host = host
        self._port: int = DEFAULT_GATEWAY_PORT
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[Any] | None = None
        self._started_at: str | None = None

    @property
    def is_running(self) -> bool:
        return self._server is not None and bool(self._server.started) and self._task is not None and not self._task.done()

    @property
    def port(self) -> int:
        return self._port

    async def start(self, port: int) -> None:
        port = int(port)
        if self.is_running and self._port == port:
            return
        if self.is_running:
            await self.stop()

        gw_app = create_gateway_app(self.engine)
        config = uvicorn.Config(
            gw_app,
            host=self.host,
            port=port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        # Do not override parent process signal handlers
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._port = port
        self._server = server
        self._task = asyncio.create_task(server.serve())

        deadline = time.monotonic() + 5.0
        while not server.started and not self._task.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        if self._task.done() or not server.started:
            exc = self._task.exception() if self._task.done() and not self._task.cancelled() else None
            self._server = None
            self._task = None
            if exc is not None:
                raise exc
            raise OSError(f"Failed to start L7 gateway on {self.host}:{port}")

        self._started_at = _utc_now_iso()

    async def stop(self) -> None:
        server = self._server
        task = self._task
        self._server = None
        self._task = None
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=3.0)
            except Exception:
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
        self._started_at = None

    async def rebind(self, new_port: int) -> int:
        await self.stop()
        await self.start(new_port)
        return self._port

    def status(self) -> dict[str, Any]:
        st = self.engine.status()
        st["running"] = self.is_running
        st["host"] = self.host
        st["bound_port"] = self._port if self.is_running else None
        st["started_at"] = self._started_at
        return st
