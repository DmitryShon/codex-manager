from __future__ import annotations

import json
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

    def get_prices(self, service: str = "dr") -> dict[int, float]:
        """Return {country_id: cost} for the given service; best-effort (never raises)."""
        try:
            text = self._call({"action": "getPrices", "service": service})
            data = json.loads(text)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        prices: dict[int, float] = {}
        for cid_raw, svc_map in data.items():
            try:
                cid = int(cid_raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(svc_map, dict):
                continue
            entry = svc_map.get(service)
            if isinstance(entry, dict) and entry.get("cost") is not None:
                try:
                    prices[cid] = float(entry["cost"])
                except (TypeError, ValueError):
                    pass
        return prices

    def sort_countries_by_price(self, countries: list[int], service: str = "dr") -> list[int]:
        """Sort country IDs strictly from cheapest to most expensive using live Hero-SMS prices."""
        if len(countries) <= 1:
            return list(countries)
        prices = self.get_prices(service=service)
        if not prices:
            return list(countries)
        indexed = list(enumerate(countries))
        indexed.sort(key=lambda item: (prices.get(int(item[1]), float("inf")), item[0]))
        return [cid for _, cid in indexed]

    def cancel_stale_activations(self, *, exclude_ids: set[str] | None = None) -> list[str]:
        """Cancel all active activations that have not received an SMS code (refunds frozen balance)."""
        skip = exclude_ids or set()
        try:
            text = self._call({"action": "getActiveActivations"})
            data = json.loads(text)
        except Exception:
            return []
        if not isinstance(data, dict):
            return []
        active = data.get("activeActivations")
        rows: list[Any] = []
        if isinstance(active, dict):
            raw_rows = active.get("rows")
            if isinstance(raw_rows, list):
                rows = raw_rows
        elif isinstance(active, list):
            rows = active

        cancelled: list[str] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("activationId") or "").strip()
            if not aid or aid in skip:
                continue
            if item.get("smsCode"):
                continue
            try:
                res = self.cancel_activation(aid)
                if "ACCESS_CANCEL" in res:
                    cancelled.append(aid)
            except Exception:
                continue
        return cancelled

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
