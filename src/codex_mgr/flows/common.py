from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator

from codex_mgr.browser.base import BrowserSession

CAPTCHA_URL_MARKERS = (
    "/cdn-cgi/challenge",
    "challenges.cloudflare.com",
    "arkoselabs",
    "funcaptcha",
    "hcaptcha.com",
    "recaptcha",
)

CAPTCHA_TEXT_MARKERS = (
    "just a moment",
    "verify you are human",
    "checking your browser",
    "attention required",
    "confirm you are human",
    "complete the security check",
    "cloudflare",
    "turnstile",
)


@dataclass
class FlowResult:
    ok: bool
    status: str  # ok | needs_human | needs_agent | error | blocked_by_cooldown
    account: str
    profile_id: str | None
    cdp_url: str | None
    current_url: str | None
    next_action: str  # none | human_captcha | email_code | agent_takeover
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def notify_macos(title: str, message: str) -> None:
    if sys.platform != "darwin":
        return
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        subprocess.run(
            ["osascript", "-e", script],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except Exception:
        return


def detect_captcha_from_signals(url: str, title: str, body_text: str = "") -> bool:
    u = (url or "").lower()
    t = (title or "").lower()
    b = (body_text or "").lower()

    if any(marker in u for marker in CAPTCHA_URL_MARKERS):
        return True
    if any(marker in t for marker in ("just a moment", "verify you are human", "attention required")):
        return True
    if any(
        marker in b
        for marker in (
            "verify you are human",
            "checking if the site connection is secure",
            "complete the security check",
            "performing security verification",
        )
    ):
        return True
    return False


def detect_captcha(page: Any) -> bool:
    try:
        url = str(page.url or "")
    except Exception:
        url = ""
    try:
        title = str(page.title() or "")
    except Exception:
        title = ""

    body_snippet = ""
    try:
        body_snippet = str(page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 1500)") or "")
    except Exception:
        body_snippet = ""

    if detect_captcha_from_signals(url, title, body_snippet):
        return True

    try:
        iframe_hit = page.evaluate(
            """() => {
                const frames = Array.from(document.querySelectorAll('iframe'));
                return frames.some(f => {
                    const s = ((f.src || '') + ' ' + (f.title || '')).toLowerCase();
                    return s.includes('challenges.cloudflare.com')
                        || s.includes('turnstile')
                        || s.includes('arkose')
                        || s.includes('funcaptcha')
                        || s.includes('hcaptcha')
                        || s.includes('recaptcha');
                });
            }"""
        )
        if iframe_hit:
            return True
    except Exception:
        pass
    return False


def save_debug_screenshot(page: Any, account_path: Path | None, name: str) -> str | None:
    if account_path is None:
        return None
    try:
        dest = Path(account_path) / f"{name}.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(dest))
        os.chmod(dest, 0o600)
        return str(dest)
    except Exception:
        return None


def make_needs_human(
    account_alias: str,
    session: BrowserSession,
    page: Any,
    *,
    next_action: str,
    message: str,
    data: dict[str, Any] | None = None,
) -> FlowResult:
    notify_macos(f"codex-mgr [{account_alias}]", message)
    try:
        cur_url = str(page.url)
    except Exception:
        cur_url = None
    return FlowResult(
        ok=False,
        status="needs_human",
        account=account_alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=cur_url,
        next_action=next_action,
        message=message,
        data=data or {},
    )


def make_needs_agent(
    account_alias: str,
    session: BrowserSession,
    page: Any,
    *,
    message: str,
    account_path: Path | None = None,
    screenshot_name: str | None = None,
    data: dict[str, Any] | None = None,
) -> FlowResult:
    payload = dict(data or {})
    if screenshot_name and account_path is not None:
        shot = save_debug_screenshot(page, account_path, screenshot_name)
        if shot:
            payload["screenshot"] = shot
    notify_macos(f"codex-mgr [{account_alias}]", message)
    try:
        cur_url = str(page.url)
    except Exception:
        cur_url = None
    return FlowResult(
        ok=False,
        status="needs_agent",
        account=account_alias,
        profile_id=session.profile_id,
        cdp_url=session.cdp_url,
        current_url=cur_url,
        next_action="agent_takeover",
        message=message,
        data=payload,
    )


def find_first_visible(page: Any, selectors: list[str], timeout_ms: int = 3000) -> Any | None:
    if not selectors:
        return None

    first_loc = None
    try:
        first_loc = page.locator(selectors[0]).first
    except Exception:
        first_loc = None

    if first_loc is not None and callable(getattr(first_loc, "is_visible", None)):
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            for sel in selectors:
                try:
                    loc = page.locator(sel).first
                    if loc.is_visible():
                        return loc
                except Exception:
                    continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.1, remaining))

    per_try = max(300, timeout_ms // max(1, len(selectors)))
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=per_try)
            return loc
        except Exception:
            continue
    return None


def cleanup_stale_tabs(context: Any, keep_page: Any) -> int:
    """Close extra stale tabs in the browser context, keeping `keep_page` open."""
    closed = 0
    try:
        pages = list(context.pages)
    except Exception:
        return 0
    for p in pages:
        if p is keep_page:
            continue
        try:
            url = str(p.url or "").lower()
        except Exception:
            url = ""
        if (
            not url
            or url in ("about:blank", "chrome://newtab/", "edge://newtab/")
            or "localhost:1455/auth/callback" in url
            or "auth.openai.com/" in url
            or "chatgpt.com/" in url
        ):
            try:
                p.close()
                closed += 1
            except Exception:
                pass
    return closed


@contextmanager
def connect_cdp_page(
    session: BrowserSession,
    *,
    new_tab: bool = False,
    cleanup_tabs: bool = True,
) -> Iterator[tuple[Any, Any, Any]]:
    """Connect Playwright over CDP to an existing AliasMode Chromium session without proxy override."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(session.cdp_url)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        if new_tab or not context.pages:
            page = context.new_page()
        else:
            page = context.pages[0]
        if cleanup_tabs:
            cleanup_stale_tabs(context, page)
        yield browser, context, page


def capture_headless_screenshot_if_needed(
    page: Any,
    session: BrowserSession,
    result: FlowResult,
    account_path: Path | None,
) -> None:
    """Capture a screenshot before closing a headless session on needs_human / needs_agent."""
    if not session.headless or result.status not in ("needs_human", "needs_agent"):
        return
    if result.data.get("screenshot") or account_path is None:
        return
    shot = save_debug_screenshot(page, account_path, f"headless_{result.status}")
    if shot:
        result.data["screenshot"] = shot


def reopen_visible_on_takeover(
    driver: Any,
    session: BrowserSession,
    result: FlowResult,
    *,
    navigate_fn: Any = None,
) -> FlowResult:
    """If a headless session hits needs_human/needs_agent, reopen it visibly on the target URL."""
    if not session.headless or result.status not in ("needs_human", "needs_agent"):
        return result
    if not session.profile_id:
        return result
    try:
        visible = driver.reopen_visible(session.profile_id)
    except Exception as exc:
        result.data["reopen_visible_error"] = str(exc)
        return result

    result.cdp_url = visible.cdp_url
    result.data["reopened_visible"] = True
    target_url = result.current_url
    if target_url and (target_url.startswith("http://") or target_url.startswith("https://")):
        try:
            if navigate_fn is not None:
                navigate_fn(visible, target_url)
            else:
                with connect_cdp_page(visible) as (_, _, page):
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            result.data["reopen_navigate_warning"] = str(exc)
    return result
