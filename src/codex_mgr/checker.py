from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Callable, Sequence

from curl_cffi import requests as curl_requests

from codex_mgr.config import DEFAULT_CODEX_CLI_BIN
from codex_mgr.oauth import (
    decode_jwt_exp,
    extract_account_id_from_jwt,
    save_codex_auth_files,
)

WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
CHATGPT_ORIGIN = "https://chatgpt.com"
DEFAULT_PROBE_MODEL = "gpt-6.3-astra"
DEFAULT_PROBE_USER_AGENT = "codex_cli_rs/0.177.4 (Mac OS 15.0; arm64)"
USAGE_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)
SESSION_WINDOW_SECONDS = 5 * 60 * 60
WEEKLY_WINDOW_SECONDS = 7 * 24 * 60 * 60
DEFAULT_PROBE_COUNT = 3
DEFAULT_DEEP_CLI_PROBE_COUNT = 2
DEFAULT_PROBE_DELAY_SEC = 1.5
DEFAULT_PROBE_REASONING = "medium"
VALID_REASONING_EFFORTS = ("none", "low", "medium", "high")
CLI_MIN_JWT_REMAINING_SEC = 300  # Do not launch CLI if token expires in <5m (avoid silent refresh)
# Calibrated on real gpt-6.3-astra measurements:
# Healthy account: queue_wait ~1.0-1.8s, HTTP total ~2.2-3.2s, CLI ~2.5-4.5s.
# Capacity-jailed account: queue_wait ~5.5-8.5s, HTTP total ~6.5-9.5s, CLI ~9.0-12s or server_is_overloaded.
THROTTLE_LATENCY_MS = 5000
THROTTLE_QUEUE_WAIT_MS = 4000
SEVERE_LATENCY_MS = 6500
SEVERE_QUEUE_WAIT_MS = 5500
CLI_THROTTLE_LATENCY_MS = 6500
PEAK_WINDOW_START_UTC_HOUR = 13  # 13:00 UTC = 16:00 MSK = 08:00 EST
PEAK_WINDOW_END_UTC_HOUR = 2  # 02:00 UTC = 05:00 MSK = 21:00 EST
ESCALATION_COOLDOWN_STEPS_HOURS: tuple[int, ...] = (12, 24, 48, 96)
GLOBAL_OVERLOAD_COOLDOWN_MINUTES = 30
MILD_THROTTLE_COOLDOWN_HOURS = 6
BASELINE_RELATIVE_SLOW_RATIO = 2.2
BASELINE_REF_SLOW_LATENCY_MS = 4000
BASELINE_REF_SLOW_QUEUE_MS = 3000


def is_openai_peak_window(now_utc: datetime | None = None) -> bool:
    """Return True during OpenAI US/EU peak load hours (13:00-02:00 UTC / 16:00-05:00 MSK).

    During off-peak hours (02:00-13:00 UTC), capacity-jailed accounts in the low-priority
    bucket can slip through with fast 1.3-1.6s responses and fail again as soon as peak starts.
    """
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.hour >= PEAK_WINDOW_START_UTC_HOUR or dt.hour < PEAK_WINDOW_END_UTC_HOUR


def next_peak_window_utc(now_utc: datetime | None = None) -> datetime:
    """Return the start of the current or next UTC peak window."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    if is_openai_peak_window(dt):
        return dt
    return dt.replace(hour=PEAK_WINDOW_START_UTC_HOUR, minute=0, second=0, microsecond=0)


def is_capacity_overload_error(raw_error: str | None) -> bool:
    low = (raw_error or "").lower()
    return any(
        marker in low
        for marker in (
            "server_is_overloaded",
            "currently overloaded",
            "model_overloaded",
            "at capacity",
            "capacity_exceeded",
            "service_unavailable_error",
        )
    )


def is_throttled_latencies(
    latencies: list[int] | None,
    threshold_ms: int = THROTTLE_LATENCY_MS,
    *,
    queue_waits: list[int] | None = None,
    queue_threshold_ms: int = THROTTLE_QUEUE_WAIT_MS,
) -> bool:
    """Detect sustained OpenAI capacity-jail throttling.

    Requires at least 2 slow measurements (either total latency >= threshold_ms
    or server-side SSE queue wait >= queue_threshold_ms) to avoid false positives
    from a single cold connection or transient network hiccup, without letting
    one marginally faster probe hide two jailed probes.
    """
    if queue_waits and len(queue_waits) >= 2:
        slow_q = sum(1 for q in queue_waits if q >= queue_threshold_ms)
        if slow_q >= 2:
            return True
    if not latencies or len(latencies) < 2:
        return False
    slow_total = sum(1 for lat in latencies if lat >= threshold_ms)
    return slow_total >= 2


def _build_realistic_probe_body(
    model: str,
    reasoning_norm: str,
    attempt: int,
    *,
    heavy: bool = True,
) -> dict[str, Any]:
    if not heavy:
        body: dict[str, Any] = {
            "model": model,
            "instructions": "You are a concise coding assistant. Reply with code only.",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": f"Write a 1-line python lambda that returns x + {attempt}.",
                        }
                    ],
                }
            ],
            "store": False,
            "stream": True,
        }
        if reasoning_norm != "none":
            body["reasoning"] = {"effort": reasoning_norm}
        return body

    # Realistic Codex-like request: ~4KB unique Python module + tool schemas.
    # Avoids prompt-cache hits and exercises the same capacity/priority bucket as Codex Desktop.
    nonce = (int(time.time()) % 997) + attempt * 13
    code_lines = [
        f"def transform_{i}(x: int, y: int) -> int:\n    return ((x + {nonce}) * {i + 1} + y) % 997"
        for i in range(60)
    ]
    target_idx = (attempt * 7) % 50 + 5
    code_blob = "\n".join(code_lines)
    tools = [
        {
            "type": "function",
            "name": "exec_command",
            "description": "Runs a shell command in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string"},
                    "workdir": {"type": "string"},
                },
                "required": ["cmd"],
            },
        },
        {
            "type": "function",
            "name": "apply_patch",
            "description": "Applies a unified patch to files in the repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "patch": {"type": "string"},
                },
                "required": ["patch"],
            },
        },
    ]
    body = {
        "model": model,
        "instructions": (
            "You are Codex, a coding agent. Analyze the code below and reply with only "
            "the computed integer result. Do not call any tools."
        ),
        "input": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            f"Compute transform_{target_idx}(2, 3) from this module and reply with the integer only:\n"
                            f"```python\n{code_blob}\n```"
                        ),
                    }
                ],
            }
        ],
        "tools": tools,
        "store": False,
        "stream": True,
    }
    if reasoning_norm != "none":
        body["reasoning"] = {"effort": reasoning_norm}
    return body

HttpCallFn = Callable[
    [str, str, dict[str, str], dict[str, Any] | None, str, float],
    tuple[int, dict[str, str], dict[str, Any]],
]

# Custom runner for unit tests: (cmd, env, timeout) -> (lines, timed_out)
CliRunnerFn = Callable[
    [list[str], dict[str, str], float],
    tuple[list[str], bool],
]


@dataclass(frozen=True)
class CheckResult:
    status: str  # healthy | session_expired | jailed_403 | quota_exhausted | error
    plan_type: str | None = None
    quota_5h_used_pct: float | None = None
    quota_weekly_used_pct: float | None = None
    quota_5h_reset_at: str | None = None
    quota_weekly_reset_at: str | None = None
    token_hours_left: float | None = None
    jail_probe_status: str = "skipped"
    probe_via: str = "http"
    probe_attempts: int = 0
    probe_latency_ms: int | None = None
    probe_latencies_ms: list[int] | None = None
    probe_queue_waits_ms: list[int] | None = None
    probe_model: str | None = None
    probe_mode: str = "standard"  # standard | deep | warmup
    cli_latencies_ms: list[int] | None = None
    cli_probe_status: str | None = None
    peak_window: bool | None = None
    retry_after_sec: int | None = None
    raw_error: str | None = None
    tokens_refreshed_by_cli: bool = False
    refreshed_token_expires_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _window_seconds(window: dict[str, Any] | None) -> int | None:
    if not isinstance(window, dict):
        return None
    raw = window.get("limit_window_seconds")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def extract_rate_limit_windows(
    rate_limit: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Normalize (primary_window, secondary_window) into semantic (5h_session, weekly) slots.

    OpenAI occasionally omits the 5-hour window and promotes the 7-day weekly window
    into `primary_window` (or swaps their order). Checking `limit_window_seconds`
    prevents weekly usage from overwriting the 5h slot.
    """
    if not isinstance(rate_limit, dict):
        return None, None
    raw_primary = rate_limit.get("primary_window")
    raw_secondary = rate_limit.get("secondary_window")
    primary = raw_primary if isinstance(raw_primary, dict) else None
    secondary = raw_secondary if isinstance(raw_secondary, dict) else None

    p_sec = _window_seconds(primary)
    s_sec = _window_seconds(secondary)

    if primary is not None and secondary is None and p_sec == WEEKLY_WINDOW_SECONDS:
        return None, primary
    if primary is None and secondary is not None and s_sec == SESSION_WINDOW_SECONDS:
        return secondary, None
    if (
        primary is not None
        and secondary is not None
        and p_sec == WEEKLY_WINDOW_SECONDS
        and s_sec == SESSION_WINDOW_SECONDS
    ):
        return secondary, primary
    return primary, secondary


def quota_updates_from_result(
    res: CheckResult,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Build normalized DB account quota update fields from a CheckResult."""
    updates: dict[str, Any] = {}
    q5h_reset = getattr(res, "quota_5h_reset_at", None)
    qweekly_reset = getattr(res, "quota_weekly_reset_at", None)
    if res.plan_type is not None:
        updates["plan_type"] = res.plan_type
    if res.quota_5h_used_pct is not None:
        updates["quota_5h_used_pct"] = res.quota_5h_used_pct
        updates["quota_5h_reset_at"] = q5h_reset
    elif q5h_reset is not None:
        updates["quota_5h_reset_at"] = q5h_reset
    if res.quota_weekly_used_pct is not None:
        updates["quota_weekly_used_pct"] = res.quota_weekly_used_pct
        updates["quota_weekly_reset_at"] = qweekly_reset
    elif qweekly_reset is not None:
        updates["quota_weekly_reset_at"] = qweekly_reset
    if (
        res.plan_type is not None
        or res.quota_5h_used_pct is not None
        or res.quota_weekly_used_pct is not None
    ):
        updates["quota_checked_at"] = now_iso or datetime.now(timezone.utc).isoformat()
    return updates


def parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload = stripped[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _is_terminal_sse_event(ev: dict[str, Any]) -> bool:
    ev_type = str(ev.get("type") or "")
    return ev_type in (
        "response.output_text.done",
        "response.completed",
        "response.failed",
        "error",
    )


def _default_http_call(
    method: str,
    url: str,
    headers: dict[str, str],
    json_body: dict[str, Any] | None,
    proxy_url: str,
    timeout: float,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for checker requests (fail-closed)")
    proxies = {"http": proxy_url, "https": proxy_url}
    accept_header = next(
        (str(v).lower() for k, v in headers.items() if k.lower() == "accept"),
        "",
    )
    want_sse = "text/event-stream" in accept_header

    with curl_requests.Session(impersonate="chrome") as session:
        session.trust_env = False
        if want_sse:
            t_start = time.monotonic()
            resp = session.request(
                method=method.upper(),
                url=url,
                headers=headers,
                json=json_body,
                proxies=proxies,
                timeout=timeout,
                stream=True,
            )
            ttfb_ms = int((time.monotonic() - t_start) * 1000)
            status_code = int(resp.status_code)
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            ctype = resp_headers.get("content-type", "").lower()

            if status_code != 200 and "text/event-stream" not in ctype:
                raw_text = resp.text
                try:
                    body = json.loads(raw_text)
                    if not isinstance(body, dict):
                        body = {"raw_text": raw_text[:4096]}
                except Exception:
                    body = {"raw_text": raw_text[:4096]}
                return status_code, resp_headers, body

            collected: list[str] = []
            sse_timed_out = False
            created_ms: int | None = None
            first_delta_ms: int | None = None
            deadline = t_start + timeout
            try:
                for raw_line in resp.iter_lines():
                    if isinstance(raw_line, bytes):
                        line = raw_line.decode("utf-8", errors="replace")
                    else:
                        line = str(raw_line)
                    collected.append(line)
                    stripped = line.strip()
                    if stripped.startswith("data:"):
                        payload = stripped[5:].strip()
                        if payload and payload != "[DONE]":
                            try:
                                ev = json.loads(payload)
                                if isinstance(ev, dict):
                                    ev_type = str(ev.get("type") or "")
                                    elapsed_ms = int((time.monotonic() - t_start) * 1000)
                                    if created_ms is None and ev_type in ("response.created", "response.in_progress"):
                                        created_ms = elapsed_ms
                                    if first_delta_ms is None and (
                                        "delta" in ev_type or ev_type == "response.output_text.done"
                                    ):
                                        first_delta_ms = elapsed_ms
                                    if _is_terminal_sse_event(ev):
                                        break
                            except Exception:
                                pass
                    if time.monotonic() >= deadline:
                        sse_timed_out = True
                        break
            except Exception as exc:
                if collected:
                    sse_timed_out = True
                else:
                    raise exc
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

            total_ms = int((time.monotonic() - t_start) * 1000)
            queue_wait_ms: int | None = None
            if created_ms is not None and first_delta_ms is not None:
                queue_wait_ms = max(0, first_delta_ms - created_ms)
            elif created_ms is not None:
                queue_wait_ms = max(0, total_ms - created_ms)
            timings = {
                "ttfb_ms": ttfb_ms,
                "created_ms": created_ms,
                "first_delta_ms": first_delta_ms,
                "queue_wait_ms": queue_wait_ms,
                "total_ms": total_ms,
            }

            joined = "\n".join(collected)
            if not joined.strip() and not sse_timed_out:
                return status_code, resp_headers, {"raw_text": "", "is_sse": True, "_timings": timings}
            # Fallback to JSON if server returned plain JSON despite text/event-stream Accept
            if "text/event-stream" not in ctype and not any(
                ln.strip().startswith("data:") for ln in collected
            ):
                try:
                    parsed = json.loads(joined)
                    if isinstance(parsed, dict):
                        return status_code, resp_headers, parsed
                except Exception:
                    pass
            return (
                status_code,
                resp_headers,
                {
                    "raw_text": joined[:32768],
                    "is_sse": True,
                    "sse_timed_out": sse_timed_out,
                    "_timings": timings,
                },
            )

        resp = session.request(
            method=method.upper(),
            url=url,
            headers=headers,
            json=json_body,
            proxies=proxies,
            timeout=timeout,
        )
        resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
        try:
            body = resp.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            body = {"raw_text": resp.text[:4096]}
        return int(resp.status_code), resp_headers, body


def _parse_retry_after_value(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return None


def _parse_retry_after(headers: dict[str, Any] | None) -> int | None:
    if not isinstance(headers, dict):
        return None
    for k, v in headers.items():
        lk = str(k).lower()
        if lk == "retry-after":
            parsed = _parse_retry_after_value(v)
            if parsed is not None:
                return parsed
    for k, v in headers.items():
        lk = str(k).lower()
        if lk == "retry-after-ms":
            ms = _parse_retry_after_value(v)
            if ms is not None:
                return max(1, ms // 1000)
    return None


def _extract_error_text(body: dict[str, Any]) -> tuple[str, str]:
    err = body.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("type") or "")
        msg = str(err.get("message") or "")
        return code, msg
    if isinstance(err, str):
        return err, err
    detail = body.get("detail")
    if isinstance(detail, str):
        return "", detail
    return "", str(body.get("raw_text") or "")


def _as_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_window_reset_at(window: dict[str, Any] | None) -> str | None:
    """Extract UTC ISO reset timestamp from OpenAI wham/usage rate_limit window."""
    if not isinstance(window, dict):
        return None
    raw_reset_at = window.get("reset_at")
    if raw_reset_at is not None:
        if isinstance(raw_reset_at, (int, float)) and raw_reset_at > 0:
            try:
                return datetime.fromtimestamp(float(raw_reset_at), tz=timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                pass
        elif isinstance(raw_reset_at, str) and raw_reset_at.strip():
            s = raw_reset_at.strip()
            try:
                num = float(s)
                if num > 0:
                    return datetime.fromtimestamp(num, tz=timezone.utc).isoformat()
            except ValueError:
                pass
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc).isoformat()
            except ValueError:
                pass
    raw_after = _as_float(window.get("reset_after_seconds"))
    if raw_after is not None and raw_after > 0:
        return (datetime.now(timezone.utc) + timedelta(seconds=raw_after)).isoformat()
    return None


def _classify_error_fields(
    code: str,
    msg: str,
    http_status: int | None,
    retry_after: int | None,
) -> tuple[str, str, int | None, str]:
    combined = f"{code} {msg}".lower()
    raw = msg or code or (f"http_{http_status}" if http_status is not None else "unknown_error")
    if (
        http_status == 401
        or "invalid_api_key" in combined
        or "token_expired" in combined
        or "unauthorized" in combined
    ):
        return "session_expired", "session_expired", retry_after, raw
    if (
        http_status == 429
        or "usage_limit_reached" in combined
        or "usage limit" in combined
        or "rate_limit_exceeded" in combined
    ):
        return "quota_exhausted", "quota_exhausted", retry_after, raw
    if (
        http_status == 403
        or "server_is_overloaded" in combined
        or "at capacity" in combined
        or "service_unavailable_error" in combined
    ):
        return "jailed_403", "jailed", retry_after, raw
    jail_label = f"http_{http_status}" if http_status is not None else "error"
    return "error", jail_label, retry_after, raw


def _classify_http_probe_response(
    p_status: int,
    p_headers: dict[str, str],
    p_body: dict[str, Any],
) -> tuple[str, str, int | None, str | None]:
    lower_headers = {str(k).lower(): v for k, v in p_headers.items()}
    http_retry_after = _parse_retry_after(lower_headers)

    if "cf-mitigated" in lower_headers:
        p_code, p_msg = _extract_error_text(p_body)
        return "jailed_403", "jailed", http_retry_after, p_msg or p_code or "cf_mitigated"

    if p_status == 401:
        p_code, p_msg = _extract_error_text(p_body)
        return "session_expired", "session_expired", http_retry_after, p_msg or p_code or "http_401"

    if p_status == 403:
        p_code, p_msg = _extract_error_text(p_body)
        return "jailed_403", "jailed", http_retry_after, p_msg or p_code or "http_403"

    if p_status == 429:
        p_code, p_msg = _extract_error_text(p_body)
        return "quota_exhausted", "quota_exhausted", http_retry_after, p_msg or p_code or "http_429"

    if p_status == 200:
        raw_text = str(p_body.get("raw_text") or "")
        events = parse_sse_events(raw_text) if raw_text else []
        if events:
            saw_created = False
            saw_output = False
            for ev in events:
                ev_type = str(ev.get("type") or "")
                if ev_type == "error":
                    err = ev.get("error") if isinstance(ev.get("error"), dict) else ev
                    code = str(err.get("code") or err.get("type") or "")
                    msg = str(err.get("message") or "")
                    ev_retry = _parse_retry_after(err.get("headers")) or http_retry_after
                    return _classify_error_fields(code, msg, None, ev_retry)
                if ev_type == "response.failed":
                    resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else {}
                    err = resp_obj.get("error") if isinstance(resp_obj.get("error"), dict) else {}
                    code = str(err.get("code") or err.get("type") or "response_failed")
                    msg = str(err.get("message") or "")
                    ev_retry = _parse_retry_after(err.get("headers")) or http_retry_after
                    return _classify_error_fields(code, msg, None, ev_retry)
                if ev_type in ("response.output_text.done", "response.output_text.delta", "response.completed"):
                    saw_output = True
                if ev_type in ("response.created", "response.in_progress"):
                    saw_created = True

            if saw_output:
                return "healthy", "ok", None, None
            if p_body.get("sse_timed_out") and saw_created:
                return "jailed_403", "jailed_timeout", http_retry_after, "sse_stalled_after_response_created"
            return "error", "sse_incomplete", http_retry_after, "sse_no_output_event"

        # Non-SSE response with HTTP 200
        if p_body.get("is_sse"):
            if p_body.get("sse_timed_out"):
                return "error", "sse_timeout", http_retry_after, "sse_timeout_before_events"
            return "error", "sse_empty", http_retry_after, "sse_empty_response"
        if p_body.get("error"):
            code, msg = _extract_error_text(p_body)
            return _classify_error_fields(code, msg, 200, http_retry_after)
        return "healthy", "ok", None, None

    p_code, p_msg = _extract_error_text(p_body)
    return _classify_error_fields(p_code, p_msg, p_status, http_retry_after)


CODEX_HOME_PRESERVE_FILES: frozenset[str] = frozenset({"auth.json", "installation_id", "config.toml"})


def _cleanup_codex_home_ephemeral_cache(codex_home: Path) -> None:
    """Remove bulky codex-cli runtime artifacts (plugins ~33MB, cache, sqlite logs) while keeping identity/auth files."""
    if not codex_home.is_dir():
        return
    for entry in list(codex_home.iterdir()):
        if entry.name in CODEX_HOME_PRESERVE_FILES:
            continue
        try:
            if entry.is_symlink() or entry.is_file():
                entry.unlink(missing_ok=True)
            elif entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
        except Exception:
            continue


def _read_auth_tokens(auth_path: Path) -> dict[str, Any] | None:
    if not auth_path.exists():
        return None
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    toks = data.get("tokens")
    return dict(toks) if isinstance(toks, dict) else None


def _token_fingerprint(tokens: dict[str, Any] | None) -> tuple[str | None, str | None, str | None]:
    if not isinstance(tokens, dict):
        return (None, None, None)
    return (
        tokens.get("access_token"),
        tokens.get("refresh_token"),
        tokens.get("id_token"),
    )


def _default_cli_runner(
    cmd: list[str],
    env: dict[str, str],
    timeout: float,
) -> tuple[list[str], bool]:
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    lines: list[str] = []
    timed_out = False
    deadline = time.monotonic() + timeout
    assert proc.stdout is not None
    fd = proc.stdout.fileno()

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            ready, _, _ = select.select([fd], [], [], min(0.5, remaining))
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue
            stripped = line.strip()
            if stripped:
                lines.append(stripped)
            # Stop immediately on first decisive JSONL event (0 retries / Circuit Breaker)
            if stripped.startswith("{"):
                try:
                    ev = json.loads(stripped)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = str(ev.get("type") or "")
                if ev_type in ("error", "turn.failed", "turn.completed"):
                    break
                if ev_type == "item.completed":
                    item = ev.get("item")
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        break
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
    return lines, timed_out


def probe_jail_via_cli(
    tokens: dict[str, Any],
    proxy_url: str,
    account_dir: Path,
    model: str = DEFAULT_PROBE_MODEL,
    reasoning: str = DEFAULT_PROBE_REASONING,
    codex_cli_bin: str = DEFAULT_CODEX_CLI_BIN,
    timeout: float = 20.0,
    cli_runner: CliRunnerFn | None = None,
    prompt_text: str = "Reply with just: pong",
    proxy_timezone: str | None = None,
) -> tuple[str, str, int | None, str | None, bool, str | None]:
    """Run a single 0-retry `codex exec` probe using the account's permanent CODEX_HOME.

    Safeguards:
    - Uses permanent `account_dir/codex_home/` to preserve `installation_id` (1:1:1 isolation).
    - Uses a temporary empty working directory (`-C <tmp>`) so host paths are not sent.
    - Blocks execution if `access_token` is expired or expires in <5m (prevents silent refresh).
    - Syncs `codex_home/auth.json` back to `codex_auth.json` if CLI ever rotates tokens.
    - Clears `NO_PROXY`/`no_proxy` and forces `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` (fail-closed).
    """
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for probe_jail_via_cli (fail-closed)")

    access_token = str(tokens.get("access_token") or "").strip()
    if not access_token:
        return "session_expired", "session_expired", None, "missing_access_token", False, None

    exp_dt = decode_jwt_exp(access_token)
    if exp_dt is not None:
        remaining_sec = (exp_dt - datetime.now(timezone.utc)).total_seconds()
        if remaining_sec <= CLI_MIN_JWT_REMAINING_SEC:
            return (
                "session_expired",
                "session_expired",
                None,
                "jwt_expired_or_expiring_soon_cli_blocked",
                False,
                None,
            )

    if cli_runner is None and not Path(codex_cli_bin).exists():
        return "error", "cli_missing", None, f"codex_cli_not_found:{codex_cli_bin}", False, None

    account_dir = Path(account_dir)
    codex_home = account_dir / "codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)
    codex_home_auth = codex_home / "auth.json"

    # Keep codex_home/auth.json aligned with the account's current tokens without touching installation_id
    existing_home_tokens = _read_auth_tokens(codex_home_auth)
    if _token_fingerprint(existing_home_tokens) != _token_fingerprint(tokens):
        save_codex_auth_files(account_dir, tokens)
    before_fp = _token_fingerprint(_read_auth_tokens(codex_home_auth) or tokens)

    env = os.environ.copy()
    for key in ("NO_PROXY", "no_proxy"):
        env.pop(key, None)
    env["CODEX_HOME"] = str(codex_home)
    env["HTTP_PROXY"] = proxy_url
    env["HTTPS_PROXY"] = proxy_url
    env["ALL_PROXY"] = proxy_url
    env["LANG"] = "en_US.UTF-8"
    env["LC_ALL"] = "en_US.UTF-8"
    if proxy_timezone and proxy_timezone.strip():
        env["TZ"] = proxy_timezone.strip()

    runner = cli_runner or _default_cli_runner
    tokens_refreshed = False
    refreshed_exp_iso: str | None = None

    with tempfile.TemporaryDirectory(prefix="codex_probe_cwd_") as tmp_cwd:
        cmd = [
            codex_cli_bin,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--json",
            "-C",
            tmp_cwd,
            "-m",
            model,
        ]
        if reasoning and reasoning != "none":
            cmd.extend(["-c", f'model_reasoning_effort="{reasoning}"'])
        cmd.append(prompt_text)
        try:
            lines, timed_out = runner(cmd, env, timeout)
        except Exception as exc:
            return "error", "cli_exec_error", None, f"cli_exec_error:{type(exc).__name__}", False, None
        finally:
            # Critical safeguard: if codex-cli rotated refresh_token/access_token, sync back immediately
            after_tokens = _read_auth_tokens(codex_home_auth)
            if after_tokens and _token_fingerprint(after_tokens) != before_fp:
                save_codex_auth_files(account_dir, after_tokens)
                tokens_refreshed = True
                new_exp = decode_jwt_exp(after_tokens.get("access_token"))
                if new_exp is not None:
                    refreshed_exp_iso = new_exp.isoformat()
            elif codex_home_auth.exists():
                os.chmod(codex_home_auth, 0o600)
            _cleanup_codex_home_ephemeral_cache(codex_home)

    saw_turn_started = False
    for line in lines:
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "")
        if ev_type == "turn.started":
            saw_turn_started = True
        elif ev_type == "error":
            msg = str(ev.get("message") or "")
            status, jail_st, retry_after, raw = _classify_error_fields("", msg, None, None)
            return status, jail_st, retry_after, raw, tokens_refreshed, refreshed_exp_iso
        elif ev_type == "turn.failed":
            err = ev.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or err.get("type") or "")
                msg = str(err.get("message") or json.dumps(err, ensure_ascii=False))
            else:
                code, msg = "", str(err or "turn_failed")
            status, jail_st, retry_after, raw = _classify_error_fields(code, msg, None, None)
            return status, jail_st, retry_after, raw, tokens_refreshed, refreshed_exp_iso
        elif ev_type == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                return "healthy", "ok", None, None, tokens_refreshed, refreshed_exp_iso
        elif ev_type == "turn.completed":
            return "healthy", "ok", None, None, tokens_refreshed, refreshed_exp_iso

    joined_lower = "\n".join(lines).lower()
    if "connection failed" in joined_lower or "failed to connect" in joined_lower:
        return "error", "cli_connection_error", None, "cli_proxy_or_connection_failed", tokens_refreshed, refreshed_exp_iso
    if "at capacity" in joined_lower or "server_is_overloaded" in joined_lower:
        return "jailed_403", "jailed", None, "cli_at_capacity", tokens_refreshed, refreshed_exp_iso
    if timed_out and saw_turn_started:
        return "jailed_403", "jailed_timeout", None, "cli_stalled_after_turn_started", tokens_refreshed, refreshed_exp_iso
    if timed_out:
        return "error", "cli_timeout", None, "cli_timeout", tokens_refreshed, refreshed_exp_iso
    tail = lines[-1][:240] if lines else "cli_no_output"
    return "error", "cli_unknown", None, tail, tokens_refreshed, refreshed_exp_iso


def check_account_http(
    tokens: dict[str, Any],
    proxy_url: str,
    probe_jail: bool = False,
    http_call: HttpCallFn | None = None,
    timeout: float = 15.0,
    probe_via: str = "http",
    model: str = DEFAULT_PROBE_MODEL,
    reasoning: str = DEFAULT_PROBE_REASONING,
    probe_count: int = DEFAULT_PROBE_COUNT,
    probe_delay_sec: float | None = None,
    account_dir: Path | None = None,
    codex_cli_bin: str = DEFAULT_CODEX_CLI_BIN,
    cli_runner: CliRunnerFn | None = None,
    probe_timeout: float = 25.0,
    proxy_timezone: str | None = None,
    heavy_probe: bool = True,
    cli_probe_count: int = DEFAULT_DEEP_CLI_PROBE_COUNT,
) -> CheckResult:
    if not proxy_url or not proxy_url.strip():
        raise ValueError("Proxy URL is required for check_account_http (fail-closed)")
    if probe_via not in ("http", "cli", "deep"):
        raise ValueError(f"Unsupported probe_via={probe_via!r}; expected 'http', 'cli', or 'deep'")
    reasoning_norm = (reasoning or DEFAULT_PROBE_REASONING).strip().lower()
    if reasoning_norm not in VALID_REASONING_EFFORTS:
        raise ValueError(f"Unsupported reasoning={reasoning!r}; expected one of {VALID_REASONING_EFFORTS}")
    if probe_count < 1 or probe_count > 5:
        raise ValueError(f"probe_count must be between 1 and 5, got {probe_count}")
    if cli_probe_count < 1 or cli_probe_count > 5:
        raise ValueError(f"cli_probe_count must be between 1 and 5, got {cli_probe_count}")

    access_token = str(tokens.get("access_token") or "").strip()
    if not access_token:
        return CheckResult(status="session_expired", probe_via=probe_via, raw_error="missing_access_token")

    exp_dt = decode_jwt_exp(access_token)
    token_hours_left: float | None = None
    if exp_dt is not None:
        delta_sec = (exp_dt - datetime.now(timezone.utc)).total_seconds()
        token_hours_left = round(max(0.0, delta_sec) / 3600.0, 2)
        if delta_sec <= 0:
            return CheckResult(
                status="session_expired",
                token_hours_left=0.0,
                probe_via=probe_via,
                raw_error="jwt_expired",
            )

    account_id = (
        tokens.get("account_id")
        or extract_account_id_from_jwt(tokens.get("id_token"))
        or extract_account_id_from_jwt(access_token)
    )

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": DEFAULT_PROBE_USER_AGENT,
        "originator": "codex_cli_rs",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = str(account_id)

    # Use browser-like headers for GET wham/usage (matching curl_cffi chrome136 TLS)
    # to avoid Cloudflare bot challenges that trigger on codex_cli_rs UA.
    usage_headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": USAGE_BROWSER_USER_AGENT,
        "Origin": CHATGPT_ORIGIN,
        "Referer": CHATGPT_ORIGIN,
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
    }
    if account_id:
        usage_headers["ChatGPT-Account-Id"] = str(account_id)

    caller = http_call or _default_http_call

    try:
        u_status, u_headers, u_body = caller("GET", WHAM_USAGE_URL, usage_headers, None, proxy_url, timeout)
    except Exception as exc:
        return CheckResult(
            status="error",
            token_hours_left=token_hours_left,
            probe_via=probe_via,
            raw_error=f"usage_request_error:{type(exc).__name__}",
        )

    u_code, u_msg = _extract_error_text(u_body)
    if u_status == 401:
        return CheckResult(
            status="session_expired",
            token_hours_left=token_hours_left,
            probe_via=probe_via,
            raw_error=u_msg or u_code or "http_401",
        )
    if u_status == 403 or "cf-mitigated" in {k.lower() for k in u_headers}:
        return CheckResult(
            status="jailed_403",
            token_hours_left=token_hours_left,
            probe_via=probe_via,
            retry_after_sec=_parse_retry_after(u_headers),
            raw_error=u_msg or u_code or "http_403",
        )
    if u_status == 429:
        return CheckResult(
            status="quota_exhausted",
            token_hours_left=token_hours_left,
            probe_via=probe_via,
            retry_after_sec=_parse_retry_after(u_headers),
            raw_error=u_msg or u_code or "http_429",
        )
    if u_status != 200:
        return CheckResult(
            status="error",
            token_hours_left=token_hours_left,
            probe_via=probe_via,
            raw_error=f"usage_http_{u_status}:{u_msg or u_code}",
        )

    plan_type = u_body.get("plan_type")
    rate_limit = u_body.get("rate_limit")
    rate_limit_dict = rate_limit if isinstance(rate_limit, dict) else {}
    raw_primary, raw_secondary = extract_rate_limit_windows(rate_limit_dict)
    primary = raw_primary if isinstance(raw_primary, dict) else {}
    secondary = raw_secondary if isinstance(raw_secondary, dict) else {}
    q5h = _as_float(primary.get("used_percent"))
    qweekly = _as_float(secondary.get("used_percent"))
    q5h_reset = _parse_window_reset_at(primary)
    qweekly_reset = _parse_window_reset_at(secondary)

    # When OpenAI resets the 5h window and hasn't started a new one yet, primary_window can be null.
    # Explicitly report 0.0% + no reset timer so stale 100% values in DB get cleared.
    now_utc = datetime.now(timezone.utc)
    if (
        isinstance(rate_limit, dict)
        and raw_primary is None
        and rate_limit_dict.get("limit_reached") is not True
        and rate_limit_dict.get("allowed") is not False
    ):
        q5h = 0.0
        q5h_reset = None

    if q5h == 0.0 and q5h_reset is not None:
        try:
            if datetime.fromisoformat(q5h_reset.replace("Z", "+00:00")) <= now_utc:
                q5h_reset = None
        except ValueError:
            pass
    if qweekly == 0.0 and qweekly_reset is not None:
        try:
            if datetime.fromisoformat(qweekly_reset.replace("Z", "+00:00")) <= now_utc:
                qweekly_reset = None
        except ValueError:
            pass

    plan_str = str(plan_type) if plan_type is not None else None
    rate_limit = rate_limit_dict

    if not probe_jail:
        return CheckResult(
            status="healthy",
            plan_type=plan_str,
            quota_5h_used_pct=q5h,
            quota_weekly_used_pct=qweekly,
            quota_5h_reset_at=q5h_reset,
            quota_weekly_reset_at=qweekly_reset,
            token_hours_left=token_hours_left,
            jail_probe_status="skipped",
            probe_via=probe_via,
        )

    peak_now = is_openai_peak_window()

    # If usage endpoint already reports quota exhausted, do not waste a model probe
    if rate_limit.get("limit_reached") is True or rate_limit.get("allowed") is False:
        return CheckResult(
            status="quota_exhausted",
            plan_type=plan_str,
            quota_5h_used_pct=q5h,
            quota_weekly_used_pct=qweekly,
            quota_5h_reset_at=q5h_reset,
            quota_weekly_reset_at=qweekly_reset,
            token_hours_left=token_hours_left,
            jail_probe_status="skipped_quota_exhausted",
            probe_via=probe_via,
            probe_model=model,
            peak_window=peak_now,
            raw_error="usage_limit_reached",
        )

    # Default delay: 1.5s in real runs; 0.0s when mocked unless explicitly specified
    effective_delay = (
        0.0
        if (probe_delay_sec is None and (http_call is not None or cli_runner is not None))
        else (DEFAULT_PROBE_DELAY_SEC if probe_delay_sec is None else max(0.0, float(probe_delay_sec)))
    )

    if probe_via == "cli":
        if account_dir is None:
            raise ValueError("account_dir is required when probe_via='cli' (to preserve permanent CODEX_HOME)")
        latencies: list[int] = []
        any_refreshed = False
        latest_exp_iso: str | None = None
        current_tokens = dict(tokens)
        status, jail_st, retry_after, raw_err = "error", "cli_unknown", None, None

        for attempt in range(1, probe_count + 1):
            if attempt > 1 and effective_delay > 0:
                time.sleep(effective_delay)
            t0 = time.monotonic()
            status, jail_st, retry_after, raw_err, refreshed_cli, new_exp_iso = probe_jail_via_cli(
                tokens=current_tokens,
                proxy_url=proxy_url,
                account_dir=account_dir,
                model=model,
                reasoning=reasoning_norm,
                codex_cli_bin=codex_cli_bin,
                timeout=probe_timeout,
                cli_runner=cli_runner,
                prompt_text=f"Reply with just: pong {attempt}",
                proxy_timezone=proxy_timezone,
            )
            latencies.append(int((time.monotonic() - t0) * 1000))
            if refreshed_cli:
                any_refreshed = True
                if new_exp_iso:
                    latest_exp_iso = new_exp_iso
                reloaded = _read_auth_tokens(Path(account_dir) / "codex_home" / "auth.json")
                if reloaded:
                    current_tokens = reloaded
            # Fail-fast Circuit Breaker: stop immediately on first non-healthy result (0 retries)
            if status != "healthy":
                break
            if is_throttled_latencies(latencies, threshold_ms=CLI_THROTTLE_LATENCY_MS):
                jail_st = "throttled_suspect"
                break

        if status == "healthy" and is_throttled_latencies(latencies, threshold_ms=CLI_THROTTLE_LATENCY_MS):
            jail_st = "throttled_suspect"

        return CheckResult(
            status=status,
            plan_type=plan_str,
            quota_5h_used_pct=q5h,
            quota_weekly_used_pct=qweekly,
            quota_5h_reset_at=q5h_reset,
            quota_weekly_reset_at=qweekly_reset,
            token_hours_left=token_hours_left,
            jail_probe_status=jail_st,
            probe_via="cli",
            probe_attempts=len(latencies),
            probe_latency_ms=latencies[-1] if latencies else None,
            probe_latencies_ms=latencies,
            probe_model=model,
            probe_mode="standard",
            cli_latencies_ms=latencies,
            cli_probe_status=jail_st,
            peak_window=peak_now,
            retry_after_sec=retry_after,
            raw_error=raw_err,
            tokens_refreshed_by_cli=any_refreshed,
            refreshed_token_expires_at=latest_exp_iso,
        )

    probe_headers = dict(headers)
    probe_headers["Content-Type"] = "application/json"
    probe_headers["Accept"] = "text/event-stream"
    probe_headers["OpenAI-Beta"] = "responses=experimental"

    latencies_http: list[int] = []
    queue_waits_http: list[int] = []
    status, jail_st, retry_after, raw_err = "error", "error", None, None
    probe_mode = "deep" if probe_via == "deep" else ("standard" if heavy_probe else "warmup")

    for attempt in range(1, probe_count + 1):
        if attempt > 1 and effective_delay > 0:
            time.sleep(effective_delay)
        probe_body = _build_realistic_probe_body(
            model,
            reasoning_norm,
            attempt,
            heavy=heavy_probe,
        )

        t0 = time.monotonic()
        try:
            p_status, p_headers, p_body = caller(
                "POST",
                CODEX_RESPONSES_URL,
                probe_headers,
                probe_body,
                proxy_url,
                probe_timeout,
            )
        except Exception as exc:
            latencies_http.append(int((time.monotonic() - t0) * 1000))
            return CheckResult(
                status="error",
                plan_type=plan_str,
                quota_5h_used_pct=q5h,
                quota_weekly_used_pct=qweekly,
                quota_5h_reset_at=q5h_reset,
                quota_weekly_reset_at=qweekly_reset,
                token_hours_left=token_hours_left,
                jail_probe_status="error",
                probe_via=probe_via,
                probe_attempts=len(latencies_http),
                probe_latency_ms=latencies_http[-1],
                probe_latencies_ms=latencies_http,
                probe_queue_waits_ms=queue_waits_http or None,
                probe_model=model,
                probe_mode=probe_mode,
                peak_window=peak_now,
                raw_error=f"probe_request_error:{type(exc).__name__}",
            )

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        latencies_http.append(elapsed_ms)
        timings = p_body.get("_timings") if isinstance(p_body, dict) else None
        if isinstance(timings, dict) and isinstance(timings.get("queue_wait_ms"), (int, float)):
            queue_waits_http.append(int(timings["queue_wait_ms"]))

        status, jail_st, retry_after, raw_err = _classify_http_probe_response(p_status, p_headers, p_body)
        # Fail-fast Circuit Breaker: stop immediately on first non-healthy result (0 retries)
        if status != "healthy":
            break
        # Early Circuit Breaker on confirmed throttle (avoid leaving extra requests on a jailed account)
        if is_throttled_latencies(latencies_http, queue_waits=queue_waits_http or None):
            jail_st = "throttled_suspect"
            break

    if status == "healthy" and is_throttled_latencies(latencies_http, queue_waits=queue_waits_http or None):
        jail_st = "throttled_suspect"

    # Phase 2 for `probe_via == "deep"`: verify real codex-cli WebSocket transport & permanent CODEX_HOME
    cli_latencies: list[int] | None = None
    cli_status_label: str | None = None
    any_refreshed = False
    latest_exp_iso: str | None = None

    if probe_via == "deep" and status == "healthy" and jail_st != "throttled_suspect":
        can_run_cli = account_dir is not None and (cli_runner is not None or Path(codex_cli_bin).exists())
        if not can_run_cli:
            cli_status_label = "skipped_cli_missing"
        else:
            assert account_dir is not None
            cli_latencies = []
            current_tokens = dict(tokens)
            for c_attempt in range(1, cli_probe_count + 1):
                if effective_delay > 0:
                    time.sleep(effective_delay)
                t0 = time.monotonic()
                c_status, c_jail, c_retry, c_err, c_refreshed, c_exp = probe_jail_via_cli(
                    tokens=current_tokens,
                    proxy_url=proxy_url,
                    account_dir=account_dir,
                    model=model,
                    reasoning=reasoning_norm,
                    codex_cli_bin=codex_cli_bin,
                    timeout=max(probe_timeout, 30.0),
                    cli_runner=cli_runner,
                    prompt_text=f"Reply with just the integer: {c_attempt * 17 + 3}",
                    proxy_timezone=proxy_timezone,
                )
                cli_latencies.append(int((time.monotonic() - t0) * 1000))
                if c_refreshed:
                    any_refreshed = True
                    if c_exp:
                        latest_exp_iso = c_exp
                    reloaded = _read_auth_tokens(Path(account_dir) / "codex_home" / "auth.json")
                    if reloaded:
                        current_tokens = reloaded
                cli_status_label = c_jail
                if c_status != "healthy":
                    status, jail_st, retry_after, raw_err = c_status, c_jail, c_retry, c_err
                    break
                if is_throttled_latencies(cli_latencies, threshold_ms=CLI_THROTTLE_LATENCY_MS):
                    jail_st = "throttled_suspect"
                    cli_status_label = "throttled_suspect"
                    break

    return CheckResult(
        status=status,
        plan_type=plan_str,
        quota_5h_used_pct=q5h,
        quota_weekly_used_pct=qweekly,
        quota_5h_reset_at=q5h_reset,
        quota_weekly_reset_at=qweekly_reset,
        token_hours_left=token_hours_left,
        jail_probe_status=jail_st,
        probe_via=probe_via,
        probe_attempts=len(latencies_http) + (len(cli_latencies) if cli_latencies else 0),
        probe_latency_ms=latencies_http[-1] if latencies_http else None,
        probe_latencies_ms=latencies_http,
        probe_queue_waits_ms=queue_waits_http or None,
        probe_model=model,
        probe_mode=probe_mode,
        cli_latencies_ms=cli_latencies,
        cli_probe_status=cli_status_label,
        peak_window=peak_now,
        retry_after_sec=retry_after,
        raw_error=raw_err,
        tokens_refreshed_by_cli=any_refreshed,
        refreshed_token_expires_at=latest_exp_iso,
    )


def warmup_account_http(
    tokens: dict[str, Any],
    proxy_url: str,
    *,
    only_idle: bool = True,
    model: str = DEFAULT_PROBE_MODEL,
    reasoning: str = "low",
    http_call: HttpCallFn | None = None,
    timeout: float = 15.0,
    probe_timeout: float = 20.0,
) -> CheckResult:
    """Start the 5h quota window with a single lightweight request strictly via the account's proxy.

    1. Checks `wham/usage` (read-only). If `only_idle=True` and 5h window already has usage > 0%,
       skips the model request and returns fresh quotas + reset timestamps (`jail_probe_status='already_active'`).
    2. Otherwise sends a single lightweight `codex/responses` request (0 retries / Circuit Breaker).
    3. Re-reads `wham/usage` after a successful request so `quota_5h_used_pct` and `quota_5h_reset_at`
       immediately reflect the newly started 5h window.
    4. Flags severe throttling (`>=6.5s` total or `>=5.5s` server queue wait) as `throttled_suspect`
       so warmup never masks a capacity-jailed account as healthy.
    """
    pre = check_account_http(
        tokens,
        proxy_url,
        probe_jail=False,
        http_call=http_call,
        timeout=timeout,
    )
    if pre.status != "healthy":
        return pre

    if only_idle and pre.quota_5h_used_pct is not None and pre.quota_5h_used_pct > 0:
        return CheckResult(
            status="healthy",
            plan_type=pre.plan_type,
            quota_5h_used_pct=pre.quota_5h_used_pct,
            quota_weekly_used_pct=pre.quota_weekly_used_pct,
            quota_5h_reset_at=pre.quota_5h_reset_at,
            quota_weekly_reset_at=pre.quota_weekly_reset_at,
            token_hours_left=pre.token_hours_left,
            jail_probe_status="already_active",
            probe_via="http",
            probe_attempts=0,
            probe_model=model,
            probe_mode="warmup",
        )

    probe = check_account_http(
        tokens,
        proxy_url,
        probe_jail=True,
        http_call=http_call,
        timeout=timeout,
        probe_via="http",
        model=model,
        reasoning=reasoning,
        probe_count=1,
        probe_delay_sec=0.0,
        probe_timeout=probe_timeout,
        heavy_probe=False,
    )
    if probe.status != "healthy":
        return probe

    severe_throttle = (
        (probe.probe_latency_ms is not None and probe.probe_latency_ms >= SEVERE_LATENCY_MS)
        or (
            probe.probe_queue_waits_ms
            and max(probe.probe_queue_waits_ms) >= SEVERE_QUEUE_WAIT_MS
        )
    )

    post = check_account_http(
        tokens,
        proxy_url,
        probe_jail=False,
        http_call=http_call,
        timeout=timeout,
    )
    return CheckResult(
        status="healthy",
        plan_type=post.plan_type if post.plan_type is not None else probe.plan_type,
        quota_5h_used_pct=(
            post.quota_5h_used_pct if post.quota_5h_used_pct is not None else probe.quota_5h_used_pct
        ),
        quota_weekly_used_pct=(
            post.quota_weekly_used_pct
            if post.quota_weekly_used_pct is not None
            else probe.quota_weekly_used_pct
        ),
        quota_5h_reset_at=post.quota_5h_reset_at or probe.quota_5h_reset_at,
        quota_weekly_reset_at=post.quota_weekly_reset_at or probe.quota_weekly_reset_at,
        token_hours_left=probe.token_hours_left,
        jail_probe_status="throttled_suspect" if severe_throttle else "warmed",
        probe_via="http",
        probe_attempts=probe.probe_attempts,
        probe_latency_ms=probe.probe_latency_ms,
        probe_latencies_ms=probe.probe_latencies_ms,
        probe_queue_waits_ms=probe.probe_queue_waits_ms,
        probe_model=model,
        probe_mode="warmup",
        peak_window=probe.peak_window,
    )


def _extract_event_payload(ev: dict[str, Any]) -> dict[str, Any]:
    raw_details = ev.get("details_json")
    if isinstance(raw_details, str) and raw_details:
        try:
            parsed = json.loads(raw_details)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    if isinstance(ev.get("payload"), dict):
        return dict(ev["payload"])
    return {}


def is_clean_jail_probe_event(ev: dict[str, Any]) -> bool:
    """Return True if an event represents a clean, non-throttled jail probe."""
    if str(ev.get("event_type") or "") != "check":
        return False
    if str(ev.get("status") or "") != "healthy":
        return False
    payload = _extract_event_payload(ev)
    if payload.get("jail_probe_status") != "ok":
        return False
    if payload.get("diagnosis") in ("off_peak_probation", "openai_global_overload", "throttled_mild"):
        return False
    return True


def is_peak_verified_event(ev: dict[str, Any]) -> bool:
    """Return True if an event represents a clean jail probe confirmed during OpenAI peak hours."""
    if not is_clean_jail_probe_event(ev):
        return False
    payload = _extract_event_payload(ev)
    if payload.get("peak_window") is False:
        return False
    if payload.get("peak_window") is True:
        return True
    created_raw = str(ev.get("created_at") or "").strip()
    if created_raw:
        try:
            dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            return is_openai_peak_window(dt)
        except ValueError:
            pass
    return False


def account_needs_peak_verification(db: Any, acc: dict[str, Any]) -> bool:
    """Legacy helper retained for compatibility; off-peak probation blocking is disabled."""
    status = str(acc.get("status") or "")
    if status in ("jailed_403", "cooldown", "probation"):
        return True
    if acc.get("cooldown_until"):
        return True
    events = db.list_events(account_id=acc["id"], limit=40)
    for ev in events:
        if is_peak_verified_event(ev):
            return False
        etype = str(ev.get("event_type") or "")
        estatus = str(ev.get("status") or "")
        if etype == "check" and estatus in ("jailed_403", "probation"):
            return True
        if etype in ("cooldown_set", "logout_all"):
            return True
    return False


def evaluate_baseline_comparison(
    target_res: AccountCheckResult,
    ref_checks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare a troubled target probe against up to 2 healthy reference accounts from the pool.

    Returns a structured verdict:
      - ``global_overload``: all valid healthy reference accounts also hit capacity/403 or slow queue
        (OpenAI-wide spike, not an individual account jail).
      - ``confirmed_jail``: reference accounts are fast & healthy while target hit capacity/403 or
        severe throttling (>= SEVERE_QUEUE_WAIT_MS or >= SEVERE_LATENCY_MS & >= 2.2x baseline).
      - ``mild_throttle``: target returned 200 OK with moderate latency (no hard error).
      - ``healthy``: target itself is healthy and not throttled.
    """
    valid_refs: list[dict[str, Any]] = []
    healthy_refs: list[dict[str, Any]] = []
    overloaded_refs: list[dict[str, Any]] = []

    for r in ref_checks:
        r_status = str(r.get("status") or "")
        r_raw = r.get("raw_error")
        r_jail = r.get("jail_probe_status")
        r_lat = r.get("probe_latency_ms")
        r_q = r.get("queue_wait_ms")
        if r_q is None:
            qlist = r.get("probe_queue_waits_ms")
            if isinstance(qlist, list) and qlist:
                r_q = max(int(x) for x in qlist if isinstance(x, (int, float)))

        is_cap = r_status == "jailed_403" or is_capacity_overload_error(str(r_raw or ""))
        if r_status not in ("healthy", "jailed_403") and not is_cap:
            # Ignore ref errors like session_expired or proxy timeout — they don't indicate OpenAI load.
            continue

        valid_refs.append(r)
        is_slow = (
            r_jail == "throttled_suspect"
            or (isinstance(r_lat, (int, float)) and r_lat >= BASELINE_REF_SLOW_LATENCY_MS)
            or (isinstance(r_q, (int, float)) and r_q >= BASELINE_REF_SLOW_QUEUE_MS)
        )
        if is_cap or is_slow:
            overloaded_refs.append(r)
        else:
            healthy_refs.append(r)

    med_source = healthy_refs if healthy_refs else valid_refs
    ref_lats = [int(r["probe_latency_ms"]) for r in med_source if isinstance(r.get("probe_latency_ms"), (int, float))]
    ref_qs: list[int] = []
    for r in med_source:
        q = r.get("queue_wait_ms")
        if q is None and isinstance(r.get("probe_queue_waits_ms"), list) and r["probe_queue_waits_ms"]:
            q = max(int(x) for x in r["probe_queue_waits_ms"] if isinstance(x, (int, float)))
        if isinstance(q, (int, float)):
            ref_qs.append(int(q))

    median_ref_lat: int | None = int(round(median(ref_lats))) if ref_lats else None
    median_ref_q: int | None = int(round(median(ref_qs))) if ref_qs else None

    target_lat = getattr(target_res, "probe_latency_ms", None)
    target_qs = [int(q) for q in (getattr(target_res, "probe_queue_waits_ms", None) or []) if isinstance(q, (int, float))]
    target_max_q = max(target_qs) if target_qs else None
    ratio_lat: float | None = None
    if target_lat is not None and median_ref_lat is not None:
        ratio_lat = round(float(target_lat) / float(max(median_ref_lat, 500)), 2)

    target_hard_fail = target_res.status == "jailed_403" or is_capacity_overload_error(
        getattr(target_res, "raw_error", None)
    )
    target_throttled = getattr(target_res, "jail_probe_status", None) == "throttled_suspect"

    baseline_available = len(valid_refs) > 0
    if not target_hard_fail and not target_throttled:
        verdict = "healthy"
    elif baseline_available and len(healthy_refs) == 0 and len(overloaded_refs) >= 1:
        verdict = "global_overload"
    elif target_hard_fail:
        verdict = "confirmed_jail"
    else:
        # Target returned 200 OK with throttled_suspect
        severe_q = target_max_q is not None and target_max_q >= SEVERE_QUEUE_WAIT_MS
        severe_lat = target_lat is not None and target_lat >= SEVERE_LATENCY_MS
        rel_slow = ratio_lat is None or ratio_lat >= BASELINE_RELATIVE_SLOW_RATIO
        if severe_q or (severe_lat and rel_slow):
            verdict = "confirmed_jail"
        else:
            verdict = "mild_throttle"

    return {
        "verdict": verdict,
        "baseline_available": baseline_available,
        "ref_count": len(valid_refs),
        "healthy_ref_count": len(healthy_refs),
        "overloaded_ref_count": len(overloaded_refs),
        "median_ref_latency_ms": median_ref_lat,
        "median_ref_queue_ms": median_ref_q,
        "ratio_latency": ratio_lat,
    }


def compute_escalated_cooldown_hours(
    db: Any,
    account_id: int,
    base_hours: int | None = None,
    *,
    steps: Sequence[int] | None = None,
) -> int:
    """Compute next jail cooldown duration with escalation (default: 12h -> 24h -> 48h -> 96h).

    Scans recent events backwards until the last clean jail probe (`status='healthy'`,
    `jail_probe_status='ok'`). Global overload and mild throttle pauses do NOT escalate the streak.
    """
    raw_steps = list(steps) if steps else list(ESCALATION_COOLDOWN_STEPS_HOURS)
    resolved_steps = tuple(sorted({int(s) for s in raw_steps if int(s) > 0})) or ESCALATION_COOLDOWN_STEPS_HOURS
    base = int(base_hours) if (base_hours is not None and base_hours > 0) else resolved_steps[0]

    events = db.list_events(account_id=account_id, limit=50)
    max_prev_hours = 0.0
    jail_streak = 0
    for ev in events:
        if is_clean_jail_probe_event(ev):
            break
        etype = str(ev.get("event_type") or "")
        estatus = str(ev.get("status") or "")
        payload = _extract_event_payload(ev)

        if payload.get("diagnosis") in ("openai_global_overload", "throttled_mild"):
            continue

        if (etype in ("check", "gateway_circuit_breaker") and estatus == "jailed_403"):
            jail_streak += 1
            h = payload.get("cooldown_hours")
            if isinstance(h, (int, float)) and h > max_prev_hours:
                max_prev_hours = float(h)
            elif max_prev_hours < base:
                max_prev_hours = float(base)
        elif etype in ("cooldown_set", "logout_all"):
            h = payload.get("cooldown_hours") or payload.get("hours")
            if isinstance(h, (int, float)) and h > 0:
                jail_streak += 1
                if float(h) > max_prev_hours:
                    max_prev_hours = float(h)
            elif etype == "logout_all":
                jail_streak += 1
                if max_prev_hours < base:
                    max_prev_hours = float(base)

    if max_prev_hours > 0:
        for step in resolved_steps:
            if step > max_prev_hours:
                return step
        return resolved_steps[-1]
    if jail_streak >= 1:
        for step in resolved_steps:
            if step > base:
                return step
        return resolved_steps[-1]
    return base
