import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

from codex_mgr.db import VaultDB


def test_unique_proxy_per_account_and_rebind(tmp_path: Path):
    db = VaultDB(tmp_path / "vault.db")
    db.init_schema()

    p1 = db.upsert_proxy(
        raw_url="http://u:p@1.2.3.4:8080",
        host="1.2.3.4",
        port=8080,
        username="u",
        password="p",
        verdict="good",
        openai_latency_ms=250,
    )
    p2 = db.upsert_proxy(
        raw_url="http://u:p@5.6.7.8:8080",
        host="5.6.7.8",
        port=8080,
        username="u",
        password="p",
        verdict="warn",
        openai_latency_ms=100,
    )

    # good beats faster warn
    best = db.pick_best_free_proxy()
    assert best is not None and best["id"] == p1

    db.create_account("acc01", "a@example.com", "pw1", proxy_id=p1, aliasmode_profile_id="prof1")

    # second account cannot grab the same proxy
    with pytest.raises(sqlite3.IntegrityError):
        db.create_account("acc02", "b@example.com", "pw2", proxy_id=p1)

    # now best free proxy falls back to warn p2
    best2 = db.pick_best_free_proxy()
    assert best2 is not None and best2["id"] == p2

    # unbind and rebind works cleanly
    db.set_account_proxy("acc01", None)
    db.create_account("acc02", "b@example.com", "pw2", proxy_id=p1)
    assert db.get_account("acc02")["proxy_id"] == p1


def test_cooldown_helper_and_events(tmp_path: Path):
    db = VaultDB(tmp_path / "vault.db")
    db.init_schema()
    p1 = db.upsert_proxy("http://1.1.1.1:80", "1.1.1.1", 80, None, None, verdict="good")
    acc_id = db.create_account("acc01", "a@example.com", "pw", proxy_id=p1)

    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    db.update_account("acc01", status="cooldown", cooldown_until=future)
    in_cd, until = db.is_in_cooldown(db.get_account("acc01"))
    assert in_cd is True
    assert until == future

    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    db.update_account("acc01", status="cooldown", cooldown_until=past)
    in_cd2, _ = db.is_in_cooldown(db.get_account("acc01"))
    assert in_cd2 is False

    ev_id = db.log_event(acc_id, "test_event", "ok", {"foo": "bar"})
    assert ev_id > 0

    with pytest.raises(ValueError):
        db.update_account("acc01", unknown_col="boom")


def test_credential_history_and_email_change_wait(tmp_path: Path):
    db = VaultDB(tmp_path / "vault.db")
    db.init_schema()
    p1 = db.upsert_proxy("http://1.1.1.1:80", "1.1.1.1", 80, None, None, verdict="good")
    acc_id = db.create_account("acc01", "old@example.com", "oldpw", proxy_id=p1, totp_secret="OLDSECRET")

    assert db.get_account_by_email("OLD@example.com")["alias"] == "acc01"

    db.record_credential_backup(acc_id, "totp_secret", "OLDSECRET")
    db.record_credential_backup(acc_id, "password", "oldpw")
    hist = db.list_credential_history(acc_id)
    assert len(hist) == 2
    assert {h["field"] for h in hist} == {"totp_secret", "password"}

    future_24h = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
    db.update_account("acc01", email_change_after=future_24h)
    waiting, after = db.is_email_change_waiting(db.get_account("acc01"))
    assert waiting is True and after == future_24h

    past_24h = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    db.update_account("acc01", email_change_after=past_24h)
    waiting2, _ = db.is_email_change_waiting(db.get_account("acc01"))
    assert waiting2 is False
