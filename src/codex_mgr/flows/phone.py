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
from codex_mgr.herosms import HeroSMSClient, HeroSMSError, NoNumbersError

SECURITY_URL = "https://chatgpt.com/settings/security"

SMS_SWITCH_SELECTORS = [
    'xpath=//div[.//text()[normalize-space()="Text message"] and not(.//text()[normalize-space()="Authenticator app"])]//button[@role="switch"]',
    'button:has-text("Enable text messages as a backup")',
]

PHONE_INPUT_SELECTORS = [
    'input[type="tel"]',
    'input[name="phone"]',
    'input[name="phoneNumber"]',
    'input[autocomplete="tel"]',
]

SEND_CODE_SELECTORS = [
    'button[type="submit"]',
    'button:has-text("Send code")',
    'button:has-text("Send SMS")',
    'button:has-text("Continue")',
]

SMS_CODE_INPUT_SELECTORS = [
    'input[autocomplete="one-time-code"]',
    'input[name="code"]',
    'input[name*="code" i]',
    'input[inputmode="numeric"]',
    'input[maxlength="6"]',
]

VERIFY_BUTTON_SELECTORS = [
    'button[type="submit"]',
    'button:has-text("Verify")',
    'button:has-text("Continue")',
]

REJECT_TEXT_MARKERS = (
    "unsupported",
    "already associated",
    "invalid phone",
    "cannot use this phone",
    "virtual",
    "too many",
    "try another number",
    "niet ondersteund",
    "al gekoppeld",
    "ongeldig telefoonnummer",
    "virtueel",
    "te veel",
    "ander nummer",
    "overgeschakeld op whatsapp",
    "konden geen sms",
    "switched to whatsapp",
    "couldn't send an sms",
    "could not send an sms",
)


def _page_has_phone_rejection(page: Any) -> bool:
    try:
        txt = str(page.evaluate("() => (document.body && document.body.innerText || '').toLowerCase()") or "")
        return any(m in txt for m in REJECT_TEXT_MARKERS)
    except Exception:
        return False


def run_bind_phone_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    sms_client: HeroSMSClient,
    countries: list[int],
    *,
    max_price: float | None = None,
    poll_timeout_sec: float = 60.0,
    poll_interval_sec: float = 4.0,
) -> FlowResult:
    alias = account["alias"]

    if detect_captcha(page):
        return make_needs_human(
            alias,
            session,
            page,
            next_action="human_captcha",
            message="Обнаружена CAPTCHA на экране привязки телефона.",
        )

    phone_input = find_first_visible(page, PHONE_INPUT_SELECTORS, timeout_ms=2500)
    if phone_input is None:
        # Check other open tabs in the same browser context (e.g. auth.openai.com/add-phone opened during OAuth)
        ctx = getattr(page, "context", None)
        pages = getattr(ctx, "pages", None) if ctx is not None else None
        if pages:
            for candidate in pages:
                if candidate is page:
                    continue
                if "phone" in str(getattr(candidate, "url", "") or "").lower():
                    cand_input = find_first_visible(candidate, PHONE_INPUT_SELECTORS, timeout_ms=2500)
                    if cand_input is not None:
                        page = candidate
                        phone_input = cand_input
                        break
    if phone_input is None:
        # Try opening Settings -> Security -> Text message switch if not already on phone screen
        try:
            page.goto(SECURITY_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2000)
            sms_switch = find_first_visible(page, SMS_SWITCH_SELECTORS, timeout_ms=4000)
            if sms_switch is not None:
                sms_switch.click()
                page.wait_for_timeout(2000)
            phone_input = find_first_visible(page, PHONE_INPUT_SELECTORS, timeout_ms=5000)
        except Exception:
            phone_input = None

    if phone_input is None:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Не найдено поле ввода телефона на текущей странице OpenAI.",
        )

    attempts: list[dict[str, Any]] = []
    # Always release any stale activations first and sort countries strictly cheapest -> most expensive
    if hasattr(sms_client, "cancel_stale_activations"):
        try:
            sms_client.cancel_stale_activations()
        except Exception:
            pass
    ordered_countries = list(countries)
    if hasattr(sms_client, "sort_countries_by_price"):
        try:
            ordered_countries = sms_client.sort_countries_by_price(ordered_countries, service="dr")
        except Exception:
            ordered_countries = list(countries)

    add_phone_url = str(page.url or "")
    if "add-phone" not in add_phone_url.lower():
        add_phone_url = "https://auth.openai.com/add-phone"

    def _return_to_phone_input() -> Any:
        back_sel = [
            'a[href*="add-phone"]',
            'button:has-text("Change")',
            'button:has-text("Edit")',
            'button:has-text("Back")',
            'a:has-text("Back")',
            'button:has-text("Modifier")',
            'button:has-text("Wijzigen")',
            'button:has-text("Ändern")',
            'button:has-text("Изменить")',
            'button:has-text("Назад")',
        ]
        try:
            btn = find_first_visible(page, back_sel, timeout_ms=2000)
            if btn is not None:
                btn.click()
                page.wait_for_timeout(1500)
                inp = find_first_visible(page, PHONE_INPUT_SELECTORS, timeout_ms=4000)
                if inp is not None:
                    return inp
        except Exception:
            pass
        try:
            page.goto(add_phone_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1500)
            return find_first_visible(page, PHONE_INPUT_SELECTORS, timeout_ms=4000)
        except Exception:
            return None

    for country_id in ordered_countries:
        if hasattr(sms_client, "cancel_stale_activations"):
            try:
                sms_client.cancel_stale_activations()
            except Exception:
                pass
        # Always verify phone input is visible BEFORE buying a number from Hero-SMS
        phone_input = find_first_visible(page, PHONE_INPUT_SELECTORS, timeout_ms=4000)
        if phone_input is None:
            phone_input = _return_to_phone_input()
        if phone_input is None:
            return make_needs_agent(
                alias,
                session,
                page,
                message="Поле телефона исчезло перед запросом следующего номера.",
                data={"attempts": attempts},
            )

        activation_id: str | None = None
        completed = False
        try:
            if max_price is not None:
                activation_id, raw_phone = sms_client.request_number(country_id, service="dr", max_price=max_price)
            else:
                activation_id, raw_phone = sms_client.request_number(country_id, service="dr")
        except NoNumbersError:
            attempts.append({"country_id": country_id, "result": "no_numbers"})
            continue
        except HeroSMSError as exc:
            attempts.append({"country_id": country_id, "result": f"api_error:{exc}"})
            continue

        phone_formatted = raw_phone if raw_phone.startswith("+") else f"+{raw_phone}"
        try:
            phone_input.fill("")
            phone_input.fill(phone_formatted)
            page.wait_for_timeout(400)

            # Force SMS channel (OpenAI auto-selects WhatsApp for some countries like PH)
            try:
                sms_radio = page.locator('input[type="radio"][value="sms"]').first
                if sms_radio.count() > 0:
                    try:
                        if not sms_radio.is_checked():
                            sms_radio.check(force=True)
                    except Exception:
                        sms_radio.click(force=True)
                    page.wait_for_timeout(200)
            except Exception:
                pass

            send_btn = find_first_visible(page, SEND_CODE_SELECTORS, timeout_ms=4000)
            if send_btn is not None:
                send_btn.click()
            else:
                phone_input.press("Enter")
            page.wait_for_timeout(3000)

            if detect_captcha(page):
                return make_needs_human(
                    alias,
                    session,
                    page,
                    next_action="human_captcha",
                    message="CAPTCHA после отправки номера телефона — номер отменён (возврат средств).",
                    data={"attempts": attempts},
                )

            if _page_has_phone_rejection(page):
                attempts.append({"country_id": country_id, "result": "rejected_by_openai"})
                continue

            body_low = str(page.evaluate("() => (document.body && document.body.innerText || '').toLowerCase()") or "")
            if "session expired" in body_low or "sessie beëindigd" in body_low or "login session" in body_low:
                return make_needs_agent(
                    alias,
                    session,
                    page,
                    message="OAuth/auth сессия OpenAI истекла на экране привязки телефона — начните поток заново.",
                    data={"attempts": attempts},
                )

            code_input = find_first_visible(page, SMS_CODE_INPUT_SELECTORS, timeout_ms=10000)
            if code_input is None:
                attempts.append({"country_id": country_id, "result": "no_code_screen"})
                continue

            sms_code = sms_client.poll_for_code(
                activation_id,
                timeout_sec=poll_timeout_sec,
                poll_interval=poll_interval_sec,
            )
            if not sms_code:
                attempts.append({"country_id": country_id, "result": "sms_timeout"})
                _return_to_phone_input()
                continue

            code_input.fill(sms_code)
            verify_btn = find_first_visible(page, VERIFY_BUTTON_SELECTORS, timeout_ms=4000)
            if verify_btn is not None:
                verify_btn.click()
            else:
                code_input.press("Enter")
            page.wait_for_timeout(3000)

            sms_client.complete_activation(activation_id)
            completed = True
            return FlowResult(
                ok=True,
                status="ok",
                account=alias,
                profile_id=session.profile_id,
                cdp_url=session.cdp_url,
                current_url=str(page.url),
                next_action="none",
                message=f"Телефон {phone_formatted} успешно привязан (country={country_id}).",
                data={
                    "phone": phone_formatted,
                    "country_id": country_id,
                    "attempts": attempts,
                },
            )
        finally:
            if activation_id is not None and not completed:
                try:
                    sms_client.cancel_activation(activation_id)
                except Exception:
                    pass

    return make_needs_human(
        alias,
        session,
        page,
        next_action="human_phone",
        message="Все страны из цепочки Hero-SMS не подошли или истёк таймаут SMS (все номера отменены с возвратом).",
        data={"attempts": attempts},
    )
