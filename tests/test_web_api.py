from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from codex_mgr.checker import CheckResult
from codex_mgr.config import Settings, account_dir, ensure_data_dirs
from codex_mgr.db import VaultDB
from codex_mgr.oauth import save_codex_auth_files
from codex_mgr.router import InMemoryProxyRouter
from codex_mgr.web.api import create_app


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    s = Settings(
        root_dir=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "vault.db",
        proxies_file=data_dir / "proxies.txt",
        accounts_dir=data_dir / "accounts",
        aliasmode_api_url="http://127.0.0.1:50400",
        herosms_api_key="SECRET_HEROSMS_KEY_SHOULD_NEVER_LEAK",
        herosms_countries=[4, 16, 10, 52],
        app_settings_path=data_dir / "app_settings.json",
    )
    ensure_data_dirs(s)
    return s


def _seed_db(settings: Settings) -> VaultDB:
    db = VaultDB(settings.db_path)
    db.init_schema()
    p1 = db.upsert_proxy(
        raw_url="http://proxyuser:SUPER_SECRET_PROXY_PASS@10.0.0.1:8000",
        host="10.0.0.1",
        port=8000,
        username="proxyuser",
        password="SUPER_SECRET_PROXY_PASS",
        exit_ip="198.51.100.1",
        country="US",
        timezone_name="America/New_York",
        is_hosting=False,
        openai_latency_ms=320,
        verdict="good",
        verdict_reason="ok",
    )
    p2 = db.upsert_proxy(
        raw_url="http://proxyuser2:ANOTHER_PROXY_PASS@10.0.0.2:8001",
        host="10.0.0.2",
        port=8001,
        username="proxyuser2",
        password="ANOTHER_PROXY_PASS",
        exit_ip="198.51.100.2",
        country="DE",
        timezone_name="Europe/Berlin",
        is_hosting=True,
        openai_latency_ms=540,
        verdict="warn",
        verdict_reason="datacenter_ip",
    )
    db.create_account(
        alias="acc01",
        email="alpha@example.com",
        password="MY_ULTRA_SECRET_PASSWORD_1",
        proxy_id=p1,
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DP",
        aliasmode_profile_id="prof_01",
    )
    db.update_account("acc01", status="codex_ready", plan_type="plus", quota_5h_used_pct=12.0, quota_weekly_used_pct=25.0)
    save_codex_auth_files(
        account_dir(settings, "acc01"),
        {
            "access_token": "SECRET_ACCESS_TOKEN_1",
            "refresh_token": "SECRET_REFRESH_TOKEN_1",
            "id_token": "SECRET_ID_TOKEN_1",
            "account_id": "acct-uuid-1",
        },
    )

    db.create_account(
        alias="acc02",
        email="beta@example.com",
        password="MY_ULTRA_SECRET_PASSWORD_2",
        proxy_id=p2,
        totp_secret="MFRGGZDFMZTWQ2LKMFRGGZDF",
        aliasmode_profile_id="prof_02",
    )
    db.update_account("acc02", status="jailed_403", plan_type="plus")
    save_codex_auth_files(
        account_dir(settings, "acc02"),
        {
            "access_token": "SECRET_ACCESS_TOKEN_2",
            "refresh_token": "SECRET_REFRESH_TOKEN_2",
            "id_token": "SECRET_ID_TOKEN_2",
            "account_id": "acct-uuid-2",
        },
    )
    return db


def _assert_no_secrets(payload_obj: object) -> None:
    dumped = json.dumps(payload_obj, ensure_ascii=False)
    for secret in (
        "SUPER_SECRET_PROXY_PASS",
        "ANOTHER_PROXY_PASS",
        "MY_ULTRA_SECRET_PASSWORD_1",
        "MY_ULTRA_SECRET_PASSWORD_2",
        "JBSWY3DPEHPK3PXPJBSWY3DP",
        "MFRGGZDFMZTWQ2LKMFRGGZDF",
        "SECRET_ACCESS_TOKEN_1",
        "SECRET_REFRESH_TOKEN_1",
        "SECRET_ID_TOKEN_1",
        "SECRET_HEROSMS_KEY_SHOULD_NEVER_LEAK",
    ):
        assert secret not in dumped, f"Secret leaked in API response: {secret}"


def test_web_api_overview_2fa_switch_blacklist_and_secret_hygiene(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _seed_db(settings)
    codex_dir = tmp_path / "codex_home_mock"
    router = InMemoryProxyRouter(host="127.0.0.1", port=0)

    app = create_app(
        settings=settings,
        router=router,
        codex_dir=codex_dir,
        enable_router=True,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 12.34,
    )

    with TestClient(app) as client:
        # 1. Overview & secret hygiene
        r = client.get("/api/overview")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert len(data["accounts"]) == 2
        assert data["accounts"][0]["proxy_info"]["country_flag"] == "🇺🇸"
        assert data["herosms"]["balance"] == 12.34
        assert data["router"]["running"] is True
        _assert_no_secrets(data)

        # 2. 2FA code + QR data URI (without raw secret)
        r2 = client.get("/api/accounts/acc01/2fa")
        assert r2.status_code == 200
        totp_data = r2.json()
        assert len(totp_data["code"]) == 6
        assert totp_data["qr_data_uri"].startswith("data:image/png;base64,")
        _assert_no_secrets(totp_data)

        # 3. Switch to acc01 (ok) and acc02 (needs_confirm, then force=True)
        sw1 = client.post("/api/accounts/acc01/switch", json={"force": False}).json()
        assert sw1["ok"] is True
        assert sw1["router_updated"] is True
        assert (codex_dir / "auth.json").exists()
        assert (codex_dir / "installation_id").exists()

        sw2_soft = client.post("/api/accounts/acc02/switch", json={"force": False}).json()
        assert sw2_soft["ok"] is False
        assert sw2_soft["status"] == "needs_confirm"
        assert sw2_soft["warning_reason"] == "jailed_403"

        sw2_force = client.post("/api/accounts/acc02/switch", json={"force": True}).json()
        assert sw2_force["ok"] is True
        assert sw2_force["previous_alias"] == "acc01"

        # 4. Cooldown set & clear
        cd = client.post("/api/accounts/acc01/action/cooldown", json={"hours": 12}).json()
        assert cd["ok"] is True and cd["cooldown_until"] is not None
        cd_clear = client.post("/api/accounts/acc01/action/clear-cooldown", json={}).json()
        assert cd_clear["ok"] is True and cd_clear["cooldown_until"] is None

        # 5. Proxies list & import
        p_imp = client.post(
            "/api/proxies/import",
            json={"proxies_text": "10.0.0.3:8002:u3:PASS_3_SECRET\n10.0.0.4:8003:u4:PASS_4_SECRET\n"},
        ).json()
        assert p_imp["ok"] is True and p_imp["imported"] == 2
        p_list = client.get("/api/proxies").json()
        assert len(p_list["proxies"]) == 4
        _assert_no_secrets(p_list)
        assert "PASS_3_SECRET" not in json.dumps(p_list)

        # 6. Blacklist CRUD
        bl_add = client.post("/api/blacklist", json={"email": "banned@example.com", "reason": "account_deactivated"}).json()
        assert bl_add["ok"] is True
        bl_list = client.get("/api/blacklist").json()
        assert any(row["email"] == "banned@example.com" for row in bl_list["blacklist"])

        # 7. Batch preview + batch add with otpauth:// auto-matching
        batch_accounts = (
            "gamma@example.com\tGAMMA_PASS_SECRET\n"
            "banned@example.com\tBANNED_PASS\n"
            "alpha@example.com\tDUP_PASS\n"
        )
        batch_totp = "otpauth://totp/OpenAI:gamma@example.com?secret=NB2W45DFOIZA45DF&issuer=OpenAI\n"
        prev = client.post(
            "/api/accounts/batch/preview",
            json={"accounts_text": batch_accounts, "totp_text": batch_totp},
        ).json()
        assert prev["ok"] is True
        assert prev["ready_count"] == 1
        assert prev["matched_totp_count"] == 1
        assert "GAMMA_PASS_SECRET" not in json.dumps(prev)
        assert "NB2W45DFOIZA45DF" not in json.dumps(prev)

        # Mark imported proxy good so auto_proxy can pick it
        db = VaultDB(settings.db_path)
        for prow in db.list_proxies(free_only=True):
            db.set_proxy_verdict(prow["id"], "good", "ok")

        b_add = client.post(
            "/api/accounts/batch",
            json={
                "accounts_text": batch_accounts,
                "totp_text": batch_totp,
                "auto_proxy": True,
                "no_create_profile": True,
            },
        ).json()
        assert b_add["ok"] is True
        assert len(b_add["added"]) == 1
        assert b_add["added"][0]["account"]["alias"] == "acc03"
        assert b_add["added"][0]["account"]["has_totp"] is True
        assert len(b_add["skipped"]) == 2
        assert "GAMMA_PASS_SECRET" not in json.dumps(b_add)
        assert "NB2W45DFOIZA45DF" not in json.dumps(b_add)

        # 8. Events, Jobs, Settings
        ev_resp = client.get("/api/events").json()
        assert ev_resp["ok"] is True and len(ev_resp["events"]) >= 2
        _assert_no_secrets(ev_resp)

        st_patch = client.patch(
            "/api/settings",
            json={"headless_default": True, "isolate_installation_id": False},
        ).json()
        assert st_patch["ok"] is True
        assert st_patch["settings"]["headless_default"] is True
        assert st_patch["settings"]["isolate_installation_id"] is False

        # 9. Delete acc03 + blacklist
        del_r = client.delete("/api/accounts/acc03?blacklist=true&reason=test_cleanup").json()
        assert del_r["ok"] is True and del_r["blacklisted"] is True

        # 10. Remove from blacklist
        rm_bl = client.delete("/api/blacklist/banned@example.com").json()
        assert rm_bl["ok"] is True and rm_bl["removed"] is True


def test_web_api_async_job_and_check_mock(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    _seed_db(settings)

    class _FakeCheckRes:
        status = "healthy"
        plan_type = "plus"
        quota_5h_used_pct = 5.0
        quota_weekly_used_pct = 18.0
        jail_probe_status = "ok"
        probe_latency_ms = 1420
        probe_latencies_ms = [1420]
        probe_attempts = 1
        retry_after_sec = None
        raw_error = None
        tokens_refreshed_by_cli = False
        refreshed_token_expires_at = None

        def to_dict(self):
            return {
                "status": self.status,
                "plan_type": self.plan_type,
                "quota_5h_used_pct": self.quota_5h_used_pct,
                "quota_weekly_used_pct": self.quota_weekly_used_pct,
                "jail_probe_status": self.jail_probe_status,
                "probe_latency_ms": self.probe_latency_ms,
                "probe_latencies_ms": self.probe_latencies_ms,
            }

    import codex_mgr.web.api as web_api_mod

    monkeypatch.setattr(web_api_mod, "check_account_http", lambda *a, **kw: _FakeCheckRes())

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_mock",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 5.0,
        aliasmode_health_fn=lambda: True,
    )
    with TestClient(app) as client:
        resp = client.post("/api/accounts/acc01/action/check", json={}).json()
        assert resp["ok"] is True
        job_id = resp["job"]["id"]
        deadline = time.monotonic() + 5.0
        final_job = None
        while time.monotonic() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()["job"]
            if j["status"] in ("ok", "error"):
                final_job = j
                break
            time.sleep(0.05)
        assert final_job is not None
        assert final_job["status"] == "ok"
        assert final_job["progress"] == 100
        _assert_no_secrets(final_job)


def test_web_api_exclusive_per_alias_job_conflict_409(tmp_path: Path, monkeypatch) -> None:
    import threading
    import codex_mgr.web.api as web_api_mod

    settings = _make_settings(tmp_path)
    _seed_db(settings)

    started = threading.Event()
    release = threading.Event()

    def _blocking_browser_action(rt, alias, action, req, ctx):
        started.set()
        release.wait(timeout=5.0)
        return {"ok": True, "status": "ok", "message": "done"}

    monkeypatch.setattr(web_api_mod, "_execute_browser_action_job", _blocking_browser_action)

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_mock",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 5.0,
        aliasmode_health_fn=lambda: True,
    )
    with TestClient(app) as client:
        r1 = client.post("/api/accounts/acc01/action/login", json={})
        assert r1.status_code == 200
        assert started.wait(timeout=3.0)

        # Second concurrent browser action on the SAME alias must return 409 Conflict
        r2 = client.post("/api/accounts/acc01/action/codex-auth", json={})
        assert r2.status_code == 409
        assert "acc01" in r2.json()["detail"]

        # Different alias is allowed concurrently
        r3 = client.post("/api/accounts/acc02/action/open", json={})
        assert r3.status_code == 200

        release.set()


def test_web_api_probe_jail_throttled_reserve_marks_account_capacity_jail(tmp_path: Path, monkeypatch) -> None:
    import codex_mgr.web.api as web_api_mod

    settings = _make_settings(tmp_path)
    db = _seed_db(settings)
    # Add a free reserve good proxy
    db.upsert_proxy(
        raw_url="http://res:PASS_RES@10.0.0.9:8009",
        host="10.0.0.9",
        port=8009,
        username="res",
        password="PASS_RES",
        country="NL",
        openai_latency_ms=250,
        verdict="good",
        verdict_reason="ok",
    )

    class _PrimaryOverloaded:
        status = "jailed_403"
        plan_type = "plus"
        quota_5h_used_pct = 10.0
        quota_weekly_used_pct = 20.0
        jail_probe_status = "server_is_overloaded"
        probe_latency_ms = 7100
        probe_latencies_ms = [7100]
        probe_attempts = 1
        retry_after_sec = 360
        raw_error = "server_is_overloaded: Selected model is at capacity"
        tokens_refreshed_by_cli = False
        refreshed_token_expires_at = None

        def to_dict(self):
            return {
                "status": self.status,
                "jail_probe_status": self.jail_probe_status,
                "probe_latency_ms": self.probe_latency_ms,
                "raw_error": self.raw_error,
            }

    class _ReserveThrottled:
        status = "healthy"
        plan_type = "plus"
        quota_5h_used_pct = 10.0
        quota_weekly_used_pct = 20.0
        jail_probe_status = "throttled_suspect"
        probe_latency_ms = 6200
        probe_latencies_ms = [6200, 6100, 6300]
        probe_attempts = 3
        retry_after_sec = None
        raw_error = None
        tokens_refreshed_by_cli = False
        refreshed_token_expires_at = None

        def to_dict(self):
            return {
                "status": self.status,
                "jail_probe_status": self.jail_probe_status,
                "probe_latency_ms": self.probe_latency_ms,
            }

    call_n = {"n": 0}

    def _fake_check(*args, **kwargs):
        call_n["n"] += 1
        return _PrimaryOverloaded() if call_n["n"] == 1 else _ReserveThrottled()

    monkeypatch.setattr(web_api_mod, "check_account_http", _fake_check)

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_mock",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 5.0,
        aliasmode_health_fn=lambda: True,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/accounts/acc01/action/probe-jail",
            json={"verify_reserve": 1, "auto_swap_proxy": True},
        ).json()
        job_id = resp["job"]["id"]
        deadline = time.monotonic() + 5.0
        final_job = None
        while time.monotonic() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()["job"]
            if j["status"] in ("ok", "error"):
                final_job = j
                break
            time.sleep(0.05)

        assert final_job is not None
        assert final_job["result"]["diagnosis"] == "account_capacity_jail"
        assert final_job["result"]["effective_status"] == "jailed_403"
        acc = VaultDB(settings.db_path).get_account("acc01")
        assert acc is not None and acc["status"] == "jailed_403"
        assert acc["cooldown_until"] is not None


def test_web_api_proxy_pac_and_probe_jail_proxy_issue_status_ok(tmp_path: Path, monkeypatch) -> None:
    import codex_mgr.web.api as web_api_mod
    from codex_mgr.browser.aliasmode import AliasModeError

    settings = _make_settings(tmp_path)
    db = _seed_db(settings)
    db.upsert_proxy(
        raw_url="http://res2:PASS_RES2@10.0.0.10:8010",
        host="10.0.0.10",
        port=8010,
        username="res2",
        password="PASS_RES2",
        country="NL",
        openai_latency_ms=210,
        verdict="good",
        verdict_reason="ok",
    )

    class _PrimaryError:
        status = "error"
        plan_type = None
        quota_5h_used_pct = None
        quota_weekly_used_pct = None
        jail_probe_status = "http_403"
        probe_latency_ms = 900
        probe_latencies_ms = [900]
        probe_attempts = 1
        retry_after_sec = None
        raw_error = "cf_challenge"
        tokens_refreshed_by_cli = False
        refreshed_token_expires_at = None

        def to_dict(self):
            return {"status": self.status, "jail_probe_status": self.jail_probe_status, "raw_error": self.raw_error}

    class _ReserveClean:
        status = "healthy"
        plan_type = "plus"
        quota_5h_used_pct = 7.0
        quota_weekly_used_pct = 15.0
        jail_probe_status = "ok"
        probe_latency_ms = 1250
        probe_latencies_ms = [1250, 1300, 1280]
        probe_attempts = 3
        retry_after_sec = None
        raw_error = None
        tokens_refreshed_by_cli = False
        refreshed_token_expires_at = None

        def to_dict(self):
            return {"status": self.status, "jail_probe_status": self.jail_probe_status}

    calls = {"n": 0}

    def _fake_check(*args, **kwargs):
        calls["n"] += 1
        return _PrimaryError() if calls["n"] == 1 else _ReserveClean()

    class _FailingAliasMode:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def update_profile_proxy(self, *a, **kw):
            raise AliasModeError("AliasMode offline")

    monkeypatch.setattr(web_api_mod, "check_account_http", _fake_check)
    monkeypatch.setattr(web_api_mod, "AliasModeDriver", _FailingAliasMode)

    router = InMemoryProxyRouter(host="127.0.0.1", port=0)
    app = create_app(
        settings=settings,
        router=router,
        codex_dir=tmp_path / "codex_mock",
        enable_router=True,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 5.0,
    )
    with TestClient(app) as client:
        # 1. Verify /proxy.pac headers and host coverage
        pac = client.get("/proxy.pac")
        assert pac.status_code == 200
        assert "application/x-ns-proxy-autoconfig" in pac.headers.get("content-type", "")
        assert pac.headers.get("cache-control") == "no-store"
        for host in ("chatgpt.com", ".chatgpt.com", "auth.openai.com", "api.openai.com"):
            assert host in pac.text
        assert f"PROXY 127.0.0.1:{router.bound_port}" in pac.text

        # 2. Verify probe-jail auto-swap on primary error sets job status="ok" (not overwritten by res.status="error")
        resp = client.post(
            "/api/accounts/acc01/action/probe-jail",
            json={"verify_reserve": 1, "auto_swap_proxy": True},
        ).json()
        job_id = resp["job"]["id"]
        deadline = time.monotonic() + 5.0
        final_job = None
        while time.monotonic() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()["job"]
            if j["status"] in ("ok", "error"):
                final_job = j
                break
            time.sleep(0.05)

        assert final_job is not None
        assert final_job["status"] == "ok"
        assert final_job["result"]["ok"] is True
        assert final_job["result"]["diagnosis"] == "proxy_issue"
        assert final_job["result"]["aliasmode_updated"] is False
        assert "AliasMode" in (final_job["result"]["warning"] or "")
        # Reserve quota metrics propagated to DB
        acc = VaultDB(settings.db_path).get_account("acc01")
        assert acc is not None and acc["quota_5h_used_pct"] == 7.0 and acc["quota_weekly_used_pct"] == 15.0


def test_cli_acc_switch_routes_through_live_api(monkeypatch) -> None:
    import httpx
    from typer.testing import CliRunner
    from codex_mgr.cli import app as cli_app

    captured: dict[str, object] = {}
    post_status = {"code": 200}

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.headers = {"content-type": "application/json"}

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            captured["trust_env"] = kwargs.get("trust_env")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            captured["health_url"] = url
            return _FakeResp(200, {"ok": True, "service": "codex-manager", "version": "2.0.0"})

        def post(self, url, json=None):
            captured["url"] = url
            captured["json"] = json
            if post_status["code"] == 200:
                return _FakeResp(
                    200,
                    {
                        "ok": True,
                        "status": "ok",
                        "alias": "acc02",
                        "router_updated": True,
                        "message": "Switched via live API",
                    },
                )
            return _FakeResp(500, {"detail": "Internal failure"})

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    runner = CliRunner()
    res = runner.invoke(cli_app, ["acc", "switch", "acc02", "--force", "--api-url", "http://127.0.0.1:8787", "--json"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["ok"] is True
    assert out["router_updated"] is True
    assert captured["trust_env"] is False
    assert captured["health_url"] == "http://127.0.0.1:8787/api/health"
    assert captured["url"] == "http://127.0.0.1:8787/api/accounts/acc02/switch"
    assert captured["json"] == {"force": True, "restart_codex": False}

    # On 500 from a live API, CLI must NOT silently fall back to router=None local switch
    post_status["code"] = 500
    res_err = runner.invoke(cli_app, ["acc", "switch", "acc02", "--api-url", "http://127.0.0.1:8787", "--json"])
    assert res_err.exit_code == 1
    out_err = json.loads(res_err.output)
    assert out_err["ok"] is False
    assert "Internal failure" in out_err["message"]


def test_web_api_backup_export_import_and_aliasmode_unavailable(tmp_path: Path):
    src_settings = _make_settings(tmp_path / "src")
    _seed_db(src_settings)
    src_app = create_app(
        settings=src_settings,
        codex_dir=tmp_path / "src_codex",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 7.5,
        aliasmode_health_fn=lambda: False,
    )

    with TestClient(src_app) as client:
        # Overview exposes aliasmode availability without crashing
        ov = client.get("/api/overview").json()
        assert ov["aliasmode"]["available"] is False

        # Browser action fails fast with friendly 503 Russian message when AliasMode is absent
        r_open = client.post("/api/accounts/acc01/action/open", json={})
        assert r_open.status_code == 503
        assert "AliasMode не установлен или не запущен" in r_open.json()["detail"]

        # Export JSON download works and sets Content-Disposition attachment
        r_exp = client.get("/api/backup/export?include_env=false&download=true")
        assert r_exp.status_code == 200
        assert "attachment;" in r_exp.headers.get("content-disposition", "")
        exported = r_exp.json()
        assert exported["schema_version"] == 1
        assert exported["counts"]["accounts"] >= 2

    # Import onto fresh target instance
    dst_root = tmp_path / "dst"
    dst_data = dst_root / "data"
    dst_settings = Settings(
        root_dir=dst_root,
        data_dir=dst_data,
        db_path=dst_data / "vault.db",
        proxies_file=dst_data / "proxies.txt",
        accounts_dir=dst_data / "accounts",
        aliasmode_api_url="http://127.0.0.1:50400",
        herosms_api_key="",
        herosms_countries=[4, 16, 10, 52],
        app_settings_path=dst_data / "app_settings.json",
    )
    dst_app = create_app(
        settings=dst_settings,
        codex_dir=tmp_path / "dst_codex",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 0.0,
        aliasmode_health_fn=lambda: False,
    )
    with TestClient(dst_app) as dst_client:
        r_imp = dst_client.post(
            "/api/backup/import",
            json={
                "payload": exported,
                "mode": "merge",
                "reset_aliasmode_profiles": True,
                "include_env": False,
                "include_sessions": True,
            },
        )
        assert r_imp.status_code == 200, r_imp.text
        body = r_imp.json()
        assert body["ok"] is True
        assert body["accounts_created"] >= 2
        assert "SUPER_SECRET_PROXY_PASS" not in r_imp.text

        ov_dst = dst_client.get("/api/overview").json()
        aliases = {a["alias"]: a for a in ov_dst["accounts"]}
        assert "acc01" in aliases
        assert aliases["acc01"]["aliasmode_profile_id"] is None
        assert aliases["acc01"]["has_codex_auth"] is True


def test_web_api_updates_check_endpoint(tmp_path: Path):
    settings = _make_settings(tmp_path / "upd")
    _seed_db(settings)
    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 0.0,
        aliasmode_health_fn=lambda: False,
        update_check_fn=lambda: {
            "ok": True,
            "repo": "DmitryShon/codex-manager",
            "current_version": "2.2.0",
            "latest_version": "2.3.0",
            "tag_name": "v2.3.0",
            "update_available": True,
            "release_url": "https://github.com/DmitryShon/codex-manager/releases/tag/v2.3.0",
            "published_at": "2026-12-20T00:00:00Z",
            "release_notes": "New features",
            "dmg_url": "https://github.com/DmitryShon/codex-manager/releases/download/v2.3.0/CodexManager.dmg",
            "dmg_name": "CodexManager.dmg",
            "dmg_size": 1200000,
            "app_installed": True,
            "is_dev_checkout": False,
            "can_self_update": True,
            "checked_at": "2026-12-20T00:00:00Z",
            "error": None,
        },
    )
    with TestClient(app) as client:
        r = client.get("/api/updates/check?force=true")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["update_available"] is True
        assert data["latest_version"] == "2.3.0"


def test_web_api_launch_codex_switches_and_passes_proxy_and_tz(tmp_path: Path):
    settings = _make_settings(tmp_path / "launch")
    _seed_db(settings)
    captured: dict[str, object] = {}

    def _fake_launch(**kwargs):
        captured.update(kwargs)
        return {
            "ok": True,
            "status": "ok",
            "app_name": "Codex",
            "proxy_url": f"http://127.0.0.1:{kwargs['router_port']}",
            "timezone": kwargs.get("proxy_timezone"),
            "message": "Codex.app launched",
        }

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_dir",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 0.0,
        aliasmode_health_fn=lambda: False,
        launch_codex_fn=_fake_launch,
    )
    with TestClient(app) as client:
        r = client.post("/api/accounts/acc01/launch-codex", json={"force": False, "restart": True})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["alias"] == "acc01"
        assert data["app_name"] == "Codex"
        assert captured["router_port"] == 18088
        assert captured["restart"] is True


def test_web_api_bulk_check_quotas_and_warmup_use_account_proxies_and_skip_jailed(tmp_path: Path):
    settings = _make_settings(tmp_path / "bulk_ops")
    _seed_db(settings)

    seen_check_proxies: list[str] = []
    seen_warmup_proxies: list[str] = []

    def _fake_check(tokens, proxy_url, **kwargs):
        seen_check_proxies.append(proxy_url)
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=4.0,
            quota_weekly_used_pct=19.0,
            quota_5h_reset_at="2026-12-16T18:00:00+00:00",
            quota_weekly_reset_at="2026-12-22T10:00:00+00:00",
        )

    def _fake_warmup(tokens, proxy_url, **kwargs):
        seen_warmup_proxies.append(proxy_url)
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=1.0,
            quota_weekly_used_pct=19.0,
            quota_5h_reset_at="2026-12-16T19:30:00+00:00",
            quota_weekly_reset_at="2026-12-22T10:00:00+00:00",
            jail_probe_status="warmed",
            probe_attempts=1,
            probe_latency_ms=850,
        )

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_dir",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 0.0,
        aliasmode_health_fn=lambda: False,
        check_account_fn=_fake_check,
        warmup_account_fn=_fake_warmup,
    )

    def _wait_job(client: TestClient, job_id: str) -> dict:
        for _ in range(50):
            jr = client.get(f"/api/jobs/{job_id}")
            assert jr.status_code == 200
            job = jr.json()["job"]
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.05)
        raise AssertionError(f"Job {job_id} did not finish in time")

    with TestClient(app) as client:
        # Seed a real prior jail-probe event so we can verify read-only quota check does NOT overwrite it with "skipped"
        acc01_row = app.state.runtime.db.get_account("acc01")
        assert acc01_row is not None
        app.state.runtime.db.log_event(
            acc01_row["id"],
            "check",
            "healthy",
            {"probe_latency_ms": 1400, "probe_latencies_ms": [1400], "jail_probe_status": "ok"},
        )

        # 1. Bulk check quotas (acc01 is codex_ready, acc02 is jailed_403 -> acc02 must be skipped)
        r_check = client.post("/api/accounts/check-all-quotas", json={"include_cooldown": False})
        assert r_check.status_code == 200, r_check.text
        job = _wait_job(client, r_check.json()["job"]["id"])
        assert job["status"] == "ok"
        assert job["result"]["checked"] == 1
        assert job["result"]["skipped"]["cooldown"] == 1
        assert len(seen_check_proxies) == 1
        assert "10.0.0.1:8000" in seen_check_proxies[0]

        ov = client.get("/api/overview").json()
        _assert_no_secrets(ov)
        acc01 = next(a for a in ov["accounts"] if a["alias"] == "acc01")
        assert acc01["quota_5h_used_pct"] == 4.0
        assert acc01["quota_5h_reset_at"] == "2026-12-16T18:00:00+00:00"
        assert acc01["quota_weekly_reset_at"] == "2026-12-22T10:00:00+00:00"
        assert acc01["quota_checked_at"] is not None
        # Real prior probe metrics must survive read-only quota check (no "— · skipped")
        assert acc01["last_probe_latency_ms"] == 1400
        assert acc01["last_jail_status"] == "ok"

        # 2. Bulk warmup (starts 5h window via acc01's proxy, skips jailed acc02)
        r_warm = client.post("/api/accounts/warmup-all", json={"only_idle": True})
        assert r_warm.status_code == 200, r_warm.text
        wjob = _wait_job(client, r_warm.json()["job"]["id"])
        assert wjob["status"] == "ok"
        assert wjob["result"]["warmed"] == 1
        assert wjob["result"]["skipped"]["cooldown"] == 1
        assert len(seen_warmup_proxies) == 1
        assert "10.0.0.1:8000" in seen_warmup_proxies[0]

        ov2 = client.get("/api/overview").json()
        acc01_after = next(a for a in ov2["accounts"] if a["alias"] == "acc01")
        assert acc01_after["quota_5h_used_pct"] == 1.0
        assert acc01_after["quota_5h_reset_at"] == "2026-12-16T19:30:00+00:00"


def test_web_api_throttled_primary_triggers_jail_and_bulk_probe_jail_all(tmp_path: Path):
    settings = _make_settings(tmp_path / "bulk_jail")
    db = _seed_db(settings)
    # Add a free reserve proxy so reserve check verifies account_capacity_jail
    db.upsert_proxy(
        raw_url="http://reserve:PASS@10.0.0.9:8009",
        host="10.0.0.9",
        port=8009,
        username="reserve",
        password="PASS",
        exit_ip="198.51.100.9",
        country="NL",
        timezone_name="Europe/Amsterdam",
        is_hosting=False,
        openai_latency_ms=250,
        verdict="good",
        verdict_reason="ok",
    )

    probed_proxies: list[str] = []

    def _fake_throttled_check(tokens, proxy_url, **kwargs):
        probed_proxies.append(proxy_url)
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=12.0,
            quota_weekly_used_pct=25.0,
            jail_probe_status="throttled_suspect",
            probe_attempts=3,
            probe_latency_ms=8900,
            probe_latencies_ms=[9100, 8800, 8900],
        )

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_dir",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 0.0,
        aliasmode_health_fn=lambda: False,
        check_account_fn=_fake_throttled_check,
    )

    def _wait_job(client: TestClient, job_id: str) -> dict:
        for _ in range(50):
            jr = client.get(f"/api/jobs/{job_id}")
            assert jr.status_code == 200
            job = jr.json()["job"]
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.05)
        raise AssertionError(f"Job {job_id} did not finish in time")

    with TestClient(app) as client:
        r = client.post("/api/accounts/probe-jail-all", json={"include_cooldown": False})
        assert r.status_code == 200, r.text
        job = _wait_job(client, r.json()["job"]["id"])
        assert job["status"] == "ok"
        assert job["result"]["jailed"] == 1
        assert job["result"]["skipped"]["cooldown"] == 1
        # Primary + reserve proxy were both checked
        assert len(probed_proxies) == 2

        acc01 = VaultDB(settings.db_path).get_account("acc01")
        assert acc01 is not None
        assert acc01["status"] == "jailed_403"
        assert acc01["cooldown_until"] is not None


def test_escalated_cooldown_hours_doubles_and_resets_after_clean_healthy(tmp_path: Path):
    from codex_mgr.web.api import _compute_escalated_cooldown_hours

    settings = _make_settings(tmp_path / "esc_cd")
    db = _seed_db(settings)
    acc = db.get_account("acc01")
    assert acc is not None
    acc_id = acc["id"]

    # Default steps: 12h -> 24h -> 48h -> 96h
    assert _compute_escalated_cooldown_hours(db, acc_id) == 12

    # After 12h cooldown -> 24h
    db.log_event(acc_id, "logout_all", "ok", {"cooldown_hours": 12})
    assert _compute_escalated_cooldown_hours(db, acc_id) == 24

    # Global overload / mild throttle pauses must NOT escalate the jail streak
    db.log_event(acc_id, "check", "cooldown", {"diagnosis": "openai_global_overload", "cooldown_minutes": 30})
    db.log_event(acc_id, "check", "cooldown", {"diagnosis": "throttled_mild", "cooldown_hours": 6})
    assert _compute_escalated_cooldown_hours(db, acc_id) == 24

    # After 24h jail -> 48h
    db.log_event(acc_id, "check", "jailed_403", {"cooldown_hours": 24})
    assert _compute_escalated_cooldown_hours(db, acc_id) == 48

    # After 48h jail -> 96h (cap)
    db.log_event(acc_id, "check", "jailed_403", {"cooldown_hours": 48})
    assert _compute_escalated_cooldown_hours(db, acc_id) == 96

    # Custom steps override works cleanly
    assert _compute_escalated_cooldown_hours(db, acc_id, steps=[6, 12, 24, 72]) == 72

    # Any clean healthy jail probe (regardless of peak_window) resets escalation back to step 0
    db.log_event(acc_id, "check", "healthy", {"jail_probe_status": "ok", "peak_window": False})
    assert _compute_escalated_cooldown_hours(db, acc_id) == 12


def test_web_api_off_peak_clean_probe_promotes_immediately_and_preserves_post_jail(tmp_path: Path):
    from codex_mgr.checker import CheckResult

    settings = _make_settings(tmp_path / "probation_flow")
    db = _seed_db(settings)
    # Mark acc02 as recovering from jail (expired cooldown, post_jail=1, auto_switch_enabled=0)
    db.update_account("acc02", status="jailed_403", cooldown_until=None, post_jail=1, auto_switch_enabled=0)

    def _fake_check(tokens, proxy_url, **kwargs):
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=0.0,
            quota_weekly_used_pct=0.0,
            jail_probe_status="ok",
            probe_via=kwargs.get("probe_via", "deep"),
            probe_attempts=5,
            probe_latency_ms=1900,
            probe_latencies_ms=[2100, 1850, 1900],
            probe_queue_waits_ms=[1100, 1050, 1080],
            probe_model="gpt-6.3-astra",
            probe_mode="deep",
            cli_probe_status="ok",
            peak_window=False,
        )

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_mock",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 5.0,
        aliasmode_health_fn=lambda: True,
        check_account_fn=_fake_check,
    )
    with TestClient(app) as client:
        # 1. Even during off-peak hours, a clean probe immediately promotes to codex_ready (NO probation lock!)
        r1 = client.post("/api/accounts/acc02/action/probe-jail", json={"via": "deep"}).json()
        job_id = r1["job"]["id"]
        deadline = time.monotonic() + 5.0
        final1 = None
        while time.monotonic() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()["job"]
            if j["status"] in ("ok", "error"):
                final1 = j
                break
            time.sleep(0.05)
        assert final1 is not None and final1["status"] == "ok"
        assert final1["result"]["effective_status"] == "healthy"
        acc02 = db.get_account("acc02")
        assert acc02 is not None
        assert acc02["status"] == "codex_ready"
        # post_jail flag and disabled auto_switch MUST remain intact after recovery
        assert int(acc02["post_jail"]) == 1
        assert int(acc02["auto_switch_enabled"]) == 0

        # 2. Bulk auto-switch enable skips post_jail AND jailed_403 / deactivated accounts by default
        db.update_account("acc01", auto_switch_enabled=0)
        pool_res = client.post("/api/accounts/auto-switch-pool", json={"enabled": True}).json()
        assert pool_res["ok"] is True
        assert int(db.get_account("acc01")["auto_switch_enabled"]) == 1
        assert int(db.get_account("acc02")["auto_switch_enabled"]) == 0

        # Even if a legacy jailed_403 account has post_jail=0, bulk enable MUST skip it
        db.update_account("acc02", status="jailed_403", post_jail=0, auto_switch_enabled=0)
        pool_res2 = client.post("/api/accounts/auto-switch-pool", json={"enabled": True}).json()
        assert pool_res2["ok"] is True
        assert int(db.get_account("acc02")["auto_switch_enabled"]) == 0

        # Legacy jailed_403 backfill on init_schema marks post_jail=1 and disables auto_switch_enabled
        db.update_account("acc02", status="jailed_403", post_jail=0, auto_switch_enabled=1)
        db.init_schema()
        migrated = db.get_account("acc02")
        assert migrated is not None
        assert int(migrated["post_jail"]) == 1
        assert int(migrated["auto_switch_enabled"]) == 0

        # 3. User can manually clear post_jail via PATCH /api/accounts/{alias}
        patch_res = client.patch("/api/accounts/acc02", json={"post_jail": False}).json()
        assert patch_res["ok"] is True
        assert patch_res["account"]["post_jail"] is False
        assert int(db.get_account("acc02")["post_jail"]) == 0


def test_web_api_baseline_check_global_overload_vs_mild_throttle_and_smart_recover(tmp_path: Path, monkeypatch):
    import codex_mgr.web.api as web_api_mod
    from codex_mgr.checker import CheckResult

    settings = _make_settings(tmp_path / "baseline_flow")
    db = _seed_db(settings)
    # Seed 2 additional healthy reference accounts (ref1, ref2) with their own proxies & fresh tokens
    for idx, alias in enumerate(("ref1", "ref2"), start=3):
        pid = db.upsert_proxy(
            raw_url=f"http://u{idx}:PASS{idx}@10.0.0.{idx}:800{idx}",
            host=f"10.0.0.{idx}",
            port=8000 + idx,
            username=f"u{idx}",
            password=f"PASS{idx}",
            country="DE",
            verdict="good",
            openai_latency_ms=120,
        )
        db.create_account(alias=alias, email=f"{alias}@example.com", password="pw", proxy_id=pid)
        db.update_account(alias, status="codex_ready", quota_5h_used_pct=10.0, quota_weekly_used_pct=10.0)
        d = settings.accounts_dir / alias
        d.mkdir(parents=True, exist_ok=True)
        (d / "codex_auth.json").write_text(
            json.dumps({"tokens": {"access_token": "tok_" + alias, "refresh_token": "rt_" + alias}}),
            encoding="utf-8",
        )

    scenario = {"mode": "global_overload"}
    seen_proxies: list[str] = []

    def _fake_check(tokens, proxy_url, **kwargs):
        seen_proxies.append(proxy_url)
        is_target = proxy_url.endswith(":8000") or proxy_url.endswith(":8001")
        if scenario["mode"] == "global_overload":
            return CheckResult(
                status="jailed_403",
                jail_probe_status="jailed",
                probe_latency_ms=6400,
                probe_queue_waits_ms=[5200],
                raw_error="server_is_overloaded",
            )
        if scenario["mode"] == "mild_throttle":
            if is_target:
                return CheckResult(
                    status="healthy",
                    jail_probe_status="throttled_suspect",
                    probe_latency_ms=5300,
                    probe_queue_waits_ms=[4200, 4300],
                    raw_error=None,
                )
            return CheckResult(
                status="healthy",
                jail_probe_status="ok",
                probe_latency_ms=1300,
                probe_queue_waits_ms=[900],
                raw_error=None,
            )
        # smart_recover_ok
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=5.0,
            quota_weekly_used_pct=10.0,
            jail_probe_status="ok",
            probe_latency_ms=1400,
            probe_queue_waits_ms=[950],
            raw_error=None,
        )

    browser_opened = {"count": 0}

    class _ForbidAliasMode:
        def __init__(self, *a, **kw):
            browser_opened["count"] += 1
            raise AssertionError("AliasMode must NOT be opened when access_token is fresh!")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(web_api_mod, "AliasModeDriver", _ForbidAliasMode)

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_mock",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 5.0,
        aliasmode_health_fn=lambda: True,
        check_account_fn=_fake_check,
    )

    def _wait_job(client: TestClient, job_id: str) -> dict:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()["job"]
            if j["status"] in ("ok", "error"):
                return j
            time.sleep(0.05)
        raise AssertionError("job timed out")

    with TestClient(app) as client:
        # 1. Global OpenAI overload (both ref1 & ref2 also fail) -> 30m cooldown, NO post_jail, NO auto_switch disable
        r1 = client.post("/api/accounts/acc01/action/probe-jail", json={"verify_reserve": 0}).json()
        j1 = _wait_job(client, r1["job"]["id"])
        assert j1["result"]["diagnosis"] == "openai_global_overload"
        assert j1["result"]["effective_status"] == "cooldown"
        assert j1["result"]["cooldown_minutes"] == 30
        acc01 = db.get_account("acc01")
        assert acc01 is not None
        assert acc01["status"] == "cooldown"
        assert int(acc01["post_jail"]) == 0
        assert int(acc01["auto_switch_enabled"]) == 1

        # 2. Healthy refs + moderate 200 OK throttle -> throttled_mild, 6h cooldown, NO post_jail
        scenario["mode"] = "mild_throttle"
        db.update_account("acc01", status="codex_ready", cooldown_until=None)
        r2 = client.post("/api/accounts/acc01/action/probe-jail", json={"verify_reserve": 0}).json()
        j2 = _wait_job(client, r2["job"]["id"])
        assert j2["result"]["diagnosis"] == "throttled_mild"
        assert j2["result"]["effective_status"] == "cooldown"
        assert j2["result"]["cooldown_hours"] == 6
        acc01 = db.get_account("acc01")
        assert acc01 is not None
        assert int(acc01["post_jail"]) == 0

        # 3. Smart recover with fresh local access_token skips AliasMode browser completely!
        scenario["mode"] = "smart_recover_ok"
        db.update_account("acc01", status="jailed_403", cooldown_until=None, post_jail=1, auto_switch_enabled=0)
        r3 = client.post("/api/accounts/acc01/action/recover", json={"verify_reserve": 0}).json()
        j3 = _wait_job(client, r3["job"]["id"])
        assert j3["status"] == "ok"
        assert j3["result"]["skipped_browser"] is True
        assert browser_opened["count"] == 0
        acc01 = db.get_account("acc01")
        assert acc01 is not None
        assert acc01["status"] == "codex_ready"
        assert int(acc01["post_jail"]) == 1
        assert int(acc01["auto_switch_enabled"]) == 0

        # 4. PATCH /api/settings accepts custom jail_cooldown_steps_hours
        s_resp = client.patch("/api/settings", json={"jail_cooldown_steps_hours": [6, 12, 24, 48]})
        assert s_resp.status_code == 200
        assert s_resp.json()["settings"]["jail_cooldown_steps_hours"] == [6, 12, 24, 48]


def test_find_reset_expired_aliases_and_selective_auto_check(tmp_path):
    from datetime import datetime, timedelta, timezone

    from codex_mgr.web.api import _find_reset_expired_aliases, _run_read_only_auto_check_once

    settings = _make_settings(tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()
    p1 = db.upsert_proxy("http://1.1.1.1:8080", "1.1.1.1", 8080, None, None)
    db.set_proxy_verdict(p1, "good", "ok")
    p2 = db.upsert_proxy("http://2.2.2.2:8080", "2.2.2.2", 8080, None, None)
    db.set_proxy_verdict(p2, "good", "ok")

    now = datetime.now(timezone.utc)
    past_reset = (now - timedelta(minutes=10)).isoformat()
    older_checked = (now - timedelta(minutes=30)).isoformat()
    future_reset = (now + timedelta(hours=2)).isoformat()

    db.create_account("acc01", "a1@example.com", "pw", proxy_id=p1)
    db.update_account(
        "acc01",
        status="codex_ready",
        quota_5h_used_pct=100.0,
        quota_5h_reset_at=past_reset,
        quota_checked_at=older_checked,
    )
    save_codex_auth_files(settings.accounts_dir / "acc01", {"access_token": "tok1", "refresh_token": "r1"})

    db.create_account("acc02", "a2@example.com", "pw", proxy_id=p2)
    db.update_account(
        "acc02",
        status="codex_ready",
        quota_5h_used_pct=40.0,
        quota_5h_reset_at=future_reset,
        quota_checked_at=older_checked,
    )
    save_codex_auth_files(settings.accounts_dir / "acc02", {"access_token": "tok2", "refresh_token": "r2"})

    called_tokens: list[str] = []

    def fake_check(tokens, proxy_url, **kwargs):
        called_tokens.append(tokens["access_token"])
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=0.0,
            quota_weekly_used_pct=20.0,
            quota_5h_reset_at=None,
            quota_weekly_reset_at=future_reset,
        )

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_home",
        enable_router=False,
        enable_scheduler=False,
        check_account_fn=fake_check,
    )
    rt = app.state.runtime

    due = _find_reset_expired_aliases(rt, now_utc=now)
    assert due == {"acc01"}

    count = _run_read_only_auto_check_once(rt, only_aliases=due)
    assert count == 1
    assert called_tokens == ["tok1"]
    refreshed = db.get_account("acc01")
    assert refreshed["quota_5h_used_pct"] == 0.0
    assert refreshed["quota_5h_reset_at"] is None
    assert _find_reset_expired_aliases(rt, now_utc=now) == set()


def test_account_meta_patch_pool_bulk_and_backup_roundtrip(tmp_path):
    from codex_mgr.backup import export_backup, import_backup

    settings = _make_settings(tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()
    p1 = db.upsert_proxy("http://1.1.1.1:8080", "1.1.1.1", 8080, None, None)
    db.set_proxy_verdict(p1, "good", "ok")
    p2 = db.upsert_proxy("http://2.2.2.2:8080", "2.2.2.2", 8080, None, None)
    db.set_proxy_verdict(p2, "good", "ok")

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_home",
        enable_router=False,
        enable_gateway=False,
        enable_scheduler=False,
    )
    with TestClient(app) as client:
        c1 = client.post(
            "/api/accounts",
            json={
                "alias": "cheap01",
                "email": "cheap01@example.com",
                "password": "pw1",
                "auto_proxy": True,
                "no_create_profile": True,
                "purchase_info": "FunPay · 200₽",
                "notes": "мало осталось",
            },
        )
        assert c1.status_code == 200
        acc1 = c1.json()["account"]
        assert acc1["purchase_info"] == "FunPay · 200₽"
        assert acc1["notes"] == "мало осталось"
        assert acc1["auto_switch_enabled"] is True

        c2 = client.post(
            "/api/accounts",
            json={
                "alias": "vip01",
                "email": "vip01@example.com",
                "password": "pw2",
                "auto_proxy": True,
                "no_create_profile": True,
                "purchase_info": "Личный · $20",
                "auto_switch_enabled": False,
            },
        )
        assert c2.status_code == 200
        assert c2.json()["account"]["auto_switch_enabled"] is False

        # PATCH individual account metadata & auto_switch_enabled
        p_res = client.patch(
            "/api/accounts/vip01",
            json={"notes": "беречь, основной", "purchase_info": "Личный · $25", "auto_switch_enabled": True},
        )
        assert p_res.status_code == 200
        patched = p_res.json()["account"]
        assert patched["notes"] == "беречь, основной"
        assert patched["purchase_info"] == "Личный · $25"
        assert patched["auto_switch_enabled"] is True

        # Clear notes without touching purchase_info
        p_clear = client.patch("/api/accounts/cheap01", json={"notes": ""})
        assert p_clear.status_code == 200
        assert p_clear.json()["account"]["notes"] is None
        assert p_clear.json()["account"]["purchase_info"] == "FunPay · 200₽"

        # Bulk toggle pool off & on
        b_off = client.post("/api/accounts/auto-switch-pool", json={"enabled": False})
        assert b_off.status_code == 200
        assert b_off.json()["updated"] == 2
        assert all(a["auto_switch_enabled"] is False for a in client.get("/api/overview").json()["accounts"])

        b_one = client.post("/api/accounts/auto-switch-pool", json={"enabled": True, "aliases": ["cheap01"]})
        assert b_one.status_code == 200
        assert b_one.json()["updated"] == 1
        by_alias = {a["alias"]: a for a in client.get("/api/overview").json()["accounts"]}
        assert by_alias["cheap01"]["auto_switch_enabled"] is True
        assert by_alias["vip01"]["auto_switch_enabled"] is False

    # Backup export + restore preserves purchase_info and auto_switch_enabled
    payload = export_backup(settings, db, include_env=False, include_sessions=False)
    dst_settings = _make_settings(tmp_path / "restored")
    dst_db = VaultDB(dst_settings.db_path)
    dst_db.init_schema()
    import_backup(dst_settings, dst_db, payload, mode="replace", include_env=False, include_sessions=False)

    r_cheap = dst_db.get_account("cheap01")
    r_vip = dst_db.get_account("vip01")
    assert r_cheap is not None and r_vip is not None
    assert r_cheap["purchase_info"] == "FunPay · 200₽"
    assert int(r_cheap["auto_switch_enabled"]) == 1
    assert r_vip["purchase_info"] == "Личный · $25"
    assert r_vip["notes"] == "беречь, основной"
    assert int(r_vip["auto_switch_enabled"]) == 0


def test_api_no_store_cache_header_and_refresh_quotas_now_dedup(tmp_path):
    settings = _make_settings(tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()
    p1 = db.upsert_proxy("http://1.1.1.1:8080", "1.1.1.1", 8080, None, None)
    db.set_proxy_verdict(p1, "good", "ok")
    db.create_account("acc01", "a1@example.com", "pw", proxy_id=p1)
    db.update_account("acc01", status="codex_ready", quota_5h_used_pct=12.0, quota_weekly_used_pct=5.0)
    save_codex_auth_files(settings.accounts_dir / "acc01", {"access_token": "tok1", "refresh_token": "r1"})

    calls = 0

    def fake_check(tokens, proxy_url, **kwargs):
        nonlocal calls
        calls += 1
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=55.0,
            quota_weekly_used_pct=18.0,
        )

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_home",
        enable_router=False,
        enable_gateway=False,
        enable_scheduler=False,
        check_account_fn=fake_check,
    )
    with TestClient(app) as client:
        ov = client.get("/api/overview")
        assert ov.status_code == 200
        assert "no-store" in (ov.headers.get("cache-control") or "").lower()

        r1 = client.post("/api/accounts/refresh-quotas-now?min_age_sec=30")
        assert r1.status_code == 200
        assert r1.json()["triggered"] is True

        # Wait briefly for background thread to complete
        deadline = time.time() + 3.0
        while time.time() < deadline:
            acc = db.get_account("acc01")
            if acc and acc.get("quota_5h_used_pct") == 55.0:
                break
            time.sleep(0.05)

        acc = db.get_account("acc01")
        assert acc is not None
        assert acc["quota_5h_used_pct"] == 55.0
        assert acc["quota_weekly_used_pct"] == 18.0
        assert calls == 1

        # Second call within min_age_sec must be deduplicated
        r2 = client.post("/api/accounts/refresh-quotas-now?min_age_sec=30")
        assert r2.status_code == 200
        assert r2.json()["triggered"] is False
        assert r2.json()["reason"] == "fresh"
        assert calls == 1


def test_web_api_auto_swap_proxy_on_usage_timeout_and_manual_auto_proxy_action(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()

    p1 = db.upsert_proxy(
        raw_url="http://u1:PASS1@198.51.100.1:8001",
        host="198.51.100.1",
        port=8001,
        username="u1",
        password="PASS1",
        country="NL",
        verdict="good",
        openai_latency_ms=100,
    )
    p2 = db.upsert_proxy(
        raw_url="http://u2:PASS2@198.51.100.2:8002",
        host="198.51.100.2",
        port=8002,
        username="u2",
        password="PASS2",
        country="DE",
        verdict="good",
        openai_latency_ms=150,
    )
    p3 = db.upsert_proxy(
        raw_url="http://u3:PASS3@198.51.100.3:8003",
        host="198.51.100.3",
        port=8003,
        username="u3",
        password="PASS3",
        country="US",
        verdict="good",
        openai_latency_ms=200,
    )
    db.create_account(alias="acc01", email="a1@example.com", password="pw", proxy_id=p1)
    db.update_account("acc01", status="codex_ready")
    d = settings.accounts_dir / "acc01"
    d.mkdir(parents=True, exist_ok=True)
    (d / "codex_auth.json").write_text(
        json.dumps({"tokens": {"access_token": "tok_a1", "refresh_token": "rt_a1"}}),
        encoding="utf-8",
    )

    def _fake_check(tokens, proxy_url, **kwargs):
        if proxy_url.endswith(":8001"):
            return CheckResult(status="error", raw_error="usage_request_error:Timeout")
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=12.0,
            quota_weekly_used_pct=25.0,
        )

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_mock",
        enable_router=False,
        enable_scheduler=False,
        herosms_balance_fn=lambda: 5.0,
        aliasmode_health_fn=lambda: False,
        check_account_fn=_fake_check,
    )

    def _wait_job(client: TestClient, job_id: str) -> dict:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            j = client.get(f"/api/jobs/{job_id}").json()["job"]
            if j["status"] in ("ok", "error"):
                return j
            time.sleep(0.05)
        raise AssertionError("job timed out")

    with TestClient(app) as client:
        # 1. Settings patch toggles auto_swap_proxy_on_check_error
        st_patch = client.patch("/api/settings", json={"auto_swap_proxy_on_check_error": True})
        assert st_patch.status_code == 200
        assert st_patch.json()["settings"]["auto_swap_proxy_on_check_error"] is True

        # 2. Check hits Timeout on p1 -> auto-swaps to p2, marks p1 dead, updates quotas
        r_chk = client.post("/api/accounts/acc01/action/check", json={})
        assert r_chk.status_code == 200
        j_chk = _wait_job(client, r_chk.json()["job"]["id"])
        assert j_chk["status"] == "ok"
        assert j_chk["result"]["diagnosis"] == "proxy_issue"
        acc01 = db.get_account("acc01")
        assert acc01 is not None
        assert acc01["proxy_id"] == p2
        assert acc01["quota_5h_used_pct"] == 12.0
        old_proxy = db.get_proxy(p1)
        assert old_proxy is not None and old_proxy["verdict"] == "dead"

        # 3. Manual button action/auto-proxy swaps acc01 from p2 to next free p3
        r_auto = client.post("/api/accounts/acc01/action/auto-proxy", json={})
        assert r_auto.status_code == 200
        j_auto = _wait_job(client, r_auto.json()["job"]["id"])
        assert j_auto["status"] == "ok"
        assert j_auto["result"]["proxy"]["id"] == p3
        acc01_after = db.get_account("acc01")
        assert acc01_after is not None and acc01_after["proxy_id"] == p3


def test_auto_check_preventively_refreshes_aging_tokens_and_recover_tries_http_refresh(tmp_path: Path):
    import base64
    from datetime import datetime, timedelta, timezone
    from codex_mgr.checker import CheckResult
    from codex_mgr.web.api import _run_read_only_auto_check_once

    def _make_jwt(hours_from_now: float) -> str:
        exp = int((datetime.now(timezone.utc) + timedelta(hours=hours_from_now)).timestamp())
        hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
        pay = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
        return f"{hdr}.{pay}.sig"

    settings = _make_settings(tmp_path / "auto_refresh_flow")
    db = _seed_db(settings)
    db.update_account("acc01", status="codex_ready")
    acc01_dir = settings.accounts_dir / "acc01"
    acc01_dir.mkdir(parents=True, exist_ok=True)
    aging_jwt = _make_jwt(90.0)
    fresh_jwt = _make_jwt(240.0)
    (acc01_dir / "codex_auth.json").write_text(
        json.dumps({"tokens": {"access_token": aging_jwt, "refresh_token": "rt_old_1"}}),
        encoding="utf-8",
    )

    refreshed_calls: list[tuple[str, str]] = []

    def _fake_refresh(refresh_token: str, *, proxy_url: str):
        refreshed_calls.append((refresh_token, proxy_url))
        return {
            "access_token": fresh_jwt,
            "refresh_token": "rt_new_2",
            "id_token": "id_new",
        }

    def _fake_check(tokens, proxy_url, **kwargs):
        return CheckResult(
            status="healthy",
            plan_type="plus",
            quota_5h_used_pct=1.0,
            quota_weekly_used_pct=2.0,
            token_hours_left=90.0,
            jail_probe_status="skipped",
        )

    app = create_app(
        settings=settings,
        codex_dir=tmp_path / "codex_dir",
        enable_router=False,
        enable_scheduler=False,
        check_account_fn=_fake_check,
    )
    app.state.runtime.refresh_token_fn = _fake_refresh

    with TestClient(app) as client:
        # 1. Background auto-check rotates aging token (< 120h) via 1:1:1 proxy and saves both files
        checked = _run_read_only_auto_check_once(app.state.runtime, only_aliases={"acc01"})
        assert checked == 1
        assert len(refreshed_calls) == 1
        assert refreshed_calls[0][0] == "rt_old_1"
        saved = json.loads((acc01_dir / "codex_auth.json").read_text(encoding="utf-8"))
        assert saved["tokens"]["refresh_token"] == "rt_new_2"
        saved_home = json.loads((acc01_dir / "codex_home" / "auth.json").read_text(encoding="utf-8"))
        assert saved_home["tokens"]["refresh_token"] == "rt_new_2"

        # 2. Smart recover on session_expired tries HTTP refresh first and skips AliasMode completely
        db.update_account("acc01", status="session_expired")
        r_rec = client.post("/api/accounts/acc01/action/recover", json={"probe_jail": False})
        assert r_rec.status_code == 200
        job_id = r_rec.json()["job"]["id"]
        j_rec = None
        for _ in range(100):
            j_rec = client.get(f"/api/jobs/{job_id}").json()["job"]
            if j_rec["status"] in ("ok", "error"):
                break
            time.sleep(0.05)
        assert j_rec is not None and j_rec["status"] == "ok"
        assert j_rec["result"]["skipped_browser"] is True
        assert len(refreshed_calls) == 2
        assert refreshed_calls[1][0] == "rt_new_2"









