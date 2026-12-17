from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
import respx

from codex_mgr.config import load_settings
from codex_mgr.updater import (
    UpdateError,
    _build_relaunch_shell_cmd,
    _install_app_bundle_atomic,
    check_for_updates,
    is_newer_version,
    parse_semver,
    update_skill_from_github,
)


def test_semver_comparison():
    assert parse_semver("v2.2.0") == (2, 2, 0)
    assert parse_semver("2.10.3") == (2, 10, 3)
    assert is_newer_version("v2.3.0", "2.2.0") is True
    assert is_newer_version("2.2.1", "2.2.0") is True
    assert is_newer_version("v2.2.0", "2.2.0") is False
    assert is_newer_version("v2.1.9", "2.2.0") is False


@respx.mock
def test_check_for_updates_detects_newer_github_release(tmp_path: Path):
    respx.get("https://api.github.com/repos/testowner/codex-manager/releases/latest").mock(
        return_value=httpx.Response(
            200,
            json={
                "tag_name": "v2.3.0",
                "html_url": "https://github.com/testowner/codex-manager/releases/tag/v2.3.0",
                "published_at": "2026-12-20T10:00:00Z",
                "body": "### Новое\n- Кнопка обновления",
                "assets": [
                    {
                        "name": "CodexManager.dmg",
                        "size": 1234567,
                        "browser_download_url": "https://github.com/testowner/codex-manager/releases/download/v2.3.0/CodexManager.dmg",
                    }
                ],
            },
        )
    )
    settings = load_settings(root_dir=tmp_path)
    info = check_for_updates(
        settings,
        repo="testowner/codex-manager",
        current_version="2.2.0",
        target_app=tmp_path / "CodexManager.app",
    )
    assert info["ok"] is True
    assert info["update_available"] is True
    assert info["latest_version"] == "2.3.0"
    assert info["dmg_name"] == "CodexManager.dmg"
    assert info["dmg_url"].endswith("/CodexManager.dmg")
    assert "Кнопка обновления" in info["release_notes"]


@respx.mock
def test_update_skill_from_github_syncs_antigravity_and_codex_and_preserves_dev_symlink(tmp_path: Path):
    skill_body = "---\nname: codex-manager\ndescription: test\n---\n# Updated skill\n"
    respx.get("https://raw.githubusercontent.com/testowner/codex-manager/main/skill/SKILL.md").mock(
        return_value=httpx.Response(200, text=skill_body)
    )

    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Simulate dev symlink for antigravity pointing into a .git repo
    dev_repo = tmp_path / "dev_repo"
    (dev_repo / ".git").mkdir(parents=True)
    (dev_repo / "skill").mkdir(parents=True)
    (dev_repo / "skill" / "SKILL.md").write_text("local dev version", encoding="utf-8")
    ag_dir = fake_home / ".agents" / "skills" / "codex-manager"
    ag_dir.parent.mkdir(parents=True)
    os.symlink(dev_repo / "skill", ag_dir)

    settings = load_settings(root_dir=tmp_path / "standalone_data")
    res = update_skill_from_github(
        settings,
        repo="testowner/codex-manager",
        home_dir=fake_home,
    )
    assert res["ok"] is True
    assert "codex" in res["updated_skills"]
    assert "antigravity" in res["skipped_dev_symlinks"]
    # Dev repo file was NOT overwritten
    assert (dev_repo / "skill" / "SKILL.md").read_text(encoding="utf-8") == "local dev version"
    # Codex skill was updated from GitHub
    assert (fake_home / ".codex" / "skills" / "codex-manager" / "SKILL.md").read_text(encoding="utf-8") == skill_body


def test_atomic_app_bundle_swap_replaces_existing_and_validates(tmp_path: Path):
    target_app = tmp_path / "Applications" / "CodexManager.app"
    (target_app / "Contents" / "MacOS").mkdir(parents=True)
    (target_app / "Contents" / "MacOS" / "CodexManager").write_text("old-bin", encoding="utf-8")

    src_app = tmp_path / "dmg_mnt" / "CodexManager.app"
    (src_app / "Contents" / "MacOS").mkdir(parents=True)
    (src_app / "Contents" / "MacOS" / "CodexManager").write_text("new-bin-v2.3.0", encoding="utf-8")

    _install_app_bundle_atomic(src_app, target_app)
    assert (target_app / "Contents" / "MacOS" / "CodexManager").read_text(encoding="utf-8") == "new-bin-v2.3.0"
    assert not target_app.with_name(".CodexManager.app.old").exists()

    # Broken bundle without binary must fail cleanly
    broken_app = tmp_path / "broken" / "CodexManager.app"
    broken_app.mkdir(parents=True)
    with pytest.raises(UpdateError):
        _install_app_bundle_atomic(broken_app, target_app)
    assert (target_app / "Contents" / "MacOS" / "CodexManager").read_text(encoding="utf-8") == "new-bin-v2.3.0"


def test_relaunch_shell_cmd_stops_gui_and_backend_before_open():
    cmd = _build_relaunch_shell_cmd(Path("/Applications/CodexManager.app"), server_pid=4242, delay_sec=1.2)
    assert "kill -TERM 4242" in cmd
    assert "kill -KILL 4242" in cmd
    assert "pkill -TERM -x CodexManager" in cmd
    assert "pkill -KILL -x CodexManager" in cmd
    assert "env -u CODEX_MGR_HOME -u CODEX_MGR_PROJECT_DIR -u CODEX_MGR_SKILL_SOURCE open -n -a /Applications/CodexManager.app" in cmd
