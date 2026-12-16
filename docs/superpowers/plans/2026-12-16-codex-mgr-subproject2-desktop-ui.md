# Codex Account Manager (Подпроект 2: Desktop `.app` + Menu Bar + In-Memory Proxy Router) — Implementation Plan

> **Статус:** План на утверждение перед автономным ночным запуском.  
> **База:** Поверх готового ядра Подпроекта 1 (`src/codex_mgr/`, `data/vault.db`, `32/32` юнит-тестов).

**Goal:** Собрать нативное macOS-приложение **`CodexManager.app`** (плюс установщик **`dist/CodexManager.dmg`**) с иконкой в Menu Bar, красивым локальным дашбордом (весь функционал CLI в 1 клик), встроенным in-memory прокси-роутером `1:1:1` (переключение за ~10 мс без `launchctl kickstart`), поддержкой `headless` по запросу, и полной проверкой через субагентов (**Frontend Designer**, **Visual Reviewer**, **QA Tester**).

---

## Согласованные параметры и архитектурные решения

1. **Прокси-роутер (`127.0.0.1:18088` на старте):**
   - Работает по той же схеме, что `CodexProxyBridge` (HTTP + HTTPS `CONNECT` + `Basic Auth` к upstream-прокси), но держит `active_upstream` **в памяти** — переключение за ~10 мс без рестарта процесса.
   - На старте поднимается на отдельном порту **`127.0.0.1:18088`**, чтобы не ломать текущий `18080`. В настройках приложения и CLI предусмотрена кнопка/команда безопасного переключения на `18080` (с бэкапом старого конфига).
   - **Fail-closed:** если у активного аккаунта нет прокси или он `deactivated` — роутер возвращает `503` и никогда не выпускает трафик с голого IP.
2. **Мягкие страховки при переключении (`switcher.py`):**
   - Перед переключением с текущего акка делает **sync-back** (`~/.codex/auth.json` → `data/accounts/<prev>/codex_auth.json` + `codex_home/auth.json`), чтобы не терять обновлённый `refresh_token`.
   - `deactivated` — кнопка `Switch` неактивна.
   - `cooldown` / `jailed_403` — **мягкое предупреждение** в UI с кнопкой «Переключить всё равно» (в CLI — `--force`), без душных жёстких стен.
3. **Изоляция `installation_id` при `switch`:**
   - **По умолчанию: ВКЛ** (тумблер в Настройках для отключения в 1 клик).
   - Текущий `~/.codex/installation_id` сохраняется за `acc01` (ничего не ломает для текущего активного акка), остальные аккаунты получают и хранят свой постоянный UUID в `data/accounts/<alias>/codex_home/installation_id`.
   - Локальная история чатов, `config.toml`, MCP и скиллы в `~/.codex/` **не трогаются**.
4. **Теневой режим браузера (`headless`):**
   - **По умолчанию: `False`** (видимое окно AliasMode).
   - Включается по запросу: флаг `--headless` в CLI или тумблер в UI.
   - При `needs_human` (CAPTCHA/Turnstile) или `needs_agent` в `headless`-режиме — сохраняется скриншот и профиль **автоматически переоткрывается в видимом окне** на нужном URL.
5. **Нативная macOS-прилка (`CodexManager.app` + `dist/CodexManager.dmg`):**
   - **Нативный Swift-хост (`macos/CodexManager.swift`, компилируется системным `swiftc`):**
     - Настоящее macOS-окно `NSWindow` + `WKWebView` (тёмный macOS-titlebar, `Cmd+W` сворачивает в трей, клик по иконке Dock/Menu Bar возвращает окно).
     - Нативная иконка **Menu Bar (`NSStatusBar`)**: показывает `⚡ acc01 · 0%/7%`, выпадающее меню с переключением аккаунта в 1 клик (`🟢`/`🟡`/`🔴`), обновлением квот, открытием главного окна, статусом роутера.
     - Автоматически поднимает и аккуратно гасит локальный Python-бэкенд (`127.0.0.1:8787` + Router `127.0.0.1:18088`).
     - Генерируем кастомную macOS-иконку `.icns` (`iconutil`) и пакуем `dist/CodexManager.app` + `dist/CodexManager.dmg` (`hdiutil`).
   - **Фронтенд (`ui/`, React + Vite + Tailwind CSS v4):**
     - Собирается в статический бандл `src/codex_mgr/web/static/` (работает 100% локально без интернета/CDN).
     - Полное покрытие всех возможностей CLI + живая лента фоновых задач.

---

## Карта новых и обновляемых файлов

- `src/codex_mgr/browser/aliasmode.py` — параметр `headless: bool = False` в `open_profile`, авто-переоткрытие в видимом режиме при `needs_human`/`needs_agent`.
- `src/codex_mgr/router.py` — асинхронный in-memory HTTP/CONNECT прокси-роутер (fail-closed, hot-swap upstream за ~10 мс, статистика запросов).
- `src/codex_mgr/switcher.py` — атомарный свитчер: sync-back `refresh_token`, hot-swap роутера (или fallback на `CodexProxyBridge`), запись `~/.codex/auth.json` + опциональный `installation_id`, мягкий `--restart-codex`.
- `src/codex_mgr/settings_store.py` — локальные настройки приложения в `data/app_settings.json` (`chmod 600`: `router_port`, `headless_default`, `isolate_installation_id`, `auto_check_enabled`, `auto_check_interval_min`, `active_alias`).
- `src/codex_mgr/web/jobs.py` — менеджер фоновых задач (`JobManager`: `login`, `codex-auth`, `check`, `probe-jail`, `proxy-scan`, `batch-add`, `logout-all`) с живыми логами/статусом (без блокировки API и UI).
- `src/codex_mgr/web/api.py` — FastAPI сервер (`127.0.0.1:8787`), REST API + SSE поток задач/статусов + раздача собранного фронтенда. Строгая маскировка всех секретов (пароли, токены, TOTP-секреты, пароли прокси никогда не уходят в JSON).
- `src/codex_mgr/cli.py` — новые команды:
  - `codex-mgr acc switch <alias> [--force] [--restart-codex] [--json]`
  - `codex-mgr serve [--port 8787] [--router-port 18088]`
  - `codex-mgr up` (запуск `CodexManager.app` или локального сервера)
  - флаг `--headless` на браузерных командах (`open`, `login`, `codex-auth`, `check-email-ready`, `logout-all`).
- `ui/` — React + TypeScript + Vite + Tailwind CSS v4 фронтенд (собирается в `src/codex_mgr/web/static/`):
  - **Экран «Аккаунты»:** карточки/таблица (alias, email, статус, план, прогресс-бары `5h %` / `weekly %`, задержка пробы `1.3s` vs `6s+`, страна + флаг + замаскированная прокси + пинг, таймер отлёжки 24ч, кнопки в 1 клик: `Switch`, `Browser`, `Check`, `Jail`, `Login`, `OAuth`, `2FA + QR`, `Log out all`, `Cooldown`, `Delete + Blacklist`).
  - **Модалка «Добавить аккаунты»:** одиночный и пачечный импорт (`email\tpassword` + вставка `otpauth://` экспорта с авто-матчингом по email!), переключатель «Обычное добавление» / «Новый акк».
  - **Экран «Прокси-пул»:** импорт, `Scan Pool` с прогрессом, фильтры (`good`/`warn`/`burned`/`free`), привязка к аккаунту.
  - **Экран «Чёрный список и События»:** управление `blacklist`, живая лента фоновых задач и аудит-лога `events`.
  - **Экран «Настройки»:** тумблеры (`headless`, `installation_id`, `auto-check wham/usage` строго по прокси каждого акка без `cooldown`/`jailed`, порт роутера `18088`/`18080`, баланс Hero-SMS).
- `macos/CodexManager.swift` + `macos/build_app.sh` — сборка нативного `dist/CodexManager.app` (Menu Bar + WKWebView окно + `.icns` иконка) и `dist/CodexManager.dmg`.
- `tests/test_router.py`, `tests/test_switcher.py`, `tests/test_web_api.py` — изолированные юнит- и API-тесты.

---

## Пошаговый план выполнения (Tasks 1–8)

### Task 1: `headless` в AliasMode + `settings_store.py`
- Добавить `headless: bool = False` в `AliasModeDriver.open_profile()` (с проверкой реального параметра на `127.0.0.1:50400`) и авто-переоткрытие в видимом окне при `needs_human`/`needs_agent`.
- Добавить флаг `--headless` в браузерные команды `cli.py`.
- Создать `src/codex_mgr/settings_store.py` (`data/app_settings.json`, `chmod 600`, дефолты: `router_port=18088`, `headless_default=False`, `isolate_installation_id=True`).
- Тесты + коммит.

### Task 2: In-Memory Proxy Router (`src/codex_mgr/router.py`)
- Реализовать `InMemoryProxyRouter` на `asyncio` (HTTP + HTTPS `CONNECT`, `Proxy-Authorization: Basic` к upstream, fail-closed `503` без активной прокси, мгновенный `set_upstream(proxy, alias)` без рестарта, потокобезопасная статистика).
- Тесты в `tests/test_router.py` (реальный локальный echo/upstream сервер на эфемерном порту: проверка fail-closed, hot-swap между двумя upstream за <50 мс, отсутствие утечки пароля прокси в статус).
- Коммит.

### Task 3: Атомарный свитчер (`src/codex_mgr/switcher.py` + `codex-mgr acc switch`)
- Реализовать `switch_account()`:
  - sync-back текущего `~/.codex/auth.json` обратно в папку предыдущего акка;
  - мягкая проверка `deactivated` / `cooldown` / `jailed_403` (обход с `force=True`);
  - переключение upstream в `InMemoryProxyRouter` (или fallback на обновление `CodexProxyBridge` при работе без запущенного роутера);
  - атомарная запись `~/.codex/auth.json` (`0600`) + персонального `installation_id` (при включённом тумблере; текущий UUID закрепляется за `acc01`);
  - опциональный `--restart-codex`.
- Тесты в `tests/test_switcher.py` (на `tmp_path`, 0 касаний реального `~/.codex/` в юнит-тестах).
- Коммит.

### Task 4: FastAPI Backend + JobManager (`src/codex_mgr/web/`)
- Добавить `fastapi`, `uvicorn[standard]` в `pyproject.toml` (`uv`).
- Реализовать `JobManager` (фоновые потоки для долгих операций + живой статус/логи + защита от параллельных OAuth на порту `:1455` через `threading.Lock`).
- Реализовать REST API (`src/codex_mgr/web/api.py`):
  - `GET /api/overview` (аккаунты + активный акк + статус роутера + сводка прокси + Hero-SMS баланс кэш)
  - `POST /api/accounts`, `POST /api/accounts/batch`, `POST /api/accounts/{alias}/switch`, `POST /api/accounts/{alias}/action/{login|codex-auth|check|probe-jail|logout-all|open|cooldown|clear-cooldown}`, `GET /api/accounts/{alias}/2fa` (6-значный код + data-URI QR PNG, без печати сырого секрета в списке), `DELETE /api/accounts/{alias}`
  - `GET /api/proxies`, `POST /api/proxies/import`, `POST /api/proxies/scan`, `POST /api/accounts/{alias}/proxy`
  - `GET/POST/DELETE /api/blacklist`, `GET /api/events`, `GET /api/jobs`, `GET/PATCH /api/settings`
  - Фоновый планировщик read-only опроса `wham/usage` (если включён в настройках: только `codex_ready`, строго через прокси каждого акка, обходит `cooldown`/`jailed`/`deactivated`).
- Тесты в `tests/test_web_api.py` (все эндпоинты + проверка отсутствия паролей/токенов/ключей в ответах).
- Коммит.

### Task 5: Фронтенд UI (`ui/`, делегируется субагенту **Frontend Designer**)
- Применить эстетику нативного macOS desktop-инструмента (Linear / Raycast / macOS Sequoia dark theme, чёткая иерархия, системный macOS шрифт + моноширинные цифры `tabular-nums`, без шаблонного ИИ-дизайна).
- Реализовать все 4 раздела: **Аккаунты**, **Прокси-пул**, **Чёрный список и Задачи**, **Настройки**, + модалка **2FA Code + QR**, + модалка **Добавить аккаунт(ы) пачкой**, + мягкое подтверждение при `Switch` на `cooldown`/`jailed`, + уведомления-тосты и живой прогресс фоновых задач.
- Собрать статический бандл в `src/codex_mgr/web/static/`.
- Коммит.

### Task 6: Нативное macOS-приложение (`macos/CodexManager.swift` → `dist/CodexManager.app` + `dist/CodexManager.dmg`)
- Сгенерировать векторную/PNG иконку приложения и собрать `.icns` (`iconutil`).
- Написать нативный Swift-хост (`AppKit` + `WebKit`):
  - `NSStatusBar` Menu Bar с живым заголовком `⚡ acc01 · 0%/7%`, списком аккаунтов (`🟢`/`🟡`/`🔴`) и переключением в 1 клик, кнопками «Открыть CodexManager», «Обновить квоты», «Выход».
  - `NSWindow` + `WKWebView` с нативным macOS-окном (скрытие в трей по `Cmd+W` / крестику, открытие по клику на Dock или Menu Bar).
  - Запуск/остановка локального Python-сервера (`codex-mgr serve`) и чистый выход при Quit.
- Собрать `dist/CodexManager.app` и упаковать `dist/CodexManager.dmg` (`hdiutil`).
- Добавить `dist/` в `.gitignore` (кроме исходников `macos/`), но оставить готовые артефакты локально для пользователя.
- Коммит.

### Task 7: Визуальная проверка и QA через субагентов (**Visual Reviewer** + **QA Tester**)
- Поднять живой `codex-mgr serve` на `127.0.0.1:8787` + `127.0.0.1:18088` (на изолированной тестовой копии БД или read-only на реальной, без мутаций боевых аккаунтов!).
- **Субагент Visual Reviewer:** через Playwright снимает реальные скриншоты всех 4 вкладок, модалок (`2FA + QR`, `Добавить пачкой`, `Switch warning`), проверяет визуальное качество, контраст, обрезки текста, выравнивание — правим все найденные недочёты и пересобираем UI.
- **Субагент QA Tester:** прокликивает через Playwright все интерактивные сценарии (фильтрация, поиск, добавление/удаление на тестовой БД, переключение, проверка отсутствия консольных ошибок, 4xx/5xx и утечек секретов в DOM/сети).
- Проверить реальный запуск `dist/CodexManager.app` (окно + Menu Bar + живой запрос через `127.0.0.1:18088`).

### Task 8: Финальная проверка, `SKILL.md` и отчёт
- Обновить [skill/SKILL.md](../../../skill/SKILL.md) и `README.md` (`codex-mgr acc switch`, `codex-mgr serve`, `CodexManager.app`, `--headless`).
- Прогнать `uv run pytest -v` (все тесты зелёные), `git status`, `git grep` на отсутствие секретов в отслеживаемых файлах.
- Подготовить финальную сводку со скриншотами UI и инструкцией запуска `dist/CodexManager.app` / `dist/CodexManager.dmg`.
