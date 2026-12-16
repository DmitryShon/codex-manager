# Codex Manager (`codex-mgr`)

Локальный менеджер пула аккаунтов OpenAI / ChatGPT / Codex на macOS с жёсткой изоляцией `1 аккаунт ↔ 1 статичный HTTP-прокси ↔ 1 постоянный CODEX_HOME` (и опциональным Chromium-профилем AliasMode для браузерных действий).

## Возможности

- **Нативное macOS-приложение (`CodexManager.app` / `CodexManager.dmg`):** иконка в Menu Bar (`NSStatusBar`), локальный React-дашборд и встроенный fail-closed In-Memory Proxy Router (`127.0.0.1:18088`, hot-swap upstream за ~10 мс).
- **Атомарный свитчер (`acc switch`):** sync-back `refresh_token`, изоляция `installation_id`, горячее переключение прокси-роутера, защита от `cooldown` / `deactivated`.
- **Быстрый HTTP-чекер квот и capacity jail:** `wham/usage` + серия SSE-проб `codex/responses` (`--probe-jail`, `--verify-reserve`, `--auto-swap-proxy`) без запуска браузера.
- **Перенос между Mac в 1 клик (JSON):** экспорт и импорт всех аккаунтов, проксей, токенов (`codex_auth.json` + `codex_home/`), чёрного списка, `app_settings.json` и `.env` из UI или CLI.
- **Универсальный скилл для AI-агентов:** работает из любого проекта в **Antigravity**, **Codex CLI**, **Claude Code** и **Cursor**.
- **Автоматизация браузера (опционально, через AliasMode):** логин, смена 2FA с защитным временным Passkey, Hero-SMS (`dr`), OAuth2 PKCE, смена почты/пароля, `logout-all`, `--headless` с авто-переоткрытием при CAPTCHA.

---

## Быстрая установка на новый Mac

### Способ 1: Готовый `CodexManager.dmg` (рекомендуемый, без `git` и `npm`)

1. Скачайте **`CodexManager.dmg`** со страницы **GitHub Releases**.
2. Откройте `.dmg` и перетащите **`CodexManager.app`** в папку **`Applications`**.
3. При первом запуске (так как приложение имеет ad-hoc подпись без платного Apple Developer ID) снимите quarantine-флаг macOS или разрешите запуск в *Системных настройках → Конфиденциальность и безопасность*:
   ```bash
   xattr -dr com.apple.quarantine /Applications/CodexManager.app
   ```
4. Откройте **CodexManager** из `Applications`:
   - При первом старте приложение само развернёт Python 3.13 + зависимости в `~/Library/Application Support/CodexManager/` (~15–20 секунд, нужен интернет).
   - Откройте вкладку **Настройки**:
     - Нажмите **«Импорт JSON»** и выберите ваш файл бэкапа (`codex-mgr-backup.json`) — аккаунты, прокси, токены и настройки перенесутся сразу.
     - Нажмите **«Установить / обновить CLI и скилл»** — пропишутся глобальная команда `~/.local/bin/codex-mgr` и скилл для **Antigravity** (`~/.agents/skills/codex-manager`) и **Codex CLI** (`~/.codex/skills/codex-manager`).

> **Нужен ли AliasMode на рабочем Mac?**  
> **Нет.** После импорта JSON переключение аккаунтов (`acc switch`), встроенный прокси-роутер, проверка квот/джейла (`acc check --probe-jail`) и автопродление токенов работают напрямую по HTTP без AliasMode. AliasMode нужен только если вы захотите с этого же Mac открывать браузер (логин новых акков, смена 2FA/почты/пароля).

### Способ 2: Из исходников (1 команда)

```bash
git clone <URL-этого-репозитория> ~/codex-manager
cd ~/codex-manager
./install.sh
```

Скрипт поставит `.venv` через `uv`, глобальный CLI `~/.local/bin/codex-mgr`, скиллы для AI-агентов, соберёт и скопирует `/Applications/CodexManager.app`, а также подключит `pre-commit` хук защиты от утечек.

---

## Перенос данных между компьютерами (Экспорт / Импорт JSON)

**Через приложение (вкладка Настройки → «Перенос и бэкап»):**
1. На основном Mac нажмите **«Экспорт JSON»** — сохранится файл `codex-mgr-backup-YYYY-MM-DD.json` (`chmod 600`).
2. Передайте файл на рабочий Mac удобным способом.
3. На рабочем Mac нажмите **«Импорт JSON»** (режим **Merge** добавит/обновит данные, **Replace** заменит целиком; опция *«Сбросить ID профилей AliasMode»* включена по умолчанию — она безопасна для нового Mac).

**Через CLI:**
```bash
# Экспорт всего (аккаунты, прокси, сессии codex_auth/codex_home, настройки, .env)
codex-mgr backup export -o ~/Desktop/codex-mgr-backup.json --json

# Импорт на новом Mac
codex-mgr backup import ~/Desktop/codex-mgr-backup.json --mode merge --json
```

---

## Основные CLI-команды (работают из любого проекта)

Если `~/.local/bin` ещё не в `PATH`, добавьте в `~/.zshrc`:
```bash
export PATH="$HOME/.local/bin:$PATH"
```

```bash
# Статус всех аккаунтов и квот
codex-mgr acc list --json

# Переключить активный аккаунт Codex + горячий hot-swap прокси-роутера
codex-mgr acc switch acc02 --json
codex-mgr acc switch acc03 --force --restart-codex --json

# Проверка квот (wham/usage) и capacity jail (3 SSE-пробы)
codex-mgr acc check acc01 --json
codex-mgr acc check acc01 --probe-jail --verify-reserve 1 --auto-swap-proxy --json

# Запуск десктопного приложения или локального веб-сервера
codex-mgr up
codex-mgr serve --port 8787 --router-port 18088

# Установка/проверка CLI и скилла для AI-агентов
codex-mgr skill install --json
codex-mgr skill status --json
```

---

## Настройка прокси-туннеля на новом Mac

Встроенный fail-closed роутер `CodexManager` слушает локальный порт (по умолчанию `18088`, либо порт из импортированного `app_settings.json`, например `18080`) и отдаёт готовый PAC-файл на `http://127.0.0.1:8787/proxy.pac` (маршрутизирует через прокси активного аккаунта только `chatgpt.com`, `*.chatgpt.com`, `auth.openai.com`, `api.openai.com`, весь остальной трафик идёт `DIRECT`).

1. **Системный PAC для `Codex.app` / `ChatGPT.app`:**
   ```bash
   networksetup -setautoproxyurl "Wi-Fi" "http://127.0.0.1:8787/proxy.pac"
   networksetup -setautoproxystate "Wi-Fi" on
   ```
2. **Алиасы для `codex` CLI в `~/.zshrc`** (укажите ваш порт роутера из Настроек):
   ```bash
   export PATH="$HOME/.local/bin:$PATH"
   export CODEX_MGR_PROXY="http://127.0.0.1:18088"
   alias codex='HTTP_PROXY="$CODEX_MGR_PROXY" HTTPS_PROXY="$CODEX_MGR_PROXY" NO_PROXY="" /Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex'
   alias cx='HTTP_PROXY="$CODEX_MGR_PROXY" HTTPS_PROXY="$CODEX_MGR_PROXY" NO_PROXY="" /Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex --dangerously-bypass-approvals-and-sandbox'
   ```
3. **Проверка выходного IP туннеля:**
   ```bash
   curl -s --noproxy '' --proxy "$CODEX_MGR_PROXY" https://ipinfo.io/json
   ```
   *(Эту настройку также умеет выполнять AI-агент автоматически по скиллу `codex-manager`.)*

---

## Разработка, тесты и защита от утечек

- **Пересборка фронтенда и `.app` / `.dmg`:**
  ```bash
  cd ui && npm ci && npm run build
  cd .. && ./macos/build_app.sh
  ```
- **Юнит- и API-тесты (полностью на моках, 0 сетевых запросов и 0 трат Hero-SMS):**
  ```bash
  uv run pytest -v
  ```
- **Аудит утечек перед коммитом / публикацией:**
  ```bash
  ./scripts/check_leaks.sh
  ```
- Все секреты (`.env`, `data/`, `vault.db`, `proxies.txt`, `*auth.json`, `*backup*.json`, `*export*.json`, `passkey.json`, `*.png`) хранятся строго локально (`chmod 600/700`) и заблокированы в [.gitignore](.gitignore). Скопируйте [.env.example](.env.example) в `.env` для настройки Hero-SMS (опционально).
- Полный протокол для AI-агентов описан в [skill/SKILL.md](skill/SKILL.md), архитектурные правила — в [AGENTS.md](AGENTS.md).
