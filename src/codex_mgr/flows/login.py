from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from codex_mgr.browser.base import BrowserSession
from codex_mgr.flows.common import (
    FlowResult,
    detect_captcha,
    find_first_visible,
    make_needs_agent,
    make_needs_human,
)
from codex_mgr.passkey import virtual_passkey_context
from codex_mgr.totp import generate_code

CHATGPT_URL = "https://chatgpt.com/"

# 100% language-independent selectors first (works in NL, DE, FR, PL, EN, RU, etc.)
LOGIN_BUTTON_SELECTORS = [
    '[data-header-auth-actions] button:first-of-type',
    'button[data-testid="login-button"]',
    'button:has-text("Log in")',
    'a:has-text("Log in")',
]

EMAIL_INPUT_SELECTORS = [
    'input[type="email"]:visible',
    'input[name="login_hint"]:visible',
    'input[name="email"]:visible',
    'input[autocomplete="email"]:visible',
    'input[autocomplete="username"]:visible',
]

SWITCH_TO_PASSWORD_SELECTORS = [
    'a[href*="/log-in/password"]',
    'button[data-action*="password"]',
    'button:has-text("Continue with password")',
    'button:has-text("Log in with password")',
    'button:has-text("Doorgaan met wachtwoord")',
    'button:has-text("Mit Passwort fortfahren")',
    'button:has-text("Continuer avec un mot de passe")',
    'button:has-text("Continuer avec le mot de passe")',
    'button:has-text("mot de passe")',
    'button:has-text("Продолжить с паролем")',
    'button:has-text("Войти с паролем")',
    'button:has-text("hasłem")',
    'button:has-text("contraseña")',
]

SWITCH_TO_PASSKEY_SELECTORS = [
    'a[href*="/log-in/passkey"]',
    'button[data-action*="passkey"]',
]

PASSWORD_INPUT_SELECTORS = [
    'input[type="password"]:visible',
    'input[name="password"]:visible',
    'input[autocomplete="current-password"]:visible',
]

OTP_INPUT_SELECTORS = [
    'input[autocomplete="one-time-code"]:visible',
    'input[name="code"]:visible',
    'input[inputmode="numeric"]:visible',
    'input[data-testid="totp-code-input"]:visible',
]


def _submit_input_form(input_locator: Any) -> None:
    """Submit the exact <form> owning input_locator (never clicks cookie banners or close buttons)."""
    for xpath in (
        'xpath=ancestor::form[1]//button[@type="submit" and (@value="validate" or @value="verify")]',
        'xpath=ancestor::form[1]//button[@type="submit" and not(@name="action") and not(@value="resend") and not(@value="close-button")]',
    ):
        try:
            btn = input_locator.locator(xpath).first
            if btn.count() > 0 and btn.is_visible():
                btn.click()
                return
        except Exception:
            continue
    input_locator.press("Enter")


def _fetch_web_session(page: Any) -> dict[str, Any] | None:
    try:
        data = page.evaluate(
            """async () => {
                const resp = await fetch('/api/auth/session', { credentials: 'include' });
                if (!resp.ok) return null;
                return await resp.json();
            }"""
        )
        if isinstance(data, dict) and data.get("user"):
            return data
        return None
    except Exception:
        return None


def _save_web_session(account_path: Path, session_data: dict[str, Any]) -> Path:
    dest = Path(account_path) / "web_session.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(session_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    os.chmod(dest, 0o600)
    return dest


def _extract_plan_info(session_data: dict[str, Any]) -> tuple[str | None, str | None]:
    account_obj = session_data.get("account") or {}
    plan = account_obj.get("planType") or account_obj.get("plan_type")
    expires = account_obj.get("subscriptionExpiresAt") or account_obj.get("subscription_expires_at")
    return (str(plan) if plan else None, str(expires) if expires else None)


def _fresh_totp(secret: str) -> str:
    code, rem = generate_code(secret)
    if rem <= 3:
        time.sleep(rem + 1)
        code, _ = generate_code(secret)
    return code


def detect_auth_terminal_error_text(body_text: str) -> tuple[str, str] | None:
    low = (body_text or "").lower()
    if "account_deactivated" in low or "deleted or deactivated" in low or "account has been deactivated" in low:
        return ("deactivated", "Аккаунт удалён или деактивирован OpenAI (account_deactivated).")
    if "account_suspended" in low or "account has been suspended" in low:
        return ("deactivated", "Аккаунт заблокирован OpenAI (account_suspended).")
    return None


def _detect_auth_terminal_error(page: Any) -> tuple[str, str] | None:
    try:
        txt = str(page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 2500)") or "")
    except Exception:
        return None
    return detect_auth_terminal_error_text(txt)


def _detect_invalid_passkey_error(page: Any) -> bool:
    try:
        txt = str(page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 2500)") or "")
    except Exception:
        try:
            txt = str(page.inner_text("body") or "")
        except Exception:
            return False
    return "invalid_passkey_response" in txt.lower()


def _drop_stale_passkey_and_retry_result(
    alias: str,
    session: BrowserSession,
    page: Any,
    account_path: Path,
) -> FlowResult:
    try:
        (account_path / "passkey.json").unlink(missing_ok=True)
    except OSError:
        pass
    return FlowResult(
        ok=False,
        status="retry_without_passkey",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message="Локальный passkey.json устарел (invalid_passkey_response) и был удалён — повторный вход по паролю + 2FA.",
        data={"stale_passkey_removed": True},
    )


def run_login_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    account_path: Path,
) -> FlowResult:
    with virtual_passkey_context(page, account_path) as has_pk:
        res = _run_login_flow_inner(page, session, account, account_path, has_passkey_attached=has_pk)
    if res.status == "retry_without_passkey":
        return _run_login_flow_inner(page, session, account, account_path, has_passkey_attached=False)
    return res


def complete_openai_auth_form(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    account_path: Path,
    *,
    has_passkey_attached: bool = False,
) -> FlowResult | None:
    """Complete the auth.openai.com login form (email -> password/passkey -> TOTP 2FA).

    Returns None on success (form submitted without terminal error or human takeover),
    or a FlowResult when human/agent intervention or terminal error occurs.
    """
    alias = account["alias"]

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA на странице входа OpenAI.",
        )

    term_err = _detect_auth_terminal_error(page)
    if term_err is not None:
        term_status, term_msg = term_err
        return FlowResult(
            ok=False,
            status=term_status,
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message=term_msg,
            data={"error_code": term_status},
        )

    used_passkey = False
    pwd_already_visible = find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=500) is not None
    otp_already_visible = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=500) is not None

    if not pwd_already_visible and not otp_already_visible:
        email_input = find_first_visible(page, EMAIL_INPUT_SELECTORS, timeout_ms=8000)
        if email_input is None:
            return make_needs_agent(
                alias,
                session,
                page,
                message="Не найдено поле ввода email на экране входа OpenAI.",
                account_path=account_path,
                screenshot_name="login_no_email",
            )

        email_input.fill(account["email"])
        _submit_input_form(email_input)

        # Wait up to 8s for redirect to either /log-in/password, /log-in/passkey, or /email-verification
        deadline_step2 = time.monotonic() + 8.0
        while time.monotonic() < deadline_step2:
            page.wait_for_timeout(250)
            if detect_captcha(page):
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="human_captcha",
                    message="Обнаружена CAPTCHA после ввода email.",
                )
            if _detect_invalid_passkey_error(page):
                return _drop_stale_passkey_and_retry_result(alias, session, page, account_path)
            if find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=100) is not None:
                break
            cur_step2 = str(page.url or "").lower()
            inline_pw_switch = find_first_visible(page, SWITCH_TO_PASSWORD_SELECTORS, timeout_ms=100)
            if inline_pw_switch is not None and "email-verification" not in cur_step2:
                inline_pw_switch.click()
                page.wait_for_timeout(600)
                continue
            if "email-verification" in cur_step2:
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=8000)
                except Exception:
                    pass
                pw_switch = None
                pk_switch = None
                ev_deadline = time.monotonic() + 8.0
                while time.monotonic() < ev_deadline:
                    if detect_captcha(page):
                        return make_needs_human(
                            alias,
                            session,
                            page,
                            next_action="human_captcha",
                            message="Обнаружена CAPTCHA на странице проверки email.",
                        )
                    if has_passkey_attached:
                        pk_switch = find_first_visible(page, SWITCH_TO_PASSKEY_SELECTORS, timeout_ms=150)
                        if pk_switch is not None:
                            break
                    if find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=100) is not None:
                        break
                    pw_switch = find_first_visible(page, SWITCH_TO_PASSWORD_SELECTORS, timeout_ms=150)
                    if pw_switch is not None:
                        break
                    page.wait_for_timeout(200)
                if pk_switch is not None:
                    # Re-attach virtual authenticator directly on auth.openai.com (cross-origin resets WebAuthn)
                    with virtual_passkey_context(page, account_path):
                        pk_switch.click()
                        pk_deadline = time.monotonic() + 4.0
                        while time.monotonic() < pk_deadline:
                            page.wait_for_timeout(250)
                            if _detect_invalid_passkey_error(page):
                                return _drop_stale_passkey_and_retry_result(alias, session, page, account_path)
                            cur_pk = str(page.url or "").lower()
                            if "/auth/callback" in cur_pk or ("chatgpt.com" in cur_pk and "/auth/login" not in cur_pk):
                                break
                    if _detect_invalid_passkey_error(page):
                        return _drop_stale_passkey_and_retry_result(alias, session, page, account_path)
                    used_passkey = True
                    break
                if pw_switch is not None:
                    pw_switch.click()
                    page.wait_for_timeout(600)
                    break
                if find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=200) is not None:
                    break
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="email_code",
                    message="OpenAI требует код с почты (нет ссылки входа по паролю) — введите код в открытом окне.",
                )

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA перед вводом пароля.",
        )

    if _detect_invalid_passkey_error(page):
        return _drop_stale_passkey_and_retry_result(alias, session, page, account_path)

    if not used_passkey and not otp_already_visible:
        pwd_input = find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=5000)
        if pwd_input is None:
            if _detect_invalid_passkey_error(page):
                return _drop_stale_passkey_and_retry_result(alias, session, page, account_path)
            cur_after_email = (page.url or "").lower()
            if (
                "/auth/callback" in cur_after_email
                or ("chatgpt.com" in cur_after_email and "/auth/login" not in cur_after_email)
            ):
                return None
            return make_needs_agent(
                alias,
                session,
                page,
                message="Не найдено поле пароля после ввода email.",
                account_path=account_path,
                screenshot_name="login_no_password",
            )

        pwd_url_before = str(page.url or "")
        pwd_input.fill(account["password"])
        _submit_input_form(pwd_input)
        # Wait dynamically for transition off password screen (OTP, callback, consent, or error)
        post_pwd_deadline = time.monotonic() + 8.0
        otp_input = None
        while time.monotonic() < post_pwd_deadline:
            page.wait_for_timeout(200)
            if detect_captcha(page):
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="human_captcha",
                    message="Обнаружена CAPTCHA после ввода пароля.",
                )
            term_err = _detect_auth_terminal_error(page)
            if term_err is not None:
                term_status, term_msg = term_err
                return FlowResult(
                    ok=False,
                    status=term_status,
                    account=alias,
                    profile_id=session.profile_id,
                    cdp_url=session.cdp_url,
                    current_url=str(page.url),
                    next_action="none",
                    message=term_msg,
                    data={"error_code": term_status},
                )
            otp_input = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=100)
            if otp_input is not None:
                break
            cur_post_pwd = str(page.url or "")
            cur_post_low = cur_post_pwd.lower()
            if (
                "/auth/callback" in cur_post_low
                or "consent" in cur_post_low
                or "choose-an-account" in cur_post_low
                or ("chatgpt.com" in cur_post_low and "/auth/login" not in cur_post_low)
            ):
                break
            if cur_post_pwd != pwd_url_before and "/log-in/password" not in cur_post_low:
                # Give the new screen a brief moment to render its input
                otp_input = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=800)
                break
    else:
        otp_input = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=4000)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA после ввода пароля.",
        )

    term_err = _detect_auth_terminal_error(page)
    if term_err is not None:
        term_status, term_msg = term_err
        return FlowResult(
            ok=False,
            status=term_status,
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message=term_msg,
            data={"error_code": term_status},
        )

    # Handle MFA / TOTP challenge (language-independent via URL + input attributes)
    if otp_input is None:
        otp_input = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=500)
    if otp_input is not None:
        cur_url_low = str(page.url or "").lower()
        is_email_otp = "email-verification" in cur_url_low
        if is_email_otp:
            return make_needs_human(
                alias,
                session,
                page,
                next_action="email_code",
                message="OpenAI запросил одноразовый код с почты после пароля — введите код в открытом окне.",
            )

        if not account.get("totp_secret"):
            return make_needs_human(
                alias,
                session,
                page,
                next_action="email_code",
                message="OpenAI запросил 2FA/код, но totp_secret не задан в vault.db.",
            )

        otp_url_before = str(page.url or "")
        code = _fresh_totp(account["totp_secret"])
        otp_input.fill(code)
        _submit_input_form(otp_input)
        post_otp_deadline = time.monotonic() + 5.0
        while time.monotonic() < post_otp_deadline:
            page.wait_for_timeout(200)
            term_err = _detect_auth_terminal_error(page)
            if term_err is not None:
                term_status, term_msg = term_err
                return FlowResult(
                    ok=False,
                    status=term_status,
                    account=alias,
                    profile_id=session.profile_id,
                    cdp_url=session.cdp_url,
                    current_url=str(page.url),
                    next_action="none",
                    message=term_msg,
                    data={"error_code": term_status},
                )
            if str(page.url or "") != otp_url_before:
                break
            if find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=100) is None:
                break

    term_err = _detect_auth_terminal_error(page)
    if term_err is not None:
        term_status, term_msg = term_err
        return FlowResult(
            ok=False,
            status=term_status,
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message=term_msg,
            data={"error_code": term_status},
        )

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA после ввода 2FA.",
        )

    return None


def _run_login_flow_inner(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    account_path: Path,
    *,
    has_passkey_attached: bool = False,
) -> FlowResult:
    alias = account["alias"]
    page.goto(CHATGPT_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA/Turnstile на ChatGPT — пройдите вручную в открытом окне.",
        )

    existing_session = _fetch_web_session(page)
    if existing_session:
        _save_web_session(account_path, existing_session)
        plan, expires = _extract_plan_info(existing_session)
        now = datetime.now(timezone.utc)
        return FlowResult(
            ok=True,
            status="ok",
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message="Аккаунт уже авторизован в профиле AliasMode; сессия сохранена.",
            data={
                "already_logged_in": True,
                "plan_type": plan,
                "subscription_expires_at": expires,
                "first_login_at": account.get("first_login_at") or now.isoformat(),
                "email_change_after": account.get("email_change_after") or (now + timedelta(hours=24)).isoformat(),
                "session_email": (existing_session.get("user") or {}).get("email"),
            },
        )

    if find_first_visible(page, EMAIL_INPUT_SELECTORS, timeout_ms=1000) is None:
        login_btn = find_first_visible(page, LOGIN_BUTTON_SELECTORS, timeout_ms=5000)
        if login_btn is not None:
            try:
                login_btn.click(timeout=5000)
                page.wait_for_timeout(1800)
            except Exception:
                page.goto("https://chatgpt.com/auth/login", wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(1500)
        else:
            page.goto("https://chatgpt.com/auth/login", wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)

    auth_err = complete_openai_auth_form(
        page,
        session,
        account,
        account_path,
        has_passkey_attached=has_passkey_attached,
    )
    if auth_err is not None:
        return auth_err

    try:
        page.wait_for_url("https://chatgpt.com/**", timeout=12000)
    except Exception:
        pass
    page.wait_for_timeout(2000)

    web_session = _fetch_web_session(page)
    if not web_session:
        term_err = _detect_auth_terminal_error(page)
        if term_err is not None:
            term_status, term_msg = term_err
            return FlowResult(
                ok=False,
                status=term_status,
                account=alias,
                profile_id=session.profile_id,
                cdp_url=session.cdp_url,
                current_url=str(page.url),
                next_action="none",
                message=term_msg,
                data={"error_code": term_status},
            )
        return make_needs_agent(
            alias,
            session,
            page,
            message="Вход не подтвердился через /api/auth/session — проверьте экран браузера.",
            account_path=account_path,
            screenshot_name="login_unverified",
        )

    _save_web_session(account_path, web_session)
    plan, expires = _extract_plan_info(web_session)
    now = datetime.now(timezone.utc)
    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message="Вход выполнен успешно; сессия сохранена и запущен таймер отлёжки 24ч.",
        data={
            "already_logged_in": False,
            "plan_type": plan,
            "subscription_expires_at": expires,
            "first_login_at": account.get("first_login_at") or now.isoformat(),
            "email_change_after": account.get("email_change_after") or (now + timedelta(hours=24)).isoformat(),
            "session_email": (web_session.get("user") or {}).get("email"),
        },
    )
