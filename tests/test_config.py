from pathlib import Path
from codex_mgr.config import load_settings, ensure_data_dirs, account_dir


def test_load_settings_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HERO_SMS_API_KEY", raising=False)
    monkeypatch.delenv("HERO_SMS_COUNTRIES", raising=False)
    monkeypatch.delenv("ALIASMODE_API_URL", raising=False)

    s = load_settings(root_dir=tmp_path)
    assert s.data_dir == tmp_path / "data"
    assert s.db_path == tmp_path / "data" / "vault.db"
    assert s.aliasmode_api_url == "http://127.0.0.1:50400"
    assert s.herosms_countries == [4, 16, 10, 52]

    ensure_data_dirs(s)
    assert s.data_dir.is_dir()
    assert (s.data_dir / "accounts").is_dir()

    acc_path = account_dir(s, "acc01")
    assert acc_path == tmp_path / "data" / "accounts" / "acc01"
    assert (acc_path / "codex_home").is_dir()


def test_resolve_root_dir_uses_env_and_home_pointer(tmp_path: Path, monkeypatch):
    from codex_mgr.config import resolve_root_dir, save_home_pointer

    monkeypatch.delenv("CODEX_MGR_HOME", raising=False)
    monkeypatch.delenv("CODEX_MGR_PROJECT_DIR", raising=False)

    saved_home = tmp_path / "saved_home"
    saved_home.mkdir()
    other_project = tmp_path / "random_work_repo"
    other_project.mkdir()
    pointer = tmp_path / "config" / "home"
    save_home_pointer(saved_home, pointer)

    monkeypatch.chdir(other_project)
    assert resolve_root_dir(home_pointer=pointer) == saved_home.resolve()

    env_home = tmp_path / "env_home"
    env_home.mkdir()
    monkeypatch.setenv("CODEX_MGR_HOME", str(env_home))
    assert resolve_root_dir(home_pointer=pointer) == env_home.resolve()
