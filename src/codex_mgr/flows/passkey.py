from __future__ import annotations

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
    OTP_INPUT_SELECTORS,
    PASSWORD_INPUT_SELECTORS,
    SWITCH_TO_PASSWORD_SELECTORS,
    _fresh_totp,
    _submit_input_form,
)
from codex_mgr.passkey import (
    attach_virtual_authenticator,
    detach_virtual_authenticator,
    export_credentials,
    load_passkey_bundle,
    sanitize_credentials_summary,
    save_passkey_bundle,
)

PASSKEYS_URL = "https://chatgpt.com/settings/security?view=passkeys"
SECURITY_URL = "https://chatgpt.com/settings/security"

PASSKEY_ENTRY_SELECTORS = [
    'button:has-text("Passkeys")',
    'button:has-text("Ключи доступа")',
    'a[href*="view=passkeys"]',
]

ADD_PASSKEY_BUTTON_SELECTORS = [
    'button:has-text("Add")',
    'button:has-text("Toevoegen")',
    'button:has-text("Добавить")',
    'button:has-text("Hinzufügen")',
    'button:has-text("Ajouter")',
    'button:has-text("Dodaj")',
    'button:has-text("Añadir")',
    'button:has-text("Aggiungi")',
]

DIALOG_SUBMIT_SELECTORS = [
    '[role="dialog"] button[type="submit"]',
    '[role="alertdialog"] button[type="submit"]',
    '[role="dialog"] button:has-text("Continue")',
    '[role="dialog"] button:has-text("Create")',
    '[role="dialog"] button:has-text("Save")',
    '[role="dialog"] button:has-text("Doorgaan")',
    '[role="dialog"] button:has-text("Opslaan")',
    '[role="dialog"] button:has-text("Продолжить")',
    '[role="dialog"] button:has-text("Сохранить")',
]

DIALOG_NAME_INPUT_SELECTORS = [
    '[role="dialog"] input[type="text"]:visible',
    '[role="alertdialog"] input[type="text"]:visible',
    '[role="dialog"] input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):visible',
]

SWITCH_TO_PASSKEY_SELECTORS = [
    'a[href*="/log-in/passkey"]',
    'button[data-action*="passkey"]',
]

SSO_EMAIL_BUTTON_SELECTORS = [
    'button:has-text("E-Mail")',
    'button:has-text("Email")',
    'button:has-text("e-mail")',
    'button:has-text("Почт")',
    'a:has-text("E-Mail")',
    'a:has-text("Email")',
]

DELETE_CONFIRM_SELECTORS = [
    '[role="dialog"] button[type="submit"]',
    '[role="alertdialog"] button[type="submit"]',
    '[role="dialog"] button:has-text("Entfernen")',
    '[role="dialog"] button:has-text("Löschen")',
    '[role="dialog"] button:has-text("Verwijderen")',
    '[role="dialog"] button:has-text("Delete")',
    '[role="dialog"] button:has-text("Remove")',
    '[role="dialog"] button:has-text("Удалить")',
    '[role="alertdialog"] button:has-text("Entfernen")',
    '[role="alertdialog"] button:has-text("Löschen")',
    '[role="alertdialog"] button:has-text("Verwijderen")',
    '[role="alertdialog"] button:has-text("Delete")',
    '[role="alertdialog"] button:has-text("Remove")',
    '[role="alertdialog"] button:has-text("Удалить")',
]


def click_sso_email_if_needed(page: Any) -> bool:
    """If OpenAI shows the intermediate auth.openai.com/sso chooser, click 'Continue with Email'."""
    if "auth.openai.com/sso" not in str(page.url or "").lower():
        return False
    email_btn = find_first_visible(page, SSO_EMAIL_BUTTON_SELECTORS, timeout_ms=4000)
    if email_btn is not None:
        email_btn.click()
        page.wait_for_timeout(2500)
        return True
    return False


def _handle_stepup_with_password_and_totp(
    page: Any,
    account: dict[str, Any],
    *,
    has_loaded_passkey: bool = False,
) -> str:
    """Handle auth.openai.com step-up verification safely.

    Returns:
      - 'ok' if returned to chatgpt.com
      - 'email_code' if OpenAI insists on email verification with no password/passkey path
      - 'captcha' if CAPTCHA appeared
      - 'still_auth' if still on auth.openai.com unexpectedly
    """
    if "auth.openai.com" not in str(page.url or "").lower():
        return "ok"

    if detect_captcha(page):
        return "captcha"

    click_sso_email_if_needed(page)

    cur_low = str(page.url or "").lower()
    if "email-verification" in cur_low:
        deadline = time.monotonic() + 10.0
        switched = False
        while time.monotonic() < deadline:
            if detect_captcha(page):
                return "captcha"
            if has_loaded_passkey:
                pk_switch = find_first_visible(page, SWITCH_TO_PASSKEY_SELECTORS, timeout_ms=400)
                if pk_switch is not None:
                    pk_switch.click()
                    page.wait_for_timeout(2500)
                    switched = True
                    break
            if find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=300) is not None:
                switched = True
                break
            pw_switch = find_first_visible(page, SWITCH_TO_PASSWORD_SELECTORS, timeout_ms=500)
            if pw_switch is not None:
                pw_switch.click()
                page.wait_for_timeout(1500)
                switched = True
                break
            page.wait_for_timeout(300)
        if not switched:
            return "email_code"

    if "auth.openai.com" in str(page.url or "").lower():
        pwd_input = find_first_visible(page, PASSWORD_INPUT_SELECTORS, timeout_ms=5000)
        if pwd_input is not None and account.get("password"):
            pwd_input.fill(account["password"])
            _submit_input_form(pwd_input)
            page.wait_for_timeout(3000)

    if detect_captcha(page):
        return "captcha"

    click_sso_email_if_needed(page)

    cur_low = str(page.url or "").lower()
    if "auth.openai.com" in cur_low:
        if "email-verification" in cur_low:
            return "email_code"
        otp_input = find_first_visible(page, OTP_INPUT_SELECTORS, timeout_ms=5000)
        if otp_input is not None and account.get("totp_secret"):
            otp_input.fill(_fresh_totp(account["totp_secret"]))
            _submit_input_form(otp_input)
            page.wait_for_timeout(3500)

    ret_deadline = time.monotonic() + 15.0
    while time.monotonic() < ret_deadline:
        cur_low = str(page.url or "").lower()
        if "passkey-enroll" in cur_low:
            page.wait_for_timeout(1200)
            return "passkey_enroll"
        if "chatgpt.com" in cur_low:
            page.wait_for_timeout(1500)
            return "ok"
        if "email-verification" in cur_low:
            return "email_code"
        if detect_captcha(page):
            return "captcha"
        page.wait_for_timeout(400)

    return "still_auth"


def run_bind_passkey_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    account_path: Path,
    *,
    label: str = "Chrome Passkey",
) -> FlowResult:
    """Register a CDP virtual WebAuthn Passkey in Settings -> Security -> Passkeys.

    Never disables or modifies 2FA.
    """
    alias = account["alias"]
    existing_bundle = load_passkey_bundle(account_path)
    existing_creds = list(existing_bundle.get("credentials", [])) if existing_bundle else []
    before_ids = {str(c.get("credentialId") or "") for c in existing_creds}

    page.goto(PASSKEYS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA в Settings → Security → Passkeys.",
        )

    if "view=passkeys" not in str(page.url or "").lower():
        entry = find_first_visible(page, PASSKEY_ENTRY_SELECTORS, timeout_ms=4000)
        if entry is not None:
            entry.click()
            page.wait_for_timeout(2000)

    cdp = None
    auth_id: str | None = None
    saved_creds: list[dict[str, Any]] | None = None
    captured_events: list[dict[str, Any]] = []

    def _on_added(evt: Any) -> None:
        cred = evt.get("credential") if isinstance(evt, dict) else None
        if isinstance(cred, dict) and cred.get("credentialId"):
            captured_events.append(cred)
            save_passkey_bundle(account_path, existing_creds + captured_events)

    try:
        cdp, auth_id = attach_virtual_authenticator(page, existing_bundle)
        if hasattr(cdp, "on"):
            cdp.on("WebAuthn.credentialAdded", _on_added)

        add_btn = find_first_visible(page, ADD_PASSKEY_BUTTON_SELECTORS, timeout_ms=6000)
        if add_btn is None:
            return make_needs_agent(
                alias,
                session,
                page,
                message="Не найдена кнопка добавления Passkey в Settings → Security → Passkeys.",
                account_path=account_path,
                screenshot_name="passkey_no_add_button",
            )

        add_btn.click()
        page.wait_for_timeout(2500)

        # If OpenAI asks for step-up verification (e.g. password + active TOTP), handle safely
        if "auth.openai.com" in str(page.url or "").lower():
            if "passkey-enroll" in str(page.url or "").lower():
                stepup = "passkey_enroll"
            else:
                stepup = _handle_stepup_with_password_and_totp(
                    page,
                    account,
                    has_loaded_passkey=bool(existing_creds),
                )
            if stepup == "captcha":
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="human_captcha",
                    message="Обнаружена CAPTCHA при подтверждении для добавления Passkey.",
                )
            if stepup == "email_code":
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="email_code",
                    message="OpenAI запросил код с почты при попытке добавить Passkey — остановлено без изменения 2FA.",
                )
            if stepup not in ("ok", "passkey_enroll"):
                return make_needs_agent(
                    alias,
                    session,
                    page,
                    message="Неожиданный экран на auth.openai.com при добавлении Passkey.",
                    account_path=account_path,
                    screenshot_name="passkey_stepup_unexpected",
                )

            if stepup == "ok" and "view=passkeys" not in str(page.url or "").lower():
                page.goto(PASSKEYS_URL, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)

            # Cross-origin navigation resets the page's CDP WebAuthn environment;
            # re-attach virtual authenticator with focus emulation on the active page.
            detach_virtual_authenticator(cdp, auth_id)
            cdp, auth_id = attach_virtual_authenticator(page, existing_bundle)

            if hasattr(cdp, "on"):
                cdp.on("WebAuthn.credentialAdded", _on_added)

            if stepup == "passkey_enroll":
                enroll_btn = find_first_visible(page, ['button[type="button"]', 'button'], timeout_ms=5000)
                if enroll_btn is not None:
                    is_busy = (enroll_btn.get_attribute("aria-disabled") or "").lower() == "true" or (
                        "busy" in (enroll_btn.get_attribute("data-dd-action-name") or "").lower()
                    )
                    if is_busy:
                        # Page already started WebAuthn before virtual authenticator re-attached;
                        # reload on the same origin so navigator.credentials.create uses the virtual authenticator.
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(2500)
                        enroll_btn = find_first_visible(page, ['button[type="button"]', 'button'], timeout_ms=4000)
                    if enroll_btn is not None:
                        still_busy = (enroll_btn.get_attribute("aria-disabled") or "").lower() == "true" or (
                            "busy" in (enroll_btn.get_attribute("data-dd-action-name") or "").lower()
                        )
                        if not still_busy:
                            try:
                                enroll_btn.click(timeout=5000)
                                page.wait_for_timeout(3000)
                            except Exception:
                                pass
            else:
                add_btn2 = find_first_visible(page, ADD_PASSKEY_BUTTON_SELECTORS, timeout_ms=4000)
                if add_btn2 is not None:
                    add_btn2.click()
                    page.wait_for_timeout(2500)

        # Poll up to 15s for WebAuthn credential creation, handling optional confirmation/name dialog
        deadline = time.monotonic() + 15.0
        clicked_pre_dialog = False
        new_creds: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            if detect_captcha(page):
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="human_captcha",
                    message="Обнаружена CAPTCHA во время создания Passkey.",
                )
            if "auth.openai.com" in str(page.url or "").lower() and "email-verification" in str(page.url or "").lower():
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="email_code",
                    message="OpenAI запросил код с почты при создании Passkey.",
                )

            if captured_events:
                new_creds = [c for c in captured_events if str(c.get("credentialId") or "") not in before_ids]
                if new_creds:
                    saved_creds = existing_creds + new_creds
                    save_passkey_bundle(account_path, saved_creds)
                    break

            try:
                creds_now = export_credentials(cdp, auth_id)
            except Exception:
                creds_now = []
            new_creds = [c for c in creds_now if str(c.get("credentialId") or "") not in before_ids]
            if new_creds:
                # Immediately persist new key to disk BEFORE any post-creation naming step
                saved_creds = creds_now
                save_passkey_bundle(account_path, creds_now)
                break

            if not clicked_pre_dialog:
                pre_submit = find_first_visible(page, DIALOG_SUBMIT_SELECTORS, timeout_ms=600)
                if pre_submit is not None:
                    pre_submit.click()
                    clicked_pre_dialog = True
                    page.wait_for_timeout(2000)
                    continue

            page.wait_for_timeout(500)

        if not new_creds or saved_creds is None:
            return make_needs_agent(
                alias,
                session,
                page,
                message="Виртуальный Passkey не был создан за 15с — проверьте открытое окно AliasMode.",
                account_path=account_path,
                screenshot_name="passkey_not_created",
            )

        # Handle optional post-creation "Name your passkey" dialog
        page.wait_for_timeout(1500)
        name_input = find_first_visible(page, DIALOG_NAME_INPUT_SELECTORS, timeout_ms=2500)
        if name_input is not None:
            try:
                if not str(name_input.input_value() or "").strip():
                    name_input.fill(label)
            except Exception:
                pass
            save_btn = find_first_visible(page, DIALOG_SUBMIT_SELECTORS, timeout_ms=2500)
            if save_btn is not None:
                save_btn.click()
                page.wait_for_timeout(2000)
        else:
            done_btn = find_first_visible(page, DIALOG_SUBMIT_SELECTORS, timeout_ms=1500)
            if done_btn is not None:
                done_btn.click()
                page.wait_for_timeout(1500)

        # Re-export final credentials (in case signCount updated) and save again
        try:
            final_creds = export_credentials(cdp, auth_id) or saved_creds
        except Exception:
            final_creds = saved_creds
        dest = save_passkey_bundle(account_path, final_creds)

        return FlowResult(
            ok=True,
            status="ok",
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message=f"Виртуальный Passkey успешно привязан и сохранён ({len(new_creds)} новых ключей).",
            data={
                "passkey_path": str(dest),
                "new_credentials_count": len(new_creds),
                "total_credentials_count": len(final_creds),
                "credentials": sanitize_credentials_summary(final_creds),
            },
        )
    finally:
        detach_virtual_authenticator(cdp, auth_id)


def run_clear_passkeys_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    account_path: Path,
) -> FlowResult:
    """Delete all passkeys in Settings -> Security -> Passkeys and remove local passkey.json."""
    from codex_mgr.flows.rotate_2fa import _handle_reauth_if_needed
    from codex_mgr.passkey import passkey_file

    alias = account["alias"]
    removed_count = 0

    for _ in range(6):
        if "view=passkeys" not in str(page.url or "").lower():
            page.goto(PASSKEYS_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)

        if detect_captcha(page):
            return make_needs_human(
                alias,
                session,
                page,
                next_action="human_captcha",
                message="Обнаружена CAPTCHA при удалении Passkeys.",
            )

        action_btns = page.locator("main button[aria-label]:has(svg)")
        cnt = action_btns.count()
        if cnt == 0:
            break

        action_btns.first.click()
        page.wait_for_timeout(800)

        menu_items = page.locator('[role="menuitem"]')
        mi_cnt = menu_items.count()
        if mi_cnt == 0:
            return make_needs_agent(
                alias,
                session,
                page,
                message="Не найдено выпадающее меню удаления Passkey.",
                account_path=account_path,
                screenshot_name="clear_passkeys_no_menu",
            )
        menu_items.nth(mi_cnt - 1).click()
        page.wait_for_timeout(2000)

        confirm = find_first_visible(page, DELETE_CONFIRM_SELECTORS, timeout_ms=2500)
        if confirm is not None:
            confirm.click()
            page.wait_for_timeout(2500)

        if "auth.openai.com" in str(page.url or "").lower():
            click_sso_email_if_needed(page)
            _handle_reauth_if_needed(
                page,
                account,
                account_path=account_path,
                has_passkey_attached=passkey_file(account_path).exists(),
            )
            if "auth.openai.com" in str(page.url or "").lower() and "email-verification" in str(page.url or "").lower():
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="email_code",
                    message="OpenAI запросил код с почты при удалении Passkey.",
                )
            page.wait_for_timeout(2000)
            confirm2 = find_first_visible(page, DELETE_CONFIRM_SELECTORS, timeout_ms=3000)
            if confirm2 is not None:
                confirm2.click()
                page.wait_for_timeout(2500)

        removed_count += 1

    page.goto(PASSKEYS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2000)
    remaining = page.locator("main button[aria-label]:has(svg)").count()
    local_removed = False
    if remaining == 0:
        pf = passkey_file(account_path)
        if pf.exists():
            pf.unlink()
            local_removed = True

    if remaining > 0:
        return make_needs_agent(
            alias,
            session,
            page,
            message=f"Не удалось удалить все Passkeys (осталось {remaining}).",
            account_path=account_path,
            screenshot_name="clear_passkeys_remaining",
            data={"removed_count": removed_count, "remaining_count": remaining},
        )

    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message=f"Все Passkeys удалены ({removed_count} шт.); локальный passkey.json очищен.",
        data={
            "removed_count": removed_count,
            "remaining_count": 0,
            "local_passkey_removed": local_removed,
        },
    )
