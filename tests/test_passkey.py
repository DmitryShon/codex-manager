from __future__ import annotations

import os
import stat
from pathlib import Path

from codex_mgr.browser.base import BrowserSession
from codex_mgr.flows.passkey import run_bind_passkey_flow
from codex_mgr.passkey import (
    attach_virtual_authenticator,
    has_passkey,
    load_passkey_bundle,
    sanitize_credentials_summary,
    save_passkey_bundle,
    virtual_passkey_context,
)


def test_passkey_storage_permissions_and_sanitization(tmp_path: Path):
    assert has_passkey(tmp_path) is False
    creds = [
        {
            "credentialId": "cred_secret_id_1234567890",
            "isResidentKey": True,
            "rpId": "auth.openai.com",
            "privateKey": "SUPER_SECRET_PKCS8_KEY",
            "userHandle": "user123",
            "signCount": 1,
            "userName": "u@example.com",
        }
    ]
    dest = save_passkey_bundle(tmp_path, creds)
    assert dest.exists()
    mode = stat.S_IMODE(os.stat(dest).st_mode)
    assert mode == 0o600
    assert has_passkey(tmp_path) is True

    loaded = load_passkey_bundle(tmp_path)
    assert loaded is not None
    assert loaded["credentials"][0]["credentialId"] == "cred_secret_id_1234567890"

    summary = sanitize_credentials_summary(creds)
    assert "SUPER_SECRET_PKCS8_KEY" not in str(summary)
    assert summary[0]["rp_id"] == "auth.openai.com"


def test_virtual_passkey_context_loads_and_persists_updated_sign_count(tmp_path: Path):
    save_passkey_bundle(
        tmp_path,
        [
            {
                "credentialId": "cid1",
                "isResidentKey": True,
                "rpId": "auth.openai.com",
                "privateKey": "KEY_DATA",
                "signCount": 1,
            }
        ],
    )

    calls: list[tuple[str, dict | None]] = []

    class FakeCDP:
        def send(self, method: str, params: dict | None = None):
            calls.append((method, params))
            if method == "WebAuthn.addVirtualAuthenticator":
                return {"authenticatorId": "auth-1"}
            if method == "WebAuthn.getCredentials":
                return {
                    "credentials": [
                        {
                            "credentialId": "cid1",
                            "isResidentKey": True,
                            "rpId": "auth.openai.com",
                            "privateKey": "KEY_DATA",
                            "signCount": 2,
                        }
                    ]
                }
            return {}

        def detach(self):
            calls.append(("detach", None))

    class FakeCtx:
        def new_cdp_session(self, page):
            return FakeCDP()

    class FakePage:
        context = FakeCtx()

    with virtual_passkey_context(FakePage(), tmp_path) as attached:
        assert attached is True

    methods = [m for m, _ in calls]
    assert "WebAuthn.enable" in methods
    assert "WebAuthn.addVirtualAuthenticator" in methods
    assert "WebAuthn.addCredential" in methods
    assert "WebAuthn.getCredentials" in methods
    assert "WebAuthn.removeVirtualAuthenticator" in methods
    assert "detach" in methods

    reloaded = load_passkey_bundle(tmp_path)
    assert reloaded is not None
    assert reloaded["credentials"][0]["signCount"] == 2


def test_bind_passkey_flow_registers_and_never_leaks_private_key(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("codex_mgr.flows.common.notify_macos", lambda *a, **k: None)

    created = {"done": False}

    class FakeCDP:
        def send(self, method: str, params: dict | None = None):
            if method == "WebAuthn.addVirtualAuthenticator":
                return {"authenticatorId": "auth-99"}
            if method == "WebAuthn.getCredentials":
                if not created["done"]:
                    return {"credentials": []}
                return {
                    "credentials": [
                        {
                            "credentialId": "new_cred_abc123456789",
                            "isResidentKey": True,
                            "rpId": "auth.openai.com",
                            "privateKey": "PRIVATE_KEY_MUST_NOT_LEAK",
                            "signCount": 0,
                            "userName": "u@example.com",
                        }
                    ]
                }
            return {}

        def detach(self):
            pass

    class FakeCtx:
        def new_cdp_session(self, page):
            return FakeCDP()

    class FakeLoc:
        def __init__(self, visible: bool, on_click=None):
            self._visible = visible
            self._on_click = on_click
            self.first = self

        def wait_for(self, state="visible", timeout=1000):
            if not self._visible:
                raise TimeoutError("not visible")

        def click(self):
            if self._on_click:
                self._on_click()

        def input_value(self):
            return ""

        def fill(self, val):
            pass

    class FakePage:
        url = "https://chatgpt.com/settings/security?view=passkeys"
        context = FakeCtx()

        def goto(self, url, **kw):
            self.url = url

        def title(self):
            return "Security"

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, script):
            if "iframe" in script:
                return False
            return ""

        def locator(self, sel: str):
            if "Toevoegen" in sel or "Add" in sel:
                return FakeLoc(True, on_click=lambda: created.__setitem__("done", True))
            return FakeLoc(False)

    session = BrowserSession(profile_id="p1", cdp_url="ws://127.0.0.1:9333/devtools/browser/x", debug_port=9333)
    res = run_bind_passkey_flow(FakePage(), session, {"alias": "acc09", "email": "u@example.com"}, tmp_path)

    assert res.ok is True
    assert res.status == "ok"
    assert has_passkey(tmp_path) is True
    assert "PRIVATE_KEY_MUST_NOT_LEAK" not in str(res.to_dict())
    assert res.data["new_credentials_count"] == 1


def test_clear_passkeys_flow_removes_all_and_deletes_local_file(tmp_path: Path, monkeypatch):
    from codex_mgr.flows.passkey import run_clear_passkeys_flow

    monkeypatch.setattr("codex_mgr.flows.common.notify_macos", lambda *a, **k: None)
    save_passkey_bundle(
        tmp_path,
        [
            {
                "credentialId": "cid_local",
                "isResidentCredential": True,
                "rpId": "openai.com",
                "privateKey": "SECRET_KEY",
                "signCount": 1,
            }
        ],
    )
    assert has_passkey(tmp_path) is True

    state = {"remaining": 2, "menu_open": False, "confirm_open": False}

    class FakeLoc:
        def __init__(self, kind: str):
            self._kind = kind
            self.first = self

        def count(self):
            if self._kind == "actions":
                return state["remaining"]
            if self._kind == "menu":
                return 2 if state["menu_open"] else 0
            return 1 if state["confirm_open"] else 0

        def nth(self, idx: int):
            return self

        def wait_for(self, state_name="visible", timeout=1000, **kw):
            if self._kind == "confirm" and not state["confirm_open"]:
                raise TimeoutError("not visible")
            if self._kind == "hidden":
                raise TimeoutError("not visible")

        def click(self):
            if self._kind == "actions":
                state["menu_open"] = True
            elif self._kind == "menu":
                state["menu_open"] = False
                state["confirm_open"] = True
            elif self._kind == "confirm":
                state["confirm_open"] = False
                state["remaining"] = max(0, state["remaining"] - 1)

    class FakePage:
        url = "https://chatgpt.com/settings/security?view=passkeys"

        def goto(self, url, **kw):
            self.url = url

        def title(self):
            return "Security"

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, script):
            if "iframe" in script:
                return False
            return ""

        def locator(self, sel: str):
            if "aria-label" in sel and "svg" in sel:
                return FakeLoc("actions")
            if "menuitem" in sel:
                return FakeLoc("menu")
            if "dialog" in sel or "Entfernen" in sel or "submit" in sel:
                return FakeLoc("confirm")
            return FakeLoc("hidden")

    session = BrowserSession(profile_id="p1", cdp_url="ws://127.0.0.1:9333/devtools/browser/x", debug_port=9333)
    res = run_clear_passkeys_flow(FakePage(), session, {"alias": "acc09", "email": "u@example.com"}, tmp_path)

    assert res.ok is True
    assert res.data["removed_count"] == 2
    assert res.data["remaining_count"] == 0
    assert res.data["local_passkey_removed"] is True
    assert has_passkey(tmp_path) is False

