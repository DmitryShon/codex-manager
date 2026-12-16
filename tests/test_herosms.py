import httpx
import pytest
import respx

from codex_mgr.herosms import HeroSMSClient, HeroSMSError, NoNumbersError

BASE = "https://hero-sms.com/stubs/handler_api.php"


@respx.mock
def test_herosms_balance_order_poll_and_cancel():
    respx.get(BASE, params={"api_key": "k", "action": "getBalance"}).mock(
        return_value=httpx.Response(200, text="ACCESS_BALANCE:5.36")
    )
    respx.get(BASE, params={"api_key": "k", "action": "getNumber", "service": "dr", "country": "4"}).mock(
        return_value=httpx.Response(200, text="NO_NUMBERS")
    )
    respx.get(BASE, params={"api_key": "k", "action": "getNumber", "service": "dr", "country": "16"}).mock(
        return_value=httpx.Response(200, text="ACCESS_NUMBER:999111:447700900123")
    )
    respx.get(BASE, params={"api_key": "k", "action": "getStatus", "id": "999111"}).mock(
        side_effect=[
            httpx.Response(200, text="STATUS_WAIT_CODE"),
            httpx.Response(200, text="STATUS_OK:482910"),
        ]
    )
    respx.get(BASE, params={"api_key": "k", "action": "setStatus", "status": "8", "id": "999111"}).mock(
        return_value=httpx.Response(200, text="ACCESS_CANCEL")
    )

    c = HeroSMSClient("k")
    assert c.get_balance() == 5.36
    with pytest.raises(NoNumbersError):
        c.request_number(4)
    act_id, phone = c.request_number(16)
    assert act_id == "999111" and phone == "447700900123"
    assert c.poll_for_code(act_id, timeout_sec=5.0, poll_interval=0.01) == "482910"
    assert c.cancel_activation(act_id) == "ACCESS_CANCEL"


@respx.mock
def test_herosms_bad_key_does_not_leak_secret():
    respx.get(BASE, params={"api_key": "SUPERSECRETKEY", "action": "getBalance"}).mock(
        return_value=httpx.Response(200, text="BAD_KEY")
    )
    c = HeroSMSClient("SUPERSECRETKEY")
    with pytest.raises(HeroSMSError) as exc:
        c.get_balance()
    assert "SUPERSECRETKEY" not in str(exc.value)
