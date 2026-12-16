# Codex Account Manager (Подпроект 1) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Собрать локальное Python-ядро `codex-mgr` в корне текущего репозитория — CLI с `--json` для агентов, сканер/пул прокси с замером скорости до OpenAI, SQLite-хранилище 1:1:1, адаптер AliasMode Chromium (Local API + CDP), локальный TOTP + QR, Hero-SMS клиент (`dr`, фоллбэк `4,16,10,52`), OAuth2 PKCE + `codex_auth.json`, быстрый HTTP-чекер квот/джейла через `curl_cffi`, Playwright-воркфлоу и `skill/SKILL.md`.

**Architecture:** Модульный Python-пакет (`src/codex_mgr/`) поверх единой SQLite-базы (`data/vault.db`) и директории `data/accounts/<alias>/`, с чётким разделением слоёв (`db` / `proxy` / `totp` / `herosms` / `oauth` / `checker` / `browser/aliasmode` / `flows` / `cli`), чтобы в Подпроекте 2 сверху без переделок сел локальный FastAPI + Web UI + Menu Bar.

**Tech Stack:** Python 3.12/3.13 (`uv`), `sqlite3`, `typer`, `rich`, `httpx`, `curl_cffi`, `playwright`, `pyotp`, `qrcode`, `python-dotenv`, `pytest`, `respx`.

## Global Constraints

- Рабочая директория и корень git-репозитория: корень текущего проекта (`$(pwd)`).
- Все зависимости ставятся строго в локальный `.venv` через `uv` (`Python 3.12` или `3.13`, НЕ системный 3.15).
- Язык документации, комментариев и сообщений пользователю — русский; идентификаторы кода и флаги CLI — английский.
- Жёсткая гигиена секретов: пароли, `totp_secret`, `HERO_SMS_API_KEY`, `access_token`, `refresh_token`, пароли прокси никогда не печатаются в stdout/stderr/логи и не коммитятся; файлы `.env` и `data/` имеют права `0600`/`0700` и находятся в `.gitignore`.
- Жёсткое правило `1:1:1`: `accounts.proxy_id` и `accounts.aliasmode_profile_id` имеют `UNIQUE` в SQLite; смена/отвязка прокси идёт явно через `set-proxy` / `unbind-proxy`.
- Прокси fail-closed: каждый сетевой запрос от имени аккаунта идёт строго через его HTTP-прокси с очищенными `NO_PROXY`/`no_proxy`. Датацентровые прокси получают `warn` (не блокируются жёстко); жёстко отбраковываются только `dead` и `burned` (`403` / `cf-mitigated: challenge`).
- AliasMode Local API: `http://127.0.0.1:50400`, профили создаются строго с `engine="chromium"`, `chromiumRuntime="aliasmode"`. В Playwright никогда не передаётся `proxy={...}`.
- Hero-SMS: endpoint `https://hero-sms.com/stubs/handler_api.php`, сервис OpenAI строго `dr`, цепочка стран по умолчанию `[4, 16, 10, 52]`, обязательная отмена `setStatus=8` при таймауте или отклонении номера.
- OAuth `refresh_token` rotation safety: `checker.py` по умолчанию читает `access_token` без рефреша; рефреш только явным `--refresh` с немедленной синхронизацией новой пары токенов в `vault.db`, `codex_auth.json` и `codex_home/auth.json`.
- Circuit Breaker: при `Selected model is at capacity` / `server_is_overloaded` / HTTP `403` — немедленный стоп без ретраев и перевод аккаунта в `cooldown` / `jailed_403`.
- Никакого обхода CAPTCHA: при капче окно браузера остаётся открытым, отправляется macOS-уведомление, возвращается `status="needs_human"`.
- Никакие юнит-тесты не тратят баланс Hero-SMS и не обращаются к реальным аккаунтам OpenAI.

---

## File Map

- `pyproject.toml` — конфигурация `uv`, Python `>=3.12,<3.14`, зависимости и entry point `codex-mgr = "codex_mgr.cli:app"`.
- `src/codex_mgr/__init__.py` — версия пакета.
- `src/codex_mgr/config.py` — пути `data/`, `vault.db`, `accounts/<alias>/`, загрузка `.env`, настройки по умолчанию.
- `src/codex_mgr/db.py` — схема SQLite (`proxies`, `accounts`, `events`) и CRUD/репозиторий.
- `src/codex_mgr/totp.py` — нормализация `otpauth://` / Base32, генерация 6-значного кода, ASCII QR и PNG QR.
- `src/codex_mgr/proxy.py` — парсер любых форматов HTTP-прокси, массовый OpenAI-сканер (`openai_latency_ms` + `sentinel` + `ipinfo`), авто-подбор лучшей свободной прокси.
- `src/codex_mgr/herosms.py` — клиент Hero-SMS (`get_balance`, `get_number`, `poll_code`, `cancel_number`, цепочка фоллбэков).
- `src/codex_mgr/oauth.py` — PKCE генератор, URL builder, локальный HTTP callback `:1455`, обмен `code → tokens` и `refresh` строго через прокси аккаунта, сохранение `codex_auth.json` и `codex_home/auth.json`.
- `src/codex_mgr/checker.py` — локальная проверка JWT `exp`, `GET /backend-api/wham/usage`, опциональный `POST /backend-api/codex/responses` (`--probe-jail`) через `curl_cffi` по прокси аккаунта + Circuit Breaker.
- `src/codex_mgr/browser/base.py` — интерфейс `BrowserDriver` и dataclass `BrowserSession`.
- `src/codex_mgr/browser/aliasmode.py` — клиент AliasMode Local API (`127.0.0.1:50400`) + Playwright `connect_over_cdp`.
- `src/codex_mgr/flows/common.py` — `FlowResult`, детектор CAPTCHA/Turnstile, macOS-уведомление (`osascript`), helper сохранения скриншота.
- `src/codex_mgr/flows/login.py` — логин (`email` + `pass` + TOTP), снятие `/api/auth/session`, старт таймера 24ч.
- `src/codex_mgr/flows/rotate_2fa.py` — отключение старой 2FA → включение новой → извлечение секрета → подтверждение → сохранение.
- `src/codex_mgr/flows/phone.py` — ввод номера из `herosms.py`, ожидание кода, отмена `setStatus=8` и переход по цепочке стран.
- `src/codex_mgr/flows/codex_oauth.py` — открытие PKCE URL в профиле, завершение согласия, запись `codex_auth.json` (и быстрый релогин).
- `src/codex_mgr/flows/credentials.py` — проверка доступности смены почты (24ч+), смена email и пароля с паузой на почтовый код.
- `src/codex_mgr/cli.py` — Typer CLI (`proxy` и `acc` группы команд, `--json` и `rich`-таблицы).
- `skill/SKILL.md` — инструкция для любого агента: CLI-команды, правила гигиены и протокол перехвата руля при `needs_agent`.
- `tests/test_*.py` — изолированные юнит-тесты на каждый модуль.

---

### Task 1: Инициализация Python-окружения (`pyproject.toml` + `config.py`)

**Files:**
- Create: `pyproject.toml`
- Create: `src/codex_mgr/__init__.py`
- Create: `src/codex_mgr/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Settings` dataclass, `load_settings(root_dir: Path | None = None) -> Settings`, `ensure_data_dirs(settings: Settings) -> None`, `account_dir(settings: Settings, alias: str) -> Path`.

- [ ] **Step 1: Создать `pyproject.toml` и установить зависимости через `uv`**

```toml
[project]
name = "codex-mgr"
version = "0.1.0"
description = "Local Codex/ChatGPT account manager with AliasMode Chromium & per-account HTTP proxies"
requires-python = ">=3.12,<3.14"
dependencies = [
    "typer>=0.12.5",
    "rich>=13.9.0",
    "httpx>=0.27.2",
    "curl-cffi>=0.7.3",
    "playwright>=1.49.0",
    "pyotp>=2.9.0",
    "qrcode>=8.0",
    "pillow>=10.4.0",
    "python-dotenv>=1.0.1",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.3.0",
    "pytest-asyncio>=0.24.0",
    "respx>=0.21.1",
]

[project.scripts]
codex-mgr = "codex_mgr.cli:app"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/codex_mgr"]

[tool.pytest.ini_options]
testpaths = ["tests"]
```

Run:
```bash
uv venv --python 3.13
uv pip install -e ".[dev]"
```
Expected: `.venv` создан на Python 3.13, `codex-mgr` и `pytest` установлены без ошибок.

- [ ] **Step 2: Написать падающий тест `tests/test_config.py`**

```python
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
```

- [ ] **Step 3: Запустить тест и убедиться, что он падает**

Run: `uv run pytest tests/test_config.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'codex_mgr'`).

- [ ] **Step 4: Реализовать `src/codex_mgr/__init__.py` и `src/codex_mgr/config.py`**

```python
# src/codex_mgr/__init__.py
__version__ = "0.1.0"
```

```python
# src/codex_mgr/config.py
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_HEROSMS_COUNTRIES = [4, 16, 10, 52]  # PH -> UK -> VN -> TH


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


def _parse_countries(raw: str | None) -> list[int]:
    if not raw or not raw.strip():
        return list(DEFAULT_HEROSMS_COUNTRIES)
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def load_settings(root_dir: Path | None = None) -> Settings:
    root = (root_dir or Path.cwd()).resolve()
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
```

- [ ] **Step 5: Прогнать тест и закоммитить**

Run: `uv run pytest tests/test_config.py -v`
Expected: PASS.
```bash
git add pyproject.toml src/codex_mgr/__init__.py src/codex_mgr/config.py tests/test_config.py
git commit -m "feat: scaffold python package and config module"
```

---

### Task 2: SQLite-хранилище `db.py` (таблицы `proxies`, `accounts`, `events` + строгий 1:1)

**Files:**
- Create: `src/codex_mgr/db.py`
- Test: `tests/test_db.py`

**Interfaces:**
- Consumes: `Path` (db_path).
- Produces: `VaultDB(db_path: Path)` with methods:
  - `init_schema() -> None`
  - `upsert_proxy(...) -> int`, `get_proxy(proxy_id: int) -> dict | None`, `get_proxy_by_url(raw_url: str) -> dict | None`, `list_proxies(free_only: bool = False) -> list[dict]`, `pick_best_free_proxy() -> dict | None`
  - `create_account(alias, email, password, proxy_id, totp_secret=None, aliasmode_profile_id=None) -> int`
  - `get_account(alias: str) -> dict | None`, `list_accounts() -> list[dict]`, `update_account(alias: str, **fields) -> None`
  - `set_account_proxy(alias: str, proxy_id: int | None) -> None`
  - `log_event(account_id: int | None, event_type: str, status: str, details: dict | None = None) -> int`
  - `is_in_cooldown(account: dict) -> tuple[bool, str | None]`

- [ ] **Step 1: Написать падающие тесты `tests/test_db.py`**

```python
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

from codex_mgr.db import VaultDB


def test_unique_proxy_per_account_and_rebind(tmp_path: Path):
    db = VaultDB(tmp_path / "vault.db")
    db.init_schema()

    p1 = db.upsert_proxy(
        raw_url="http://u:p@1.2.3.4:8080",
        host="1.2.3.4",
        port=8080,
        username="u",
        password="p",
        verdict="good",
        openai_latency_ms=250,
    )
    p2 = db.upsert_proxy(
        raw_url="http://u:p@5.6.7.8:8080",
        host="5.6.7.8",
        port=8080,
        username="u",
        password="p",
        verdict="warn",
        openai_latency_ms=100,
    )

    # good beats faster warn
    best = db.pick_best_free_proxy()
    assert best is not None and best["id"] == p1

    db.create_account("acc01", "a@example.com", "pw1", proxy_id=p1, aliasmode_profile_id="prof1")

    # second account cannot grab the same proxy
    with pytest.raises(sqlite3.IntegrityError):
        db.create_account("acc02", "b@example.com", "pw2", proxy_id=p1)

    # now best free proxy falls back to warn p2
    best2 = db.pick_best_free_proxy()
    assert best2 is not None and best2["id"] == p2

    # unbind and rebind works cleanly
    db.set_account_proxy("acc01", None)
    db.create_account("acc02", "b@example.com", "pw2", proxy_id=p1)
    assert db.get_account("acc02")["proxy_id"] == p1


def test_cooldown_helper(tmp_path: Path):
    db = VaultDB(tmp_path / "vault.db")
    db.init_schema()
    p1 = db.upsert_proxy("http://1.1.1.1:80", "1.1.1.1", 80, None, None, verdict="good")
    db.create_account("acc01", "a@example.com", "pw", proxy_id=p1)

    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    db.update_account("acc01", status="cooldown", cooldown_until=future)
    in_cd, until = db.is_in_cooldown(db.get_account("acc01"))
    assert in_cd is True
    assert until == future
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_db.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Реализовать `src/codex_mgr/db.py`**

Создать `VaultDB` с:
- `sqlite3.connect` + `PRAGMA foreign_keys = ON; PRAGMA journal_mode = WAL;` + `chmod 0o600` на файл БД;
- точными таблицами `proxies`, `accounts`, `events` из спецификации (`UNIQUE` на `accounts.proxy_id` и `accounts.aliasmode_profile_id`);
- `pick_best_free_proxy()` с SQL-сортировкой:
  ```sql
  SELECT p.* FROM proxies p
  LEFT JOIN accounts a ON a.proxy_id = p.id
  WHERE a.id IS NULL AND p.verdict IN ('good', 'warn')
  ORDER BY CASE p.verdict WHEN 'good' THEN 0 ELSE 1 END,
           COALESCE(p.openai_latency_ms, 999999) ASC
  LIMIT 1
  ```
- белым списком разрешённых колонок в `update_account` (защита от SQL-инъекций).

- [ ] **Step 4: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_db.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/db.py tests/test_db.py
git commit -m "feat: add SQLite VaultDB with 1:1 proxy uniqueness and best-proxy picker"
```

---

### Task 3: Локальный TOTP-менеджер `totp.py` (коды + QR-код для телефона)

**Files:**
- Create: `src/codex_mgr/totp.py`
- Test: `tests/test_totp.py`

**Interfaces:**
- Produces: `extract_secret(raw: str) -> str`, `generate_code(secret_or_uri: str) -> tuple[str, int]` (возвращает `(code_6_digits, seconds_remaining)`), `build_otpauth_uri(secret: str, email: str, issuer: str = "OpenAI") -> str`, `render_qr_ascii(uri: str) -> str`, `save_qr_png(uri: str, dest: Path) -> Path`.

- [ ] **Step 1: Написать падающий тест `tests/test_totp.py`**

```python
from pathlib import Path
from codex_mgr.totp import extract_secret, generate_code, build_otpauth_uri, render_qr_ascii, save_qr_png


def test_extract_secret_from_base32_and_uri(tmp_path: Path):
    raw_secret = "JBSWY3DPEHPK3PXP"
    assert extract_secret("jbsw y3dp ehpk 3pxp") == raw_secret
    uri = f"otpauth://totp/OpenAI:user%40example.com?secret={raw_secret}&issuer=OpenAI"
    assert extract_secret(uri) == raw_secret

    code, rem = generate_code(uri)
    assert len(code) == 6 and code.isdigit()
    assert 1 <= rem <= 30

    built = build_otpauth_uri(raw_secret, "user@example.com")
    assert raw_secret in built and "OpenAI" in built
    assert len(render_qr_ascii(built)) > 20

    png = save_qr_png(built, tmp_path / "qr.png")
    assert png.exists() and png.stat().st_size > 100
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_totp.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `src/codex_mgr/totp.py`**

Реализовать парсинг `otpauth://` через `urllib.parse`, очистку пробелов/перевод в uppercase Base32, `pyotp.TOTP(secret).now()` + остаток окна `30 - (int(time.time()) % 30)`, рендер QR через `qrcode.QRCode` (в ASCII и PNG с `chmod 0o600`).

- [ ] **Step 4: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_totp.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/totp.py tests/test_totp.py
git commit -m "feat: add local TOTP code generator and QR exporter"
```

---

### Task 4: Пул и быстрый OpenAI-сканер прокси `proxy.py`

**Files:**
- Create: `src/codex_mgr/proxy.py`
- Test: `tests/test_proxy.py`

**Interfaces:**
- Produces:
  - `ParsedProxy(raw_url, host, port, username, password)`
  - `ProxyCheckResult(proxy, exit_ip, country, timezone, is_hosting, openai_latency_ms, verdict, reason)`
  - `parse_proxy(line: str) -> ParsedProxy` (поддерживает `http://user:pass@h:p`, `h:p:user:pass`, `user:pass@h:p`, `h:p`)
  - `load_proxy_lines(file_path: Path) -> list[ParsedProxy]`
  - `check_proxy(proxy: ParsedProxy, timeout: float = 8.0, http_get=None) -> ProxyCheckResult`
  - `scan_proxies(proxies: list[ParsedProxy], concurrency: int = 10, timeout: float = 8.0, checker=None) -> list[ProxyCheckResult]`

- [ ] **Step 1: Написать падающий тест `tests/test_proxy.py`**

```python
from codex_mgr.proxy import parse_proxy, check_proxy, scan_proxies


def test_parse_proxy_formats():
    p1 = parse_proxy("1.2.3.4:8080:alice:secret")
    assert p1.raw_url == "http://alice:secret@1.2.3.4:8080"
    p2 = parse_proxy("http://alice:secret@1.2.3.4:8080")
    assert p2 == p1
    p3 = parse_proxy("alice:secret@1.2.3.4:8080")
    assert p3 == p1
    p4 = parse_proxy("1.2.3.4:8080")
    assert p4.raw_url == "http://1.2.3.4:8080" and p4.username is None


def test_check_proxy_verdicts():
    proxy = parse_proxy("1.2.3.4:8080:u:p")

    def fake_good(url, proxy_url, timeout):
        if "ipinfo.io" in url:
            return (200, {}, {"ip": "1.2.3.4", "country": "NL", "timezone": "Europe/Amsterdam", "org": "AS1234 KPN"}, 120)
        return (200, {}, {"persona": "chatgpt"}, 180)

    r_good = check_proxy(proxy, http_get=fake_good)
    assert r_good.verdict == "good"
    assert r_good.openai_latency_ms == 180
    assert r_good.timezone == "Europe/Amsterdam"

    def fake_dc(url, proxy_url, timeout):
        if "ipinfo.io" in url:
            return (200, {}, {"ip": "1.2.3.4", "country": "DE", "timezone": "Europe/Berlin", "org": "AS24940 Hetzner Online GmbH"}, 90)
        return (200, {}, {"persona": "chatgpt"}, 140)

    r_warn = check_proxy(proxy, http_get=fake_dc)
    assert r_warn.verdict == "warn"
    assert r_warn.is_hosting is True

    def fake_cf(url, proxy_url, timeout):
        if "ipinfo.io" in url:
            return (200, {}, {"ip": "1.2.3.4", "country": "US", "timezone": "America/New_York"}, 100)
        return (403, {"cf-mitigated": "challenge"}, {}, 210)

    r_burned = check_proxy(proxy, http_get=fake_cf)
    assert r_burned.verdict == "burned"
    assert r_burned.reason == "cf_challenge"


def test_scan_proxies_sorts_good_then_warn_by_speed():
    p_slow_good = parse_proxy("1.1.1.1:80")
    p_fast_warn = parse_proxy("2.2.2.2:80")
    p_fast_good = parse_proxy("3.3.3.3:80")
    mapping = {
        "1.1.1.1": ("good", 400),
        "2.2.2.2": ("warn", 50),
        "3.3.3.3": ("good", 120),
    }

    def fake_check(p):
        verdict, ms = mapping[p.host]
        from codex_mgr.proxy import ProxyCheckResult
        return ProxyCheckResult(p, p.host, "NL", "Europe/Amsterdam", verdict == "warn", ms, verdict, "ok")

    ranked = scan_proxies([p_slow_good, p_fast_warn, p_fast_good], concurrency=3, checker=fake_check)
    assert [r.proxy.host for r in ranked] == ["3.3.3.3", "1.1.1.1", "2.2.2.2"]
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_proxy.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `src/codex_mgr/proxy.py`**

- Дефолтный `http_get` использует `curl_cffi.requests.Session(impersonate="chrome")` с `proxies={"http": proxy_url, "https": proxy_url}`, `trust_env=False` (гарантированно игнорирует системный `NO_PROXY` и переменные окружения — fail-closed!), замеряя `time.perf_counter()` в мс.
- Проверка `ipinfo.io/json` (плюс эвристика `hosting` по ключевым словам датацентров `hetzner`, `digitalocean`, `amazon`, `aws`, `google cloud`, `ovh`, `linode`, `vultr`, `contabo`, `oracle`, `azure`, `datacenter`, `hosting` или полю `privacy.hosting`).
- Проверка `https://chatgpt.com/backend-api/sentinel/chat-requirements`: `403` или `cf-mitigated` → `burned`; иначе `good` (если не hosting) или `warn` (если hosting).
- `scan_proxies` использует `concurrent.futures.ThreadPoolExecutor(max_workers=concurrency)` и сортирует результаты по `(rank(verdict), openai_latency_ms)`.

- [ ] **Step 4: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_proxy.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/proxy.py tests/test_proxy.py
git commit -m "feat: add HTTP proxy parser, parallel OpenAI speed scanner, and soft-warn verdict"
```

---

### Task 5: Клиент Hero-SMS `herosms.py` (сервис `dr`, цепочка фоллбэков и возврат `setStatus=8`)

**Files:**
- Create: `src/codex_mgr/herosms.py`
- Test: `tests/test_herosms.py`

**Interfaces:**
- Produces: `HeroSMSClient(api_key: str, client: httpx.Client | None = None)` with:
  - `get_balance() -> float`
  - `request_number(country_id: int, service: str = "dr") -> tuple[str, str]` (`(activation_id, phone_number)`)
  - `get_status(activation_id: str) -> tuple[str, str | None]` (`("wait" | "ok" | "cancelled" | "other", code)`)
  - `cancel_activation(activation_id: str) -> str` (`action=setStatus&status=8&id=...`)
  - `poll_for_code(activation_id: str, timeout_sec: float = 150.0, poll_interval: float = 5.0) -> str | None`

- [ ] **Step 1: Написать падающий тест `tests/test_herosms.py`**

```python
import httpx
import respx
import pytest
from codex_mgr.herosms import HeroSMSClient, NoNumbersError

BASE = "https://hero-sms.com/stubs/handler_api.php"


@respx.mock
def test_herosms_balance_order_poll_and_cancel():
    respx.get(BASE, params={"api_key": "k", "action": "getBalance"}).mock(
        return_value=httpx.Response(200, text="ACCESS_BALANCE:5.36")
    )
    respx.get(BASE, params={"api_key": "k", "action": "getNumber", "service": "dr", "country": "4"}).mock(
        return_value=httpx.Response(200, text="NO_NUMBERS")
    )
    respx.get(BASE, params={"api_key": "k", "action": "getNumber", "service": "dr", "country": "16"}).mock(
        return_value=httpx.Response(200, text="ACCESS_NUMBER:999111:447700900123")
    )
    respx.get(BASE, params={"api_key": "k", "action": "getStatus", "id": "999111"}).mock(
        side_effect=[
            httpx.Response(200, text="STATUS_WAIT_CODE"),
            httpx.Response(200, text="STATUS_OK:482910"),
        ]
    )
    respx.get(BASE, params={"api_key": "k", "action": "setStatus", "status": "8", "id": "999111"}).mock(
        return_value=httpx.Response(200, text="ACCESS_CANCEL")
    )

    c = HeroSMSClient("k")
    assert c.get_balance() == 5.36
    with pytest.raises(NoNumbersError):
        c.request_number(4)
    act_id, phone = c.request_number(16)
    assert act_id == "999111" and phone == "447700900123"
    assert c.poll_for_code(act_id, timeout_sec=5.0, poll_interval=0.01) == "482910"
    assert c.cancel_activation(act_id) == "ACCESS_CANCEL"
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_herosms.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `src/codex_mgr/herosms.py`**

Точный протокол `https://hero-sms.com/stubs/handler_api.php`, сервис по умолчанию `"dr"`, явные исключения `NoNumbersError` / `HeroSMSError`, никогда не логировать `api_key`.

- [ ] **Step 4: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_herosms.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/herosms.py tests/test_herosms.py
git commit -m "feat: add Hero-SMS API client with dr service and refund cancellation"
```

---

### Task 6: OAuth2 PKCE + локальный callback `:1455` + обмен/рефреш токенов через прокси (`oauth.py`)

**Files:**
- Create: `src/codex_mgr/oauth.py`
- Test: `tests/test_oauth.py`

**Interfaces:**
- Produces:
  - `PKCEPair(code_verifier, code_challenge, state, authorize_url)`
  - `create_pkce_request(port: int = 1455) -> PKCEPair`
  - `OAuthCallbackServer(expected_state: str, port: int = 1455)` (context manager, `wait_for_code(timeout: float = 180.0) -> str | None`)
  - `exchange_code_for_tokens(code: str, code_verifier: str, proxy_url: str, redirect_uri: str = ..., http_post=None) -> dict`
  - `refresh_oauth_tokens(refresh_token: str, proxy_url: str, http_post=None) -> dict`
  - `decode_jwt_exp(access_token: str) -> datetime | None`
  - `save_codex_auth_files(account_dir: Path, tokens: dict) -> Path` (пишет `codex_auth.json` и `codex_home/auth.json` с `chmod 0o600`)

- [ ] **Step 1: Написать падающий тест `tests/test_oauth.py`**

```python
import base64
import json
import urllib.request
from pathlib import Path
from codex_mgr.oauth import (
    create_pkce_request,
    OAuthCallbackServer,
    exchange_code_for_tokens,
    decode_jwt_exp,
    save_codex_auth_files,
)


def _make_jwt(exp: int) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


def test_pkce_url_and_callback_server():
    pkce = create_pkce_request(port=0)
    assert "client_id=app_EMoamEEZ73f0CkXaXp7hrann" in pkce.authorize_url
    assert pkce.code_challenge in pkce.authorize_url
    assert pkce.state in pkce.authorize_url

    with OAuthCallbackServer(expected_state=pkce.state, port=0) as srv:
        url = f"http://127.0.0.1:{srv.port}/auth/callback?code=abc123&state={pkce.state}"
        with urllib.request.urlopen(url, timeout=3) as resp:
            assert resp.status == 200
        assert srv.wait_for_code(timeout=2.0) == "abc123"


def test_exchange_and_save_auth_files(tmp_path: Path):
    acc_dir = tmp_path / "acc01"
    (acc_dir / "codex_home").mkdir(parents=True)
    fake_tok = _make_jwt(1893456000)

    def fake_post(url, data, proxy_url, timeout):
        assert proxy_url == "http://u:p@1.2.3.4:8080"
        assert data["grant_type"] == "authorization_code"
        return 200, {
            "id_token": "id_tok",
            "access_token": fake_tok,
            "refresh_token": "ref_tok",
            "account_id": "acct_1",
        }

    tokens = exchange_code_for_tokens("code1", "verifier1", "http://u:p@1.2.3.4:8080", http_post=fake_post)
    assert decode_jwt_exp(tokens["access_token"]).year == 2030

    auth_file = save_codex_auth_files(acc_dir, tokens)
    saved = json.loads(auth_file.read_text())
    assert saved["tokens"]["refresh_token"] == "ref_tok"
    assert (acc_dir / "codex_home" / "auth.json").exists()
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_oauth.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `src/codex_mgr/oauth.py`**

- Дефолтный `http_post` использует `httpx.Client(proxy=proxy_url, trust_env=False)` (строго через прокси аккаунта, fail-closed!).
- Извлечь `account_id` из claims `id_token` (`https://api.openai.com/auth` → `chatgpt_account_id`), если сервер не вернул `account_id` в верхнем уровне JSON.
- Сохранять файлы атомарно через `.tmp` + `os.replace` + `chmod 0o600`.

- [ ] **Step 4: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_oauth.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/oauth.py tests/test_oauth.py
git commit -m "feat: add OAuth2 PKCE flow, localhost callback server, and proxied token exchange"
```

---

### Task 7: Быстрый HTTP-чекер квот и capacity jail `checker.py`

**Files:**
- Create: `src/codex_mgr/checker.py`
- Test: `tests/test_checker.py`

**Interfaces:**
- Consumes: `decode_jwt_exp`, `refresh_oauth_tokens` from `oauth.py`.
- Produces:
  - `CheckResult(status, plan_type, quota_5h_used_pct, quota_weekly_used_pct, token_hours_left, jail_probe_status, retry_after_sec, raw_error)`
  - `check_account_http(tokens: dict, proxy_url: str, probe_jail: bool = False, http_call=None) -> CheckResult`

- [ ] **Step 1: Написать падающий тест `tests/test_checker.py`**

```python
import base64, json, time
from codex_mgr.checker import check_account_http


def _jwt_in(hours: int) -> str:
    exp = int(time.time()) + hours * 3600
    b = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{b}.sig"


def test_checker_alive_and_jailed():
    tokens = {"access_token": _jwt_in(100), "account_id": "acct_1"}

    def fake_alive(method, url, headers, json_body, proxy_url, timeout):
        assert proxy_url == "http://1.2.3.4:8080"
        if "wham/usage" in url:
            return 200, {}, {
                "plan_type": "plus",
                "rate_limit": {
                    "primary_window": {"used_percent": 12},
                    "secondary_window": {"used_percent": 35},
                },
            }
        return 200, {}, {"output_text": "pong"}

    res = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_alive)
    assert res.status == "healthy"
    assert res.quota_5h_used_pct == 12
    assert res.quota_weekly_used_pct == 35

    def fake_jailed(method, url, headers, json_body, proxy_url, timeout):
        if "wham/usage" in url:
            return 200, {}, {"plan_type": "plus"}
        return 503, {"retry-after": "352"}, {"error": {"code": "server_is_overloaded", "message": "Selected model is at capacity"}}

    res_jail = check_account_http(tokens, "http://1.2.3.4:8080", probe_jail=True, http_call=fake_jailed)
    assert res_jail.status == "jailed_403"
    assert res_jail.retry_after_sec == 352
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_checker.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `src/codex_mgr/checker.py`**

- Использовать `curl_cffi.requests.Session(impersonate="chrome")` с `trust_env=False` и `proxies={"http": proxy_url, "https": proxy_url}`.
- Сначала локально проверять `decode_jwt_exp(access_token)` — если истёк, сразу вернуть `status="session_expired"` без сетевых запросов.
- Запрашивать `GET https://chatgpt.com/backend-api/wham/usage` с `Authorization: Bearer <access_token>` и `ChatGPT-Account-Id: <account_id>`.
- При `probe_jail=True`: 1 запрос `POST https://chatgpt.com/backend-api/codex/responses` (`model="gpt-6.2-sol"`, `store=False`, `stream=False`, минимальный промпт `"Reply with just: pong"`), **0 ретраев**:
  - `server_is_overloaded` / `at capacity` / `403` → `status="jailed_403"`
  - `usage_limit_reached` / `429` → `status="quota_exhausted"`
  - `401` → `status="session_expired"`
  - `200` → `status="healthy"`

- [ ] **Step 4: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_checker.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/checker.py tests/test_checker.py
git commit -m "feat: add direct curl_cffi HTTP quota and capacity-jail checker"
```

---

### Task 8: Адаптер браузера `browser/base.py` и `browser/aliasmode.py`

**Files:**
- Create: `src/codex_mgr/browser/__init__.py`
- Create: `src/codex_mgr/browser/base.py`
- Create: `src/codex_mgr/browser/aliasmode.py`
- Test: `tests/test_aliasmode.py`

**Interfaces:**
- Consumes: `ParsedProxy` from `proxy.py`.
- Produces: `BrowserSession(profile_id, cdp_url, debug_port)`, `BrowserDriver` Protocol, `AliasModeDriver(api_url="http://127.0.0.1:50400")` with:
  - `healthcheck() -> bool`
  - `create_profile(name: str, proxy: ParsedProxy, group: str = "codex") -> str` (строго `engine="chromium"`, `chromiumRuntime="aliasmode"`)
  - `open_profile(profile_id: str) -> BrowserSession`
  - `get_active_session(profile_id: str) -> BrowserSession | None`
  - `close_profile(profile_id: str) -> None`
  - `update_profile_proxy(profile_id: str, proxy: ParsedProxy) -> None`

- [ ] **Step 1: Проверить точные endpoint'ы создания/открытия профиля в AliasMode Local API**

Run (read-only check + create/delete temp test if needed, или проверка документации/ответов `127.0.0.1:50400`):
```bash
curl -sS http://127.0.0.1:50400/status
curl -sS "http://127.0.0.1:50400/api/v1/user/list?page=1&page_size=5"
```
Зафиксировать точный формат AdsPower-совместимого Local API AliasMode (`/api/v1/user/create`, `/api/v1/user/update`, `/api/v1/browser/start`, `/api/v1/browser/stop`, `/api/v1/browser/active`).

- [ ] **Step 2: Написать падающий тест `tests/test_aliasmode.py`**

```python
import httpx
import respx
from codex_mgr.browser.aliasmode import AliasModeDriver
from codex_mgr.proxy import parse_proxy

API = "http://127.0.0.1:50400"


@respx.mock
def test_aliasmode_driver_lifecycle():
    respx.get(f"{API}/status").mock(return_value=httpx.Response(200, json={"code": 0, "msg": "success"}))
    respx.post(f"{API}/api/v1/user/create").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"id": "prof_123"}})
    )
    respx.get(f"{API}/api/v1/browser/start", params={"user_id": "prof_123"}).mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"ws": {"puppeteer": "ws://127.0.0.1:9333/devtools/browser/abc"}}},
        )
    )
    respx.get(f"{API}/api/v1/browser/stop", params={"user_id": "prof_123"}).mock(
        return_value=httpx.Response(200, json={"code": 0, "msg": "success"})
    )

    drv = AliasModeDriver(API)
    assert drv.healthcheck() is True
    pid = drv.create_profile("acc01", parse_proxy("1.2.3.4:8080:u:p"))
    assert pid == "prof_123"
    # Verify chromium engine was explicitly sent
    sent_payload = respx.calls[1].request.content.decode()
    assert "chromium" in sent_payload.lower()

    session = drv.open_profile(pid)
    assert session.cdp_url.startswith("ws://127.0.0.1:9333/")
    drv.close_profile(pid)
```

- [ ] **Step 3: Проверить падение**

Run: `uv run pytest tests/test_aliasmode.py -v`
Expected: FAIL.

- [ ] **Step 4: Реализовать `base.py` и `aliasmode.py`**

- В `aliasmode.py` использовать `httpx.Client(base_url=api_url, trust_env=False, timeout=30.0)`.
- Если профиль уже открыт (`get_active_session` вернул `Active`), `open_profile` возвращает существующий `BrowserSession` без лишнего рестарта.

- [ ] **Step 5: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_aliasmode.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/browser/ tests/test_aliasmode.py
git commit -m "feat: add BrowserDriver interface and AliasMode Local API Chromium adapter"
```

---

### Task 9: Общий каркас Playwright-воркфлоу (`flows/common.py` + 5 сценариев `flows/*.py`)

**Files:**
- Create: `src/codex_mgr/flows/__init__.py`
- Create: `src/codex_mgr/flows/common.py`
- Create: `src/codex_mgr/flows/login.py`
- Create: `src/codex_mgr/flows/rotate_2fa.py`
- Create: `src/codex_mgr/flows/phone.py`
- Create: `src/codex_mgr/flows/codex_oauth.py`
- Create: `src/codex_mgr/flows/credentials.py`
- Test: `tests/test_flows_common.py`

**Interfaces:**
- Consumes: `BrowserSession`, `totp.generate_code`, `herosms.HeroSMSClient`, `oauth.create_pkce_request / OAuthCallbackServer / exchange_code_for_tokens`.
- Produces:
  - `FlowResult(ok, status, account, profile_id, cdp_url, current_url, next_action, message, data)` with `.to_dict()`.
  - `notify_macos(title: str, message: str) -> None`
  - `detect_captcha(page) -> bool`
  - `run_login_flow(page, session, account, account_path) -> FlowResult`
  - `run_rotate_2fa_flow(page, session, account, account_path) -> FlowResult`
  - `run_bind_phone_flow(page, session, account, sms_client, countries) -> FlowResult`
  - `run_codex_oauth_flow(page, session, account, proxy_url, account_path) -> FlowResult`
  - `run_check_email_ready_flow(page, session, account) -> FlowResult`
  - `run_change_email_flow(page, session, account, new_email, email_code=None) -> FlowResult`
  - `run_change_password_flow(page, session, account, new_password, email_code=None, logout_all=False) -> FlowResult`

- [ ] **Step 1: Написать падающий тест `tests/test_flows_common.py`**

```python
from codex_mgr.flows.common import FlowResult, detect_captcha_from_signals


def test_flow_result_contract_and_captcha_detector():
    r = FlowResult(
        ok=False,
        status="needs_human",
        account="acc01",
        profile_id="p1",
        cdp_url="ws://127.0.0.1:9333/devtools/browser/x",
        current_url="https://auth.openai.com/log-in",
        next_action="human_captcha",
        message="Cloudflare Turnstile detected",
        data={},
    )
    d = r.to_dict()
    assert d["status"] == "needs_human"
    assert d["next_action"] == "human_captcha"

    assert detect_captcha_from_signals("https://chatgpt.com/cdn-cgi/challenge", "Just a moment...") is True
    assert detect_captcha_from_signals("https://chatgpt.com/", "ChatGPT") is False
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_flows_common.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `flows/common.py` и базовые реализации 5 воркфлоу**

- Все воркфлоу подключаются через `playwright.sync_api.sync_playwright()` → `chromium.connect_over_cdp(session.cdp_url)`, используют устойчивые локаторы (`get_by_role`, `get_by_label`, `input[type=...]`), проверяют `detect_captcha(page)` на каждом переходе и **никогда не закрывают браузер**, если вернули `needs_human` или `needs_agent`.
- `flows/phone.py` обязательно оборачивает каждую попытку в `try/except/finally` с вызовом `sms_client.cancel_activation(act_id)` (`setStatus=8`) при отказе OpenAI или таймауте.
- `flows/login.py` после успешного входа вызывает внутри контекста страницы `fetch('/api/auth/session')` → сохраняет `web_session.json` и извлекает `plan_type` / `subscription_expires_at`.

- [ ] **Step 4: Прогнать тесты и закоммитить**

Run: `uv run pytest tests/test_flows_common.py -v`
Expected: PASS.
```bash
git add src/codex_mgr/flows/ tests/test_flows_common.py
git commit -m "feat: add Playwright CDP flows and hybrid FlowResult contract"
```

---

### Task 10: CLI `cli.py` + `skill/SKILL.md`

**Files:**
- Create: `src/codex_mgr/cli.py`
- Create: `skill/SKILL.md`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `config`, `db`, `proxy`, `totp`, `herosms`, `oauth`, `checker`, `browser.aliasmode`, `flows.*`.
- Produces: CLI `codex-mgr` с подкомандами `proxy` (`import`, `scan`, `check`, `list`) и `acc` (`add`, `set-proxy`, `unbind-proxy`, `list`, `show`, `open`, `login`, `rotate-2fa`, `2fa-code`, `2fa-qr`, `check-email-ready`, `change-email`, `change-password`, `bind-phone`, `codex-auth`, `check`, `cooldown`, `export`). Все команды поддерживают `--json`.

- [ ] **Step 1: Написать падающий тест `tests/test_cli.py`**

```python
import json
from pathlib import Path
from typer.testing import CliRunner
from codex_mgr.cli import app

runner = CliRunner()


def test_cli_proxy_import_and_acc_list_json(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pfile = tmp_path / "proxies.txt"
    pfile.write_text("1.2.3.4:8080:u:p\n5.6.7.8:9090\n")

    r1 = runner.invoke(app, ["proxy", "import", str(pfile), "--json"])
    assert r1.exit_code == 0, r1.output
    data1 = json.loads(r1.output)
    assert data1["imported"] == 2

    r2 = runner.invoke(app, ["proxy", "list", "--json"])
    assert r2.exit_code == 0
    assert len(json.loads(r2.output)["proxies"]) == 2

    r3 = runner.invoke(app, ["acc", "list", "--json"])
    assert r3.exit_code == 0
    assert json.loads(r3.output)["accounts"] == []
```

- [ ] **Step 2: Проверить падение**

Run: `uv run pytest tests/test_cli.py -v`
Expected: FAIL.

- [ ] **Step 3: Реализовать `src/codex_mgr/cli.py` и `skill/SKILL.md`**

- В `cli.py`:
  - Все команды с `--json` выводят строго валидный JSON без лишнего текста и без печати паролей/токенов/секретов (маскировать `password`, `totp_secret`, `proxy.password`).
  - Команда `acc add` с `--auto-proxy` автоматически вызывает `db.pick_best_free_proxy()` (самая быстрая свободная `good`, иначе самая быстрая `warn` с полем `warning` в ответе).
  - Команды, дёргающие аккаунт, сначала проверяют `db.is_in_cooldown(acc)` и при активном cooldown без `--force` сразу возвращают `{"ok": false, "status": "blocked_by_cooldown", ...}`.
- В `skill/SKILL.md`:
  - Чёткая шпаргалка для любого агента: порядок онбординга, как пользоваться `proxy scan` + `acc add --auto-proxy`, запрет на пошаговые `browser_snapshot` при наличии CLI-команды, маппинг естественных фраз пользователя («заведи акк», «покажи статус всех акков», «релогинь», «добавь номер», «смени 2FA и покажи QR») на точные `--json` команды `codex-mgr`, и пошаговый протокол перехвата руля через `aliasmode_browser_select` при `status == "needs_agent"`.
  - В конце Task 10 (с подтверждением пользователя, т.к. путь вне проекта) подключить скилл глобально симлинком `ln -sfn "$(pwd)/skill" ~/.agents/skills/codex-manager`, чтобы любой агент в любом новом чате сразу видел этот скилл автоматически.

- [ ] **Step 4: Прогнать весь набор тестов и закоммитить**

Run: `uv run pytest -v`
Expected: ALL tests PASS.
```bash
git add src/codex_mgr/cli.py skill/SKILL.md tests/test_cli.py
git commit -m "feat: add codex-mgr CLI (--json + rich) and agent SKILL.md"
```

---

### Task 11: Фаза B — Самостоятельная калибровка живых селекторов OpenAI + проверка на реальном профиле

**Цель:** убедиться, что `flows/*.py` бьют в **реальные** экраны и селекторы OpenAI (а не угаданные), максимально без участия пользователя.

- [ ] **Step 1: Read-only smoke-тест утилит**
  - Попросить пользователя ввести `HERO_SMS_API_KEY` через скрытый macOS popup (`osascript ... hidden answer true`) и сохранить в `.env` (`chmod 600`).
  - Проверить `uv run codex-mgr proxy scan data/proxies.txt` (если пользователь положит список прокси) и `HeroSMSClient.get_balance()`.

- [ ] **Step 2: Калибровка селекторов на живом профиле AliasMode**
  - Агент **сам** открывает тестовый/рабочий профиль в AliasMode, инспектирует реальные экраны OpenAI (`auth.openai.com` логин + 2FA, Settings → Security смена 2FA, экран привязки телефона, OAuth-согласие Codex, экран смены почты/пароля) через Playwright / `browser_snapshot`.
  - Участие пользователя запрашивается **только** если: (а) нужны тестовые креды/почта, (б) вылезла CAPTCHA/Turnstile, (в) нужен код с почты.
  - Обновить реальные локаторы в `src/codex_mgr/flows/*.py` и зафиксировать коммитом `fix: calibrate live OpenAI selectors in Playwright flows`.

- [ ] **Step 3: Финальная проверка перед завершением Подпроекта 1**
  - Запустить `uv run pytest -v` — все юнит-тесты зелёные.
  - Проверить `git status` и прогнать grep на отсутствие секретов в отслеживаемых файлах.
  - Продемонстрировать пользователю сводку `codex-mgr acc list` и рабочий `data/accounts/<alias>/codex_auth.json`.
