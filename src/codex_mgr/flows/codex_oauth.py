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
from codex_mgr.flows.login import _detect_auth_terminal_error, complete_openai_auth_form
from codex_mgr.flows.phone import run_bind_phone_flow
from codex_mgr.oauth import (
    OAuthCallbackServer,
    OAuthError,
    create_pkce_request,
    decode_jwt_exp,
    exchange_code_for_tokens,
    save_codex_auth_files,
)
from codex_mgr.passkey import virtual_passkey_context

CONSENT_BUTTON_SELECTORS = [
    'button[type="submit"][value="allow"]',
    'button[type="submit"][value="accept"]',
    'button[type="submit"][value="continue"]',
    'button[type="submit"][name="intent"]',
    'button[type="submit"]',
    'button:has-text("Continue")',
    'button:has-text("Allow")',
    'button:has-text("Authorize")',
    'button:has-text("Accept")',
]


def _pick_oauth_action_button(page: Any, email: str | None) -> Any | None:
    cur_url = str(page.url or "")
    if "choose-an-account" in cur_url:
        selectors: list[str] = []
        if email:
            selectors.append(f'button:has-text("{email}")')
        selectors.extend(
            [
                'button:has-text("@")',
                'button:has-text("Select account")',
            ]
        )
        return find_first_visible(page, selectors, timeout_ms=350)
    return find_first_visible(page, CONSENT_BUTTON_SELECTORS, timeout_ms=300)


def run_codex_oauth_flow(
    page: Any,
    session: BrowserSession,
    account: dict[str, Any],
    proxy_url: str,
    account_path: Path,
    *,
    port: int = 1455,
    timeout_sec: float = 35.0,
    stall_timeout_sec: float = 12.0,
    sms_client: Any | None = None,
    sms_countries: list[int] | None = None,
    sms_max_price: float | None = None,
) -> FlowResult:
    alias = account["alias"]
    if not proxy_url:
        raise ValueError("Proxy URL is required for codex OAuth (fail-closed)")

    pkce = create_pkce_request(port=port)
    code: str | None = None
    oauth_err: str | None = None
    bound_phone: str | None = None

    with OAuthCallbackServer(expected_state=pkce.state, port=port) as srv:
        # If port=0 was passed in tests, rebuild PKCE with bound port
        redirect_uri = pkce.redirect_uri
        authorize_url = pkce.authorize_url
        if port == 0:
            pkce = create_pkce_request(port=srv.port)
            srv.expected_state = pkce.state
            redirect_uri = pkce.redirect_uri
            authorize_url = pkce.authorize_url

        for attempt in range(2):
            page.goto(authorize_url, wait_until="domcontentloaded", timeout=25000)
            deadline = time.monotonic() + timeout_sec
            last_progress_at = time.monotonic()
            last_seen_url = str(page.url or "")
            clicked_urls: set[str] = set()
            login_attempts = 0
            retry_without_passkey = False

            with virtual_passkey_context(page, account_path) as has_pk:
                while time.monotonic() < deadline:
                    code = srv.wait_for_code(timeout=0.25)
                    if code or srv.error:
                        oauth_err = srv.error
                        break

                    if detect_captcha(page):
                        return make_needs_human(
                            alias,
                            session,
                            page,
                            next_action="human_captcha",
                            message="Обнаружена CAPTCHA во время Codex OAuth — пройдите вручную в открытом окне.",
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

                    cur_url = str(page.url or "")
                    cur_url_low = cur_url.lower()
                    url_key = cur_url.split("?")[0]
                    if cur_url != last_seen_url:
                        last_seen_url = cur_url
                        last_progress_at = time.monotonic()

                    if "email-verification" in cur_url_low:
                        return make_needs_human(
                            alias,
                            session,
                            page,
                            next_action="email_code",
                            message="Codex OAuth запросил код подтверждения с почты — остановлено без кликов.",
                        )
                    if "add-phone" in cur_url_low:
                        if sms_client is not None and sms_countries:
                            phone_res = run_bind_phone_flow(
                                page,
                                session,
                                account,
                                sms_client,
                                sms_countries,
                                max_price=sms_max_price,
                            )
                            if not phone_res.ok:
                                return phone_res
                            bound_phone = phone_res.data.get("phone")
                            clicked_urls.discard(url_key)
                            deadline = time.monotonic() + timeout_sec
                            last_progress_at = time.monotonic()
                            continue
                        return make_needs_human(
                            alias,
                            session,
                            page,
                            next_action="human_phone",
                            message="Codex OAuth запросил привязку номера телефона (Hero-SMS не настроен).",
                        )

                    is_login_screen = "/log-in" in cur_url_low or "/u/login" in cur_url_low
                    if is_login_screen:
                        if account.get("email") and account.get("password") and login_attempts < 2:
                            login_attempts += 1
                            auth_err = complete_openai_auth_form(
                                page,
                                session,
                                account,
                                account_path,
                                has_passkey_attached=has_pk,
                            )
                            code = srv.wait_for_code(timeout=0.25)
                            if code or srv.error:
                                oauth_err = srv.error
                                break
                            if auth_err is not None:
                                if auth_err.status == "retry_without_passkey" and attempt == 0:
                                    retry_without_passkey = True
                                    break
                                return auth_err
                            clicked_urls.clear()
                            deadline = time.monotonic() + timeout_sec
                            last_progress_at = time.monotonic()
                            continue
                        return make_needs_agent(
                            alias,
                            session,
                            page,
                            message="Codex OAuth запросил повторный ввод логина/пароля — выполните `acc login` или завершите вход.",
                            account_path=account_path,
                            screenshot_name="oauth_needs_login",
                        )

                    if url_key not in clicked_urls and ("auth.openai.com" in cur_url_low or "chatgpt.com" in cur_url_low):
                        action_btn = _pick_oauth_action_button(page, account.get("email"))
                        if action_btn is not None:
                            try:
                                action_btn.click()
                                clicked_urls.add(url_key)
                                last_progress_at = time.monotonic()
                            except Exception:
                                pass

                    if stall_timeout_sec > 0 and (time.monotonic() - last_progress_at) >= stall_timeout_sec:
                        return make_needs_agent(
                            alias,
                            session,
                            page,
                            message=f"Codex OAuth застрял без подвижек >{int(stall_timeout_sec)}с на {url_key} — требуется перехват.",
                            account_path=account_path,
                            screenshot_name="oauth_stalled",
                        )

            if not retry_without_passkey:
                break

    if oauth_err:
        return make_needs_agent(
            alias,
            session,
            page,
            message=f"OpenAI OAuth вернул ошибку: {oauth_err}",
            account_path=account_path,
            screenshot_name="oauth_error",
        )

    if not code:
        return make_needs_agent(
            alias,
            session,
            page,
            message="Таймаут ожидания OAuth callback на http://localhost:1455/auth/callback.",
            account_path=account_path,
            screenshot_name="oauth_timeout",
        )

    try:
        tokens = exchange_code_for_tokens(
            code=code,
            code_verifier=pkce.code_verifier,
            proxy_url=proxy_url,
            redirect_uri=redirect_uri,
        )
    except OAuthError as exc:
        return FlowResult(
            ok=False,
            status="error",
            account=alias,
            profile_id=session.profile_id,
            cdp_url=session.cdp_url,
            current_url=str(page.url),
            next_action="none",
            message=f"Ошибка обмена OAuth code на токены: {exc}",
            data={},
        )

    auth_file = save_codex_auth_files(account_path, tokens)
    exp_dt = decode_jwt_exp(tokens.get("access_token"))
    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=str(page.url),
        next_action="none",
        message="Codex OAuth выполнен; codex_auth.json и codex_home/auth.json сохранены.",
        data={
            "codex_auth_path": str(auth_file),
            "account_id": tokens.get("account_id"),
            "token_expires_at": exp_dt.isoformat() if exp_dt else None,
            **({"phone": bound_phone} if bound_phone else {}),
        },
    )


def run_manual_codex_oauth_flow(
    account: dict[str, Any],
    proxy_url: str,
    account_path: Path,
    *,
    port: int = 1455,
    timeout_sec: float = 300.0,
    on_url: Any = None,
) -> FlowResult:
    """Run Codex OAuth2 PKCE without AliasMode: expose authorize URL for the user's own browser."""
    alias = account["alias"]
    if not proxy_url:
        raise ValueError("Proxy URL is required for codex OAuth (fail-closed)")

    pkce = create_pkce_request(port=port)
    code: str | None = None
    oauth_err: str | None = None

    with OAuthCallbackServer(expected_state=pkce.state, port=port) as srv:
        redirect_uri = pkce.redirect_uri
        authorize_url = pkce.authorize_url
        if port == 0:
            pkce = create_pkce_request(port=srv.port)
            srv.expected_state = pkce.state
            redirect_uri = pkce.redirect_uri
            authorize_url = pkce.authorize_url

        if on_url is not None:
            on_url(authorize_url)

        code = srv.wait_for_code(timeout=timeout_sec)
        oauth_err = srv.error

    if oauth_err:
        return FlowResult(
            ok=False,
            status="error",
            account=alias,
            profile_id=None,
            cdp_url=None,
            current_url=None,
            next_action="none",
            message=f"OpenAI OAuth вернул ошибку: {oauth_err}",
            data={},
        )

    if not code:
        return FlowResult(
            ok=False,
            status="needs_human",
            account=alias,
            profile_id=None,
            cdp_url=None,
            current_url=None,
            next_action="manual_oauth",
            message=f"Таймаут ({int(timeout_sec)}с) ожидания ручного OAuth callback на http://localhost:{port}/auth/callback.",
            data={"authorize_url": authorize_url},
        )

    try:
        tokens = exchange_code_for_tokens(
            code=code,
            code_verifier=pkce.code_verifier,
            proxy_url=proxy_url,
            redirect_uri=redirect_uri,
        )
    except OAuthError as exc:
        return FlowResult(
            ok=False,
            status="error",
            account=alias,
            profile_id=None,
            cdp_url=None,
            current_url=None,
            next_action="none",
            message=f"Ошибка обмена OAuth code на токены: {exc}",
            data={},
        )

    auth_file = save_codex_auth_files(account_path, tokens)
    exp_dt = decode_jwt_exp(tokens.get("access_token"))
    return FlowResult(
        ok=True,
        status="ok",
        account=alias,
        profile_id=None,
        cdp_url=None,
        current_url=None,
        next_action="none",
        message="Ручной Codex OAuth выполнен; codex_auth.json и codex_home/auth.json сохранены.",
        data={
            "codex_auth_path": str(auth_file),
            "account_id": tokens.get("account_id"),
            "token_expires_at": exp_dt.isoformat() if exp_dt else None,
            "manual": True,
        },
    )
