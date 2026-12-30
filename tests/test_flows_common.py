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


def test_change_email_localized_selector_and_verify_code_redirect_logout(monkeypatch):
    from codex_mgr.flows.credentials import run_change_email_flow

    monkeypatch.setattr("codex_mgr.flows.common.notify_macos", lambda *a, **k: None)

    state = {"phase": "account"}

    class FakeLoc:
        def __init__(self, sel: str, visible: bool):
            self._sel = sel
            self._visible = visible
            self.first = self

        def wait_for(self, state="visible", timeout=1000):
            if not self._visible:
                raise TimeoutError("not visible")

        def is_disabled(self):
            return False

        def fill(self, val):
            pass

        def click(self):
            if "aria-label" in self._sel:
                state["phase"] = "email_modal"
            elif state["phase"] == "email_modal" and "submit" in self._sel:
                state["phase"] = "code_modal"
            elif state["phase"] == "code_modal" and "submit" in self._sel:
                state["phase"] = "logged_out"
                page.url = "https://chatgpt.com/auth/login?next=%2Fsettings%2Faccount"

        def press(self, key):
            pass

    class FakePage:
        url = "https://chatgpt.com/settings/account"

        def goto(self, url, **kw):
            self.url = url

        def title(self):
            return "Konto"

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, script):
            if "iframe" in script:
                return False
            return ""

        def locator(self, sel: str):
            if state["phase"] == "account" and 'aria-label*="@"' in sel:
                return FakeLoc(sel, True)
            if state["phase"] == "email_modal" and ('input[type="email"]' in sel or "submit" in sel):
                return FakeLoc(sel, True)
            if state["phase"] == "code_modal" and ("verification_code" in sel or "one-time-code" in sel or "submit" in sel):
                return FakeLoc(sel, True)
            return FakeLoc(sel, False)

    page = FakePage()
    session = BrowserSession(profile_id="p1", cdp_url="ws://127.0.0.1:9333/devtools/browser/x", debug_port=9333)
    acc = {"alias": "acc09", "email": "old@icloud.com", "password": "pw", "totp_secret": "JBSWY3DPEHPK3PXP"}

    r1 = run_change_email_flow(page, session, acc, new_email="new@icloud.com")
    assert r1.ok is False
    assert r1.status == "needs_human"
    assert r1.next_action == "email_code"

    r2 = run_change_email_flow(page, session, acc, new_email="new@icloud.com", email_code="582528")
    assert r2.ok is True
    assert r2.data.get("new_email") == "new@icloud.com"
    assert r2.data.get("logged_out_all") is True



def test_cleanup_stale_tabs_closes_only_extra_service_tabs():
    from codex_mgr.flows.common import cleanup_stale_tabs

    class FakeTab:
        def __init__(self, url: str):
            self.url = url
            self.closed = False

        def close(self):
            self.closed = True

    class FakeCtx:
        def __init__(self, pages):
            self.pages = pages

    keep = FakeTab("https://auth.openai.com/oauth/authorize?x=1")
    blank = FakeTab("about:blank")
    old_auth = FakeTab("https://auth.openai.com/log-in")
    old_cb = FakeTab("http://localhost:1455/auth/callback?code=1")
    external = FakeTab("https://example.com/")

    ctx = FakeCtx([blank, old_auth, old_cb, external, keep])
    closed = cleanup_stale_tabs(ctx, keep)
    assert closed == 3
    assert keep.closed is False
    assert external.closed is False
    assert blank.closed is True
    assert old_auth.closed is True
    assert old_cb.closed is True


def test_find_first_visible_fast_is_visible_short_circuits():
    import time
    from codex_mgr.flows.common import find_first_visible

    class FastLoc:
        def __init__(self, sel: str, hit: bool):
            self.sel = sel
            self._hit = hit
            self.first = self

        def is_visible(self) -> bool:
            return self._hit

        def wait_for(self, **kwargs):
            raise AssertionError("wait_for should not be called when is_visible is supported")

    class FastPage:
        def locator(self, sel: str):
            return FastLoc(sel, hit=(sel == "sel_9"))

    sels = [f"sel_{i}" for i in range(10)]
    t0 = time.monotonic()
    found = find_first_visible(FastPage(), sels, timeout_ms=3000)
    elapsed = time.monotonic() - t0
    assert found is not None and found.sel == "sel_9"
    assert elapsed < 0.2


def test_login_detects_direct_invalid_passkey_and_drops_stale_file(tmp_path):
    from codex_mgr.flows.login import complete_openai_auth_form

    passkey_path = tmp_path / "passkey.json"
    passkey_path.write_text('{"credentials": []}', encoding="utf-8")

    class FakeLoc:
        def __init__(self, sel: str, page):
            self.sel = sel
            self._page = page
            self.first = self

        def is_visible(self) -> bool:
            return self._page.stage == "email" and "email" in self.sel

        def fill(self, value: str):
            self._page.filled_email = value

        def press(self, key: str):
            self._page.stage = "passkey_error"
            self._page.url = "https://auth.openai.com/log-in/passkey"

    class FakePage:
        def __init__(self):
            self.stage = "email"
            self.url = "https://auth.openai.com/log-in"
            self.filled_email = None

        def title(self):
            return "Log in"

        def evaluate(self, script: str):
            if "iframe" in script:
                return False
            if self.stage == "passkey_error":
                return "Hoppla, da ist ein Fehler aufgetreten! error_code: invalid_passkey_response"
            return "Log in"

        def locator(self, sel: str):
            return FakeLoc(sel, self)

        def wait_for_timeout(self, ms: int):
            pass

    session = BrowserSession(profile_id="p1", cdp_url="ws://127.0.0.1:9333/devtools/browser/x", debug_port=9333)
    res = complete_openai_auth_form(
        FakePage(),
        session,
        {"alias": "acc09", "email": "u@example.com", "password": "secret"},
        tmp_path,
        has_passkey_attached=True,
    )
    assert res is not None
    assert res.status == "retry_without_passkey"
    assert not passkey_path.exists()
