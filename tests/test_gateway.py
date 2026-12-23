from __future__ import annotations

import base64
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from codex_mgr.config import Settings, account_dir, ensure_data_dirs
from codex_mgr.db import VaultDB
from codex_mgr.gateway import (
    CodexGatewayEngine,
    UpstreamResponse,
    apply_gateway_to_codex_config,
    build_upstream_headers,
    create_gateway_app,
    inspect_codex_gateway_config,
    revert_gateway_from_codex_config,
    sanitize_responses_payload,
)
from codex_mgr.oauth import save_codex_auth_files
from codex_mgr.settings_store import SettingsStore
from codex_mgr.web.api import create_app


def _jwt_in(hours: float, account_id: str) -> str:
    exp = int(time.time() + hours * 3600)
    payload = {
        "exp": exp,
        "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
    }
    b = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{b}.sig"


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    s = Settings(
        root_dir=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "vault.db",
        proxies_file=data_dir / "proxies.txt",
        accounts_dir=data_dir / "accounts",
        aliasmode_api_url="http://127.0.0.1:50400",
        herosms_api_key="",
        herosms_countries=[4, 16, 10, 52],
        app_settings_path=data_dir / "app_settings.json",
    )
    ensure_data_dirs(s)
    return s


def _seed_two_accounts(settings: Settings) -> VaultDB:
    db = VaultDB(settings.db_path)
    db.init_schema()
    p1 = db.upsert_proxy("http://u1:pw1@10.0.0.1:8001", "10.0.0.1", 8001, "u1", "pw1", verdict="good", verdict_reason="ok")
    p2 = db.upsert_proxy("http://u2:pw2@10.0.0.2:8002", "10.0.0.2", 8002, "u2", "pw2", verdict="good", verdict_reason="ok")

    db.create_account("acc01", "a1@example.com", "pw1", proxy_id=p1)
    db.update_account("acc01", status="codex_ready", quota_5h_used_pct=25.0, quota_weekly_used_pct=20.0)
    d1 = account_dir(settings, "acc01")
    save_codex_auth_files(
        d1,
        {
            "access_token": _jwt_in(24, "org-acc01"),
            "id_token": _jwt_in(24, "org-acc01"),
            "refresh_token": "rt1",
            "account_id": "org-acc01",
        },
    )
    (d1 / "codex_home" / "installation_id").write_text("inst-uuid-acc01\n", encoding="utf-8")

    db.create_account("acc02", "a2@example.com", "pw2", proxy_id=p2)
    db.update_account("acc02", status="codex_ready", quota_5h_used_pct=15.0, quota_weekly_used_pct=30.0)
    d2 = account_dir(settings, "acc02")
    save_codex_auth_files(
        d2,
        {
            "access_token": _jwt_in(24, "org-acc02"),
            "id_token": _jwt_in(24, "org-acc02"),
            "refresh_token": "rt2",
            "account_id": "org-acc02",
        },
    )
    (d2 / "codex_home" / "installation_id").write_text("inst-uuid-acc02\n", encoding="utf-8")
    return db


def _make_upstream_resp(status: int, chunks: list[bytes], content_type: str = "text/event-stream") -> UpstreamResponse:
    async def _gen():
        for c in chunks:
            yield c

    return UpstreamResponse(
        status_code=status,
        headers={"content-type": content_type},
        chunks=_gen(),
    )


def test_codex_config_apply_backup_and_clean_revert(tmp_path):
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)
    orig = (
        'model = "gpt-5.4"\n'
        'model_provider = "openai"\n\n'
        "[mcp_servers.mytool]\n"
        'command = "node"\n'
    )
    (codex_dir / "config.toml").write_text(orig, encoding="utf-8")

    st = apply_gateway_to_codex_config(18089, codex_dir=codex_dir)
    assert st["applied"] is True
    assert st["port"] == 18089
    assert st["backup_exists"] is True

    applied_text = (codex_dir / "config.toml").read_text(encoding="utf-8")
    # Root keys must appear before [mcp_servers.mytool] and must NOT override chatgpt_base_url
    assert "chatgpt_base_url" not in applied_text
    assert applied_text.index('model_provider = "codex_mgr"') < applied_text.index("[mcp_servers.mytool]")
    assert 'openai_base_url = "http://127.0.0.1:18089/backend-api/codex"' in applied_text
    assert applied_text.index('openai_base_url = "http://127.0.0.1:18089/backend-api/codex"') < applied_text.index("[mcp_servers.mytool]")
    assert "[model_providers.codex_mgr]" in applied_text
    assert '# [codex-mgr-orig] model_provider = "openai"' in applied_text
    assert stat.S_IMODE(os.stat(codex_dir / "config.toml.codex-mgr.bak").st_mode) == 0o600
    assert st["needs_upgrade"] is False

    # Legacy v2.7.2-v2.9.2 config without openai_base_url must be flagged as needs_upgrade=True
    legacy_text = applied_text.replace('openai_base_url = "http://127.0.0.1:18089/backend-api/codex"\n', "")
    (codex_dir / "config.toml").write_text(legacy_text, encoding="utf-8")
    assert inspect_codex_gateway_config(codex_dir)["needs_upgrade"] is True
    apply_gateway_to_codex_config(18089, codex_dir=codex_dir)
    assert inspect_codex_gateway_config(codex_dir)["needs_upgrade"] is False

    # User edits another table while gateway is active — revert must keep user edit, restore original provider,
    # AND keep [model_providers.codex_mgr] pointing directly to chatgpt.com so existing chats do not break.
    applied_text = (codex_dir / "config.toml").read_text(encoding="utf-8")
    (codex_dir / "config.toml").write_text(applied_text + "\n[user_custom]\nfoo = 1\n", encoding="utf-8")
    rev = revert_gateway_from_codex_config(codex_dir=codex_dir)
    assert rev["applied"] is False
    assert rev["passthrough_provider"] is True
    assert rev["port"] is None
    reverted_text = (codex_dir / "config.toml").read_text(encoding="utf-8")
    assert 'model_provider = "openai"' in reverted_text
    assert "openai_base_url" not in reverted_text
    assert "[model_providers.codex_mgr]" in reverted_text
    assert 'base_url = "https://chatgpt.com/backend-api/codex"' in reverted_text
    assert "127.0.0.1" not in reverted_text
    assert "[mcp_servers.mytool]" in reverted_text
    assert "[user_custom]" in reverted_text

    # Re-applying gateway over passthrough provider works cleanly
    reapplied = apply_gateway_to_codex_config(18089, codex_dir=codex_dir)
    assert reapplied["applied"] is True
    assert reapplied["passthrough_provider"] is False
    assert reapplied["port"] == 18089

    # Full strip with keep_passthrough_provider=False removes codex_mgr completely
    full_rev = revert_gateway_from_codex_config(codex_dir=codex_dir, keep_passthrough_provider=False)
    assert full_rev["applied"] is False
    assert full_rev["passthrough_provider"] is False
    assert "codex_mgr" not in (codex_dir / "config.toml").read_text(encoding="utf-8")


def test_sanitize_payload_and_rewrite_turn_metadata():
    payload = {
        "model": "gpt-5.4",
        "store": False,
        "previous_response_id": "resp_from_acc01",
        "prompt_cache_key": "old-cache-key",
        "input": [
            {"type": "message", "role": "user", "content": "fix bug"},
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC_FROM_A", "summary": []},
            {"type": "compaction", "id": "cmp_1", "encrypted_content": "CMP_FROM_A"},
            {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
        ],
    }
    clean, stats = sanitize_responses_payload(
        payload,
        mapped_cache_key="new-cache-b",
        strip_all_encrypted=True,
        foreign_hashes=set(),
        foreign_item_ids=set(),
    )
    assert "previous_response_id" not in clean
    assert clean["prompt_cache_key"] == "new-cache-b"
    assert stats["stripped_reasoning_encrypted"] == 1
    assert stats["stripped_compaction"] == 1
    assert [it["type"] for it in clean["input"]] == ["message", "function_call", "function_call_output"]

    hdrs = build_upstream_headers(
        {
            "authorization": "Bearer old",
            "chatgpt-account-id": "org-old",
            "x-codex-turn-state": "stale-turn-state-A",
            "session-id": "sess-orig",
            "thread-id": "sess-orig",
            "x-codex-window-id": "sess-orig:0",
            "x-codex-turn-metadata": json.dumps(
                {
                    "installation_id": "inst-old",
                    "session_id": "sess-orig",
                    "thread_id": "sess-orig",
                    "window_id": "sess-orig:0",
                }
            ),
        },
        access_token="tok-new",
        account_id="org-acc02",
        installation_id="inst-uuid-acc02",
        mapped_session_id="mapped-sess-b",
        mapped_thread_id="mapped-thread-b",
        switched=True,
    )
    assert hdrs["Authorization"] == "Bearer tok-new"
    assert hdrs["ChatGPT-Account-Id"] == "org-acc02"
    assert "x-codex-turn-state" not in {k.lower() for k in hdrs}
    meta = json.loads(hdrs["x-codex-turn-metadata"])
    assert meta["installation_id"] == "inst-uuid-acc02"
    assert meta["session_id"] == "mapped-sess-b"
    assert meta["window_id"] == "mapped-sess-b:0"


def test_gateway_sticky_429_failover_and_foreign_encrypted_persistence(tmp_path):
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    calls: list[dict[str, Any]] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        parsed = json.loads(body.decode("utf-8")) if body else None
        calls.append({"url": url, "proxy": proxy_url, "headers": headers, "body": parsed})
        # Call 1 (acc01): 200 OK
        if len(calls) == 1:
            return _make_upstream_resp(
                200,
                [
                    b'data: {"type":"response.created","response":{"id":"r1"}}\n\n',
                    b'data: {"type":"response.output_text.delta","delta":"hello from A"}\n\n',
                    b'data: {"type":"response.completed","response":{"id":"r1"}}\n\n',
                ],
            )
        # Call 2 (still sticky acc01): 429 quota exhausted -> trigger seamless failover to acc02!
        if len(calls) == 2:
            return _make_upstream_resp(
                429,
                [b'{"error":{"code":"usage_limit_reached","message":"5h limit reached"}}'],
                content_type="application/json",
            )
        # Call 3 (failover to acc02) & Call 4 (next turn on acc02): 200 OK
        return _make_upstream_resp(
            200,
            [
                b'data: {"type":"response.output_text.delta","delta":"seamless from B"}\n\n',
                b'data: {"type":"response.completed","response":{"id":"r2"}}\n\n',
            ],
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    base_headers = {
        "session-id": "chat-1",
        "thread-id": "chat-1",
        "x-codex-turn-state": "state-A",
        "x-codex-turn-metadata": json.dumps({"installation_id": "orig-inst", "session_id": "chat-1"}),
    }

    # Turn 1: lands on acc01 via proxy 10.0.0.1
    r1 = client.post(
        "/backend-api/codex/responses",
        headers=base_headers,
        json={"model": "gpt-5.4", "store": False, "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-codexmgr-account"] == "acc01"
    assert "hello from A" in r1.text
    assert calls[0]["proxy"] == "http://u1:pw1@10.0.0.1:8001"
    assert json.loads(calls[0]["headers"]["x-codex-turn-metadata"])["installation_id"] == "inst-uuid-acc01"

    # Turn 2: includes encrypted_content from A -> acc01 returns 429 -> seamless retry on acc02!
    r2 = client.post(
        "/backend-api/codex/responses",
        headers=base_headers,
        json={
            "model": "gpt-5.4",
            "store": False,
            "input": [
                {"type": "message", "role": "user", "content": "hi"},
                {"type": "reasoning", "id": "rs_A", "encrypted_content": "SECRET_A_BLOB", "summary": []},
                {"type": "message", "role": "user", "content": "continue"},
            ],
        },
    )
    assert r2.status_code == 200
    assert r2.headers["x-codexmgr-account"] == "acc02"
    assert "seamless from B" in r2.text
    assert len(calls) == 3
    # Call 3 went strictly through acc02's proxy & installation_id with zero A encrypted_content
    assert calls[2]["proxy"] == "http://u2:pw2@10.0.0.2:8002"
    assert calls[2]["headers"]["ChatGPT-Account-Id"] == "org-acc02"
    assert json.loads(calls[2]["headers"]["x-codex-turn-metadata"])["installation_id"] == "inst-uuid-acc02"
    assert all(it.get("encrypted_content") != "SECRET_A_BLOB" for it in calls[2]["body"]["input"])
    assert db.get_account("acc01")["quota_5h_used_pct"] == 100.0

    # Turn 3 on acc02: client replays old SECRET_A_BLOB + new SECRET_B_BLOB
    # Gateway must strip SECRET_A_BLOB but preserve SECRET_B_BLOB!
    r3 = client.post(
        "/backend-api/codex/responses",
        headers={**base_headers, "x-codex-turn-state": "state-B"},
        json={
            "model": "gpt-5.4",
            "store": False,
            "input": [
                {"type": "reasoning", "id": "rs_A", "encrypted_content": "SECRET_A_BLOB", "summary": []},
                {"type": "reasoning", "id": "rs_B", "encrypted_content": "SECRET_B_BLOB", "summary": [{"text": "ok"}]},
                {"type": "message", "role": "user", "content": "step 3"},
            ],
        },
    )
    assert r3.status_code == 200
    assert r3.headers["x-codexmgr-account"] == "acc02"
    sent_enc = [it.get("encrypted_content") for it in calls[3]["body"]["input"] if "encrypted_content" in it]
    assert sent_enc == ["SECRET_B_BLOB"]
    # Turn 3 stayed on acc02, so x-codex-turn-state from B is preserved
    assert calls[3]["headers"]["x-codex-turn-state"] == "state-B"


def test_gateway_sse_capacity_overload_triggers_circuit_breaker_and_failover(tmp_path):
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    proxies_seen: list[str] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        proxies_seen.append(proxy_url)
        if len(proxies_seen) == 1:
            return _make_upstream_resp(
                200,
                [
                    b'data: {"type":"response.failed","response":{"error":{"code":"server_is_overloaded","message":"Selected model is at capacity"}}}\n\n'
                ],
            )
        return _make_upstream_resp(
            200,
            [
                b'data: {"type":"response.output_text.delta","delta":"rescued by acc02"}\n\n',
                b'data: {"type":"response.completed","response":{"id":"r_ok"}}\n\n',
            ],
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    r = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-cap"},
        json={"model": "gpt-6.3-astra", "store": False, "input": [{"type": "message", "role": "user", "content": "go"}]},
    )
    assert r.status_code == 200
    assert r.headers["x-codexmgr-account"] == "acc02"
    assert "rescued by acc02" in r.text
    assert proxies_seen == ["http://u1:pw1@10.0.0.1:8001", "http://u2:pw2@10.0.0.2:8002"]

    # Circuit breaker must have immediately jailed acc01 with cooldown
    acc1 = db.get_account("acc01")
    assert acc1["status"] == "jailed_403"
    assert acc1["cooldown_until"] is not None
    assert engine.status()["stats"]["circuit_breaks"] == 1

    # Analytics events are dropped locally (no upstream hit)
    prev_len = len(proxies_seen)
    ra = client.post("/backend-api/codex/analytics-events/events", json={"events": []})
    assert ra.status_code == 202
    assert len(proxies_seen) == prev_len


def test_web_api_gateway_apply_and_revert_endpoints(tmp_path):
    settings = _make_settings(tmp_path)
    _seed_two_accounts(settings)
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)
    (codex_dir / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")

    app = create_app(
        settings=settings,
        codex_dir=codex_dir,
        enable_router=False,
        enable_gateway=False,
        enable_scheduler=False,
    )
    with TestClient(app) as client:
        st0 = client.get("/api/gateway/status").json()
        assert st0["ok"] is True
        assert st0["gateway"]["codex_config"]["applied"] is False

        ap = client.post("/api/gateway/apply-config").json()
        assert ap["ok"] is True
        assert ap["codex_config"]["applied"] is True
        assert inspect_codex_gateway_config(codex_dir)["applied"] is True

        rv = client.post("/api/gateway/revert-config", json={"disable_gateway": True}).json()
        assert rv["ok"] is True
        assert rv["codex_config"]["applied"] is False
        assert inspect_codex_gateway_config(codex_dir)["applied"] is False


def test_gateway_service_requests_match_signed_in_account_and_unlock_usage(tmp_path):
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    # acc01 has 15% 5h, acc02 has 25% 5h (and window is signed into org-acc02)
    store = SettingsStore(settings.resolved_app_settings_path())
    store.update(active_alias="acc02")
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    seen: list[tuple[str, str, str]] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        seen.append((url, proxy_url, headers.get("ChatGPT-Account-Id", "")))
        if "wham/accounts/check" in url:
            return _make_upstream_resp(200, [b'{"accounts":{"org-acc02":{"ok":true}}}'], content_type="application/json")
        if "wham/usage" in url:
            return _make_upstream_resp(
                200,
                [
                    b'{"plan_type":"plus","rate_limit":{"allowed":false,"limit_reached":true,"primary_window":{"used_percent":100},"secondary_window":{"used_percent":30}}}'
                ],
                content_type="application/json",
            )
        return _make_upstream_resp(200, [b'{"ok":true}'], content_type="application/json")

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    # Service request for org-acc02 MUST hit acc02 (not acc01 with lower quota) and MUST NOT create sticky session
    r_chk = client.get("/backend-api/wham/accounts/check", headers={"ChatGPT-Account-Id": "org-acc02"})
    assert r_chk.status_code == 200
    assert r_chk.headers["x-codexmgr-account"] == "acc02"
    assert seen[0][1] == "http://u2:pw2@10.0.0.2:8002"
    assert seen[0][2] == "org-acc02"
    assert engine.status()["sticky_sessions"] == []

    # Usage endpoint on exhausted acc02 still returns allowed=true while acc01 has spare quota
    r_use = client.get("/backend-api/wham/usage", headers={"ChatGPT-Account-Id": "org-acc02"})
    assert r_use.status_code == 200
    body_use = r_use.json()
    assert body_use["rate_limit"]["allowed"] is True
    assert body_use["rate_limit"]["limit_reached"] is False
    assert db.get_account("acc02")["quota_5h_used_pct"] == 100.0
    assert len(engine.status()["recent_requests"]) == 2


def test_gateway_respects_auto_switch_enabled_pool(tmp_path):
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    # acc01 has lower quota (15%) than acc02 (25%), so normally acc01 is chosen first.
    # Disable acc01 from the auto-switch pool -> gateway MUST route chats only to acc02.
    db.update_account("acc01", auto_switch_enabled=0)

    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    seen_proxies: list[str] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        seen_proxies.append(proxy_url)
        return _make_upstream_resp(200, [b'data: {"type":"response.completed"}\n\n'])

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    st = engine.status()
    assert st["healthy_candidates"] == 1
    assert st["candidate_aliases"] == ["acc02"]
    assert st["pool_selected_count"] == 1
    assert st["pool_total_count"] == 2

    client = TestClient(create_gateway_app(engine))
    r1 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-pool-1"},
        json={"model": "gpt-5.4", "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-codexmgr-account"] == "acc02"
    assert seen_proxies == ["http://u2:pw2@10.0.0.2:8002"]

    # Now re-enable acc01 and disable acc02 -> existing sticky chat seamlessly moves to acc01
    db.update_account("acc01", auto_switch_enabled=1)
    db.update_account("acc02", auto_switch_enabled=0)
    r2 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-pool-1"},
        json={"model": "gpt-5.4", "input": [{"type": "message", "role": "user", "content": "next"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-codexmgr-account"] == "acc01"
    assert seen_proxies[-1] == "http://u1:pw1@10.0.0.1:8001"

    # Disable all accounts -> chat fails closed with 503, while service request for signed-in acc02 still works
    db.set_auto_switch_pool(enabled=False)
    r3 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-pool-1"},
        json={"model": "gpt-5.4", "input": [{"type": "message", "role": "user", "content": "none"}]},
    )
    assert r3.status_code == 503

    r_svc = client.get("/backend-api/wham/accounts/check", headers={"ChatGPT-Account-Id": "org-acc02"})
    assert r_svc.status_code == 200
    assert r_svc.headers["x-codexmgr-account"] == "acc02"


def test_gateway_post_jail_second_priority_and_circuit_breaker_marks_post_jail(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    # acc01 is post_jail ("fragile") with 0% quota and user manually enabled auto_switch_enabled=1
    # acc02 is healthy (post_jail=0) with 90% quota (above new_chat 85% but below failover 98%)
    db.update_account("acc01", quota_5h_used_pct=0.0, quota_weekly_used_pct=0.0, post_jail=1, auto_switch_enabled=1)
    db.update_account("acc02", quota_5h_used_pct=90.0, quota_weekly_used_pct=10.0, post_jail=0, auto_switch_enabled=1)

    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    calls: list[str] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        calls.append(proxy_url)
        if proxy_url == "http://u2:pw2@10.0.0.2:8002" and len(calls) == 2:
            return _make_upstream_resp(
                200,
                [b'data: {"type":"error","error":{"code":"server_is_overloaded","message":"Selected model is at capacity"}}\n\n'],
            )
        return _make_upstream_resp(200, [b'data: {"type":"response.completed"}\n\n'])

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    # 1. Healthy acc02 (90%) MUST be chosen over post_jail acc01 (0%) — strictly 2nd priority!
    r1 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-prio-1"},
        json={"model": "gpt-5.4", "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-codexmgr-account"] == "acc02"

    # 2. When acc02 hits capacity overload -> circuit breaker marks acc02 jailed_403 + post_jail=1 + auto_switch_enabled=0
    # and seamlessly fails over to post_jail acc01 (now the only remaining candidate)
    r2 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-prio-1"},
        json={"model": "gpt-5.4", "input": [{"type": "message", "role": "user", "content": "next"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-codexmgr-account"] == "acc01"

    acc02_after = db.get_account("acc02")
    assert acc02_after is not None
    assert acc02_after["status"] == "jailed_403"
    assert int(acc02_after["post_jail"]) == 1
    assert int(acc02_after["auto_switch_enabled"]) == 0


def test_gateway_protects_window_account_and_caps_at_reserve(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    # acc01 is the window account (active_alias) with 0% usage!
    # acc02 is another pool account with 40% usage.
    # Window protection MUST prefer acc02 even though acc01 has lower quota.
    db.update_account("acc01", quota_5h_used_pct=0.0, quota_weekly_used_pct=0.0)
    db.update_account("acc02", quota_5h_used_pct=40.0, quota_weekly_used_pct=10.0)

    store = SettingsStore(settings.resolved_app_settings_path())
    store.update(active_alias="acc01", gateway_failover_threshold_pct=99)
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        return _make_upstream_resp(
            200,
            [
                b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n',
                b'data: {"type":"response.completed","response":{"id":"r1"}}\n\n',
            ],
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    # 1. Must pick non-window acc02 (40%) instead of window acc01 (0%)
    r1 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-win-1"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-codexmgr-account"] == "acc02"

    # 2. If acc02 is exhausted (100%) and window acc01 is below 95% (e.g. 50%), fall back to acc01
    db.update_account("acc02", quota_5h_used_pct=100.0)
    db.update_account("acc01", quota_5h_used_pct=50.0)
    r2 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-win-1"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "next"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-codexmgr-account"] == "acc01"

    # 3. Even if acc02 resets (0%), the existing live sticky chat on acc01 (50%) MUST stay pinned (no premature jump!)
    # while a brand-new chat routes to non-window acc02.
    db.update_account("acc02", quota_5h_used_pct=0.0)
    r3 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-win-1"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "stay"}]},
    )
    assert r3.status_code == 200
    assert r3.headers["x-codexmgr-account"] == "acc01"

    r3_new = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-win-new"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "new"}]},
    )
    assert r3_new.status_code == 200
    assert r3_new.headers["x-codexmgr-account"] == "acc02"

    # 3b. Once window acc01 reaches 95%, live chat switches to acc02!
    db.update_account("acc01", quota_5h_used_pct=95.0)
    r3_switch = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-win-1"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "over95"}]},
    )
    assert r3_switch.status_code == 200
    assert r3_switch.headers["x-codexmgr-account"] == "acc02"

    # 4. If acc02 is exhausted again and window acc01 is at 95% reserve cap -> STOP with 429 (NOT 503 reconnect loop!)
    db.update_account("acc02", quota_5h_used_pct=100.0)
    db.update_account("acc01", quota_5h_used_pct=95.0)
    r4 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-win-1"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "cap"}]},
    )
    assert r4.status_code == 429
    assert r4.json()["error"]["code"] == "usage_limit_reached"

    # 5. Status reports window_account locked_by_quota when window hits 100% while another healthy account exists
    db.update_account("acc01", quota_5h_used_pct=100.0)
    db.update_account("acc02", quota_5h_used_pct=5.0)
    st = engine.status()
    assert st["window_account"]["alias"] == "acc01"
    assert st["window_account"]["locked_by_quota"] is True
    assert st["window_account"]["suggested_alias"] == "acc02"


def test_gateway_sse_without_content_type_header_still_streams_and_fails_over(tmp_path: Path) -> None:
    """Real OpenAI responses sometimes omit Content-Type; stream=true MUST still parse SSE errors & stream."""
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    calls = 0

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Missing content-type header + HTTP 200 SSE usage_limit_reached error!
            async def _err_gen():
                yield b'data: {"type":"response.failed","response":{"error":{"code":"usage_limit_reached","message":"5h limit"}}}\n\n'

            return UpstreamResponse(status_code=200, headers={}, chunks=_err_gen())

        async def _ok_gen():
            yield b'data: {"type":"response.output_text.delta","delta":"streamed ok"}\n\n'
            yield b'data: {"type":"response.completed","response":{"id":"r_ok"}}\n\n'

        return UpstreamResponse(
            status_code=200,
            headers={
                "date": "Fri, 18 Dec 2026 11:00:00 GMT",
                "server": "cloudflare",
                "x-codex-primary-used-percent": "99",
                "x-codex-secondary-used-percent": "33",
                "x-codex-primary-reset-at": "1797558845",
            },
            chunks=_ok_gen(),
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    r = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-no-ct"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200
    assert calls == 2
    assert r.headers["x-codexmgr-account"] == "acc02"
    assert "text/event-stream" in r.headers.get("content-type", "").lower()
    assert "streamed ok" in r.text
    # Live quota headers from response MUST immediately update vault.db for acc02!
    acc02_row = db.get_account("acc02")
    assert acc02_row["quota_5h_used_pct"] == 99.0
    assert acc02_row["quota_weekly_used_pct"] == 33.0
    assert engine.status()["recent_requests"][0]["kind"] == "responses_sse"


def test_gateway_masks_exhausted_response_quota_headers_when_pool_has_spare(tmp_path: Path) -> None:
    """Do not forward 100% x-codex-primary-used-percent to app-server when another pool account is free."""
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    db.update_account("acc01", quota_5h_used_pct=20.0, quota_weekly_used_pct=15.0)
    db.update_account("acc02", quota_5h_used_pct=10.0, quota_weekly_used_pct=25.0)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        async def _gen():
            yield b'data: {"type":"response.output_text.delta","delta":"done"}\n\n'
            yield b'data: {"type":"response.completed","response":{"id":"r_100"}}\n\n'

        return UpstreamResponse(
            status_code=200,
            headers={
                "content-type": "text/event-stream",
                "x-codex-primary-used-percent": "100",
                "x-codex-secondary-used-percent": "40",
            },
            chunks=_gen(),
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    r = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "chat-hdr-mask"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200
    assert r.headers["x-codexmgr-account"] == "acc01"
    # DB gets the true 100% for acc01
    assert db.get_account("acc01")["quota_5h_used_pct"] == 100.0
    # Client receives masked pool quota (acc02's 10%) so ChatGPT.app does NOT lock input
    assert int(float(r.headers["x-codex-primary-used-percent"])) == 10


def test_gateway_websocket_bridge_routes_old_openai_threads_with_failover_and_incremental_input(tmp_path: Path) -> None:
    """Old Codex threads (provider=openai) connect via WebSocket to /backend-api/codex/responses."""
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    # acc01 is window account (0%), acc02 is non-window (20%) -> WS MUST prefer acc02!
    db.update_account("acc01", quota_5h_used_pct=0.0, quota_weekly_used_pct=0.0)
    db.update_account("acc02", quota_5h_used_pct=20.0, quota_weekly_used_pct=10.0)
    store = SettingsStore(settings.resolved_app_settings_path())
    store.update(active_alias="acc01")
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    upstream_calls: list[dict[str, Any]] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        parsed = json.loads(body.decode("utf-8")) if body else None
        upstream_calls.append({"method": method, "url": url, "proxy": proxy_url, "headers": headers, "body": parsed})
        # First turn on acc02 -> 200 OK SSE + live quota header update
        if len(upstream_calls) == 1:
            async def _gen1():
                yield b'data: {"type":"response.created","response":{"id":"resp_a"}}\n\n'
                yield b'data: {"type":"response.output_text.delta","delta":"hello ws"}\n\n'
                yield b'data: {"type":"response.output_item.done","item":{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"output_text","text":"hello ws"}]}}\n\n'
                yield b'data: {"type":"response.completed","response":{"id":"resp_a","output":[{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"output_text","text":"hello ws"}]}]}}\n\n'

            return UpstreamResponse(
                status_code=200,
                headers={
                    "content-type": "text/event-stream",
                    "x-codex-primary-used-percent": "25",
                    "x-codex-secondary-used-percent": "12",
                },
                chunks=_gen1(),
            )
        # Second turn: acc02 hits 429 -> must failover seamlessly to acc01 (window reserve < 85%)
        if len(upstream_calls) == 2:
            return _make_upstream_resp(
                429,
                [b'{"error":{"code":"usage_limit_reached","message":"5h limit"}}'],
                content_type="application/json",
            )

        async def _gen3():
            yield b'data: {"type":"response.created","response":{"id":"resp_b"}}\n\n'
            yield b'data: {"type":"response.output_text.delta","delta":"rescued ws"}\n\n'
            yield b'data: {"type":"response.completed","response":{"id":"resp_b","output":[]}}\n\n'

        return UpstreamResponse(
            status_code=200,
            headers={"content-type": "text/event-stream"},
            chunks=_gen3(),
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    ws_headers = {
        "session-id": "old-thread-1",
        "thread-id": "old-thread-1",
        "openai-beta": "responses_websockets=2026-02-06",
    }

    with client.websocket_connect("/backend-api/codex/responses", headers=ws_headers) as ws:
        # 1. Prewarm (generate: false) must be answered locally with 0 upstream calls
        ws.send_json(
            {
                "type": "response.create",
                "model": "gpt-6.3-astra",
                "generate": False,
                "input": [{"type": "message", "role": "developer", "content": "sys"}],
            }
        )
        ev_pw1 = ws.receive_json()
        ev_pw2 = ws.receive_json()
        assert ev_pw1["type"] == "response.created"
        assert ev_pw2["type"] == "response.completed"
        prewarm_id = ev_pw2["response"]["id"]
        assert len(upstream_calls) == 0

        # 2. First real turn referencing prewarm_id (incremental input) -> stitched with sys + user
        ws.send_json(
            {
                "type": "response.create",
                "model": "gpt-6.3-astra",
                "previous_response_id": prewarm_id,
                "input": [{"type": "message", "role": "user", "content": "first"}],
                "client_metadata": {
                    "x-codex-turn-metadata": json.dumps({"installation_id": "orig-inst", "session_id": "old-thread-1"}),
                },
            }
        )
        evs_t1 = []
        while True:
            e = ws.receive_json()
            evs_t1.append(e)
            if e.get("type") in ("response.completed", "response.failed", "error"):
                break
        assert any(e.get("delta") == "hello ws" for e in evs_t1)
        assert len(upstream_calls) == 1
        assert upstream_calls[0]["proxy"] == "http://u2:pw2@10.0.0.2:8002"
        assert "type" not in upstream_calls[0]["body"]
        assert "client_metadata" not in upstream_calls[0]["body"]
        assert "previous_response_id" not in upstream_calls[0]["body"]
        assert len(upstream_calls[0]["body"]["input"]) == 2
        assert "openai-beta" not in {k.lower() for k in upstream_calls[0]["headers"]}
        assert json.loads(upstream_calls[0]["headers"]["x-codex-turn-metadata"])["installation_id"] == "inst-uuid-acc02"
        assert db.get_account("acc02")["quota_5h_used_pct"] == 25.0

        # 3. Second turn with previous_response_id=resp_a -> acc02 gets 429 -> seamless failover to acc01!
        ws.send_json(
            {
                "type": "response.create",
                "model": "gpt-6.3-astra",
                "previous_response_id": "resp_a",
                "input": [{"type": "message", "role": "user", "content": "second"}],
            }
        )
        evs_t2 = []
        while True:
            e = ws.receive_json()
            evs_t2.append(e)
            if e.get("type") in ("response.completed", "response.failed", "error"):
                break
        assert any(e.get("delta") == "rescued ws" for e in evs_t2)
        assert len(upstream_calls) == 3
        assert upstream_calls[2]["proxy"] == "http://u1:pw1@10.0.0.1:8001"
        # Full stitched context: developer + user("first") + assistant("hello ws") + user("second")
        assert len(upstream_calls[2]["body"]["input"]) == 4

    st = engine.status()
    assert st["stats"]["responses_requests"] == 2
    assert st["stats"]["failovers"] == 1
    assert st["recent_requests"][0]["kind"] == "responses_ws"


def test_gateway_pack_to_threshold_and_elapsed_reset_at_recovery(tmp_path: Path) -> None:
    """New chats finish a started account (< new_chat_threshold) before touching a fresh 0% account,
    and an elapsed quota_5h_reset_at immediately unlocks a 100% account without waiting for background checks."""
    from datetime import datetime, timedelta, timezone

    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    db.update_account("acc01", quota_5h_used_pct=40.0, quota_weekly_used_pct=10.0)
    db.update_account("acc02", quota_5h_used_pct=0.0, quota_weekly_used_pct=0.0)
    store = SettingsStore(settings.resolved_app_settings_path())
    store.update(gateway_new_chat_threshold_pct=80, gateway_failover_threshold_pct=97)
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        return _make_upstream_resp(200, [b'data: {"type":"response.completed","response":{"id":"r1"}}\n\n'])

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    # 1. Started acc01 (40% < 80%) MUST be chosen before clean acc02 (0%)
    r1 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "pack-chat-1"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["x-codexmgr-account"] == "acc01"

    # 2. Once acc01 reaches 80% (new_chat_threshold), a NEW chat moves to clean acc02 (0%)
    db.update_account("acc01", quota_5h_used_pct=80.0)
    r2 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "pack-chat-2"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi2"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-codexmgr-account"] == "acc02"

    # 3. If both show 100% in DB, but acc01's quota_5h_reset_at is already in the past -> acc01 is treated as 0% immediately!
    past_iso = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    db.update_account("acc01", quota_5h_used_pct=100.0, quota_5h_reset_at=past_iso)
    db.update_account("acc02", quota_5h_used_pct=100.0, quota_5h_reset_at=future_iso)
    r3 = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "pack-chat-3"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi3"}]},
    )
    assert r3.status_code == 200
    assert r3.headers["x-codexmgr-account"] == "acc01"


def test_gateway_tracks_prompt_cache_hit_and_tokens_on_sse(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        completed_ev = {
            "type": "response.completed",
            "response": {
                "id": "resp_cache_1",
                "status": "completed",
                "usage": {
                    "input_tokens": 10000,
                    "input_tokens_details": {"cached_tokens": 8000},
                    "output_tokens": 250,
                    "output_tokens_details": {"reasoning_tokens": 90},
                },
            },
        }
        chunks = [
            b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n',
            f"data: {json.dumps(completed_ev)}\n\n".encode("utf-8"),
        ]
        return _make_upstream_resp(200, chunks)

    engine = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))

    r = client.post(
        "/backend-api/codex/responses",
        headers={"session-id": "cache-chat-1"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200
    assert "response.completed" in r.text

    st = engine.status()
    cs = st["cache_stats"]
    assert cs["input_tokens"] == 10000
    assert cs["cached_input_tokens"] == 8000
    assert cs["uncached_input_tokens"] == 2000
    assert cs["output_tokens"] == 250
    assert cs["reasoning_tokens"] == 90
    assert cs["responses"] == 1
    assert cs["cache_hit_pct"] == 80.0
    assert st["recent_requests"][0]["cache_hit_pct"] == 80.0


def test_gateway_sticky_sessions_persist_across_engine_restart(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    db.update_account("acc01", quota_5h_used_pct=10.0, quota_weekly_used_pct=10.0)
    db.update_account("acc02", quota_5h_used_pct=20.0, quota_weekly_used_pct=10.0)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    seen_keys: list[tuple[str, str]] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        payload = json.loads(body.decode("utf-8"))
        seen_keys.append((proxy_url, payload.get("prompt_cache_key", "")))
        return _make_upstream_resp(200, [b'data: {"type":"response.completed","response":{"id":"r1"}}\n\n'])

    engine1 = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client1 = TestClient(create_gateway_app(engine1))
    r1 = client1.post(
        "/backend-api/codex/responses",
        headers={"session-id": "persist-chat-42"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "turn1"}]},
    )
    assert r1.status_code == 200
    first_alias = r1.headers["x-codexmgr-account"]
    assert first_alias == "acc02"  # pack-to-threshold picks started acc02 (20% > 10%)

    # Simulate app restart with a brand new engine instance; even if acc01 is now preferred for new chats,
    # the persisted sticky session must stay pinned to acc02 with the exact same prompt_cache_key!
    db.update_account("acc01", quota_5h_used_pct=50.0)
    engine2 = CodexGatewayEngine(settings, db, store, codex_dir=codex_dir, upstream_stream_fn=fake_upstream)
    client2 = TestClient(create_gateway_app(engine2))
    r2 = client2.post(
        "/backend-api/codex/responses",
        headers={"session-id": "persist-chat-42"},
        json={"model": "gpt-6.3-astra", "stream": True, "input": [{"type": "message", "role": "user", "content": "turn2"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["x-codexmgr-account"] == first_alias
    assert seen_keys[0] == seen_keys[1]


def test_gateway_native_websocket_passthrough_prewarm_and_failover(tmp_path: Path) -> None:
    from codex_mgr.gateway import UpstreamWebSocket

    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    db.update_account("acc01", quota_5h_used_pct=20.0, quota_weekly_used_pct=10.0)
    db.update_account("acc02", quota_5h_used_pct=0.0, quota_weekly_used_pct=0.0)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    ws_calls: list[dict[str, Any]] = []
    sent_frames: list[tuple[str, dict[str, Any]]] = []

    async def fake_ws_connect(url, headers, proxy_url, timeout):
        assert url.startswith("wss://chatgpt.com/")
        ws_calls.append({"url": url, "proxy": proxy_url, "auth": headers.get("Authorization", "")})
        queue: list[str] = []

        async def _send_text(text: str) -> None:
            frame = json.loads(text)
            sent_frames.append((proxy_url, frame))
            if frame.get("generate") is False:
                queue.extend(
                    [
                        json.dumps({"type": "response.created", "response": {"id": "resp_pre_1", "status": "in_progress", "output": []}}),
                        json.dumps({"type": "response.completed", "response": {"id": "resp_pre_1", "status": "completed", "output": []}}),
                    ]
                )
            elif ":8001" in proxy_url and len([f for p, f in sent_frames if ":8001" in p and f.get("generate") is not False]) == 1:
                queue.extend(
                    [
                        json.dumps({"type": "response.output_text.delta", "delta": "hi-from-acc01"}),
                        json.dumps(
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": "resp_turn_1",
                                    "status": "completed",
                                    "output": [{"type": "message", "role": "assistant", "content": "hi-from-acc01"}],
                                    "usage": {
                                        "input_tokens": 5000,
                                        "input_tokens_details": {"cached_tokens": 4500},
                                        "output_tokens": 100,
                                    },
                                },
                            }
                        ),
                    ]
                )
            elif ":8001" in proxy_url:
                # Second real turn on acc01 hits quota error -> triggers failover to acc02!
                queue.append(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "usage_limit_reached", "message": "Usage limit reached"},
                        }
                    )
                )
            else:
                queue.extend(
                    [
                        json.dumps({"type": "response.output_text.delta", "delta": "failover-acc02"}),
                        json.dumps(
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": "resp_turn_2",
                                    "status": "completed",
                                    "output": [{"type": "message", "role": "assistant", "content": "failover-acc02"}],
                                    "usage": {
                                        "input_tokens": 6000,
                                        "input_tokens_details": {"cached_tokens": 0},
                                        "output_tokens": 80,
                                    },
                                },
                            }
                        ),
                    ]
                )

        async def _recv_text() -> str | None:
            return queue.pop(0) if queue else None

        return UpstreamWebSocket(send_text_fn=_send_text, recv_text_fn=_recv_text)

    engine = CodexGatewayEngine(
        settings,
        db,
        store,
        codex_dir=codex_dir,
        upstream_ws_connect_fn=fake_ws_connect,
    )
    client = TestClient(create_gateway_app(engine))

    with client.websocket_connect("/backend-api/codex/responses", headers={"session-id": "native-ws-chat"}) as ws:
        # 1. Native prewarm goes directly to upstream WS on acc01
        ws.send_text(
            json.dumps(
                {
                    "type": "response.create",
                    "generate": False,
                    "model": "gpt-6.3-astra",
                    "input": [{"type": "message", "role": "system", "content": "sys"}],
                }
            )
        )
        ev1 = json.loads(ws.receive_text())
        ev2 = json.loads(ws.receive_text())
        assert ev1["type"] == "response.created"
        assert ev2["response"]["id"] == "resp_pre_1"

        # 2. First turn on acc01 preserves previous_response_id="resp_pre_1" and incremental input!
        ws.send_text(
            json.dumps(
                {
                    "type": "response.create",
                    "model": "gpt-6.3-astra",
                    "previous_response_id": "resp_pre_1",
                    "input": [{"type": "message", "role": "user", "content": "hello"}],
                }
            )
        )
        d1 = json.loads(ws.receive_text())
        c1 = json.loads(ws.receive_text())
        assert d1["delta"] == "hi-from-acc01"
        assert c1["response"]["id"] == "resp_turn_1"

        # 3. Second turn hits quota on acc01 -> fails over cleanly to acc02 with stitched full_input & no foreign prev_id!
        ws.send_text(
            json.dumps(
                {
                    "type": "response.create",
                    "model": "gpt-6.3-astra",
                    "previous_response_id": "resp_turn_1",
                    "input": [{"type": "message", "role": "user", "content": "next"}],
                }
            )
        )
        d2 = json.loads(ws.receive_text())
        c2 = json.loads(ws.receive_text())
        assert d2["delta"] == "failover-acc02"
        assert c2["response"]["id"] == "resp_turn_2"

    # Verify native WS reuse on acc01 (only 1 connection for prewarm + turn1 + turn2 attempt) + 1 connection on acc02
    assert len(ws_calls) == 2
    assert ":8001" in ws_calls[0]["proxy"]
    assert ":8002" in ws_calls[1]["proxy"]

    # Turn 1 on acc01 kept previous_response_id and incremental input
    acc01_turn1 = sent_frames[1][1]
    assert acc01_turn1["previous_response_id"] == "resp_pre_1"
    assert len(acc01_turn1["input"]) == 1

    # Failover turn on acc02 stripped foreign previous_response_id and sent stitched full_input (sys + hello + assistant + next)
    acc02_turn = sent_frames[-1][1]
    assert "previous_response_id" not in acc02_turn
    assert len(acc02_turn["input"]) == 4

    st = engine.status()
    assert st["cache_stats"]["ws_native_turns"] == 2
    assert st["cache_stats"]["ws_fallback_turns"] == 0
    assert st["cache_stats"]["input_tokens"] == 11000
    assert st["cache_stats"]["cached_input_tokens"] == 4500
    assert st["stats"]["failovers"] == 1


def test_gateway_failover_traverses_more_than_three_accounts(tmp_path):
    """When 3+ accounts in the pool return 401/429, gateway must keep failing over to the 4th healthy account."""
    settings = _make_settings(tmp_path)
    db = VaultDB(settings.db_path)
    db.init_schema()
    for idx in range(1, 5):
        alias = f"acc0{idx}"
        pid = db.upsert_proxy(
            f"http://u{idx}:pw{idx}@10.0.0.{idx}:800{idx}",
            f"10.0.0.{idx}",
            8000 + idx,
            f"u{idx}",
            f"pw{idx}",
            verdict="good",
            verdict_reason="ok",
        )
        db.create_account(alias, f"a{idx}@example.com", f"pw{idx}", proxy_id=pid)
        db.update_account(alias, status="codex_ready", quota_5h_used_pct=0.0, quota_weekly_used_pct=0.0)
        d = account_dir(settings, alias)
        save_codex_auth_files(
            d,
            {
                "access_token": _jwt_in(24, f"org-{alias}"),
                "id_token": _jwt_in(24, f"org-{alias}"),
                "refresh_token": f"rt-{alias}",
                "account_id": f"org-{alias}",
            },
        )
        (d / "codex_home" / "installation_id").write_text(f"inst-{alias}\n", encoding="utf-8")

    store = SettingsStore(settings.app_settings_path)
    calls: list[str] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        acc_id = headers.get("ChatGPT-Account-Id", "")
        calls.append(acc_id)
        if acc_id in ("org-acc01", "org-acc02"):
            return _make_upstream_resp(
                401,
                [b'{"error":{"code":"token_expired","message":"session expired"}}'],
                content_type="application/json",
            )
        if acc_id == "org-acc03":
            return _make_upstream_resp(
                429,
                [b'{"error":{"code":"usage_limit_reached","message":"rate limit"}}'],
                content_type="application/json",
            )
        return _make_upstream_resp(
            200,
            [b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_4"}}\n\n'],
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=tmp_path / "codex_home", upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))
    resp = client.post(
        "/backend-api/codex/responses",
        json={"model": "gpt-5.4", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi"}]},
        headers={"session_id": "sess-4-failover"},
    )
    assert resp.status_code == 200
    assert calls == ["org-acc01", "org-acc02", "org-acc03", "org-acc04"]
    assert db.get_account("acc01")["status"] == "session_expired"
    assert db.get_account("acc02")["status"] == "session_expired"
    assert db.get_account("acc04")["status"] == "codex_ready"


def test_gateway_routes_responses_compact_through_pool_with_failover(tmp_path):
    """POST /codex/responses/compact must use pool routing & failover without injecting prompt_cache_key."""
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    store = SettingsStore(settings.app_settings_path)
    # Mark acc01 as window account near reserve (96%), so compact must route to acc02 instead of hitting acc01
    store.update(active_alias="acc01")
    db.update_account("acc01", quota_5h_used_pct=96.0)
    db.update_account("acc02", quota_5h_used_pct=10.0)

    seen_bodies: list[dict[str, Any]] = []
    seen_accounts: list[str] = []

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        seen_accounts.append(headers.get("ChatGPT-Account-Id", ""))
        seen_bodies.append(json.loads(body.decode("utf-8")))
        return _make_upstream_resp(
            200,
            [b'{"id":"cmp_1","output":[{"type":"compaction","encrypted_content":"ENC"}]}'],
            content_type="application/json",
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=tmp_path / "codex_home", upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))
    resp = client.post(
        "/backend-api/codex/responses/compact",
        json={"model": "gpt-5.4", "input": [{"type": "message", "role": "user", "content": "summarize"}]},
        headers={"session_id": "sess-compact"},
    )
    assert resp.status_code == 200
    assert seen_accounts == ["org-acc02"]
    assert "prompt_cache_key" not in seen_bodies[0]


def test_gateway_sequential_drain_finishes_started_weekly_before_fresh(tmp_path):
    """When 5h windows reset to 0%, gateway drains the already-started weekly account first instead of spreading load."""
    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    # acc01 has 0% 5h / 35% weekly; acc02 has 0% 5h / 10% weekly -> must keep draining acc01 first!
    db.update_account("acc01", quota_5h_used_pct=0.0, quota_weekly_used_pct=35.0)
    db.update_account("acc02", quota_5h_used_pct=0.0, quota_weekly_used_pct=10.0)
    store = SettingsStore(settings.app_settings_path)

    async def fake_upstream(method, url, headers, body, proxy_url, timeout):
        return _make_upstream_resp(
            200,
            [b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_drain"}}\n\n'],
        )

    engine = CodexGatewayEngine(settings, db, store, codex_dir=tmp_path / "codex_home", upstream_stream_fn=fake_upstream)
    client = TestClient(create_gateway_app(engine))
    resp = client.post(
        "/backend-api/codex/responses",
        json={"model": "gpt-5.4", "stream": True, "input": [{"type": "message", "role": "user", "content": "hi"}]},
        headers={"session_id": "sess-drain-weekly"},
    )
    assert resp.status_code == 200
    assert resp.headers["x-codexmgr-account"] == "acc01"


def test_gateway_ws_response_append_converts_to_create_on_account_switch(tmp_path):
    """When an account switches mid-WS, a client `response.append` frame must be promoted to
    a full `response.create` on the new upstream WS so OpenAI never rejects it with
    `Expected a 'response.create' message as the first websocket event.`."""
    from codex_mgr.gateway import UpstreamWebSocket

    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    db.update_account("acc01", quota_5h_used_pct=20.0, quota_weekly_used_pct=10.0)
    db.update_account("acc02", quota_5h_used_pct=0.0, quota_weekly_used_pct=0.0)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    sent_frames: list[tuple[str, dict[str, Any]]] = []
    acc01_turn = 0

    async def fake_ws_connect(url, headers, proxy_url, timeout):
        queue: list[str] = []
        first_event_seen = False

        async def _send_text(text: str) -> None:
            nonlocal first_event_seen, acc01_turn
            frame = json.loads(text)
            sent_frames.append((proxy_url, frame))
            if not first_event_seen:
                first_event_seen = True
                if frame.get("type") != "response.create":
                    queue.append(
                        json.dumps(
                            {
                                "type": "error",
                                "error": {
                                    "message": "Expected a 'response.create' message as the first websocket event."
                                },
                            }
                        )
                    )
                    return

            if ":8001" in proxy_url:
                acc01_turn += 1
                if acc01_turn == 1:
                    queue.extend(
                        [
                            json.dumps({"type": "response.output_text.delta", "delta": "turn1-acc01"}),
                            json.dumps(
                                {
                                    "type": "response.completed",
                                    "response": {
                                        "id": "resp_1",
                                        "status": "completed",
                                        "output": [{"type": "message", "role": "assistant", "content": "turn1-acc01"}],
                                    },
                                }
                            ),
                        ]
                    )
                elif acc01_turn == 2:
                    queue.extend(
                        [
                            json.dumps({"type": "response.output_text.delta", "delta": "turn2-append-acc01"}),
                            json.dumps(
                                {
                                    "type": "response.completed",
                                    "response": {
                                        "id": "resp_2",
                                        "status": "completed",
                                        "output": [{"type": "message", "role": "assistant", "content": "turn2-append-acc01"}],
                                    },
                                }
                            ),
                        ]
                    )
                else:
                    queue.append(
                        json.dumps(
                            {
                                "type": "error",
                                "error": {"code": "usage_limit_reached", "message": "Usage limit reached"},
                            }
                        )
                    )
            else:
                queue.extend(
                    [
                        json.dumps({"type": "response.output_text.delta", "delta": "turn3-rescued-acc02"}),
                        json.dumps(
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": "resp_3",
                                    "status": "completed",
                                    "output": [{"type": "message", "role": "assistant", "content": "turn3-rescued-acc02"}],
                                },
                            }
                        ),
                    ]
                )

        async def _recv_text() -> str | None:
            return queue.pop(0) if queue else None

        return UpstreamWebSocket(send_text_fn=_send_text, recv_text_fn=_recv_text)

    engine = CodexGatewayEngine(
        settings,
        db,
        store,
        codex_dir=codex_dir,
        upstream_ws_connect_fn=fake_ws_connect,
    )
    client = TestClient(create_gateway_app(engine))

    with client.websocket_connect("/backend-api/codex/responses", headers={"session-id": "ws-append-switch"}) as ws:
        # 1. Initial response.create on acc01
        ws.send_text(
            json.dumps(
                {
                    "type": "response.create",
                    "model": "gpt-6.3-astra",
                    "instructions": "Be concise",
                    "input": [{"type": "message", "role": "user", "content": "step 1"}],
                }
            )
        )
        assert json.loads(ws.receive_text())["delta"] == "turn1-acc01"
        assert json.loads(ws.receive_text())["response"]["id"] == "resp_1"

        # 2. Incremental response.append on SAME acc01 -> forwarded natively as response.append
        ws.send_text(
            json.dumps(
                {
                    "type": "response.append",
                    "input": [{"type": "message", "role": "user", "content": "step 2"}],
                }
            )
        )
        assert json.loads(ws.receive_text())["delta"] == "turn2-append-acc01"
        assert json.loads(ws.receive_text())["response"]["id"] == "resp_2"

        # 3. Next response.append hits quota on acc01 -> fails over to acc02 with promoted response.create!
        ws.send_text(
            json.dumps(
                {
                    "type": "response.append",
                    "input": [{"type": "message", "role": "user", "content": "step 3"}],
                }
            )
        )
        d3 = json.loads(ws.receive_text())
        c3 = json.loads(ws.receive_text())
        assert d3["delta"] == "turn3-rescued-acc02"
        assert c3["response"]["id"] == "resp_3"

    # Frame 1 (turn 2 on acc01): native response.append without injected prompt_cache_key
    _, acc01_append = sent_frames[1]
    assert acc01_append["type"] == "response.append"
    assert "prompt_cache_key" not in acc01_append
    assert len(acc01_append["input"]) == 1

    # Last frame (failover on acc02): promoted to response.create with model, instructions, and stitched history
    acc02_proxy, acc02_frame = sent_frames[-1]
    assert ":8002" in acc02_proxy
    assert acc02_frame["type"] == "response.create"
    assert acc02_frame["model"] == "gpt-6.3-astra"
    assert acc02_frame["instructions"] == "Be concise"
    assert "previous_response_id" not in acc02_frame
    # History: step 1 + turn1-acc01 + step 2 + turn2-append-acc01 + step 3 = 5 items
    assert len(acc02_frame["input"]) == 5


def test_gateway_ws_preserves_openai_beta_and_rescues_protocol_error_via_http_sse(tmp_path):
    """Native upstream WS must preserve OpenAI-Beta (e.g. responses_websockets=2026-02-06);
    if upstream WS still rejects a frame with a pre-content protocol error (e.g. Unknown parameter: 'input'.),
    gateway closes the WS and seamlessly rescues the turn via stateless HTTP SSE (without OpenAI-Beta)."""
    from codex_mgr.gateway import UpstreamWebSocket

    settings = _make_settings(tmp_path)
    db = _seed_two_accounts(settings)
    db.update_account("acc01", quota_5h_used_pct=10.0, quota_weekly_used_pct=5.0)
    store = SettingsStore(settings.resolved_app_settings_path())
    codex_dir = tmp_path / "codex_home"
    codex_dir.mkdir(parents=True)

    ws_seen_headers: list[dict[str, str]] = []
    http_seen_headers: list[dict[str, str]] = []
    http_seen_bodies: list[dict[str, Any]] = []

    async def fake_ws_connect(url, headers, proxy_url, timeout):
        ws_seen_headers.append(dict(headers))
        queue: list[str] = []

        async def _send_text(text: str) -> None:
            queue.append(
                json.dumps(
                    {
                        "type": "error",
                        "error": {"type": "invalid_request_error", "message": "Unknown parameter: 'input'."},
                    }
                )
            )

        async def _recv_text() -> str | None:
            return queue.pop(0) if queue else None

        return UpstreamWebSocket(send_text_fn=_send_text, recv_text_fn=_recv_text)

    async def fake_http_stream(method, url, headers, body, proxy_url, timeout):
        http_seen_headers.append(dict(headers))
        http_seen_bodies.append(json.loads(body.decode("utf-8")))
        return _make_upstream_resp(
            200,
            [
                b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"rescued-via-sse"}\n\n',
                b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_sse_ok","status":"completed","output":[{"type":"message","role":"assistant","content":"rescued-via-sse"}]}}\n\n',
            ],
        )

    engine = CodexGatewayEngine(
        settings,
        db,
        store,
        codex_dir=codex_dir,
        upstream_stream_fn=fake_http_stream,
        upstream_ws_connect_fn=fake_ws_connect,
    )
    client = TestClient(create_gateway_app(engine))

    with client.websocket_connect(
        "/backend-api/codex/responses",
        headers={
            "session-id": "ws-proto-rescue",
            "openai-beta": "responses_websockets=2026-02-06",
        },
    ) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "response.create",
                    "model": "gpt-6.3-astra",
                    "input": [{"type": "message", "role": "user", "content": "fix dag"}],
                }
            )
        )
        d1 = json.loads(ws.receive_text())
        c1 = json.loads(ws.receive_text())
        assert d1["delta"] == "rescued-via-sse"
        assert c1["response"]["id"] == "resp_sse_ok"

    # Native WS received OpenAI-Beta header
    assert len(ws_seen_headers) == 1
    assert {k.lower(): v for k, v in ws_seen_headers[0].items()}.get("openai-beta") == "responses_websockets=2026-02-06"

    # HTTP SSE rescue stripped OpenAI-Beta and sent clean Responses payload
    assert len(http_seen_headers) == 1
    assert "openai-beta" not in {k.lower() for k in http_seen_headers[0]}
    assert http_seen_bodies[0]["model"] == "gpt-6.3-astra"
    assert len(http_seen_bodies[0]["input"]) == 1









