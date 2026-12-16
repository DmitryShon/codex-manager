# AGENTS.md — `codex-manager`

Язык общения и `.md` — **русский**; код и CLI-флаги — английский.

## Карта проекта
- Локальный менеджер аккаунтов Codex/ChatGPT на macOS (`Python 3.12/3.13` через `uv`, SQLite `data/vault.db`, CLI `codex-mgr --json`).
- Спека Подпроекта 1: [docs/superpowers/specs/2026-12-15-codex-account-manager-design.md](docs/superpowers/specs/2026-12-15-codex-account-manager-design.md)
- План реализации: [docs/superpowers/plans/2026-12-15-codex-account-manager-plan.md](docs/superpowers/plans/2026-12-15-codex-account-manager-plan.md)
- Протокол использования CLI/MCP агентами: [skill/SKILL.md](skill/SKILL.md).
- Портативный экспорт/импорт и сборка DMG: [docs/superpowers/specs/2026-12-16-portable-export-dmg-and-public-release-design.md](docs/superpowers/specs/2026-12-16-portable-export-dmg-and-public-release-design.md).

## Неприкосновенные инварианты (антифрод)
1. **Изоляция `1:1:1`:** 1 аккаунт ↔ 1 статичный HTTP-прокси ↔ 1 Chromium-профиль AliasMode ↔ 1 постоянный `data/accounts/<alias>/codex_home/` (сохраняет `installation_id`).
2. **Прокси fail-closed:** любой сетевой вызов аккаунта (OAuth, `wham/usage`, `codex/responses`, `codex-cli`) идёт **строго через его HTTP-прокси** с `trust_env=False` / очищенными `NO_PROXY`. Датацентр = `warn` (не блок); отбраковываются только `dead` и `burned` (`403` / `cf-mitigated`).
3. **Защита `refresh_token`:** `checker.py` не рефрешит токен без явного `--refresh`; при любом обновлении токенов сразу сохранять новую пару в `vault.db`, `codex_auth.json` и `codex_home/auth.json`.
4. **Circuit Breaker:** при `Selected model is at capacity` / `server_is_overloaded` / HTTP `403` — немедленный стоп без ретраев, статус `cooldown`/`jailed_403`. Аккаунты в `cooldown` не дёргать без `--force`.
5. **CAPTCHA:** никогда не решать и не обходить CAPTCHA/Turnstile — оставлять браузер открытым, уведомлять пользователя (`status="needs_human"`).

## Грабли локального окружения macOS
- **Python:** в проекте использовать только `uv` + `Python 3.12/3.13` в локальном `.venv`.
- **AliasMode:** Local API `http://127.0.0.1:50400`; на macOS **обязательно** передавать `engine="chromium"` (иначе создастся Firefox). В Playwright (`connect_over_cdp`) никогда не передавать `proxy={...}`.
- **Hero-SMS:** `https://hero-sms.com/stubs/handler_api.php`, сервис OpenAI строго **`dr`** (не `oa`), фоллбэк стран `[4, 16, 10, 52]`, при ошибке/таймауте обязательная отмена `setStatus=8`.
- **`codex-cli`:** официальный бинарник `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`.

## Секреты, тесты и экономия токенов
- Пароли, `totp_secret`, API-ключи, токены, файлы бэкапов (`*backup*.json`, `*export*.json`) и `data/` **никогда** не логировать, не печатать в stdout и не коммитить (хранить в `.env` / `data/` с `chmod 600`; перед коммитом прогонять `./scripts/check_leaks.sh`).
- Не трогать файлы вне директории текущего проекта (включая `~/.codex/` — кроме явного `acc switch` / `skill install`) без явного запроса пользователя.
- Штатные действия выполнять через `codex-mgr ... --json` (не пошаговыми `browser_snapshot` через MCP); к MCP подключаться только при `status="needs_agent"`.
- Юнит-тесты (`uv run pytest -v`) обязаны работать на моках — 0 реальных трат Hero-SMS и 0 запросов к живым аккаунтам.
