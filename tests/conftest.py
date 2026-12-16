from __future__ import annotations

from pathlib import Path

import pytest

import codex_mgr.config as cfg_mod


@pytest.fixture(autouse=True)
def _isolate_codex_mgr_home_pointer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent tests running in tmp_path from reading the real ~/.config/codex-mgr/home pointer."""
    monkeypatch.delenv("CODEX_MGR_HOME", raising=False)
    monkeypatch.delenv("CODEX_MGR_PROJECT_DIR", raising=False)
    monkeypatch.setattr(cfg_mod, "HOME_POINTER_FILE", tmp_path / ".no-home-pointer")
