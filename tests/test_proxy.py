from pathlib import Path
from codex_mgr.proxy import parse_proxy, load_proxy_lines, check_proxy, scan_proxies, ProxyCheckResult


def test_parse_proxy_formats(tmp_path: Path):
    p1 = parse_proxy("1.2.3.4:8080:alice:secret")
    assert p1.raw_url == "http://alice:secret@1.2.3.4:8080"
    p2 = parse_proxy("http://alice:secret@1.2.3.4:8080")
    assert p2 == p1
    p3 = parse_proxy("alice:secret@1.2.3.4:8080")
    assert p3 == p1
    p4 = parse_proxy("1.2.3.4:8080")
    assert p4.raw_url == "http://1.2.3.4:8080" and p4.username is None
    p5 = parse_proxy("alice:secret:1.2.3.4:8080")
    assert p5 == p1
    assert p1.masked_url == "http://alice:***@1.2.3.4:8080"

    f = tmp_path / "proxies.txt"
    f.write_text("# comment\n\n1.2.3.4:8080:alice:secret\n1.2.3.4:8080:alice:secret\n5.6.7.8:9000\n")
    loaded = load_proxy_lines(f)
    assert len(loaded) == 2
    assert loaded[0] == p1


def test_check_proxy_verdicts():
    proxy = parse_proxy("1.2.3.4:8080:u:p")

    def fake_good(url, proxy_url, timeout):
        if "ipinfo.io" in url:
            return (
                200,
                {},
                {"ip": "1.2.3.4", "country": "NL", "timezone": "Europe/Amsterdam", "org": "AS1234 KPN"},
                120,
            )
        return (200, {}, {"persona": "chatgpt"}, 180)

    r_good = check_proxy(proxy, http_get=fake_good)
    assert r_good.verdict == "good"
    assert r_good.openai_latency_ms == 180
    assert r_good.timezone == "Europe/Amsterdam"

    def fake_dc(url, proxy_url, timeout):
        if "ipinfo.io" in url:
            return (
                200,
                {},
                {"ip": "1.2.3.4", "country": "DE", "timezone": "Europe/Berlin", "org": "AS24940 Hetzner Online GmbH"},
                90,
            )
        return (200, {}, {"persona": "chatgpt"}, 140)

    r_warn = check_proxy(proxy, http_get=fake_dc)
    assert r_warn.verdict == "warn"
    assert r_warn.is_hosting is True

    def fake_cf(url, proxy_url, timeout):
        if "ipinfo.io" in url:
            return (200, {}, {"ip": "1.2.3.4", "country": "US", "timezone": "America/New_York"}, 100)
        return (403, {"cf-mitigated": "challenge"}, {}, 210)

    r_burned = check_proxy(proxy, http_get=fake_cf)
    assert r_burned.verdict == "burned"
    assert r_burned.reason == "cf_challenge"


def test_scan_proxies_sorts_good_then_warn_by_speed():
    p_slow_good = parse_proxy("1.1.1.1:80")
    p_fast_warn = parse_proxy("2.2.2.2:80")
    p_fast_good = parse_proxy("3.3.3.3:80")
    mapping = {
        "1.1.1.1": ("good", 400),
        "2.2.2.2": ("warn", 50),
        "3.3.3.3": ("good", 120),
    }

    def fake_check(p):
        verdict, ms = mapping[p.host]
        return ProxyCheckResult(p, p.host, "NL", "Europe/Amsterdam", verdict == "warn", ms, verdict, "ok")

    ranked = scan_proxies([p_slow_good, p_fast_warn, p_fast_good], concurrency=3, checker=fake_check)
    assert [r.proxy.host for r in ranked] == ["3.3.3.3", "1.1.1.1", "2.2.2.2"]
