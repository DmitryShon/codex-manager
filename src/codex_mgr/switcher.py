from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from codex_mgr.config import Settings, account_dir
from codex_mgr.db import VaultDB
from codex_mgr.oauth import decode_jwt_exp, extract_account_id_from_jwt, load_codex_auth_file, save_codex_auth_files
from codex_mgr.proxy import ParsedProxy
from codex_mgr.router import InMemoryProxyRouter
from codex_mgr.settings_store import SettingsStore


@dataclass
class SwitchResult:
    ok: bool
    status: str  # ok | needs_confirm | blocked_deactivated | missing_auth | error
    alias: str
    previous_alias: str | None = None
    synced_back_alias: str | None = None
    router_updated: bool = False
    installation_id_updated: bool = False
    codex_restarted: bool = False
    warning_reason: str | None = None
    cooldown_until: str | None = None
    proxy_masked: str | None = None
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    os.chmod(path, mode)


def _atomic_write_json(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", mode=mode)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _extract_auth_account_id(auth_doc: dict[str, Any] | None) -> str | None:
    if not auth_doc or not isinstance(auth_doc.get("tokens"), dict):
        return None
    tokens = auth_doc["tokens"]
    acc_id = tokens.get("account_id")
    if acc_id:
        return str(acc_id)
    return extract_account_id_from_jwt(tokens.get("id_token")) or extract_account_id_from_jwt(
        tokens.get("access_token")
    )


def detect_active_alias(
    settings: Settings,
    db: VaultDB,
    settings_store: SettingsStore,
    codex_dir: Path | None = None,
) -> str | None:
    """Return currently active alias from app_settings or by matching ~/.codex/auth.json (read-only)."""
    stored = settings_store.load().active_alias
    if stored and db.get_account(stored) is not None:
        return stored

    cdir = Path(codex_dir) if codex_dir is not None else (Path.home() / ".codex")
    live_auth = _read_json_safe(cdir / "auth.json")
    live_acc_id = _extract_auth_account_id(live_auth)
    live_refresh = (
        live_auth.get("tokens", {}).get("refresh_token")
        if isinstance(live_auth, dict) and isinstance(live_auth.get("tokens"), dict)
        else None
    )
    if not live_acc_id and not live_refresh:
        return None

    for acc in db.list_accounts():
        doc = load_codex_auth_file(settings.accounts_dir / acc["alias"])
        if not doc:
            continue
        if live_acc_id and _extract_auth_account_id(doc) == live_acc_id:
            return str(acc["alias"])
        if live_refresh and isinstance(doc.get("tokens"), dict) and doc["tokens"].get("refresh_token") == live_refresh:
            return str(acc["alias"])
    return None


def _parsed_proxy_from_row(row: dict[str, Any]) -> ParsedProxy:
    return ParsedProxy(
        raw_url=row["raw_url"],
        host=row["host"],
        port=int(row["port"]),
        username=row.get("username"),
        password=row.get("password"),
    )


def _is_proc_running(app_name: str, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    try:
        chk = runner(
            ["pgrep", "-x", app_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return chk.returncode == 0
    except Exception:
        return False


def _find_app_server_pids(*, runner: Callable[..., Any] = subprocess.run) -> list[int]:
    """Return PIDs of genuine `codex ... app-server` processes, excluding self and parent shell."""
    try:
        res = runner(
            ["ps", "-Ao", "pid=,args="],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0 or not res.stdout:
            return []
    except Exception:
        return []

    excluded = {os.getpid(), os.getppid()}
    pids: list[int] = []
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid in excluded:
            continue
        try:
            argv = shlex.split(parts[1])
        except ValueError:
            argv = parts[1].split()
        if not argv:
            continue
        if os.path.basename(argv[0]) == "codex" and "app-server" in argv[1:]:
            pids.append(pid)
    return pids


def detect_running_codex(*, runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"running": False, "apps": [], "app_server": False}
    apps = [name for name in ("Codex", "ChatGPT") if _is_proc_running(name, runner=runner)]
    app_server = bool(_find_app_server_pids(runner=runner))
    return {"running": bool(apps or app_server), "apps": apps, "app_server": app_server}


def _default_restart_codex(
    *,
    runner: Callable[..., Any] = subprocess.run,
    kill_fn: Callable[[int, int], None] = os.kill,
    sleep_fn: Callable[[float], None] = time.sleep,
    quit_timeout_sec: float = 5.0,
) -> bool:
    if sys.platform != "darwin":
        return False
    running_apps: list[str] = []
    for app_name in ("Codex", "ChatGPT"):
        if _is_proc_running(app_name, runner=runner):
            running_apps.append(app_name)
            try:
                runner(
                    ["osascript", "-e", f'tell application "{app_name}" to quit'],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            except Exception:
                pass

    # Wait until GUI apps actually exit before relaunching (prevent stale in-memory auth tokens)
    for app_name in running_apps:
        deadline = time.monotonic() + quit_timeout_sec
        while _is_proc_running(app_name, runner=runner) and time.monotonic() < deadline:
            sleep_fn(0.15)
        if _is_proc_running(app_name, runner=runner):
            try:
                runner(
                    ["pkill", "-TERM", "-x", app_name],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
            except Exception:
                pass
            grace_deadline = time.monotonic() + 1.5
            while _is_proc_running(app_name, runner=runner) and time.monotonic() < grace_deadline:
                sleep_fn(0.1)

    # Terminate genuine background `codex ... app-server` PIDs safely (never matching unrelated shells)
    app_server_stopped = False
    srv_pids = _find_app_server_pids(runner=runner)
    if srv_pids:
        signalled = 0
        for pid in srv_pids:
            try:
                kill_fn(pid, signal.SIGTERM)
                signalled += 1
            except OSError:
                continue
        if signalled > 0:
            app_server_stopped = True
            deadline = time.monotonic() + 2.0
            while _find_app_server_pids(runner=runner) and time.monotonic() < deadline:
                sleep_fn(0.1)

    restarted = app_server_stopped
    for app_name in running_apps:
        try:
            runner(
                ["open", "-a", app_name],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            restarted = True
        except Exception:
            continue
    return restarted


def find_codex_desktop_app(explicit_path: Path | None = None) -> Path | None:
    """Locate Codex.app (preferred) or ChatGPT.app on macOS."""
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path).expanduser())
    env_path = os.environ.get("CODEX_APP_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    home = Path.home()
    candidates.extend(
        [
            Path("/Applications/Codex.app"),
            home / "Applications" / "Codex.app",
            Path("/Applications/ChatGPT.app"),
            home / "Applications" / "ChatGPT.app",
        ]
    )
    for c in candidates:
        if c.exists():
            return c
    return None


def launch_codex_app(
    *,
    router_host: str = "127.0.0.1",
    router_port: int = 18088,
    proxy_timezone: str | None = None,
    restart: bool = True,
    app_path: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
    kill_fn: Callable[[int, int], None] = os.kill,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Launch (or cleanly restart) Codex.app / ChatGPT.app strictly bound to the local fail-closed proxy router."""
    if sys.platform != "darwin":
        return {
            "ok": False,
            "status": "error",
            "message": "Запуск Codex.app поддерживается только на macOS.",
        }

    resolved_app = find_codex_desktop_app(app_path)
    if resolved_app is None:
        proxy_url = f"http://{router_host}:{router_port}"
        return {
            "ok": False,
            "status": "app_not_found",
            "proxy_url": proxy_url,
            "message": (
                "Не найдено приложение Codex.app (или ChatGPT.app) в /Applications. "
                f"Установите Codex Desktop или запускайте CLI через прокси {proxy_url}."
            ),
        }

    app_name = resolved_app.stem  # "Codex" or "ChatGPT"
    proxy_url = f"http://{router_host}:{router_port}"

    if restart:
        # Gracefully stop existing desktop app + app-server so new auth.json, installation_id and proxy flags apply cleanly
        if _is_proc_running(app_name, runner=runner):
            try:
                runner(
                    ["osascript", "-e", f'tell application "{app_name}" to quit'],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
            except Exception:
                pass
            deadline = time.monotonic() + 2.5
            while _is_proc_running(app_name, runner=runner) and time.monotonic() < deadline:
                sleep_fn(0.1)
            if _is_proc_running(app_name, runner=runner):
                try:
                    runner(
                        ["pkill", "-x", app_name],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3,
                    )
                except Exception:
                    pass
                grace = time.monotonic() + 1.5
                while _is_proc_running(app_name, runner=runner) and time.monotonic() < grace:
                    sleep_fn(0.1)

        srv_pids = _find_app_server_pids(runner=runner)
        for pid in srv_pids:
            try:
                kill_fn(pid, signal.SIGTERM)
            except OSError:
                continue
        if srv_pids:
            deadline = time.monotonic() + 1.5
            while _find_app_server_pids(runner=runner) and time.monotonic() < deadline:
                sleep_fn(0.1)

    # Propagate proxy env to launchd user session so helper processes (codex app-server) inherit it
    for key, val in (
        ("HTTP_PROXY", proxy_url),
        ("HTTPS_PROXY", proxy_url),
        ("ALL_PROXY", proxy_url),
        ("http_proxy", proxy_url),
        ("https_proxy", proxy_url),
        ("all_proxy", proxy_url),
        ("NO_PROXY", "127.0.0.1,localhost"),
        ("no_proxy", "127.0.0.1,localhost"),
    ):
        try:
            runner(
                ["launchctl", "setenv", key, val],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception:
            pass

    cmd = [
        "open",
        "-na",
        str(resolved_app),
        "--env",
        f"HTTP_PROXY={proxy_url}",
        "--env",
        f"HTTPS_PROXY={proxy_url}",
        "--env",
        f"ALL_PROXY={proxy_url}",
        "--env",
        f"http_proxy={proxy_url}",
        "--env",
        f"https_proxy={proxy_url}",
        "--env",
        f"all_proxy={proxy_url}",
        "--env",
        "NO_PROXY=127.0.0.1,localhost",
        "--env",
        "no_proxy=127.0.0.1,localhost",
        "--env",
        "LANG=en_US.UTF-8",
    ]
    if proxy_timezone:
        cmd.extend(["--env", f"TZ={proxy_timezone}"])
    cmd.extend(["--args", f"--proxy-server={proxy_url}", "--disable-quic"])

    try:
        res = runner(
            cmd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=8,
        )
        rc = getattr(res, "returncode", 0)
        if rc != 0:
            err_txt = (getattr(res, "stderr", "") or "").strip()
            return {
                "ok": False,
                "status": "error",
                "app_name": app_name,
                "app_path": str(resolved_app),
                "proxy_url": proxy_url,
                "message": f"Не удалось запустить {app_name}.app: {err_txt or f'exit {rc}'}",
            }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "app_name": app_name,
            "app_path": str(resolved_app),
            "proxy_url": proxy_url,
            "message": f"Ошибка запуска {app_name}.app: {exc}",
        }

    tz_note = f", TZ={proxy_timezone}" if proxy_timezone else ""
    return {
        "ok": True,
        "status": "ok",
        "app_name": app_name,
        "app_path": str(resolved_app),
        "proxy_url": proxy_url,
        "timezone": proxy_timezone,
        "message": f"{app_name}.app запущен через роутер {proxy_url}{tz_note}.",
    }


def _sync_back_previous_account(
    settings: Settings,
    db: VaultDB,
    prev_alias: str,
    codex_dir: Path,
) -> bool:
    """Persist refreshed ~/.codex/auth.json (and initial installation_id) back to prev_alias."""
    if db.get_account(prev_alias) is None:
        return False
    live_auth = _read_json_safe(codex_dir / "auth.json")
    if not live_auth or not isinstance(live_auth.get("tokens"), dict):
        return False

    live_tokens = live_auth["tokens"]
    if not live_tokens.get("access_token") and not live_tokens.get("refresh_token"):
        return False

    prev_path = account_dir(settings, prev_alias)
    prev_doc = load_codex_auth_file(prev_path)
    prev_acc_id = _extract_auth_account_id(prev_doc)
    live_acc_id = _extract_auth_account_id(live_auth)

    # Guard against overwriting another account's tokens if ~/.codex/auth.json was changed externally
    if prev_acc_id and live_acc_id and prev_acc_id != live_acc_id:
        return False

    # Never overwrite fresher stored tokens (e.g. just re-issued via codex-auth/recover) with stale ~/.codex/auth.json
    prev_tokens = prev_doc.get("tokens") if isinstance(prev_doc, dict) and isinstance(prev_doc.get("tokens"), dict) else {}
    stored_exp = decode_jwt_exp(prev_tokens.get("access_token"))
    live_exp = decode_jwt_exp(live_tokens.get("access_token"))
    if stored_exp is not None and (live_exp is None or stored_exp > live_exp):
        return False

    save_codex_auth_files(prev_path, live_tokens)
    exp_dt = decode_jwt_exp(live_tokens.get("access_token"))
    if exp_dt is not None:
        db.update_account(prev_alias, token_expires_at=exp_dt.isoformat())

    # Preserve existing installation_id for previous account if it didn't have one yet (e.g. acc01)
    live_inst = codex_dir / "installation_id"
    prev_inst = prev_path / "codex_home" / "installation_id"
    if live_inst.exists() and not prev_inst.exists():
        val = live_inst.read_text(encoding="utf-8").strip()
        if val:
            _atomic_write_text(prev_inst, val + "\n", mode=0o600)

    return True


def sync_live_auth_for_alias(
    settings: Settings,
    db: VaultDB,
    alias: str,
    codex_dir: Path | None = None,
) -> bool:
    """Sync fresher tokens from ~/.codex/auth.json back to alias if account_id matches."""
    cdir = Path(codex_dir) if codex_dir is not None else (Path.home() / ".codex")
    live_auth = _read_json_safe(cdir / "auth.json")
    if not live_auth or not isinstance(live_auth.get("tokens"), dict):
        return False
    live_tokens = live_auth["tokens"]
    if not live_tokens.get("access_token") and not live_tokens.get("refresh_token"):
        return False
    acc_path = account_dir(settings, alias)
    stored_doc = load_codex_auth_file(acc_path)
    stored_tokens = stored_doc.get("tokens") if isinstance(stored_doc, dict) and isinstance(stored_doc.get("tokens"), dict) else {}
    if (
        stored_tokens.get("access_token") == live_tokens.get("access_token")
        and stored_tokens.get("refresh_token") == live_tokens.get("refresh_token")
    ):
        return False
    stored_exp = decode_jwt_exp(stored_tokens.get("access_token"))
    live_exp = decode_jwt_exp(live_tokens.get("access_token"))
    if stored_exp is not None and (live_exp is None or stored_exp > live_exp):
        return False
    return _sync_back_previous_account(settings, db, alias, cdir)


def push_account_auth_if_active(
    settings: Settings,
    db: VaultDB,
    alias: str,
    codex_dir: Path | None = None,
    *,
    only_if_newer: bool = False,
) -> bool:
    """If alias is currently active in ~/.codex/auth.json, push its fresh codex_auth.json there."""
    cdir = Path(codex_dir) if codex_dir is not None else (Path.home() / ".codex")
    live_auth = _read_json_safe(cdir / "auth.json")
    if not live_auth:
        return False
    acc_path = account_dir(settings, alias)
    src = acc_path / "codex_auth.json"
    if not src.exists():
        return False
    stored_doc = load_codex_auth_file(acc_path)
    live_acc_id = _extract_auth_account_id(live_auth)
    stored_acc_id = _extract_auth_account_id(stored_doc)
    if not live_acc_id or not stored_acc_id or live_acc_id != stored_acc_id:
        return False
    if only_if_newer:
        live_tokens = live_auth.get("tokens") if isinstance(live_auth.get("tokens"), dict) else {}
        stored_tokens = stored_doc.get("tokens") if isinstance(stored_doc, dict) and isinstance(stored_doc.get("tokens"), dict) else {}
        live_exp = decode_jwt_exp(live_tokens.get("access_token"))
        stored_exp = decode_jwt_exp(stored_tokens.get("access_token"))
        if live_exp is not None and (stored_exp is None or stored_exp <= live_exp):
            return False
    cdir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(cdir / "auth.json", src.read_text(encoding="utf-8"), mode=0o600)
    return True


def _ensure_account_installation_id(
    settings: Settings,
    alias: str,
    codex_dir: Path,
) -> str:
    acc_path = account_dir(settings, alias)
    inst_path = acc_path / "codex_home" / "installation_id"
    if inst_path.exists():
        val = inst_path.read_text(encoding="utf-8").strip()
        if val:
            return val

    # First-time bootstrap: preserve existing ~/.codex/installation_id for acc01
    live_inst = codex_dir / "installation_id"
    if alias == "acc01" and live_inst.exists():
        existing = live_inst.read_text(encoding="utf-8").strip()
        if existing:
            _atomic_write_text(inst_path, existing + "\n", mode=0o600)
            return existing

    new_uuid = str(uuid.uuid4())
    _atomic_write_text(inst_path, new_uuid + "\n", mode=0o600)
    return new_uuid


def switch_account(
    settings: Settings,
    db: VaultDB,
    alias: str,
    *,
    force: bool = False,
    restart_codex: bool = False,
    router: InMemoryProxyRouter | None = None,
    settings_store: SettingsStore | None = None,
    codex_dir: Path | None = None,
    restart_fn: Callable[[], bool] | None = None,
) -> SwitchResult:
    store = settings_store or SettingsStore(settings.resolved_app_settings_path())
    cdir = Path(codex_dir) if codex_dir is not None else (Path.home() / ".codex")
    app_cfg = store.load()

    acc = db.get_account(alias)
    if acc is None:
        return SwitchResult(
            ok=False,
            status="error",
            alias=alias,
            message=f"Аккаунт '{alias}' не найден.",
        )

    if acc.get("status") == "deactivated":
        return SwitchResult(
            ok=False,
            status="blocked_deactivated",
            alias=alias,
            message=f"Аккаунт '{alias}' деактивирован — переключение заблокировано.",
        )

    if not acc.get("proxy_id"):
        return SwitchResult(
            ok=False,
            status="error",
            alias=alias,
            message=f"У аккаунта '{alias}' не привязана прокси (fail-closed).",
        )

    proxy_row = db.get_proxy(acc["proxy_id"])
    if proxy_row is None:
        return SwitchResult(
            ok=False,
            status="error",
            alias=alias,
            message=f"Прокси id={acc['proxy_id']} не найдена в базе (fail-closed).",
        )

    parsed_proxy = _parsed_proxy_from_row(proxy_row)
    in_cd, cd_until = db.is_in_cooldown(acc)
    is_jailed = acc.get("status") == "jailed_403"
    is_probation = acc.get("status") == "probation"
    is_bad_proxy = proxy_row.get("verdict") in ("dead", "burned")

    if not force:
        if is_jailed:
            return SwitchResult(
                ok=False,
                status="needs_confirm",
                alias=alias,
                warning_reason="jailed_403",
                cooldown_until=cd_until,
                proxy_masked=parsed_proxy.masked_url,
                message=f"Аккаунт '{alias}' имеет статус jailed_403. Подтвердите переключение (--force) или выберите другой аккаунт.",
            )
        if is_probation:
            return SwitchResult(
                ok=False,
                status="needs_confirm",
                alias=alias,
                warning_reason="probation",
                cooldown_until=cd_until,
                proxy_masked=parsed_proxy.masked_url,
                message=(
                    f"Аккаунт '{alias}' на испытательном сроке (probation): прошёл тест в тихие часы (off-peak), "
                    "но ещё не подтверждён в пиковое окно OpenAI (16:00–05:00 МСК). "
                    "Подтвердите переключение (--force) или дождитесь автопроверки в пик."
                ),
            )
        if in_cd:
            return SwitchResult(
                ok=False,
                status="needs_confirm",
                alias=alias,
                warning_reason="cooldown",
                cooldown_until=cd_until,
                proxy_masked=parsed_proxy.masked_url,
                message=f"Аккаунт '{alias}' находится в отлёжке (cooldown до {cd_until}). Подтвердите переключение (--force).",
            )
        if is_bad_proxy:
            return SwitchResult(
                ok=False,
                status="needs_confirm",
                alias=alias,
                warning_reason=f"proxy_{proxy_row.get('verdict')}",
                proxy_masked=parsed_proxy.masked_url,
                message=f"Прокси аккаунта '{alias}' имеет статус '{proxy_row.get('verdict')}'. Подтвердите переключение (--force).",
            )

    acc_path = account_dir(settings, alias)
    target_auth = load_codex_auth_file(acc_path)
    if not target_auth or not isinstance(target_auth.get("tokens"), dict) or not target_auth["tokens"].get("access_token"):
        return SwitchResult(
            ok=False,
            status="missing_auth",
            alias=alias,
            proxy_masked=parsed_proxy.masked_url,
            message=f"Нет codex_auth.json для '{alias}'. Сначала выполните OAuth (`codex-mgr acc codex-auth {alias}`).",
        )

    prev_alias = detect_active_alias(settings, db, store, codex_dir=cdir)
    synced_back_alias: str | None = None
    if prev_alias:
        if _sync_back_previous_account(settings, db, prev_alias, cdir):
            synced_back_alias = prev_alias
            # If switching to the same account, reload target_auth after sync-back so we don't clobber fresh tokens
            if prev_alias == alias:
                refreshed_doc = load_codex_auth_file(acc_path)
                if refreshed_doc and isinstance(refreshed_doc.get("tokens"), dict):
                    target_auth = refreshed_doc

    # 1. Switch upstream proxy first (so any subsequent Codex request goes through the target proxy)
    router_updated = False
    if router is not None:
        router.set_upstream(
            parsed_proxy,
            alias=alias,
            country=proxy_row.get("country"),
            exit_ip=proxy_row.get("exit_ip"),
            verdict=proxy_row.get("verdict"),
        )
        router_updated = True

    # 2. Atomically write ~/.codex/auth.json (0600)
    cdir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(cdir / "auth.json", target_auth, mode=0o600)

    # 3. Optionally isolate ~/.codex/installation_id (default ON)
    installation_id_updated = False
    if app_cfg.isolate_installation_id:
        inst_uuid = _ensure_account_installation_id(settings, alias, cdir)
        _atomic_write_text(cdir / "installation_id", inst_uuid + "\n", mode=0o600)
        installation_id_updated = True

    # 4. Persist active_alias in app_settings.json
    store.update(active_alias=alias)

    # 5. Optional soft Codex restart
    codex_restarted = False
    if restart_codex:
        fn = restart_fn or _default_restart_codex
        try:
            codex_restarted = bool(fn())
        except Exception:
            codex_restarted = False

    db.log_event(
        acc["id"],
        "switch",
        "ok",
        {
            "previous_alias": prev_alias,
            "synced_back_alias": synced_back_alias,
            "router_updated": router_updated,
            "installation_id_updated": installation_id_updated,
            "forced": force,
            "proxy_id": proxy_row["id"],
        },
    )

    return SwitchResult(
        ok=True,
        status="ok",
        alias=alias,
        previous_alias=prev_alias,
        synced_back_alias=synced_back_alias,
        router_updated=router_updated,
        installation_id_updated=installation_id_updated,
        codex_restarted=codex_restarted,
        proxy_masked=parsed_proxy.masked_url,
        message=f"Переключено на '{alias}' (прокси {parsed_proxy.masked_url}).",
        details={
            "country": proxy_row.get("country"),
            "exit_ip": proxy_row.get("exit_ip"),
            "isolate_installation_id": app_cfg.isolate_installation_id,
        },
    )
