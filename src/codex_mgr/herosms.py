from __future__ import annotations

import time
from typing import Any

import httpx

HERO_SMS_ENDPOINT = "https://hero-sms.com/stubs/handler_api.php"

COUNTRY_NAMES: dict[int, str] = {
    4: "Philippines",
    16: "United Kingdom",
    10: "Vietnam",
    52: "Thailand",
}


class HeroSMSError(RuntimeError):
    """Base error raised by Hero-SMS API."""


class NoNumbersError(HeroSMSError):
    """No numbers available for the requested country/service."""


class HeroSMSClient:
    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        key = api_key.strip()
        if not key:
            raise HeroSMSError("HERO_SMS_API_KEY is empty")
        self._api_key = key
        self._external_client = client is not None
        self._client = client or httpx.Client(timeout=timeout, trust_env=False)

    def __repr__(self) -> str:
        return "HeroSMSClient(api_key='***')"

    def close(self) -> None:
        if not self._external_client:
            self._client.close()

    def _call(self, params: dict[str, Any]) -> str:
        query = {"api_key": self._api_key, **{k: str(v) for k, v in params.items()}}
        try:
            resp = self._client.get(HERO_SMS_ENDPOINT, params=query)
            resp.raise_for_status()
            return resp.text.strip()
        except httpx.HTTPError as exc:
            # Never include URL/query params that contain api_key
            raise HeroSMSError(f"Hero-SMS HTTP error: {type(exc).__name__}") from None

    def get_balance(self) -> float:
        text = self._call({"action": "getBalance"})
        if text.startswith("ACCESS_BALANCE:"):
            return float(text.split(":", 1)[1].strip())
        raise HeroSMSError(f"Hero-SMS getBalance failed: {text}")

    def request_number(
        self,
        country_id: int,
        service: str = "dr",
        *,
        max_price: float | None = None,
    ) -> tuple[str, str]:
        params: dict[str, Any] = {"action": "getNumber", "service": service, "country": int(country_id)}
        if max_price is not None and max_price > 0:
            params["maxPrice"] = f"{max_price:.4f}".rstrip("0").rstrip(".")
        text = self._call(params)
        if text == "NO_NUMBERS":
            raise NoNumbersError(f"No numbers available for country={country_id}, service={service}")
        if text.startswith("ACCESS_NUMBER:"):
            parts = text.split(":")
            if len(parts) >= 3:
                return parts[1].strip(), parts[2].strip()
        raise HeroSMSError(f"Hero-SMS getNumber failed: {text}")

    def get_status(self, activation_id: str) -> tuple[str, str | None]:
        text = self._call({"action": "getStatus", "id": activation_id})
        if text.startswith("STATUS_WAIT_"):
            return "wait", None
        if text.startswith("STATUS_OK:"):
            return "ok", text.split(":", 1)[1].strip()
        if text == "STATUS_CANCEL":
            return "cancelled", None
        return "other", text

    def cancel_activation(self, activation_id: str) -> str:
        return self._call({"action": "setStatus", "status": 8, "id": activation_id})

    def complete_activation(self, activation_id: str) -> str:
        return self._call({"action": "setStatus", "status": 6, "id": activation_id})

    def poll_for_code(
        self,
        activation_id: str,
        timeout_sec: float = 150.0,
        poll_interval: float = 5.0,
    ) -> str | None:
        deadline = time.monotonic() + timeout_sec
        while True:
            state, code = self.get_status(activation_id)
            if state == "ok" and code:
                return code
            if state == "cancelled":
                return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
