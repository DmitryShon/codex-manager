from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

ALLOWED_ACCOUNT_COLUMNS: frozenset[str] = frozenset(
    {
        "email",
        "password",
        "totp_secret",
        "phone",
        "proxy_id",
        "aliasmode_profile_id",
        "status",
        "plan_type",
        "subscription_expires_at",
        "quota_5h_used_pct",
        "quota_weekly_used_pct",
        "quota_5h_reset_at",
        "quota_weekly_reset_at",
        "quota_checked_at",
        "token_expires_at",
        "first_login_at",
        "email_change_after",
        "email_change_ready",
        "cooldown_until",
        "notes",
        "purchase_info",
        "auto_switch_enabled",
        "post_jail",
    }
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class VaultDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS proxies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raw_url TEXT UNIQUE NOT NULL,
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    username TEXT,
                    password TEXT,
                    exit_ip TEXT,
                    country TEXT,
                    timezone TEXT,
                    is_hosting INTEGER NOT NULL DEFAULT 0,
                    openai_latency_ms INTEGER,
                    verdict TEXT NOT NULL DEFAULT 'unchecked',
                    verdict_reason TEXT,
                    last_checked_at TEXT
                );

                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    totp_secret TEXT,
                    phone TEXT,
                    proxy_id INTEGER UNIQUE REFERENCES proxies(id) ON DELETE RESTRICT,
                    aliasmode_profile_id TEXT UNIQUE,
                    status TEXT NOT NULL DEFAULT 'new',
                    plan_type TEXT,
                    subscription_expires_at TEXT,
                    quota_5h_used_pct REAL,
                    quota_weekly_used_pct REAL,
                    quota_5h_reset_at TEXT,
                    quota_weekly_reset_at TEXT,
                    quota_checked_at TEXT,
                    token_expires_at TEXT,
                    first_login_at TEXT,
                    email_change_after TEXT,
                    email_change_ready INTEGER NOT NULL DEFAULT 0,
                    cooldown_until TEXT,
                    notes TEXT,
                    purchase_info TEXT,
                    auto_switch_enabled INTEGER NOT NULL DEFAULT 1,
                    post_jail INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    details_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS blacklist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT UNIQUE NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS credential_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                    field TEXT NOT NULL,
                    old_value TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS gateway_sticky_sessions (
                    chat_key TEXT PRIMARY KEY,
                    alias TEXT NOT NULL,
                    mapped_session_id TEXT NOT NULL,
                    mapped_thread_id TEXT NOT NULL,
                    mapped_cache_key TEXT NOT NULL,
                    foreign_hashes_json TEXT NOT NULL DEFAULT '[]',
                    foreign_item_ids_json TEXT NOT NULL DEFAULT '[]',
                    switch_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_account_id ON events(account_id);
                CREATE INDEX IF NOT EXISTS idx_proxies_verdict ON proxies(verdict);
                CREATE INDEX IF NOT EXISTS idx_cred_history_account_id ON credential_history(account_id);
                CREATE INDEX IF NOT EXISTS idx_gateway_sticky_last_used ON gateway_sticky_sessions(last_used_at);
                """
            )
            existing_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(accounts)").fetchall()
            }
            for col_name, col_type in (
                ("quota_5h_reset_at", "TEXT"),
                ("quota_weekly_reset_at", "TEXT"),
                ("quota_checked_at", "TEXT"),
                ("purchase_info", "TEXT"),
                ("auto_switch_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("post_jail", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE accounts ADD COLUMN {col_name} {col_type}")
            # Backfill legacy jailed accounts (created before post_jail existed):
            # mark them post_jail=1 and remove them from the auto-switch pool by default.
            conn.execute(
                """
                UPDATE accounts
                SET post_jail = 1, auto_switch_enabled = 0, updated_at = ?
                WHERE status = 'jailed_403' AND COALESCE(post_jail, 0) = 0
                """,
                (utc_now_iso(),),
            )
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    def upsert_proxy(
        self,
        raw_url: str,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        *,
        exit_ip: str | None = None,
        country: str | None = None,
        timezone_name: str | None = None,
        is_hosting: bool | int = 0,
        openai_latency_ms: int | None = None,
        verdict: str = "unchecked",
        verdict_reason: str | None = None,
        last_checked_at: str | None = None,
    ) -> int:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO proxies (
                    raw_url, host, port, username, password,
                    exit_ip, country, timezone, is_hosting,
                    openai_latency_ms, verdict, verdict_reason, last_checked_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(raw_url) DO UPDATE SET
                    host = excluded.host,
                    port = excluded.port,
                    username = excluded.username,
                    password = excluded.password,
                    exit_ip = COALESCE(excluded.exit_ip, proxies.exit_ip),
                    country = COALESCE(excluded.country, proxies.country),
                    timezone = COALESCE(excluded.timezone, proxies.timezone),
                    is_hosting = CASE
                        WHEN excluded.verdict = 'unchecked' THEN proxies.is_hosting
                        ELSE excluded.is_hosting
                    END,
                    openai_latency_ms = CASE
                        WHEN excluded.verdict = 'unchecked' THEN proxies.openai_latency_ms
                        ELSE excluded.openai_latency_ms
                    END,
                    verdict = CASE
                        WHEN excluded.verdict = 'unchecked' THEN proxies.verdict
                        ELSE excluded.verdict
                    END,
                    verdict_reason = CASE
                        WHEN excluded.verdict = 'unchecked' THEN proxies.verdict_reason
                        ELSE excluded.verdict_reason
                    END,
                    last_checked_at = COALESCE(excluded.last_checked_at, proxies.last_checked_at)
                """,
                (
                    raw_url,
                    host,
                    int(port),
                    username,
                    password,
                    exit_ip,
                    country,
                    timezone_name,
                    1 if is_hosting else 0,
                    openai_latency_ms,
                    verdict,
                    verdict_reason,
                    last_checked_at,
                ),
            )
            row = conn.execute("SELECT id FROM proxies WHERE raw_url = ?", (raw_url,)).fetchone()
            assert row is not None
            return int(row["id"])

    def get_proxy(self, proxy_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT p.*, a.alias AS assigned_alias
                FROM proxies p
                LEFT JOIN accounts a ON a.proxy_id = p.id
                WHERE p.id = ?
                """,
                (proxy_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_proxy_by_url(self, raw_url: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT p.*, a.alias AS assigned_alias
                FROM proxies p
                LEFT JOIN accounts a ON a.proxy_id = p.id
                WHERE p.raw_url = ?
                """,
                (raw_url,),
            ).fetchone()
            return dict(row) if row else None

    def list_proxies(self, free_only: bool = False) -> list[dict[str, Any]]:
        where_clause = "WHERE a.id IS NULL" if free_only else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, a.alias AS assigned_alias
                FROM proxies p
                LEFT JOIN accounts a ON a.proxy_id = p.id
                {where_clause}
                ORDER BY
                    CASE p.verdict
                        WHEN 'good' THEN 0
                        WHEN 'warn' THEN 1
                        WHEN 'unchecked' THEN 2
                        WHEN 'burned' THEN 3
                        ELSE 4
                    END,
                    COALESCE(p.openai_latency_ms, 999999) ASC,
                    p.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def pick_best_free_proxy(self, max_latency_ms: int | None = None) -> dict[str, Any] | None:
        params: list[Any] = []
        latency_filter = ""
        if max_latency_ms is not None:
            latency_filter = "AND p.openai_latency_ms IS NOT NULL AND p.openai_latency_ms <= ?"
            params.append(max_latency_ms)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT p.*
                FROM proxies p
                LEFT JOIN accounts a ON a.proxy_id = p.id
                WHERE a.id IS NULL
                  AND p.verdict IN ('good', 'warn')
                  {latency_filter}
                ORDER BY
                    CASE p.verdict WHEN 'good' THEN 0 ELSE 1 END,
                    COALESCE(p.openai_latency_ms, 999999) ASC,
                    p.id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
            return dict(row) if row else None

    def delete_unused_proxies(self, keep_ids: set[int] | None = None) -> int:
        with self._connect() as conn:
            if keep_ids:
                placeholders = ",".join("?" for _ in keep_ids)
                cur = conn.execute(
                    f"""
                    DELETE FROM proxies
                    WHERE id NOT IN (SELECT proxy_id FROM accounts WHERE proxy_id IS NOT NULL)
                      AND id NOT IN ({placeholders})
                    """,
                    list(keep_ids),
                )
            else:
                cur = conn.execute(
                    """
                    DELETE FROM proxies
                    WHERE id NOT IN (SELECT proxy_id FROM accounts WHERE proxy_id IS NOT NULL)
                      AND verdict IN ('dead', 'burned')
                    """
                )
            return int(cur.rowcount)

    def create_account(
        self,
        alias: str,
        email: str,
        password: str,
        proxy_id: int | None = None,
        totp_secret: str | None = None,
        aliasmode_profile_id: str | None = None,
        notes: str | None = None,
        purchase_info: str | None = None,
        auto_switch_enabled: bool = True,
        post_jail: bool = False,
    ) -> int:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO accounts (
                    alias, email, password, totp_secret,
                    proxy_id, aliasmode_profile_id, status, notes,
                    purchase_info, auto_switch_enabled, post_jail,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?)
                """,
                (
                    alias,
                    email,
                    password,
                    totp_secret,
                    proxy_id,
                    aliasmode_profile_id,
                    notes,
                    purchase_info,
                    1 if auto_switch_enabled else 0,
                    1 if post_jail else 0,
                    now,
                    now,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_account(self, alias: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE alias = ?", (alias,)).fetchone()
            return dict(row) if row else None

    def get_account_by_email(self, email: str) -> dict[str, Any] | None:
        norm = email.strip().lower()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE LOWER(email) = ?", (norm,)).fetchone()
            return dict(row) if row else None

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def update_account(self, alias: str, **fields: Any) -> None:
        if not fields:
            return
        invalid = set(fields.keys()) - ALLOWED_ACCOUNT_COLUMNS
        if invalid:
            raise ValueError(f"Disallowed account column(s): {sorted(invalid)}")

        fields["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{col} = ?" for col in fields)
        values = list(fields.values()) + [alias]
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE accounts SET {assignments} WHERE alias = ?", values)
            if cur.rowcount == 0:
                raise KeyError(f"Account not found: {alias}")

    def set_account_proxy(self, alias: str, proxy_id: int | None) -> None:
        self.update_account(alias, proxy_id=proxy_id)

    def set_auto_switch_pool(
        self,
        *,
        enabled: bool,
        aliases: list[str] | None = None,
        include_post_jail: bool = False,
    ) -> int:
        val = 1 if enabled else 0
        now = utc_now_iso()
        with self._connect() as conn:
            if aliases is not None:
                cleaned = [a.strip() for a in aliases if a and a.strip()]
                if not cleaned:
                    return 0
                placeholders = ",".join("?" for _ in cleaned)
                cur = conn.execute(
                    f"UPDATE accounts SET auto_switch_enabled = ?, updated_at = ? WHERE alias IN ({placeholders})",
                    [val, now, *cleaned],
                )
            elif enabled and not include_post_jail:
                cur = conn.execute(
                    """
                    UPDATE accounts
                    SET auto_switch_enabled = ?, updated_at = ?
                    WHERE COALESCE(post_jail, 0) = 0
                      AND COALESCE(status, '') NOT IN ('jailed_403', 'deactivated')
                    """,
                    (val, now),
                )
            else:
                cur = conn.execute(
                    "UPDATE accounts SET auto_switch_enabled = ?, updated_at = ?",
                    (val, now),
                )
            return int(cur.rowcount)

    def set_proxy_verdict(self, proxy_id: int, verdict: str, reason: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE proxies SET verdict = ?, verdict_reason = ?, last_checked_at = ? WHERE id = ?",
                (verdict, reason, utc_now_iso(), int(proxy_id)),
            )

    def delete_account(self, alias: str) -> dict[str, Any] | None:
        acc = self.get_account(alias)
        if not acc:
            return None
        with self._connect() as conn:
            conn.execute("UPDATE accounts SET proxy_id = NULL WHERE alias = ?", (alias,))
            conn.execute("DELETE FROM accounts WHERE alias = ?", (alias,))
        return acc

    def add_blacklist(self, email: str, reason: str) -> int:
        norm = email.strip().lower()
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO blacklist (email, reason, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    reason = excluded.reason,
                    created_at = excluded.created_at
                """,
                (norm, reason.strip() or "blacklisted", now),
            )
            row = conn.execute("SELECT id FROM blacklist WHERE email = ?", (norm,)).fetchone()
            assert row is not None
            return int(row["id"])

    def get_blacklist_entry(self, email: str) -> dict[str, Any] | None:
        norm = email.strip().lower()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM blacklist WHERE email = ?", (norm,)).fetchone()
            return dict(row) if row else None

    def list_blacklist(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM blacklist ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def remove_blacklist(self, email: str) -> bool:
        norm = email.strip().lower()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM blacklist WHERE email = ?", (norm,))
            return cur.rowcount > 0

    def record_credential_backup(self, account_id: int, field: str, old_value: str | None) -> int | None:
        if old_value is None or not str(old_value):
            return None
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO credential_history (account_id, field, old_value, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (int(account_id), field, str(old_value), now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_credential_history(self, account_id: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM credential_history WHERE account_id = ? ORDER BY id DESC",
                (int(account_id),),
            ).fetchall()
            return [dict(r) for r in rows]

    def log_event(
        self,
        account_id: int | None,
        event_type: str,
        status: str,
        details: dict[str, Any] | None = None,
    ) -> int:
        now = utc_now_iso()
        payload = json.dumps(details, ensure_ascii=False) if details is not None else None
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (account_id, event_type, status, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (account_id, event_type, status, payload, now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_events(self, account_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if account_id is not None:
                rows = conn.execute(
                    "SELECT * FROM events WHERE account_id = ? ORDER BY id DESC LIMIT ?",
                    (account_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def is_in_cooldown(account: dict[str, Any] | None) -> tuple[bool, str | None]:
        if not account:
            return False, None
        until_raw = account.get("cooldown_until")
        until_dt = _parse_iso(until_raw)
        if until_dt is None:
            return False, None
        if until_dt > datetime.now(timezone.utc):
            return True, until_raw
        return False, None

    @staticmethod
    def is_email_change_waiting(account: dict[str, Any] | None) -> tuple[bool, str | None]:
        if not account:
            return False, None
        after_raw = account.get("email_change_after")
        after_dt = _parse_iso(after_raw)
        if after_dt is None:
            return False, None
        if after_dt > datetime.now(timezone.utc):
            return True, after_raw
        return False, None

    # ------------------------------------------------------------------
    # Gateway persistent sticky sessions
    # ------------------------------------------------------------------

    def list_gateway_sticky_sessions(self) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT chat_key, alias, mapped_session_id, mapped_thread_id, mapped_cache_key,
                           foreign_hashes_json, foreign_item_ids_json, switch_count, created_at, last_used_at
                    FROM gateway_sticky_sessions
                    ORDER BY last_used_at DESC
                    """
                ).fetchall()
                return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []

    def upsert_gateway_sticky_session(
        self,
        *,
        chat_key: str,
        alias: str,
        mapped_session_id: str,
        mapped_thread_id: str,
        mapped_cache_key: str,
        foreign_hashes: set[str] | list[str],
        foreign_item_ids: set[str] | list[str],
        switch_count: int,
        created_at: str,
        last_used_at: str | None = None,
    ) -> None:
        now = last_used_at or utc_now_iso()
        hashes_json = json.dumps(sorted(set(foreign_hashes)), ensure_ascii=False)
        ids_json = json.dumps(sorted(set(foreign_item_ids)), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO gateway_sticky_sessions (
                    chat_key, alias, mapped_session_id, mapped_thread_id, mapped_cache_key,
                    foreign_hashes_json, foreign_item_ids_json, switch_count, created_at, last_used_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_key) DO UPDATE SET
                    alias = excluded.alias,
                    mapped_session_id = excluded.mapped_session_id,
                    mapped_thread_id = excluded.mapped_thread_id,
                    mapped_cache_key = excluded.mapped_cache_key,
                    foreign_hashes_json = excluded.foreign_hashes_json,
                    foreign_item_ids_json = excluded.foreign_item_ids_json,
                    switch_count = excluded.switch_count,
                    created_at = excluded.created_at,
                    last_used_at = excluded.last_used_at
                """,
                (
                    chat_key,
                    alias,
                    mapped_session_id,
                    mapped_thread_id,
                    mapped_cache_key,
                    hashes_json,
                    ids_json,
                    int(switch_count),
                    created_at,
                    now,
                ),
            )

    def delete_gateway_sticky_sessions(self, chat_keys: list[str]) -> int:
        if not chat_keys:
            return 0
        placeholders = ",".join("?" for _ in chat_keys)
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    f"DELETE FROM gateway_sticky_sessions WHERE chat_key IN ({placeholders})",
                    tuple(chat_keys),
                )
                return int(cur.rowcount or 0)
        except sqlite3.OperationalError:
            return 0
