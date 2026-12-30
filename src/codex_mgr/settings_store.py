from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_ROUTER_PORT = 18088
DEFAULT_GATEWAY_PORT = 18089
DEFAULT_GATEWAY_NEW_CHAT_THRESHOLD_PCT = 85
DEFAULT_GATEWAY_FAILOVER_THRESHOLD_PCT = 98
DEFAULT_AUTO_CHECK_INTERVAL_MIN = 3
DEFAULT_AUTO_JAIL_CHECK_INTERVAL_HOURS = 6
DEFAULT_AUTO_REFRESH_TOKENS_BEFORE_HOURS = 120
DEFAULT_JAIL_COOLDOWN_STEPS_HOURS: tuple[int, ...] = (12, 24, 48, 96)


@dataclass
class AppSettings:
    router_port: int = DEFAULT_ROUTER_PORT
    headless_default: bool = False
    isolate_installation_id: bool = True
    auto_check_enabled: bool = True
    auto_check_interval_min: int = DEFAULT_AUTO_CHECK_INTERVAL_MIN
    auto_swap_proxy_on_check_error: bool = True
    auto_jail_check_enabled: bool = True
    auto_jail_check_interval_hours: int = DEFAULT_AUTO_JAIL_CHECK_INTERVAL_HOURS
    auto_refresh_tokens_before_hours: int = DEFAULT_AUTO_REFRESH_TOKENS_BEFORE_HOURS
    jail_cooldown_steps_hours: list[int] = field(
        default_factory=lambda: list(DEFAULT_JAIL_COOLDOWN_STEPS_HOURS)
    )
    gateway_enabled: bool = False
    gateway_port: int = DEFAULT_GATEWAY_PORT
    gateway_new_chat_threshold_pct: int = DEFAULT_GATEWAY_NEW_CHAT_THRESHOLD_PCT
    gateway_failover_threshold_pct: int = DEFAULT_GATEWAY_FAILOVER_THRESHOLD_PCT
    active_alias: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


ALLOWED_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "router_port",
        "headless_default",
        "isolate_installation_id",
        "auto_check_enabled",
        "auto_check_interval_min",
        "auto_swap_proxy_on_check_error",
        "auto_jail_check_enabled",
        "auto_jail_check_interval_hours",
        "auto_refresh_tokens_before_hours",
        "jail_cooldown_steps_hours",
        "gateway_enabled",
        "gateway_port",
        "gateway_new_chat_threshold_pct",
        "gateway_failover_threshold_pct",
        "active_alias",
    }
)


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
    return default


def _validate_port(value: Any, default: int = DEFAULT_ROUTER_PORT) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid router_port: {value!r}") from None
    if not (1024 <= port <= 65535):
        raise ValueError(f"router_port must be between 1024 and 65535, got {port}")
    return port


def _validate_interval(value: Any, default: int = DEFAULT_AUTO_CHECK_INTERVAL_MIN) -> int:
    try:
        mins = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid auto_check_interval_min: {value!r}") from None
    if not (1 <= mins <= 1440):
        raise ValueError(f"auto_check_interval_min must be between 1 and 1440, got {mins}")
    return mins


def _validate_jail_interval_hours(
    value: Any, default: int = DEFAULT_AUTO_JAIL_CHECK_INTERVAL_HOURS
) -> int:
    try:
        hours = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid auto_jail_check_interval_hours: {value!r}") from None
    if not (1 <= hours <= 168):
        raise ValueError(f"auto_jail_check_interval_hours must be between 1 and 168, got {hours}")
    return hours


def _validate_auto_refresh_hours(
    value: Any, default: int = DEFAULT_AUTO_REFRESH_TOKENS_BEFORE_HOURS
) -> int:
    try:
        hours = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid auto_refresh_tokens_before_hours: {value!r}") from None
    if not (0 <= hours <= 216):
        raise ValueError(f"auto_refresh_tokens_before_hours must be between 0 and 216, got {hours}")
    return hours


def _validate_threshold_pct(value: Any, name: str, min_val: int = 50, max_val: int = 100) -> int:
    try:
        pct = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid {name}: {value!r}") from None
    if not (min_val <= pct <= max_val):
        raise ValueError(f"{name} must be between {min_val} and {max_val}, got {pct}")
    return pct


def _validate_jail_cooldown_steps(value: Any) -> list[int]:
    if isinstance(value, str):
        parts = [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise ValueError(f"Invalid jail_cooldown_steps_hours: {value!r}")
    if not parts:
        raise ValueError("jail_cooldown_steps_hours must contain at least 1 step")
    if len(parts) > 6:
        raise ValueError("jail_cooldown_steps_hours supports at most 6 steps")
    steps: list[int] = []
    for p in parts:
        try:
            h = int(p)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid jail cooldown step: {p!r}") from None
        if not (1 <= h <= 720):
            raise ValueError(f"Each jail cooldown step must be between 1 and 720 hours, got {h}")
        steps.append(h)
    dedup_sorted = sorted(set(steps))
    if not dedup_sorted:
        raise ValueError("jail_cooldown_steps_hours must contain at least 1 step")
    return dedup_sorted


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> AppSettings:
        if not self.path.exists():
            return AppSettings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return AppSettings()
        if not isinstance(raw, dict):
            return AppSettings()

        try:
            router_port = _validate_port(raw.get("router_port", DEFAULT_ROUTER_PORT))
        except ValueError:
            router_port = DEFAULT_ROUTER_PORT

        try:
            interval = _validate_interval(raw.get("auto_check_interval_min", DEFAULT_AUTO_CHECK_INTERVAL_MIN))
        except ValueError:
            interval = DEFAULT_AUTO_CHECK_INTERVAL_MIN

        try:
            jail_interval_hours = _validate_jail_interval_hours(
                raw.get("auto_jail_check_interval_hours", DEFAULT_AUTO_JAIL_CHECK_INTERVAL_HOURS)
            )
        except ValueError:
            jail_interval_hours = DEFAULT_AUTO_JAIL_CHECK_INTERVAL_HOURS

        try:
            auto_refresh_hours = _validate_auto_refresh_hours(
                raw.get("auto_refresh_tokens_before_hours", DEFAULT_AUTO_REFRESH_TOKENS_BEFORE_HOURS)
            )
        except ValueError:
            auto_refresh_hours = DEFAULT_AUTO_REFRESH_TOKENS_BEFORE_HOURS

        active_alias = raw.get("active_alias")
        if active_alias is not None:
            active_alias = str(active_alias).strip() or None

        auto_check_enabled = _coerce_bool(raw.get("auto_check_enabled"), True)
        # One-time migration from pre-v2.4.3 default (auto_check_enabled=false, interval=30m,
        # saved before auto_jail_check_enabled existed) so existing installs get live quota refresh.
        legacy_autocheck_default = (
            "auto_jail_check_enabled" not in raw
            and auto_check_enabled is False
            and interval == 30
        )
        if legacy_autocheck_default:
            auto_check_enabled = True
            interval = DEFAULT_AUTO_CHECK_INTERVAL_MIN

        try:
            gateway_port = _validate_port(raw.get("gateway_port", DEFAULT_GATEWAY_PORT))
        except ValueError:
            gateway_port = DEFAULT_GATEWAY_PORT

        try:
            gw_new_pct = _validate_threshold_pct(
                raw.get("gateway_new_chat_threshold_pct", DEFAULT_GATEWAY_NEW_CHAT_THRESHOLD_PCT),
                "gateway_new_chat_threshold_pct",
                min_val=50,
                max_val=100,
            )
        except ValueError:
            gw_new_pct = DEFAULT_GATEWAY_NEW_CHAT_THRESHOLD_PCT

        try:
            gw_fail_pct = _validate_threshold_pct(
                raw.get("gateway_failover_threshold_pct", DEFAULT_GATEWAY_FAILOVER_THRESHOLD_PCT),
                "gateway_failover_threshold_pct",
                min_val=60,
                max_val=100,
            )
        except ValueError:
            gw_fail_pct = DEFAULT_GATEWAY_FAILOVER_THRESHOLD_PCT

        try:
            jail_steps = _validate_jail_cooldown_steps(
                raw.get("jail_cooldown_steps_hours", list(DEFAULT_JAIL_COOLDOWN_STEPS_HOURS))
            )
        except ValueError:
            jail_steps = list(DEFAULT_JAIL_COOLDOWN_STEPS_HOURS)

        loaded = AppSettings(
            router_port=router_port,
            headless_default=_coerce_bool(raw.get("headless_default"), False),
            isolate_installation_id=_coerce_bool(raw.get("isolate_installation_id"), True),
            auto_check_enabled=auto_check_enabled,
            auto_check_interval_min=interval,
            auto_swap_proxy_on_check_error=_coerce_bool(
                raw.get("auto_swap_proxy_on_check_error"), True
            ),
            auto_jail_check_enabled=_coerce_bool(raw.get("auto_jail_check_enabled"), True),
            auto_jail_check_interval_hours=jail_interval_hours,
            auto_refresh_tokens_before_hours=auto_refresh_hours,
            jail_cooldown_steps_hours=jail_steps,
            gateway_enabled=_coerce_bool(raw.get("gateway_enabled"), False),
            gateway_port=gateway_port,
            gateway_new_chat_threshold_pct=gw_new_pct,
            gateway_failover_threshold_pct=gw_fail_pct,
            active_alias=active_alias,
        )
        if legacy_autocheck_default:
            try:
                self.save(loaded)
            except OSError:
                pass
        return loaded

    def save(self, settings: AppSettings) -> AppSettings:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(settings.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)
        return settings

    def update(self, **changes: Any) -> AppSettings:
        unknown = set(changes.keys()) - ALLOWED_SETTING_KEYS
        if unknown:
            raise ValueError(f"Unknown setting key(s): {sorted(unknown)}")

        current = self.load()
        data = current.to_dict()
        for key, value in changes.items():
            if key in ("router_port", "gateway_port"):
                data[key] = _validate_port(value)
            elif key == "auto_check_interval_min":
                data[key] = _validate_interval(value)
            elif key == "auto_jail_check_interval_hours":
                data[key] = _validate_jail_interval_hours(value)
            elif key == "auto_refresh_tokens_before_hours":
                data[key] = _validate_auto_refresh_hours(value)
            elif key == "jail_cooldown_steps_hours":
                data[key] = _validate_jail_cooldown_steps(value)
            elif key == "gateway_new_chat_threshold_pct":
                data[key] = _validate_threshold_pct(value, key, min_val=50, max_val=100)
            elif key == "gateway_failover_threshold_pct":
                data[key] = _validate_threshold_pct(value, key, min_val=60, max_val=100)
            elif key in (
                "headless_default",
                "isolate_installation_id",
                "auto_check_enabled",
                "auto_swap_proxy_on_check_error",
                "auto_jail_check_enabled",
                "gateway_enabled",
            ):
                data[key] = _coerce_bool(value, bool(data[key]))
            elif key == "active_alias":
                data[key] = (str(value).strip() or None) if value is not None else None

        updated = AppSettings(**data)
        return self.save(updated)
