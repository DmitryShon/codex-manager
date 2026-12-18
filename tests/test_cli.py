import json
from pathlib import Path
from typer.testing import CliRunner

from codex_mgr.cli import app

runner = CliRunner()


def test_cli_proxy_import_acc_add_cooldown_and_masking(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pfile = tmp_path / "proxies.txt"
    pfile.write_text("1.2.3.4:8080:u:SUPERSECRETPROXYPW\n5.6.7.8:9090\n")

    r1 = runner.invoke(app, ["proxy", "import", str(pfile), "--json"])
    assert r1.exit_code == 0, r1.output
    data1 = json.loads(r1.output)
    assert data1["imported"] == 2

    r2 = runner.invoke(app, ["proxy", "list", "--json"])
    assert r2.exit_code == 0, r2.output
    assert "SUPERSECRETPROXYPW" not in r2.output
    proxies = json.loads(r2.output)["proxies"]
    assert len(proxies) == 2

    r3 = runner.invoke(app, ["acc", "list", "--json"])
    assert r3.exit_code == 0
    assert json.loads(r3.output)["accounts"] == []

    # Add account with explicit proxy & no aliasmode call
    r4 = runner.invoke(
        app,
        [
            "acc",
            "add",
            "acc01",
            "--email",
            "acc01@example.com",
            "--password",
            "VERYSECRETPASS",
            "--totp",
            "JBSWY3DPEHPK3PXP",
            "--proxy",
            "1.2.3.4:8080:u:SUPERSECRETPROXYPW",
            "--no-create-profile",
            "--json",
        ],
    )
    assert r4.exit_code == 0, r4.output
    assert "VERYSECRETPASS" not in r4.output
    assert "JBSWY3DPEHPK3PXP" not in r4.output
    assert "SUPERSECRETPROXYPW" not in r4.output

    # Show masks all secrets
    r5 = runner.invoke(app, ["acc", "show", "acc01", "--json"])
    assert r5.exit_code == 0, r5.output
    assert "VERYSECRETPASS" not in r5.output
    assert "JBSWY3DPEHPK3PXP" not in r5.output
    show_data = json.loads(r5.output)
    assert show_data["account"]["alias"] == "acc01"
    assert show_data["account"]["has_totp"] is True

    # 2FA code generation works locally
    r6 = runner.invoke(app, ["acc", "2fa-code", "acc01", "--json"])
    assert r6.exit_code == 0, r6.output
    code_data = json.loads(r6.output)
    assert len(code_data["code"]) == 6 and code_data["code"].isdigit()

    # Cooldown blocks active commands without --force
    r7 = runner.invoke(app, ["acc", "cooldown", "acc01", "--hours", "24", "--json"])
    assert r7.exit_code == 0, r7.output
    r8 = runner.invoke(app, ["acc", "login", "acc01", "--json"])
    assert r8.exit_code == 0, r8.output
    cd_resp = json.loads(r8.output)
    assert cd_resp["ok"] is False
    assert cd_resp["status"] == "blocked_by_cooldown"

    # Clear cooldown & unbind proxy
    r9 = runner.invoke(app, ["acc", "cooldown", "acc01", "--clear", "--json"])
    assert r9.exit_code == 0, r9.output
    r10 = runner.invoke(app, ["acc", "unbind-proxy", "acc01", "--json"])
    assert r10.exit_code == 0, r10.output
    assert json.loads(r10.output)["ok"] is True


def test_cli_check_verify_reserve_distinguishes_proxy_vs_account_jail(tmp_path: Path, monkeypatch):
    import base64
    import time
    from codex_mgr import cli as cli_mod
    from codex_mgr.checker import CheckResult
    from codex_mgr.config import account_dir, load_settings
    from codex_mgr.db import VaultDB
    from codex_mgr.oauth import save_codex_auth_files

    monkeypatch.chdir(tmp_path)
    settings = load_settings(root_dir=tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()

    p1 = db.upsert_proxy(
        raw_url="http://u:SECRETP1@10.0.0.1:8080",
        host="10.0.0.1",
        port=8080,
        username="u",
        password="SECRETP1",
        verdict="good",
    )
    db.upsert_proxy(
        raw_url="http://u:SECRETP2@10.0.0.2:8080",
        host="10.0.0.2",
        port=8080,
        username="u",
        password="SECRETP2",
        verdict="good",
    )
    db.create_account(alias="acc01", email="acc01@example.com", password="pw", proxy_id=p1)
    exp = int(time.time() + 100 * 3600)
    b = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    acc_path = account_dir(settings, "acc01")
    save_codex_auth_files(acc_path, {"access_token": f"h.{b}.s", "refresh_token": "rt", "account_id": "acct_1"})

    # Case 1: primary proxy fails (jailed_403), reserve proxy succeeds -> proxy_issue, NO cooldown
    def fake_check_proxy_issue(tokens, proxy_url, **kwargs):
        if "10.0.0.1" in proxy_url:
            return CheckResult(status="jailed_403", jail_probe_status="jailed", retry_after_sec=300)
        return CheckResult(status="healthy", plan_type="plus", quota_5h_used_pct=5.0, jail_probe_status="ok")

    monkeypatch.setattr(cli_mod, "check_account_http", fake_check_proxy_issue)
    r_proxy = runner.invoke(app, ["acc", "check", "acc01", "--probe-jail", "--verify-reserve", "1", "--json"])
    assert r_proxy.exit_code == 0, r_proxy.output
    assert "SECRETP1" not in r_proxy.output
    assert "SECRETP2" not in r_proxy.output
    d_proxy = json.loads(r_proxy.output)
    assert d_proxy["ok"] is True
    assert d_proxy["status"] == "healthy"
    assert d_proxy["diagnosis"] == "proxy_issue"
    assert len(d_proxy["reserve_checks"]) == 1
    acc_row = db.get_account("acc01")
    assert acc_row is not None and acc_row["cooldown_until"] is None

    # Case 2: BOTH primary and reserve proxies return jailed_403 -> account_capacity_jail + cooldown
    def fake_check_both_jailed(tokens, proxy_url, **kwargs):
        return CheckResult(status="jailed_403", jail_probe_status="jailed", retry_after_sec=360)

    monkeypatch.setattr(cli_mod, "check_account_http", fake_check_both_jailed)
    r_jail = runner.invoke(app, ["acc", "check", "acc01", "--probe-jail", "--verify-reserve", "1", "--json"])
    assert r_jail.exit_code == 0, r_jail.output
    d_jail = json.loads(r_jail.output)
    assert d_jail["ok"] is False
    assert d_jail["status"] == "jailed_403"
    assert d_jail["diagnosis"] == "account_capacity_jail"
    acc_row2 = db.get_account("acc01")
    assert acc_row2 is not None and acc_row2["status"] == "jailed_403"
    assert acc_row2["cooldown_until"] is not None


def test_cli_blacklist_blocks_add_and_delete_frees_proxy(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pfile = tmp_path / "proxies.txt"
    pfile.write_text("1.2.3.4:8080:u:p\n")
    assert runner.invoke(app, ["proxy", "import", str(pfile), "--json"]).exit_code == 0

    r_add = runner.invoke(
        app,
        ["acc", "add", "bad1", "--email", "dead@example.com", "--password", "pw", "--proxy", "1", "--no-create-profile", "--json"],
    )
    assert r_add.exit_code == 0, r_add.output

    r_del = runner.invoke(app, ["acc", "delete", "bad1", "--blacklist", "--reason", "account_deactivated", "--json"])
    assert r_del.exit_code == 0, r_del.output
    del_data = json.loads(r_del.output)
    assert del_data["blacklisted"] is True
    assert del_data["freed_proxy_id"] == 1

    # Re-adding the same blacklisted email must fail immediately
    r_again = runner.invoke(
        app,
        ["acc", "add", "bad2", "--email", "DEAD@example.com", "--password", "pw", "--proxy", "1", "--no-create-profile", "--json"],
    )
    assert r_again.exit_code == 1
    assert json.loads(r_again.output)["status"] == "blacklisted"

    r_bl = runner.invoke(app, ["acc", "blacklist", "--json"])
    assert r_bl.exit_code == 0
    assert len(json.loads(r_bl.output)["blacklist"]) == 1


def test_cli_throttled_reserve_probe_classified_as_account_capacity_jail(tmp_path: Path, monkeypatch):
    import base64
    import time
    from codex_mgr import cli as cli_mod
    from codex_mgr.checker import CheckResult
    from codex_mgr.config import account_dir, load_settings
    from codex_mgr.db import VaultDB
    from codex_mgr.oauth import save_codex_auth_files

    monkeypatch.chdir(tmp_path)
    settings = load_settings(root_dir=tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()

    p1 = db.upsert_proxy("http://u:p@10.0.0.1:8080", "10.0.0.1", 8080, "u", "p", verdict="good", openai_latency_ms=250)
    db.upsert_proxy("http://u:p@10.0.0.2:8080", "10.0.0.2", 8080, "u", "p", verdict="good", openai_latency_ms=300)
    db.create_account(alias="acc05", email="acc05@example.com", password="pw", proxy_id=p1)
    exp = int(time.time() + 100 * 3600)
    b = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    save_codex_auth_files(account_dir(settings, "acc05"), {"access_token": f"h.{b}.s", "refresh_token": "rt", "account_id": "acct_5"})

    # Primary hits overloaded (~6s); reserve slips through 3/3 BUT still throttled at 6.2s -> must be account_capacity_jail!
    def fake_throttled_jail(tokens, proxy_url, **kwargs):
        if "10.0.0.1" in proxy_url:
            return CheckResult(
                status="jailed_403",
                jail_probe_status="jailed",
                probe_latency_ms=5900,
                probe_latencies_ms=[6600, 5900],
                retry_after_sec=310,
                raw_error="Our servers are currently overloaded. Please try again later.",
            )
        return CheckResult(
            status="healthy",
            plan_type="plus",
            jail_probe_status="throttled_suspect",
            probe_latency_ms=6230,
            probe_latencies_ms=[6400, 6100, 6230],
        )

    monkeypatch.setattr(cli_mod, "check_account_http", fake_throttled_jail)
    r = runner.invoke(
        app,
        ["acc", "check", "acc05", "--probe-jail", "--verify-reserve", "1", "--auto-swap-proxy", "--json"],
    )
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["ok"] is False
    assert data["status"] == "jailed_403"
    assert data["diagnosis"] == "account_capacity_jail"
    # Primary proxy must NOT be burned or swapped!
    assert db.get_account("acc05")["proxy_id"] == p1
    assert db.get_proxy(p1)["verdict"] == "good"


def test_cli_review_fixes_cooldown_24h_and_clear_on_healthy_and_swap_warning(tmp_path: Path, monkeypatch):
    import base64
    import time
    from datetime import datetime, timezone
    from codex_mgr import cli as cli_mod
    from codex_mgr.browser.aliasmode import AliasModeError
    from codex_mgr.checker import CheckResult
    from codex_mgr.config import account_dir, load_settings
    from codex_mgr.db import VaultDB
    from codex_mgr.oauth import save_codex_auth_files

    monkeypatch.chdir(tmp_path)
    settings = load_settings(root_dir=tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()

    p1 = db.upsert_proxy("http://u:p@10.0.0.1:8080", "10.0.0.1", 8080, "u", "p", verdict="good")
    p2 = db.upsert_proxy("http://u:p@10.0.0.2:8080", "10.0.0.2", 8080, "u", "p", verdict="good")
    db.create_account(
        alias="acc01",
        email="acc01@example.com",
        password="pw",
        proxy_id=p1,
        aliasmode_profile_id="prof_1",
    )
    exp = int(time.time() + 100 * 3600)
    b = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    save_codex_auth_files(account_dir(settings, "acc01"), {"access_token": f"h.{b}.s", "refresh_token": "rt", "account_id": "acct_1"})

    # 1) Confirmed account_capacity_jail must set full first-step cooldown (~12h, not 360s retry-after!)
    monkeypatch.setattr(
        cli_mod,
        "check_account_http",
        lambda tokens, proxy_url, **kw: CheckResult(status="jailed_403", jail_probe_status="jailed", retry_after_sec=360),
    )
    r_jail = runner.invoke(app, ["acc", "check", "acc01", "--probe-jail", "--verify-reserve", "1", "--json"])
    assert r_jail.exit_code == 0, r_jail.output
    acc_after_jail = db.get_account("acc01")
    cd_dt = datetime.fromisoformat(acc_after_jail["cooldown_until"])
    remaining_hours = (cd_dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
    assert remaining_hours > 11.5
    assert int(acc_after_jail["post_jail"]) == 1
    assert int(acc_after_jail["auto_switch_enabled"]) == 0

    # 2) Subsequent acc check --force returning healthy must CLEAR cooldown_until!
    monkeypatch.setattr(
        cli_mod,
        "check_account_http",
        lambda tokens, proxy_url, **kw: CheckResult(status="healthy", plan_type="plus", jail_probe_status="ok"),
    )
    r_ok = runner.invoke(app, ["acc", "check", "acc01", "--probe-jail", "--force", "--json"])
    assert r_ok.exit_code == 0, r_ok.output
    assert db.get_account("acc01")["cooldown_until"] is None

    # 3) --auto-swap-proxy must surface warning when AliasMode update fails (never silent pass!)
    class FailingAliasMode:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def update_profile_proxy(self, pid, proxy):
            raise AliasModeError("profile is busy")

    monkeypatch.setattr(cli_mod, "AliasModeDriver", FailingAliasMode)

    def fake_proxy_issue(tokens, proxy_url, **kw):
        if "10.0.0.1" in proxy_url:
            return CheckResult(status="jailed_403", jail_probe_status="jailed", raw_error="cf_mitigated")
        return CheckResult(status="healthy", plan_type="plus", jail_probe_status="ok", probe_latency_ms=1200)

    monkeypatch.setattr(cli_mod, "check_account_http", fake_proxy_issue)
    r_swap = runner.invoke(
        app,
        ["acc", "check", "acc01", "--probe-jail", "--verify-reserve", "1", "--auto-swap-proxy", "--json"],
    )
    assert r_swap.exit_code == 0, r_swap.output
    swap_data = json.loads(r_swap.output)
    assert swap_data["diagnosis"] == "proxy_issue"
    assert swap_data["aliasmode_updated"] is False
    assert "warning" in swap_data
    assert db.get_account("acc01")["proxy_id"] == p2


def test_cli_manual_proxy_rejects_burned_and_prevents_orphan_profiles(tmp_path: Path, monkeypatch):
    from codex_mgr import cli as cli_mod
    from codex_mgr.config import load_settings
    from codex_mgr.db import VaultDB

    monkeypatch.chdir(tmp_path)
    settings = load_settings(root_dir=tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()

    p_burned = db.upsert_proxy("http://u:p@10.0.0.9:8080", "10.0.0.9", 8080, "u", "p", verdict="burned", verdict_reason="http_403")
    p_good = db.upsert_proxy("http://u:p@10.0.0.10:8080", "10.0.0.10", 8080, "u", "p", verdict="good")
    p_good2 = db.upsert_proxy("http://u:p@10.0.0.11:8080", "10.0.0.11", 8080, "u", "p", verdict="good")

    created_profiles = []

    class TrackingAliasMode:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def create_profile(self, name, proxy, group="codex"):
            created_profiles.append(name)
            return f"prof_{name}"

    monkeypatch.setattr(cli_mod, "AliasModeDriver", TrackingAliasMode)

    # Burned manual proxy must be rejected BEFORE creating any AliasMode profile
    r_bad = runner.invoke(
        app,
        ["acc", "add", "a1", "--email", "a1@example.com", "--password", "pw", "--proxy", str(p_burned), "--json"],
    )
    assert r_bad.exit_code == 1
    assert created_profiles == []

    # Valid add succeeds
    r_ok = runner.invoke(
        app,
        ["acc", "add", "a1", "--email", "a1@example.com", "--password", "pw", "--proxy", str(p_good), "--json"],
    )
    assert r_ok.exit_code == 0, r_ok.output
    assert created_profiles == ["a1"]

    # Duplicate email must fail BEFORE creating an orphan AliasMode profile!
    r_dup = runner.invoke(
        app,
        ["acc", "add", "a2", "--email", "A1@example.com", "--password", "pw", "--proxy", str(p_good2), "--json"],
    )
    assert r_dup.exit_code == 1
    assert created_profiles == ["a1"]

    # set-proxy also rejects burned proxy without --force
    r_set_bad = runner.invoke(app, ["acc", "set-proxy", "a1", str(p_burned), "--json"])
    assert r_set_bad.exit_code == 1


def test_cli_check_email_ready_all_skips_waiting_24h_cooldown_ready_and_deactivated(tmp_path: Path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from codex_mgr import cli as cli_mod
    from codex_mgr.config import load_settings
    from codex_mgr.db import VaultDB

    monkeypatch.chdir(tmp_path)
    settings = load_settings(root_dir=tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()

    p1 = db.upsert_proxy("http://10.0.1.1:80", "10.0.1.1", 80, None, None, verdict="good")
    p2 = db.upsert_proxy("http://10.0.1.2:80", "10.0.1.2", 80, None, None, verdict="good")
    p3 = db.upsert_proxy("http://10.0.1.3:80", "10.0.1.3", 80, None, None, verdict="good")
    p4 = db.upsert_proxy("http://10.0.1.4:80", "10.0.1.4", 80, None, None, verdict="good")

    db.create_account("wait24", "w@example.com", "pw", proxy_id=p1, aliasmode_profile_id="pw1")
    db.update_account("wait24", email_change_after=(datetime.now(timezone.utc) + timedelta(hours=18)).isoformat())

    db.create_account("in_cd", "c@example.com", "pw", proxy_id=p2, aliasmode_profile_id="pc2")
    db.update_account("in_cd", status="cooldown", cooldown_until=(datetime.now(timezone.utc) + timedelta(hours=10)).isoformat())

    db.create_account("done", "d@example.com", "pw", proxy_id=p3, aliasmode_profile_id="pd3")
    db.update_account("done", email_change_ready=1, status="email_change_ready")

    db.create_account("dead", "x@example.com", "pw", proxy_id=p4, aliasmode_profile_id="px4")
    db.update_account("dead", status="deactivated")

    # Ensure browser is NEVER opened for any of these 4 accounts!
    def boom(*a, **k):
        raise AssertionError("Browser should not be opened for skipped accounts!")

    monkeypatch.setattr(cli_mod, "_require_profile_session", boom)

    r = runner.invoke(app, ["acc", "check-email-ready", "--all", "--json"])
    assert r.exit_code == 0, r.output
    results = {item["alias"]: item["status"] for item in json.loads(r.output)["results"]}
    assert results == {
        "wait24": "skipped_waiting_24h",
        "in_cd": "blocked_by_cooldown",
        "done": "already_email_change_ready",
        "dead": "skipped_deactivated",
    }
