import os
import stat

import pytest

from codex_mgr.settings_store import AppSettings, SettingsStore


def test_settings_store_defaults_update_and_permissions(tmp_path):
    store = SettingsStore(tmp_path / "app_settings.json")
    defaults = store.load()
    assert defaults == AppSettings(
        router_port=18088,
        headless_default=False,
        isolate_installation_id=True,
        auto_check_enabled=True,
        auto_check_interval_min=3,
        auto_jail_check_enabled=True,
        auto_jail_check_interval_hours=6,
        gateway_enabled=False,
        gateway_port=18089,
        gateway_new_chat_threshold_pct=85,
        gateway_failover_threshold_pct=98,
        active_alias=None,
    )

    updated = store.update(
        router_port=18080,
        headless_default=True,
        isolate_installation_id=False,
        auto_check_enabled=True,
        auto_check_interval_min=15,
        active_alias="acc01",
    )
    assert updated.router_port == 18080
    assert updated.headless_default is True
    assert updated.isolate_installation_id is False
    assert updated.auto_check_enabled is True
    assert updated.auto_check_interval_min == 15
    assert updated.active_alias == "acc01"

    mode = stat.S_IMODE(os.stat(store.path).st_mode)
    assert mode == 0o600

    reloaded = store.load()
    assert reloaded == updated


def test_settings_store_validation(tmp_path):
    store = SettingsStore(tmp_path / "app_settings.json")
    with pytest.raises(ValueError):
        store.update(router_port=80)
    with pytest.raises(ValueError):
        store.update(auto_check_interval_min=0)
    with pytest.raises(ValueError):
        store.update(auto_check_interval_min=2000)
    with pytest.raises(ValueError):
        store.update(auto_jail_check_interval_hours=0)
    with pytest.raises(ValueError):
        store.update(unknown_key=123)


def test_settings_store_migrates_legacy_autocheck_default_once(tmp_path):
    import json

    path = tmp_path / "app_settings.json"
    path.write_text(
        json.dumps(
            {
                "router_port": 18080,
                "headless_default": False,
                "isolate_installation_id": True,
                "auto_check_enabled": False,
                "auto_check_interval_min": 30,
                "active_alias": None,
            }
        ),
        encoding="utf-8",
    )
    store = SettingsStore(path)
    migrated = store.load()
    assert migrated.auto_check_enabled is True
    assert migrated.auto_check_interval_min == 3
    assert migrated.router_port == 18080

    # User explicitly disabling auto-check afterwards must stick
    store.update(auto_check_enabled=False, auto_check_interval_min=30)
    reloaded = store.load()
    assert reloaded.auto_check_enabled is False
    assert reloaded.auto_check_interval_min == 30
