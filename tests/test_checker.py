import base64
import json
import time
from pathlib import Path

from codex_mgr.checker import (
    check_account_http,
    is_throttled_latencies,
    parse_sse_events,
    warmup_account_http,
)
from codex_mgr.oauth import load_codex_auth_file, save_codex_auth_files


def _jwt_in(hours: float) -> str:
    exp = int(time.time() + hours * 3600)
    b = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{b}.sig"


def test_checker_alive_jailed_and_expired():
    tokens = {"access_token": _jwt_in(100), "account_id": "acct_1"}

    def fake_alive(method, url, headers, json_body, proxy_url, timeout):
        assert proxy_url == "http://1.2.3.4:8080"
        if "wham/usage" in url:
            return (
                200,
                {},
                {
                    "plan_type": "plus",
                    "rate_limit": {
                        "primary_window": {"used_percent": 12},
                        "secondary_window": {"used_percent": 35},
                    },
                },
            )
        return 200, {}, {"output_text": "pong"}

    res = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_alive)
    assert res.status == "healthy"
    assert res.plan_type == "plus"
    assert res.quota_5h_used_pct == 12.0
    assert res.quota_weekly_used_pct == 35.0
    assert res.jail_probe_status == "ok"

    def fake_jailed(method, url, headers, json_body, proxy_url, timeout):
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus"}
        return (
            503,
            {"retry-after": "352"},
            {"error": {"code": "server_is_overloaded", "message": "Selected model is at capacity"}},
        )

    res_jail = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_jailed)
    assert res_jail.status == "jailed_403"
    assert res_jail.retry_after_sec == 352

    # Expired token returns session_expired locally without calling HTTP
    called = False

    def should_not_call(*args, **kwargs):
        nonlocal called
        called = True
        return 200, {}, {}

    res_exp = check_account_http({"access_token": _jwt_in(-2)}, "http://1.2.3.4:8080", http_call=should_not_call)
    assert res_exp.status == "session_expired"
    assert called is False


def test_checker_sse_http_200_alive_jailed_and_stalled():
    tokens = {"access_token": _jwt_in(100), "account_id": "acct_sse"}

    sse_ok = "\n".join(
        [
            'event: response.created',
            'data: {"type":"response.created","sequence_number":0,"response":{"id":"resp_1"}}',
            'event: response.output_text.done',
            'data: {"type":"response.output_text.done","text":"Pong"}',
            'event: response.completed',
            'data: {"type":"response.completed"}',
        ]
    )
    assert len(parse_sse_events(sse_ok)) == 3

    captured_probe = {}

    def fake_sse_alive(method, url, headers, json_body, proxy_url, timeout):
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus", "rate_limit": {"allowed": True, "limit_reached": False}}
        captured_probe["headers"] = headers
        captured_probe["body"] = json_body
        return 200, {"content-type": "text/event-stream"}, {"raw_text": sse_ok, "is_sse": True}

    res_ok = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_sse_alive)
    assert res_ok.status == "healthy"
    assert res_ok.jail_probe_status == "ok"
    assert res_ok.probe_attempts == 3
    assert res_ok.probe_latencies_ms is not None and len(res_ok.probe_latencies_ms) == 3
    assert captured_probe["body"]["stream"] is True
    assert captured_probe["body"]["reasoning"] == {"effort": "medium"}
    assert captured_probe["body"]["input"][0]["content"][0]["type"] == "input_text"
    assert captured_probe["headers"]["Accept"] == "text/event-stream"
    assert captured_probe["headers"]["OpenAI-Beta"] == "responses=experimental"
    assert captured_probe["headers"]["originator"] == "codex_cli_rs"

    # Real OpenAI capacity jail: HTTP 200 SSE with server_is_overloaded + retry-after inside JSON
    sse_jailed = "\n".join(
        [
            'data: {"type":"response.created","sequence_number":0}',
            'data: {"type":"error","sequence_number":3,"error":{"message":"Our servers are currently overloaded.","type":"service_unavailable_error","code":"server_is_overloaded","headers":{"retry-after":"366","retry-after-ms":"366000"}}}',
            'data: {"type":"response.failed","sequence_number":4}',
        ]
    )

    def fake_sse_jailed(method, url, headers, json_body, proxy_url, timeout):
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus", "rate_limit": {"allowed": True, "limit_reached": False}}
        return 200, {"content-type": "text/event-stream"}, {"raw_text": sse_jailed, "is_sse": True}

    res_jail = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_sse_jailed)
    assert res_jail.status == "jailed_403"
    assert res_jail.jail_probe_status == "jailed"
    assert res_jail.retry_after_sec == 366

    # Stalled SSE after response.created (timeout in capacity queue)
    sse_stalled = 'data: {"type":"response.created","sequence_number":0}\n'

    def fake_sse_stalled(method, url, headers, json_body, proxy_url, timeout):
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus"}
        return (
            200,
            {"content-type": "text/event-stream"},
            {"raw_text": sse_stalled, "is_sse": True, "sse_timed_out": True},
        )

    res_stall = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_sse_stalled)
    assert res_stall.status == "jailed_403"
    assert res_stall.jail_probe_status == "jailed_timeout"


def test_checker_skips_probe_when_usage_limit_reached():
    tokens = {"access_token": _jwt_in(100), "account_id": "acct_lim"}
    calls = []

    def fake_limit(method, url, headers, json_body, proxy_url, timeout):
        calls.append(url)
        return (
            200,
            {},
            {
                "plan_type": "plus",
                "rate_limit": {
                    "allowed": False,
                    "limit_reached": True,
                    "primary_window": {"used_percent": 100},
                },
            },
        )

    res = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_limit)
    assert res.status == "quota_exhausted"
    assert res.jail_probe_status == "skipped_quota_exhausted"
    assert len(calls) == 1 and "wham/usage" in calls[0]


def test_checker_via_cli_permanent_codex_home_and_token_sync(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,chatgpt.com")
    acc_dir = tmp_path / "data" / "accounts" / "acc01"
    codex_home = acc_dir / "codex_home"
    codex_home.mkdir(parents=True)
    # Pre-existing installation_id must be preserved (never wiped)
    inst_file = codex_home / "installation_id"
    inst_file.write_text("fixed-installation-uuid-1234", encoding="utf-8")

    initial_tokens = {
        "access_token": _jwt_in(100),
        "refresh_token": "rt_initial",
        "id_token": "id_initial",
        "account_id": "acct_cli",
    }
    save_codex_auth_files(acc_dir, initial_tokens)

    def fake_usage(method, url, headers, json_body, proxy_url, timeout):
        assert "wham/usage" in url
        return 200, {}, {"plan_type": "plus", "rate_limit": {"allowed": True, "limit_reached": False}}

    seen = {}

    def fake_cli_alive_with_rotation(cmd, env, timeout):
        seen["cmd"] = cmd
        seen["env"] = env
        # Simulate codex-cli rotating tokens inside CODEX_HOME/auth.json
        rotated = {
            "OPENAI_API_KEY": None,
            "tokens": {
                "access_token": _jwt_in(240),
                "refresh_token": "rt_rotated_new",
                "id_token": "id_rotated_new",
                "account_id": "acct_cli",
            },
            "last_refresh": "2026-12-15T18:00:00Z",
        }
        (Path(env["CODEX_HOME"]) / "auth.json").write_text(json.dumps(rotated), encoding="utf-8")
        return (
            [
                '{"type":"thread.started","thread_id":"t1"}',
                '{"type":"turn.started"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"pong"}}',
            ],
            False,
        )

    res = check_account_http(
        initial_tokens,
        "http://user:pass@1.2.3.4:8080",
        probe_jail=True,
        probe_via="cli",
        account_dir=acc_dir,
        http_call=fake_usage,
        cli_runner=fake_cli_alive_with_rotation,
        proxy_timezone="Europe/Amsterdam",
    )
    assert res.status == "healthy"
    assert res.probe_via == "cli"
    assert res.jail_probe_status == "ok"
    assert res.tokens_refreshed_by_cli is True
    assert res.refreshed_token_expires_at is not None

    # Permanent CODEX_HOME preserved, neutral -C temp dir used, NO_PROXY stripped, proxy + TZ/LANG forced
    assert seen["env"]["CODEX_HOME"] == str(codex_home)
    assert seen["env"]["TZ"] == "Europe/Amsterdam"
    assert seen["env"]["LANG"] == "en_US.UTF-8"
    assert seen["env"]["LC_ALL"] == "en_US.UTF-8"
    assert "NO_PROXY" not in seen["env"]
    assert "no_proxy" not in seen["env"]
    assert seen["env"]["HTTPS_PROXY"] == "http://user:pass@1.2.3.4:8080"
    assert inst_file.read_text(encoding="utf-8") == "fixed-installation-uuid-1234"
    c_idx = seen["cmd"].index("-C")
    assert seen["cmd"][c_idx + 1] != str(Path.cwd())
    assert "codex_probe_cwd_" in seen["cmd"][c_idx + 1]

    # Rotated refresh_token must be synced back to codex_auth.json
    synced = load_codex_auth_file(acc_dir)
    assert synced is not None
    assert synced["tokens"]["refresh_token"] == "rt_rotated_new"

    # Verify CLI capacity jail detection (0 retries)
    def fake_cli_jailed(cmd, env, timeout):
        return (
            [
                '{"type":"turn.started"}',
                '{"type":"error","message":"Reconnecting... 1/5 (Selected model is at capacity. Please try a different model.)"}',
            ],
            False,
        )

    res_j = check_account_http(
        synced["tokens"],
        "http://user:pass@1.2.3.4:8080",
        probe_jail=True,
        probe_via="cli",
        account_dir=acc_dir,
        http_call=fake_usage,
        cli_runner=fake_cli_jailed,
    )
    assert res_j.status == "jailed_403"
    assert res_j.jail_probe_status == "jailed"
    assert res_j.tokens_refreshed_by_cli is False


def test_checker_via_cli_blocks_expiring_jwt_to_protect_refresh_token(tmp_path: Path):
    acc_dir = tmp_path / "data" / "accounts" / "acc_exp"
    # Token expires in 2 minutes (< 5m buffer) -> CLI must NOT be launched
    near_exp_tokens = {"access_token": _jwt_in(2 / 60), "refresh_token": "rt_safe", "account_id": "acct_2"}
    save_codex_auth_files(acc_dir, near_exp_tokens)

    def fake_usage(method, url, headers, json_body, proxy_url, timeout):
        return 200, {}, {"plan_type": "plus"}

    cli_called = False

    def should_not_launch_cli(cmd, env, timeout):
        nonlocal cli_called
        cli_called = True
        return [], False

    res_exp = check_account_http(
        near_exp_tokens,
        "http://1.2.3.4:8080",
        probe_jail=True,
        probe_via="cli",
        account_dir=acc_dir,
        http_call=fake_usage,
        cli_runner=should_not_launch_cli,
    )
    assert res_exp.status == "session_expired"
    assert "cli_blocked" in (res_exp.raw_error or "")
    assert cli_called is False


def test_checker_multi_probe_fail_fast_and_reasoning_none():
    tokens = {"access_token": _jwt_in(100), "account_id": "acct_ff"}
    sse_ok = 'data: {"type":"response.output_text.done","text":"pong"}\n'
    sse_jail = 'data: {"type":"error","error":{"code":"server_is_overloaded","message":"overloaded","headers":{"retry-after":"320"}}}\n'

    # Attempt 1 ok, attempt 2 jailed -> must stop immediately at 2 (never run attempt 3)
    probe_calls = 0
    captured_bodies = []

    def fake_flaky_jailed(method, url, headers, json_body, proxy_url, timeout):
        nonlocal probe_calls
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus"}
        probe_calls += 1
        captured_bodies.append(json_body)
        if probe_calls == 1:
            return 200, {"content-type": "text/event-stream"}, {"raw_text": sse_ok, "is_sse": True}
        return 200, {"content-type": "text/event-stream"}, {"raw_text": sse_jail, "is_sse": True}

    res = check_account_http(
        tokens,
        "http://1.2.3.4:8080",
        probe_jail=True,
        probe_count=3,
        reasoning="none",
        http_call=fake_flaky_jailed,
    )
    assert res.status == "jailed_403"
    assert res.probe_attempts == 2
    assert probe_calls == 2
    assert res.retry_after_sec == 320
    assert res.probe_latencies_ms is not None and len(res.probe_latencies_ms) == 2
    assert "reasoning" not in captured_bodies[0]


def test_checker_parses_reset_at_and_reset_after_seconds():
    tokens = {"access_token": _jwt_in(100), "account_id": "acct_reset"}
    future_epoch = int(time.time()) + 7200

    def fake_usage(method, url, headers, json_body, proxy_url, timeout):
        return (
            200,
            {},
            {
                "plan_type": "plus",
                "rate_limit": {
                    "primary_window": {"used_percent": 15, "reset_at": future_epoch},
                    "secondary_window": {"used_percent": 40, "reset_after_seconds": 86400},
                },
            },
        )

    res = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=False, http_call=fake_usage)
    assert res.status == "healthy"
    assert res.quota_5h_used_pct == 15.0
    assert res.quota_weekly_used_pct == 40.0
    assert res.quota_5h_reset_at is not None
    assert res.quota_weekly_reset_at is not None


def test_warmup_account_http_starts_5h_window_and_skips_active():
    tokens = {"access_token": _jwt_in(100), "account_id": "acct_warm"}
    sse_ok = 'data: {"type":"response.output_text.done","text":"ok"}\n'
    future_epoch = int(time.time()) + 18000

    # Case 1: 5h is 0% -> sends 1 probe request and re-reads wham/usage to capture reset_at
    calls = []

    def fake_idle_then_warmed(method, url, headers, json_body, proxy_url, timeout):
        assert proxy_url == "http://1.2.3.4:8080"
        calls.append((method, url))
        if "wham/usage" in url:
            if len(calls) == 1:
                return 200, {}, {"plan_type": "plus", "rate_limit": {"primary_window": {"used_percent": 0}}}
            return (
                200,
                {},
                {
                    "plan_type": "plus",
                    "rate_limit": {
                        "primary_window": {"used_percent": 1, "reset_at": future_epoch},
                        "secondary_window": {"used_percent": 5, "reset_after_seconds": 500000},
                    },
                },
            )
        return 200, {"content-type": "text/event-stream"}, {"raw_text": sse_ok, "is_sse": True}

    res = warmup_account_http(tokens, "http://1.2.3.4:8080", only_idle=True, http_call=fake_idle_then_warmed)
    assert res.status == "healthy"
    assert res.jail_probe_status == "warmed"
    assert res.quota_5h_used_pct == 1.0
    assert res.quota_5h_reset_at is not None
    assert len(calls) == 4  # pre usage + probe's usage + probe POST + post usage

    # Case 2: 5h already > 0% with only_idle=True -> skips POST codex/responses
    active_calls = []

    def fake_already_active(method, url, headers, json_body, proxy_url, timeout):
        active_calls.append(url)
        return (
            200,
            {},
            {
                "plan_type": "plus",
                "rate_limit": {
                    "primary_window": {"used_percent": 12, "reset_at": future_epoch},
                },
            },
        )

    res_skip = warmup_account_http(tokens, "http://1.2.3.4:8080", only_idle=True, http_call=fake_already_active)
    assert res_skip.status == "healthy"
    assert res_skip.jail_probe_status == "already_active"
    assert res_skip.quota_5h_used_pct == 12.0
    assert res_skip.quota_5h_reset_at is not None
    assert len(active_calls) == 1
    assert "wham/usage" in active_calls[0]


def test_is_throttled_latencies_requires_at_least_two_slow_probes():
    assert is_throttled_latencies([]) is False
    assert is_throttled_latencies([9100]) is False
    assert is_throttled_latencies([9100, 1400]) is False
    assert is_throttled_latencies([5200, 6100]) is True
    # Two slow probes out of three must still be flagged (old min() check missed this!)
    assert is_throttled_latencies([4100, 6100, 6400]) is True
    # Pure server-side queue_wait >= 4000ms x2 flags throttling even if total threshold is higher
    assert is_throttled_latencies([4400, 4600], threshold_ms=6000, queue_waits=[4100, 4300]) is True


def test_checker_deep_probe_heavy_payload_queue_wait_and_cli_phase(tmp_path: Path):
    from datetime import datetime, timezone
    from codex_mgr.checker import DEFAULT_PROBE_MODEL, is_openai_peak_window, next_peak_window_utc

    # Peak window helper: 13:00-02:00 UTC is peak, 02:00-13:00 UTC is off-peak
    assert is_openai_peak_window(datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)) is True
    assert is_openai_peak_window(datetime(2026, 12, 17, 1, 30, tzinfo=timezone.utc)) is True
    assert is_openai_peak_window(datetime(2026, 12, 17, 10, 42, tzinfo=timezone.utc)) is False
    assert next_peak_window_utc(datetime(2026, 12, 17, 10, 42, tzinfo=timezone.utc)).hour == 13

    acc_dir = tmp_path / "data" / "accounts" / "acc_deep"
    tokens = {"access_token": _jwt_in(100), "refresh_token": "rt_deep", "account_id": "acct_deep"}
    save_codex_auth_files(acc_dir, tokens)

    sse_ok = 'data: {"type":"response.created"}\ndata: {"type":"response.output_text.done","text":"42"}\n'
    captured_bodies = []

    def fake_http_ok(method, url, headers, json_body, proxy_url, timeout):
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus", "rate_limit": {"allowed": True, "limit_reached": False}}
        captured_bodies.append(json_body)
        return (
            200,
            {"content-type": "text/event-stream"},
            {"raw_text": sse_ok, "is_sse": True, "_timings": {"queue_wait_ms": 1200, "total_ms": 2300}},
        )

    cli_calls = 0

    def fake_cli_ok(cmd, env, timeout):
        nonlocal cli_calls
        cli_calls += 1
        assert DEFAULT_PROBE_MODEL in cmd
        return (
            [
                '{"type":"turn.started"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"20"}}',
            ],
            False,
        )

    res = check_account_http(
        tokens,
        "http://1.2.3.4:8080",
        probe_jail=True,
        probe_via="deep",
        account_dir=acc_dir,
        http_call=fake_http_ok,
        cli_runner=fake_cli_ok,
    )
    assert res.status == "healthy"
    assert res.jail_probe_status == "ok"
    assert res.probe_mode == "deep"
    assert res.probe_model == DEFAULT_PROBE_MODEL
    assert res.cli_probe_status == "ok"
    assert cli_calls == 2
    assert len(captured_bodies) == 3
    # Heavy Codex payload includes realistic code context and tools
    assert captured_bodies[0]["model"] == DEFAULT_PROBE_MODEL
    assert "tools" in captured_bodies[0] and len(captured_bodies[0]["tools"]) >= 2
    assert len(captured_bodies[0]["input"][0]["content"][0]["text"]) > 2000

    # Early Circuit Breaker on queue_wait throttling: stops at attempt 2 without running CLI phase!
    throttled_http_calls = 0
    cli_called_on_throttle = False

    def fake_http_throttled(method, url, headers, json_body, proxy_url, timeout):
        nonlocal throttled_http_calls
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus"}
        throttled_http_calls += 1
        return (
            200,
            {"content-type": "text/event-stream"},
            {"raw_text": sse_ok, "is_sse": True, "_timings": {"queue_wait_ms": 5800, "total_ms": 6900}},
        )

    def fake_cli_should_not_run(cmd, env, timeout):
        nonlocal cli_called_on_throttle
        cli_called_on_throttle = True
        return [], False

    res_th = check_account_http(
        tokens,
        "http://1.2.3.4:8080",
        probe_jail=True,
        probe_via="deep",
        account_dir=acc_dir,
        http_call=fake_http_throttled,
        cli_runner=fake_cli_should_not_run,
    )
    assert res_th.jail_probe_status == "throttled_suspect"
    assert throttled_http_calls == 2  # Fail-fast after 2 throttled probes
    assert cli_called_on_throttle is False

    # Deep probe catches CLI-only capacity jail in Phase 2
    def fake_cli_jailed(cmd, env, timeout):
        return (
            [
                '{"type":"turn.started"}',
                '{"type":"error","message":"Selected model is at capacity. Please try a different model."}',
            ],
            False,
        )

    res_cli_jail = check_account_http(
        tokens,
        "http://1.2.3.4:8080",
        probe_jail=True,
        probe_via="deep",
        account_dir=acc_dir,
        http_call=fake_http_ok,
        cli_runner=fake_cli_jailed,
    )
    assert res_cli_jail.status == "jailed_403"
    assert res_cli_jail.jail_probe_status == "jailed"
    assert res_cli_jail.cli_probe_status == "jailed"


def test_check_account_resets_null_primary_window_and_past_zero_reset():
    from codex_mgr.checker import quota_updates_from_result

    tokens = {"access_token": _jwt_in(1.0), "account_id": "acc-null-win"}

    def fake_http_null_primary(method, url, headers, body, proxy_url, timeout):
        assert method == "GET"
        return (
            200,
            {},
            {
                "plan_type": "plus",
                "rate_limit": {
                    "allowed": True,
                    "limit_reached": False,
                    "primary_window": None,
                    "secondary_window": {"used_percent": 17, "reset_at": 1893456000},
                },
            },
        )

    res = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=False, http_call=fake_http_null_primary)
    assert res.status == "healthy"
    assert res.quota_5h_used_pct == 0.0
    assert res.quota_5h_reset_at is None
    assert res.quota_weekly_used_pct == 17.0
    assert res.quota_weekly_reset_at is not None

    upd = quota_updates_from_result(res, now_iso="2026-12-17T20:00:00+00:00")
    assert upd["quota_5h_used_pct"] == 0.0
    assert upd["quota_5h_reset_at"] is None
    assert upd["quota_weekly_used_pct"] == 17.0
    assert upd["quota_checked_at"] == "2026-12-17T20:00:00+00:00"


def test_check_account_normalizes_promoted_and_swapped_weekly_windows_and_browser_headers():
    from codex_mgr.checker import SESSION_WINDOW_SECONDS, WEEKLY_WINDOW_SECONDS

    tokens = {"access_token": _jwt_in(1.0), "account_id": "acc-win-norm"}
    seen_headers: dict[str, str] = {}

    def fake_promoted_weekly(method, url, headers, body, proxy_url, timeout):
        seen_headers.update(headers)
        return (
            200,
            {},
            {
                "plan_type": "plus",
                "rate_limit": {
                    "allowed": True,
                    "limit_reached": False,
                    # OpenAI omitted 5h window and promoted 7d weekly into primary_window
                    "primary_window": {
                        "used_percent": 35,
                        "limit_window_seconds": WEEKLY_WINDOW_SECONDS,
                        "reset_at": 1893456000,
                    },
                    "secondary_window": None,
                },
            },
        )

    res = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=False, http_call=fake_promoted_weekly)
    assert res.status == "healthy"
    assert res.quota_5h_used_pct == 0.0
    assert res.quota_5h_reset_at is None
    assert res.quota_weekly_used_pct == 35.0
    assert res.quota_weekly_reset_at is not None
    assert "Chrome/136" in seen_headers.get("User-Agent", "")
    assert seen_headers.get("Origin") == "https://chatgpt.com"

    def fake_swapped(method, url, headers, body, proxy_url, timeout):
        return (
            200,
            {},
            {
                "plan_type": "plus",
                "rate_limit": {
                    "allowed": True,
                    "limit_reached": False,
                    "primary_window": {
                        "used_percent": 82,
                        "limit_window_seconds": WEEKLY_WINDOW_SECONDS,
                        "reset_at": 1893456000,
                    },
                    "secondary_window": {
                        "used_percent": 27,
                        "limit_window_seconds": SESSION_WINDOW_SECONDS,
                        "reset_at": 1893400000,
                    },
                },
            },
        )

    res2 = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=False, http_call=fake_swapped)
    assert res2.quota_5h_used_pct == 27.0
    assert res2.quota_weekly_used_pct == 82.0


def test_evaluate_baseline_comparison_scenarios():
    from codex_mgr.checker import CheckResult, evaluate_baseline_comparison

    # 1. Both healthy reference accounts also hit capacity overload -> global_overload (no jail!)
    target_cap = CheckResult(
        status="jailed_403",
        jail_probe_status="jailed",
        probe_latency_ms=6800,
        probe_queue_waits_ms=[5900],
        raw_error="server_is_overloaded",
    )
    refs_overloaded = [
        {"alias": "ref1", "status": "jailed_403", "jail_probe_status": "jailed", "probe_latency_ms": 6200, "raw_error": "server_is_overloaded"},
        {"alias": "ref2", "status": "healthy", "jail_probe_status": "throttled_suspect", "probe_latency_ms": 5400, "raw_error": None},
    ]
    out_global = evaluate_baseline_comparison(target_cap, refs_overloaded)
    assert out_global["verdict"] == "global_overload"
    assert out_global["baseline_available"] is True
    assert out_global["healthy_ref_count"] == 0
    assert out_global["overloaded_ref_count"] == 2

    # 2. Healthy fast references + target capacity overload -> confirmed_jail
    refs_fast = [
        {"alias": "ref1", "status": "healthy", "jail_probe_status": "ok", "probe_latency_ms": 1400, "probe_queue_waits_ms": [900], "raw_error": None},
        {"alias": "ref2", "status": "healthy", "jail_probe_status": "ok", "probe_latency_ms": 1600, "probe_queue_waits_ms": [1100], "raw_error": None},
    ]
    out_jail = evaluate_baseline_comparison(target_cap, refs_fast)
    assert out_jail["verdict"] == "confirmed_jail"
    assert out_jail["healthy_ref_count"] == 2
    assert out_jail["median_ref_latency_ms"] == 1500
    assert out_jail["ratio_latency"] is not None and out_jail["ratio_latency"] > 4.0

    # 3. Healthy fast references + target 200 OK moderate throttle -> mild_throttle (not harsh jail!)
    target_mild = CheckResult(
        status="healthy",
        jail_probe_status="throttled_suspect",
        probe_latency_ms=5400,
        probe_queue_waits_ms=[4200, 4300],
        raw_error=None,
    )
    out_mild = evaluate_baseline_comparison(target_mild, refs_fast)
    assert out_mild["verdict"] == "mild_throttle"

    # 4. Healthy fast references + target severe throttle (>=6.5s & >=2.2x) -> confirmed_jail
    target_severe = CheckResult(
        status="healthy",
        jail_probe_status="throttled_suspect",
        probe_latency_ms=7200,
        probe_queue_waits_ms=[5800, 6000],
        raw_error=None,
    )
    out_sev = evaluate_baseline_comparison(target_severe, refs_fast)
    assert out_sev["verdict"] == "confirmed_jail"

    # 5. Invalid ref errors (session_expired) are ignored and don't trigger false global_overload
    refs_expired = [
        {"alias": "ref1", "status": "session_expired", "jail_probe_status": "session_expired", "probe_latency_ms": None, "raw_error": "401"},
    ]
    out_no_base = evaluate_baseline_comparison(target_cap, refs_expired)
    assert out_no_base["baseline_available"] is False
    assert out_no_base["verdict"] == "confirmed_jail"


def test_settings_store_jail_cooldown_steps_validation(tmp_path: Path):
    import pytest
    from codex_mgr.settings_store import SettingsStore

    store = SettingsStore(tmp_path / "app_settings.json")
    assert store.load().jail_cooldown_steps_hours == [12, 24, 48, 96]

    updated = store.update(jail_cooldown_steps_hours="6, 24, 12, 48")
    assert updated.jail_cooldown_steps_hours == [6, 12, 24, 48]
    assert store.load().jail_cooldown_steps_hours == [6, 12, 24, 48]

    with pytest.raises(ValueError):
        store.update(jail_cooldown_steps_hours=[])
    with pytest.raises(ValueError):
        store.update(jail_cooldown_steps_hours=[0, 12])
    with pytest.raises(ValueError):
        store.update(jail_cooldown_steps_hours=[1, 2, 3, 4, 5, 6, 7])



