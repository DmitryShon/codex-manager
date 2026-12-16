# Спецификация: Портативный экспорт/импорт, автономный DMG, универсальный скилл и защита от утечек

**Дата:** 2026-12-16  
**Статус:** Утверждено пользователем  
**Проект:** `codex-mgr` / `CodexManager.app`

---

## 1. Цель

Подготовить проект к публикации в публичном GitHub-репозитории и обеспечить перенос на другой Mac (рабочий компьютер) за минимальное число действий:

1. **Установка приложения из готового `CodexManager.dmg`** (из GitHub Releases): перетащил в `/Applications`, открыл — приложение само разворачивает локальное Python-окружение при первом запуске (без `git`, `npm` и ручной настройки).
2. **Полный экспорт/импорт в один JSON-файл** (`codex-mgr-backup.json`): прокси, аккаунты, привязки, OAuth-токены (`codex_auth.json`), `codex_home/` (`installation_id`, `auth.json`), `web_session.json`, `passkey.json`, чёрный список, история кредов, `app_settings.json` и (опционально) `.env`. Удобные кнопки в UI (вкладка Настройки) + CLI-команды `codex-mgr backup export|import`.
3. **Универсальный глобальный CLI и скилл для AI-агентов (Antigravity и Codex):** одна кнопка в UI (и команда `codex-mgr skill install` / `./install.sh`) ставит `~/.local/bin/codex-mgr`, сохраняет путь данных в `~/.config/codex-mgr/home` и подключает универсальный `SKILL.md` в `~/.agents/skills/codex-manager` и `~/.codex/skills/codex-manager` (плюс `~/.claude/skills` / `~/.cursor/skills`, если установлены) — без хардкода личных путей.
4. **Защита от утечек и чистый публичный GitHub:** удаление всех локальных путей и персональных упоминаний, расширенный `.gitignore`, скрипт проверки утечек `scripts/check_leaks.sh` + git `pre-commit` hook, и чистый initial commit без следов старой истории.

---

## 2. Архитектура по компонентам

### 2.1. Полный экспорт и импорт (`src/codex_mgr/backup.py`)

- **Схема JSON (`schema_version: 1`):**
  ```json
  {
    "schema_version": 1,
    "exported_at": "2026-12-16T10:00:00+00:00",
    "app_version": "0.1.0",
    "app_settings": { ... },
    "env": { "HERO_SMS_API_KEY": "...", "HERO_SMS_COUNTRIES": "4,16,10,52", ... },
    "proxies_txt": "...",
    "proxies": [ { "raw_url": "...", "host": "...", "port": 8080, ... } ],
    "accounts": [
      {
        "alias": "acc01",
        "email": "...",
        "password": "...",
        "totp_secret": "...",
        "phone": "...",
        "proxy_raw_url": "http://...",
        "aliasmode_profile_id": "...",
        "status": "ready",
        "credential_history": [ ... ],
        "files": {
          "codex_auth.json": { "encoding": "utf8", "content": "..." },
          "web_session.json": { "encoding": "utf8", "content": "..." },
          "passkey.json": { "encoding": "utf8", "content": "..." },
          "codex_home/auth.json": { "encoding": "utf8", "content": "..." }
        }
      }
    ],
    "blacklist": [ { "email": "...", "reason": "...", "created_at": "..." } ]
  }
  ```
- **Фильтрация файлов аккаунта:** экспортируются `codex_auth.json`, `web_session.json`, `passkey.json` и все файлы внутри `codex_home/` (текст в `utf8`, бинарники в `base64`). Debug-скриншоты (`*.png`, `*.jpg`) не экспортируются.
- **Режимы импорта:**
  - `mode="merge"` (по умолчанию): upsert прокси по `raw_url`, upsert аккаунтов по `alias` (с разрешением конфликта уникальной прокси/email), восстановление файлов аккаунта, merge чёрного списка и `proxies.txt`, обновление `app_settings.json` и (если включено) `.env`.
  - `mode="replace"`: очистка таблиц БД и директории `data/accounts/` перед загрузкой снимка.
- **Сброс профилей AliasMode:** параметр `reset_aliasmode_profiles=True` (по умолчанию) обнуляет `aliasmode_profile_id` при импорте, так как локальные ID профилей AliasMode не переносимы между машинами. `acc switch`, роутер и `acc check` работают сразу без AliasMode; при последующем запуске браузерного сценария на машине с AliasMode профиль создастся автоматически с той же проксей.
- **Права доступа:** все восстановленные файлы, `.env` и `vault.db` получают `chmod 600`; директории `data/` и `accounts/<alias>/` — `chmod 700`.
- **Защита от path traversal:** относительные пути в `files` строго валидируются (запрещены `..`, абсолютные пути и выход за пределы `data/accounts/<alias>/`).

### 2.2. Глобальный корень данных и установщик CLI/скилла (`config.py`, `installer.py`)

- **Резолвинг `root_dir` (`config.resolve_root_dir`):**
  1. Явный `root_dir` (аргумент функции / `--root`).
  2. Переменная окружения `CODEX_MGR_HOME` (или `CODEX_MGR_PROJECT_DIR`).
  3. Текущая директория `cwd`, если в ней есть маркер проекта (`pyproject.toml` с `name = "codex-mgr"`) или `data/vault.db`.
  4. Сохранённый путь из `~/.config/codex-mgr/home` (если файл существует и директория валидна).
  5. Fallback: `cwd`.
- **Установка CLI и скилла (`src/codex_mgr/installer.py`):**
  - Записывает текущий `root_dir` в `~/.config/codex-mgr/home`.
  - Создаёт исполняемый враппер `~/.local/bin/codex-mgr`, который вызывает `<venv>/bin/codex-mgr` с `CODEX_MGR_HOME=<data_home>` (работает из любой папки любого проекта).
  - Копирует/линкует `SKILL.md` в директории агентов:
    - Antigravity: `~/.agents/skills/codex-manager/SKILL.md`
    - Codex CLI: `~/.codex/skills/codex-manager/SKILL.md`
    - Опционально (если каталоги уже существуют или переданы флагом): Claude Code (`~/.claude/skills/codex-manager/SKILL.md`) и Cursor (`~/.cursor/skills/codex-manager/SKILL.md`).
  - Доступно через CLI (`codex-mgr skill install [--targets ...] --json`), Web API (`GET /api/setup/status`, `POST /api/setup/install-skill`) и кнопку в UI Настроек.

### 2.3. Заглушка AliasMode и ленивое пересоздание профилей

- **`AliasModeUnavailableError(AliasModeError)`** в `src/codex_mgr/browser/aliasmode.py`: перехватывает `httpx.ConnectError` / `httpx.ConnectTimeout` при обращении к AliasMode API и выдаёт понятное сообщение на русском: AliasMode не установлен или не запущен (`<url>`), для переключения аккаунтов, роутера и проверки квот он не требуется.
- **Кешированный статус в `GET /api/overview`:** поле `aliasmode: { available: bool, api_url: str }` с коротким таймаутом (`0.35s`) и кешем 15 сек, чтобы не тормозить дашборд.
- **Авто-создание профиля при `aliasmode_profile_id is None`:** в браузерных хендлерах (`web/api.py` и `cli.py`) если аккаунт был импортирован со сброшенным `aliasmode_profile_id` и AliasMode доступен — профиль автоматически создаётся с привязанной проксей аккаунта и сохраняется в `vault.db`. Если AliasMode недоступен — возвращается понятное уведомление без падения.

### 2.4. Автономный `CodexManager.app` и `CodexManager.dmg`

- **`macos/build_app.sh`:**
  - Упаковывает в `CodexManager.app/Contents/Resources/app/`: `pyproject.toml`, `uv.lock`, `src/` (включая собранную статику `src/codex_mgr/web/static/`), `skill/SKILL.md`, `.env.example`.
  - Не записывает личный путь разработчика в `Info.plist` (для локальной dev-сборки используется только динамический поиск родительской папки репо).
  - Собирает `dist/CodexManager.dmg`.
- **`macos/CodexManager.swift`:**
  - **Выбор рабочего каталога:**
    1. `CODEX_MGR_PROJECT_DIR` / `CODEX_MGR_HOME` из env.
    2. Родительская папка репо, если `.app` запущен прямо из `<repo>/dist/CodexManager.app` (сохраняет dev-режим на текущем Mac).
    3. Если есть `~/.config/codex-mgr/home` с валидным `.venv/bin/codex-mgr` и `data/` — использует его.
    4. Standalone-режим (после установки из `.dmg` в `/Applications`): рабочая папка `~/Library/Application Support/CodexManager/` (`data/`, `.env`, `runtime/` + `.venv/`).
  - **Авто-бутстрап при первом запуске standalone-режима:**
    - Сравнивает версию/хеш `Resources/app` с `runtime/app`. Если не установлено или версия обновилась — синхронизирует исходники в `runtime/app`, находит `uv` (в `PATH`, `/opt/homebrew/bin/uv`, `/usr/local/bin/uv`, `~/.local/bin/uv`, `~/.cargo/bin/uv`; при отсутствии ставит `uv` через официальный инсталлятор `https://astral.sh/uv/install.sh`), выполняет `uv sync --frozen --no-dev` с отображением понятного прогресса в окне.
    - Запускает `codex-mgr serve` с `CODEX_MGR_HOME=<dataRoot>` и передаёт `CODEX_MGR_SKILL_SOURCE=<Resources/app/skill/SKILL.md>`.
  - **Нативные диалоги в `WKWebView`:**
    - `WKUIDelegate.runOpenPanelWith` (`NSOpenPanel`) — чтобы `<input type="file">` работал при импорте JSON.
    - `WKNavigationDelegate` + `WKDownloadDelegate` (`NSSavePanel`) — чтобы кнопка «Экспорт JSON» открывала нативный диалог сохранения файла.

### 2.5. Защита от утечек и публичный релиз

- Зачистка всех `/Users/...` и персональных ссылок в `skill/SKILL.md`, `AGENTS.md`, `docs/superpowers/*`.
- Расширение `.gitignore` паттернами бэкапов и секретов (`*backup*.json`, `*export*.json`, `*.cmbackup`, `*.enc`, `passkey.json`, `*.tar.gz`, `*.zip`, `.codex-mgr-home`).
- `scripts/check_leaks.sh` (проверяет tracked/staged файлы на личные пути, реальные ключи, секретные файлы, JSON-бэкапы) + `./install.sh` (установка из исходников + установка `pre-commit` хука).
- Обновлённый `README.md` с установкой из `.dmg` (и из исходников), инструкцией по переносу JSON, подключением скилла и примечанием про macOS Gatekeeper.
- Финальная чистая ветка / один свежий initial commit после прохождения всех тестов и `scripts/check_leaks.sh`.
