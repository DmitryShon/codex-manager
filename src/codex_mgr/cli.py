from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from codex_mgr.backup import (
    BackupError,
    export_backup,
    import_backup,
    load_backup_file,
    write_backup_file,
)
from codex_mgr.browser.aliasmode import AliasModeDriver, AliasModeError, AliasModeUnavailableError
from codex_mgr.installer import get_setup_status, install_cli_and_skills
from codex_mgr.updater import UpdateError, apply_dmg_update, check_for_updates, update_skill_from_github
from codex_mgr.checker import (
    DEFAULT_PROBE_MODEL,
    MILD_THROTTLE_COOLDOWN_HOURS,
    THROTTLE_LATENCY_MS,
    THROTTLE_QUEUE_WAIT_MS,
    check_account_http,
    compute_escalated_cooldown_hours,
    is_capacity_overload_error,
    is_openai_peak_window,
    quota_updates_from_result,
)
from codex_mgr.config import Settings, account_dir, ensure_data_dirs, load_settings
from codex_mgr.db import VaultDB, utc_now_iso
from codex_mgr.settings_store import SettingsStore
from codex_mgr.flows.codex_oauth import run_codex_oauth_flow, run_manual_codex_oauth_flow
from codex_mgr.flows.common import (
    FlowResult,
    capture_headless_screenshot_if_needed,
    connect_cdp_page,
    reopen_visible_on_takeover,
)
from codex_mgr.flows.credentials import (
    run_change_email_flow,
    run_change_password_flow,
    run_check_email_ready_flow,
    run_logout_all_flow,
)
from codex_mgr.flows.login import run_login_flow
from codex_mgr.flows.passkey import run_bind_passkey_flow, run_clear_passkeys_flow
from codex_mgr.flows.phone import run_bind_phone_flow
from codex_mgr.flows.rotate_2fa import run_rotate_2fa_flow
from codex_mgr.gateway import (
    apply_gateway_to_codex_config,
    inspect_codex_gateway_config,
    revert_gateway_from_codex_config,
)
from codex_mgr.herosms import HeroSMSClient, HeroSMSError
from codex_mgr.passkey import has_passkey
from codex_mgr.oauth import (
    OAuthError,
    decode_jwt_exp,
    load_codex_auth_file,
    refresh_oauth_tokens,
    save_codex_auth_files,
)
from codex_mgr.proxy import ParsedProxy, check_proxy, load_proxy_lines, parse_proxy, scan_proxies
from codex_mgr.switcher import (
    detect_active_alias,
    launch_codex_app,
    push_account_auth_if_active,
    switch_account,
)
from codex_mgr.totp import build_otpauth_uri, extract_secret, generate_code, render_qr_ascii, save_qr_png

app = typer.Typer(help="Локальный менеджер аккаунтов Codex/ChatGPT с AliasMode и per-account HTTP-прокси.")
proxy_app = typer.Typer(help="Управление пулом HTTP-прокси и сканирование скорости до OpenAI.")
acc_app = typer.Typer(help="Управление аккаунтами OpenAI/Codex, 2FA, OAuth и квотами.")
backup_app = typer.Typer(help="Полный экспорт и импорт аккаунтов, проксей, токенов и настроек в один JSON.")
skill_app = typer.Typer(help="Установка глобального CLI и универсального скилла для AI-агентов (Antigravity, Codex).")
update_app = typer.Typer(help="Проверка и установка обновлений CodexManager и SKILL.md с GitHub Releases.")
gateway_app = typer.Typer(help="L7-диспетчер автопереключения аккаунтов Codex (1:1:1 прокси + sticky sessions).")
app.add_typer(proxy_app, name="proxy")
app.add_typer(acc_app, name="acc")
app.add_typer(backup_app, name="backup")
app.add_typer(skill_app, name="skill")
app.add_typer(update_app, name="update")
app.add_typer(gateway_app, name="gateway")

console = Console()


def _ctx() -> tuple[Settings, VaultDB]:
    settings = load_settings()
    ensure_data_dirs(settings)
    db = VaultDB(settings.db_path)
    db.init_schema()
    return settings, db


def _emit_json(payload: dict[str, Any]) -> None:
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _mask_proxy_row(row: dict[str, Any]) -> dict[str, Any]:
    masked = (
        f"http://{row['username']}:***@{row['host']}:{row['port']}"
        if row.get("username")
        else f"http://{row['host']}:{row['port']}"
    )
    return {
        "id": row["id"],
        "proxy": masked,
        "host": row["host"],
        "port": row["port"],
        "exit_ip": row.get("exit_ip"),
        "country": row.get("country"),
        "timezone": row.get("timezone"),
        "is_hosting": bool(row.get("is_hosting")),
        "openai_latency_ms": row.get("openai_latency_ms"),
        "verdict": row.get("verdict"),
        "verdict_reason": row.get("verdict_reason"),
        "assigned_alias": row.get("assigned_alias"),
        "last_checked_at": row.get("last_checked_at"),
    }


def _sanitize_account(acc: dict[str, Any], proxy_row: dict[str, Any] | None = None) -> dict[str, Any]:
    out = {
        "id": acc["id"],
        "alias": acc["alias"],
        "email": acc["email"],
        "has_totp": bool(acc.get("totp_secret")),
        "phone": acc.get("phone"),
        "proxy_id": acc.get("proxy_id"),
        "proxy": _mask_proxy_row(proxy_row)["proxy"] if proxy_row else None,
        "aliasmode_profile_id": acc.get("aliasmode_profile_id"),
        "status": acc.get("status"),
        "plan_type": acc.get("plan_type"),
        "subscription_expires_at": acc.get("subscription_expires_at"),
        "quota_5h_used_pct": acc.get("quota_5h_used_pct"),
        "quota_weekly_used_pct": acc.get("quota_weekly_used_pct"),
        "token_expires_at": acc.get("token_expires_at"),
        "first_login_at": acc.get("first_login_at"),
        "email_change_after": acc.get("email_change_after"),
        "email_change_ready": bool(acc.get("email_change_ready")),
        "cooldown_until": acc.get("cooldown_until"),
        "notes": acc.get("notes"),
        "purchase_info": acc.get("purchase_info"),
        "auto_switch_enabled": bool(
            1 if acc.get("auto_switch_enabled") is None else acc.get("auto_switch_enabled")
        ),
        "post_jail": bool(int(acc.get("post_jail") or 0)),
        "created_at": acc.get("created_at"),
        "updated_at": acc.get("updated_at"),
    }
    return out


def _parsed_from_row(row: dict[str, Any]) -> ParsedProxy:
    return ParsedProxy(
        raw_url=row["raw_url"],
        host=row["host"],
        port=int(row["port"]),
        username=row.get("username"),
        password=row.get("password"),
    )


def _resolve_proxy_arg(db: VaultDB, proxy_or_id: str) -> dict[str, Any]:
    raw = proxy_or_id.strip()
    if raw.isdigit():
        row = db.get_proxy(int(raw))
        if not row:
            raise ValueError(f"Прокси с id={raw} не найдена в vault.db")
        return row
    parsed = parse_proxy(raw)
    existing = db.get_proxy_by_url(parsed.raw_url)
    if existing:
        return existing
    pid = db.upsert_proxy(
        raw_url=parsed.raw_url,
        host=parsed.host,
        port=parsed.port,
        username=parsed.username,
        password=parsed.password,
    )
    row = db.get_proxy(pid)
    assert row is not None
    return row


def _require_account(db: VaultDB, alias: str, as_json: bool) -> dict[str, Any]:
    acc = db.get_account(alias)
    if not acc:
        msg = f"Аккаунт '{alias}' не найден."
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    return acc


def _check_cooldown_block(db: VaultDB, acc: dict[str, Any], force: bool, as_json: bool) -> bool:
    if force:
        return False
    in_cd, until = db.is_in_cooldown(acc)
    if not in_cd:
        return False
    payload = {
        "ok": False,
        "status": "blocked_by_cooldown",
        "account": acc["alias"],
        "cooldown_until": until,
        "message": f"Аккаунт '{acc['alias']}' в cooldown до {until}. Используйте --force или `acc cooldown --clear`.",
    }
    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[yellow]{payload['message']}[/yellow]")
    return True


def _require_profile_session(
    settings: Settings,
    db: VaultDB,
    acc: dict[str, Any],
    as_json: bool,
    *,
    headless: bool = False,
):
    profile_id = acc.get("aliasmode_profile_id")
    try:
        with AliasModeDriver(settings.aliasmode_api_url) as drv:
            if not profile_id:
                proxy_id = acc.get("proxy_id")
                proxy_row = db.get_proxy(int(proxy_id)) if proxy_id is not None else None
                if not proxy_row:
                    msg = (
                        f"У аккаунта '{acc['alias']}' не заданы ни профиль AliasMode, ни прокси. "
                        "Назначьте прокси через `codex-mgr acc set-proxy`."
                    )
                    if as_json:
                        _emit_json({"ok": False, "status": "error", "account": acc["alias"], "message": msg})
                    else:
                        console.print(f"[red]{msg}[/red]")
                    raise typer.Exit(code=1)
                profile_id = drv.create_profile(name=acc["alias"], proxy=_parsed_from_row(proxy_row))
                db.update_account(acc["alias"], aliasmode_profile_id=profile_id)
                acc["aliasmode_profile_id"] = profile_id
            return drv.open_profile(profile_id, headless=headless)
    except AliasModeUnavailableError as exc:
        msg = str(exc)
        if as_json:
            _emit_json(
                {
                    "ok": False,
                    "status": "aliasmode_unavailable",
                    "account": acc["alias"],
                    "message": msg,
                }
            )
        else:
            console.print(f"[yellow]{msg}[/yellow]")
        raise typer.Exit(code=1)
    except AliasModeError as exc:
        msg = f"Ошибка открытия профиля AliasMode ({profile_id or 'new'}): {exc}"
        if as_json:
            _emit_json({"ok": False, "status": "error", "account": acc["alias"], "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)


def _maybe_reopen_visible(settings: Settings, session: Any, res: FlowResult) -> FlowResult:
    if not getattr(session, "headless", False) or res.status not in ("needs_human", "needs_agent"):
        return res
    with AliasModeDriver(settings.aliasmode_api_url) as drv:
        return reopen_visible_on_takeover(drv, session, res)


def _output_flow_result(res: FlowResult, as_json: bool, extra_strip_keys: tuple[str, ...] = ("totp_secret",)) -> None:
    d = res.to_dict()
    if extra_strip_keys and isinstance(d.get("data"), dict):
        d["data"] = {k: v for k, v in d["data"].items() if k not in extra_strip_keys}
    if as_json:
        _emit_json(d)
    else:
        color = "green" if res.ok else ("yellow" if res.status in ("needs_human", "needs_agent") else "red")
        console.print(f"[{color}][{res.status}][/{color}] {res.message}")
        if res.current_url:
            console.print(f"URL: {res.current_url}")
        if res.cdp_url and not res.ok:
            console.print(f"Profile: {res.profile_id} | Next: {res.next_action}")


# ======================== PROXY COMMANDS ========================


@proxy_app.command("import")
def proxy_import(
    file: Path = typer.Argument(..., help="Путь к файлу со списком HTTP-прокси"),
    as_json: bool = typer.Option(False, "--json", help="Вывод в формате JSON"),
) -> None:
    _, db = _ctx()
    if not file.exists():
        msg = f"Файл не найден: {file}"
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    parsed_list = load_proxy_lines(file)
    ids: list[int] = []
    for p in parsed_list:
        pid = db.upsert_proxy(
            raw_url=p.raw_url,
            host=p.host,
            port=p.port,
            username=p.username,
            password=p.password,
        )
        ids.append(pid)

    db.log_event(None, "proxy_import", "ok", {"count": len(ids), "file": str(file)})
    if as_json:
        _emit_json({"ok": True, "imported": len(ids), "ids": ids})
    else:
        console.print(f"[green]Импортировано прокси: {len(ids)}[/green]")


@proxy_app.command("check")
def proxy_check_cmd(
    proxy_str: str = typer.Argument(..., help="Строка прокси (любой поддерживаемый формат)"),
    timeout: float = typer.Option(8.0, "--timeout", help="Таймаут запроса в секундах"),
    max_latency_ms: int | None = typer.Option(None, "--max-latency-ms", help="Отсекать прокси медленнее N мс"),
    as_json: bool = typer.Option(False, "--json", help="Вывод в формате JSON"),
) -> None:
    _, db = _ctx()
    parsed = parse_proxy(proxy_str)
    res = check_proxy(parsed, timeout=timeout, max_latency_ms=max_latency_ms)
    pid = db.upsert_proxy(
        raw_url=parsed.raw_url,
        host=parsed.host,
        port=parsed.port,
        username=parsed.username,
        password=parsed.password,
        exit_ip=res.exit_ip,
        country=res.country,
        timezone_name=res.timezone,
        is_hosting=res.is_hosting,
        openai_latency_ms=res.openai_latency_ms,
        verdict=res.verdict,
        verdict_reason=res.reason,
        last_checked_at=utc_now_iso(),
    )
    row = db.get_proxy(pid)
    assert row is not None
    payload = {"ok": res.verdict in ("good", "warn"), "proxy": _mask_proxy_row(row)}
    if as_json:
        _emit_json(payload)
    else:
        console.print(
            f"{parsed.masked_url} -> verdict=[bold]{res.verdict}[/bold] ({res.reason}), "
            f"openai={res.openai_latency_ms}ms, country={res.country}, tz={res.timezone}"
        )


@proxy_app.command("scan")
def proxy_scan_cmd(
    file: Path | None = typer.Argument(None, help="Опциональный файл прокси (по умолчанию из БД или data/proxies.txt)"),
    concurrency: int = typer.Option(10, "--concurrency", help="Количество параллельных воркеров"),
    timeout: float = typer.Option(8.0, "--timeout", help="Таймаут одного запроса в секундах"),
    max_latency_ms: int | None = typer.Option(None, "--max-latency-ms", help="Отсекать прокси медленнее N мс"),
    top: int | None = typer.Option(None, "--top", help="Оставить в топе не более N лучших прокси (при --prune-bad)"),
    prune_bad: bool = typer.Option(False, "--prune-bad", help="Удалить из БД неиспользуемые dead/burned/лишние прокси"),
    rewrite_file: bool = typer.Option(False, "--rewrite-file", help="Перезаписать файл прокси только отобранными"),
    as_json: bool = typer.Option(False, "--json", help="Вывод в формате JSON"),
) -> None:
    settings, db = _ctx()
    target_file = file
    proxies: list[ParsedProxy] = []

    if target_file is not None:
        if not target_file.exists():
            msg = f"Файл не найден: {target_file}"
            if as_json:
                _emit_json({"ok": False, "error": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)
        proxies = load_proxy_lines(target_file)
    else:
        existing = db.list_proxies()
        if existing:
            proxies = [_parsed_from_row(r) for r in existing]
        elif settings.proxies_file.exists():
            target_file = settings.proxies_file
            proxies = load_proxy_lines(target_file)

    if not proxies:
        msg = "Нет прокси для сканирования."
        if as_json:
            _emit_json({"ok": False, "error": msg, "proxies": []})
        else:
            console.print(f"[yellow]{msg}[/yellow]")
        raise typer.Exit(code=1)

    results = scan_proxies(proxies, concurrency=concurrency, timeout=timeout, max_latency_ms=max_latency_ms)
    now_iso = utc_now_iso()
    saved_ids: list[tuple[int, str, str]] = []
    for r in results:
        pid = db.upsert_proxy(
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
        saved_ids.append((pid, r.verdict, r.proxy.raw_url))

    pruned_count = 0
    kept_raw_urls: list[str] = []
    usable = [(pid, v, url) for pid, v, url in saved_ids if v in ("good", "warn")]
    if top is not None and top > 0:
        usable = usable[:top]
    keep_ids = {pid for pid, _, _ in usable}
    kept_raw_urls = [url for _, _, url in usable]

    if prune_bad:
        pruned_count = db.delete_unused_proxies(keep_ids=keep_ids if keep_ids else None)

    if rewrite_file and target_file is not None and kept_raw_urls:
        lines = []
        for url in kept_raw_urls:
            p = parse_proxy(url)
            if p.username is not None and p.password is not None:
                lines.append(f"{p.host}:{p.port}:{p.username}:{p.password}")
            else:
                lines.append(f"{p.host}:{p.port}")
        tmp_f = target_file.with_suffix(target_file.suffix + ".tmp")
        tmp_f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(tmp_f, 0o600)
        os.replace(tmp_f, target_file)
        os.chmod(target_file, 0o600)

    counts = {
        "good": sum(1 for r in results if r.verdict == "good"),
        "warn": sum(1 for r in results if r.verdict == "warn"),
        "burned": sum(1 for r in results if r.verdict == "burned"),
        "dead": sum(1 for r in results if r.verdict == "dead"),
    }
    rows = [_mask_proxy_row(r) for r in db.list_proxies()]
    db.log_event(None, "proxy_scan", "ok", {"total": len(results), **counts, "pruned": pruned_count})

    if as_json:
        _emit_json(
            {
                "ok": True,
                "scanned": len(results),
                "summary": counts,
                "pruned": pruned_count,
                "proxies": rows,
            }
        )
        return

    table = Table(title=f"Proxy Scan ({len(results)} checked, pruned={pruned_count})")
    table.add_column("ID", justify="right")
    table.add_column("Proxy")
    table.add_column("Verdict")
    table.add_column("OpenAI ms", justify="right")
    table.add_column("Country")
    table.add_column("Timezone")
    table.add_column("Reason")
    table.add_column("Owner")
    for row in rows:
        table.add_row(
            str(row["id"]),
            row["proxy"],
            str(row["verdict"]),
            str(row["openai_latency_ms"] if row["openai_latency_ms"] is not None else "-"),
            str(row["country"] or "-"),
            str(row["timezone"] or "-"),
            str(row["verdict_reason"] or "-"),
            str(row["assigned_alias"] or "-"),
        )
    console.print(table)


@proxy_app.command("list")
def proxy_list_cmd(
    free_only: bool = typer.Option(False, "--free-only", help="Показать только непривязанные прокси"),
    as_json: bool = typer.Option(False, "--json", help="Вывод в формате JSON"),
) -> None:
    _, db = _ctx()
    rows = [_mask_proxy_row(r) for r in db.list_proxies(free_only=free_only)]
    if as_json:
        _emit_json({"ok": True, "proxies": rows})
        return
    table = Table(title="Proxies")
    table.add_column("ID", justify="right")
    table.add_column("Proxy")
    table.add_column("Verdict")
    table.add_column("OpenAI ms", justify="right")
    table.add_column("Country")
    table.add_column("Owner")
    for row in rows:
        table.add_row(
            str(row["id"]),
            row["proxy"],
            str(row["verdict"]),
            str(row["openai_latency_ms"] if row["openai_latency_ms"] is not None else "-"),
            str(row["country"] or "-"),
            str(row["assigned_alias"] or "-"),
        )
    console.print(table)


# ======================== ACCOUNT COMMANDS ========================


@acc_app.command("add")
def acc_add(
    alias: str = typer.Argument(..., help="Короткий алиас аккаунта (напр. acc01)"),
    email: str = typer.Option(..., "--email", help="Email аккаунта"),
    password: str = typer.Option("", "--password", help="Пароль аккаунта (необязателен при --no-create-profile)"),
    totp: str | None = typer.Option(None, "--totp", help="Base32-секрет или otpauth:// URI"),
    proxy: str | None = typer.Option(None, "--proxy", help="Строка прокси или ID из vault.db"),
    auto_proxy: bool = typer.Option(False, "--auto-proxy", help="Автоматически выбрать лучшую свободную прокси"),
    profile_id: str | None = typer.Option(None, "--profile-id", help="Привязать существующий ID профиля AliasMode"),
    no_create_profile: bool = typer.Option(False, "--no-create-profile", help="Не создавать профиль в AliasMode"),
    notes: str | None = typer.Option(None, "--notes", help="Заметка"),
    purchase: str | None = typer.Option(None, "--purchase", help="Цена / способ покупки (напр. 'FunPay · 200₽')"),
    auto_switch: bool = typer.Option(True, "--auto-switch/--no-auto-switch", help="Включить аккаунт в пул автопереключения L7 Gateway"),
    as_json: bool = typer.Option(False, "--json", help="Вывод в формате JSON"),
) -> None:
    if not password and not no_create_profile:
        msg = "Укажите --password (или передайте --no-create-profile для личного аккаунта без AliasMode)."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    settings, db = _ctx()
    bl_entry = db.get_blacklist_entry(email)
    if bl_entry is not None:
        msg = f"Email '{email}' в чёрном списке (причина: {bl_entry['reason']}, с {bl_entry['created_at']}) — добавление и вход заблокированы."
        if as_json:
            _emit_json({"ok": False, "status": "blacklisted", "email": email, "reason": bl_entry["reason"], "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    # Check duplicates BEFORE creating any AliasMode profile (prevent orphan profiles)
    if db.get_account(alias) is not None:
        msg = f"Аккаунт с алиасом '{alias}' уже существует в vault.db."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    existing_email = db.get_account_by_email(email)
    if existing_email is not None:
        msg = f"Email '{email}' уже привязан к аккаунту '{existing_email['alias']}'."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    warning: str | None = None
    proxy_row: dict[str, Any] | None = None

    if proxy and auto_proxy:
        msg = "Укажите либо --proxy, либо --auto-proxy, но не оба сразу."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    if auto_proxy:
        proxy_row = db.pick_best_free_proxy()
        if not proxy_row:
            msg = "Нет свободных прокси со статусом good/warn. Запустите `codex-mgr proxy scan`."
            if as_json:
                _emit_json({"ok": False, "error": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)
        if proxy_row.get("verdict") == "warn":
            warning = "Выбрана датацентровая прокси (verdict=warn), т.к. свободные good закончились."
    elif proxy:
        try:
            proxy_row = _resolve_proxy_arg(db, proxy)
        except ValueError as exc:
            if as_json:
                _emit_json({"ok": False, "error": str(exc)})
            else:
                console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)

        if proxy_row.get("assigned_alias"):
            msg = f"Прокси id={proxy_row['id']} уже занята аккаунтом '{proxy_row['assigned_alias']}' (правило 1:1)."
            if as_json:
                _emit_json({"ok": False, "error": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)

        if proxy_row.get("verdict") == "unchecked" and not no_create_profile:
            parsed_p = _parsed_from_row(proxy_row)
            chk = check_proxy(parsed_p)
            pid = db.upsert_proxy(
                raw_url=parsed_p.raw_url,
                host=parsed_p.host,
                port=parsed_p.port,
                username=parsed_p.username,
                password=parsed_p.password,
                exit_ip=chk.exit_ip,
                country=chk.country,
                timezone_name=chk.timezone,
                is_hosting=chk.is_hosting,
                openai_latency_ms=chk.openai_latency_ms,
                verdict=chk.verdict,
                verdict_reason=chk.reason,
                last_checked_at=utc_now_iso(),
            )
            proxy_row = db.get_proxy(pid)
            assert proxy_row is not None

        if proxy_row.get("verdict") in ("dead", "burned"):
            msg = (
                f"Прокси id={proxy_row['id']} имеет статус '{proxy_row['verdict']}' "
                f"({proxy_row.get('verdict_reason') or 'unusable'}) и не может быть привязана."
            )
            if as_json:
                _emit_json({"ok": False, "error": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)

        if proxy_row.get("verdict") == "warn":
            warning = "Выбрана датацентровая прокси (verdict=warn)."

    norm_totp = extract_secret(totp) if totp else None
    resolved_profile_id = profile_id

    if not resolved_profile_id and not no_create_profile and proxy_row is not None:
        try:
            with AliasModeDriver(settings.aliasmode_api_url) as drv:
                resolved_profile_id = drv.create_profile(alias, _parsed_from_row(proxy_row), group="codex")
        except AliasModeError as exc:
            msg = f"Не удалось создать Chromium-профиль в AliasMode: {exc}"
            if as_json:
                _emit_json({"ok": False, "error": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)

    try:
        acc_id = db.create_account(
            alias=alias,
            email=email,
            password=password,
            proxy_id=proxy_row["id"] if proxy_row else None,
            totp_secret=norm_totp,
            aliasmode_profile_id=resolved_profile_id,
            notes=notes.strip() if notes and notes.strip() else None,
            purchase_info=purchase.strip() if purchase and purchase.strip() else None,
            auto_switch_enabled=auto_switch,
        )
    except Exception as exc:
        msg = f"Не удалось создать аккаунт '{alias}': {exc}"
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    account_dir(settings, alias)
    db.log_event(acc_id, "account_add", "ok", {"proxy_id": proxy_row["id"] if proxy_row else None})
    acc = db.get_account(alias)
    assert acc is not None
    payload: dict[str, Any] = {"ok": True, "account": _sanitize_account(acc, proxy_row)}
    if warning:
        payload["warning"] = warning

    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]Аккаунт '{alias}' создан (profile={resolved_profile_id or '-'})[/green]")
        if warning:
            console.print(f"[yellow]{warning}[/yellow]")


@acc_app.command("edit")
def acc_edit(
    alias: str = typer.Argument(..., help="Алиас аккаунта"),
    purchase: str | None = typer.Option(None, "--purchase", help="Цена / способ покупки (пустая строка очищает)"),
    notes: str | None = typer.Option(None, "--notes", help="Свободная заметка (пустая строка очищает)"),
    auto_switch: bool | None = typer.Option(
        None,
        "--auto-switch/--no-auto-switch",
        help="Включить или исключить аккаунт из пула автопереключения L7 Gateway",
    ),
    post_jail: bool | None = typer.Option(
        None,
        "--post-jail/--clear-post-jail",
        help="Пометить аккаунт как «После джейла» (2-й приоритет в L7 Gateway) или снять метку",
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _, db = _ctx()
    acc = _require_account(db, alias, as_json)
    updates: dict[str, Any] = {}
    if purchase is not None:
        updates["purchase_info"] = purchase.strip() or None
    if notes is not None:
        updates["notes"] = notes.strip() or None
    if auto_switch is not None:
        updates["auto_switch_enabled"] = 1 if auto_switch else 0
    if post_jail is not None:
        updates["post_jail"] = 1 if post_jail else 0
    if updates:
        db.update_account(alias, **updates)
    updated = db.get_account(alias)
    assert updated is not None
    proxy_row = db.get_proxy(updated["proxy_id"]) if updated.get("proxy_id") else None
    payload = {"ok": True, "account": _sanitize_account(updated, proxy_row)}
    if as_json:
        _emit_json(payload)
    else:
        pool_label = "в пуле авто" if updated.get("auto_switch_enabled", 1) else "вне пула авто"
        purchase_suffix = f", {updated['purchase_info']}" if updated.get("purchase_info") else ""
        console.print(f"[green]Обновлён '{alias}'[/green] ({pool_label}{purchase_suffix})")


@acc_app.command("set-proxy")
def acc_set_proxy(
    alias: str = typer.Argument(...),
    proxy_or_id: str = typer.Argument(..., help="Строка прокси или ID из vault.db"),
    force: bool = typer.Option(False, "--force", help="Разрешить привязку даже при статусе dead/burned"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    try:
        proxy_row = _resolve_proxy_arg(db, proxy_or_id)
    except Exception as exc:
        msg = f"Не удалось распознать прокси: {exc}"
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    if not force and proxy_row.get("verdict") in ("dead", "burned"):
        msg = (
            f"Прокси id={proxy_row['id']} имеет статус '{proxy_row['verdict']}' "
            f"({proxy_row.get('verdict_reason') or 'unusable'}). Используйте другую прокси или --force."
        )
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    try:
        db.set_account_proxy(alias, proxy_row["id"])
    except Exception as exc:
        msg = f"Не удалось привязать прокси: {exc}"
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    profile_updated = False
    aliasmode_warning: str | None = None
    if acc.get("aliasmode_profile_id"):
        try:
            with AliasModeDriver(settings.aliasmode_api_url) as drv:
                drv.update_profile_proxy(acc["aliasmode_profile_id"], _parsed_from_row(proxy_row))
            profile_updated = True
        except AliasModeError as exc:
            profile_updated = False
            aliasmode_warning = (
                f"Прокси обновлена в vault.db, но AliasMode-профиль ({acc['aliasmode_profile_id']}) не обновился: {exc}"
            )

    db.log_event(
        acc["id"],
        "set_proxy",
        "ok" if (profile_updated or not acc.get("aliasmode_profile_id")) else "warn",
        {"proxy_id": proxy_row["id"], "profile_updated": profile_updated, "warning": aliasmode_warning},
    )
    payload: dict[str, Any] = {
        "ok": True,
        "alias": alias,
        "proxy": _mask_proxy_row(proxy_row),
        "aliasmode_updated": profile_updated,
    }
    if aliasmode_warning:
        payload["warning"] = aliasmode_warning
    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]Прокси {payload['proxy']['proxy']} привязана к '{alias}'.[/green]")
        if aliasmode_warning:
            console.print(f"[yellow]{aliasmode_warning}[/yellow]")


@acc_app.command("unbind-proxy")
def acc_unbind_proxy(
    alias: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _, db = _ctx()
    acc = _require_account(db, alias, as_json)
    db.set_account_proxy(alias, None)
    db.log_event(acc["id"], "unbind_proxy", "ok", {})
    if as_json:
        _emit_json({"ok": True, "alias": alias, "proxy_id": None})
    else:
        console.print(f"[green]Прокси отвязана от '{alias}'.[/green]")


@acc_app.command("list")
def acc_list(
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _, db = _ctx()
    accounts = db.list_accounts()
    out = []
    for acc in accounts:
        p = db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
        out.append(_sanitize_account(acc, p))

    if as_json:
        _emit_json({"ok": True, "accounts": out})
        return

    table = Table(title=f"Accounts ({len(out)})")
    table.add_column("Alias")
    table.add_column("Email")
    table.add_column("Status")
    table.add_column("Plan")
    table.add_column("5h / Wk %")
    table.add_column("Proxy")
    table.add_column("Profile")
    table.add_column("Cooldown")
    for a in out:
        q5 = "-" if a["quota_5h_used_pct"] is None else f"{a['quota_5h_used_pct']:g}"
        qw = "-" if a["quota_weekly_used_pct"] is None else f"{a['quota_weekly_used_pct']:g}"
        q = f"{q5} / {qw}"
        table.add_row(
            a["alias"],
            a["email"],
            str(a["status"]),
            str(a["plan_type"] or "-"),
            q,
            str(a["proxy"] or "-"),
            str(a["aliasmode_profile_id"] or "-"),
            str(a["cooldown_until"] or "-"),
        )
    console.print(table)


@acc_app.command("show")
def acc_show(
    alias: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    p = db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
    acc_path = settings.accounts_dir / alias
    payload = {
        "ok": True,
        "account": _sanitize_account(acc, p),
        "files": {
            "codex_auth_exists": (acc_path / "codex_auth.json").exists(),
            "web_session_exists": (acc_path / "web_session.json").exists(),
            "qr_png_exists": (acc_path / "2fa_qr.png").exists(),
            "codex_home": str(acc_path / "codex_home"),
        },
        "recent_events": db.list_events(acc["id"], limit=10),
    }
    if as_json:
        _emit_json(payload)
    else:
        console.print_json(json.dumps(payload, ensure_ascii=False))


@acc_app.command("open")
def acc_open(
    alias: str = typer.Argument(...),
    url: str | None = typer.Option(None, "--url", help="Опционально открыть URL"),
    headless: bool = typer.Option(False, "--headless", help="Открыть профиль в теневом (headless) режиме"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    session = _require_profile_session(settings, db, acc, as_json, headless=headless)
    if url:
        with connect_cdp_page(session) as (_, _, page):
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
    payload = {
        "ok": True,
        "alias": alias,
        "profile_id": session.profile_id,
        "cdp_url": session.cdp_url,
        "debug_port": session.debug_port,
        "headless": session.headless,
    }
    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]Открыт профиль {session.profile_id} (port={session.debug_port}, headless={session.headless})[/green]")


def _close_profile_quiet(settings: Settings, profile_id: str | None) -> None:
    if not profile_id:
        return
    try:
        with AliasModeDriver(settings.aliasmode_api_url) as drv:
            drv.close_profile(profile_id)
    except Exception:
        pass


@acc_app.command("close")
def acc_close(
    alias: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    profile_id = acc.get("aliasmode_profile_id")
    if profile_id:
        _close_profile_quiet(settings, profile_id)
    payload = {"ok": True, "alias": alias, "profile_id": profile_id, "closed": bool(profile_id)}
    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]Закрыт профиль {profile_id or '-'} ({alias})[/green]")


@acc_app.command("2fa-code")
def acc_2fa_code(
    alias: str = typer.Argument(...),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if not acc.get("totp_secret"):
        msg = f"У аккаунта '{alias}' не задан totp_secret."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    code, rem = generate_code(acc["totp_secret"])
    payload = {"ok": True, "alias": alias, "code": code, "seconds_remaining": rem}
    if as_json:
        _emit_json(payload)
    else:
        console.print(f"TOTP [{alias}]: [bold green]{code}[/bold green] (осталось {rem}с)")


@acc_app.command("2fa-qr")
def acc_2fa_qr(
    alias: str = typer.Argument(...),
    save_png: bool = typer.Option(False, "--save-png", help="Сохранить PNG в data/accounts/<alias>/2fa_qr.png"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if not acc.get("totp_secret"):
        msg = f"У аккаунта '{alias}' не задан totp_secret."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    uri = build_otpauth_uri(acc["totp_secret"], acc["email"])
    png_path: Path | None = None
    if save_png:
        png_path = save_qr_png(uri, account_dir(settings, alias) / "2fa_qr.png")

    if as_json:
        _emit_json(
            {
                "ok": True,
                "alias": alias,
                "png_path": str(png_path) if png_path else None,
                "message": "QR сгенерирован (секрет не выводится в JSON).",
            }
        )
    else:
        typer.echo(render_qr_ascii(uri))
        if png_path:
            console.print(f"[green]PNG сохранён: {png_path}[/green]")


@acc_app.command("login")
def acc_login(
    alias: str = typer.Argument(...),
    headless: bool = typer.Option(False, "--headless", help="Запустить профиль в headless-режиме (при CAPTCHA откроется видимое окно)"),
    keep_open: bool = typer.Option(False, "--keep-open", help="Не закрывать окно браузера после успешного входа"),
    force: bool = typer.Option(False, "--force", help="Игнорировать активный cooldown"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    session = _require_profile_session(settings, db, acc, as_json, headless=headless)
    acc_path = account_dir(settings, alias)

    with connect_cdp_page(session, new_tab=True) as (_, _, page):
        res = run_login_flow(page, session, acc, acc_path)
        capture_headless_screenshot_if_needed(page, session, res, acc_path)
        if res.ok or res.status == "deactivated":
            page.close()

    res = _maybe_reopen_visible(settings, session, res)

    if res.ok:
        updates: dict[str, Any] = {
            "status": "logged_in",
            "first_login_at": res.data.get("first_login_at"),
            "email_change_after": res.data.get("email_change_after"),
        }
        if res.data.get("plan_type"):
            updates["plan_type"] = res.data["plan_type"]
        if res.data.get("subscription_expires_at"):
            updates["subscription_expires_at"] = res.data["subscription_expires_at"]
        db.update_account(alias, **updates)
        push_account_auth_if_active(settings, db, alias)
        if not keep_open:
            _close_profile_quiet(settings, session.profile_id)
    elif res.status == "deactivated":
        db.update_account(alias, status="deactivated")
        if not keep_open:
            _close_profile_quiet(settings, session.profile_id)

    db.log_event(acc["id"], "login", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("bind-passkey")
def acc_bind_passkey(
    alias: str = typer.Argument(...),
    label: str = typer.Option("Chrome Passkey", "--name", help="Название ключа доступа в OpenAI"),
    headless: bool = typer.Option(False, "--headless"),
    keep_open: bool = typer.Option(False, "--keep-open", help="Не закрывать окно браузера после привязки"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    session = _require_profile_session(settings, db, acc, as_json, headless=headless)
    acc_path = account_dir(settings, alias)

    with connect_cdp_page(session, new_tab=True) as (_, _, page):
        res = run_bind_passkey_flow(page, session, acc, acc_path, label=label)
        capture_headless_screenshot_if_needed(page, session, res, acc_path)
        if res.ok:
            page.close()

    res = _maybe_reopen_visible(settings, session, res)
    if res.ok and not keep_open:
        _close_profile_quiet(settings, session.profile_id)
    db.log_event(acc["id"], "bind_passkey", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("clear-passkeys")
def acc_clear_passkeys(
    alias: str = typer.Argument(...),
    headless: bool = typer.Option(False, "--headless"),
    keep_open: bool = typer.Option(False, "--keep-open", help="Не закрывать окно браузера после удаления"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    session = _require_profile_session(settings, db, acc, as_json, headless=headless)
    acc_path = account_dir(settings, alias)

    with connect_cdp_page(session, new_tab=True) as (_, _, page):
        res = run_clear_passkeys_flow(page, session, acc, acc_path)
        capture_headless_screenshot_if_needed(page, session, res, acc_path)
        if res.ok:
            page.close()

    res = _maybe_reopen_visible(settings, session, res)
    if res.ok and not keep_open:
        _close_profile_quiet(settings, session.profile_id)
    db.log_event(acc["id"], "clear_passkeys", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("onboard")
def acc_onboard(
    alias: str = typer.Argument(..., help="Алиас аккаунта (напр. acc10)"),
    email: str | None = typer.Option(None, "--email", help="Email аккаунта (обязателен для нового)"),
    password: str | None = typer.Option(None, "--password", help="Пароль (обязателен для нового)"),
    totp: str | None = typer.Option(None, "--totp", help="Base32 TOTP-секрет (опционально)"),
    rotate_2fa: bool = typer.Option(
        False,
        "--rotate-2fa",
        help="Полный безопасный цикл смены 2FA: bind-passkey -> rotate-2fa -> clear-passkeys",
    ),
    clear_passkeys: bool = typer.Option(
        True,
        "--clear-passkeys/--keep-passkey",
        help="После --rotate-2fa удалить все Passkeys (по умолчанию ВКЛ)",
    ),
    skip_check: bool = typer.Option(False, "--skip-check", help="Пропустить финальную проверку квот и capacity jail"),
    port: int = typer.Option(1455, "--port", help="Локальный порт OAuth callback"),
    headless: bool = typer.Option(False, "--headless"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Единая команда онбординга в одном окне браузера: add -> login -> [passkey/2fa] -> codex-auth + SMS -> close -> check."""
    settings, db = _ctx()
    steps_log: list[dict[str, Any]] = []

    acc = db.get_account(alias)
    if acc is None:
        if not email or not password:
            msg = f"Аккаунт '{alias}' не найден — для создания укажите --email и --password."
            if as_json:
                _emit_json({"ok": False, "status": "error", "message": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)

        bl = db.get_blacklist_entry(email)
        if bl is not None:
            msg = f"Email '{bl['email']}' находится в чёрном списке (причина: {bl.get('reason') or 'blacklisted'})."
            if as_json:
                _emit_json({"ok": False, "status": "blacklisted", "message": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)

        proxy_row = db.pick_best_free_proxy()
        if not proxy_row:
            msg = "Нет свободных прокси со статусом good/warn. Запустите `codex-mgr proxy scan`."
            if as_json:
                _emit_json({"ok": False, "status": "error", "message": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)

        try:
            with AliasModeDriver(settings.aliasmode_api_url) as drv:
                profile_id = drv.create_profile(alias, _parsed_from_row(proxy_row), group="codex")
        except AliasModeError as exc:
            msg = f"Не удалось создать Chromium-профиль в AliasMode: {exc}"
            if as_json:
                _emit_json({"ok": False, "status": "error", "message": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)

        norm_totp = extract_secret(totp) if totp else None
        acc_id = db.create_account(
            alias=alias,
            email=email,
            password=password,
            proxy_id=proxy_row["id"],
            totp_secret=norm_totp,
            aliasmode_profile_id=profile_id,
        )
        account_dir(settings, alias)
        db.log_event(acc_id, "account_add", "ok", {"proxy_id": proxy_row["id"], "via": "onboard"})
        acc = db.get_account(alias)
        assert acc is not None
        steps_log.append(
            {
                "step": "add",
                "ok": True,
                "status": "ok",
                "profile_id": profile_id,
                "proxy": _mask_proxy_row(proxy_row)["proxy"],
                "proxy_verdict": proxy_row.get("verdict"),
            }
        )
    else:
        if _check_cooldown_block(db, acc, force, as_json):
            return
        if not acc.get("proxy_id"):
            msg = f"У аккаунта '{alias}' не привязана прокси (fail-closed)."
            if as_json:
                _emit_json({"ok": False, "status": "error", "message": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)
        proxy_row = db.get_proxy(acc["proxy_id"])
        assert proxy_row is not None
        steps_log.append({"step": "add", "ok": True, "status": "reused_existing"})

    acc_path = account_dir(settings, alias)
    session = _require_profile_session(settings, db, acc, as_json, headless=headless)

    def _fail_step(step_name: str, res: FlowResult) -> None:
        nonlocal res_final
        res = _maybe_reopen_visible(settings, session, res)
        steps_log.append({"step": step_name, "ok": False, "status": res.status, "message": res.message})
        db.log_event(acc["id"], f"onboard_{step_name}", res.status, {"message": res.message})
        if res.status == "deactivated":
            db.update_account(alias, status="deactivated")
            _close_profile_quiet(settings, session.profile_id)
        payload = {
            "ok": False,
            "status": res.status,
            "failed_step": step_name,
            "account": alias,
            "profile_id": res.profile_id,
            "cdp_url": res.cdp_url,
            "current_url": res.current_url,
            "next_action": res.next_action,
            "message": res.message,
            "steps": steps_log,
        }
        if as_json:
            _emit_json(payload)
        else:
            console.print(f"[yellow]Onboard остановился на шаге '{step_name}' ({res.status}): {res.message}[/yellow]")
        res_final = res

    res_final: FlowResult | None = None
    qr_path: str | None = None
    bound_phone: str | None = acc.get("phone")

    sms_client = HeroSMSClient(settings.herosms_api_key) if settings.herosms_api_key else None
    try:
        with connect_cdp_page(session, new_tab=True) as (_, _, page):
            # 1. Login
            r_login = run_login_flow(page, session, acc, acc_path)
            if not r_login.ok:
                capture_headless_screenshot_if_needed(page, session, r_login, acc_path)
                _fail_step("login", r_login)
                return
            updates: dict[str, Any] = {
                "status": "logged_in",
                "first_login_at": r_login.data.get("first_login_at"),
                "email_change_after": r_login.data.get("email_change_after"),
            }
            if r_login.data.get("plan_type"):
                updates["plan_type"] = r_login.data["plan_type"]
            if r_login.data.get("subscription_expires_at"):
                updates["subscription_expires_at"] = r_login.data["subscription_expires_at"]
            db.update_account(alias, **updates)
            db.log_event(acc["id"], "login", "ok", {"via": "onboard"})
            steps_log.append({"step": "login", "ok": True, "status": "ok", "plan_type": r_login.data.get("plan_type")})

            # 2. Optional safe 2FA rotation (bind-passkey -> rotate-2fa -> clear-passkeys)
            if rotate_2fa:
                r_pk = run_bind_passkey_flow(page, session, acc, acc_path)
                if not r_pk.ok:
                    capture_headless_screenshot_if_needed(page, session, r_pk, acc_path)
                    _fail_step("bind_passkey", r_pk)
                    return
                db.log_event(acc["id"], "bind_passkey", "ok", {"via": "onboard"})
                steps_log.append(
                    {
                        "step": "bind_passkey",
                        "ok": True,
                        "status": "ok",
                        "new_credentials_count": r_pk.data.get("new_credentials_count"),
                    }
                )

                r_2fa = run_rotate_2fa_flow(page, session, acc, acc_path)
                if not r_2fa.ok:
                    capture_headless_screenshot_if_needed(page, session, r_2fa, acc_path)
                    _fail_step("rotate_2fa", r_2fa)
                    return
                if r_2fa.data.get("totp_secret"):
                    db.record_credential_backup(acc["id"], "totp_secret", acc.get("totp_secret"))
                    db.update_account(alias, totp_secret=r_2fa.data["totp_secret"])
                    acc = db.get_account(alias) or acc
                qr_path = r_2fa.data.get("qr_path")
                db.log_event(acc["id"], "rotate_2fa", "ok", {"via": "onboard"})
                steps_log.append({"step": "rotate_2fa", "ok": True, "status": "ok", "qr_path": qr_path})

                if clear_passkeys:
                    r_clr = run_clear_passkeys_flow(page, session, acc, acc_path)
                    if not r_clr.ok:
                        capture_headless_screenshot_if_needed(page, session, r_clr, acc_path)
                        _fail_step("clear_passkeys", r_clr)
                        return
                    db.log_event(acc["id"], "clear_passkeys", "ok", {"via": "onboard"})
                    steps_log.append(
                        {
                            "step": "clear_passkeys",
                            "ok": True,
                            "status": "ok",
                            "removed_count": r_clr.data.get("removed_count"),
                        }
                    )

            # 3. Codex OAuth + automatic Hero-SMS phone binding if requested
            r_oauth = run_codex_oauth_flow(
                page,
                session,
                acc,
                proxy_row["raw_url"],
                acc_path,
                port=port,
                sms_client=sms_client,
                sms_countries=settings.herosms_countries,
                sms_max_price=settings.herosms_max_price,
            )
            if not r_oauth.ok:
                capture_headless_screenshot_if_needed(page, session, r_oauth, acc_path)
                _fail_step("codex_auth", r_oauth)
                return

            oauth_updates: dict[str, Any] = {"status": "codex_ready"}
            if r_oauth.data.get("token_expires_at"):
                oauth_updates["token_expires_at"] = r_oauth.data["token_expires_at"]
            if r_oauth.data.get("phone"):
                oauth_updates["phone"] = r_oauth.data["phone"]
                bound_phone = r_oauth.data["phone"]
            db.update_account(alias, **oauth_updates)
            db.log_event(acc["id"], "codex_auth", "ok", {"via": "onboard"})
            steps_log.append(
                {
                    "step": "codex_auth",
                    "ok": True,
                    "status": "ok",
                    "phone": r_oauth.data.get("phone"),
                    "token_expires_at": r_oauth.data.get("token_expires_at"),
                }
            )
            page.close()
    finally:
        if sms_client is not None:
            sms_client.close()

    # Close browser immediately once browser stages finished
    _close_profile_quiet(settings, session.profile_id)

    # 4. Optional final quota & capacity-jail HTTP check
    check_summary: dict[str, Any] | None = None
    if not skip_check:
        auth_doc = load_codex_auth_file(acc_path)
        if auth_doc and isinstance(auth_doc.get("tokens"), dict):
            tokens = dict(auth_doc["tokens"])
            chk = check_account_http(
                tokens,
                proxy_row["raw_url"],
                probe_jail=True,
                probe_via="deep",
                model=DEFAULT_PROBE_MODEL,
                probe_count=3,
                reasoning="medium",
                account_dir=acc_path,
                codex_cli_bin=settings.codex_cli_bin,
                proxy_timezone=proxy_row.get("timezone"),
            )
            chk_updates = quota_updates_from_result(chk, now_iso=utc_now_iso())
            if chk.status == "healthy" and chk.jail_probe_status != "throttled_suspect":
                chk_updates["status"] = "codex_ready"
            elif chk.status in ("jailed_403", "jailed_timeout", "cooldown") or chk.jail_probe_status == "throttled_suspect":
                chk_updates["status"] = "jailed_403"
                cd_h = compute_escalated_cooldown_hours(db, acc["id"])
                chk_updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(hours=cd_h)).isoformat()
            if chk_updates:
                db.update_account(alias, **chk_updates)
            db.log_event(acc["id"], "check", chk.status, {"via": "onboard"})
            check_summary = {
                "status": chk.status,
                "plan_type": chk.plan_type,
                "quota_5h_used_pct": chk.quota_5h_used_pct,
                "quota_weekly_used_pct": chk.quota_weekly_used_pct,
                "jail_probe_status": chk.jail_probe_status,
                "probe_latencies_ms": chk.probe_latencies_ms,
                "token_hours_left": chk.token_hours_left,
            }
            steps_log.append({"step": "check", "ok": chk.status == "healthy", "status": chk.status})

    final_payload = {
        "ok": True,
        "status": "ok",
        "account": alias,
        "profile_id": session.profile_id,
        "phone": bound_phone,
        "qr_path": qr_path,
        "browser_closed": True,
        "steps": steps_log,
        "check": check_summary,
    }
    if as_json:
        _emit_json(final_payload)
    else:
        console.print(f"[green]Онбординг '{alias}' завершён! Браузер закрыт.[/green]")


@acc_app.command("rotate-2fa")
def acc_rotate_2fa(
    alias: str = typer.Argument(...),
    without_passkey: bool = typer.Option(
        False,
        "--without-passkey",
        help="Разрешить смену 2FA без предварительно привязанного Passkey (небезопасно без доступа к почте)",
    ),
    headless: bool = typer.Option(False, "--headless"),
    keep_open: bool = typer.Option(False, "--keep-open", help="Не закрывать окно браузера после смены 2FA"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    acc_path = account_dir(settings, alias)
    if not without_passkey and not has_passkey(acc_path):
        msg = (
            f"Безопасная блокировка: у '{alias}' не привязан виртуальный Passkey (passkey.json). "
            f"Сначала выполните `codex-mgr acc bind-passkey {alias}`, иначе при step-up OpenAI может потребовать код с почты. "
            "Для принудительного обхода передайте --without-passkey."
        )
        res = FlowResult(
            ok=False,
            status="blocked_no_passkey",
            account=alias,
            profile_id=acc.get("aliasmode_profile_id"),
            cdp_url=None,
            current_url=None,
            next_action="bind_passkey",
            message=msg,
            data={},
        )
        _output_flow_result(res, as_json)
        return

    session = _require_profile_session(settings, db, acc, as_json, headless=headless)

    with connect_cdp_page(session, new_tab=True) as (_, _, page):
        res = run_rotate_2fa_flow(page, session, acc, acc_path)
        capture_headless_screenshot_if_needed(page, session, res, acc_path)
        if res.ok:
            page.close()

    res = _maybe_reopen_visible(settings, session, res)

    if res.ok and res.data.get("totp_secret"):
        db.record_credential_backup(acc["id"], "totp_secret", acc.get("totp_secret"))
        db.update_account(alias, totp_secret=res.data["totp_secret"])
    if res.ok and not keep_open:
        _close_profile_quiet(settings, session.profile_id)

    db.log_event(acc["id"], "rotate_2fa", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("bind-phone")
def acc_bind_phone(
    alias: str = typer.Argument(...),
    countries: str | None = typer.Option(None, "--countries", help="ID стран Hero-SMS через запятую (напр. 4,16,10,52)"),
    keep_open: bool = typer.Option(False, "--keep-open", help="Не закрывать окно браузера после привязки телефона"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    if not settings.herosms_api_key:
        msg = "HERO_SMS_API_KEY не задан в .env."
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    country_list = (
        [int(x.strip()) for x in countries.split(",") if x.strip()]
        if countries
        else settings.herosms_countries
    )
    session = _require_profile_session(settings, db, acc, as_json)
    sms_client = HeroSMSClient(settings.herosms_api_key)
    try:
        with connect_cdp_page(session) as (_, _, page):
            res = run_bind_phone_flow(
                page,
                session,
                acc,
                sms_client,
                country_list,
                max_price=settings.herosms_max_price,
            )
    finally:
        sms_client.close()

    if res.ok and res.data.get("phone"):
        db.update_account(alias, phone=res.data["phone"])
    if res.ok and not keep_open:
        _close_profile_quiet(settings, session.profile_id)
    db.log_event(acc["id"], "bind_phone", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("codex-auth")
def acc_codex_auth(
    alias: str = typer.Argument(...),
    port: int = typer.Option(1455, "--port", help="Локальный порт callback (по умолчанию 1455)"),
    manual: bool = typer.Option(
        False,
        "--manual",
        help="Ручной OAuth без AliasMode: вывести ссылку для открытия в вашем обычном браузере",
    ),
    timeout: float = typer.Option(300.0, "--timeout", help="Таймаут ожидания callback в --manual режиме (сек)"),
    headless: bool = typer.Option(False, "--headless", help="Запустить профиль в headless-режиме (при CAPTCHA откроется видимое окно)"),
    keep_open: bool = typer.Option(False, "--keep-open", help="Не закрывать окно браузера после успешного OAuth"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    if not acc.get("proxy_id"):
        msg = f"У аккаунта '{alias}' не привязана прокси (fail-closed)."
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    proxy_row = db.get_proxy(acc["proxy_id"])
    assert proxy_row is not None
    acc_path = account_dir(settings, alias)

    if manual:
        import sys as _sys

        def _print_url(url: str) -> None:
            stream = _sys.stderr if as_json else _sys.stdout
            print(f"OAUTH_AUTHORIZE_URL: {url}", file=stream, flush=True)

        res = run_manual_codex_oauth_flow(
            acc,
            proxy_row["raw_url"],
            acc_path,
            port=port,
            timeout_sec=timeout,
            on_url=_print_url,
        )
        if res.ok:
            updates_m: dict[str, Any] = {"status": "codex_ready"}
            if res.data.get("token_expires_at"):
                updates_m["token_expires_at"] = res.data["token_expires_at"]
            db.update_account(alias, **updates_m)
            push_account_auth_if_active(settings, db, alias)
        db.log_event(acc["id"], "codex_auth_manual", res.status, {"message": res.message})
        _output_flow_result(res, as_json)
        return

    session = _require_profile_session(settings, db, acc, as_json, headless=headless)

    sms_client = HeroSMSClient(settings.herosms_api_key) if settings.herosms_api_key else None
    try:
        with connect_cdp_page(session, new_tab=True) as (_, _, page):
            res = run_codex_oauth_flow(
                page,
                session,
                acc,
                proxy_row["raw_url"],
                acc_path,
                port=port,
                sms_client=sms_client,
                sms_countries=settings.herosms_countries,
                sms_max_price=settings.herosms_max_price,
            )
            capture_headless_screenshot_if_needed(page, session, res, acc_path)
            if res.ok:
                page.close()
    finally:
        if sms_client is not None:
            sms_client.close()

    res = _maybe_reopen_visible(settings, session, res)

    if res.ok:
        updates: dict[str, Any] = {"status": "codex_ready"}
        if res.data.get("token_expires_at"):
            updates["token_expires_at"] = res.data["token_expires_at"]
        if res.data.get("phone"):
            updates["phone"] = res.data["phone"]
        db.update_account(alias, **updates)
        push_account_auth_if_active(settings, db, alias)
        if not keep_open:
            _close_profile_quiet(settings, session.profile_id)

    db.log_event(acc["id"], "codex_auth", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("check-email-ready")
def acc_check_email_ready(
    alias: str | None = typer.Argument(None),
    all_accounts: bool = typer.Option(False, "--all", help="Проверить все аккаунты"),
    headless: bool = typer.Option(False, "--headless"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    targets: list[dict[str, Any]] = []
    if all_accounts:
        targets = db.list_accounts()
    elif alias:
        targets = [_require_account(db, alias, as_json)]
    else:
        msg = "Укажите <alias> или --all."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    results = []
    for acc in targets:
        if not force:
            if acc.get("status") == "deactivated":
                results.append(
                    {
                        "alias": acc["alias"],
                        "ok": False,
                        "status": "skipped_deactivated",
                        "message": "Аккаунт деактивирован — пропущен.",
                    }
                )
                continue
            if acc.get("email_change_ready"):
                results.append(
                    {
                        "alias": acc["alias"],
                        "ok": True,
                        "status": "already_email_change_ready",
                        "message": "Смена email уже подтверждена ранее — браузер не открывался.",
                    }
                )
                continue
            in_cd, until = db.is_in_cooldown(acc)
            if in_cd:
                results.append(
                    {
                        "alias": acc["alias"],
                        "ok": False,
                        "status": "blocked_by_cooldown",
                        "cooldown_until": until,
                        "message": f"Аккаунт в cooldown до {until} — пропущен.",
                    }
                )
                continue
            waiting_24h, after_ts = db.is_email_change_waiting(acc)
            if waiting_24h:
                results.append(
                    {
                        "alias": acc["alias"],
                        "ok": False,
                        "status": "skipped_waiting_24h",
                        "email_change_after": after_ts,
                        "message": f"Отлёжка 24ч не закончилась (до {after_ts}) — аккаунт не беспокоили.",
                    }
                )
                continue
        session = _require_profile_session(settings, db, acc, as_json, headless=headless)
        acc_path = account_dir(settings, acc["alias"])
        with connect_cdp_page(session, new_tab=True) as (_, _, page):
            res = run_check_email_ready_flow(page, session, acc)
            capture_headless_screenshot_if_needed(page, session, res, acc_path)
            if res.ok:
                page.close()
        res = _maybe_reopen_visible(settings, session, res)
        if res.ok and res.data.get("email_change_ready"):
            db.update_account(acc["alias"], email_change_ready=1, status="email_change_ready")
        db.log_event(acc["id"], "check_email_ready", res.status, res.data)
        results.append(res.to_dict())

    if as_json:
        _emit_json({"ok": True, "results": results})
    else:
        for r in results:
            console.print(f"{r.get('account') or r.get('alias')}: {r.get('status')} — {r.get('message', '')}")


@acc_app.command("change-email")
def acc_change_email(
    alias: str = typer.Argument(...),
    new_email: str = typer.Option(..., "--new-email"),
    code: str | None = typer.Option(None, "--code", help="Код подтверждения с новой почты"),
    reauth: bool = typer.Option(
        True,
        "--reauth/--no-reauth",
        help="После подтверждения --code сразу перелогиниться под новой почтой и перевыпустить codex_auth.json",
    ),
    keep_open: bool = typer.Option(False, "--keep-open", help="Не закрывать браузер после завершения смены email"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    acc_path = account_dir(settings, alias)
    session = _require_profile_session(settings, db, acc, as_json)

    with connect_cdp_page(session, new_tab=not bool(code), cleanup_tabs=not bool(code)) as (_, _, page):
        res = run_change_email_flow(
            page,
            session,
            acc,
            new_email=new_email,
            email_code=code,
            account_path=acc_path,
        )

    if res.ok:
        db.record_credential_backup(acc["id"], "email", acc.get("email"))
        db.update_account(alias, email=new_email)
        if acc.get("totp_secret"):
            save_qr_png(build_otpauth_uri(acc["totp_secret"], new_email), acc_path / "2fa_qr.png")
        acc = db.get_account(alias) or acc

        # OpenAI automatically logs out all sessions after email change -> re-login & re-issue Codex OAuth
        if reauth and acc.get("proxy_id"):
            proxy_row = db.get_proxy(acc["proxy_id"])
            with connect_cdp_page(session, new_tab=True) as (_, _, page2):
                r_login = run_login_flow(page2, session, acc, acc_path)
                res.data["relogin_status"] = r_login.status
                if r_login.ok and proxy_row is not None:
                    r_oauth = run_codex_oauth_flow(
                        page2,
                        session,
                        acc,
                        proxy_row["raw_url"],
                        acc_path,
                    )
                    res.data["codex_auth_status"] = r_oauth.status
                    if r_oauth.ok:
                        oauth_upd: dict[str, Any] = {"status": "codex_ready"}
                        if r_oauth.data.get("token_expires_at"):
                            oauth_upd["token_expires_at"] = r_oauth.data["token_expires_at"]
                        db.update_account(alias, **oauth_upd)
                        res.message = (
                            f"Email успешно сменён на {new_email}; "
                            "выполнен повторный вход и перевыпущен codex_auth.json."
                        )
                        page2.close()
        if not keep_open:
            _close_profile_quiet(settings, session.profile_id)

    db.log_event(acc["id"], "change_email", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("change-password")
def acc_change_password(
    alias: str = typer.Argument(...),
    new_password: str = typer.Option(..., "--new-password"),
    code: str | None = typer.Option(None, "--code"),
    logout_all: bool = typer.Option(False, "--logout-all"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    session = _require_profile_session(settings, db, acc, as_json)
    with connect_cdp_page(session) as (_, _, page):
        res = run_change_password_flow(
            page,
            session,
            acc,
            new_password=new_password,
            email_code=code,
            logout_all=logout_all,
        )
    if res.ok:
        db.record_credential_backup(acc["id"], "password", acc.get("password"))
        db.update_account(alias, password=new_password)
    db.log_event(acc["id"], "change_password", res.status, {"message": res.message})
    _output_flow_result(res, as_json)


@acc_app.command("check")
def acc_check(
    alias: str = typer.Argument(...),
    probe_jail: bool = typer.Option(False, "--probe-jail", help="Отправить серию реалистичных запросов в codex/responses (fail-fast на первой ошибке/троттлинге)"),
    via: str = typer.Option("deep", "--via", help="Способ проверки --probe-jail: deep (HTTP heavy + codex-cli) | http | cli"),
    model: str = typer.Option(DEFAULT_PROBE_MODEL, "--model", help="Модель для --probe-jail"),
    probe_count: int = typer.Option(
        3,
        "--probe-count",
        min=1,
        max=5,
        help="Сколько успешных подряд запросов сделать в --probe-jail (1..5, fail-fast на первой ошибке)",
    ),
    reasoning: str = typer.Option(
        "medium",
        "--reasoning",
        help="Уровень reasoning для --probe-jail: none | low | medium | high",
    ),
    verify_reserve: int = typer.Option(
        0,
        "--verify-reserve",
        min=0,
        max=3,
        help="При ошибке/джейле перепроверить на N свободных резервных прокси из БД (по умолчанию 0)",
    ),
    auto_swap_proxy: bool = typer.Option(
        False,
        "--auto-swap-proxy",
        help="При diagnosis=proxy_issue сразу пометить старую прокси burned и перевесить акк на рабочую резервную",
    ),
    refresh: bool = typer.Option(False, "--refresh", help="Явно обновить OAuth-токены через refresh_token"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    via_norm = via.strip().lower()
    if via_norm not in ("http", "cli", "deep"):
        msg = f"Неверный --via '{via}'. Допустимые значения: deep, http, cli."
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    reasoning_norm = reasoning.strip().lower()
    if reasoning_norm not in ("none", "low", "medium", "high"):
        msg = f"Неверный --reasoning '{reasoning}'. Допустимые значения: none, low, medium, high."
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    if not acc.get("proxy_id"):
        msg = f"У аккаунта '{alias}' не привязана прокси (fail-closed)."
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)
    proxy_row = db.get_proxy(acc["proxy_id"])
    assert proxy_row is not None

    acc_path = account_dir(settings, alias)
    auth_doc = load_codex_auth_file(acc_path)
    if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
        msg = f"Файл codex_auth.json не найден для '{alias}'. Выполните `codex-mgr acc codex-auth {alias}`."
        if as_json:
            _emit_json({"ok": False, "status": "session_expired", "account": alias, "message": msg})
        else:
            console.print(f"[yellow]{msg}[/yellow]")
        return

    tokens = dict(auth_doc["tokens"])
    refreshed = False
    if refresh:
        ref_tok = tokens.get("refresh_token")
        if not ref_tok:
            msg = "Нет refresh_token в codex_auth.json."
            if as_json:
                _emit_json({"ok": False, "status": "session_expired", "account": alias, "message": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(code=1)
        try:
            new_tokens = refresh_oauth_tokens(str(ref_tok), proxy_row["raw_url"])
        except OAuthError as exc:
            db.update_account(alias, status="session_expired")
            msg = f"Ошибка рефреша OAuth-токена: {exc}"
            if as_json:
                _emit_json({"ok": False, "status": "session_expired", "account": alias, "message": msg})
            else:
                console.print(f"[red]{msg}[/red]")
            return
        save_codex_auth_files(acc_path, new_tokens)
        exp_dt = decode_jwt_exp(new_tokens.get("access_token"))
        if exp_dt:
            db.update_account(alias, token_expires_at=exp_dt.isoformat())
        tokens = new_tokens
        refreshed = True

    res = check_account_http(
        tokens,
        proxy_row["raw_url"],
        probe_jail=probe_jail,
        probe_via=via_norm,
        model=model,
        reasoning=reasoning_norm,
        probe_count=probe_count,
        account_dir=acc_path,
        codex_cli_bin=settings.codex_cli_bin,
        proxy_timezone=proxy_row.get("timezone"),
    )
    updates = quota_updates_from_result(res, now_iso=utc_now_iso())
    if res.tokens_refreshed_by_cli:
        refreshed = True
        if res.refreshed_token_expires_at:
            updates["token_expires_at"] = res.refreshed_token_expires_at

    reserve_checks: list[dict[str, Any]] = []
    diagnosis: str | None = None
    effective_status = res.status
    effective_retry_after = res.retry_after_sec
    swap_aliasmode_updated: bool | None = None
    swap_warning: str | None = None

    if probe_jail and verify_reserve > 0 and res.status in ("jailed_403", "error"):
        # Reload tokens in case CLI refreshed them during the primary check
        latest_doc = load_codex_auth_file(acc_path)
        if latest_doc and isinstance(latest_doc.get("tokens"), dict):
            tokens = dict(latest_doc["tokens"])

        candidates = [
            p
            for p in db.list_proxies(free_only=True)
            if p.get("verdict") in ("good", "warn") and p["id"] != acc["proxy_id"]
        ][:verify_reserve]

        if not candidates:
            diagnosis = "no_free_reserve_proxies"
        else:
            for rp in candidates:
                r_res = check_account_http(
                    tokens,
                    rp["raw_url"],
                    probe_jail=True,
                    probe_via=via_norm,
                    model=model,
                    reasoning=reasoning_norm,
                    probe_count=probe_count,
                    account_dir=acc_path,
                    codex_cli_bin=settings.codex_cli_bin,
                    proxy_timezone=rp.get("timezone"),
                )
                if r_res.tokens_refreshed_by_cli:
                    refreshed = True
                    if r_res.refreshed_token_expires_at:
                        updates["token_expires_at"] = r_res.refreshed_token_expires_at
                    latest_doc = load_codex_auth_file(acc_path)
                    if latest_doc and isinstance(latest_doc.get("tokens"), dict):
                        tokens = dict(latest_doc["tokens"])

                masked_rp = _mask_proxy_row(rp)
                reserve_checks.append(
                    {
                        "proxy_id": rp["id"],
                        "proxy": masked_rp["proxy"],
                        "verdict": rp.get("verdict"),
                        "status": r_res.status,
                        "jail_probe_status": r_res.jail_probe_status,
                        "probe_attempts": r_res.probe_attempts,
                        "probe_latency_ms": r_res.probe_latency_ms,
                        "retry_after_sec": r_res.retry_after_sec,
                        "raw_error": r_res.raw_error,
                    }
                )
                for k, v in quota_updates_from_result(r_res, now_iso=utc_now_iso()).items():
                    if k not in updates:
                        updates[k] = v
                # Stop checking more reserve proxies only if one proves the account is genuinely fast & healthy
                reserve_throttled = r_res.jail_probe_status == "throttled_suspect" or (
                    r_res.probe_latency_ms is not None and r_res.probe_latency_ms >= THROTTLE_LATENCY_MS
                )
                if r_res.status == "healthy" and not reserve_throttled:
                    break

            clean_reserve_winners = [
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

            if clean_reserve_winners:
                diagnosis = "proxy_issue"
                effective_status = "healthy"
                if auto_swap_proxy and not is_capacity_overload_error(res.raw_error):
                    winner = clean_reserve_winners[0]
                    old_pid = acc["proxy_id"]
                    new_pid = winner["proxy_id"]
                    db.set_account_proxy(alias, new_pid)
                    db.set_proxy_verdict(old_pid, "burned", "proxy_blocked_codex")
                    new_proxy_row = db.get_proxy(new_pid)
                    if new_proxy_row and acc.get("aliasmode_profile_id"):
                        try:
                            with AliasModeDriver(settings.aliasmode_api_url) as drv:
                                drv.update_profile_proxy(
                                    acc["aliasmode_profile_id"],
                                    _parsed_from_row(new_proxy_row),
                                )
                            swap_aliasmode_updated = True
                        except AliasModeError as exc:
                            swap_aliasmode_updated = False
                            swap_warning = (
                                f"Прокси перевешена в vault.db на id={new_pid}, но AliasMode-профиль "
                                f"({acc['aliasmode_profile_id']}) не обновился: {exc}"
                            )
            elif any(c["status"] == "jailed_403" for c in reserve_checks) or (
                throttled_reserve_hits and (res.status == "jailed_403" or is_capacity_overload_error(res.raw_error))
            ):
                diagnosis = "account_capacity_jail"
                effective_status = "jailed_403"
                for c in reserve_checks:
                    if c["retry_after_sec"] and not effective_retry_after:
                        effective_retry_after = c["retry_after_sec"]
            else:
                diagnosis = "inconclusive_reserve_errors"

    if effective_status == "healthy" and res.jail_probe_status == "throttled_suspect" and diagnosis in (None, "no_free_reserve_proxies"):
        proxy_lat = proxy_row.get("openai_latency_ms")
        qwaits = getattr(res, "probe_queue_waits_ms", None) or []
        server_queue_throttled = any(q >= THROTTLE_QUEUE_WAIT_MS for q in qwaits)
        if server_queue_throttled or (proxy_lat is not None and proxy_lat < 1500):
            diagnosis = "account_capacity_jail"
            effective_status = "jailed_403"
        else:
            diagnosis = "throttled_mild"
            effective_status = "cooldown"

    peak_val = getattr(res, "peak_window", None)
    peak_now = peak_val if peak_val is not None else is_openai_peak_window()

    app_cfg = SettingsStore(settings.resolved_app_settings_path()).load()
    applied_cooldown_hours: int | None = None
    if effective_status == "healthy":
        updates["status"] = "codex_ready"
        updates["cooldown_until"] = None
    elif effective_status == "cooldown":
        updates["status"] = "cooldown"
        applied_cooldown_hours = MILD_THROTTLE_COOLDOWN_HOURS
        updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(hours=applied_cooldown_hours)).isoformat()
    elif effective_status == "session_expired":
        updates["status"] = "session_expired"
    elif effective_status == "jailed_403":
        updates["status"] = "jailed_403"
        updates["post_jail"] = 1
        updates["auto_switch_enabled"] = 0
        escalated_hours = compute_escalated_cooldown_hours(
            db,
            acc["id"],
            steps=app_cfg.jail_cooldown_steps_hours,
        )
        if diagnosis == "account_capacity_jail":
            cd_seconds = escalated_hours * 3600
        else:
            cd_seconds = max(
                escalated_hours * 3600,
                int(effective_retry_after) if (effective_retry_after and effective_retry_after > 60) else 0,
            )
        applied_cooldown_hours = max(1, round(cd_seconds / 3600))
        updates["cooldown_until"] = (datetime.now(timezone.utc) + timedelta(seconds=cd_seconds)).isoformat()

    if updates:
        db.update_account(alias, **updates)

    log_payload = {
        **res.to_dict(),
        "peak_window": peak_now,
        "diagnosis": diagnosis,
        "cooldown_hours": applied_cooldown_hours,
        "reserve_checks": reserve_checks,
        "aliasmode_updated": swap_aliasmode_updated,
        "warning": swap_warning,
    }
    db.log_event(acc["id"], "check", effective_status, log_payload)
    payload: dict[str, Any] = {
        "ok": effective_status == "healthy",
        "account": alias,
        "refreshed": refreshed,
        **res.to_dict(),
        "peak_window": peak_now,
        "cooldown_hours": applied_cooldown_hours,
        "status": effective_status,
    }
    if diagnosis is not None:
        payload["diagnosis"] = diagnosis
        payload["primary_status"] = res.status
    if reserve_checks:
        payload["reserve_checks"] = reserve_checks
    if swap_aliasmode_updated is not None:
        payload["aliasmode_updated"] = swap_aliasmode_updated
    if swap_warning:
        payload["warning"] = swap_warning

    if as_json:
        _emit_json(payload)
    else:
        extra = f" diagnosis={diagnosis}" if diagnosis else ""
        console.print(
            f"[{alias}] status=[bold]{effective_status}[/bold] via={via_norm} plan={updates.get('plan_type', res.plan_type)} "
            f"5h={updates.get('quota_5h_used_pct', res.quota_5h_used_pct)}% "
            f"wk={updates.get('quota_weekly_used_pct', res.quota_weekly_used_pct)}% "
            f"jwt_h={res.token_hours_left} jail={res.jail_probe_status}{extra}"
        )
        if swap_warning:
            console.print(f"[yellow]{swap_warning}[/yellow]")


@acc_app.command("cooldown")
def acc_cooldown(
    alias: str = typer.Argument(...),
    hours: float | None = typer.Option(None, "--hours", help="Поставить cooldown на N часов"),
    clear: bool = typer.Option(False, "--clear", help="Снять cooldown"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if clear:
        db.update_account(alias, cooldown_until=None, status="codex_ready" if acc["status"] == "cooldown" else acc["status"])
        db.log_event(acc["id"], "cooldown_clear", "ok", {})
        payload = {"ok": True, "alias": alias, "cooldown_until": None}
    elif hours is not None and hours > 0:
        until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
        db.update_account(alias, status="cooldown", cooldown_until=until)
        db.log_event(acc["id"], "cooldown_set", "ok", {"hours": hours, "cooldown_until": until})
        payload = {"ok": True, "alias": alias, "cooldown_until": until}
    else:
        msg = "Укажите --hours <N> или --clear."
        if as_json:
            _emit_json({"ok": False, "error": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]Cooldown для '{alias}': {payload['cooldown_until'] or 'снят'}[/green]")


@acc_app.command("export")
def acc_export(
    alias: str = typer.Argument(...),
    fmt: str = typer.Option("json", "--format", help="json | codex-auth"),
    output: Path | None = typer.Option(None, "--output", help="Путь файла для сохранения (chmod 600)"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json=True)
    p = db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
    acc_path = settings.accounts_dir / alias
    codex_auth = acc_path / "codex_auth.json"

    if fmt == "codex-auth":
        if not codex_auth.exists():
            _emit_json({"ok": False, "error": f"codex_auth.json не найден для '{alias}'"})
            raise typer.Exit(code=1)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(codex_auth, output)
            os.chmod(output, 0o600)
            _emit_json({"ok": True, "alias": alias, "exported_to": str(output)})
            return
        # Never dump raw tokens to stdout; return file paths instead
        _emit_json(
            {
                "ok": True,
                "alias": alias,
                "codex_auth_path": str(codex_auth),
                "codex_home_auth_path": str(acc_path / "codex_home" / "auth.json"),
                "note": "Укажите --output <path>, чтобы безопасно скопировать codex_auth.json без печати токенов в stdout.",
            }
        )
        return

    payload = {
        "ok": True,
        "account": _sanitize_account(acc, p),
        "codex_auth_path": str(codex_auth) if codex_auth.exists() else None,
        "codex_home": str(acc_path / "codex_home"),
    }
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(output, 0o600)
        _emit_json({"ok": True, "alias": alias, "exported_to": str(output)})
    else:
        _emit_json(payload)


@acc_app.command("delete")
def acc_delete(
    alias: str = typer.Argument(..., help="Алиас аккаунта для удаления"),
    blacklist: bool = typer.Option(False, "--blacklist", help="Занести email аккаунта в чёрный список"),
    reason: str = typer.Option("deactivated", "--reason", help="Причина добавления в чёрный список"),
    keep_files: bool = typer.Option(False, "--keep-files", help="Не удалять data/accounts/<alias>"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    email = acc["email"]
    profile_id = acc.get("aliasmode_profile_id")
    freed_proxy_id = acc.get("proxy_id")

    if profile_id:
        try:
            with AliasModeDriver(settings.aliasmode_api_url) as drv:
                drv.close_profile(profile_id)
        except Exception:
            pass

    db.delete_account(alias)
    if blacklist:
        db.add_blacklist(email, reason)

    acc_path = settings.accounts_dir / alias
    files_deleted = False
    if not keep_files and acc_path.exists():
        shutil.rmtree(acc_path, ignore_errors=True)
        files_deleted = True

    db.log_event(
        None,
        "account_delete",
        "ok",
        {"alias": alias, "email": email, "blacklisted": blacklist, "reason": reason if blacklist else None, "freed_proxy_id": freed_proxy_id},
    )
    payload = {
        "ok": True,
        "deleted_alias": alias,
        "email": email,
        "freed_proxy_id": freed_proxy_id,
        "aliasmode_profile_id": profile_id,
        "blacklisted": blacklist,
        "reason": reason if blacklist else None,
        "files_deleted": files_deleted,
    }
    if as_json:
        _emit_json(payload)
    else:
        bl_note = f" и занесён в чёрный список ({reason})" if blacklist else ""
        console.print(f"[green]Аккаунт '{alias}' ({email}) удалён{bl_note}; прокси id={freed_proxy_id} освобождена.[/green]")


@acc_app.command("blacklist")
def acc_blacklist(
    email: str | None = typer.Argument(None, help="Email для добавления или удаления (без аргумента — показать список)"),
    reason: str = typer.Option("deactivated", "--reason", help="Причина блокировки"),
    remove: bool = typer.Option(False, "--remove", help="Удалить email из чёрного списка"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _, db = _ctx()
    if email is None:
        rows = db.list_blacklist()
        if as_json:
            _emit_json({"ok": True, "blacklist": rows})
            return
        table = Table(title=f"Blacklisted Emails ({len(rows)})")
        table.add_column("ID", justify="right")
        table.add_column("Email")
        table.add_column("Reason")
        table.add_column("Created At")
        for r in rows:
            table.add_row(str(r["id"]), r["email"], r["reason"], r["created_at"])
        console.print(table)
        return

    if remove:
        removed = db.remove_blacklist(email)
        payload = {"ok": True, "email": email.strip().lower(), "removed": removed}
    else:
        bl_id = db.add_blacklist(email, reason)
        payload = {"ok": True, "id": bl_id, "email": email.strip().lower(), "reason": reason}

    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]Blacklist обновлён: {payload}[/green]")


@acc_app.command("logout-all")
def acc_logout_all(
    alias: str = typer.Argument(..., help="Алиас аккаунта для сброса всех активных сессий"),
    cooldown_hours: float = typer.Option(24.0, "--cooldown-hours", help="Поставить cooldown на N часов после сброса (0 = не ставить)"),
    close_profile: bool = typer.Option(True, "--close-profile/--no-close-profile", help="Закрыть профиль AliasMode после успеха"),
    headless: bool = typer.Option(False, "--headless"),
    force: bool = typer.Option(False, "--force", help="Выполнить даже если аккаунт уже в cooldown"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    settings, db = _ctx()
    acc = _require_account(db, alias, as_json)
    if _check_cooldown_block(db, acc, force, as_json):
        return
    session = _require_profile_session(settings, db, acc, as_json, headless=headless)
    acc_path = account_dir(settings, alias)
    with connect_cdp_page(session, new_tab=True) as (_, _, page):
        res = run_logout_all_flow(page, session, acc)
        capture_headless_screenshot_if_needed(page, session, res, acc_path)
        if res.ok:
            page.close()
    res = _maybe_reopen_visible(settings, session, res)

    if res.ok:
        updates: dict[str, Any] = {"status": "session_expired", "token_expires_at": None}
        if cooldown_hours > 0:
            until = (datetime.now(timezone.utc) + timedelta(hours=cooldown_hours)).isoformat()
            updates["status"] = "cooldown"
            updates["cooldown_until"] = until
            res.data["cooldown_until"] = until
        db.update_account(alias, **updates)
        if close_profile:
            try:
                with AliasModeDriver(settings.aliasmode_api_url) as drv:
                    drv.close_profile(session.profile_id)
                res.data["profile_closed"] = True
            except Exception:
                res.data["profile_closed"] = False

    db.log_event(acc["id"], "logout_all", res.status, res.data)
    _output_flow_result(res, as_json)


@acc_app.command("switch")
def acc_switch(
    alias: str = typer.Argument(..., help="Алиас аккаунта для переключения"),
    force: bool = typer.Option(False, "--force", help="Переключить даже при cooldown / jailed_403"),
    restart_codex: bool = typer.Option(False, "--restart-codex", help="Мягко перезапустить Codex/ChatGPT app"),
    api_url: str | None = typer.Option(
        None,
        "--api-url",
        help="URL работающего CodexManager API (по умолчанию http://127.0.0.1:8787)",
    ),
    no_api: bool = typer.Option(False, "--no-api", hidden=True, help="Выполнить локально без обращения к API"),
    codex_dir: Path | None = typer.Option(None, "--codex-dir", hidden=True, help="Переопределить путь к ~/.codex"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    import httpx
    from urllib.parse import quote

    # If CodexManager.app / `codex-mgr serve` is running locally, route switch through it
    # so the live InMemoryProxyRouter updates upstream and drops old tunnels atomically.
    payload: dict[str, Any] | None = None
    explicit_api = bool(api_url)
    if codex_dir is None and not no_api:
        env_port = os.environ.get("CODEX_MGR_API_PORT", "").strip()
        default_url = f"http://127.0.0.1:{env_port}" if env_port.isdigit() else "http://127.0.0.1:8787"
        resolved_api = (api_url or os.environ.get("CODEX_MGR_API_URL") or default_url).rstrip("/")
        local_data_dir = str(load_settings().data_dir.resolve())

        api_alive = False
        try:
            with httpx.Client(timeout=1.5, trust_env=False) as hclient:
                hresp = hclient.get(f"{resolved_api}/api/health")
            if hresp.status_code == 200:
                try:
                    hdata = hresp.json()
                except ValueError:
                    hdata = {}
                if isinstance(hdata, dict) and hdata.get("service") == "codex-manager":
                    remote_dd = hdata.get("data_dir")
                    if explicit_api or not remote_dd or str(Path(str(remote_dd)).resolve()) == local_data_dir:
                        api_alive = True
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError, OSError):
            api_alive = False
            if explicit_api:
                payload = {
                    "ok": False,
                    "status": "error",
                    "alias": alias,
                    "message": f"Не удалось подключиться к CodexManager API ({resolved_api}).",
                }

        if api_alive and payload is None:
            post_timeout = 30.0 if restart_codex else 15.0
            try:
                with httpx.Client(timeout=post_timeout, trust_env=False) as client:
                    resp = client.post(
                        f"{resolved_api}/api/accounts/{quote(alias, safe='')}/switch",
                        json={"force": force, "restart_codex": restart_codex},
                    )
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                if resp.status_code == 200 and isinstance(data, dict) and "status" in data and "ok" in data:
                    payload = data
                else:
                    detail = data.get("detail") if isinstance(data, dict) else None
                    payload = {
                        "ok": False,
                        "status": "error",
                        "alias": alias,
                        "message": str(detail or f"CodexManager API вернул HTTP {resp.status_code} (локальный fallback отменён во избежание рассинхрона роутера)."),
                    }
            except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
                # Never silently fall back to router=None when a live CodexManager API was already detected!
                payload = {
                    "ok": False,
                    "status": "error",
                    "alias": alias,
                    "message": f"Ошибка обращения к живому CodexManager API ({type(exc).__name__}); проверьте статус роутера.",
                }

    if payload is None:
        settings, db = _ctx()
        res = switch_account(
            settings,
            db,
            alias,
            force=force,
            restart_codex=restart_codex,
            codex_dir=codex_dir,
        )
        payload = res.to_dict()

    if as_json:
        _emit_json(payload)
    else:
        if payload.get("ok"):
            console.print(f"[green]{payload.get('message', 'OK')}[/green]")
        elif payload.get("status") == "needs_confirm":
            console.print(f"[yellow]{payload.get('message', 'Требуется подтверждение')}[/yellow]")
        else:
            console.print(f"[red]{payload.get('message', 'Ошибка')}[/red]")
    if not payload.get("ok"):
        raise typer.Exit(code=1)


# ======================== DESKTOP / WEB SERVER COMMANDS ========================


@app.command("serve")
def serve_cmd(
    host: str = typer.Option("127.0.0.1", "--host", help="Локальный хост HTTP API/UI"),
    port: int = typer.Option(8787, "--port", help="Порт веб-интерфейса и REST API"),
    router_port: int | None = typer.Option(None, "--router-port", help="Порт встроенного In-Memory Proxy Router"),
    no_router: bool = typer.Option(False, "--no-router", help="Запустить API без встроенного прокси-роутера"),
    no_scheduler: bool = typer.Option(False, "--no-scheduler", help="Отключить фоновый авто-чек wham/usage"),
    codex_dir: Path | None = typer.Option(None, "--codex-dir", hidden=True, help="Переопределить путь к ~/.codex"),
    data_dir: Path | None = typer.Option(None, "--data-dir", hidden=True, help="Переопределить корневую папку данных (для QA)"),
) -> None:
    import uvicorn

    from codex_mgr.router import InMemoryProxyRouter
    from codex_mgr.settings_store import SettingsStore
    from codex_mgr.web.api import create_app

    settings = load_settings()
    if data_dir is not None:
        dd = Path(data_dir).resolve()
        settings = Settings(
            root_dir=settings.root_dir,
            data_dir=dd,
            db_path=dd / "vault.db",
            proxies_file=dd / "proxies.txt",
            accounts_dir=dd / "accounts",
            aliasmode_api_url=settings.aliasmode_api_url,
            herosms_api_key=settings.herosms_api_key,
            herosms_countries=settings.herosms_countries,
            codex_cli_bin=settings.codex_cli_bin,
            app_settings_path=dd / "app_settings.json",
        )
    ensure_data_dirs(settings)
    store = SettingsStore(settings.resolved_app_settings_path())
    effective_router_port = router_port if router_port is not None else store.load().router_port

    router = None if no_router else InMemoryProxyRouter(host="127.0.0.1", port=effective_router_port)
    fastapi_app = create_app(
        settings=settings,
        router=router,
        codex_dir=codex_dir,
        enable_router=not no_router,
        enable_scheduler=not no_scheduler,
    )
    console.print(
        f"[green]CodexManager запущен:[/green] http://{host}:{port} "
        f"(router={'off' if no_router else f'127.0.0.1:{effective_router_port}'})"
    )
    uvicorn.run(fastapi_app, host=host, port=port, log_level="warning")


@app.command("up")
def up_cmd(
    port: int = typer.Option(8787, "--port", help="Порт веб-интерфейса, если .app не собран"),
    router_port: int | None = typer.Option(None, "--router-port", help="Порт встроенного прокси-роутера"),
) -> None:
    import subprocess
    import sys

    settings = load_settings()
    candidates = [
        settings.root_dir / "dist" / "CodexManager.app",
        Path("/Applications/CodexManager.app"),
    ]
    if sys.platform == "darwin":
        for app_bundle in candidates:
            if app_bundle.exists():
                subprocess.Popen(["open", str(app_bundle)])
                console.print(f"[green]Открываю {app_bundle}...[/green]")
                return
    serve_cmd(host="127.0.0.1", port=port, router_port=router_port, no_router=False, no_scheduler=False)


@acc_app.command("launch")
def acc_launch_cmd(
    alias: str | None = typer.Argument(None, help="Алиас аккаунта (по умолчанию — текущий активный)"),
    force: bool = typer.Option(False, "--force", help="Переключить и запустить даже при cooldown/jail"),
    no_restart: bool = typer.Option(False, "--no-restart", help="Не закрывать уже запущенный Codex перед открытием"),
    api_url: str = typer.Option("http://127.0.0.1:8787", "--api-url", help="URL живого CodexManager API"),
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    import httpx
    from codex_mgr.settings_store import SettingsStore

    settings, db = _ctx()
    store = SettingsStore(settings.resolved_app_settings_path())
    target_alias = alias or detect_active_alias(settings, db, store)
    if not target_alias:
        msg = "Не указан алиас и нет активного аккаунта. Выполните: codex-mgr acc launch <alias>"
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": msg})
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code=1)

    # Prefer routing through live CodexManager API so the running in-memory router updates too
    base = api_url.rstrip("/")
    try:
        with httpx.Client(trust_env=False, timeout=15.0) as client:
            h = client.get(f"{base}/api/health")
            if h.status_code == 200:
                resp = client.post(
                    f"{base}/api/accounts/{target_alias}/launch-codex",
                    json={"force": force, "restart": not no_restart},
                )
                data = resp.json()
                if as_json:
                    _emit_json(data)
                else:
                    style = "green" if data.get("ok") else "yellow"
                    console.print(f"[{style}]{data.get('message') or data}[/{style}]")
                if not data.get("ok"):
                    raise typer.Exit(code=1)
                return
    except typer.Exit:
        raise
    except Exception:
        pass

    # Fallback: local switch + launch using configured router_port
    sw = switch_account(settings, db, target_alias, force=force, restart_codex=False, settings_store=store)
    if not sw.ok:
        if as_json:
            _emit_json(sw.to_dict())
        else:
            console.print(f"[yellow]{sw.message}[/yellow]")
        raise typer.Exit(code=1)
    acc = db.get_account(target_alias)
    proxy_row = db.get_proxy(acc["proxy_id"]) if (acc and acc.get("proxy_id")) else None
    res = launch_codex_app(
        router_port=store.load().router_port,
        proxy_timezone=proxy_row.get("timezone") if proxy_row else None,
        restart=not no_restart,
    )
    out = {**res, "alias": target_alias}
    if as_json:
        _emit_json(out)
    else:
        style = "green" if out.get("ok") else "red"
        console.print(f"[{style}]{out.get('message')}[/{style}]")
    if not out.get("ok"):
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# Backup (full JSON export / import)
# ---------------------------------------------------------------------------


@backup_app.command("export")
def backup_export_cmd(
    output: Path = typer.Option(
        Path("codex-mgr-backup.json"),
        "--output",
        "-o",
        help="Путь для сохранения JSON-файла бэкапа (chmod 600)",
    ),
    no_env: bool = typer.Option(False, "--no-env", help="Не включать переменные из .env (HERO_SMS_API_KEY и др.)"),
    no_sessions: bool = typer.Option(False, "--no-sessions", help="Не включать файлы сессий (codex_auth, codex_home, web_session)"),
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод сводки (без секретов)"),
) -> None:
    settings, db = _ctx()
    payload = export_backup(
        settings,
        db,
        include_env=not no_env,
        include_sessions=not no_sessions,
    )
    saved_path = write_backup_file(payload, output)
    summary = {
        "ok": True,
        "output": str(saved_path),
        "schema_version": payload["schema_version"],
        "includes": payload["includes"],
        "counts": payload["counts"],
    }
    if as_json:
        _emit_json(summary)
    else:
        c = payload["counts"]
        console.print(
            f"[green]Бэкап сохранён:[/green] {saved_path} "
            f"(аккаунтов: {c['accounts']}, прокси: {c['proxies']}, файлов сессий: {c['files']}, "
            f"чёрный список: {c['blacklist']}, .env ключей: {c['env_keys']})"
        )


@backup_app.command("import")
def backup_import_cmd(
    input_file: Path = typer.Argument(..., help="Путь к JSON-файлу бэкапа"),
    mode: str = typer.Option("merge", "--mode", help="Режим: merge (добавить/обновить) или replace (полная замена)"),
    keep_profiles: bool = typer.Option(
        False,
        "--keep-profiles",
        help="Сохранить старые aliasmode_profile_id (по умолчанию сбрасываются для переноса на новый Mac)",
    ),
    no_env: bool = typer.Option(False, "--no-env", help="Не восстанавливать .env из бэкапа"),
    no_sessions: bool = typer.Option(False, "--no-sessions", help="Не восстанавливать файлы сессий аккаунтов"),
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод сводки"),
) -> None:
    settings, db = _ctx()
    try:
        payload = load_backup_file(input_file)
        result = import_backup(
            settings,
            db,
            payload,
            mode=mode,
            reset_aliasmode_profiles=not keep_profiles,
            include_env=not no_env,
            include_sessions=not no_sessions,
        )
    except BackupError as exc:
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": str(exc)})
        else:
            console.print(f"[red]Ошибка импорта:[/red] {exc}")
        raise typer.Exit(code=1)

    if as_json:
        _emit_json(result)
    else:
        console.print(
            f"[green]Импорт завершён ({result['mode']}):[/green] "
            f"прокси: {result['proxies_imported']}, "
            f"создано акков: {result['accounts_created']}, "
            f"обновлено: {result['accounts_updated']}, "
            f"файлов сессий: {result['files_restored']}, "
            f"чёрный список: {result['blacklist_imported']}."
        )
        for w in result.get("warnings") or []:
            console.print(f"[yellow]Предупреждение:[/yellow] {w}")


# ---------------------------------------------------------------------------
# Skill & global CLI installer
# ---------------------------------------------------------------------------


@skill_app.command("status")
def skill_status_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    settings = load_settings()
    status = get_setup_status(settings)
    if as_json:
        _emit_json({"ok": True, **status})
    else:
        console.print(f"Рабочая папка: [cyan]{status['root_dir']}[/cyan]")
        console.print(f"Глобальный CLI: {'[green]установлен[/green]' if status['cli_installed'] else '[yellow]не установлен[/yellow]'} ({status['cli_path']})")
        for name, info in status["skills"].items():
            mark = "[green]✓[/green]" if info["installed"] else "[dim]—[/dim]"
            console.print(f"  {mark} {name}: {info['path']}")


@skill_app.command("install")
def skill_install_cmd(
    targets: str | None = typer.Option(
        None,
        "--targets",
        help="Список агентов через запятую (antigravity,codex,claude,cursor). По умолчанию: antigravity,codex + найденные.",
    ),
    no_cli: bool = typer.Option(False, "--no-cli", help="Не создавать обёртку ~/.local/bin/codex-mgr"),
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    settings = load_settings()
    target_list = [t.strip() for t in targets.split(",") if t.strip()] if targets else None
    try:
        res = install_cli_and_skills(settings, targets=target_list, install_cli=not no_cli)
    except Exception as exc:
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": str(exc)})
        else:
            console.print(f"[red]Ошибка установки скилла:[/red] {exc}")
        raise typer.Exit(code=1)

    if as_json:
        _emit_json(res)
    else:
        console.print(f"[green]Установлено![/green] Корень данных: {res['root_dir']}")
        if res["cli_installed"]:
            console.print(f"  CLI: {res['cli_path']}")
        for name, path in res["installed_skills"].items():
            console.print(f"  Skill ({name}): {path}")
        for w in res.get("warnings") or []:
            console.print(f"[yellow]Примечание:[/yellow] {w}")


# ---------------------------------------------------------------------------
# Updates (GitHub Releases)
# ---------------------------------------------------------------------------


@update_app.command("check")
def update_check_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    settings = load_settings()
    info = check_for_updates(settings)
    if as_json:
        _emit_json(info)
        return
    if not info.get("ok"):
        console.print(f"[red]{info.get('error')}[/red]")
        raise typer.Exit(code=1)
    if info["update_available"]:
        console.print(
            f"[green]Доступно обновление:[/green] v{info['current_version']} → [bold]v{info['latest_version']}[/bold]\n"
            f"Релиз: {info['release_url']}"
        )
    else:
        console.print(f"[green]Установлена актуальная версия:[/green] v{info['current_version']}")


@update_app.command("skill")
def update_skill_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    settings = load_settings()
    try:
        res = update_skill_from_github(settings)
    except UpdateError as exc:
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": str(exc)})
        else:
            console.print(f"[red]Ошибка обновления скилла:[/red] {exc}")
        raise typer.Exit(code=1)
    if as_json:
        _emit_json(res)
    else:
        console.print(f"[green]{res['message']}[/green]")


@update_app.command("app")
def update_app_cmd(
    no_relaunch: bool = typer.Option(False, "--no-relaunch", help="Не перезапускать CodexManager.app автоматически"),
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    settings = load_settings()
    try:
        res = apply_dmg_update(settings, relaunch=not no_relaunch)
    except UpdateError as exc:
        if as_json:
            _emit_json({"ok": False, "status": "error", "message": str(exc)})
        else:
            console.print(f"[red]Ошибка обновления приложения:[/red] {exc}")
        raise typer.Exit(code=1)
    if as_json:
        _emit_json(res)
    else:
        console.print(f"[green]{res['message']}[/green]")


@gateway_app.command("status")
def gateway_status_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    import httpx
    from codex_mgr.settings_store import SettingsStore

    live_data: dict[str, Any] | None = None
    try:
        with httpx.Client(trust_env=False, timeout=2.0) as client:
            r = client.get("http://127.0.0.1:8787/api/gateway/status")
            if r.status_code == 200:
                live_data = r.json()
    except Exception:
        live_data = None

    if live_data and live_data.get("ok"):
        payload = live_data
    else:
        settings = load_settings()
        cfg = SettingsStore(settings.resolved_app_settings_path()).load()
        payload = {
            "ok": True,
            "gateway": {
                "enabled": cfg.gateway_enabled,
                "running": False,
                "port": cfg.gateway_port,
                "new_chat_threshold_pct": cfg.gateway_new_chat_threshold_pct,
                "failover_threshold_pct": cfg.gateway_failover_threshold_pct,
                "codex_config": inspect_codex_gateway_config(),
            },
        }
    if as_json:
        _emit_json(payload)
        return
    gw = payload.get("gateway") or {}
    console.print(
        f"L7-диспетчер: enabled={gw.get('enabled')} running={gw.get('running')} "
        f"port={gw.get('port')} config_applied={(gw.get('codex_config') or {}).get('applied')}"
    )


@gateway_app.command("enable")
def gateway_enable_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    import httpx
    from codex_mgr.settings_store import SettingsStore

    try:
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            r = client.post("http://127.0.0.1:8787/api/gateway/apply-config")
            if r.status_code == 200:
                data = r.json()
                if as_json:
                    _emit_json(data)
                else:
                    console.print(f"[green]{data.get('message', 'Диспетчер включён.')}[/green]")
                return
    except Exception:
        pass

    settings = load_settings()
    store = SettingsStore(settings.resolved_app_settings_path())
    cfg = store.update(gateway_enabled=True)
    codex_cfg = apply_gateway_to_codex_config(cfg.gateway_port)
    payload = {
        "ok": True,
        "codex_config": codex_cfg,
        "port": cfg.gateway_port,
        "message": f"Диспетчер включён (порт {cfg.gateway_port}) и прописан в config.toml. Запустите CodexManager.",
    }
    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]{payload['message']}[/green]")


@gateway_app.command("disable")
def gateway_disable_cmd(
    as_json: bool = typer.Option(False, "--json", help="Машиночитаемый JSON-вывод"),
) -> None:
    import httpx
    from codex_mgr.settings_store import SettingsStore

    try:
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            r = client.post("http://127.0.0.1:8787/api/gateway/revert-config", json={"disable_gateway": True})
            if r.status_code == 200:
                data = r.json()
                if as_json:
                    _emit_json(data)
                else:
                    console.print(f"[green]{data.get('message', 'Диспетчер выключен.')}[/green]")
                return
    except Exception:
        pass

    settings = load_settings()
    SettingsStore(settings.resolved_app_settings_path()).update(gateway_enabled=False)
    codex_cfg = revert_gateway_from_codex_config()
    payload = {
        "ok": True,
        "codex_config": codex_cfg,
        "message": "Диспетчер выключен, блок удалён из config.toml.",
    }
    if as_json:
        _emit_json(payload)
    else:
        console.print(f"[green]{payload['message']}[/green]")
