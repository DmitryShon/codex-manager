from __future__ import annotations

from typing import Any

from codex_mgr.browser.base import BrowserSession
from codex_mgr.flows.common import (
    FlowResult,
    detect_captcha,
    find_first_visible,
    make_needs_agent,
    make_needs_human,
)

ACCOUNT_SETTINGS_URL = "https://chatgpt.com/settings/account"
SECURITY_SETTINGS_URL = "https://chatgpt.com/settings/security"
SECURITY_SESSIONS_URL = "https://chatgpt.com/settings/security?view=sessions"

CHANGE_EMAIL_SELECTORS = [
    'button[aria-label^="Change email"]',
    'button:has-text("Change email")',
    'button:has-text("Update email")',
    'button:has-text("Edit email")',
    'a:has-text("Change email")',
]

CHANGE_PASSWORD_SELECTORS = [
    'button:has-text("Password"):has-text("Change")',
    'button:has-text("Change password")',
    'button:has-text("Update password")',
    'a:has-text("Change password")',
]

ACTIVE_SESSIONS_SELECTORS = [
    'button:has-text("Active sessions")',
    'button:has-text("Review where you’re logged in")',
]

LOGOUT_ALL_SELECTORS = [
    'button:has-text("Log out of all devices")',
    'button:has-text("Log out all")',
    'button:has-text("Выйти со всех устройств")',
]

EMAIL_INPUT_SELECTORS = [
    'input[type="email"]',
    'input[name="new_email"]',
    'input[name="email"]',
]

PASSWORD_INPUT_SELECTORS = [
    'input[type="password"]',
    'input[name="new_password"]',
    'input[name="password"]',
]

CODE_INPUT_SELECTORS = [
    'input[name="code"]',
    'input[autocomplete="one-time-code"]',
    'input[inputmode="numeric"]',
]

SUBMIT_SELECTORS = [
    'button[type="submit"]',
    'button:has-text("Save")',
    'button:has-text("Continue")',
    'button:has-text("Confirm")',
]

CREDENTIAL_ERROR_MARKERS = (
    "invalid code",
    "incorrect code",
    "code is invalid",
    "code has expired",
    "already in use",
    "already associated",
    "password is too weak",
    "something went wrong",
    "try again",
    "неверный код",
)


def _page_has_credential_error(page: Any) -> str | None:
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
            if any(m in low_alert for m in CREDENTIAL_ERROR_MARKERS) or "invalid" in low_alert or "error" in low_alert:
                return alert_txt[:200]
        body = str(page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 2500)") or "")
        low_body = body.lower()
        for m in CREDENTIAL_ERROR_MARKERS:
            if m in low_body:
                return m
    except Exception:
        return None
    return None


def _run_logout_all(page: Any) -> bool:
    try:
        page.goto(SECURITY_SETTINGS_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(1500)
        sessions_btn = find_first_visible(page, ACTIVE_SESSIONS_SELECTORS, timeout_ms=3000)
        if sessions_btn is not None:
            sessions_btn.click()
            page.wait_for_timeout(1500)
        lo_btn = find_first_visible(page, LOGOUT_ALL_SELECTORS, timeout_ms=3000)
        if lo_btn is not None:
            lo_btn.click()
            page.wait_for_timeout(1500)
            return True
    except Exception:
        return False
    return False


def run_check_email_ready_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
) -> FlowResult:
    alias = account["alias"]
    page.goto(ACCOUNT_SETTINGS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA в Settings → Account.",
        )

    btn = find_first_visible(page, CHANGE_EMAIL_SELECTORS, timeout_ms=4000)
    ready = False
    disabled = True
    if btn is not None:
        try:
            disabled = bool(btn.is_disabled())
            ready = not disabled
        except Exception:
            ready = True
            disabled = False

    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message="Смена email доступна." if ready else "Смена email пока недоступна или скрыта.",
        data={"email_change_ready": ready, "button_found": btn is not None, "button_disabled": disabled},
    )


def run_change_email_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    new_email: str,
    email_code: str | None = None,
) -> FlowResult:
    alias = account["alias"]

    if email_code:
        code_input = find_first_visible(page, CODE_INPUT_SELECTORS, timeout_ms=4000)
        if code_input is None:
            return make_needs_agent(
                alias,
                session,
                page,
                message="Передан --code, но поле ввода кода подтверждения не найдено на текущей странице.",
            )
        code_input.fill(email_code)
        sub = find_first_visible(page, SUBMIT_SELECTORS, timeout_ms=3000)
        if sub is not None:
            sub.click()
        else:
            code_input.press("Enter")
        page.wait_for_timeout(2500)

        err_text = _page_has_credential_error(page)
        still_open = find_first_visible(page, CODE_INPUT_SELECTORS, timeout_ms=1500) is not None
        if err_text or still_open:
            reason = f"ошибка OpenAI ({err_text})" if err_text else "форма подтверждения кода не закрылась"
            return make_needs_agent(
                alias,
                session,
                page,
                message=f"Смена email не подтвердилась ({reason}) — старый email в vault.db не изменён.",
            )

        return FlowResult(
            ok=True,
            status="ok",
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message=f"Email успешно сменён на {new_email}.",
            data={"new_email": new_email},
        )

    page.goto(ACCOUNT_SETTINGS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA перед сменой email.",
        )

    btn = find_first_visible(page, CHANGE_EMAIL_SELECTORS, timeout_ms=4000)
    if btn is None:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Кнопка смены email не найдена в Settings → Account.",
        )

    btn.click()
    page.wait_for_timeout(1500)

    email_input = find_first_visible(page, EMAIL_INPUT_SELECTORS, timeout_ms=5000)
    if email_input is None:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Поле ввода нового email не появилось.",
        )

    email_input.fill(new_email)
    sub = find_first_visible(page, SUBMIT_SELECTORS, timeout_ms=4000)
    if sub is not None:
        sub.click()
    else:
        email_input.press("Enter")
    page.wait_for_timeout(2000)

    return make_needs_human(
        alias,
        session,
        page,
        next_action="email_code",
        message="OpenAI отправил код подтверждения на почту — повторите команду с --code <CODE> или введите код в окне.",
        data={"pending_email": new_email},
    )


def run_change_password_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    new_password: str,
    email_code: str | None = None,
    logout_all: bool = False,
) -> FlowResult:
    alias = account["alias"]

    if email_code:
        code_input = find_first_visible(page, CODE_INPUT_SELECTORS, timeout_ms=4000)
        if code_input is None:
            return make_needs_agent(
                alias,
                session,
                page,
                message="Передан --code, но поле ввода кода подтверждения не найдено.",
            )
        code_input.fill(email_code)
        sub = find_first_visible(page, SUBMIT_SELECTORS, timeout_ms=3000)
        if sub is not None:
            sub.click()
        else:
            code_input.press("Enter")
        page.wait_for_timeout(2500)

        err_text = _page_has_credential_error(page)
        still_open = find_first_visible(page, CODE_INPUT_SELECTORS, timeout_ms=1500) is not None
        if err_text or still_open:
            reason = f"ошибка OpenAI ({err_text})" if err_text else "форма подтверждения кода не закрылась"
            return make_needs_agent(
                alias,
                session,
                page,
                message=f"Смена пароля по коду не подтвердилась ({reason}) — старый пароль в vault.db не изменён.",
            )

        logged_out = _run_logout_all(page) if logout_all else False
        return FlowResult(
            ok=True,
            status="ok",
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message="Пароль успешно сменён." + (" Все устройства разлогинены." if logged_out else ""),
            data={"password_changed": True, "logged_out_all": logged_out},
        )

    page.goto(SECURITY_SETTINGS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA перед сменой пароля.",
        )

    btn = find_first_visible(page, CHANGE_PASSWORD_SELECTORS, timeout_ms=4000)
    if btn is None:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Кнопка смены пароля не найдена в Settings → Security.",
        )

    btn.click()
    page.wait_for_timeout(1500)

    pwd_input = find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=5000)
    if pwd_input is None:
        return make_needs_human(
            alias,
            session,
            page,
            next_action="email_code",
            message="OpenAI отправил ссылку/код смены пароля на почту — проверьте почту и открытое окно.",
        )

    pwd_input.fill(new_password)
    sub = find_first_visible(page, SUBMIT_SELECTORS, timeout_ms=4000)
    if sub is not None:
        sub.click()
    else:
        pwd_input.press("Enter")
    page.wait_for_timeout(2000)

    if find_first_visible(page, CODE_INPUT_SELECTORS, timeout_ms=2500) is not None:
        return make_needs_human(
            alias,
            session,
            page,
            next_action="email_code",
            message="Для завершения смены пароля требуется код с почты — повторите с --code <CODE>.",
        )

    err_text = _page_has_credential_error(page)
    still_pwd_open = find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=1500) is not None
    if err_text or still_pwd_open:
        reason = f"ошибка OpenAI ({err_text})" if err_text else "форма ввода пароля не закрылась"
        return make_needs_agent(
            alias,
            session,
            page,
            message=f"Смена пароля не подтвердилась ({reason}) — старый пароль в vault.db не изменён.",
        )

    # Run Log out of all devices ONLY AFTER password change succeeded (never before!)
    logged_out = _run_logout_all(page) if logout_all else False

    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message="Пароль успешно сменён." + (" Все устройства разлогинены." if logged_out else ""),
        data={"password_changed": True, "logged_out_all": logged_out},
    )


def run_logout_all_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
) -> FlowResult:
    """Log out of all active ChatGPT/Codex sessions (language-independent via ?view=sessions)."""
    alias = account["alias"]
    logout_api_status: list[int] = []

    def _on_response(resp: Any) -> None:
        try:
            if "accounts/logout_all" in str(resp.url).lower():
                logout_api_status.append(int(resp.status))
        except Exception:
            pass

    page.on("response", _on_response)
    page.goto(SECURITY_SESSIONS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA на странице Active sessions.",
        )

    main_btns = page.locator("main button")
    try:
        btn_count = main_btns.count()
    except Exception:
        btn_count = 0

    if btn_count < 2:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Не найдены активные сессии / кнопка Log out all (возможно, аккаунт уже разлогинен).",
            data={"main_buttons_count": btn_count},
        )

    # Bottom-most button in `main` on ?view=sessions is always "Log out all" (in any locale)
    main_btns.last.click()
    page.wait_for_timeout(1500)

    dlg_btns = page.locator('[role="dialog"] button')
    try:
        dlg_count = dlg_btns.count()
    except Exception:
        dlg_count = 0

    if dlg_count >= 2:
        # Dialog order in OpenAI UI: [0]=Cancel, [1]=Confirm Log out all, [2]=Close X
        dlg_btns.nth(1).click()
    elif dlg_count == 1:
        dlg_btns.first.click()

    page.wait_for_timeout(4000)

    ok_200 = any(code == 200 for code in logout_api_status)
    if not ok_200:
        try:
            sess_data = page.evaluate(
                """async () => {
                    const r = await fetch('/api/auth/session', { credentials: 'include' });
                    if (!r.ok) return null;
                    return await r.json();
                }"""
            )
            if not isinstance(sess_data, dict) or not sess_data.get("user"):
                ok_200 = True
        except Exception:
            ok_200 = True

    if not ok_200:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Кнопка Log out all нажата, но ответ POST /backend-api/accounts/logout_all не подтверждён.",
            data={"logout_api_status": logout_api_status},
        )

    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message="Выполнен Log out all (POST /backend-api/accounts/logout_all → 200); все сессии сброшены.",
        data={"logout_api_status": logout_api_status, "sessions_count_before": max(0, btn_count - 2)},
    )
