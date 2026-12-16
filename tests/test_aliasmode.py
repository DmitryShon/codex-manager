import httpx
import respx

from codex_mgr.browser.aliasmode import AliasModeDriver
from codex_mgr.proxy import parse_proxy

API = "http://127.0.0.1:50400"


@respx.mock
def test_aliasmode_driver_lifecycle():
    respx.get(f"{API}/status").mock(return_value=httpx.Response(200, json={"code": 0, "msg": "success"}))
    respx.post(f"{API}/api/v1/user/create").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"id": "prof_123"}})
    )
    respx.get(f"{API}/api/v1/browser/active", params={"user_id": "prof_123"}).mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"status": "Inactive"}})
    )
    respx.get(f"{API}/api/v1/browser/start", params={"user_id": "prof_123"}).mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"ws": {"puppeteer": "ws://127.0.0.1:9333/devtools/browser/abc"}}},
        )
    )
    respx.get(f"{API}/api/v1/browser/stop", params={"user_id": "prof_123"}).mock(
        return_value=httpx.Response(200, json={"code": 0, "msg": "success"})
    )
    respx.post(f"{API}/api/v1/user/update").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {}})
    )

    drv = AliasModeDriver(API)
    assert drv.healthcheck() is True
    pid = drv.create_profile("acc01", parse_proxy("1.2.3.4:8080:u:p"))
    assert pid == "prof_123"
    # Verify chromium engine was explicitly sent
    sent_payload = respx.calls[1].request.content.decode()
    assert "chromium" in sent_payload.lower()
    assert "aliasmode" in sent_payload.lower()

    session = drv.open_profile(pid)
    assert session.cdp_url == "ws://127.0.0.1:9333/devtools/browser/abc"
    assert session.debug_port == 9333

    drv.update_profile_proxy(pid, parse_proxy("5.6.7.8:9090:u2:p2"))
    drv.close_profile(pid)


@respx.mock
def test_aliasmode_reuses_active_session():
    respx.get(f"{API}/api/v1/browser/active", params={"user_id": "prof_live"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "status": "Active",
                    "ws": {"puppeteer": "ws://127.0.0.1:9444/devtools/browser/xyz"},
                },
            },
        )
    )
    drv = AliasModeDriver(API)
    session = drv.open_profile("prof_live")
    assert session.cdp_url == "ws://127.0.0.1:9444/devtools/browser/xyz"
    assert session.debug_port == 9444
    drv.close()


@respx.mock
def test_aliasmode_update_proxy_closes_active_profile_first_and_context_manager():
    respx.get(f"{API}/api/v1/browser/active", params={"user_id": "prof_open"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "status": "Active",
                    "ws": {"puppeteer": "ws://127.0.0.1:9555/devtools/browser/open"},
                },
            },
        )
    )
    stop_route = respx.get(f"{API}/api/v1/browser/stop", params={"user_id": "prof_open"}).mock(
        return_value=httpx.Response(200, json={"code": 0, "msg": "success"})
    )
    update_route = respx.post(f"{API}/api/v1/user/update").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {}})
    )

    with AliasModeDriver(API) as drv:
        drv.update_profile_proxy("prof_open", parse_proxy("5.6.7.8:9090:u2:p2"))

    assert stop_route.called
    assert update_route.called
    assert drv._client.is_closed


@respx.mock
def test_aliasmode_headless_open_and_reopen_visible():
    respx.get(f"{API}/api/v1/browser/active", params={"user_id": "prof_hl"}).mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"status": "Inactive"}})
    )
    start_hl = respx.get(f"{API}/api/v1/browser/start", params={"user_id": "prof_hl", "headless": "1"}).mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"ws": {"puppeteer": "ws://127.0.0.1:9601/devtools/browser/hl"}}},
        )
    )
    stop_route = respx.get(f"{API}/api/v1/browser/stop", params={"user_id": "prof_hl"}).mock(
        return_value=httpx.Response(200, json={"code": 0, "msg": "success"})
    )
    start_vis = respx.get(f"{API}/api/v1/browser/start", params={"user_id": "prof_hl"}).mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"ws": {"puppeteer": "ws://127.0.0.1:9602/devtools/browser/vis"}}},
        )
    )

    from codex_mgr.flows.common import FlowResult, reopen_visible_on_takeover

    with AliasModeDriver(API) as drv:
        sess = drv.open_profile("prof_hl", headless=True)
        assert start_hl.called
        assert sess.headless is True
        assert sess.cdp_url.endswith("/hl")

        res = FlowResult(
            ok=False,
            status="needs_human",
            account="acc01",
            profile_id="prof_hl",
            cdp_url=sess.cdp_url,
            current_url="https://auth.openai.com/challenge",
            next_action="human_captcha",
            message="CAPTCHA",
        )
        navigated: list[tuple[str, str]] = []
        updated = reopen_visible_on_takeover(
            drv,
            sess,
            res,
            navigate_fn=lambda vis, url: navigated.append((vis.cdp_url, url)),
        )
        assert stop_route.called
        assert start_vis.called
        assert updated.cdp_url.endswith("/vis")
        assert updated.data.get("reopened_visible") is True
        assert navigated == [("ws://127.0.0.1:9602/devtools/browser/vis", "https://auth.openai.com/challenge")]


@respx.mock
def test_aliasmode_unavailable_raises_friendly_error():
    import pytest
    from codex_mgr.browser.aliasmode import AliasModeUnavailableError

    respx.get(f"{API}/api/v1/browser/active").mock(side_effect=httpx.ConnectError("Connection refused"))
    with AliasModeDriver(API) as drv:
        with pytest.raises(AliasModeUnavailableError) as exc_info:
            drv.open_profile("prof_missing")
    msg = str(exc_info.value)
    assert "AliasMode не установлен или не запущен" in msg
    assert API in msg


