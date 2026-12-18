from __future__ import annotations

import re
import time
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
from codex_mgr.flows.login import (
    PASSWORD_INPUT_SELECTORS,
    SWITCH_TO_PASSKEY_SELECTORS,
    SWITCH_TO_PASSWORD_SELECTORS,
    _submit_input_form,
)
from codex_mgr.passkey import virtual_passkey_context
from codex_mgr.totp import build_otpauth_uri, extract_secret, generate_code, save_qr_png

SECURITY_URL = "https://chatgpt.com/settings/security"

AUTH_APP_SWITCH_XPATH = (
    'xpath=//div[.//text()[normalize-space()="Authenticator app"] '
    'and not(.//text()[normalize-space()="Text message"])]//button[@role="switch"]'
)

AUTH_APP_SWITCH_SELECTORS = [
    AUTH_APP_SWITCH_XPATH,
    (
        'xpath=//div[.//*[contains(translate(normalize-space(.), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "authenticator")] '
        'and count(.//button[@role="switch"])=1]//button[@role="switch"]'
    ),
    (
        'xpath=//div[.//*[contains(., "(MFA)")] and count(.//button[@role="switch"])>=1]'
        '[not(.//div[.//*[contains(., "(MFA)")] and count(.//button[@role="switch"])>=1])]'
        '//button[@role="switch"]'
    ),
]

MFA_DISABLE_SELECTORS = [
    'button:has-text("Turn off")',
    'button:has-text("Disable")',
    'button:has-text("Отключить")',
]

MFA_ENABLE_SELECTORS = [
    'button:has-text("Enable")',
    'button:has-text("Turn on")',
    'button:has-text("Set up")',
    'button:has-text("Включить")',
]

MANUAL_SECRET_TOGGLE_SELECTORS = [
    '[role="dialog"] button:has-text("Sleutel")',
    '[role="dialog"] button:has-text("Key")',
    '[role="dialog"] button:has-text("Schlüssel")',
    '[role="dialog"] button:has-text("Clé")',
    '[role="dialog"] button:has-text("Klucz")',
    '[role="dialog"] button:has-text("Clave")',
    '[role="dialog"] button:has-text("Chiave")',
    '[role="dialog"] button:has-text("Ключ")',
    '[role="dialog"] [role="tab"]',
    'xpath=//*[@role="dialog" or @role="alertdialog"]//form//button[@type="button" and following::input[@autocomplete="one-time-code" or @inputmode="numeric"]]',
    'button:has-text("Trouble scanning")',
    'button:has-text("Can\'t scan")',
    'button:has-text("Enter code manually")',
    'a:has-text("Trouble scanning")',
]

OTP_INPUT_SELECTORS = [
    'input[name="code"]',
    'input[autocomplete="one-time-code"]',
    'input[inputmode="numeric"]',
    'input[placeholder*="code" i]',
]

INTRO_CONTINUE_SELECTORS = [
    '[role="dialog"] button:has-text("Continue")',
    '[role="dialog"] button:has-text("Doorgaan")',
    '[role="dialog"] button:has-text("Weiter")',
    '[role="dialog"] button:has-text("Continuer")',
    '[role="dialog"] button:has-text("Kontynuuj")',
    '[role="dialog"] button:has-text("Продолжить")',
    '[role="dialog"] button:has-text("Continuar")',
    '[role="dialog"] button:has-text("Continua")',
]

CONFIRM_BUTTON_SELECTORS = [
    '[role="dialog"] button[type="submit"]',
    '[role="alertdialog"] button[type="submit"]',
    'button[type="submit"]',
    'button:has-text("Continue")',
    'button:has-text("Doorgaan")',
    'button:has-text("Verify")',
    'button:has-text("Verifiëren")',
    'button:has-text("Confirm")',
    'button:has-text("Bevestigen")',
    'button:has-text("Weiter")',
    'button:has-text("Продолжить")',
]

BASE32_RE = re.compile(r"\b([A-Z2-7]{16,64})\b")
BASE32_GROUPED_RE = re.compile(r"\b((?:[A-Z2-7]{4}[\s-]){3,15}[A-Z2-7]{4})\b")

FORM_ERROR_MARKERS = (
    "invalid code",
    "incorrect code",
    "code is invalid",
    "code has expired",
    "expired code",
    "something went wrong",
    "try again",
    "неверный код",
    "ongeldige code",
    "onjuiste code",
    "ungültiger code",
    "code invalide",
)


def _fresh_totp(secret: str) -> str:
    code, rem = generate_code(secret)
    if rem <= 3:
        time.sleep(rem + 1)
        code, _ = generate_code(secret)
    return code


def _page_has_mfa_error(page: Any) -> str | None:
    try:
        alert_txt = str(
            page.evaluate(
                """() => {
                    const alerts = Array.from(document.querySelectorAll('[role="alert"], [aria-live="assertive"], .error-message'));
                    return alerts.map(el => (el.innerText || '').trim()).filter(Boolean).join(' | ');
                }"""
            )
            or ""
        ).strip()
        if alert_txt:
            low_alert = alert_txt.lower()
            if any(m in low_alert for m in FORM_ERROR_MARKERS) or "invalid" in low_alert or "error" in low_alert:
                return alert_txt[:200]
        body = str(page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 2500)") or "")
        low_body = body.lower()
        for m in FORM_ERROR_MARKERS:
            if m in low_body:
                return m
    except Exception:
        return None
    return None


def _extract_secret_from_page(page: Any) -> str | None:
    try:
        otpauth = page.evaluate(
            """() => {
                const links = Array.from(document.querySelectorAll('a[href^="otpauth://"]'));
                if (links.length) return links[0].href;
                const roInputs = Array.from(document.querySelectorAll('[role="dialog"] input[readonly], [role="alertdialog"] input[readonly]'));
                for (const el of roInputs) {
                    const val = (el.value || '').trim();
                    if (val.replace(/[\\s-]/g, '').length >= 16) return val;
                }
                const codeEls = Array.from(document.querySelectorAll('code, pre, kbd, [data-testid*="secret"], [class*="secret"]'));
                for (const el of codeEls) {
                    const txt = (el.innerText || '').trim();
                    if (txt.replace(/[\\s-]/g, '').length >= 16) return txt;
                }
                return null;
            }"""
        )
        if otpauth:
            return extract_secret(str(otpauth))
    except Exception:
        pass

    try:
        dialog_txt = str(
            page.evaluate(
                """() => {
                    const d = document.querySelector('[role="dialog"], [role="alertdialog"]');
                    return d ? (d.innerText || '') : (document.body ? document.body.innerText : '');
                }"""
            )
            or ""
        )
        for rx in (BASE32_RE, BASE32_GROUPED_RE):
            match = rx.search(dialog_txt)
            if match:
                return extract_secret(match.group(1))
    except Exception:
        pass
    return None


def _handle_reauth_if_needed(
    page: Any,
    account: dict[str, Any],
    *,
    account_path: Path | None = None,
    has_passkey_attached: bool = False,
) -> None:
    """Handle auth.openai.com step-up re-authentication (prefer passkey if loaded, else password)."""
    if "auth.openai.com" not in str(page.url or "").lower():
        return
    if "auth.openai.com/sso" in str(page.url or "").lower():
        from codex_mgr.flows.passkey import click_sso_email_if_needed

        click_sso_email_if_needed(page)
    used_passkey = False
    if "email-verification" in str(page.url or "").lower():
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if has_passkey_attached:
                pk_switch = find_first_visible(page, SWITCH_TO_PASSKEY_SELECTORS, timeout_ms=400)
                if pk_switch is not None:
                    # Re-attach directly on auth.openai.com so cross-origin navigation doesn't drop WebAuthn
                    with virtual_passkey_context(page, account_path):
                        pk_switch.click()
                        page.wait_for_timeout(3500)
                        if "log-in/passkey" in str(page.url or "").lower():
                            pk_go = find_first_visible(page, ['button[type="submit"]', 'main button'], timeout_ms=2500)
                            if pk_go is not None:
                                pk_go.click()
                                page.wait_for_timeout(3500)
                    used_passkey = True
                    break
            if find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=300) is not None:
                break
            pw_switch = find_first_visible(page, SWITCH_TO_PASSWORD_SELECTORS, timeout_ms=600)
            if pw_switch is not None:
                pw_switch.click()
                page.wait_for_timeout(1500)
                break
            page.wait_for_timeout(300)

    if not used_passkey:
        pwd_input = find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=6000)
        if pwd_input is not None and account.get("password"):
            pwd_input.fill(account["password"])
            _submit_input_form(pwd_input)
            page.wait_for_timeout(3000)

        if "auth.openai.com" in str(page.url or "").lower() and "email-verification" not in str(page.url or "").lower():
            otp_input = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=3000)
            if otp_input is not None and account.get("totp_secret"):
                otp_input.fill(_fresh_totp(account["totp_secret"]))
                _submit_input_form(otp_input)
                page.wait_for_timeout(3000)

    # Wait up to 12s for redirect back to chatgpt.com
    ret_deadline = time.monotonic() + 12.0
    while time.monotonic() < ret_deadline:
        if "chatgpt.com" in str(page.url or "").lower():
            page.wait_for_timeout(1500)
            break
        page.wait_for_timeout(400)


def run_rotate_2fa_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    account_path: Path,
) -> FlowResult:
    with virtual_passkey_context(page, account_path) as has_pk:
        return _run_rotate_2fa_flow_inner(page, session, account, account_path, has_passkey_attached=has_pk)


def _run_rotate_2fa_flow_inner(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    account_path: Path,
    *,
    has_passkey_attached: bool = False,
) -> FlowResult:
    alias = account["alias"]
    page.goto(SECURITY_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA в Settings → Security.",
        )

    # Step 1: Disable all existing Authenticator app factors (purchased accounts can have 2+)
    for _ in range(5):
        auth_switch = find_first_visible(page, AUTH_APP_SWITCH_SELECTORS, timeout_ms=4500)
        disable_btn = None
        if auth_switch is not None:
            is_checked = (
                str(auth_switch.get_attribute("aria-checked") or "").lower() == "true"
                or str(auth_switch.get_attribute("data-state") or "").lower() == "checked"
            )
            if not is_checked:
                break
            disable_btn = auth_switch
        else:
            disable_btn = find_first_visible(page, MFA_DISABLE_SELECTORS, timeout_ms=3000)
            if disable_btn is None:
                break

        disable_btn.click()
        page.wait_for_timeout(3000)
        if "auth.openai.com" in str(page.url or "").lower():
            _handle_reauth_if_needed(page, account, account_path=account_path, has_passkey_attached=has_passkey_attached)
            if "auth.openai.com" in str(page.url or "").lower() and "email-verification" in str(page.url or "").lower():
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="email_code",
                    message="OpenAI запросил код подтверждения с почты при отключении старой 2FA.",
                )

        confirm_btn = find_first_visible(page, CONFIRM_BUTTON_SELECTORS + MFA_DISABLE_SELECTORS, timeout_ms=3500)
        otp_input = (
            None
            if "auth.openai.com" in str(page.url or "").lower()
            else find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=2000)
        )
        if otp_input is not None:
            if not account.get("totp_secret"):
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="email_code",
                    message="Для отключения старой 2FA требуется текущий TOTP-код, но секрет отсутствует.",
                )
            old_code = _fresh_totp(account["totp_secret"])
            otp_input.fill(old_code)
            if confirm_btn is not None:
                confirm_btn.click()
            else:
                otp_input.press("Enter")
            page.wait_for_timeout(2500)
        elif confirm_btn is not None:
            confirm_btn.click()
            page.wait_for_timeout(3000)

        if "auth.openai.com" in str(page.url or "").lower():
            _handle_reauth_if_needed(page, account, account_path=account_path, has_passkey_attached=has_passkey_attached)
            if "auth.openai.com" in str(page.url or "").lower() and "email-verification" in str(page.url or "").lower():
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="email_code",
                    message="OpenAI запросил код подтверждения с почты после подтверждения отключения 2FA.",
                )
        if auth_switch is None:
            break

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA при переключении 2FA.",
        )

    # Step 2: Enable new MFA (modern switch or legacy button)
    enable_btn = None
    auth_switch2 = find_first_visible(page, AUTH_APP_SWITCH_SELECTORS, timeout_ms=4500)
    if auth_switch2 is not None:
        is_checked2 = (
            str(auth_switch2.get_attribute("aria-checked") or "").lower() == "true"
            or str(auth_switch2.get_attribute("data-state") or "").lower() == "checked"
        )
        if not is_checked2:
            enable_btn = auth_switch2
    if enable_btn is None:
        enable_btn = find_first_visible(page, MFA_ENABLE_SELECTORS, timeout_ms=4000)
    if enable_btn is None:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Не найден переключатель/кнопка включения Authenticator app в Settings → Security.",
            account_path=account_path,
            screenshot_name="rotate_2fa_no_enable",
        )

    enable_btn.click()
    page.wait_for_timeout(2500)
    _handle_reauth_if_needed(page, account, account_path=account_path, has_passkey_attached=has_passkey_attached)

    if "auth.openai.com" in str(page.url or "").lower() and "email-verification" in str(page.url or "").lower():
        return make_needs_human(
            alias,
            session,
            page,
            next_action="email_code",
            message="OpenAI запросил код подтверждения с почты для включения новой 2FA — введите код в открытом окне.",
        )

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA при настройке новой 2FA.",
        )

    # OpenAI may show an intermediate "Set up an authenticator app" intro modal (Apple Passwords / Google / Microsoft + Continue)
    if find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=800) is None:
        intro_continue = find_first_visible(page, INTRO_CONTINUE_SELECTORS, timeout_ms=2500)
        if intro_continue is not None:
            intro_continue.click()
            page.wait_for_timeout(1500)

    toggle_manual = find_first_visible(page, MANUAL_SECRET_TOGGLE_SELECTORS, timeout_ms=3000)
    if toggle_manual is not None:
        toggle_manual.click()
        page.wait_for_timeout(1000)

    new_secret = _extract_secret_from_page(page)
    if not new_secret:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Не удалось автоматически извлечь новый Base32-секрет 2FA — подключитесь к открытому окну.",
            account_path=account_path,
            screenshot_name="rotate_2fa_no_secret",
        )

    otp_input2 = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=2000)
    if otp_input2 is None:
        # New 3-step OpenAI modal: after viewing Key/QR, click Continue/Doorgaan to reach the 6-digit code input
        next_step = find_first_visible(page, INTRO_CONTINUE_SELECTORS, timeout_ms=2500)
        if next_step is not None:
            next_step.click()
            page.wait_for_timeout(1500)
        otp_input2 = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=5000)
    if otp_input2 is None:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Секрет 2FA извлечён, но не найдено поле для подтверждения 6-значного кода.",
            account_path=account_path,
            screenshot_name="rotate_2fa_no_otp_input",
        )

    new_code = _fresh_totp(new_secret)
    otp_input2.fill(new_code)
    confirm2 = find_first_visible(page, CONFIRM_BUTTON_SELECTORS, timeout_ms=4000)
    if confirm2 is not None:
        confirm2.click()
    else:
        otp_input2.press("Enter")
    page.wait_for_timeout(2500)

    # Verify OpenAI actually accepted the new 2FA code before overwriting totp_secret in vault.db
    err_text = _page_has_mfa_error(page)
    still_asking_otp = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=1500) is not None
    if err_text or still_asking_otp:
        reason = f"ошибка OpenAI ({err_text})" if err_text else "форма ввода кода 2FA не закрылась"
        return make_needs_agent(
            alias,
            session,
            page,
            message=f"Подтверждение новой 2FA не прошло ({reason}) — старый totp_secret в vault.db сохранён нетронутым.",
            account_path=account_path,
            screenshot_name="rotate_2fa_verify_failed",
        )

    uri = build_otpauth_uri(new_secret, account["email"])
    qr_path = save_qr_png(uri, Path(account_path) / "2fa_qr.png")

    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message="2FA успешно обновлена, новый секрет и QR-код сохранены.",
        data={
            "totp_secret": new_secret,
            "qr_path": str(qr_path),
        },
    )
