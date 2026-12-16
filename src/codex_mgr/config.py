from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_HEROSMS_COUNTRIES = [4, 16, 10, 52]  # PH -> UK -> VN -> TH
DEFAULT_CODEX_CLI_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
HOME_POINTER_FILE = Path.home() / ".config" / "codex-mgr" / "home"


@dataclass(frozen=True)
class Settings:
    root_dir: Path
    data_dir: Path
    db_path: Path
    proxies_file: Path
    accounts_dir: Path
    aliasmode_api_url: str
    herosms_api_key: str
    herosms_countries: list[int]
    herosms_max_price: float | None = None
    codex_cli_bin: str = DEFAULT_CODEX_CLI_BIN
    app_settings_path: Path | None = None

    def resolved_app_settings_path(self) -> Path:
        return self.app_settings_path or (self.data_dir / "app_settings.json")


def _parse_countries(raw: str | None) -> list[int]:
    if not raw or not raw.strip():
        return list(DEFAULT_HEROSMS_COUNTRIES)
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def _is_codex_mgr_dir(path: Path) -> bool:
    if (path / "data" / "vault.db").is_file():
        return True
    pyproject = path / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="ignore")
            if 'name = "codex-mgr"' in text:
                return True
        except OSError:
            pass
    return False


def read_home_pointer(pointer_file: Path | None = None) -> Path | None:
    p = pointer_file or HOME_POINTER_FILE
    if not p.is_file():
        return None
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    candidate = Path(raw).expanduser().resolve()
    return candidate if candidate.exists() else None


def save_home_pointer(root_dir: Path, pointer_file: Path | None = None) -> Path:
    p = pointer_file or HOME_POINTER_FILE
    resolved = Path(root_dir).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(resolved) + "\n", encoding="utf-8")
    os.chmod(p, 0o600)
    return p


def resolve_root_dir(
    root_dir: Path | None = None,
    *,
    home_pointer: Path | None = None,
) -> Path:
    if root_dir is not None:
        return Path(root_dir).expanduser().resolve()

    for env_key in ("CODEX_MGR_HOME", "CODEX_MGR_PROJECT_DIR"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return Path(env_val).expanduser().resolve()

    cwd = Path.cwd().resolve()
    if _is_codex_mgr_dir(cwd):
        return cwd

    saved = read_home_pointer(home_pointer)
    if saved is not None:
        return saved

    return cwd


def load_settings(root_dir: Path | None = None) -> Settings:
    root = resolve_root_dir(root_dir)
    env_file = root / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)

    data_dir = root / "data"
    return Settings(
        root_dir=root,
        data_dir=data_dir,
        db_path=data_dir / "vault.db",
        proxies_file=data_dir / "proxies.txt",
        accounts_dir=data_dir / "accounts",
        aliasmode_api_url=os.environ.get("ALIASMODE_API_URL", "http://127.0.0.1:50400").rstrip("/"),
        herosms_api_key=os.environ.get("HERO_SMS_API_KEY", "").strip(),
        herosms_countries=_parse_countries(os.environ.get("HERO_SMS_COUNTRIES")),
        herosms_max_price=(
            float(os.environ["HERO_SMS_MAX_PRICE"].strip())
            if os.environ.get("HERO_SMS_MAX_PRICE", "").strip()
            else None
        ),
        codex_cli_bin=os.environ.get("CODEX_CLI_BIN", DEFAULT_CODEX_CLI_BIN).strip() or DEFAULT_CODEX_CLI_BIN,
        app_settings_path=data_dir / "app_settings.json",
    )


def ensure_data_dirs(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(settings.data_dir, 0o700)
    settings.accounts_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(settings.accounts_dir, 0o700)


def account_dir(settings: Settings, alias: str) -> Path:
    path = settings.accounts_dir / alias
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    codex_home = path / "codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)
    return path
