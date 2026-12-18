from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from codex_mgr.backup import (
    BACKUP_SCHEMA_VERSION,
    BackupError,
    export_backup,
    import_backup,
    load_backup_file,
    write_backup_file,
)
from codex_mgr.config import Settings, account_dir, ensure_data_dirs
from codex_mgr.db import VaultDB
from codex_mgr.settings_store import SettingsStore


def _make_settings(root: Path) -> Settings:
    data_dir = root / "data"
    return Settings(
        root_dir=root,
        data_dir=data_dir,
        db_path=data_dir / "vault.db",
        proxies_file=data_dir / "proxies.txt",
        accounts_dir=data_dir / "accounts",
        aliasmode_api_url="http://127.0.0.1:50400",
        herosms_api_key="",
        herosms_countries=[4, 16, 10, 52],
        app_settings_path=data_dir / "app_settings.json",
    )


def test_backup_roundtrip_exports_everything_and_resets_aliasmode_profiles(tmp_path: Path):
    src_root = tmp_path / "src_mac"
    src_settings = _make_settings(src_root)
    ensure_data_dirs(src_settings)
    src_db = VaultDB(src_settings.db_path)
    src_db.init_schema()

    # Seed .env, proxies.txt, app_settings, proxies, accounts, credential_history, blacklist, files
    (src_root / ".env").write_text(
        "HERO_SMS_API_KEY=secret_hero_key_123\nHERO_SMS_COUNTRIES=4,16\nUNRELATED_VAR=skipme\n",
        encoding="utf-8",
    )
    src_settings.proxies_file.write_text("http://u1:p1@10.0.0.1:8080\nhttp://u2:p2@10.0.0.2:8080\n", encoding="utf-8")
    SettingsStore(src_settings.resolved_app_settings_path()).update(
        router_port=18099,
        headless_default=True,
        isolate_installation_id=True,
        auto_check_enabled=True,
        auto_check_interval_min=15,
        active_alias="acc01",
    )

    p1 = src_db.upsert_proxy(
        "http://u1:p1@10.0.0.1:8080",
        "10.0.0.1",
        8080,
        "u1",
        "p1",
        exit_ip="198.51.100.1",
        country="NL",
        timezone_name="Europe/Amsterdam",
        openai_latency_ms=420,
        verdict="good",
    )
    src_db.upsert_proxy(
        "http://u2:p2@10.0.0.2:8080",
        "10.0.0.2",
        8080,
        "u2",
        "p2",
        verdict="warn",
    )

    acc_id = src_db.create_account(
        alias="acc01",
        email="acc01@example.com",
        password="pw1",
        proxy_id=p1,
        totp_secret="JBSWY3DPEHPK3PXP",
        aliasmode_profile_id="old_prof_123",
        notes="primary test",
    )
    src_db.update_account(
        "acc01",
        status="ready",
        plan_type="plus",
        quota_5h_used_pct=12.5,
        quota_weekly_used_pct=40.0,
        post_jail=1,
    )
    src_db.record_credential_backup(acc_id, "password", "old_pw0")
    src_db.add_blacklist("dead@example.com", "account_deactivated")

    acc_path = account_dir(src_settings, "acc01")
    (acc_path / "codex_auth.json").write_text('{"tokens":{"access_token":"tok1"}}', encoding="utf-8")
    (acc_path / "codex_home" / "auth.json").write_text('{"tokens":{"access_token":"tok1"}}', encoding="utf-8")
    (acc_path / "codex_home" / "installation_id").write_text("inst-uuid-1234", encoding="utf-8")
    (acc_path / "web_session.json").write_text('{"cookies":[]}', encoding="utf-8")
    # Debug PNG and bulky codex-cli cache/plugins/sqlite files must NOT be exported
    (acc_path / "login_debug.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (acc_path / "codex_home" / "plugins" / "heavy").mkdir(parents=True, exist_ok=True)
    (acc_path / "codex_home" / "plugins" / "heavy" / "bundle.js").write_bytes(b"x" * 100000)
    (acc_path / "codex_home" / "models_cache.json").write_text('{"models":[]}', encoding="utf-8")
    (acc_path / "codex_home" / "logs_2.sqlite").write_bytes(b"SQLite format 3\x00" + b"0" * 4096)

    payload = export_backup(src_settings, src_db, include_env=True, include_sessions=True)
    assert payload["schema_version"] == BACKUP_SCHEMA_VERSION
    assert payload["counts"]["proxies"] == 2
    assert payload["counts"]["accounts"] == 1
    assert payload["counts"]["blacklist"] == 1
    assert "HERO_SMS_API_KEY" in payload["env"]
    assert "UNRELATED_VAR" not in payload["env"]
    acc_files = payload["accounts"][0]["files"]
    assert "codex_auth.json" in acc_files
    assert "codex_home/auth.json" in acc_files
    assert "codex_home/installation_id" in acc_files
    assert "web_session.json" in acc_files
    assert "login_debug.png" not in acc_files
    assert "codex_home/models_cache.json" not in acc_files
    assert "codex_home/logs_2.sqlite" not in acc_files
    assert not any(k.startswith("codex_home/plugins/") for k in acc_files)

    backup_file = write_backup_file(payload, tmp_path / "export.json")
    assert (os.stat(backup_file).st_mode & 0o777) == 0o600

    # Import onto a brand-new machine
    dst_root = tmp_path / "dst_mac"
    dst_settings = _make_settings(dst_root)
    dst_db = VaultDB(dst_settings.db_path)

    loaded = load_backup_file(backup_file)
    result = import_backup(
        dst_settings,
        dst_db,
        loaded,
        mode="merge",
        reset_aliasmode_profiles=True,
        include_env=True,
        include_sessions=True,
    )
    assert result["ok"] is True
    assert result["proxies_imported"] == 2
    assert result["accounts_created"] == 1
    assert result["files_restored"] == 4
    assert result["blacklist_imported"] == 1
    assert "HERO_SMS_API_KEY" in result["env_keys_updated"]
    # Secrets must NEVER appear in the import summary
    summary_text = json.dumps(result)
    assert "secret_hero_key_123" not in summary_text
    assert "JBSWY3DPEHPK3PXP" not in summary_text
    assert "tok1" not in summary_text

    # Verify restored DB state
    dst_acc = dst_db.get_account("acc01")
    assert dst_acc is not None
    assert int(dst_acc["post_jail"]) == 1
    assert dst_acc["email"] == "acc01@example.com"
    assert dst_acc["password"] == "pw1"
    assert dst_acc["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert dst_acc["aliasmode_profile_id"] is None  # Reset for new machine!
    assert dst_acc["status"] == "ready"
    assert dst_acc["plan_type"] == "plus"
    dst_proxy = dst_db.get_proxy(int(dst_acc["proxy_id"]))
    assert dst_proxy is not None and dst_proxy["raw_url"] == "http://u1:p1@10.0.0.1:8080"
    assert len(dst_db.list_credential_history(int(dst_acc["id"]))) == 1
    assert dst_db.get_blacklist_entry("dead@example.com") is not None

    # Verify restored files and permissions
    dst_acc_dir = dst_settings.accounts_dir / "acc01"
    assert (dst_acc_dir / "codex_home" / "installation_id").read_text(encoding="utf-8") == "inst-uuid-1234"
    assert (os.stat(dst_acc_dir / "codex_auth.json").st_mode & 0o777) == 0o600
    assert (os.stat(dst_root / ".env").st_mode & 0o777) == 0o600
    assert "HERO_SMS_API_KEY=secret_hero_key_123" in (dst_root / ".env").read_text(encoding="utf-8")

    # Verify app_settings
    dst_app_settings = SettingsStore(dst_settings.resolved_app_settings_path()).load()
    assert dst_app_settings.router_port == 18099
    assert dst_app_settings.headless_default is True
    assert dst_app_settings.active_alias == "acc01"


def test_backup_merge_vs_replace_and_path_traversal_blocked(tmp_path: Path):
    root = tmp_path / "mac"
    settings = _make_settings(root)
    ensure_data_dirs(settings)
    db = VaultDB(settings.db_path)
    db.init_schema()

    p_old = db.upsert_proxy("http://old@10.0.0.9:8080", "10.0.0.9", 8080, "old", None, verdict="good")
    db.create_account("existing", "existing@example.com", "pw", proxy_id=p_old)

    # Merge keeps existing account
    payload = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "proxies": [{"raw_url": "http://new@10.0.0.8:8080", "host": "10.0.0.8", "port": 8080, "verdict": "good"}],
        "accounts": [
            {
                "alias": "imported1",
                "email": "imp1@example.com",
                "password": "pw2",
                "proxy_raw_url": "http://new@10.0.0.8:8080",
                "aliasmode_profile_id": "keep_me",
                "files": {"codex_auth.json": {"encoding": "utf8", "content": "{}"}},
            }
        ],
        "blacklist": [],
    }
    res_merge = import_backup(settings, db, payload, mode="merge", reset_aliasmode_profiles=False)
    assert res_merge["accounts_created"] == 1
    assert db.get_account("existing") is not None
    assert db.get_account("imported1")["aliasmode_profile_id"] == "keep_me"
    # Auto-synced codex_home/auth.json from codex_auth.json
    assert (settings.accounts_dir / "imported1" / "codex_home" / "auth.json").is_file()

    # Replace wipes existing account
    res_replace = import_backup(settings, db, payload, mode="replace", reset_aliasmode_profiles=True)
    assert res_replace["accounts_created"] == 1
    assert db.get_account("existing") is None
    assert db.get_account("imported1")["aliasmode_profile_id"] is None

    # Path traversal must be rejected before mutating DB
    evil_payload = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "proxies": [],
        "accounts": [
            {
                "alias": "evil",
                "email": "evil@example.com",
                "password": "x",
                "files": {"../escape.json": {"encoding": "utf8", "content": "boom"}},
            }
        ],
        "blacklist": [],
    }
    with pytest.raises(BackupError):
        import_backup(settings, db, evil_payload, mode="merge")
    assert db.get_account("evil") is None
