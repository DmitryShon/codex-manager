from __future__ import annotations

import base64
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from codex_mgr import __version__
from codex_mgr.config import Settings, account_dir, ensure_data_dirs
from codex_mgr.db import ALLOWED_ACCOUNT_COLUMNS, VaultDB, utc_now_iso
from codex_mgr.settings_store import ALLOWED_SETTING_KEYS, AppSettings, SettingsStore

BACKUP_SCHEMA_VERSION = 1

EXPORTABLE_ENV_KEYS: tuple[str, ...] = (
    "HERO_SMS_API_KEY",
    "HERO_SMS_COUNTRIES",
    "HERO_SMS_MAX_PRICE",
    "ALIASMODE_API_URL",
    "CODEX_CLI_BIN",
)

TOP_LEVEL_ACCOUNT_FILES: tuple[str, ...] = (
    "codex_auth.json",
    "web_session.json",
    "passkey.json",
)

CODEX_HOME_EXPORTABLE_FILES: tuple[str, ...] = (
    "auth.json",
    "installation_id",
    "config.toml",
)

IGNORED_FILE_SUFFIXES: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".log", ".tmp"})
IGNORED_FILENAMES: frozenset[str] = frozenset({".DS_Store"})

_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class BackupError(ValueError):
    """Raised when a backup payload is invalid or unsafe."""


def _validate_alias(alias: str) -> str:
    clean = str(alias or "").strip()
    if not clean or not _SAFE_ALIAS_RE.match(clean) or ".." in clean:
        raise BackupError(f"Unsafe or invalid account alias in backup: {alias!r}")
    return clean


def _validate_relative_account_path(rel_path: str) -> Path:
    raw = str(rel_path or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise BackupError(f"Unsafe account file path: {rel_path!r}")
    parts = Path(raw).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise BackupError(f"Path traversal blocked: {rel_path!r}")
    if len(parts) == 1:
        if parts[0] not in TOP_LEVEL_ACCOUNT_FILES:
            raise BackupError(f"Disallowed top-level account file: {rel_path!r}")
    elif parts[0] != "codex_home":
        raise BackupError(f"Disallowed account subdirectory: {rel_path!r}")
    return Path(*parts)


def _encode_file(path: Path) -> dict[str, str]:
    raw = path.read_bytes()
    if b"\x00" not in raw:
        try:
            text = raw.decode("utf-8")
            return {"encoding": "utf8", "content": text}
        except UnicodeDecodeError:
            pass
    return {"encoding": "base64", "content": base64.b64encode(raw).decode("ascii")}


def _decode_file(entry: Any, rel_path: str) -> bytes:
    if isinstance(entry, str):
        return entry.encode("utf-8")
    if not isinstance(entry, dict):
        raise BackupError(f"Invalid file entry for {rel_path}")
    encoding = str(entry.get("encoding") or "utf8").lower()
    content = entry.get("content")
    if not isinstance(content, str):
        raise BackupError(f"Invalid file content for {rel_path}")
    if encoding == "utf8":
        return content.encode("utf-8")
    if encoding == "base64":
        try:
            return base64.b64decode(content.encode("ascii"), validate=True)
        except Exception as exc:
            raise BackupError(f"Invalid base64 content for {rel_path}: {exc}") from None
    raise BackupError(f"Unsupported encoding {encoding!r} for {rel_path}")


def _collect_account_files(settings: Settings, alias: str) -> dict[str, dict[str, str]]:
    acc_root = settings.accounts_dir / alias
    if not acc_root.is_dir():
        return {}

    collected: dict[str, dict[str, str]] = {}

    for filename in TOP_LEVEL_ACCOUNT_FILES:
        file_path = acc_root / filename
        if file_path.is_file() and not file_path.is_symlink():
            collected[filename] = _encode_file(file_path)

    codex_home = acc_root / "codex_home"
    if codex_home.is_dir() and not codex_home.is_symlink():
        for filename in CODEX_HOME_EXPORTABLE_FILES:
            item = codex_home / filename
            if item.is_symlink() or not item.is_file():
                continue
            rel = item.relative_to(acc_root).as_posix()
            collected[rel] = _encode_file(item)

    return collected


def _read_exportable_env(env_path: Path) -> dict[str, str]:
    if not env_path.is_file():
        return {}
    raw = dotenv_values(env_path)
    out: dict[str, str] = {}
    for key in EXPORTABLE_ENV_KEYS:
        val = raw.get(key)
        if val is not None and str(val).strip() != "":
            out[key] = str(val).strip()
    return out


def _write_env_file(env_path: Path, updates: dict[str, str], *, replace: bool) -> list[str]:
    clean_updates: dict[str, str] = {}
    for key in EXPORTABLE_ENV_KEYS:
        if key in updates and updates[key] is not None:
            val = str(updates[key]).strip().replace("\r", "").replace("\n", "")
            if val != "":
                clean_updates[key] = val

    if not clean_updates and not replace:
        return []

    existing_lines: list[str] = []
    if not replace and env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()

    handled: set[str] = set()
    new_lines: list[str] = []
    key_pattern = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")

    for line in existing_lines:
        match = key_pattern.match(line)
        if match and match.group(1) in clean_updates:
            k = match.group(1)
            new_lines.append(f"{k}={clean_updates[k]}")
            handled.add(k)
        else:
            new_lines.append(line)

    for k, v in clean_updates.items():
        if k not in handled:
            new_lines.append(f"{k}={v}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_path.with_name(env_path.name + ".tmp")
    tmp.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_path)
    os.chmod(env_path, 0o600)
    return sorted(clean_updates.keys())


def _merge_proxies_txt(proxies_file: Path, incoming_text: str | None, *, replace: bool) -> None:
    if incoming_text is None:
        return
    incoming_lines = [line.strip() for line in incoming_text.splitlines() if line.strip()]
    if replace:
        final_lines = incoming_lines
    else:
        existing_lines: list[str] = []
        if proxies_file.is_file():
            existing_lines = [
                line.strip()
                for line in proxies_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        seen: set[str] = set()
        final_lines = []
        for line in existing_lines + incoming_lines:
            if line not in seen:
                seen.add(line)
                final_lines.append(line)

    if not final_lines and not replace:
        return

    proxies_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = proxies_file.with_suffix(".txt.tmp")
    tmp.write_text("\n".join(final_lines) + ("\n" if final_lines else ""), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, proxies_file)
    os.chmod(proxies_file, 0o600)


def export_backup(
    settings: Settings,
    db: VaultDB,
    *,
    include_env: bool = True,
    include_sessions: bool = True,
) -> dict[str, Any]:
    """Export the full codex-mgr state (DB, proxies, accounts, sessions, settings, optional .env) into a JSON-serializable dict."""
    db.init_schema()
    proxies = db.list_proxies(free_only=False)
    proxy_url_by_id: dict[int, str] = {int(p["id"]): str(p["raw_url"]) for p in proxies}

    exported_proxies: list[dict[str, Any]] = []
    for p in proxies:
        exported_proxies.append(
            {
                "raw_url": p["raw_url"],
                "host": p["host"],
                "port": int(p["port"]),
                "username": p.get("username"),
                "password": p.get("password"),
                "exit_ip": p.get("exit_ip"),
                "country": p.get("country"),
                "timezone": p.get("timezone"),
                "is_hosting": bool(p.get("is_hosting")),
                "openai_latency_ms": p.get("openai_latency_ms"),
                "verdict": p.get("verdict") or "unchecked",
                "verdict_reason": p.get("verdict_reason"),
                "last_checked_at": p.get("last_checked_at"),
            }
        )

    exported_accounts: list[dict[str, Any]] = []
    total_files = 0
    for acc in db.list_accounts():
        alias = str(acc["alias"])
        proxy_id = acc.get("proxy_id")
        history_rows = db.list_credential_history(int(acc["id"]))
        history = [
            {
                "field": str(h["field"]),
                "old_value": str(h["old_value"]),
                "created_at": str(h["created_at"]),
            }
            for h in reversed(history_rows)
        ]
        files = _collect_account_files(settings, alias) if include_sessions else {}
        total_files += len(files)

        exported_accounts.append(
            {
                "alias": alias,
                "email": acc["email"],
                "password": acc["password"],
                "totp_secret": acc.get("totp_secret"),
                "phone": acc.get("phone"),
                "proxy_raw_url": proxy_url_by_id.get(int(proxy_id)) if proxy_id is not None else None,
                "aliasmode_profile_id": acc.get("aliasmode_profile_id"),
                "status": acc.get("status") or "new",
                "plan_type": acc.get("plan_type"),
                "subscription_expires_at": acc.get("subscription_expires_at"),
                "quota_5h_used_pct": acc.get("quota_5h_used_pct"),
                "quota_weekly_used_pct": acc.get("quota_weekly_used_pct"),
                "token_expires_at": acc.get("token_expires_at"),
                "first_login_at": acc.get("first_login_at"),
                "email_change_after": acc.get("email_change_after"),
                "email_change_ready": int(acc.get("email_change_ready") or 0),
                "cooldown_until": acc.get("cooldown_until"),
                "notes": acc.get("notes"),
                "purchase_info": acc.get("purchase_info"),
                "auto_switch_enabled": int(
                    1 if acc.get("auto_switch_enabled") is None else acc.get("auto_switch_enabled")
                ),
                "post_jail": int(acc.get("post_jail") or 0),
                "created_at": acc.get("created_at"),
                "updated_at": acc.get("updated_at"),
                "credential_history": history,
                "files": files,
            }
        )

    blacklist = [
        {
            "email": str(row["email"]),
            "reason": str(row["reason"]),
            "created_at": str(row["created_at"]),
        }
        for row in reversed(db.list_blacklist())
    ]

    app_settings = SettingsStore(settings.resolved_app_settings_path()).load().to_dict()
    proxies_txt = (
        settings.proxies_file.read_text(encoding="utf-8")
        if settings.proxies_file.is_file()
        else ""
    )
    env_map = _read_exportable_env(settings.root_dir / ".env") if include_env else {}

    return {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "app_version": __version__,
        "includes": {
            "env": bool(include_env),
            "sessions": bool(include_sessions),
        },
        "counts": {
            "proxies": len(exported_proxies),
            "accounts": len(exported_accounts),
            "files": total_files,
            "blacklist": len(blacklist),
            "env_keys": len(env_map),
        },
        "app_settings": app_settings,
        "env": env_map,
        "proxies_txt": proxies_txt,
        "proxies": exported_proxies,
        "accounts": exported_accounts,
        "blacklist": blacklist,
    }


def write_backup_file(payload: dict[str, Any], output_path: Path) -> Path:
    dest = Path(output_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    os.chmod(dest, 0o600)
    return dest


def load_backup_file(input_path: Path) -> dict[str, Any]:
    src = Path(input_path).expanduser().resolve()
    if not src.is_file():
        raise BackupError(f"Backup file not found: {src}")
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"Failed to parse backup JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise BackupError("Backup JSON root must be an object")
    return raw


def import_backup(
    settings: Settings,
    db: VaultDB,
    payload: dict[str, Any],
    *,
    mode: str = "merge",
    reset_aliasmode_profiles: bool = True,
    include_env: bool = True,
    include_sessions: bool = True,
) -> dict[str, Any]:
    """Import a codex-mgr JSON backup into settings/db. Never returns secrets in the result."""
    if not isinstance(payload, dict):
        raise BackupError("Backup payload must be a JSON object")
    schema_version = payload.get("schema_version")
    if schema_version != BACKUP_SCHEMA_VERSION:
        raise BackupError(
            f"Unsupported backup schema_version={schema_version!r} (expected {BACKUP_SCHEMA_VERSION})"
        )
    norm_mode = str(mode or "merge").strip().lower()
    if norm_mode not in ("merge", "replace"):
        raise BackupError(f"Invalid import mode: {mode!r} (expected 'merge' or 'replace')")

    proxies_in = payload.get("proxies") or []
    accounts_in = payload.get("accounts") or []
    blacklist_in = payload.get("blacklist") or []
    if not isinstance(proxies_in, list) or not isinstance(accounts_in, list) or not isinstance(blacklist_in, list):
        raise BackupError("Backup fields 'proxies', 'accounts', and 'blacklist' must be lists")

    # Pre-validate account aliases and file paths before mutating state
    for acc_in in accounts_in:
        if not isinstance(acc_in, dict):
            raise BackupError("Each entry in 'accounts' must be an object")
        _validate_alias(acc_in.get("alias", ""))
        files_in = acc_in.get("files") or {}
        if not isinstance(files_in, dict):
            raise BackupError(f"Invalid 'files' map for account {acc_in.get('alias')!r}")
        for rel_path, entry in files_in.items():
            _validate_relative_account_path(rel_path)
            _decode_file(entry, rel_path)

    ensure_data_dirs(settings)
    db.init_schema()
    warnings: list[str] = []

    if norm_mode == "replace":
        with db._connect() as conn:
            conn.execute("DELETE FROM credential_history;")
            conn.execute("DELETE FROM events;")
            conn.execute("DELETE FROM accounts;")
            conn.execute("DELETE FROM proxies;")
            conn.execute("DELETE FROM blacklist;")
        if settings.accounts_dir.is_dir():
            for child in list(settings.accounts_dir.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)

    # 1. Proxies
    proxy_id_by_url: dict[str, int] = {}
    proxies_imported = 0
    for p in proxies_in:
        if not isinstance(p, dict) or not p.get("raw_url") or not p.get("host") or not p.get("port"):
            warnings.append("Пропущена некорректная запись прокси")
            continue
        raw_url = str(p["raw_url"]).strip()
        pid = db.upsert_proxy(
            raw_url=raw_url,
            host=str(p["host"]).strip(),
            port=int(p["port"]),
            username=p.get("username"),
            password=p.get("password"),
            exit_ip=p.get("exit_ip"),
            country=p.get("country"),
            timezone_name=p.get("timezone"),
            is_hosting=bool(p.get("is_hosting", False)),
            openai_latency_ms=p.get("openai_latency_ms"),
            verdict=str(p.get("verdict") or "unchecked"),
            verdict_reason=p.get("verdict_reason"),
            last_checked_at=p.get("last_checked_at"),
        )
        proxy_id_by_url[raw_url] = pid
        proxies_imported += 1

    # Also index any pre-existing proxies (useful in merge mode)
    for existing_p in db.list_proxies(free_only=False):
        proxy_id_by_url.setdefault(str(existing_p["raw_url"]), int(existing_p["id"]))

    # 2. Accounts + credential history + files
    accounts_created = 0
    accounts_updated = 0
    files_restored = 0

    for acc_in in accounts_in:
        alias = _validate_alias(acc_in["alias"])
        email = str(acc_in.get("email") or "").strip()
        password = str(acc_in.get("password") or "")
        if not email:
            warnings.append(f"Пропущен аккаунт {alias}: пустой email")
            continue

        proxy_raw_url = acc_in.get("proxy_raw_url")
        proxy_id = proxy_id_by_url.get(str(proxy_raw_url).strip()) if proxy_raw_url else None
        profile_id = None if reset_aliasmode_profiles else acc_in.get("aliasmode_profile_id")

        existing = db.get_account(alias)
        existing_by_email = db.get_account_by_email(email)

        if existing is None and existing_by_email is not None:
            # Same email already exists under another alias in merge mode -> update that account
            target_alias = str(existing_by_email["alias"])
            warnings.append(
                f"Email из бэкапа ({alias}) уже привязан к локальному алиасу {target_alias}: обновлён {target_alias}"
            )
            alias = target_alias
            existing = existing_by_email

        with db._connect() as conn:
            # Resolve UNIQUE constraints on proxy_id and aliasmode_profile_id before writing
            if proxy_id is not None:
                conn.execute(
                    "UPDATE accounts SET proxy_id = NULL WHERE proxy_id = ? AND alias != ?",
                    (proxy_id, alias),
                )
            if profile_id is not None:
                conn.execute(
                    "UPDATE accounts SET aliasmode_profile_id = NULL WHERE aliasmode_profile_id = ? AND alias != ?",
                    (profile_id, alias),
                )
            if existing is not None:
                # Avoid email unique conflict if email belongs to a different alias
                other_email = conn.execute(
                    "SELECT alias FROM accounts WHERE LOWER(email) = LOWER(?) AND alias != ?",
                    (email, alias),
                ).fetchone()
                if other_email is not None:
                    warnings.append(
                        f"Конфликт email для {alias} с существующим {other_email['alias']}: пропущено обновление email"
                    )
                    email_to_write = str(existing["email"])
                else:
                    email_to_write = email

                update_fields = {
                    "email": email_to_write,
                    "password": password,
                    "totp_secret": acc_in.get("totp_secret"),
                    "phone": acc_in.get("phone"),
                    "proxy_id": proxy_id,
                    "aliasmode_profile_id": profile_id,
                    "status": str(acc_in.get("status") or "new"),
                    "plan_type": acc_in.get("plan_type"),
                    "subscription_expires_at": acc_in.get("subscription_expires_at"),
                    "quota_5h_used_pct": acc_in.get("quota_5h_used_pct"),
                    "quota_weekly_used_pct": acc_in.get("quota_weekly_used_pct"),
                    "token_expires_at": acc_in.get("token_expires_at"),
                    "first_login_at": acc_in.get("first_login_at"),
                    "email_change_after": acc_in.get("email_change_after"),
                    "email_change_ready": int(acc_in.get("email_change_ready") or 0),
                    "cooldown_until": acc_in.get("cooldown_until"),
                    "notes": acc_in.get("notes"),
                    "purchase_info": acc_in.get("purchase_info"),
                    "auto_switch_enabled": int(
                        1
                        if acc_in.get("auto_switch_enabled") is None
                        else (1 if acc_in.get("auto_switch_enabled") else 0)
                    ),
                    "post_jail": int(1 if acc_in.get("post_jail") else 0),
                }
                # Double-check against ALLOWED_ACCOUNT_COLUMNS
                cols = [k for k in update_fields if k in ALLOWED_ACCOUNT_COLUMNS]
                assignments = ", ".join(f"{c} = ?" for c in cols) + ", updated_at = ?"
                vals = [update_fields[c] for c in cols] + [acc_in.get("updated_at") or utc_now_iso(), alias]
                conn.execute(f"UPDATE accounts SET {assignments} WHERE alias = ?", vals)
                acc_id = int(existing["id"])
                accounts_updated += 1
            else:
                now = utc_now_iso()
                cur = conn.execute(
                    """
                    INSERT INTO accounts (
                        alias, email, password, totp_secret, phone,
                        proxy_id, aliasmode_profile_id, status,
                        plan_type, subscription_expires_at,
                        quota_5h_used_pct, quota_weekly_used_pct,
                        token_expires_at, first_login_at,
                        email_change_after, email_change_ready,
                        cooldown_until, notes, purchase_info, auto_switch_enabled, post_jail,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        alias,
                        email,
                        password,
                        acc_in.get("totp_secret"),
                        acc_in.get("phone"),
                        proxy_id,
                        profile_id,
                        str(acc_in.get("status") or "new"),
                        acc_in.get("plan_type"),
                        acc_in.get("subscription_expires_at"),
                        acc_in.get("quota_5h_used_pct"),
                        acc_in.get("quota_weekly_used_pct"),
                        acc_in.get("token_expires_at"),
                        acc_in.get("first_login_at"),
                        acc_in.get("email_change_after"),
                        int(acc_in.get("email_change_ready") or 0),
                        acc_in.get("cooldown_until"),
                        acc_in.get("notes"),
                        acc_in.get("purchase_info"),
                        int(
                            1
                            if acc_in.get("auto_switch_enabled") is None
                            else (1 if acc_in.get("auto_switch_enabled") else 0)
                        ),
                        int(1 if acc_in.get("post_jail") else 0),
                        acc_in.get("created_at") or now,
                        acc_in.get("updated_at") or now,
                    ),
                )
                assert cur.lastrowid is not None
                acc_id = int(cur.lastrowid)
                accounts_created += 1

            # Credential history (dedup)
            existing_hist = {
                (str(r["field"]), str(r["old_value"]), str(r["created_at"]))
                for r in conn.execute(
                    "SELECT field, old_value, created_at FROM credential_history WHERE account_id = ?",
                    (acc_id,),
                ).fetchall()
            }
            for h in acc_in.get("credential_history") or []:
                if not isinstance(h, dict):
                    continue
                key_tuple = (
                    str(h.get("field") or ""),
                    str(h.get("old_value") or ""),
                    str(h.get("created_at") or utc_now_iso()),
                )
                if key_tuple[0] and key_tuple[1] and key_tuple not in existing_hist:
                    conn.execute(
                        "INSERT INTO credential_history (account_id, field, old_value, created_at) VALUES (?, ?, ?, ?)",
                        (acc_id, key_tuple[0], key_tuple[1], key_tuple[2]),
                    )
                    existing_hist.add(key_tuple)

        # Account session files
        if include_sessions:
            files_in = acc_in.get("files") or {}
            if files_in:
                acc_root = account_dir(settings, alias).resolve()
                for rel_str, entry in files_in.items():
                    rel = _validate_relative_account_path(rel_str)
                    # Skip legacy bulky codex-cli cache/plugins/sqlite files from older backups
                    if rel.parts[0] == "codex_home" and (
                        len(rel.parts) != 2 or rel.parts[1] not in CODEX_HOME_EXPORTABLE_FILES
                    ):
                        continue
                    dest = (acc_root / rel).resolve()
                    try:
                        dest.relative_to(acc_root)
                    except ValueError:
                        raise BackupError(f"Path escape blocked: {rel_str!r}") from None
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.chmod(dest.parent, 0o700)
                    raw_bytes = _decode_file(entry, rel_str)
                    tmp = dest.with_name(dest.name + ".tmp")
                    tmp.write_bytes(raw_bytes)
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, dest)
                    os.chmod(dest, 0o600)
                    files_restored += 1

                # Ensure codex_auth.json <-> codex_home/auth.json consistency
                codex_auth = acc_root / "codex_auth.json"
                home_auth = acc_root / "codex_home" / "auth.json"
                if codex_auth.is_file() and not home_auth.is_file():
                    home_auth.write_bytes(codex_auth.read_bytes())
                    os.chmod(home_auth, 0o600)
                elif home_auth.is_file() and not codex_auth.is_file():
                    codex_auth.write_bytes(home_auth.read_bytes())
                    os.chmod(codex_auth, 0o600)

                if codex_auth.is_file():
                    from codex_mgr.switcher import push_account_auth_if_active

                    push_account_auth_if_active(settings, db, alias, only_if_newer=True)

    # 3. Blacklist
    blacklist_imported = 0
    for item in blacklist_in:
        if not isinstance(item, dict) or not item.get("email"):
            continue
        db.add_blacklist(str(item["email"]), str(item.get("reason") or "imported"))
        blacklist_imported += 1

    # 4. proxies.txt
    _merge_proxies_txt(
        settings.proxies_file,
        payload.get("proxies_txt") if isinstance(payload.get("proxies_txt"), str) else None,
        replace=(norm_mode == "replace"),
    )

    # 5. app_settings.json
    app_settings_restored = False
    raw_settings = payload.get("app_settings")
    if isinstance(raw_settings, dict):
        store = SettingsStore(settings.resolved_app_settings_path())
        filtered = {k: v for k, v in raw_settings.items() if k in ALLOWED_SETTING_KEYS}
        active_alias = filtered.get("active_alias")
        if active_alias and db.get_account(str(active_alias)) is None:
            filtered["active_alias"] = None
        if norm_mode == "replace":
            store.save(AppSettings())
        if filtered:
            store.update(**filtered)
            app_settings_restored = True

    # 6. .env
    env_keys_updated: list[str] = []
    if include_env and isinstance(payload.get("env"), dict):
        env_keys_updated = _write_env_file(
            settings.root_dir / ".env",
            payload["env"],
            replace=(norm_mode == "replace"),
        )

    return {
        "ok": True,
        "mode": norm_mode,
        "reset_aliasmode_profiles": bool(reset_aliasmode_profiles),
        "proxies_imported": proxies_imported,
        "accounts_created": accounts_created,
        "accounts_updated": accounts_updated,
        "files_restored": files_restored,
        "blacklist_imported": blacklist_imported,
        "app_settings_restored": app_settings_restored,
        "env_keys_updated": env_keys_updated,
        "warnings": warnings,
    }
