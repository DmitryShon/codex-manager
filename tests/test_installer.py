from __future__ import annotations

import os
from pathlib import Path

from codex_mgr.config import load_settings
from codex_mgr.installer import get_setup_status, install_cli_and_skills


def test_install_cli_and_skills_for_antigravity_and_codex(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CODEX_MGR_HOME", raising=False)
    monkeypatch.delenv("CODEX_MGR_PROJECT_DIR", raising=False)

    project_root = tmp_path / "app_data"
    (project_root / "skill").mkdir(parents=True)
    skill_src = project_root / "skill" / "SKILL.md"
    skill_src.write_text("---\nname: codex-manager\n---\n# Test skill\n", encoding="utf-8")

    fake_bin = project_root / ".venv" / "bin" / "codex-mgr"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(fake_bin, 0o755)

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    # Pretend Claude dir also exists on this machine
    (fake_home / ".claude").mkdir()

    settings = load_settings(root_dir=project_root)
    status_before = get_setup_status(settings, home_dir=fake_home)
    assert status_before["cli_installed"] is False
    assert status_before["skills"]["antigravity"]["installed"] is False
    assert status_before["skills"]["codex"]["installed"] is False

    res = install_cli_and_skills(
        settings,
        home_dir=fake_home,
        skill_source=skill_src,
        cli_binary=fake_bin,
    )
    assert res["ok"] is True
    assert res["cli_installed"] is True
    assert "antigravity" in res["installed_skills"]
    assert "codex" in res["installed_skills"]
    assert "claude" in res["installed_skills"]
    assert "cursor" not in res["installed_skills"]

    wrapper = fake_home / ".local" / "bin" / "codex-mgr"
    assert wrapper.is_file()
    assert (os.stat(wrapper).st_mode & 0o111) != 0
    wrapper_text = wrapper.read_text(encoding="utf-8")
    assert str(project_root.resolve()) in wrapper_text
    assert str(fake_bin) in wrapper_text

    assert (fake_home / ".agents" / "skills" / "codex-manager" / "SKILL.md").read_text(encoding="utf-8") == skill_src.read_text(encoding="utf-8")
    assert (fake_home / ".codex" / "skills" / "codex-manager" / "SKILL.md").read_text(encoding="utf-8") == skill_src.read_text(encoding="utf-8")

    status_after = get_setup_status(settings, home_dir=fake_home)
    assert status_after["cli_installed"] is True
    assert status_after["skills"]["antigravity"]["installed"] is True
    assert status_after["skills"]["codex"]["installed"] is True
    assert status_after["home_pointer"] == str(project_root.resolve())
