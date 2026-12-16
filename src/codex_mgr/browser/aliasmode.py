from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx

from codex_mgr.browser.base import BrowserSession
from codex_mgr.proxy import ParsedProxy


class AliasModeError(RuntimeError):
    """Error returned by AliasMode Local API."""


class AliasModeUnavailableError(AliasModeError):
    """Raised when AliasMode is not installed or its Local API is not running."""


def _extract_debug_port(cdp_url: str, fallback: Any = None) -> int | None:
    if fallback is not None:
        try:
            return int(fallback)
        except (TypeError, ValueError):
            pass
    try:
        parsed = urlparse(cdp_url)
        return int(parsed.port) if parsed.port else None
    except Exception:
        return None


def _proxy_payload(proxy: ParsedProxy) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "proxy_soft": "other",
        "proxy_type": "http",
        "proxy_host": proxy.host,
        "proxy_port": str(proxy.port),
    }
    if proxy.username is not None:
        cfg["proxy_user"] = proxy.username
    if proxy.password is not None:
        cfg["proxy_password"] = proxy.password
    return cfg


def _proxy_colon_string(proxy: ParsedProxy) -> str:
    if proxy.username is not None and proxy.password is not None:
        return f"{proxy.host}:{proxy.port}:{proxy.username}:{proxy.password}"
    return f"{proxy.host}:{proxy.port}"


class AliasModeDriver:
    def __init__(
        self,
        api_url: str = "http://127.0.0.1:50400",
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self._external_client = client is not None
        self._client = client or httpx.Client(
            base_url=self.api_url,
            trust_env=False,
            timeout=timeout,
        )

    def close(self) -> None:
        if not self._external_client:
            self._client.close()

    def __enter__(self) -> "AliasModeDriver":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._client.request(method, path, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.TransportError):
            raise AliasModeUnavailableError(
                f"AliasMode не установлен или не запущен ({self.api_url}). "
                "Для переключения аккаунтов, прокси-роутера и проверки квот он не нужен; "
                "запустите AliasMode только если нужно открыть браузер или перелогинить аккаунт."
            ) from None

    def _check_json(self, resp: httpx.Response, action: str) -> dict[str, Any]:
        try:
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            raise AliasModeError(f"AliasMode {action} failed (HTTP {resp.status_code}): {type(exc).__name__}") from None
        if not isinstance(payload, dict):
            raise AliasModeError(f"AliasMode {action} returned non-object response")
        if payload.get("code") not in (0, None):
            raise AliasModeError(f"AliasMode {action} error: {payload.get('msg') or payload}")
        return payload

    def healthcheck(self) -> bool:
        try:
            resp = self._client.get("/status")
            if resp.status_code != 200:
                return False
            data = resp.json()
            return isinstance(data, dict) and data.get("code") == 0
        except Exception:
            return False

    def create_profile(self, name: str, proxy: ParsedProxy, group: str = "codex") -> str:
        # On macOS, explicitly force Chromium + AliasMode runtime (default without engine is Firefox).
        payload = {
            "name": name,
            "group_id": group,
            "group": group,
            "engine": "chromium",
            "chromiumRuntime": "aliasmode",
            "fingerprint_config": {
                "browser_kernel_config": {
                    "type": "chrome",
                }
            },
            "user_proxy_config": _proxy_payload(proxy),
        }
        resp = self._request("POST", "/api/v1/user/create", json=payload)
        body = self._check_json(resp, "create_profile")
        data = body.get("data") or {}
        profile_id = data.get("id") or data.get("user_id")
        if not profile_id:
            raise AliasModeError(f"AliasMode create_profile missing profile id: {body}")
        return str(profile_id)

    def get_active_session(self, profile_id: str) -> BrowserSession | None:
        resp = self._request("GET", "/api/v1/browser/active", params={"user_id": profile_id})
        body = self._check_json(resp, "get_active_session")
        data = body.get("data") or {}
        if str(data.get("status") or "").lower() != "active":
            return None
        ws = data.get("ws") or {}
        cdp_url = ws.get("puppeteer") or data.get("cdp_url")
        if not cdp_url:
            return None
        return BrowserSession(
            profile_id=profile_id,
            cdp_url=str(cdp_url),
            debug_port=_extract_debug_port(str(cdp_url), data.get("debug_port")),
            headless=bool(data.get("headless", False)),
        )

    def open_profile(self, profile_id: str, *, headless: bool = False) -> BrowserSession:
        existing = self.get_active_session(profile_id)
        if existing is not None:
            if existing.headless and not headless:
                # Reopen visibly if caller explicitly requested visible mode
                self.close_profile(profile_id)
            else:
                return existing

        params: dict[str, Any] = {"user_id": profile_id}
        if headless:
            params["headless"] = "1"

        resp = self._request("GET", "/api/v1/browser/start", params=params)
        body = self._check_json(resp, "open_profile")
        data = body.get("data") or {}
        ws = data.get("ws") or {}
        cdp_url = ws.get("puppeteer") or data.get("cdp_url")
        if not cdp_url:
            active = self.get_active_session(profile_id)
            if active is not None:
                return BrowserSession(
                    profile_id=active.profile_id,
                    cdp_url=active.cdp_url,
                    debug_port=active.debug_port,
                    headless=headless if not active.headless else active.headless,
                )
            raise AliasModeError(f"AliasMode open_profile missing CDP URL: {body}")
        return BrowserSession(
            profile_id=profile_id,
            cdp_url=str(cdp_url),
            debug_port=_extract_debug_port(str(cdp_url), data.get("debug_port")),
            headless=bool(data.get("headless", headless)),
        )

    def reopen_visible(self, profile_id: str) -> BrowserSession:
        """Close an existing (possibly headless) profile and reopen it in a visible window."""
        try:
            self.close_profile(profile_id)
        except AliasModeError:
            pass
        return self.open_profile(profile_id, headless=False)

    def close_profile(self, profile_id: str) -> None:
        resp = self._request("GET", "/api/v1/browser/stop", params={"user_id": profile_id})
        self._check_json(resp, "close_profile")

    def update_profile_proxy(self, profile_id: str, proxy: ParsedProxy) -> None:
        # AliasMode only allows updating a closed profile; stop it first if active.
        try:
            if self.get_active_session(profile_id) is not None:
                self.close_profile(profile_id)
        except AliasModeError:
            pass
        payload = {
            "user_id": profile_id,
            "user_proxy_config": _proxy_payload(proxy),
            "proxy": _proxy_colon_string(proxy),
            "proxyType": "http",
        }
        resp = self._request("POST", "/api/v1/user/update", json=payload)
        self._check_json(resp, "update_profile_proxy")
