from codex_mgr.browser.base import BrowserSession
from codex_mgr.flows.common import FlowResult, detect_captcha_from_signals
from codex_mgr.flows.login import detect_auth_terminal_error_text
from codex_mgr.flows.phone import run_bind_phone_flow


def test_flow_result_contract_and_captcha_detector():
    r = FlowResult(
        ok=False,
        status="needs_human",
        account="acc01",
        profile_id="p1",
        cdp_url="ws://127.0.0.1:9333/devtools/browser/x",
        current_url="https://auth.openai.com/log-in",
        next_action="human_captcha",
        message="Cloudflare Turnstile detected",
        data={},
    )
    d = r.to_dict()
    assert d["status"] == "needs_human"
    assert d["next_action"] == "human_captcha"
    assert d["profile_id"] == "p1"
    assert d["account"] == "acc01"

    assert detect_captcha_from_signals("https://chatgpt.com/cdn-cgi/challenge", "Just a moment...") is True
    assert detect_captcha_from_signals("https://auth.openai.com/log-in", "Verify you are human") is True
    assert detect_captcha_from_signals("https://chatgpt.com/", "ChatGPT") is False

    term = detect_auth_terminal_error_text("Authentication Error\nerror_code: account_deactivated")
    assert term is not None and term[0] == "deactivated"
    assert detect_auth_terminal_error_text("Welcome to ChatGPT") is None


def test_phone_flow_cancels_activation_on_rejection(monkeypatch):
    monkeypatch.setattr("codex_mgr.flows.common.notify_macos", lambda *a, **k: None)

    class FakeLocator:
        def __init__(self, visible=True):
            self._visible = visible
            self.first = self

        def wait_for(self, state="visible", timeout=1000):
            if not self._visible:
                raise TimeoutError("not visible")

        def fill(self, val):
            pass

        def click(self):
            pass

        def press(self, key):
            pass

    class FakePage:
        url = "https://auth.openai.com/phone"

        def title(self):
            return "Phone verification"

        def evaluate(self, script):
            if "iframe" in script:
                return False
            return "This phone number is unsupported. Try another number."

        def locator(self, sel):
            return FakeLocator(visible=("tel" in sel or "submit" in sel or "Send" in sel))

        def wait_for_timeout(self, ms):
            pass

    cancelled = []

    class FakeSMS:
        def request_number(self, country_id, service="dr"):
            assert service == "dr"
            return (f"act_{country_id}", f"4477009000{country_id}")

        def cancel_activation(self, act_id):
            cancelled.append(act_id)
            return "ACCESS_CANCEL"

    session = BrowserSession(profile_id="p1", cdp_url="ws://127.0.0.1:9333/devtools/browser/x", debug_port=9333)
    res = run_bind_phone_flow(FakePage(), session, {"alias": "acc01"}, FakeSMS(), [4, 16])
    assert res.ok is False
    assert res.status == "needs_human"
    assert cancelled == ["act_4", "act_16"]


def test_rotate_2fa_does_not_overwrite_on_openai_error(tmp_path, monkeypatch):
    from codex_mgr.flows.rotate_2fa import run_rotate_2fa_flow

    monkeypatch.setattr("codex_mgr.flows.common.notify_macos", lambda *a, **k: None)

    class FakeLoc:
        def __init__(self, visible=True, checked="false"):
            self._visible = visible
            self._checked = checked
            self.first = self

        def wait_for(self, state="visible", timeout=1000):
            if not self._visible:
                raise TimeoutError("not visible")

        def get_attribute(self, name):
            return self._checked if name == "aria-checked" else None

        def click(self):
            pass

        def fill(self, val):
            pass

        def press(self, key):
            pass

    class FakePage:
        url = "https://chatgpt.com/settings/security"

        def goto(self, url, **kw):
            pass

        def title(self):
            return "Security"

        def screenshot(self, path):
            pass

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, script):
            if "iframe" in script:
                return False
            if "otpauth://" in script:
                return "otpauth://totp/OpenAI:u%40example.com?secret=JBSWY3DPEHPK3PXPJBSWY3DP"
            if "role=\"alert\"" in script:
                return "Invalid code. Please try again."
            return "Invalid code"

        def locator(self, sel):
            visible = ("switch" in sel) or ("code" in sel) or ("submit" in sel) or ("Enable" in sel)
            return FakeLoc(visible=visible, checked="false")

    session = BrowserSession(profile_id="p1", cdp_url="ws://127.0.0.1:9333/devtools/browser/x", debug_port=9333)
    res = run_rotate_2fa_flow(
        FakePage(),
        session,
        {"alias": "acc01", "email": "u@example.com", "totp_secret": "OLDSECRET12345678"},
        tmp_path,
    )
    assert res.ok is False
    assert res.status == "needs_agent"
    assert "totp_secret" not in res.data


def test_change_password_runs_logout_all_strictly_after_password_change(monkeypatch):
    from codex_mgr.flows.credentials import run_change_password_flow

    monkeypatch.setattr("codex_mgr.flows.common.notify_macos", lambda *a, **k: None)

    events = []
    pwd_submitted = {"done": False}

    class FakeLoc:
        def __init__(self, sel, visible=True):
            self._sel = sel
            self._visible = visible
            self.first = self

        def wait_for(self, state="visible", timeout=1000):
            if not self._visible:
                raise TimeoutError("not visible")

        def click(self):
            events.append(f"click:{self._sel}")
            if "submit" in self._sel:
                pwd_submitted["done"] = True

        def fill(self, val):
            events.append(f"fill:{self._sel}")

        def press(self, key):
            pass

    class FakePage:
        url = "https://chatgpt.com/settings/security"

        def goto(self, url, **kw):
            events.append(f"goto:{url}")

        def title(self):
            return "Security"

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, script):
            if "iframe" in script:
                return False
            return ""

        def locator(self, sel):
            if "Change password" in sel:
                return FakeLoc(sel, visible=True)
            if 'input[type="password"]' in sel:
                return FakeLoc(sel, visible=not pwd_submitted["done"])
            if 'button[type="submit"]' in sel:
                return FakeLoc(sel, visible=not pwd_submitted["done"])
            if "Log out of all devices" in sel:
                return FakeLoc(sel, visible=pwd_submitted["done"])
            return FakeLoc(sel, visible=False)

    session = BrowserSession(profile_id="p1", cdp_url="ws://127.0.0.1:9333/devtools/browser/x", debug_port=9333)
    res = run_change_password_flow(
        FakePage(),
        session,
        {"alias": "acc01", "email": "u@example.com"},
        new_password="NewStrongPassword123!",
        logout_all=True,
    )
    assert res.ok is True
    assert res.data.get("logged_out_all") is True
    fill_idx = next(i for i, e in enumerate(events) if e.startswith("fill:"))
    logout_idx = next(i for i, e in enumerate(events) if "Log out of all devices" in e)
    assert fill_idx < logout_idx
