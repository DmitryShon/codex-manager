import base64
import json
import os
import stat
from datetime import datetime, timedelta, timezone

from codex_mgr.config import ensure_data_dirs, load_settings
from codex_mgr.db import VaultDB
from codex_mgr.oauth import save_codex_auth_files
from codex_mgr.router import InMemoryProxyRouter
from codex_mgr.settings_store import SettingsStore
from codex_mgr.switcher import detect_active_alias, switch_account


def _make_jwt(account_id: str, exp_offset_sec: int = 36000) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
    payload = {
        "exp": int((datetime.now(timezone.utc) + timedelta(seconds=exp_offset_sec)).timestamp()),
        "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
    }
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.sig"


def _setup_env(tmp_path):
    settings = load_settings(tmp_path)
    ensure_data_dirs(settings)
    db = VaultDB(settings.db_path)
    db.init_schema()
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "fake_codex_home"
    codex_dir.mkdir(parents=True, exist_ok=True)
    return settings, db, store, codex_dir


def test_switcher_sync_back_installation_id_and_router_hotswap(tmp_path):
    settings, db, store, codex_dir = _setup_env(tmp_path)

    p1 = db.upsert_proxy("http://u1:secret1@1.1.1.1:8080", "1.1.1.1", 8080, "u1", "secret1", country="US", verdict="good")
    p2 = db.upsert_proxy("http://u2:secret2@2.2.2.2:9090", "2.2.2.2", 9090, "u2", "secret2", country="DE", verdict="good")

    db.create_account("acc01", "one@example.com", "pw1", proxy_id=p1)
    db.create_account("acc02", "two@example.com", "pw2", proxy_id=p2)
    db.update_account("acc01", status="codex_ready")
    db.update_account("acc02", status="codex_ready")

    save_codex_auth_files(
        settings.accounts_dir / "acc01",
        {"access_token": _make_jwt("org-acc01"), "refresh_token": "rt_acc01_old", "account_id": "org-acc01"},
    )
    save_codex_auth_files(
        settings.accounts_dir / "acc02",
        {"access_token": _make_jwt("org-acc02"), "refresh_token": "rt_acc02_v1", "account_id": "org-acc02"},
    )

    # Simulate existing ~/.codex/ running acc01 with a refreshed token and existing installation_id
    (codex_dir / "auth.json").write_text(
        json.dumps(
            {
                "OPENAI_API_KEY": None,
                "tokens": {
                    "access_token": _make_jwt("org-acc01"),
                    "refresh_token": "rt_acc01_REFRESHED_BY_CLI",
                    "account_id": "org-acc01",
                },
            }
        ),
        encoding="utf-8",
    )
    orig_acc01_uuid = "11111111-2222-3333-4444-555555555555"
    (codex_dir / "installation_id").write_text(orig_acc01_uuid + "\n", encoding="utf-8")

    # Auto-detection finds acc01 before first switch
    assert detect_active_alias(settings, db, store, codex_dir=codex_dir) == "acc01"

    router = InMemoryProxyRouter(port=0)
    restarted_calls: list[bool] = []

    res = switch_account(
        settings,
        db,
        "acc02",
        router=router,
        settings_store=store,
        codex_dir=codex_dir,
        restart_codex=True,
        restart_fn=lambda: (restarted_calls.append(True) or True),
    )

    assert res.ok is True
    assert res.previous_alias == "acc01"
    assert res.synced_back_alias == "acc01"
    assert res.router_updated is True
    assert res.installation_id_updated is True
    assert res.codex_restarted is True
    assert restarted_calls == [True]

    # 1. Sync-back preserved acc01's refreshed refresh_token AND original installation_id
    acc01_saved = json.loads((settings.accounts_dir / "acc01" / "codex_auth.json").read_text(encoding="utf-8"))
    assert acc01_saved["tokens"]["refresh_token"] == "rt_acc01_REFRESHED_BY_CLI"
    assert (settings.accounts_dir / "acc01" / "codex_home" / "installation_id").read_text(encoding="utf-8").strip() == orig_acc01_uuid

    # 2. Target ~/.codex/auth.json now has acc02 with 0600 permissions
    live_auth = json.loads((codex_dir / "auth.json").read_text(encoding="utf-8"))
    assert live_auth["tokens"]["refresh_token"] == "rt_acc02_v1"
    assert stat.S_IMODE(os.stat(codex_dir / "auth.json").st_mode) == 0o600

    # 3. acc02 got its own distinct persistent installation_id
    acc02_uuid = (codex_dir / "installation_id").read_text(encoding="utf-8").strip()
    assert acc02_uuid and acc02_uuid != orig_acc01_uuid
    assert (settings.accounts_dir / "acc02" / "codex_home" / "installation_id").read_text(encoding="utf-8").strip() == acc02_uuid

    # 4. Router upstream switched to acc02 proxy (and no secret in status)
    st = router.status()
    assert st["active_alias"] == "acc02"
    assert st["upstream_host"] == "2.2.2.2"
    assert "secret2" not in json.dumps(st)

    # 5. Switching back to acc01 restores orig_acc01_uuid
    res_back = switch_account(settings, db, "acc01", router=router, settings_store=store, codex_dir=codex_dir)
    assert res_back.ok is True
    assert (codex_dir / "installation_id").read_text(encoding="utf-8").strip() == orig_acc01_uuid


def test_switcher_soft_confirm_and_deactivated_block(tmp_path):
    settings, db, store, codex_dir = _setup_env(tmp_path)
    p1 = db.upsert_proxy("http://1.1.1.1:8080", "1.1.1.1", 8080, None, None, verdict="good")
    p2 = db.upsert_proxy("http://2.2.2.2:8080", "2.2.2.2", 8080, None, None, verdict="good")
    p3 = db.upsert_proxy("http://3.3.3.3:8080", "3.3.3.3", 8080, None, None, verdict="good")

    db.create_account("acc_cd", "cd@example.com", "pw", proxy_id=p1)
    db.create_account("acc_jail", "jail@example.com", "pw", proxy_id=p2)
    db.create_account("acc_dead", "dead@example.com", "pw", proxy_id=p3)

    until = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
    db.update_account("acc_cd", status="cooldown", cooldown_until=until)
    db.update_account("acc_jail", status="jailed_403", cooldown_until=until)
    db.update_account("acc_dead", status="deactivated")

    for alias in ("acc_cd", "acc_jail", "acc_dead"):
        save_codex_auth_files(
            settings.accounts_dir / alias,
            {"access_token": _make_jwt(f"org-{alias}"), "refresh_token": f"rt_{alias}", "account_id": f"org-{alias}"},
        )

    # Cooldown returns soft needs_confirm without force, succeeds with force=True
    r_cd = switch_account(settings, db, "acc_cd", settings_store=store, codex_dir=codex_dir)
    assert r_cd.ok is False
    assert r_cd.status == "needs_confirm"
    assert r_cd.warning_reason == "cooldown"

    r_cd_force = switch_account(settings, db, "acc_cd", force=True, settings_store=store, codex_dir=codex_dir)
    assert r_cd_force.ok is True

    # Jailed returns soft needs_confirm without force, succeeds with force=True
    r_jail = switch_account(settings, db, "acc_jail", settings_store=store, codex_dir=codex_dir)
    assert r_jail.ok is False
    assert r_jail.status == "needs_confirm"
    assert r_jail.warning_reason == "jailed_403"

    r_jail_force = switch_account(settings, db, "acc_jail", force=True, settings_store=store, codex_dir=codex_dir)
    assert r_jail_force.ok is True

    # Deactivated is ALWAYS blocked even with force=True
    r_dead = switch_account(settings, db, "acc_dead", force=True, settings_store=store, codex_dir=codex_dir)
    assert r_dead.ok is False
    assert r_dead.status == "blocked_deactivated"


def test_restart_codex_waits_for_quit_and_stops_app_server(monkeypatch):
    import signal
    import sys
    from types import SimpleNamespace

    from codex_mgr.switcher import _default_restart_codex

    monkeypatch.setattr(sys, "platform", "darwin")

    calls: list[list[str]] = []
    killed: list[tuple[int, int]] = []
    codex_checks_left = {"Codex": 3}  # 1 initial check + 2 polls while exiting, then gone
    app_server_alive = {"alive": True}

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["pgrep", "-x"]:
            name = cmd[2]
            if name == "Codex":
                if codex_checks_left["Codex"] > 0:
                    codex_checks_left["Codex"] -= 1
                    return SimpleNamespace(returncode=0)
                return SimpleNamespace(returncode=1)
            return SimpleNamespace(returncode=1)
        if cmd[:3] == ["ps", "-Ao", "pid=,args="]:
            lines = [
                '99901 zsh -c "grep codex app-server /tmp/log"',
                "99902 /usr/bin/python3 helper.py --note codex app-server",
            ]
            if app_server_alive["alive"]:
                lines.append("99950 /Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex app-server --port 1234")
            return SimpleNamespace(returncode=0, stdout="\n".join(lines) + "\n")
        return SimpleNamespace(returncode=0)

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        if pid == 99950:
            app_server_alive["alive"] = False

    restarted = _default_restart_codex(
        runner=fake_run,
        kill_fn=fake_kill,
        sleep_fn=lambda _: None,
        quit_timeout_sec=2.0,
    )
    assert restarted is True

    quit_idx = next(i for i, c in enumerate(calls) if c[0] == "osascript")
    ps_idx = next(i for i, c in enumerate(calls) if c[:3] == ["ps", "-Ao", "pid=,args="])
    open_idx = next(i for i, c in enumerate(calls) if c == ["open", "-a", "Codex"])

    # Only genuine `codex app-server` PID killed (never unrelated zsh/python shells!)
    assert killed == [(99950, signal.SIGTERM)]
    assert quit_idx < ps_idx < open_idx
    assert sum(1 for c in calls[quit_idx:open_idx] if c == ["pgrep", "-x", "Codex"]) >= 2
