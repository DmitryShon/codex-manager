from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import queue
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import parse_qs, unquote, urlparse

import qrcode
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from codex_mgr import __version__
from codex_mgr.backup import BackupError, export_backup, import_backup
from codex_mgr.browser.aliasmode import AliasModeDriver, AliasModeError, AliasModeUnavailableError
from codex_mgr.installer import get_setup_status, install_cli_and_skills
from codex_mgr.updater import UpdateError, apply_dmg_update, check_for_updates, update_skill_from_github
from codex_mgr.checker import (
    DEFAULT_PROBE_MODEL,
    ESCALATION_COOLDOWN_STEPS_HOURS,
    GLOBAL_OVERLOAD_COOLDOWN_MINUTES,
    MILD_THROTTLE_COOLDOWN_HOURS,
    THROTTLE_LATENCY_MS,
    THROTTLE_QUEUE_WAIT_MS,
    CheckResult,
    check_account_http,
    compute_escalated_cooldown_hours,
    evaluate_baseline_comparison,
    is_capacity_overload_error,
    is_openai_peak_window,
    next_peak_window_utc,
    quota_updates_from_result,
    warmup_account_http,
)
from codex_mgr.config import Settings, account_dir, ensure_data_dirs, load_settings
from codex_mgr.db import VaultDB, _parse_iso, utc_now_iso
from codex_mgr.flows.codex_oauth import run_codex_oauth_flow
from codex_mgr.flows.common import (
    FlowResult,
    capture_headless_screenshot_if_needed,
    connect_cdp_page,
    reopen_visible_on_takeover,
)
from codex_mgr.flows.credentials import (
    run_check_email_ready_flow,
    run_logout_all_flow,
)
from codex_mgr.flows.login import run_login_flow
from codex_mgr.flows.phone import run_bind_phone_flow
from codex_mgr.flows.rotate_2fa import run_rotate_2fa_flow
from codex_mgr.gateway import (
    CodexGatewayEngine,
    GatewayServerManager,
    apply_gateway_to_codex_config,
    inspect_codex_gateway_config,
    revert_gateway_from_codex_config,
)
from codex_mgr.herosms import HeroSMSClient, HeroSMSError
from codex_mgr.oauth import (
    OAuthError,
    decode_jwt_exp,
    load_codex_auth_file,
    refresh_oauth_tokens,
    save_codex_auth_files,
)
from codex_mgr.proxy import ParsedProxy, check_proxy, parse_proxy, scan_proxies
from codex_mgr.router import InMemoryProxyRouter
from codex_mgr.settings_store import SettingsStore
from codex_mgr.switcher import (
    detect_active_alias,
    launch_codex_app,
    push_account_auth_if_active,
    switch_account,
    sync_live_auth_for_alias,
)
from codex_mgr.totp import build_otpauth_uri, extract_secret, generate_code
from codex_mgr.web.jobs import JobConflictError, JobContext, JobManager

SECRET_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "totp_secret",
        "raw_url",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "herosms_api_key",
        "secret",
    }
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
HEROSMS_CACHE_TTL_SEC = 300.0
ALIASMODE_CACHE_TTL_SEC = 15.0
UPDATE_CACHE_TTL_SEC = 1800.0


def country_code_to_flag(code: str | None) -> str:
    if not code:
        return "🌐"
    clean = code.strip().upper()
    if len(clean) != 2 or not clean.isalpha():
        return "🌐"
    return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in clean)


def strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: strip_secrets(v) for k, v in obj.items() if str(k).lower() not in SECRET_KEYS}
    if isinstance(obj, list):
        return [strip_secrets(item) for item in obj]
    return obj


def _mask_proxy_row(row: dict[str, Any]) -> dict[str, Any]:
    masked = (
        f"http://{row['username']}:***@{row['host']}:{row['port']}"
        if row.get("username")
        else f"http://{row['host']}:{row['port']}"
    )
    country = row.get("country")
    return {
        "id": row["id"],
        "proxy": masked,
        "host": row["host"],
        "port": row["port"],
        "exit_ip": row.get("exit_ip"),
        "country": country,
        "country_flag": country_code_to_flag(country),
        "timezone": row.get("timezone"),
        "is_hosting": bool(row.get("is_hosting")),
        "openai_latency_ms": row.get("openai_latency_ms"),
        "verdict": row.get("verdict"),
        "verdict_reason": row.get("verdict_reason"),
        "assigned_alias": row.get("assigned_alias"),
        "last_checked_at": row.get("last_checked_at"),
    }


def _parsed_from_row(row: dict[str, Any]) -> ParsedProxy:
    return ParsedProxy(
        raw_url=row["raw_url"],
        host=row["host"],
        port=int(row["port"]),
        username=row.get("username"),
        password=row.get("password"),
    )


def _remaining_seconds(iso_ts: str | None) -> int | None:
    dt = _parse_iso(iso_ts)
    if dt is None:
        return None
    diff = int((dt - datetime.now(timezone.utc)).total_seconds())
    return diff if diff > 0 else 0


_NON_PROBE_JAIL_STATUSES: frozenset[str] = frozenset(
    {"skipped", "skipped_quota_exhausted", "already_active"}
)


def _latest_check_metrics_by_account(db: VaultDB) -> dict[int, dict[str, Any]]:
    metrics: dict[int, dict[str, Any]] = {}
    events = db.list_events(limit=500)
    for ev in events:
        if ev.get("event_type") not in ("check", "warmup"):
            continue
        acc_id = ev.get("account_id")
        if acc_id is None or acc_id in metrics:
            continue
        raw = ev.get("details_json")
        if not raw:
            continue
        try:
            details = json.loads(raw)
        except Exception:
            continue
        if not isinstance(details, dict):
            continue
        jail_st = details.get("jail_probe_status")
        latency = details.get("probe_latency_ms")
        # Read-only quota checks (wham/usage) record jail_probe_status="skipped" with no latency;
        # skip them so they never overwrite the latest real model/jail probe result.
        if latency is None and (jail_st is None or jail_st in _NON_PROBE_JAIL_STATUSES):
            continue
        metrics[int(acc_id)] = {
            "last_probe_latency_ms": latency,
            "last_probe_latencies_ms": details.get("probe_latencies_ms") or [],
            "last_probe_queue_waits_ms": details.get("probe_queue_waits_ms") or [],
            "last_probe_model": details.get("probe_model"),
            "last_probe_mode": details.get("probe_mode"),
            "last_cli_probe_status": details.get("cli_probe_status"),
            "last_peak_window": details.get("peak_window"),
            "last_jail_status": jail_st,
            "last_diagnosis": details.get("diagnosis"),
            "last_baseline_summary": details.get("baseline_summary"),
            "last_checked_at": ev.get("created_at"),
        }
    return metrics


def _sanitize_account_rich(
    settings: Settings,
    db: VaultDB,
    acc: dict[str, Any],
    proxy_row: dict[str, Any] | None,
    *,
    active_alias: str | None = None,
    check_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    in_cd, cd_until = db.is_in_cooldown(acc)
    waiting_24h, after_ts = db.is_email_change_waiting(acc)
    acc_path = settings.accounts_dir / acc["alias"]
    masked_proxy = _mask_proxy_row(proxy_row) if proxy_row else None
    cm = check_metrics or {}
    return {
        "id": acc["id"],
        "alias": acc["alias"],
        "email": acc["email"],
        "has_totp": bool(acc.get("totp_secret")),
        "phone": acc.get("phone"),
        "proxy_id": acc.get("proxy_id"),
        "proxy": masked_proxy["proxy"] if masked_proxy else None,
        "proxy_info": masked_proxy,
        "aliasmode_profile_id": acc.get("aliasmode_profile_id"),
        "status": acc.get("status"),
        "plan_type": acc.get("plan_type"),
        "subscription_expires_at": acc.get("subscription_expires_at"),
        "quota_5h_used_pct": acc.get("quota_5h_used_pct"),
        "quota_weekly_used_pct": acc.get("quota_weekly_used_pct"),
        "quota_5h_reset_at": acc.get("quota_5h_reset_at"),
        "quota_weekly_reset_at": acc.get("quota_weekly_reset_at"),
        "quota_checked_at": acc.get("quota_checked_at"),
        "token_expires_at": acc.get("token_expires_at"),
        "first_login_at": acc.get("first_login_at"),
        "email_change_after": acc.get("email_change_after"),
        "email_change_ready": bool(acc.get("email_change_ready")),
        "email_change_waiting": waiting_24h,
        "email_change_remaining_sec": _remaining_seconds(after_ts) if waiting_24h else 0,
        "cooldown_until": acc.get("cooldown_until"),
        "in_cooldown": in_cd,
        "cooldown_remaining_sec": _remaining_seconds(cd_until) if in_cd else 0,
        "notes": acc.get("notes"),
        "purchase_info": acc.get("purchase_info"),
        "auto_switch_enabled": bool(
            1 if acc.get("auto_switch_enabled") is None else acc.get("auto_switch_enabled")
        ),
        "post_jail": bool(int(acc.get("post_jail") or 0)),
        "created_at": acc.get("created_at"),
        "updated_at": acc.get("updated_at"),
        "is_active": acc["alias"] == active_alias,
        "has_codex_auth": (acc_path / "codex_auth.json").exists(),
        "has_web_session": (acc_path / "web_session.json").exists(),
        "last_probe_latency_ms": cm.get("last_probe_latency_ms"),
        "last_probe_latencies_ms": cm.get("last_probe_latencies_ms") or [],
        "last_probe_queue_waits_ms": cm.get("last_probe_queue_waits_ms") or [],
        "last_probe_model": cm.get("last_probe_model"),
        "last_probe_mode": cm.get("last_probe_mode"),
        "last_cli_probe_status": cm.get("last_cli_probe_status"),
        "last_peak_window": cm.get("last_peak_window"),
        "last_jail_status": cm.get("last_jail_status"),
        "last_diagnosis": cm.get("last_diagnosis"),
        "last_baseline_summary": cm.get("last_baseline_summary"),
        "last_checked_at": cm.get("last_checked_at"),
    }


def parse_totp_mapping(totp_text: str | None) -> dict[str, str]:
    """Parse otpauth:// URIs or `email<sep>secret` lines into {email_lower: base32_secret}."""
    mapping: dict[str, str] = {}
    if not totp_text:
        return mapping
    for raw_line in totp_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("otpauth://"):
            try:
                parsed = urlparse(line)
                secret = extract_secret(line)
                label = unquote(parsed.path.lstrip("/"))
                email_match = re.search(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", label)
                if not email_match:
                    qs = parse_qs(parsed.query)
                    for vals in qs.values():
                        for v in vals:
                            m = re.search(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", unquote(v))
                            if m:
                                email_match = m
                                break
                if email_match:
                    mapping[email_match.group(0).lower()] = secret
            except Exception:
                continue
        else:
            parts = re.split(r"[\t;, ]+", line)
            if len(parts) >= 2 and "@" in parts[0]:
                try:
                    mapping[parts[0].strip().lower()] = extract_secret(parts[1])
                except Exception:
                    continue
    return mapping


def _next_free_alias(used: set[str], prefix: str = "acc") -> str:
    idx = 1
    while True:
        cand = f"{prefix}{idx:02d}"
        if cand not in used:
            used.add(cand)
            return cand
        idx += 1


def parse_batch_accounts_input(
    accounts_text: str,
    totp_text: str | None,
    *,
    existing_aliases: set[str],
    existing_emails: set[str],
    blacklisted_emails: set[str],
    alias_prefix: str = "acc",
) -> list[dict[str, Any]]:
    totp_map = parse_totp_mapping(totp_text)
    used_aliases = set(existing_aliases)
    seen_emails = set(existing_emails)
    items: list[dict[str, Any]] = []

    for lineno, raw_line in enumerate(accounts_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        alias: str | None = None
        email: str = ""
        password: str = ""
        inline_totp: str | None = None

        if "\t" in line:
            parts = [p.strip() for p in line.split("\t") if p.strip()]
        elif ";" in line:
            parts = [p.strip() for p in line.split(";") if p.strip()]
        elif ":" in line and "@" in line.split(":", 1)[0]:
            # email:password[:totp]
            parts = [p.strip() for p in line.split(":")]
        else:
            parts = line.split()

        if len(parts) < 2:
            items.append(
                {
                    "line": lineno,
                    "alias": None,
                    "email": line[:64],
                    "has_totp": False,
                    "status": "invalid",
                    "reason": "Нужно минимум 2 поля: email и password",
                }
            )
            continue

        if "@" in parts[0]:
            email = parts[0]
            password = parts[1]
            if len(parts) >= 3:
                inline_totp = parts[2]
        elif len(parts) >= 3 and "@" in parts[1]:
            alias = parts[0]
            email = parts[1]
            password = parts[2]
            if len(parts) >= 4:
                inline_totp = parts[3]
        else:
            items.append(
                {
                    "line": lineno,
                    "alias": None,
                    "email": parts[0][:64],
                    "has_totp": False,
                    "status": "invalid",
                    "reason": "Не найден email в строке",
                }
            )
            continue

        email_norm = email.strip().lower()
        resolved_totp: str | None = None
        totp_source = "none"
        if inline_totp:
            try:
                resolved_totp = extract_secret(inline_totp)
                totp_source = "inline"
            except Exception:
                resolved_totp = None
        if not resolved_totp and email_norm in totp_map:
            resolved_totp = totp_map[email_norm]
            totp_source = "otpauth_matched"

        status = "ready"
        reason = "Готов к добавлению"
        if email_norm in blacklisted_emails:
            status = "blacklisted"
            reason = "Email в чёрном списке"
        elif email_norm in seen_emails:
            status = "duplicate"
            reason = "Email уже существует в базе"
        elif alias and alias in used_aliases:
            status = "duplicate"
            reason = f"Алиас '{alias}' уже занят"
        else:
            if not alias:
                alias = _next_free_alias(used_aliases, prefix=alias_prefix)
            else:
                used_aliases.add(alias)
            seen_emails.add(email_norm)

        items.append(
            {
                "line": lineno,
                "alias": alias,
                "email": email.strip(),
                "password": password,
                "totp_secret": resolved_totp,
                "has_totp": bool(resolved_totp),
                "totp_source": totp_source,
                "status": status,
                "reason": reason,
            }
        )
    return items


# ======================== REQUEST MODELS ========================


class CreateAccountRequest(BaseModel):
    alias: str = Field(..., min_length=1, max_length=64)
    email: str = Field(..., min_length=3, max_length=256)
    password: str = Field(..., min_length=1, max_length=512)
    totp: str | None = None
    proxy: str | None = None
    auto_proxy: bool = True
    profile_id: str | None = None
    no_create_profile: bool = False
    notes: str | None = Field(default=None, max_length=1000)
    purchase_info: str | None = Field(default=None, max_length=120)
    auto_switch_enabled: bool = True
    mode: str = "normal"  # normal | new_account


class UpdateAccountRequest(BaseModel):
    purchase_info: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=1000)
    auto_switch_enabled: bool | None = None
    post_jail: bool | None = None


class AutoSwitchPoolRequest(BaseModel):
    enabled: bool
    aliases: list[str] | None = None
    include_post_jail: bool = False


class BatchPreviewRequest(BaseModel):
    accounts_text: str
    totp_text: str | None = None
    alias_prefix: str = "acc"


class BatchAddRequest(BaseModel):
    accounts_text: str
    totp_text: str | None = None
    alias_prefix: str = "acc"
    auto_proxy: bool = True
    no_create_profile: bool = False
    purchase_info: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=1000)
    auto_switch_enabled: bool = True
    mode: str = "normal"  # normal | new_account


class SwitchAccountRequest(BaseModel):
    force: bool = False
    restart_codex: bool = False


class LaunchCodexRequest(BaseModel):
    force: bool = False
    restart: bool = True


class AccountActionRequest(BaseModel):
    headless: bool | None = None
    force: bool = False
    hours: float = 48.0
    cooldown_hours: float = 48.0
    close_profile: bool = True
    refresh: bool = False
    probe_count: int = Field(default=3, ge=1, le=5)
    reasoning: Literal["none", "low", "medium", "high"] = "medium"
    verify_reserve: int = Field(default=1, ge=0, le=3)
    auto_swap_proxy: bool = True
    via: Literal["http", "cli", "deep"] = "deep"
    model: str = DEFAULT_PROBE_MODEL
    url: str | None = None
    port: int = 1455
    only_idle: bool = False


class BulkQuotaCheckRequest(BaseModel):
    include_cooldown: bool = False
    concurrency: int = Field(default=5, ge=1, le=10)


class BulkWarmupRequest(BaseModel):
    only_idle: bool = True
    include_cooldown: bool = False
    concurrency: int = Field(default=5, ge=1, le=10)
    model: str = DEFAULT_PROBE_MODEL
    reasoning: Literal["none", "low", "medium", "high"] = "low"


class BulkJailProbeRequest(BaseModel):
    include_cooldown: bool = False
    concurrency: int = Field(default=3, ge=1, le=5)
    probe_count: int = Field(default=3, ge=1, le=5)
    verify_reserve: int = Field(default=1, ge=0, le=3)
    auto_swap_proxy: bool = True
    via: Literal["http", "cli", "deep"] = "http"
    model: str = DEFAULT_PROBE_MODEL
    reasoning: Literal["none", "low", "medium", "high"] = "medium"


class BulkRecoverRequest(BaseModel):
    include_session_expired: bool = True
    probe_jail: bool = True
    verify_reserve: int = Field(default=1, ge=0, le=3)
    auto_swap_proxy: bool = True
    via: Literal["http", "cli", "deep"] = "deep"
    model: str = DEFAULT_PROBE_MODEL
    headless: bool | None = None
    close_profile: bool = True


class SetProxyRequest(BaseModel):
    proxy_id: int | None = None
    proxy: str | None = None
    force: bool = False


class ProxyImportRequest(BaseModel):
    proxies_text: str


class ProxyScanRequest(BaseModel):
    concurrency: int = Field(default=10, ge=1, le=50)
    timeout: float = Field(default=8.0, ge=2.0, le=30.0)
    max_latency_ms: int | None = None
    prune_bad: bool = False


class BlacklistAddRequest(BaseModel):
    email: str
    reason: str = "deactivated"


class SettingsPatchRequest(BaseModel):
    router_port: int | None = None
    headless_default: bool | None = None
    isolate_installation_id: bool | None = None
    auto_check_enabled: bool | None = None
    auto_check_interval_min: int | None = None
    auto_swap_proxy_on_check_error: bool | None = None
    auto_jail_check_enabled: bool | None = None
    auto_jail_check_interval_hours: int | None = None
    auto_refresh_tokens_before_hours: int | None = None
    jail_cooldown_steps_hours: list[int] | str | None = None
    gateway_enabled: bool | None = None
    gateway_port: int | None = None
    gateway_new_chat_threshold_pct: int | None = None
    gateway_failover_threshold_pct: int | None = None


class GatewayRevertRequest(BaseModel):
    disable_gateway: bool = True


class BackupImportRequest(BaseModel):
    payload: dict[str, Any]
    mode: Literal["merge", "replace"] = "merge"
    reset_aliasmode_profiles: bool = True
    include_env: bool = True
    include_sessions: bool = True


class InstallSkillRequest(BaseModel):
    targets: list[str] | None = None
    install_cli: bool = True


class ApplyUpdateRequest(BaseModel):
    dmg_url: str | None = None
    relaunch: bool = True


@dataclass
class AppRuntime:
    settings: Settings
    db: VaultDB
    settings_store: SettingsStore
    jobs: JobManager
    router: InMemoryProxyRouter | None
    gateway: GatewayServerManager | None
    codex_dir: Path | None
    enable_router: bool
    enable_gateway: bool
    enable_scheduler: bool
    herosms_balance_fn: Callable[[], float] | None = None
    herosms_cache: dict[str, Any] = field(default_factory=dict)
    herosms_cached_monotonic: float = 0.0
    aliasmode_health_fn: Callable[[], bool] | None = None
    aliasmode_cache: dict[str, Any] = field(default_factory=dict)
    aliasmode_cached_monotonic: float = 0.0
    update_check_fn: Callable[[], dict[str, Any]] | None = None
    update_cache: dict[str, Any] = field(default_factory=dict)
    update_cached_monotonic: float = 0.0
    launch_codex_fn: Callable[..., dict[str, Any]] | None = None
    check_account_fn: Callable[..., CheckResult] | None = None
    warmup_account_fn: Callable[..., CheckResult] | None = None
    refresh_token_fn: Callable[..., dict[str, Any]] | None = None
    scheduler_task: asyncio.Task[Any] | None = None
    quota_refresh_lock: threading.Lock = field(default_factory=threading.Lock)
    proxy_swap_lock: threading.Lock = field(default_factory=threading.Lock)
    token_refresh_locks_guard: threading.Lock = field(default_factory=threading.Lock)
    token_refresh_locks: dict[str, threading.Lock] = field(default_factory=dict)
    quota_refresh_in_flight: bool = False
    last_quota_refresh_wall: float = 0.0
    last_active_refresh_wall: float = 0.0


def _sync_router_to_active(rt: AppRuntime) -> str | None:
    active_alias = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)
    if rt.router is None:
        return active_alias
    if not active_alias:
        rt.router.clear_upstream()
        return None
    acc = rt.db.get_account(active_alias)
    if not acc or acc.get("status") == "deactivated" or not acc.get("proxy_id"):
        rt.router.clear_upstream()
        return active_alias
    proxy_row = rt.db.get_proxy(acc["proxy_id"])
    if not proxy_row:
        rt.router.clear_upstream()
        return active_alias
    rt.router.set_upstream(
        _parsed_from_row(proxy_row),
        alias=active_alias,
        country=proxy_row.get("country"),
        exit_ip=proxy_row.get("exit_ip"),
        verdict=proxy_row.get("verdict"),
    )
    return active_alias


def _get_herosms_info(rt: AppRuntime, *, refresh: bool = False) -> dict[str, Any]:
    if not rt.settings.herosms_api_key and rt.herosms_balance_fn is None:
        return {"configured": False, "balance": None, "error": None, "cached_at": None}

    now_m = time.monotonic()
    if not refresh and rt.herosms_cache and (now_m - rt.herosms_cached_monotonic) < HEROSMS_CACHE_TTL_SEC:
        return dict(rt.herosms_cache)

    try:
        if rt.herosms_balance_fn is not None:
            bal = float(rt.herosms_balance_fn())
        else:
            client = HeroSMSClient(rt.settings.herosms_api_key, timeout=8.0)
            try:
                bal = client.get_balance()
            finally:
                client.close()
        info = {"configured": True, "balance": round(bal, 4), "error": None, "cached_at": utc_now_iso()}
    except Exception as exc:
        info = {
            "configured": True,
            "balance": rt.herosms_cache.get("balance"),
            "error": str(exc) if isinstance(exc, HeroSMSError) else type(exc).__name__,
            "cached_at": utc_now_iso(),
        }

    rt.herosms_cache = info
    rt.herosms_cached_monotonic = now_m
    return dict(info)


def _get_aliasmode_info(rt: AppRuntime, *, refresh: bool = False) -> dict[str, Any]:
    now_m = time.monotonic()
    if not refresh and rt.aliasmode_cache and (now_m - rt.aliasmode_cached_monotonic) < ALIASMODE_CACHE_TTL_SEC:
        return dict(rt.aliasmode_cache)

    available = False
    try:
        if rt.aliasmode_health_fn is not None:
            available = bool(rt.aliasmode_health_fn())
        else:
            with AliasModeDriver(rt.settings.aliasmode_api_url, timeout=0.35) as drv:
                available = drv.healthcheck()
    except Exception:
        available = False

    info = {
        "available": available,
        "api_url": rt.settings.aliasmode_api_url,
        "checked_at": utc_now_iso(),
    }
    rt.aliasmode_cache = info
    rt.aliasmode_cached_monotonic = now_m
    return dict(info)


def _get_update_info(rt: AppRuntime, *, force: bool = False) -> dict[str, Any]:
    now_m = time.monotonic()
    if not force and rt.update_cache and (now_m - rt.update_cached_monotonic) < UPDATE_CACHE_TTL_SEC:
        return dict(rt.update_cache)
    if rt.update_check_fn is not None:
        info = dict(rt.update_check_fn())
    else:
        info = check_for_updates(rt.settings)
    rt.update_cache = info
    rt.update_cached_monotonic = now_m
    return dict(info)


def _quota_updates_from_result(res: CheckResult) -> dict[str, Any]:
    return quota_updates_from_result(res, now_iso=utc_now_iso())


ACTIVE_QUOTA_REFRESH_IDLE_SEC = 45.0
ACTIVE_QUOTA_REFRESH_TRAFFIC_SEC = 15.0
RESET_RECHECK_COOLDOWN_SEC = 60.0


def _sync_active_tokens_if_needed(rt: AppRuntime, alias: str | None = None) -> None:
    target_alias = alias or detect_active_alias(
        rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir
    )
    if not target_alias:
        return
    try:
        sync_live_auth_for_alias(rt.settings, rt.db, target_alias, codex_dir=rt.codex_dir)
    except Exception:
        pass


def _total_proxy_and_gateway_requests(rt: AppRuntime) -> int:
    total = 0
    if rt.router is not None:
        try:
            total += int(rt.router.status().get("stats", {}).get("total_requests", 0))
        except Exception:
            pass
    if rt.gateway is not None:
        try:
            gstats = rt.gateway.status().get("stats", {})
            total += int(gstats.get("total_requests", 0)) + int(gstats.get("responses_requests", 0))
        except Exception:
            pass
    return total


def _recent_gateway_aliases(rt: AppRuntime) -> set[str]:
    aliases: set[str] = set()
    if rt.gateway is None:
        return aliases
    try:
        st = rt.gateway.status()
        for sess in st.get("sticky_sessions") or []:
            if isinstance(sess, dict) and sess.get("alias"):
                aliases.add(str(sess["alias"]))
        for req in (st.get("recent_requests") or [])[:5]:
            if isinstance(req, dict) and req.get("alias"):
                aliases.add(str(req["alias"]))
    except Exception:
        pass
    return aliases


def _is_usage_proxy_error(res: CheckResult) -> bool:
    if res.status != "error":
        return False
    raw = (res.raw_error or "").strip().lower()
    if not raw:
        return False
    if raw.startswith("usage_request_error:"):
        return True
    return any(
        marker in raw
        for marker in (
            "usage_http_407",
            "usage_http_502",
            "usage_http_503",
            "usage_http_504",
            "usage_cf_mitigated",
            "proxyerror",
            "connecterror",
            "timeout",
        )
    )


def _sorted_free_proxy_candidates(
    rt: AppRuntime,
    *,
    exclude_proxy_id: int | None = None,
    prefer_country: str | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    free = [
        p
        for p in rt.db.list_proxies(free_only=True)
        if p.get("verdict") not in ("dead", "burned")
        and (exclude_proxy_id is None or p["id"] != exclude_proxy_id)
    ]
    verdict_rank = {"good": 0, "warn": 1, None: 2}
    pref = (prefer_country or "").strip().upper() or None
    free.sort(
        key=lambda p: (
            0 if (pref and (p.get("country") or "").strip().upper() == pref) else 1,
            verdict_rank.get(p.get("verdict"), 3),
            p.get("openai_latency_ms") if p.get("openai_latency_ms") is not None else 999_999,
            p["id"],
        )
    )
    return free[: max(1, limit)]


def _apply_account_proxy_swap(
    rt: AppRuntime,
    acc: dict[str, Any],
    new_proxy_row: dict[str, Any],
    *,
    old_proxy_id: int | None,
    mark_old_dead: bool = True,
    old_reason: str = "usage_proxy_error",
) -> tuple[bool, str | None]:
    alias = acc["alias"]
    new_pid = int(new_proxy_row["id"])
    rt.db.set_account_proxy(alias, new_pid)
    if mark_old_dead and old_proxy_id and old_proxy_id != new_pid:
        rt.db.set_proxy_verdict(old_proxy_id, "dead", old_reason[:120])

    aliasmode_updated = False
    warning: str | None = None
    if acc.get("aliasmode_profile_id"):
        try:
            with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                drv.update_profile_proxy(acc["aliasmode_profile_id"], _parsed_from_row(new_proxy_row))
            aliasmode_updated = True
        except AliasModeError as exc:
            warning = f"AliasMode профиль не обновился: {exc}"

    if rt.router is not None and rt.router.status().get("active_alias") == alias:
        rt.router.set_upstream(
            _parsed_from_row(new_proxy_row),
            alias=alias,
            country=new_proxy_row.get("country"),
            exit_ip=new_proxy_row.get("exit_ip"),
            verdict=new_proxy_row.get("verdict"),
        )

    rt.db.log_event(
        acc["id"],
        "auto_swap_proxy",
        "ok",
        {
            "old_proxy_id": old_proxy_id,
            "new_proxy_id": new_pid,
            "reason": old_reason,
            "aliasmode_updated": aliasmode_updated,
        },
    )
    return aliasmode_updated, warning


def _try_auto_swap_proxy_for_usage_error(
    rt: AppRuntime,
    acc: dict[str, Any],
    tokens: dict[str, Any],
    checker_fn: Callable[..., CheckResult],
    *,
    old_proxy_id: int | None,
    old_reason: str = "usage_proxy_error",
    mark_old_dead: bool = True,
    max_candidates: int = 3,
    ctx: JobContext | None = None,
) -> tuple[CheckResult | None, dict[str, Any] | None]:
    alias = acc["alias"]
    acc_path = rt.settings.accounts_dir / alias
    old_proxy = rt.db.get_proxy(old_proxy_id) if old_proxy_id is not None else None
    prefer_country = old_proxy.get("country") if old_proxy else None
    with rt.proxy_swap_lock:
        candidates = _sorted_free_proxy_candidates(
            rt,
            exclude_proxy_id=old_proxy_id,
            prefer_country=prefer_country,
            limit=max_candidates,
        )
    if not candidates:
        return None, None

    for cand in candidates:
        cand_id = int(cand["id"])
        if ctx:
            ctx.log(
                f"{alias}: пробую свободную прокси id={cand_id} "
                f"({cand.get('country') or '??'} {cand.get('host')}:{cand.get('port')})..."
            )
        try:
            cand_res = checker_fn(
                tokens,
                cand["raw_url"],
                probe_jail=False,
                account_dir=acc_path,
                codex_cli_bin=rt.settings.codex_cli_bin,
                proxy_timezone=cand.get("timezone"),
            )
        except Exception:
            continue
        if _is_usage_proxy_error(cand_res):
            continue

        with rt.proxy_swap_lock:
            fresh_cand = rt.db.get_proxy(cand_id)
            if not fresh_cand or (fresh_cand.get("assigned_alias") and fresh_cand["assigned_alias"] != alias):
                continue
            aliasmode_updated, warning = _apply_account_proxy_swap(
                rt,
                acc,
                fresh_cand,
                old_proxy_id=old_proxy_id,
                mark_old_dead=mark_old_dead,
                old_reason=old_reason,
            )
        return cand_res, {
            "swapped": True,
            "old_proxy_id": old_proxy_id,
            "new_proxy_id": cand_id,
            "new_proxy": _mask_proxy_row(fresh_cand),
            "aliasmode_updated": aliasmode_updated,
            "warning": warning,
        }
    return None, None


def _get_token_refresh_lock(rt: AppRuntime, alias: str) -> threading.Lock:
    with rt.token_refresh_locks_guard:
        lock = rt.token_refresh_locks.get(alias)
        if lock is None:
            lock = threading.Lock()
            rt.token_refresh_locks[alias] = lock
        return lock


def _try_refresh_account_tokens(
    rt: AppRuntime,
    alias: str,
    acc: dict[str, Any],
    proxy_row: dict[str, Any],
    acc_path: Path,
    *,
    reason: str = "auto_refresh",
    only_if_hours_left_below: float | None = None,
) -> tuple[dict[str, Any] | None, str | None, bool]:
    """Safely rotate one-time refresh_token under per-alias lock and persist everywhere.

    Returns (tokens_or_none, error_message_or_none, did_refresh).
    """
    lock = _get_token_refresh_lock(rt, alias)
    with lock:
        doc = load_codex_auth_file(acc_path)
        if not doc or not isinstance(doc.get("tokens"), dict):
            return None, "Нет codex_auth.json", False
        tokens = dict(doc["tokens"])
        ref_tok = tokens.get("refresh_token")
        if not ref_tok:
            return None, "Нет refresh_token", False

        if only_if_hours_left_below is not None:
            exp_dt = decode_jwt_exp(tokens.get("access_token"))
            if exp_dt is not None:
                hours_left = (exp_dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
                if hours_left >= only_if_hours_left_below:
                    return tokens, None, False

        refresh_fn = rt.refresh_token_fn or refresh_oauth_tokens
        try:
            new_tokens = refresh_fn(str(ref_tok), proxy_url=proxy_row["raw_url"])
        except OAuthError as exc:
            rt.db.log_event(acc["id"], reason, "error", {"message": str(exc)})
            return None, str(exc), False
        except Exception as exc:
            rt.db.log_event(acc["id"], reason, "error", {"message": f"{type(exc).__name__}: {exc}"})
            return None, f"{type(exc).__name__}: {exc}", False

        save_codex_auth_files(acc_path, new_tokens)
        exp_dt = decode_jwt_exp(new_tokens.get("access_token"))
        if exp_dt is not None:
            rt.db.update_account(alias, token_expires_at=exp_dt.isoformat())
        push_account_auth_if_active(rt.settings, rt.db, alias, codex_dir=rt.codex_dir)
        rt.db.log_event(
            acc["id"],
            reason,
            "ok",
            {"token_expires_at": exp_dt.isoformat() if exp_dt else None},
        )
        return new_tokens, None, True


def _run_read_only_auto_check_once(
    rt: AppRuntime,
    *,
    only_aliases: set[str] | None = None,
) -> int:
    with rt.quota_refresh_lock:
        if rt.quota_refresh_in_flight:
            return 0
        rt.quota_refresh_in_flight = True
    try:
        active_alias = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)
        if active_alias and (only_aliases is None or active_alias in only_aliases):
            _sync_active_tokens_if_needed(rt, active_alias)

        targets, _ = _select_accounts_for_bulk(rt, include_cooldown=False)
        if only_aliases is not None:
            targets = [item for item in targets if item[0]["alias"] in only_aliases]
        if not targets:
            return 0

        checker_fn = rt.check_account_fn or check_account_http
        cfg_now = rt.settings_store.load()
        auto_swap_enabled = cfg_now.auto_swap_proxy_on_check_error
        auto_refresh_hours = int(cfg_now.auto_refresh_tokens_before_hours)

        def _check_one(item: tuple[dict[str, Any], dict[str, Any], dict[str, Any]]) -> bool:
            acc, proxy_row, tokens = item
            acc_path = rt.settings.accounts_dir / acc["alias"]
            active_proxy_row = proxy_row
            try:
                res = checker_fn(
                    tokens,
                    active_proxy_row["raw_url"],
                    probe_jail=False,
                    account_dir=acc_path,
                    codex_cli_bin=rt.settings.codex_cli_bin,
                    proxy_timezone=active_proxy_row.get("timezone"),
                )
                if auto_swap_enabled and _is_usage_proxy_error(res):
                    # Retry once on the same 1:1:1 proxy before swapping to avoid geo-jumping on transient blips
                    time.sleep(1.0)
                    retry_res = checker_fn(
                        tokens,
                        active_proxy_row["raw_url"],
                        probe_jail=False,
                        account_dir=acc_path,
                        codex_cli_bin=rt.settings.codex_cli_bin,
                        proxy_timezone=active_proxy_row.get("timezone"),
                    )
                    if not _is_usage_proxy_error(retry_res):
                        res = retry_res
                    else:
                        swapped_res, swap_info = _try_auto_swap_proxy_for_usage_error(
                            rt,
                            acc,
                            tokens,
                            checker_fn,
                            old_proxy_id=acc.get("proxy_id"),
                            old_reason=retry_res.raw_error or res.raw_error or "usage_proxy_error",
                            mark_old_dead=True,
                            max_candidates=3,
                        )
                        if swapped_res is not None and swap_info is not None:
                            res = swapped_res
                            new_pid = swap_info.get("new_proxy_id")
                            if new_pid:
                                fresh_p = rt.db.get_proxy(int(new_pid))
                                if fresh_p:
                                    active_proxy_row = fresh_p

                # Preventive keep-alive token refresh: OpenAI invalidates idle refresh_tokens
                # around day 7-8 even when JWT exp is 10 days (240h). Rotate early (~day 5)
                # via the account's 1:1:1 proxy so background pool accounts stay alive.
                if auto_refresh_hours > 0 and tokens.get("refresh_token"):
                    if (
                        res.status == "healthy"
                        and res.token_hours_left is not None
                        and res.token_hours_left < auto_refresh_hours
                    ):
                        _try_refresh_account_tokens(
                            rt,
                            acc["alias"],
                            acc,
                            active_proxy_row,
                            acc_path,
                            reason="auto_refresh",
                            only_if_hours_left_below=float(auto_refresh_hours),
                        )
                    elif res.status == "session_expired" and acc.get("status") != "session_expired":
                        # Try refreshing only once on transition into session_expired (never spam every 3m)
                        new_toks, _, did_ref = _try_refresh_account_tokens(
                            rt,
                            acc["alias"],
                            acc,
                            active_proxy_row,
                            acc_path,
                            reason="auto_refresh_expired",
                        )
                        if did_ref and new_toks:
                            res = checker_fn(
                                new_toks,
                                active_proxy_row["raw_url"],
                                probe_jail=False,
                                account_dir=acc_path,
                                codex_cli_bin=rt.settings.codex_cli_bin,
                                proxy_timezone=active_proxy_row.get("timezone"),
                            )

                updates = _quota_updates_from_result(res)
                if res.status == "session_expired":
                    updates["status"] = "session_expired"
                elif res.status == "healthy" and acc.get("status") == "session_expired":
                    updates["status"] = "codex_ready"
                if updates:
                    rt.db.update_account(acc["alias"], **updates)
                return True
            except Exception:
                return False

        checked = 0
        workers = max(1, min(5, len(targets)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="codex-autocheck") as pool:
            futs = [pool.submit(_check_one, item) for item in targets]
            for fut in as_completed(futs):
                if fut.result():
                    checked += 1

        now_wall = time.time()
        if only_aliases is None:
            rt.last_quota_refresh_wall = now_wall
            rt.last_active_refresh_wall = now_wall
        else:
            rt.last_active_refresh_wall = now_wall

        if checked > 0:
            rt.jobs.broadcast("overview_changed", {"source": "auto_check", "checked": checked})
        return checked
    finally:
        with rt.quota_refresh_lock:
            rt.quota_refresh_in_flight = False


def _find_reset_expired_aliases(rt: AppRuntime, now_utc: datetime | None = None) -> set[str]:
    """Return non-cooldown aliases whose 5h/weekly reset timestamp has passed since last quota_checked_at."""
    now = now_utc or datetime.now(timezone.utc)
    due: set[str] = set()
    for acc in rt.db.list_accounts():
        if acc.get("status") in ("deactivated", "cooldown", "jailed_403"):
            continue
        if rt.db.is_in_cooldown(acc)[0]:
            continue
        checked_dt = _parse_iso(acc.get("quota_checked_at"))
        for reset_field in ("quota_5h_reset_at", "quota_weekly_reset_at"):
            reset_dt = _parse_iso(acc.get(reset_field))
            if reset_dt is None or reset_dt > now:
                continue
            if checked_dt is None or checked_dt < reset_dt:
                due.add(str(acc["alias"]))
                break
    return due


def _latest_real_jail_probe_dt(db: VaultDB) -> datetime | None:
    for ev in db.list_events(limit=200):
        if ev.get("event_type") != "check":
            continue
        raw = ev.get("details_json")
        if not raw:
            continue
        try:
            details = json.loads(raw)
        except Exception:
            continue
        if not isinstance(details, dict):
            continue
        if details.get("probe_attempts", 0) and details.get("jail_probe_status") not in _NON_PROBE_JAIL_STATUSES:
            return _parse_iso(ev.get("created_at"))
    return None


async def _auto_check_loop(rt: AppRuntime) -> None:
    # Run an initial read-only quota refresh shortly after startup so limits are fresh right away.
    try:
        await asyncio.sleep(3.0)
    except asyncio.CancelledError:
        return

    last_run_monotonic = 0.0
    last_run_wall = 0.0
    last_active_run_monotonic = 0.0
    last_active_run_wall = 0.0
    last_traffic_requests = 0
    last_reset_recheck_by_alias: dict[str, float] = {}
    last_jail_run_monotonic = 0.0
    while True:
        cfg = rt.settings_store.load()
        interval_sec = max(60, int(cfg.auto_check_interval_min) * 60)
        now_m = time.monotonic()
        now_wall = time.time()
        # On macOS time.monotonic() pauses while the laptop sleeps, so also track
        # wall-clock elapsed time to trigger an immediate refresh right after wake.
        full_elapsed = max(
            now_m - last_run_monotonic if last_run_monotonic > 0 else float(interval_sec),
            now_wall - max(last_run_wall, rt.last_quota_refresh_wall),
        )
        did_full_refresh = False
        if cfg.auto_check_enabled and (last_run_monotonic == 0.0 or full_elapsed >= interval_sec):
            last_run_monotonic = now_m
            last_run_wall = now_wall
            last_active_run_monotonic = now_m
            last_active_run_wall = now_wall
            did_full_refresh = True
            try:
                await asyncio.to_thread(_run_read_only_auto_check_once, rt)
            except Exception:
                pass
            last_traffic_requests = _total_proxy_and_gateway_requests(rt)

        if cfg.auto_check_enabled and not did_full_refresh:
            # 1) Immediate recheck for any non-cooldown account whose 5h/weekly reset_at has passed
            due_reset = _find_reset_expired_aliases(rt)
            ready_reset = {
                a for a in due_reset if (now_wall - last_reset_recheck_by_alias.get(a, 0.0)) >= RESET_RECHECK_COOLDOWN_SEC
            }
            if ready_reset:
                for a in ready_reset:
                    last_reset_recheck_by_alias[a] = now_wall
                try:
                    await asyncio.to_thread(_run_read_only_auto_check_once, rt, only_aliases=ready_reset)
                except Exception:
                    pass

            # 2) Faster read-only quota refresh for active & gateway-used accounts (45s idle / 15s on traffic)
            active_alias = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)
            cur_reqs = _total_proxy_and_gateway_requests(rt)
            had_traffic = cur_reqs > last_traffic_requests
            fast_aliases: set[str] = set()
            if active_alias:
                fast_aliases.add(active_alias)
            if had_traffic:
                fast_aliases.update(_recent_gateway_aliases(rt))
            fast_aliases -= ready_reset

            if fast_aliases:
                active_interval = (
                    ACTIVE_QUOTA_REFRESH_TRAFFIC_SEC if had_traffic else ACTIVE_QUOTA_REFRESH_IDLE_SEC
                )
                active_elapsed = max(
                    now_m - last_active_run_monotonic,
                    now_wall - max(last_active_run_wall, rt.last_active_refresh_wall),
                )
                if active_elapsed >= active_interval:
                    last_active_run_monotonic = now_m
                    last_active_run_wall = now_wall
                    last_traffic_requests = cur_reqs
                    try:
                        await asyncio.to_thread(_run_read_only_auto_check_once, rt, only_aliases=fast_aliases)
                    except Exception:
                        pass

        # Periodic jail probe every N hours (persisted via latest DB probe event so restarts don't spam)
        if cfg.auto_jail_check_enabled:
            jail_interval_sec = max(3600, int(cfg.auto_jail_check_interval_hours) * 3600)
            should_run_jail = False
            if last_jail_run_monotonic == 0.0:
                latest_dt = _latest_real_jail_probe_dt(rt.db)
                if latest_dt is None or (datetime.now(timezone.utc) - latest_dt).total_seconds() >= jail_interval_sec:
                    should_run_jail = True
                else:
                    # Wait remaining time from the persisted last probe
                    elapsed = max(0.0, (datetime.now(timezone.utc) - latest_dt).total_seconds())
                    last_jail_run_monotonic = now_m - elapsed
            elif (now_m - last_jail_run_monotonic) >= jail_interval_sec:
                should_run_jail = True

            if should_run_jail:
                last_jail_run_monotonic = now_m
                try:
                    rt.jobs.submit(
                        "probe-jail-all",
                        "all",
                        lambda ctx: _execute_bulk_jail_probe_job(rt, BulkJailProbeRequest(), ctx),
                        initial_message="Плановая проверка аккаунтов на capacity jail...",
                        exclusive_target=True,
                    )
                except JobConflictError:
                    pass
                except Exception:
                    pass

        # Poll config every 5s so interval/toggle changes in Settings take effect immediately.
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            return


def _create_account_record(
    rt: AppRuntime,
    *,
    alias: str,
    email: str,
    password: str,
    totp: str | None = None,
    proxy: str | None = None,
    auto_proxy: bool = True,
    profile_id: str | None = None,
    no_create_profile: bool = False,
    notes: str | None = None,
    purchase_info: str | None = None,
    auto_switch_enabled: bool = True,
    mode: str = "normal",
) -> tuple[dict[str, Any], str | None]:
    bl_entry = rt.db.get_blacklist_entry(email)
    if bl_entry is not None:
        raise ValueError(f"Email '{email}' в чёрном списке ({bl_entry['reason']})")
    if rt.db.get_account(alias) is not None:
        raise ValueError(f"Алиас '{alias}' уже существует")
    existing_email = rt.db.get_account_by_email(email)
    if existing_email is not None:
        raise ValueError(f"Email '{email}' уже привязан к '{existing_email['alias']}'")

    warning: str | None = None
    proxy_row: dict[str, Any] | None = None

    if proxy:
        raw = proxy.strip()
        if raw.isdigit():
            proxy_row = rt.db.get_proxy(int(raw))
            if not proxy_row:
                raise ValueError(f"Прокси id={raw} не найдена")
        else:
            parsed = parse_proxy(raw)
            existing = rt.db.get_proxy_by_url(parsed.raw_url)
            if existing:
                proxy_row = existing
            else:
                pid = rt.db.upsert_proxy(
                    raw_url=parsed.raw_url,
                    host=parsed.host,
                    port=parsed.port,
                    username=parsed.username,
                    password=parsed.password,
                )
                proxy_row = rt.db.get_proxy(pid)
        assert proxy_row is not None
        if proxy_row.get("assigned_alias"):
            raise ValueError(f"Прокси id={proxy_row['id']} уже занята '{proxy_row['assigned_alias']}'")
        if proxy_row.get("verdict") in ("dead", "burned"):
            raise ValueError(f"Прокси id={proxy_row['id']} имеет статус '{proxy_row['verdict']}'")
        if proxy_row.get("verdict") == "warn":
            warning = "Выбрана датацентровая прокси (verdict=warn)."
    elif auto_proxy:
        proxy_row = rt.db.pick_best_free_proxy()
        if not proxy_row:
            raise ValueError("Нет свободных прокси со статусом good/warn. Сначала просканируйте пул прокси.")
        if proxy_row.get("verdict") == "warn":
            warning = "Выбрана датацентровая прокси (verdict=warn)."

    norm_totp = extract_secret(totp) if totp else None
    resolved_profile_id = profile_id
    if not resolved_profile_id and not no_create_profile and proxy_row is not None:
        with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
            resolved_profile_id = drv.create_profile(alias, _parsed_from_row(proxy_row), group="codex")

    note_final = notes.strip() if isinstance(notes, str) and notes.strip() else None
    if mode == "new_account":
        tag = "[new_account: перепривязка после 24ч]"
        note_final = f"{note_final} {tag}".strip() if note_final else tag
    purchase_final = purchase_info.strip() if isinstance(purchase_info, str) and purchase_info.strip() else None

    acc_id = rt.db.create_account(
        alias=alias,
        email=email.strip(),
        password=password,
        proxy_id=proxy_row["id"] if proxy_row else None,
        totp_secret=norm_totp,
        aliasmode_profile_id=resolved_profile_id,
        notes=note_final,
        purchase_info=purchase_final,
        auto_switch_enabled=auto_switch_enabled,
    )
    account_dir(rt.settings, alias)
    rt.db.log_event(acc_id, "account_add", "ok", {"proxy_id": proxy_row["id"] if proxy_row else None, "mode": mode})
    acc = rt.db.get_account(alias)
    assert acc is not None
    return acc, warning


def _compute_escalated_cooldown_hours(
    db: VaultDB,
    account_id: int,
    base_hours: int | None = None,
    *,
    steps: list[int] | tuple[int, ...] | None = None,
) -> int:
    return compute_escalated_cooldown_hours(db, account_id, base_hours=base_hours, steps=steps)


def _has_fresh_access_token(acc: dict[str, Any], acc_path: Path, *, min_remaining_sec: int = 300) -> bool:
    """Return True if account is not session_expired and has a locally stored unexpired access_token."""
    if str(acc.get("status") or "") == "session_expired":
        return False
    auth_doc = load_codex_auth_file(acc_path)
    if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
        return False
    access_token = auth_doc["tokens"].get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        return False
    exp_dt = decode_jwt_exp(access_token)
    if exp_dt is not None:
        if exp_dt <= datetime.now(timezone.utc) + timedelta(seconds=min_remaining_sec):
            return False
    return True


def _run_baseline_reference_checks(
    rt: AppRuntime,
    *,
    exclude_alias: str,
    model: str,
    checker_fn: Any,
    ctx: JobContext,
    max_refs: int = 2,
) -> list[dict[str, Any]]:
    """Run 1 lightweight HTTP probe on up to 2 healthy non-post-jail pool accounts (1:1:1 proxies)."""
    now_utc = datetime.now(timezone.utc)
    proxies_by_id = {int(p["id"]): p for p in rt.db.list_proxies()}
    candidates: list[tuple[tuple[float, float, str], dict[str, Any], dict[str, Any], dict[str, Any], Path]] = []

    for other in rt.db.list_accounts():
        other_alias = str(other["alias"])
        if other_alias == exclude_alias:
            continue
        if str(other.get("status") or "") != "codex_ready":
            continue
        if int(other.get("post_jail") or 0):
            continue
        if rt.db.is_in_cooldown(other)[0]:
            continue
        pid = other.get("proxy_id")
        if not pid:
            continue
        prow = proxies_by_id.get(int(pid))
        if not prow or prow.get("verdict") in ("dead", "burned"):
            continue
        q5 = float(other.get("quota_5h_used_pct") or 0.0)
        qw = float(other.get("quota_weekly_used_pct") or 0.0)
        if q5 >= 90.0 or qw >= 95.0:
            continue
        ref_path = account_dir(rt.settings, other_alias)
        auth_doc = load_codex_auth_file(ref_path)
        if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
            continue
        toks = dict(auth_doc["tokens"])
        access_tok = toks.get("access_token")
        if not isinstance(access_tok, str) or not access_tok.strip():
            continue
        exp_dt = decode_jwt_exp(access_tok)
        if exp_dt is not None and exp_dt <= now_utc + timedelta(seconds=60):
            continue
        candidates.append(((q5, qw, other_alias), other, prow, toks, ref_path))

    candidates.sort(key=lambda item: item[0])
    chosen = candidates[:max_refs]
    if not chosen:
        return []

    ctx.set_progress(52, f"Сравнение с базлайном пула ({len(chosen)} здоровых акк.)...")
    ref_results: list[dict[str, Any]] = []
    for _, other, prow, toks, ref_path in chosen:
        ref_alias = str(other["alias"])
        try:
            r_res = checker_fn(
                toks,
                prow["raw_url"],
                probe_jail=True,
                probe_via="http",
                model=model,
                reasoning="low",
                probe_count=1,
                account_dir=ref_path,
                codex_cli_bin=rt.settings.codex_cli_bin,
                proxy_timezone=prow.get("timezone"),
            )
            q_upd = _quota_updates_from_result(r_res)
            if q_upd:
                rt.db.update_account(ref_alias, **q_upd)
            ref_results.append(
                {
                    "alias": ref_alias,
                    "status": r_res.status,
                    "jail_probe_status": r_res.jail_probe_status,
                    "probe_latency_ms": r_res.probe_latency_ms,
                    "probe_queue_waits_ms": list(getattr(r_res, "probe_queue_waits_ms", None) or []),
                    "raw_error": r_res.raw_error,
                }
            )
        except Exception as exc:
            ref_results.append(
                {
                    "alias": ref_alias,
                    "status": "error",
                    "jail_probe_status": "error",
                    "probe_latency_ms": None,
                    "probe_queue_waits_ms": [],
                    "raw_error": str(exc)[:200],
                }
            )
    return ref_results


def _execute_account_check_job(
    rt: AppRuntime,
    alias: str,
    req: AccountActionRequest,
    *,
    probe_jail: bool,
    ctx: JobContext,
) -> dict[str, Any]:
    acc = rt.db.get_account(alias)
    if not acc:
        return {"ok": False, "status": "error", "message": f"Аккаунт '{alias}' не найден"}
    if not req.force:
        in_cd, until = rt.db.is_in_cooldown(acc)
        if in_cd:
            return {
                "ok": False,
                "status": "error",
                "message": f"Аккаунт '{alias}' в cooldown до {until} (передайте force=true)",
            }
    if not acc.get("proxy_id"):
        return {"ok": False, "status": "error", "message": f"У '{alias}' нет прокси (fail-closed)"}
    proxy_row = rt.db.get_proxy(acc["proxy_id"])
    assert proxy_row is not None

    acc_path = account_dir(rt.settings, alias)
    auth_doc = load_codex_auth_file(acc_path)
    if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
        return {"ok": False, "status": "error", "message": f"Нет codex_auth.json для '{alias}'"}

    tokens = dict(auth_doc["tokens"])
    refreshed = False
    if req.refresh:
        ctx.log("Обновление OAuth-токенов через refresh_token...")
        ref_tok = tokens.get("refresh_token")
        if not ref_tok:
            return {"ok": False, "status": "error", "message": "Нет refresh_token"}
        try:
            new_tokens = refresh_oauth_tokens(str(ref_tok), proxy_row["raw_url"])
        except OAuthError as exc:
            rt.db.update_account(alias, status="session_expired")
            return {"ok": False, "status": "error", "message": f"Ошибка рефреша OAuth: {exc}"}
        save_codex_auth_files(acc_path, new_tokens)
        exp_dt = decode_jwt_exp(new_tokens.get("access_token"))
        if exp_dt:
            rt.db.update_account(alias, token_expires_at=exp_dt.isoformat())
        tokens = new_tokens
        refreshed = True

    ctx.set_progress(30, f"Запрос к OpenAI ({'probe-jail' if probe_jail else 'wham/usage'})...")
    checker_fn = rt.check_account_fn or check_account_http
    res = checker_fn(
        tokens,
        proxy_row["raw_url"],
        probe_jail=probe_jail,
        probe_via=req.via,
        model=req.model,
        reasoning=req.reasoning,
        probe_count=req.probe_count,
        account_dir=acc_path,
        codex_cli_bin=rt.settings.codex_cli_bin,
        proxy_timezone=proxy_row.get("timezone"),
    )

    updates = _quota_updates_from_result(res)
    if res.tokens_refreshed_by_cli and res.refreshed_token_expires_at:
        updates["token_expires_at"] = res.refreshed_token_expires_at
        refreshed = True

    effective_status = res.status
    effective_retry_after = res.retry_after_sec
    diagnosis: str | None = None
    reserve_checks: list[dict[str, Any]] = []
    baseline_checks: list[dict[str, Any]] = []
    baseline_summary: dict[str, Any] | None = None
    swap_aliasmode_updated: bool | None = None
    swap_warning: str | None = None

    if (
        not probe_jail
        and _is_usage_proxy_error(res)
        and (req.auto_swap_proxy or rt.settings_store.load().auto_swap_proxy_on_check_error)
    ):
        ctx.set_progress(60, f"Прокси id={acc['proxy_id']} не отвечает ({res.raw_error}), подбираю свободную...")
        swapped_res, swap_info = _try_auto_swap_proxy_for_usage_error(
            rt,
            acc,
            tokens,
            checker_fn,
            old_proxy_id=acc.get("proxy_id"),
            old_reason=res.raw_error or "usage_proxy_error",
            mark_old_dead=True,
            max_candidates=3,
            ctx=ctx,
        )
        if swapped_res is not None and swap_info is not None:
            res = swapped_res
            updates = _quota_updates_from_result(res)
            effective_status = res.status
            effective_retry_after = res.retry_after_sec
            diagnosis = "proxy_issue"
            swap_aliasmode_updated = swap_info["aliasmode_updated"]
            swap_warning = swap_info["warning"]
            ctx.log(
                f"Автозамена прокси при сбое чека: id={swap_info['old_proxy_id']} (dead) → id={swap_info['new_proxy_id']}"
            )

    has_capacity_or_throttle = (
        res.status == "jailed_403"
        or res.jail_probe_status == "throttled_suspect"
        or is_capacity_overload_error(res.raw_error)
    )
    if probe_jail and has_capacity_or_throttle:
        baseline_checks = _run_baseline_reference_checks(
            rt,
            exclude_alias=alias,
            model=req.model,
            checker_fn=checker_fn,
            ctx=ctx,
            max_refs=2,
        )
        baseline_summary = evaluate_baseline_comparison(res, baseline_checks)
        if baseline_summary["verdict"] == "global_overload":
            diagnosis = "openai_global_overload"
            effective_status = "cooldown"
            ctx.log(
                f"Базлайн пула ({baseline_summary['overloaded_ref_count']}/{baseline_summary['ref_count']} "
                f"здоровых акк. тоже перегружены): общий лаг OpenAI → пауза {GLOBAL_OVERLOAD_COOLDOWN_MINUTES} мин без джейла"
            )

    if (
        probe_jail
        and diagnosis != "openai_global_overload"
        and req.verify_reserve > 0
        and (res.status in ("jailed_403", "error") or res.jail_probe_status == "throttled_suspect")
    ):
        ctx.set_progress(65, "Проверка на резервном прокси (отделяем proxy_issue от джейла)...")
        latest_doc = load_codex_auth_file(acc_path)
        if latest_doc and isinstance(latest_doc.get("tokens"), dict):
            tokens = dict(latest_doc["tokens"])

        candidates = [
            p
            for p in rt.db.list_proxies(free_only=True)
            if p.get("verdict") in ("good", "warn") and p["id"] != acc["proxy_id"]
        ][: req.verify_reserve]
        if not candidates:
            diagnosis = "no_free_reserve_proxies"
        else:
            for rp in candidates:
                r_res = checker_fn(
                    tokens,
                    rp["raw_url"],
                    probe_jail=True,
                    probe_via=req.via,
                    model=req.model,
                    reasoning=req.reasoning,
                    probe_count=req.probe_count,
                    account_dir=acc_path,
                    codex_cli_bin=rt.settings.codex_cli_bin,
                    proxy_timezone=rp.get("timezone"),
                )
                if r_res.tokens_refreshed_by_cli:
                    refreshed = True
                    if r_res.refreshed_token_expires_at:
                        updates["token_expires_at"] = r_res.refreshed_token_expires_at
                    latest_doc = load_codex_auth_file(acc_path)
                    if latest_doc and isinstance(latest_doc.get("tokens"), dict):
                        tokens = dict(latest_doc["tokens"])
                for k, v in _quota_updates_from_result(r_res).items():
                    if k not in updates:
                        updates[k] = v

                masked_rp = _mask_proxy_row(rp)
                reserve_checks.append(
                    {
                        "proxy_id": rp["id"],
                        "proxy": masked_rp["proxy"],
                        "status": r_res.status,
                        "jail_probe_status": r_res.jail_probe_status,
                        "probe_latency_ms": r_res.probe_latency_ms,
                        "retry_after_sec": r_res.retry_after_sec,
                    }
                )
                reserve_throttled = r_res.jail_probe_status == "throttled_suspect" or (
                    r_res.probe_latency_ms is not None and r_res.probe_latency_ms >= THROTTLE_LATENCY_MS
                )
                if r_res.status == "healthy" and not reserve_throttled:
                    break

            clean_winners = [
                c
                for c in reserve_checks
                if c["status"] == "healthy"
                and c.get("jail_probe_status") != "throttled_suspect"
                and not (c.get("probe_latency_ms") is not None and c["probe_latency_ms"] >= THROTTLE_LATENCY_MS)
            ]
            throttled_reserve_hits = [
                c
                for c in reserve_checks
                if c["status"] == "healthy"
                and (
                    c.get("jail_probe_status") == "throttled_suspect"
                    or (c.get("probe_latency_ms") is not None and c["probe_latency_ms"] >= THROTTLE_LATENCY_MS)
                )
            ]

            if clean_winners:
                diagnosis = "proxy_issue"
                effective_status = "healthy"
                if req.auto_swap_proxy and not is_capacity_overload_error(res.raw_error):
                    winner = clean_winners[0]
                    old_pid = acc["proxy_id"]
                    new_pid = winner["proxy_id"]
                    rt.db.set_account_proxy(alias, new_pid)
                    rt.db.set_proxy_verdict(old_pid, "burned", "proxy_blocked_codex")
                    ctx.log(f"Автозамена прокси: id={old_pid} (burned) → id={new_pid}")
                    new_prow = rt.db.get_proxy(new_pid)
                    if new_prow and acc.get("aliasmode_profile_id"):
                        try:
                            with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                                drv.update_profile_proxy(acc["aliasmode_profile_id"], _parsed_from_row(new_prow))
                            swap_aliasmode_updated = True
                        except AliasModeError as exc:
                            swap_aliasmode_updated = False
                            swap_warning = (
                                f"Прокси перевешена в vault.db на id={new_pid}, но AliasMode-профиль "
                                f"({acc['aliasmode_profile_id']}) не обновился: {exc}"
                            )
                            ctx.log(f"Предупреждение: {swap_warning}")
                    if rt.router and rt.router.status().get("active_alias") == alias and new_prow:
                        rt.router.set_upstream(
                            _parsed_from_row(new_prow),
                            alias=alias,
                            country=new_prow.get("country"),
                            exit_ip=new_prow.get("exit_ip"),
                            verdict=new_prow.get("verdict"),
                        )
            elif any(c["status"] == "jailed_403" for c in reserve_checks):
                diagnosis = "account_capacity_jail"
                effective_status = "jailed_403"
                for c in reserve_checks:
                    if c.get("retry_after_sec") and not effective_retry_after:
                        effective_retry_after = c["retry_after_sec"]
            elif throttled_reserve_hits and (
                res.status == "jailed_403" or is_capacity_overload_error(res.raw_error)
            ):
                diagnosis = "account_capacity_jail"
                effective_status = "jailed_403"
            elif throttled_reserve_hits and res.jail_probe_status == "throttled_suspect":
                if baseline_summary and baseline_summary["verdict"] == "mild_throttle":
                    diagnosis = "throttled_mild"
                    effective_status = "cooldown"
                else:
                    diagnosis = "account_capacity_jail"
                    effective_status = "jailed_403"
            else:
                diagnosis = "inconclusive_reserve_errors"

    # Resolve throttled_suspect when no reserve proxy proved proxy_issue and OpenAI is not globally overloaded
    if (
        effective_status == "healthy"
        and res.jail_probe_status == "throttled_suspect"
        and diagnosis in (None, "no_free_reserve_proxies")
    ):
        if baseline_summary and baseline_summary["verdict"] == "mild_throttle":
            diagnosis = "throttled_mild"
            effective_status = "cooldown"
        elif baseline_summary and baseline_summary["verdict"] == "confirmed_jail":
            diagnosis = "account_capacity_jail"
            effective_status = "jailed_403"
        else:
            proxy_lat = proxy_row.get("openai_latency_ms")
            qwaits = getattr(res, "probe_queue_waits_ms", None) or []
            server_queue_throttled = any(q >= THROTTLE_QUEUE_WAIT_MS for q in qwaits)
            if server_queue_throttled or (proxy_lat is not None and proxy_lat < 1500):
                diagnosis = "account_capacity_jail"
                effective_status = "jailed_403"
            else:
                diagnosis = "throttled_mild"
                effective_status = "cooldown"

    # Peak window is recorded strictly as informational metadata (no off-peak probation blocking).
    peak_val = getattr(res, "peak_window", None)
    peak_now = peak_val if peak_val is not None else is_openai_peak_window()

    cfg = rt.settings_store.load()
    applied_cooldown_hours: int | None = None
    applied_cooldown_minutes: int | None = None
    if effective_status == "healthy":
        updates["status"] = "codex_ready"
        updates["cooldown_until"] = None
    elif effective_status == "cooldown":
        updates["status"] = "cooldown"
        if diagnosis == "openai_global_overload":
            applied_cooldown_minutes = GLOBAL_OVERLOAD_COOLDOWN_MINUTES
            cd_seconds = GLOBAL_OVERLOAD_COOLDOWN_MINUTES * 60
        else:
            applied_cooldown_hours = MILD_THROTTLE_COOLDOWN_HOURS
            cd_seconds = MILD_THROTTLE_COOLDOWN_HOURS * 3600
        updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(seconds=cd_seconds)).isoformat()
    elif effective_status == "session_expired":
        updates["status"] = "session_expired"
    elif effective_status == "jailed_403":
        updates["status"] = "jailed_403"
        updates["post_jail"] = 1
        updates["auto_switch_enabled"] = 0
        escalated_hours = _compute_escalated_cooldown_hours(
            rt.db,
            acc["id"],
            steps=cfg.jail_cooldown_steps_hours,
        )
        cd_seconds = (
            escalated_hours * 3600
            if diagnosis == "account_capacity_jail"
            else max(
                escalated_hours * 3600,
                int(effective_retry_after) if (effective_retry_after and effective_retry_after > 60) else 0,
            )
        )
        applied_cooldown_hours = max(1, round(cd_seconds / 3600))
        updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(seconds=cd_seconds)).isoformat()

    if updates:
        rt.db.update_account(alias, **updates)

    cooldown_note = ""
    if applied_cooldown_minutes:
        cooldown_note = f" → пауза {applied_cooldown_minutes}м (общий лаг OpenAI)"
    elif applied_cooldown_hours:
        cooldown_note = (
            f" → пауза {applied_cooldown_hours}ч (мягкий троттлинг)"
            if diagnosis == "throttled_mild"
            else f" → отлёга {applied_cooldown_hours}ч"
        )

    payload = strip_secrets(
        {
            **res.to_dict(),
            "ok": effective_status == "healthy",
            "status": "ok" if effective_status == "healthy" else "error",
            "account": alias,
            "effective_status": effective_status,
            "peak_window": peak_now,
            "refreshed": refreshed,
            "diagnosis": diagnosis,
            "cooldown_hours": applied_cooldown_hours,
            "cooldown_minutes": applied_cooldown_minutes,
            "reserve_checks": reserve_checks,
            "baseline_checks": baseline_checks,
            "baseline_summary": baseline_summary,
            "aliasmode_updated": swap_aliasmode_updated,
            "warning": swap_warning,
            "message": (
                f"{alias}: {effective_status}, 5h={updates.get('quota_5h_used_pct', res.quota_5h_used_pct)}%, "
                f"weekly={updates.get('quota_weekly_used_pct', res.quota_weekly_used_pct)}%, "
                f"jail={res.jail_probe_status or '-'}"
                + cooldown_note
                + (f" ({swap_warning})" if swap_warning else "")
            ),
        }
    )
    rt.db.log_event(
        acc["id"],
        "check",
        effective_status,
        {
            **res.to_dict(),
            "peak_window": peak_now,
            "diagnosis": diagnosis,
            "cooldown_hours": applied_cooldown_hours,
            "cooldown_minutes": applied_cooldown_minutes,
            "baseline_summary": baseline_summary,
            "aliasmode_updated": swap_aliasmode_updated,
            "warning": swap_warning,
        },
    )
    rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "probe-jail" if probe_jail else "check"})
    return payload


def _execute_account_warmup_job(
    rt: AppRuntime,
    alias: str,
    req: AccountActionRequest,
    ctx: JobContext,
) -> dict[str, Any]:
    acc = rt.db.get_account(alias)
    if not acc:
        return {"ok": False, "status": "error", "message": f"Аккаунт '{alias}' не найден"}
    if not req.force:
        in_cd, until = rt.db.is_in_cooldown(acc)
        if in_cd or acc.get("status") in ("cooldown", "jailed_403"):
            return {
                "ok": False,
                "status": "error",
                "message": f"Аккаунт '{alias}' в cooldown/jail (до {until or 'снятия'})",
            }
    if not acc.get("proxy_id"):
        return {"ok": False, "status": "error", "message": f"У '{alias}' нет прокси (fail-closed)"}
    proxy_row = rt.db.get_proxy(acc["proxy_id"])
    if not proxy_row or proxy_row.get("verdict") in ("dead", "burned"):
        return {"ok": False, "status": "error", "message": f"Прокси для '{alias}' недоступна"}

    acc_path = account_dir(rt.settings, alias)
    auth_doc = load_codex_auth_file(acc_path)
    if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
        return {"ok": False, "status": "error", "message": f"Нет codex_auth.json для '{alias}'"}

    ctx.set_progress(30, f"Запуск 5h окна для {alias} через его прокси...")
    warmup_fn = rt.warmup_account_fn or warmup_account_http
    res = warmup_fn(
        dict(auth_doc["tokens"]),
        proxy_row["raw_url"],
        only_idle=bool(req.only_idle),
        model=req.model,
        reasoning=req.reasoning if req.reasoning else "low",
    )

    updates = _quota_updates_from_result(res)
    warmup_effective_status = res.status
    cfg = rt.settings_store.load()
    if res.status == "healthy" and res.jail_probe_status == "throttled_suspect":
        warmup_effective_status = "jailed_403"
        updates["status"] = "jailed_403"
        updates["post_jail"] = 1
        updates["auto_switch_enabled"] = 0
        cd_hours = _compute_escalated_cooldown_hours(rt.db, acc["id"], steps=cfg.jail_cooldown_steps_hours)
        updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(hours=cd_hours)).isoformat()
    elif res.status == "healthy":
        updates["status"] = "codex_ready"
        updates["cooldown_until"] = None
    elif res.status == "session_expired":
        updates["status"] = "session_expired"
    elif res.status == "jailed_403":
        updates["status"] = "jailed_403"
        updates["post_jail"] = 1
        updates["auto_switch_enabled"] = 0
        cd_hours = _compute_escalated_cooldown_hours(rt.db, acc["id"], steps=cfg.jail_cooldown_steps_hours)
        cd_seconds = max(cd_hours * 3600, res.retry_after_sec if (res.retry_after_sec and res.retry_after_sec > 60) else 0)
        updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(seconds=cd_seconds)).isoformat()

    if updates:
        rt.db.update_account(alias, **updates)

    rt.db.log_event(acc["id"], "warmup", warmup_effective_status, res.to_dict())
    rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "warmup"})

    label = (
        "окно 5h уже активно"
        if res.jail_probe_status == "already_active"
        else ("подозрение на capacity jail (троттлинг)" if warmup_effective_status == "jailed_403" else ("окно 5h запущено" if res.status == "healthy" else res.status))
    )
    return strip_secrets(
        {
            **res.to_dict(),
            "ok": warmup_effective_status == "healthy",
            "status": "ok" if warmup_effective_status == "healthy" else "error",
            "effective_status": warmup_effective_status,
            "account": alias,
            "message": f"{alias}: {label} (5h={res.quota_5h_used_pct}%, weekly={res.quota_weekly_used_pct}%)",
        }
    )


def _select_accounts_for_bulk(
    rt: AppRuntime,
    *,
    include_cooldown: bool,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]], dict[str, int]]:
    targets: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    skipped = {"cooldown": 0, "deactivated": 0, "no_proxy": 0, "no_auth": 0}
    for acc in rt.db.list_accounts():
        if acc.get("status") == "deactivated":
            skipped["deactivated"] += 1
            continue
        in_cd, _ = rt.db.is_in_cooldown(acc)
        if not include_cooldown and (in_cd or acc.get("status") in ("cooldown", "jailed_403")):
            skipped["cooldown"] += 1
            continue
        if not acc.get("proxy_id"):
            skipped["no_proxy"] += 1
            continue
        proxy_row = rt.db.get_proxy(acc["proxy_id"])
        if not proxy_row or proxy_row.get("verdict") in ("dead", "burned"):
            skipped["no_proxy"] += 1
            continue
        acc_path = rt.settings.accounts_dir / acc["alias"]
        auth_doc = load_codex_auth_file(acc_path)
        if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
            skipped["no_auth"] += 1
            continue
        targets.append((acc, proxy_row, dict(auth_doc["tokens"])))
    return targets, skipped


def _execute_auto_proxy_job(
    rt: AppRuntime,
    alias: str,
    ctx: JobContext,
) -> dict[str, Any]:
    acc = rt.db.get_account(alias)
    if not acc:
        return {"ok": False, "status": "error", "message": f"Аккаунт '{alias}' не найден"}

    old_pid = acc.get("proxy_id")
    acc_path = account_dir(rt.settings, alias)
    auth_doc = load_codex_auth_file(acc_path)
    tokens = dict(auth_doc["tokens"]) if auth_doc and isinstance(auth_doc.get("tokens"), dict) else None
    checker_fn = rt.check_account_fn or check_account_http

    ctx.set_progress(25, f"Подбираю свободную прокси из пула для {alias}...")
    if tokens:
        swapped_res, swap_info = _try_auto_swap_proxy_for_usage_error(
            rt,
            acc,
            tokens,
            checker_fn,
            old_proxy_id=old_pid,
            old_reason="manual_auto_proxy_swap",
            mark_old_dead=False,
            max_candidates=5,
            ctx=ctx,
        )
        if swapped_res is None or swap_info is None:
            return {
                "ok": False,
                "status": "error",
                "account": alias,
                "message": f"Не удалось подобрать рабочую свободную прокси из пула для {alias}.",
            }
        updates = _quota_updates_from_result(swapped_res)
        if swapped_res.status == "session_expired":
            updates["status"] = "session_expired"
        elif swapped_res.status == "healthy" and acc.get("status") in ("new", "logged_in", "session_expired"):
            updates["status"] = "codex_ready"
        if updates:
            rt.db.update_account(alias, **updates)
        rt.db.log_event(acc["id"], "check", swapped_res.status, swapped_res.to_dict())
        rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "auto-proxy"})
        np = swap_info["new_proxy"]
        return {
            "ok": True,
            "status": "ok",
            "account": alias,
            "proxy": np,
            "aliasmode_updated": swap_info["aliasmode_updated"],
            "warning": swap_info["warning"],
            "quota_5h_used_pct": swapped_res.quota_5h_used_pct,
            "quota_weekly_used_pct": swapped_res.quota_weekly_used_pct,
            "message": (
                f"{alias}: прокси заменена на {np.get('country') or '??'} {np.get('host')}:{np.get('port')} "
                f"(id={np['id']}), квоты обновлены (5h={swapped_res.quota_5h_used_pct}%, "
                f"weekly={swapped_res.quota_weekly_used_pct}%)"
                + (f" — {swap_info['warning']}" if swap_info.get("warning") else "")
            ),
        }

    with rt.proxy_swap_lock:
        cands = _sorted_free_proxy_candidates(rt, exclude_proxy_id=old_pid, limit=1)
        if not cands:
            return {
                "ok": False,
                "status": "error",
                "account": alias,
                "message": "В пуле нет свободных рабочих прокси (good/warn).",
            }
        cand = cands[0]
        aliasmode_updated, warning = _apply_account_proxy_swap(
            rt,
            acc,
            cand,
            old_proxy_id=old_pid,
            mark_old_dead=False,
            old_reason="manual_auto_proxy_swap",
        )
    rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "auto-proxy"})
    np = _mask_proxy_row(cand)
    return {
        "ok": True,
        "status": "ok",
        "account": alias,
        "proxy": np,
        "aliasmode_updated": aliasmode_updated,
        "warning": warning,
        "message": f"{alias}: назначена свободная прокси {np.get('country') or '??'} {np.get('host')}:{np.get('port')} (id={np['id']})",
    }


def _execute_bulk_quota_check_job(
    rt: AppRuntime,
    req: BulkQuotaCheckRequest,
    ctx: JobContext,
) -> dict[str, Any]:
    targets, skipped = _select_accounts_for_bulk(rt, include_cooldown=req.include_cooldown)
    if not targets:
        return {
            "ok": True,
            "status": "ok",
            "checked": 0,
            "errors": 0,
            "skipped": skipped,
            "message": f"Нет доступных аккаунтов для проверки квот (в cooldown: {skipped['cooldown']})",
        }

    total = len(targets)
    ctx.log(f"Обновление лимитов для {total} аккаунтов (каждый через свою прокси)...")
    checker_fn = rt.check_account_fn or check_account_http
    auto_swap_enabled = rt.settings_store.load().auto_swap_proxy_on_check_error

    def _run_one(item: tuple[dict[str, Any], dict[str, Any], dict[str, Any]]) -> tuple[dict[str, Any], CheckResult | None, str | None, dict[str, Any] | None]:
        acc, proxy_row, tokens = item
        acc_path = rt.settings.accounts_dir / acc["alias"]
        try:
            res = checker_fn(
                tokens,
                proxy_row["raw_url"],
                probe_jail=False,
                account_dir=acc_path,
                codex_cli_bin=rt.settings.codex_cli_bin,
                proxy_timezone=proxy_row.get("timezone"),
            )
            swap_info: dict[str, Any] | None = None
            if auto_swap_enabled and _is_usage_proxy_error(res):
                swapped_res, s_info = _try_auto_swap_proxy_for_usage_error(
                    rt,
                    acc,
                    tokens,
                    checker_fn,
                    old_proxy_id=acc.get("proxy_id"),
                    old_reason=res.raw_error or "usage_proxy_error",
                    mark_old_dead=True,
                    max_candidates=3,
                )
                if swapped_res is not None and s_info is not None:
                    res = swapped_res
                    swap_info = s_info
            return acc, res, None, swap_info
        except Exception as exc:
            return acc, None, f"{type(exc).__name__}: {exc}", None

    ok_count = 0
    expired_count = 0
    err_count = 0
    swapped_count = 0
    done = 0
    results_summary: list[dict[str, Any]] = []

    workers = max(1, min(int(req.concurrency), total))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="codex-quota") as pool:
        futs = [pool.submit(_run_one, item) for item in targets]
        for fut in as_completed(futs):
            acc, res, exc_msg, swap_info = fut.result()
            alias = acc["alias"]
            done += 1
            if res is None:
                err_count += 1
                ctx.log(f"{alias}: ошибка — {exc_msg}")
                results_summary.append({"alias": alias, "status": "error", "error": exc_msg})
            else:
                if swap_info:
                    swapped_count += 1
                    ctx.log(
                        f"{alias}: автозамена прокси id={swap_info['old_proxy_id']} → id={swap_info['new_proxy_id']}"
                    )
                updates = _quota_updates_from_result(res)
                if res.status == "session_expired":
                    updates["status"] = "session_expired"
                    expired_count += 1
                elif res.status == "healthy":
                    ok_count += 1
                else:
                    err_count += 1
                if updates:
                    rt.db.update_account(alias, **updates)
                rt.db.log_event(acc["id"], "check", res.status, res.to_dict())
                ctx.log(
                    f"{alias}: {res.status}, 5h={res.quota_5h_used_pct}%, weekly={res.quota_weekly_used_pct}%"
                )
                results_summary.append(
                    {
                        "alias": alias,
                        "status": res.status,
                        "quota_5h_used_pct": res.quota_5h_used_pct,
                        "quota_weekly_used_pct": res.quota_weekly_used_pct,
                        "quota_5h_reset_at": res.quota_5h_reset_at,
                        "quota_weekly_reset_at": res.quota_weekly_reset_at,
                    }
                )
            pct = int((done / total) * 90) + 5
            ctx.set_progress(pct, f"Обновлено {done}/{total} ({alias})...")

    rt.jobs.broadcast("overview_changed", {"action": "check-all-quotas", "checked": ok_count})
    skip_note = f", пропущено в cooldown: {skipped['cooldown']}" if skipped["cooldown"] else ""
    err_note = f", ошибок: {err_count}" if err_count else ""
    exp_note = f", истекли токены: {expired_count}" if expired_count else ""
    swap_note = f", заменено прокси: {swapped_count}" if swapped_count else ""
    return {
        "ok": True,
        "status": "ok",
        "total": total,
        "checked": ok_count,
        "swapped_proxies": swapped_count,
        "expired": expired_count,
        "errors": err_count,
        "skipped": skipped,
        "results": results_summary,
        "message": f"Лимиты обновлены: {ok_count}/{total}{swap_note}{exp_note}{err_note}{skip_note}",
    }


def _execute_bulk_warmup_job(
    rt: AppRuntime,
    req: BulkWarmupRequest,
    ctx: JobContext,
) -> dict[str, Any]:
    raw_targets, skipped = _select_accounts_for_bulk(rt, include_cooldown=req.include_cooldown)
    targets = [item for item in raw_targets if item[0].get("status") != "probation"]
    skipped["probation"] = len(raw_targets) - len(targets)
    if not targets:
        return {
            "ok": True,
            "status": "ok",
            "warmed": 0,
            "already_active": 0,
            "errors": 0,
            "skipped": skipped,
            "message": f"Нет готовых аккаунтов для старта 5h окна (в cooldown: {skipped['cooldown']})",
        }

    total = len(targets)
    ctx.log(
        f"Старт 5h окна для {total} аккаунтов (only_idle={req.only_idle}, каждый через свою прокси)..."
    )
    warmup_fn = rt.warmup_account_fn or warmup_account_http

    def _run_one(item: tuple[dict[str, Any], dict[str, Any], dict[str, Any]]) -> tuple[dict[str, Any], CheckResult | None, str | None]:
        acc, proxy_row, tokens = item
        try:
            res = warmup_fn(
                tokens,
                proxy_row["raw_url"],
                only_idle=req.only_idle,
                model=req.model,
                reasoning=req.reasoning,
            )
            return acc, res, None
        except Exception as exc:
            return acc, None, f"{type(exc).__name__}: {exc}"

    warmed_count = 0
    already_active_count = 0
    jailed_count = 0
    expired_count = 0
    err_count = 0
    done = 0
    results_summary: list[dict[str, Any]] = []

    workers = max(1, min(int(req.concurrency), total))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="codex-warmup") as pool:
        futs = [pool.submit(_run_one, item) for item in targets]
        for fut in as_completed(futs):
            acc, res, exc_msg = fut.result()
            alias = acc["alias"]
            done += 1
            if res is None:
                err_count += 1
                ctx.log(f"{alias}: ошибка прогрева — {exc_msg}")
                results_summary.append({"alias": alias, "status": "error", "error": exc_msg})
            else:
                updates = _quota_updates_from_result(res)
                eff_st = res.status
                if res.status == "healthy" and res.jail_probe_status == "throttled_suspect":
                    eff_st = "jailed_403"
                    jailed_count += 1
                    updates["status"] = "jailed_403"
                    updates["post_jail"] = 1
                    updates["auto_switch_enabled"] = 0
                    cd_hours = _compute_escalated_cooldown_hours(
                        rt.db,
                        acc["id"],
                        steps=rt.settings_store.load().jail_cooldown_steps_hours,
                    )
                    updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(hours=cd_hours)).isoformat()
                    ctx.log(f"{alias}: троттлинг при прогреве ({res.probe_latency_ms}ms) — переведён в jail ({cd_hours}ч)")
                elif res.status == "healthy":
                    if res.jail_probe_status == "already_active":
                        already_active_count += 1
                        ctx.log(f"{alias}: окно 5h уже активно ({res.quota_5h_used_pct}%) — пропущен")
                    else:
                        warmed_count += 1
                        ctx.log(f"{alias}: окно 5h запущено ({res.quota_5h_used_pct}%, {res.probe_latency_ms}ms)")
                elif res.status == "jailed_403":
                    jailed_count += 1
                    updates["status"] = "jailed_403"
                    updates["post_jail"] = 1
                    updates["auto_switch_enabled"] = 0
                    cd_hours = _compute_escalated_cooldown_hours(
                        rt.db,
                        acc["id"],
                        steps=rt.settings_store.load().jail_cooldown_steps_hours,
                    )
                    cd_sec = max(cd_hours * 3600, res.retry_after_sec if (res.retry_after_sec and res.retry_after_sec > 60) else 0)
                    updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(seconds=cd_sec)).isoformat()
                    ctx.log(f"{alias}: jailed_403 ({res.raw_error}) — переведён в отлёгу {cd_hours}ч")
                elif res.status == "session_expired":
                    expired_count += 1
                    updates["status"] = "session_expired"
                    ctx.log(f"{alias}: токен истёк (session_expired)")
                else:
                    err_count += 1
                    ctx.log(f"{alias}: {res.status} ({res.raw_error})")
                if updates:
                    rt.db.update_account(alias, **updates)
                rt.db.log_event(acc["id"], "warmup", eff_st, res.to_dict())
                results_summary.append(
                    {
                        "alias": alias,
                        "status": res.status,
                        "jail_probe_status": res.jail_probe_status,
                        "quota_5h_used_pct": res.quota_5h_used_pct,
                        "quota_5h_reset_at": res.quota_5h_reset_at,
                    }
                )
            pct = int((done / total) * 90) + 5
            ctx.set_progress(pct, f"Обработано {done}/{total} ({alias})...")

    rt.jobs.broadcast("overview_changed", {"action": "warmup-all", "warmed": warmed_count})
    parts = [f"Запущено 5h: {warmed_count}"]
    if already_active_count:
        parts.append(f"уже активны: {already_active_count}")
    if jailed_count:
        parts.append(f"jail: {jailed_count}")
    if expired_count:
        parts.append(f"истекли: {expired_count}")
    if err_count:
        parts.append(f"ошибок: {err_count}")
    if skipped["cooldown"]:
        parts.append(f"пропущено cooldown: {skipped['cooldown']}")
    return {
        "ok": True,
        "status": "ok",
        "total": total,
        "warmed": warmed_count,
        "already_active": already_active_count,
        "jailed": jailed_count,
        "expired": expired_count,
        "errors": err_count,
        "skipped": skipped,
        "results": results_summary,
        "message": ", ".join(parts),
    }


def _execute_bulk_jail_probe_job(
    rt: AppRuntime,
    req: BulkJailProbeRequest,
    ctx: JobContext,
) -> dict[str, Any]:
    raw_targets, skipped = _select_accounts_for_bulk(rt, include_cooldown=req.include_cooldown)
    targets = []
    skipped_exhausted = 0
    for acc, proxy_row, tokens in raw_targets:
        q5h = acc.get("quota_5h_used_pct")
        if q5h is not None and float(q5h) >= 98.0:
            skipped_exhausted += 1
            continue
        targets.append((acc, proxy_row, tokens))
    skipped["quota_exhausted"] = skipped_exhausted

    if not targets:
        return {
            "ok": True,
            "status": "ok",
            "total": 0,
            "healthy": 0,
            "jailed": 0,
            "errors": 0,
            "skipped": skipped,
            "message": f"Нет доступных аккаунтов для проверки Jail (cooldown: {skipped['cooldown']}, лимит 100%: {skipped_exhausted})",
        }

    total = len(targets)
    ctx.log(f"Проверка на capacity jail ({req.model}, via={req.via}) для {total} аккаунтов...")
    action_req = AccountActionRequest(
        force=req.include_cooldown,
        probe_count=req.probe_count,
        reasoning=req.reasoning,
        verify_reserve=req.verify_reserve,
        auto_swap_proxy=req.auto_swap_proxy,
        via=req.via,
        model=req.model,
    )

    class _SubJobCtx:
        def __init__(self, parent: JobContext, prefix: str) -> None:
            self._parent = parent
            self._prefix = prefix

        def log(self, text: str) -> None:
            self._parent.log(f"[{self._prefix}] {text}")

        def set_progress(self, _pct: int, _message: str | None = None) -> None:
            pass

    def _probe_one(item: tuple[dict[str, Any], dict[str, Any], dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        acc, _, _ = item
        alias = acc["alias"]
        try:
            # Accounts on probation always get a full Deep Probe (HTTP heavy + codex-cli)
            per_req = (
                action_req.model_copy(update={"via": "deep"})
                if acc.get("status") == "probation" and req.via != "deep"
                else action_req
            )
            res = _execute_account_check_job(
                rt,
                alias,
                per_req,
                probe_jail=True,
                ctx=_SubJobCtx(ctx, alias),  # type: ignore[arg-type]
            )
            return alias, res
        except Exception as exc:
            return alias, {"ok": False, "effective_status": "error", "message": f"{type(exc).__name__}: {exc}"}

    healthy_count = 0
    cooldown_count = 0
    jailed_count = 0
    expired_count = 0
    err_count = 0
    done = 0
    results_summary: list[dict[str, Any]] = []

    workers = max(1, min(int(req.concurrency), total))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="codex-jail") as pool:
        futs = [pool.submit(_probe_one, item) for item in targets]
        for fut in as_completed(futs):
            alias, res = fut.result()
            done += 1
            eff = str(res.get("effective_status") or ("healthy" if res.get("ok") else "error"))
            if eff == "healthy":
                healthy_count += 1
                ctx.log(f"{alias}: OK ({res.get('probe_latency_ms')}ms)")
            elif eff == "cooldown":
                cooldown_count += 1
                cd_min = res.get("cooldown_minutes")
                cd_h = res.get("cooldown_hours")
                pause_lbl = f"{cd_min}м" if cd_min else (f"{cd_h}ч" if cd_h else "пауза")
                ctx.log(f"{alias}: пауза {pause_lbl} ({res.get('diagnosis') or 'cooldown'})")
            elif eff == "jailed_403":
                jailed_count += 1
                cd_h = res.get("cooldown_hours") or ESCALATION_COOLDOWN_STEPS_HOURS[0]
                ctx.log(f"{alias}: JAIL ({res.get('diagnosis') or res.get('jail_probe_status')}) — переведён в отлёгу {cd_h}ч")
            elif eff == "session_expired":
                expired_count += 1
                ctx.log(f"{alias}: токен истёк")
            else:
                err_count += 1
                ctx.log(f"{alias}: {eff} ({res.get('raw_error') or res.get('message')})")
            results_summary.append(
                {
                    "alias": alias,
                    "effective_status": eff,
                    "diagnosis": res.get("diagnosis"),
                    "probe_latency_ms": res.get("probe_latency_ms"),
                    "cooldown_hours": res.get("cooldown_hours"),
                    "cooldown_minutes": res.get("cooldown_minutes"),
                }
            )
            pct = int((done / total) * 90) + 5
            ctx.set_progress(pct, f"Проверено {done}/{total} ({alias} → {eff})...")

    rt.jobs.broadcast("overview_changed", {"action": "probe-jail-all", "jailed": jailed_count})
    parts = [f"Живых: {healthy_count}/{total}"]
    if cooldown_count:
        parts.append(f"пауза: {cooldown_count}")
    if jailed_count:
        parts.append(f"в Jail: {jailed_count}")
    if expired_count:
        parts.append(f"истекли: {expired_count}")
    if err_count:
        parts.append(f"ошибок: {err_count}")
    if skipped["cooldown"]:
        parts.append(f"пропущено отлёга: {skipped['cooldown']}")
    if skipped_exhausted:
        parts.append(f"лимит 100%: {skipped_exhausted}")
    return {
        "ok": True,
        "status": "ok",
        "total": total,
        "healthy": healthy_count,
        "cooldown": cooldown_count,
        "jailed": jailed_count,
        "expired": expired_count,
        "errors": err_count,
        "skipped": skipped,
        "results": results_summary,
        "message": ", ".join(parts),
    }


def _execute_verify_probation_job(
    rt: AppRuntime,
    aliases: list[str],
    ctx: JobContext,
) -> dict[str, Any]:
    """Run Deep Probe during OpenAI peak hours for all accounts waiting in `probation`."""
    total = len(aliases)
    verified = 0
    jailed = 0
    still_probation = 0
    errors = 0
    action_req = AccountActionRequest(
        force=False,
        probe_count=3,
        reasoning="medium",
        verify_reserve=1,
        auto_swap_proxy=True,
        via="deep",
        model=DEFAULT_PROBE_MODEL,
    )
    for idx, alias in enumerate(aliases, start=1):
        ctx.set_progress(int(((idx - 1) / max(1, total)) * 90) + 5, f"Пиковая Deep-проверка {idx}/{total}: {alias}...")
        res = _execute_account_check_job(rt, alias, action_req, probe_jail=True, ctx=ctx)
        eff = str(res.get("effective_status") or "error")
        if eff == "healthy":
            verified += 1
        elif eff == "jailed_403":
            jailed += 1
        elif eff == "probation":
            still_probation += 1
        else:
            errors += 1
    ctx.set_progress(100, f"Готово: подтверждено {verified}/{total}, в Jail: {jailed}")
    rt.jobs.broadcast("overview_changed", {"action": "verify-probation", "verified": verified, "jailed": jailed})
    return {
        "ok": True,
        "status": "ok",
        "total": total,
        "verified": verified,
        "jailed": jailed,
        "probation": still_probation,
        "errors": errors,
        "message": f"Пиковая проверка probation: подтверждено {verified}/{total}, в Jail {jailed}",
    }


def _maybe_reopen_visible(settings: Settings, session: Any, res: FlowResult) -> FlowResult:
    if not getattr(session, "headless", False) or res.status not in ("needs_human", "needs_agent"):
        return res
    with AliasModeDriver(settings.aliasmode_api_url) as drv:
        return reopen_visible_on_takeover(drv, session, res)


def _execute_browser_action_job(
    rt: AppRuntime,
    alias: str,
    action: str,
    req: AccountActionRequest,
    ctx: JobContext,
) -> dict[str, Any]:
    acc = rt.db.get_account(alias)
    if not acc:
        return {"ok": False, "status": "error", "message": f"Аккаунт '{alias}' не найден"}

    if action != "open" and not req.force:
        in_cd, until = rt.db.is_in_cooldown(acc)
        if in_cd:
            return {"ok": False, "status": "error", "message": f"Аккаунт '{alias}' в cooldown до {until}"}

    profile_id = acc.get("aliasmode_profile_id")
    cfg = rt.settings_store.load()
    headless = False if action == "open" else (cfg.headless_default if req.headless is None else bool(req.headless))
    acc_path = account_dir(rt.settings, alias)

    # Smart recover:
    # 1. If access_token is still fresh, skip AliasMode and run the check directly.
    # 2. If session_expired / token expired, try fast HTTP refresh_token first (~0.5s)
    #    before launching AliasMode Chromium.
    recovered_via_http_refresh = False
    if action == "recover" and not _has_fresh_access_token(acc, acc_path) and acc.get("proxy_id"):
        proxy_row_pre = rt.db.get_proxy(acc["proxy_id"])
        if proxy_row_pre:
            ctx.set_progress(15, f"Попытка быстрого HTTP-обновления токена {alias}...")
            new_toks, ref_err, did_ref = _try_refresh_account_tokens(
                rt,
                alias,
                acc,
                proxy_row_pre,
                acc_path,
                reason="recover_refresh",
            )
            if did_ref and new_toks:
                recovered_via_http_refresh = True
                ctx.log(f"{alias}: токен обновлён по HTTP без открытия браузера.")
                acc = rt.db.get_account(alias) or acc
            elif ref_err:
                ctx.log(f"{alias}: HTTP-рефреш не прошёл ({ref_err}) — перехожу к AliasMode...")

    if action == "recover" and (recovered_via_http_refresh or _has_fresh_access_token(acc, acc_path)):
        if acc.get("cooldown_until"):
            rt.db.update_account(alias, cooldown_until=None)
        ctx.set_progress(35, f"Токен {alias} активен — проверка Jail без открытия браузера...")
        check_req = AccountActionRequest(
            force=True,
            probe_count=req.probe_count,
            reasoning=req.reasoning,
            verify_reserve=req.verify_reserve,
            auto_swap_proxy=req.auto_swap_proxy,
            via=req.via,
            model=req.model,
        )
        check_out = _execute_account_check_job(rt, alias, check_req, probe_jail=True, ctx=ctx)
        if check_out.get("effective_status") != "session_expired":
            rt.db.log_event(
                acc["id"],
                "recover",
                "ok" if check_out.get("ok") else str(check_out.get("effective_status") or "error"),
                {
                    "effective_status": check_out.get("effective_status"),
                    "jail_probe_status": check_out.get("jail_probe_status"),
                    "cooldown_hours": check_out.get("cooldown_hours"),
                    "cooldown_minutes": check_out.get("cooldown_minutes"),
                    "skipped_browser": True,
                    "message": check_out.get("message"),
                },
            )
            rt.jobs.broadcast("overview_changed", {"alias": alias, "action": action})
            return {**check_out, "skipped_browser": True}
        ctx.log(f"{alias}: токен отклонён сервером (401) — запускаю браузер для релогина + OAuth...")
        acc = rt.db.get_account(alias) or acc

    def _run_core() -> dict[str, Any]:
        nonlocal profile_id
        try:
            with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                if not profile_id:
                    proxy_row = rt.db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
                    if not proxy_row:
                        return {
                            "ok": False,
                            "status": "error",
                            "message": f"У '{alias}' не задан профиль AliasMode и не привязана прокси. Сначала назначьте прокси.",
                        }
                    ctx.set_progress(15, f"Создание профиля AliasMode для {alias}...")
                    profile_id = drv.create_profile(name=alias, proxy=_parsed_from_row(proxy_row))
                    rt.db.update_account(alias, aliasmode_profile_id=profile_id)
                ctx.set_progress(25, f"Открытие профиля AliasMode ({profile_id}, headless={headless})...")
                session = drv.open_profile(profile_id, headless=headless)
        except AliasModeUnavailableError as exc:
            return {"ok": False, "status": "aliasmode_unavailable", "message": str(exc)}
        except AliasModeError as exc:
            return {"ok": False, "status": "error", "message": f"Ошибка AliasMode: {exc}"}

        if action == "open":
            target_url = req.url or "https://chatgpt.com"
            with connect_cdp_page(session) as (_, _, page):
                if target_url:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
            return {
                "ok": True,
                "status": "ok",
                "profile_id": session.profile_id,
                "debug_port": session.debug_port,
                "message": f"Браузер открыт для '{alias}' (профиль {session.profile_id})",
            }

        if action == "login":
            ctx.set_progress(45, "Выполнение входа (email + password + 2FA)...")
            with connect_cdp_page(session, new_tab=True) as (_, _, page):
                res = run_login_flow(page, session, acc, acc_path)
                capture_headless_screenshot_if_needed(page, session, res, acc_path)
                if res.ok or res.status == "deactivated":
                    page.close()
            res = _maybe_reopen_visible(rt.settings, session, res)
            if res.ok:
                upd: dict[str, Any] = {
                    "status": "logged_in",
                    "first_login_at": res.data.get("first_login_at"),
                    "email_change_after": res.data.get("email_change_after"),
                }
                if res.data.get("plan_type"):
                    upd["plan_type"] = res.data["plan_type"]
                if res.data.get("subscription_expires_at"):
                    upd["subscription_expires_at"] = res.data["subscription_expires_at"]
                rt.db.update_account(alias, **upd)
            elif res.status == "deactivated":
                rt.db.update_account(alias, status="deactivated")
            rt.db.log_event(acc["id"], "login", res.status, {"message": res.message})
            return strip_secrets(res.to_dict())

        if action == "recover":
            if not acc.get("proxy_id"):
                return {"ok": False, "status": "error", "message": "Нет прокси (fail-closed)"}
            proxy_row = rt.db.get_proxy(acc["proxy_id"])
            assert proxy_row is not None
            if acc.get("cooldown_until"):
                rt.db.update_account(alias, cooldown_until=None)
            ctx.set_progress(35, f"Релогин + OAuth2 PKCE для {alias}...")
            sms_client = HeroSMSClient(rt.settings.herosms_api_key) if rt.settings.herosms_api_key else None
            try:
                with connect_cdp_page(session, new_tab=True, cleanup_tabs=True) as (_, _, page):
                    res = run_codex_oauth_flow(
                        page,
                        session,
                        acc,
                        proxy_row["raw_url"],
                        acc_path,
                        port=req.port,
                        sms_client=sms_client,
                        sms_countries=rt.settings.herosms_countries,
                    )
                    capture_headless_screenshot_if_needed(page, session, res, acc_path)
                    if res.ok or res.status == "deactivated":
                        page.close()
            finally:
                if sms_client is not None:
                    sms_client.close()
            res = _maybe_reopen_visible(rt.settings, session, res)
            if not res.ok:
                if res.status == "deactivated":
                    rt.db.update_account(alias, status="deactivated")
                    if req.close_profile:
                        try:
                            with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                                drv.close_profile(session.profile_id)
                        except Exception:
                            pass
                rt.db.log_event(acc["id"], "recover", res.status, {"message": res.message})
                return strip_secrets(res.to_dict())

            # Never promote to codex_ready before Deep Probe confirms no jail!
            upd: dict[str, Any] = {"cooldown_until": None}
            if res.data.get("token_expires_at"):
                upd["token_expires_at"] = res.data["token_expires_at"]
            if res.data.get("phone"):
                upd["phone"] = res.data["phone"]
            rt.db.update_account(alias, **upd)
            push_account_auth_if_active(rt.settings, rt.db, alias, codex_dir=rt.codex_dir)
            if req.close_profile:
                try:
                    with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                        drv.close_profile(session.profile_id)
                except Exception:
                    pass
            return {
                "ok": True,
                "status": "ok",
                "account": alias,
                "oauth_ok": True,
                "token_expires_at": res.data.get("token_expires_at"),
                "message": f"{alias}: OAuth обновлён, запускаю Deep-проверку Jail ({req.model})...",
            }

        if action == "codex-auth":
            if not acc.get("proxy_id"):
                return {"ok": False, "status": "error", "message": "Нет прокси (fail-closed)"}
            proxy_row = rt.db.get_proxy(acc["proxy_id"])
            assert proxy_row is not None
            ctx.set_progress(45, "Выполнение OAuth2 PKCE через прокси аккаунта...")
            with connect_cdp_page(session, new_tab=True) as (_, _, page):
                res = run_codex_oauth_flow(page, session, acc, proxy_row["raw_url"], acc_path, port=req.port)
                capture_headless_screenshot_if_needed(page, session, res, acc_path)
                if res.ok:
                    page.close()
            res = _maybe_reopen_visible(rt.settings, session, res)
            if res.ok:
                upd = {"status": "codex_ready"}
                if res.data.get("token_expires_at"):
                    upd["token_expires_at"] = res.data["token_expires_at"]
                rt.db.update_account(alias, **upd)
                push_account_auth_if_active(rt.settings, rt.db, alias, codex_dir=rt.codex_dir)
            rt.db.log_event(acc["id"], "codex_auth", res.status, {"message": res.message})
            return strip_secrets(res.to_dict())

        if action == "logout-all":
            ctx.set_progress(50, "Сброс всех активных сессий (Log out of all devices)...")
            with connect_cdp_page(session, new_tab=True) as (_, _, page):
                res = run_logout_all_flow(page, session, acc)
                capture_headless_screenshot_if_needed(page, session, res, acc_path)
                if res.ok:
                    page.close()
            res = _maybe_reopen_visible(rt.settings, session, res)
            if res.ok:
                upd = {"status": "session_expired", "token_expires_at": None}
                if req.cooldown_hours > 0:
                    until = (datetime.now(timezone.utc) + timedelta(hours=req.cooldown_hours)).isoformat()
                    upd["status"] = "cooldown"
                    upd["cooldown_until"] = until
                rt.db.update_account(alias, **upd)
                if req.close_profile:
                    try:
                        with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                            drv.close_profile(session.profile_id)
                    except Exception:
                        pass
            rt.db.log_event(
                acc["id"],
                "logout_all",
                res.status,
                {"message": res.message, "cooldown_hours": req.cooldown_hours if res.ok else 0},
            )
            return strip_secrets(res.to_dict())

        if action == "check-email-ready":
            ctx.set_progress(50, "Проверка доступности смены email...")
            with connect_cdp_page(session, new_tab=True) as (_, _, page):
                res = run_check_email_ready_flow(page, session, acc)
                capture_headless_screenshot_if_needed(page, session, res, acc_path)
                if res.ok:
                    page.close()
            res = _maybe_reopen_visible(rt.settings, session, res)
            if res.ok and res.data.get("email_change_ready"):
                rt.db.update_account(alias, email_change_ready=1, status="email_change_ready")
            rt.db.log_event(acc["id"], "check_email_ready", res.status, strip_secrets(res.data))
            return strip_secrets(res.to_dict())

        if action == "rotate-2fa":
            ctx.set_progress(50, "Смена 2FA (TOTP)...")
            with connect_cdp_page(session, new_tab=True) as (_, _, page):
                res = run_rotate_2fa_flow(page, session, acc, acc_path)
                capture_headless_screenshot_if_needed(page, session, res, acc_path)
                if res.ok:
                    page.close()
            res = _maybe_reopen_visible(rt.settings, session, res)
            if res.ok and res.data.get("totp_secret"):
                rt.db.record_credential_backup(acc["id"], "totp_secret", acc.get("totp_secret"))
                rt.db.update_account(alias, totp_secret=res.data["totp_secret"])
            rt.db.log_event(acc["id"], "rotate_2fa", res.status, {"message": res.message})
            return strip_secrets(res.to_dict())

        if action == "bind-phone":
            if not rt.settings.herosms_api_key:
                return {"ok": False, "status": "error", "message": "HERO_SMS_API_KEY не задан в .env"}
            ctx.set_progress(40, "Заказ номера Hero-SMS и привязка телефона...")
            sms_client = HeroSMSClient(rt.settings.herosms_api_key)
            try:
                with connect_cdp_page(session) as (_, _, page):
                    res = run_bind_phone_flow(page, session, acc, sms_client, rt.settings.herosms_countries)
            finally:
                sms_client.close()
            if res.ok and res.data.get("phone"):
                rt.db.update_account(alias, phone=res.data["phone"])
            rt.db.log_event(acc["id"], "bind_phone", res.status, {"message": res.message})
            return strip_secrets(res.to_dict())

        return {"ok": False, "status": "error", "message": f"Неизвестное действие: {action}"}

    if action in ("codex-auth", "recover"):
        ctx.log("Ожидание блокировки порта OAuth :1455...")
        with rt.jobs.oauth_lock:
            out = _run_core()
    else:
        out = _run_core()

    if action == "recover" and out.get("ok") and out.get("oauth_ok"):
        ctx.set_progress(70, f"Проверка квот и capacity jail для {alias}...")
        check_req = AccountActionRequest(
            force=True,
            probe_count=req.probe_count,
            reasoning=req.reasoning,
            verify_reserve=req.verify_reserve,
            auto_swap_proxy=req.auto_swap_proxy,
            via=req.via,
            model=req.model,
        )
        check_out = _execute_account_check_job(rt, alias, check_req, probe_jail=True, ctx=ctx)
        rt.db.log_event(
            acc["id"],
            "recover",
            "ok" if check_out.get("ok") else str(check_out.get("effective_status") or "error"),
            {
                "effective_status": check_out.get("effective_status"),
                "jail_probe_status": check_out.get("jail_probe_status"),
                "cooldown_hours": check_out.get("cooldown_hours"),
                "message": check_out.get("message"),
            },
        )
        out = check_out

    rt.jobs.broadcast("overview_changed", {"alias": alias, "action": action})
    return out


def _execute_bulk_recover_job(
    rt: AppRuntime,
    req: BulkRecoverRequest,
    ctx: JobContext,
) -> dict[str, Any]:
    accounts = rt.db.list_accounts()
    targets: list[dict[str, Any]] = []
    skipped_active_cooldown = 0
    skipped_no_password = 0

    for acc in accounts:
        status = str(acc.get("status") or "")
        if status == "deactivated":
            continue
        in_cd, _ = rt.db.is_in_cooldown(acc)
        if in_cd:
            skipped_active_cooldown += 1
            continue
        cooldown_expired = status in ("cooldown", "jailed_403", "probation") or (
            bool(acc.get("cooldown_until")) and status == "session_expired"
        )
        is_session_expired = req.include_session_expired and status == "session_expired"
        if not (cooldown_expired or is_session_expired):
            continue
        acc_path = account_dir(rt.settings, acc["alias"])
        if not acc.get("password") and not _has_fresh_access_token(acc, acc_path):
            skipped_no_password += 1
            continue
        targets.append(acc)

    if not targets:
        return {
            "ok": True,
            "status": "ok",
            "total": 0,
            "recovered": 0,
            "still_jailed": 0,
            "needs_attention": 0,
            "skipped_active_cooldown": skipped_active_cooldown,
            "skipped_no_password": skipped_no_password,
            "items": [],
            "message": "Нет аккаунтов с вышедшей отлёгой или истёкшей сессией для восстановления.",
        }

    recovered = 0
    still_jailed = 0
    needs_attention = 0
    items: list[dict[str, Any]] = []
    total = len(targets)

    for idx, acc in enumerate(targets, start=1):
        alias = acc["alias"]
        pct = min(95, int(((idx - 1) / total) * 100))
        ctx.set_progress(pct, f"Восстановление {idx}/{total}: {alias}...")
        ctx.log(f"[{idx}/{total}] {alias}: запуск релогина + проверки Jail...")
        act_req = AccountActionRequest(
            headless=req.headless,
            force=False,
            close_profile=req.close_profile,
            verify_reserve=req.verify_reserve,
            auto_swap_proxy=req.auto_swap_proxy,
            via=req.via,
            model=req.model,
        )
        out = _execute_browser_action_job(rt, alias, "recover", act_req, ctx)
        eff = str(out.get("effective_status") or out.get("status") or "error")
        if out.get("ok"):
            recovered += 1
        elif eff == "jailed_403":
            still_jailed += 1
        else:
            needs_attention += 1
        items.append(
            {
                "alias": alias,
                "ok": bool(out.get("ok")),
                "status": eff,
                "cooldown_hours": out.get("cooldown_hours"),
                "message": out.get("message"),
            }
        )
        ctx.log(f"[{idx}/{total}] {alias}: {out.get('message') or eff}")

    ctx.set_progress(100, f"Готово: восстановлено {recovered}, в джейле {still_jailed}")
    rt.jobs.broadcast("overview_changed", {"action": "recover-expired"})
    summary_parts = [f"восстановлено {recovered}/{total}"]
    if still_jailed:
        summary_parts.append(f"остались в jail (отлёга продлена): {still_jailed}")
    if needs_attention:
        summary_parts.append(f"требуют внимания: {needs_attention}")
    if skipped_active_cooldown:
        summary_parts.append(f"в активной отлёге (не трогали): {skipped_active_cooldown}")
    return {
        "ok": needs_attention == 0,
        "status": "ok" if needs_attention == 0 else "partial",
        "total": total,
        "recovered": recovered,
        "still_jailed": still_jailed,
        "needs_attention": needs_attention,
        "skipped_active_cooldown": skipped_active_cooldown,
        "skipped_no_password": skipped_no_password,
        "items": items,
        "message": "Восстановление завершено: " + ", ".join(summary_parts),
    }


# ======================== APP FACTORY ========================


def create_app(
    settings: Settings | None = None,
    *,
    router: InMemoryProxyRouter | None = None,
    codex_dir: Path | None = None,
    enable_router: bool = True,
    enable_gateway: bool = True,
    enable_scheduler: bool = True,
    herosms_balance_fn: Callable[[], float] | None = None,
    aliasmode_health_fn: Callable[[], bool] | None = None,
    update_check_fn: Callable[[], dict[str, Any]] | None = None,
    launch_codex_fn: Callable[..., dict[str, Any]] | None = None,
    check_account_fn: Callable[..., CheckResult] | None = None,
    warmup_account_fn: Callable[..., CheckResult] | None = None,
    static_dir: Path | None = None,
) -> FastAPI:
    cfg_settings = settings or load_settings()
    ensure_data_dirs(cfg_settings)
    db = VaultDB(cfg_settings.db_path)
    db.init_schema()
    settings_store = SettingsStore(cfg_settings.resolved_app_settings_path())
    app_cfg = settings_store.load()
    jobs = JobManager(max_workers=4)

    resolved_router = router
    if enable_router and resolved_router is None:
        resolved_router = InMemoryProxyRouter(host="127.0.0.1", port=app_cfg.router_port)

    gw_engine = CodexGatewayEngine(
        cfg_settings,
        db,
        settings_store,
        codex_dir=codex_dir,
        on_overview_changed=lambda payload: jobs.broadcast("overview_changed", payload),
    )
    resolved_gateway = GatewayServerManager(gw_engine, host="127.0.0.1")

    rt = AppRuntime(
        settings=cfg_settings,
        db=db,
        settings_store=settings_store,
        jobs=jobs,
        router=resolved_router,
        gateway=resolved_gateway,
        codex_dir=codex_dir,
        enable_router=enable_router,
        enable_gateway=enable_gateway,
        enable_scheduler=enable_scheduler,
        herosms_balance_fn=herosms_balance_fn,
        aliasmode_health_fn=aliasmode_health_fn,
        update_check_fn=update_check_fn,
        launch_codex_fn=launch_codex_fn,
        check_account_fn=check_account_fn,
        warmup_account_fn=warmup_account_fn,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if rt.enable_router and rt.router is not None:
            try:
                await rt.router.start()
            except OSError:
                # Port already busy (e.g. external service); keep API alive and report router stopped
                pass
            _sync_router_to_active(rt)
        if rt.enable_gateway and rt.gateway is not None and rt.settings_store.load().gateway_enabled:
            gw_cfg = rt.settings_store.load()
            try:
                await rt.gateway.start(gw_cfg.gateway_port)
            except OSError:
                pass
            # Upgrade legacy v2.7.0/v2.7.1 block that contained chatgpt_base_url (breaks ChatGPT.app workspace load)
            try:
                if inspect_codex_gateway_config(rt.codex_dir).get("needs_upgrade"):
                    apply_gateway_to_codex_config(gw_cfg.gateway_port, codex_dir=rt.codex_dir)
            except OSError:
                pass
        if rt.enable_scheduler:
            rt.scheduler_task = asyncio.create_task(_auto_check_loop(rt))
        try:
            yield
        finally:
            if rt.scheduler_task is not None:
                rt.scheduler_task.cancel()
                try:
                    await rt.scheduler_task
                except asyncio.CancelledError:
                    pass
            if rt.gateway is not None:
                await rt.gateway.stop()
            if rt.router is not None:
                await rt.router.stop()
            rt.jobs.shutdown()

    app = FastAPI(title="CodexManager Local API", version="2.0.0", lifespan=lifespan)
    app.state.runtime = rt

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8787",
            "http://localhost:8787",
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _no_cache_api_responses(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") and "cache-control" not in {
            k.lower() for k in response.headers.keys()
        }:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    # ---- Health & Overview ----

    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "codex-manager",
            "version": __version__,
            "data_dir": str(rt.settings.data_dir.resolve()),
        }

    @app.get("/proxy.pac")
    def serve_proxy_pac() -> PlainTextResponse:
        port = rt.router.bound_port if (rt.router is not None and rt.router.is_running) else rt.settings_store.load().router_port
        pac = (
            "function FindProxyForURL(url, host) {\n"
            "  var h = (host || \"\").toLowerCase();\n"
            '  if (h === "chatgpt.com" || dnsDomainIs(h, ".chatgpt.com") || h === "auth.openai.com" || h === "api.openai.com") {\n'
            f'    return "PROXY 127.0.0.1:{port}";\n'
            "  }\n"
            '  return "DIRECT";\n'
            "}\n"
        )
        return PlainTextResponse(
            content=pac,
            media_type="application/x-ns-proxy-autoconfig",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/overview")
    def api_overview(refresh_balance: bool = False) -> dict[str, Any]:
        active_alias = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)
        accounts_raw = rt.db.list_accounts()
        proxies_raw = rt.db.list_proxies()
        proxy_by_id = {p["id"]: p for p in proxies_raw}
        check_metrics = _latest_check_metrics_by_account(rt.db)

        accounts = [
            _sanitize_account_rich(
                rt.settings,
                rt.db,
                acc,
                proxy_by_id.get(acc["proxy_id"]) if acc.get("proxy_id") else None,
                active_alias=active_alias,
                check_metrics=check_metrics.get(acc["id"]),
            )
            for acc in accounts_raw
        ]

        proxy_summary = {
            "total": len(proxies_raw),
            "free": sum(1 for p in proxies_raw if not p.get("assigned_alias")),
            "good": sum(1 for p in proxies_raw if p.get("verdict") == "good"),
            "warn": sum(1 for p in proxies_raw if p.get("verdict") == "warn"),
            "burned": sum(1 for p in proxies_raw if p.get("verdict") == "burned"),
            "dead": sum(1 for p in proxies_raw if p.get("verdict") == "dead"),
            "unchecked": sum(1 for p in proxies_raw if p.get("verdict") == "unchecked"),
        }
        router_status = (
            rt.router.status()
            if rt.router is not None
            else {
                "running": False,
                "host": "127.0.0.1",
                "port": rt.settings_store.load().router_port,
                "active_alias": active_alias,
                "upstream_masked": None,
                "fail_closed": True,
                "stats": {},
            }
        )
        return {
            "ok": True,
            "app_version": __version__,
            "active_alias": active_alias,
            "accounts": accounts,
            "router": router_status,
            "gateway": rt.gateway.status() if rt.gateway is not None else None,
            "proxy_summary": proxy_summary,
            "settings": rt.settings_store.load().to_dict(),
            "herosms": _get_herosms_info(rt, refresh=refresh_balance),
            "aliasmode": _get_aliasmode_info(rt, refresh=False),
            "peak_window": {
                "is_peak": is_openai_peak_window(),
                "next_peak_at": next_peak_window_utc().isoformat(),
            },
            "active_jobs": rt.jobs.active_count(),
            "blacklist_count": len(rt.db.list_blacklist()),
        }

    # ---- Accounts ----

    @app.post("/api/accounts")
    def api_create_account(req: CreateAccountRequest) -> dict[str, Any]:
        try:
            acc, warning = _create_account_record(
                rt,
                alias=req.alias.strip(),
                email=req.email.strip(),
                password=req.password,
                totp=req.totp,
                proxy=req.proxy,
                auto_proxy=req.auto_proxy,
                profile_id=req.profile_id,
                no_create_profile=req.no_create_profile,
                notes=req.notes,
                purchase_info=req.purchase_info,
                auto_switch_enabled=req.auto_switch_enabled,
                mode=req.mode,
            )
        except (ValueError, AliasModeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        proxy_row = rt.db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
        active_alias = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)
        rt.jobs.broadcast("overview_changed", {"alias": acc["alias"], "action": "add"})
        return {
            "ok": True,
            "account": _sanitize_account_rich(rt.settings, rt.db, acc, proxy_row, active_alias=active_alias),
            "warning": warning,
        }

    @app.post("/api/accounts/batch/preview")
    def api_batch_preview(req: BatchPreviewRequest) -> dict[str, Any]:
        existing_aliases = {a["alias"] for a in rt.db.list_accounts()}
        existing_emails = {a["email"].strip().lower() for a in rt.db.list_accounts()}
        bl_emails = {b["email"].strip().lower() for b in rt.db.list_blacklist()}
        parsed = parse_batch_accounts_input(
            req.accounts_text,
            req.totp_text,
            existing_aliases=existing_aliases,
            existing_emails=existing_emails,
            blacklisted_emails=bl_emails,
            alias_prefix=req.alias_prefix or "acc",
        )
        safe_items = [strip_secrets(item) for item in parsed]
        return {
            "ok": True,
            "items": safe_items,
            "ready_count": sum(1 for i in safe_items if i["status"] == "ready"),
            "matched_totp_count": sum(1 for i in safe_items if i.get("has_totp")),
        }

    @app.post("/api/accounts/batch")
    def api_batch_add(req: BatchAddRequest) -> dict[str, Any]:
        existing_aliases = {a["alias"] for a in rt.db.list_accounts()}
        existing_emails = {a["email"].strip().lower() for a in rt.db.list_accounts()}
        bl_emails = {b["email"].strip().lower() for b in rt.db.list_blacklist()}
        parsed = parse_batch_accounts_input(
            req.accounts_text,
            req.totp_text,
            existing_aliases=existing_aliases,
            existing_emails=existing_emails,
            blacklisted_emails=bl_emails,
            alias_prefix=req.alias_prefix or "acc",
        )

        added: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        active_alias = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)

        for item in parsed:
            if item["status"] != "ready":
                skipped.append(strip_secrets(item))
                continue
            try:
                acc, warning = _create_account_record(
                    rt,
                    alias=str(item["alias"]),
                    email=str(item["email"]),
                    password=str(item["password"]),
                    totp=item.get("totp_secret"),
                    auto_proxy=req.auto_proxy,
                    no_create_profile=req.no_create_profile,
                    notes=req.notes,
                    purchase_info=req.purchase_info,
                    auto_switch_enabled=req.auto_switch_enabled,
                    mode=req.mode,
                )
                proxy_row = rt.db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
                added.append(
                    {
                        "account": _sanitize_account_rich(rt.settings, rt.db, acc, proxy_row, active_alias=active_alias),
                        "warning": warning,
                    }
                )
            except Exception as exc:
                errors.append({"alias": item.get("alias"), "email": item.get("email"), "error": str(exc)})

        if added:
            rt.jobs.broadcast("overview_changed", {"action": "batch_add", "count": len(added)})
        return {
            "ok": len(errors) == 0,
            "added": added,
            "skipped": skipped,
            "errors": errors,
        }

    @app.patch("/api/accounts/{alias}")
    def api_update_account(alias: str, req: UpdateAccountRequest) -> dict[str, Any]:
        acc = rt.db.get_account(alias)
        if not acc:
            raise HTTPException(status_code=404, detail=f"Аккаунт '{alias}' не найден")

        updates: dict[str, Any] = {}
        if "purchase_info" in req.model_fields_set:
            val = req.purchase_info.strip() if isinstance(req.purchase_info, str) else None
            updates["purchase_info"] = val or None
        if "notes" in req.model_fields_set:
            val = req.notes.strip() if isinstance(req.notes, str) else None
            updates["notes"] = val or None
        if "auto_switch_enabled" in req.model_fields_set and req.auto_switch_enabled is not None:
            updates["auto_switch_enabled"] = 1 if req.auto_switch_enabled else 0
        if "post_jail" in req.model_fields_set and req.post_jail is not None:
            updates["post_jail"] = 1 if req.post_jail else 0

        if updates:
            rt.db.update_account(alias, **updates)
            rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "update"})

        updated = rt.db.get_account(alias)
        assert updated is not None
        proxy_row = rt.db.get_proxy(updated["proxy_id"]) if updated.get("proxy_id") else None
        active_alias = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)
        return {
            "ok": True,
            "account": _sanitize_account_rich(rt.settings, rt.db, updated, proxy_row, active_alias=active_alias),
            "gateway": rt.gateway.status() if rt.gateway is not None else None,
        }

    @app.post("/api/accounts/auto-switch-pool")
    def api_set_auto_switch_pool(req: AutoSwitchPoolRequest) -> dict[str, Any]:
        updated = rt.db.set_auto_switch_pool(
            enabled=req.enabled,
            aliases=req.aliases,
            include_post_jail=req.include_post_jail,
        )
        rt.jobs.broadcast(
            "overview_changed",
            {"action": "auto_switch_pool", "enabled": req.enabled, "updated": updated},
        )
        return {
            "ok": True,
            "enabled": req.enabled,
            "updated": updated,
            "gateway": rt.gateway.status() if rt.gateway is not None else None,
        }

    @app.post("/api/accounts/check-all-quotas")
    def api_check_all_quotas(req: BulkQuotaCheckRequest | None = None) -> dict[str, Any]:
        body = req or BulkQuotaCheckRequest()
        try:
            job = rt.jobs.submit(
                "check-all-quotas",
                "all",
                lambda ctx: _execute_bulk_quota_check_job(rt, body, ctx),
                initial_message="Обновление лимитов для всех аккаунтов...",
                exclusive_target=True,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "job": job}

    @app.post("/api/accounts/refresh-quotas-now")
    async def api_refresh_quotas_now(
        min_age_sec: float = Query(default=15.0, ge=0.0, le=3600.0),
        active_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Lightweight, deduplicated read-only quota refresh (triggered on window focus/wake/tray)."""
        now_wall = time.time()
        last_wall = rt.last_active_refresh_wall if active_only else rt.last_quota_refresh_wall
        if rt.quota_refresh_in_flight:
            return {"ok": True, "triggered": False, "reason": "in_flight"}
        if min_age_sec > 0 and last_wall > 0 and (now_wall - last_wall) < min_age_sec:
            return {
                "ok": True,
                "triggered": False,
                "reason": "fresh",
                "age_sec": round(now_wall - last_wall, 1),
            }
        only_aliases: set[str] | None = None
        if active_only:
            active_alias = detect_active_alias(
                rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir
            )
            if not active_alias:
                return {"ok": True, "triggered": False, "reason": "no_active_account"}
            only_aliases = {active_alias}
        asyncio.create_task(asyncio.to_thread(_run_read_only_auto_check_once, rt, only_aliases=only_aliases))
        return {"ok": True, "triggered": True, "active_only": active_only}

    @app.post("/api/accounts/warmup-all")
    def api_warmup_all(req: BulkWarmupRequest | None = None) -> dict[str, Any]:
        body = req or BulkWarmupRequest()
        try:
            job = rt.jobs.submit(
                "warmup-all",
                "all",
                lambda ctx: _execute_bulk_warmup_job(rt, body, ctx),
                initial_message="Запуск 5h окна для всех готовых аккаунтов...",
                exclusive_target=True,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "job": job}

    @app.post("/api/accounts/probe-jail-all")
    def api_probe_jail_all(req: BulkJailProbeRequest | None = None) -> dict[str, Any]:
        body = req or BulkJailProbeRequest()
        try:
            job = rt.jobs.submit(
                "probe-jail-all",
                "all",
                lambda ctx: _execute_bulk_jail_probe_job(rt, body, ctx),
                initial_message="Проверка всех готовых аккаунтов на capacity jail...",
                exclusive_target=True,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "job": job}

    @app.post("/api/accounts/recover-expired")
    def api_recover_expired(req: BulkRecoverRequest | None = None) -> dict[str, Any]:
        body = req or BulkRecoverRequest()
        am_info = _get_aliasmode_info(rt, refresh=True)
        if not am_info["available"]:
            raise HTTPException(
                status_code=503,
                detail=(
                    f"AliasMode не установлен или не запущен ({rt.settings.aliasmode_api_url}). "
                    "Для массового релогина/восстановления нужен запущенный AliasMode."
                ),
            )
        try:
            job = rt.jobs.submit(
                "recover-expired",
                "all",
                lambda ctx: _execute_bulk_recover_job(rt, body, ctx),
                initial_message="Восстановление аккаунтов с вышедшей отлёгой / истёкшей сессией...",
                exclusive_target=True,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "job": job}

    @app.post("/api/accounts/{alias}/switch")
    def api_switch_account(alias: str, req: SwitchAccountRequest) -> dict[str, Any]:
        if rt.db.get_account(alias) is None:
            raise HTTPException(status_code=404, detail=f"Аккаунт '{alias}' не найден")
        res = switch_account(
            rt.settings,
            rt.db,
            alias,
            force=req.force,
            restart_codex=req.restart_codex,
            router=rt.router,
            settings_store=rt.settings_store,
            codex_dir=rt.codex_dir,
        )
        if res.ok:
            rt.jobs.broadcast("overview_changed", {"active_alias": alias, "action": "switch"})
        return res.to_dict()

    @app.post("/api/accounts/{alias}/launch-codex")
    def api_launch_codex(alias: str, req: LaunchCodexRequest | None = None) -> dict[str, Any]:
        body = req or LaunchCodexRequest()
        acc = rt.db.get_account(alias)
        if acc is None:
            raise HTTPException(status_code=404, detail=f"Аккаунт '{alias}' не найден")

        # Always ensure target account is active + router upstream is bound to its proxy
        sw = switch_account(
            rt.settings,
            rt.db,
            alias,
            force=body.force,
            restart_codex=False,
            router=rt.router,
            settings_store=rt.settings_store,
            codex_dir=rt.codex_dir,
        )
        if not sw.ok:
            return sw.to_dict()

        rt.jobs.broadcast("overview_changed", {"active_alias": alias, "action": "switch"})

        proxy_row = rt.db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
        router_port = (
            rt.router.bound_port
            if (rt.router is not None and rt.router.is_running)
            else rt.settings_store.load().router_port
        )
        fn = rt.launch_codex_fn or launch_codex_app
        launch_res = fn(
            router_host="127.0.0.1",
            router_port=router_port,
            proxy_timezone=proxy_row.get("timezone") if proxy_row else None,
            restart=body.restart,
        )
        rt.db.log_event(
            acc["id"],
            "launch_codex",
            "ok" if launch_res.get("ok") else "error",
            {
                "app_name": launch_res.get("app_name"),
                "proxy_url": launch_res.get("proxy_url"),
                "timezone": launch_res.get("timezone"),
                "message": launch_res.get("message"),
            },
        )
        return {
            **launch_res,
            "alias": alias,
            "switched": True,
        }

    @app.get("/api/accounts/{alias}/2fa")
    def api_account_2fa(alias: str) -> dict[str, Any]:
        acc = rt.db.get_account(alias)
        if acc is None:
            raise HTTPException(status_code=404, detail=f"Аккаунт '{alias}' не найден")
        if not acc.get("totp_secret"):
            raise HTTPException(status_code=404, detail=f"У аккаунта '{alias}' не задан 2FA секрет")
        code, rem = generate_code(acc["totp_secret"])
        uri = build_otpauth_uri(acc["totp_secret"], acc["email"])
        img = qrcode.make(uri)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {
            "ok": True,
            "alias": alias,
            "email": acc["email"],
            "code": code,
            "seconds_remaining": rem,
            "qr_data_uri": f"data:image/png;base64,{b64}",
        }

    @app.post("/api/accounts/{alias}/action/{action}")
    def api_account_action(alias: str, action: str, req: AccountActionRequest | None = None) -> dict[str, Any]:
        body = req or AccountActionRequest()
        acc = rt.db.get_account(alias)
        if acc is None:
            raise HTTPException(status_code=404, detail=f"Аккаунт '{alias}' не найден")

        act = action.strip().lower()
        if act == "cooldown":
            hours = max(0.25, float(body.hours))
            until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
            rt.db.update_account(alias, status="cooldown", cooldown_until=until)
            rt.db.log_event(acc["id"], "cooldown_set", "ok", {"hours": hours, "cooldown_until": until})
            rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "cooldown"})
            return {"ok": True, "alias": alias, "cooldown_until": until}

        if act == "clear-cooldown":
            new_status = "codex_ready" if acc["status"] in ("cooldown", "jailed_403") else acc["status"]
            rt.db.update_account(alias, cooldown_until=None, status=new_status)
            rt.db.log_event(acc["id"], "cooldown_clear", "ok", {})
            rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "clear-cooldown"})
            return {"ok": True, "alias": alias, "cooldown_until": None, "status": new_status}

        if act in ("check", "probe-jail"):
            probe = act == "probe-jail"
            try:
                job = rt.jobs.submit(
                    act,
                    alias,
                    lambda ctx: _execute_account_check_job(rt, alias, body, probe_jail=probe, ctx=ctx),
                    initial_message=f"Проверка {'capacity jail' if probe else 'квот'} для {alias}...",
                    exclusive_target=bool(body.refresh),
                )
            except JobConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            return {"ok": True, "job": job}

        if act == "auto-proxy":
            try:
                job = rt.jobs.submit(
                    "auto-proxy",
                    alias,
                    lambda ctx: _execute_auto_proxy_job(rt, alias, ctx),
                    initial_message=f"Подбор свободной прокси из пула для {alias}...",
                    exclusive_target=True,
                )
            except JobConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            return {"ok": True, "job": job}

        if act == "warmup":
            try:
                job = rt.jobs.submit(
                    "warmup",
                    alias,
                    lambda ctx: _execute_account_warmup_job(rt, alias, body, ctx),
                    initial_message=f"Запуск 5h окна для {alias}...",
                    exclusive_target=False,
                )
            except JobConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            return {"ok": True, "job": job}

        if act in ("login", "codex-auth", "recover", "logout-all", "open", "check-email-ready", "rotate-2fa", "bind-phone"):
            am_info = _get_aliasmode_info(rt, refresh=True)
            if not am_info["available"]:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        f"AliasMode не установлен или не запущен ({rt.settings.aliasmode_api_url}). "
                        "Для переключения аккаунтов, роутера и проверки квот он не нужен; "
                        "установите и запустите AliasMode только для браузерных действий."
                    ),
                )
            try:
                job = rt.jobs.submit(
                    act,
                    alias,
                    lambda ctx: _execute_browser_action_job(rt, alias, act, body, ctx),
                    initial_message=f"Запуск {act} для {alias}...",
                    exclusive_target=True,
                )
            except JobConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            return {"ok": True, "job": job}

        raise HTTPException(status_code=400, detail=f"Неизвестное действие '{action}'")

    @app.delete("/api/accounts/{alias}")
    def api_delete_account(
        alias: str,
        blacklist: bool = False,
        reason: str = "deactivated",
        keep_files: bool = False,
    ) -> dict[str, Any]:
        acc = rt.db.get_account(alias)
        if acc is None:
            raise HTTPException(status_code=404, detail=f"Аккаунт '{alias}' не найден")

        email = acc["email"]
        profile_id = acc.get("aliasmode_profile_id")
        freed_proxy_id = acc.get("proxy_id")

        if profile_id:
            try:
                with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                    drv.close_profile(profile_id)
            except Exception:
                pass

        # If deleting the active account, drop router upstream immediately (fail-closed)
        current_active = detect_active_alias(rt.settings, rt.db, rt.settings_store, codex_dir=rt.codex_dir)
        if current_active == alias:
            if rt.router is not None:
                rt.router.clear_upstream()
            rt.settings_store.update(active_alias=None)

        rt.db.delete_account(alias)
        if blacklist:
            rt.db.add_blacklist(email, reason)

        acc_path = rt.settings.accounts_dir / alias
        files_deleted = False
        if not keep_files and acc_path.exists():
            shutil.rmtree(acc_path, ignore_errors=True)
            files_deleted = True

        rt.db.log_event(
            None,
            "account_delete",
            "ok",
            {"alias": alias, "email": email, "blacklisted": blacklist, "reason": reason if blacklist else None},
        )
        rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "delete"})
        return {
            "ok": True,
            "deleted_alias": alias,
            "email": email,
            "freed_proxy_id": freed_proxy_id,
            "blacklisted": blacklist,
            "files_deleted": files_deleted,
        }

    # ---- Proxies ----

    @app.get("/api/proxies")
    def api_list_proxies(free_only: bool = False) -> dict[str, Any]:
        rows = [_mask_proxy_row(r) for r in rt.db.list_proxies(free_only=free_only)]
        return {"ok": True, "proxies": rows}

    @app.post("/api/proxies/import")
    def api_import_proxies(req: ProxyImportRequest) -> dict[str, Any]:
        imported = 0
        skipped: list[dict[str, str]] = []
        for raw_line in req.proxies_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                parsed = parse_proxy(line)
                rt.db.upsert_proxy(
                    raw_url=parsed.raw_url,
                    host=parsed.host,
                    port=parsed.port,
                    username=parsed.username,
                    password=parsed.password,
                )
                imported += 1
            except Exception as exc:
                skipped.append({"line": line[:48], "error": str(exc)})
        rt.db.log_event(None, "proxy_import", "ok", {"imported": imported, "skipped": len(skipped)})
        rt.jobs.broadcast("overview_changed", {"action": "proxy_import", "imported": imported})
        return {"ok": True, "imported": imported, "skipped": skipped}

    @app.post("/api/proxies/scan")
    def api_scan_proxies(req: ProxyScanRequest | None = None) -> dict[str, Any]:
        body = req or ProxyScanRequest()

        def _scan_job(ctx: JobContext) -> dict[str, Any]:
            existing = rt.db.list_proxies()
            if not existing:
                return {"ok": False, "status": "error", "message": "Нет прокси в базе для сканирования"}
            proxies = [_parsed_from_row(r) for r in existing]
            total = len(proxies)
            ctx.log(f"Начинаю проверку {total} прокси (concurrency={body.concurrency})...")
            done = 0

            def _wrapped_check(p: ParsedProxy):
                nonlocal done
                r = check_proxy(p, timeout=body.timeout, max_latency_ms=body.max_latency_ms)
                done += 1
                pct = int((done / total) * 90) + 5
                ctx.set_progress(pct, f"Проверено {done}/{total} ({p.host}:{p.port} → {r.verdict})")
                return r

            results = scan_proxies(
                proxies,
                concurrency=body.concurrency,
                timeout=body.timeout,
                checker=_wrapped_check,
                max_latency_ms=body.max_latency_ms,
            )
            now_iso = utc_now_iso()
            for r in results:
                rt.db.upsert_proxy(
                    raw_url=r.proxy.raw_url,
                    host=r.proxy.host,
                    port=r.proxy.port,
                    username=r.proxy.username,
                    password=r.proxy.password,
                    exit_ip=r.exit_ip,
                    country=r.country,
                    timezone_name=r.timezone,
                    is_hosting=r.is_hosting,
                    openai_latency_ms=r.openai_latency_ms,
                    verdict=r.verdict,
                    verdict_reason=r.reason,
                    last_checked_at=now_iso,
                )
            pruned = rt.db.delete_unused_proxies() if body.prune_bad else 0
            counts = {
                "good": sum(1 for r in results if r.verdict == "good"),
                "warn": sum(1 for r in results if r.verdict == "warn"),
                "burned": sum(1 for r in results if r.verdict == "burned"),
                "dead": sum(1 for r in results if r.verdict == "dead"),
            }
            rt.db.log_event(None, "proxy_scan", "ok", {"total": total, **counts, "pruned": pruned})
            rt.jobs.broadcast("overview_changed", {"action": "proxy_scan"})
            return {
                "ok": True,
                "status": "ok",
                "summary": counts,
                "pruned": pruned,
                "message": f"Просканировано {total}: good={counts['good']}, warn={counts['warn']}, burned={counts['burned']}, dead={counts['dead']}",
            }

        job = rt.jobs.submit("proxy-scan", "pool", _scan_job, initial_message="Запуск сканирования пула прокси...")
        return {"ok": True, "job": job}

    @app.post("/api/accounts/{alias}/proxy")
    def api_set_account_proxy(alias: str, req: SetProxyRequest) -> dict[str, Any]:
        acc = rt.db.get_account(alias)
        if acc is None:
            raise HTTPException(status_code=404, detail=f"Аккаунт '{alias}' не найден")

        if req.proxy_id is None and not req.proxy:
            rt.db.set_account_proxy(alias, None)
            rt.db.log_event(acc["id"], "unbind_proxy", "ok", {})
            if rt.router is not None and rt.router.status().get("active_alias") == alias:
                rt.router.clear_upstream()
            rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "unbind_proxy"})
            return {"ok": True, "alias": alias, "proxy": None}

        if req.proxy_id is not None:
            proxy_row = rt.db.get_proxy(req.proxy_id)
            if not proxy_row:
                raise HTTPException(status_code=404, detail=f"Прокси id={req.proxy_id} не найдена")
        else:
            assert req.proxy is not None
            try:
                parsed = parse_proxy(req.proxy)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            existing = rt.db.get_proxy_by_url(parsed.raw_url)
            if existing:
                proxy_row = existing
            else:
                pid = rt.db.upsert_proxy(
                    raw_url=parsed.raw_url,
                    host=parsed.host,
                    port=parsed.port,
                    username=parsed.username,
                    password=parsed.password,
                )
                proxy_row = rt.db.get_proxy(pid)
            assert proxy_row is not None

        if proxy_row.get("assigned_alias") and proxy_row["assigned_alias"] != alias:
            raise HTTPException(
                status_code=409,
                detail=f"Прокси id={proxy_row['id']} уже занята аккаунтом '{proxy_row['assigned_alias']}'",
            )
        if not req.force and proxy_row.get("verdict") in ("dead", "burned"):
            raise HTTPException(
                status_code=400,
                detail=f"Прокси id={proxy_row['id']} имеет статус '{proxy_row['verdict']}'",
            )

        rt.db.set_account_proxy(alias, proxy_row["id"])
        aliasmode_updated = False
        warning: str | None = None
        if acc.get("aliasmode_profile_id"):
            try:
                with AliasModeDriver(rt.settings.aliasmode_api_url) as drv:
                    drv.update_profile_proxy(acc["aliasmode_profile_id"], _parsed_from_row(proxy_row))
                aliasmode_updated = True
            except AliasModeError as exc:
                warning = f"AliasMode профиль не обновился: {exc}"

        if rt.router is not None and rt.router.status().get("active_alias") == alias:
            rt.router.set_upstream(
                _parsed_from_row(proxy_row),
                alias=alias,
                country=proxy_row.get("country"),
                exit_ip=proxy_row.get("exit_ip"),
                verdict=proxy_row.get("verdict"),
            )

        rt.db.log_event(acc["id"], "set_proxy", "ok", {"proxy_id": proxy_row["id"], "aliasmode_updated": aliasmode_updated})
        rt.jobs.broadcast("overview_changed", {"alias": alias, "action": "set_proxy"})
        return {
            "ok": True,
            "alias": alias,
            "proxy": _mask_proxy_row(proxy_row),
            "aliasmode_updated": aliasmode_updated,
            "warning": warning,
        }

    # ---- Blacklist, Events, Jobs ----

    @app.get("/api/blacklist")
    def api_list_blacklist() -> dict[str, Any]:
        return {"ok": True, "blacklist": rt.db.list_blacklist()}

    @app.post("/api/blacklist")
    def api_add_blacklist(req: BlacklistAddRequest) -> dict[str, Any]:
        email = req.email.strip().lower()
        if not email or "@" not in email:
            raise HTTPException(status_code=400, detail="Некорректный email")
        bl_id = rt.db.add_blacklist(email, req.reason)
        rt.db.log_event(None, "blacklist_add", "ok", {"email": email, "reason": req.reason})
        rt.jobs.broadcast("overview_changed", {"action": "blacklist_add"})
        return {"ok": True, "id": bl_id, "email": email, "reason": req.reason}

    @app.delete("/api/blacklist/{email:path}")
    def api_remove_blacklist(email: str) -> dict[str, Any]:
        removed = rt.db.remove_blacklist(email)
        rt.jobs.broadcast("overview_changed", {"action": "blacklist_remove"})
        return {"ok": True, "email": email.strip().lower(), "removed": removed}

    @app.get("/api/events")
    def api_list_events(limit: int = Query(default=100, ge=1, le=500), alias: str | None = None) -> dict[str, Any]:
        acc_map = {a["id"]: a["alias"] for a in rt.db.list_accounts()}
        account_id: int | None = None
        if alias:
            acc = rt.db.get_account(alias)
            if acc is None:
                return {"ok": True, "events": []}
            account_id = acc["id"]
        rows = rt.db.list_events(account_id=account_id, limit=limit)
        out = []
        for ev in rows:
            details: Any = None
            if ev.get("details_json"):
                try:
                    details = strip_secrets(json.loads(ev["details_json"]))
                except Exception:
                    details = None
            out.append(
                {
                    "id": ev["id"],
                    "account_id": ev.get("account_id"),
                    "alias": acc_map.get(ev["account_id"]) if ev.get("account_id") else None,
                    "event_type": ev["event_type"],
                    "status": ev["status"],
                    "details": details,
                    "created_at": ev["created_at"],
                }
            )
        return {"ok": True, "events": out}

    @app.get("/api/jobs")
    def api_list_jobs(limit: int = Query(default=50, ge=1, le=100)) -> dict[str, Any]:
        return {"ok": True, "jobs": rt.jobs.list_jobs(limit=limit)}

    @app.get("/api/jobs/{job_id}")
    def api_get_job(job_id: str) -> dict[str, Any]:
        job = rt.jobs.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return {"ok": True, "job": job}

    # ---- Settings & Router ----

    @app.get("/api/settings")
    def api_get_settings() -> dict[str, Any]:
        return {
            "ok": True,
            "settings": rt.settings_store.load().to_dict(),
            "router": rt.router.status() if rt.router is not None else None,
            "gateway": rt.gateway.status() if rt.gateway is not None else None,
            "herosms": _get_herosms_info(rt, refresh=False),
        }

    @app.patch("/api/settings")
    async def api_patch_settings(req: SettingsPatchRequest) -> dict[str, Any]:
        changes = {k: v for k, v in req.model_dump().items() if v is not None}
        if not changes:
            return {"ok": True, "settings": rt.settings_store.load().to_dict()}

        prev = rt.settings_store.load()
        try:
            updated = rt.settings_store.update(**changes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        if "router_port" in changes and rt.router is not None and updated.router_port != prev.router_port:
            try:
                await rt.router.rebind(updated.router_port)
            except Exception as exc:
                rt.settings_store.update(router_port=prev.router_port)
                raise HTTPException(
                    status_code=409,
                    detail=f"Не удалось переключить порт роутера на {updated.router_port}: {exc}",
                ) from None

        if rt.enable_gateway and rt.gateway is not None:
            if updated.gateway_enabled and not rt.gateway.is_running:
                try:
                    await rt.gateway.start(updated.gateway_port)
                except Exception as exc:
                    rt.settings_store.update(gateway_enabled=prev.gateway_enabled, gateway_port=prev.gateway_port)
                    raise HTTPException(
                        status_code=409,
                        detail=f"Не удалось запустить L7-диспетчер на порту {updated.gateway_port}: {exc}",
                    ) from None
            elif not updated.gateway_enabled and rt.gateway.is_running:
                await rt.gateway.stop()
            elif updated.gateway_enabled and updated.gateway_port != prev.gateway_port:
                try:
                    await rt.gateway.rebind(updated.gateway_port)
                except Exception as exc:
                    rt.settings_store.update(gateway_port=prev.gateway_port)
                    raise HTTPException(
                        status_code=409,
                        detail=f"Не удалось переключить порт L7-диспетчера на {updated.gateway_port}: {exc}",
                    ) from None
                if inspect_codex_gateway_config(rt.codex_dir).get("applied"):
                    apply_gateway_to_codex_config(updated.gateway_port, codex_dir=rt.codex_dir)

        rt.jobs.broadcast("overview_changed", {"action": "settings_updated"})
        return {
            "ok": True,
            "settings": updated.to_dict(),
            "router": rt.router.status() if rt.router is not None else None,
            "gateway": rt.gateway.status() if rt.gateway is not None else None,
        }

    # ---- L7 Gateway (Seamless Auto-Switch) ----

    @app.get("/api/gateway/status")
    def api_gateway_status() -> dict[str, Any]:
        if rt.gateway is None:
            return {"ok": False, "gateway": None}
        return {"ok": True, "gateway": rt.gateway.status()}

    @app.post("/api/gateway/apply-config")
    async def api_gateway_apply_config() -> dict[str, Any]:
        cfg = rt.settings_store.update(gateway_enabled=True)
        if rt.enable_gateway and rt.gateway is not None and not rt.gateway.is_running:
            try:
                await rt.gateway.start(cfg.gateway_port)
            except Exception as exc:
                rt.settings_store.update(gateway_enabled=False)
                raise HTTPException(
                    status_code=409,
                    detail=f"Не удалось запустить L7-диспетчер на порту {cfg.gateway_port}: {exc}",
                ) from None
        codex_cfg = apply_gateway_to_codex_config(cfg.gateway_port, codex_dir=rt.codex_dir)
        rt.jobs.broadcast("overview_changed", {"action": "gateway_config_applied"})
        return {
            "ok": True,
            "codex_config": codex_cfg,
            "gateway": rt.gateway.status() if rt.gateway is not None else None,
            "message": f"Диспетчер запущен на 127.0.0.1:{cfg.gateway_port} и подключён к config.toml.",
        }

    @app.post("/api/gateway/revert-config")
    async def api_gateway_revert_config(req: GatewayRevertRequest | None = None) -> dict[str, Any]:
        body = req or GatewayRevertRequest()
        codex_cfg = revert_gateway_from_codex_config(rt.codex_dir)
        if body.disable_gateway:
            rt.settings_store.update(gateway_enabled=False)
            if rt.gateway is not None and rt.gateway.is_running:
                await rt.gateway.stop()
        rt.jobs.broadcast("overview_changed", {"action": "gateway_config_reverted"})
        return {
            "ok": True,
            "codex_config": codex_cfg,
            "gateway": rt.gateway.status() if rt.gateway is not None else None,
            "message": "Блок Диспетчера удалён из config.toml, исходные настройки восстановлены.",
        }

    # ---- Backup (Export / Import JSON) ----

    @app.get("/api/backup/export")
    def api_backup_export(
        include_env: bool = True,
        include_sessions: bool = True,
        download: bool = True,
    ):
        payload = export_backup(
            rt.settings,
            rt.db,
            include_env=include_env,
            include_sessions=include_sessions,
        )
        if download:
            date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            filename = f"codex-mgr-backup-{date_tag}.json"
            body_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            return Response(
                content=body_bytes,
                media_type="application/json; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "no-store",
                },
            )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.post("/api/backup/import")
    async def api_backup_import(req: BackupImportRequest) -> dict[str, Any]:
        prev_settings = rt.settings_store.load()
        try:
            summary = import_backup(
                rt.settings,
                rt.db,
                req.payload,
                mode=req.mode,
                reset_aliasmode_profiles=req.reset_aliasmode_profiles,
                include_env=req.include_env,
                include_sessions=req.include_sessions,
            )
        except BackupError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        # Refresh in-memory settings from updated .env if env keys were imported
        if summary.get("env_keys_updated"):
            from dotenv import dotenv_values

            env_vals = dotenv_values(rt.settings.root_dir / ".env")
            new_hero_key = str(env_vals.get("HERO_SMS_API_KEY") or rt.settings.herosms_api_key or "").strip()
            new_am_url = str(env_vals.get("ALIASMODE_API_URL") or rt.settings.aliasmode_api_url).strip().rstrip("/")
            new_cli_bin = str(env_vals.get("CODEX_CLI_BIN") or rt.settings.codex_cli_bin).strip()
            rt.settings = Settings(
                root_dir=rt.settings.root_dir,
                data_dir=rt.settings.data_dir,
                db_path=rt.settings.db_path,
                proxies_file=rt.settings.proxies_file,
                accounts_dir=rt.settings.accounts_dir,
                aliasmode_api_url=new_am_url,
                herosms_api_key=new_hero_key,
                herosms_countries=rt.settings.herosms_countries,
                herosms_max_price=rt.settings.herosms_max_price,
                codex_cli_bin=new_cli_bin,
                app_settings_path=rt.settings.app_settings_path,
            )
            rt.herosms_cache = {}
            rt.herosms_cached_monotonic = 0.0
            rt.aliasmode_cache = {}
            rt.aliasmode_cached_monotonic = 0.0

        new_app_cfg = rt.settings_store.load()
        if rt.router is not None and new_app_cfg.router_port != prev_settings.router_port:
            try:
                await rt.router.rebind(new_app_cfg.router_port)
            except Exception as exc:
                summary["warnings"].append(
                    f"Порт роутера ({new_app_cfg.router_port}) занят или недоступен: {exc}"
                )

        _sync_router_to_active(rt)
        rt.jobs.broadcast("overview_changed", {"action": "backup_imported"})
        return strip_secrets(summary)

    # ---- Setup (CLI & Agent Skills) ----

    @app.get("/api/setup/status")
    def api_setup_status(refresh_aliasmode: bool = False) -> dict[str, Any]:
        return {
            "ok": True,
            **get_setup_status(rt.settings),
            "aliasmode": _get_aliasmode_info(rt, refresh=refresh_aliasmode),
        }

    @app.post("/api/setup/install-skill")
    def api_setup_install_skill(req: InstallSkillRequest | None = None) -> dict[str, Any]:
        body = req or InstallSkillRequest()
        try:
            res = install_cli_and_skills(
                rt.settings,
                targets=body.targets,
                install_cli=body.install_cli,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {
            **res,
            "status": get_setup_status(rt.settings),
        }

    # ---- Updates (GitHub Releases) ----

    @app.get("/api/updates/check")
    def api_updates_check(force: bool = False) -> dict[str, Any]:
        return _get_update_info(rt, force=force)

    @app.post("/api/updates/skill")
    def api_updates_skill() -> dict[str, Any]:
        try:
            res = update_skill_from_github(rt.settings)
        except UpdateError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from None
        return {
            **res,
            "status": get_setup_status(rt.settings),
        }

    @app.post("/api/updates/apply")
    def api_updates_apply(req: ApplyUpdateRequest | None = None) -> dict[str, Any]:
        body = req or ApplyUpdateRequest()
        try:
            job = rt.jobs.submit(
                "app_update",
                "CodexManager",
                lambda ctx: apply_dmg_update(
                    rt.settings,
                    dmg_url=body.dmg_url,
                    relaunch=body.relaunch,
                    progress_cb=ctx.set_progress,
                ),
                initial_message="Запуск обновления CodexManager...",
                exclusive_target=True,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "job": job}

    # ---- SSE Stream ----

    @app.get("/api/stream")
    async def api_stream(request: Request) -> StreamingResponse:
        sub_q = rt.jobs.subscribe()

        async def _event_gen():
            try:
                yield f"data: {json.dumps({'type': 'connected', 'ts': utc_now_iso()}, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.to_thread(sub_q.get, True, 15.0)
                        yield f"data: {json.dumps(strip_secrets(evt), ensure_ascii=False)}\n\n"
                    except queue.Empty:
                        yield f"data: {json.dumps({'type': 'ping', 'ts': utc_now_iso()}, ensure_ascii=False)}\n\n"
            finally:
                rt.jobs.unsubscribe(sub_q)

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---- Static Frontend Bundle ----

    resolved_static = static_dir or STATIC_DIR
    assets_dir = resolved_static / "assets"
    if assets_dir.exists() and assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse({"ok": False, "detail": "Not found"}, status_code=404)
        candidate = (resolved_static / full_path).resolve()
        try:
            candidate.relative_to(resolved_static.resolve())
        except ValueError:
            raise HTTPException(status_code=404, detail="Not found") from None
        if full_path and candidate.exists() and candidate.is_file():
            return FileResponse(str(candidate))
        index_html = resolved_static / "index.html"
        if index_html.exists():
            return FileResponse(str(index_html))
        return JSONResponse(
            {"ok": True, "message": "CodexManager API running. Build frontend into src/codex_mgr/web/static/."},
            status_code=200,
        )

    return app
