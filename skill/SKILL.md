---
name: codex-manager
description: Управление пулом аккаунтов OpenAI / ChatGPT / Codex на macOS через локальный CLI `codex-mgr --json` (изоляция 1:1:1, сканер прокси под OpenAI, AliasMode Chromium, Hero-SMS, OAuth2 PKCE, быстрый HTTP-чекер квот, свитчер и перенос бэкапа в JSON). Использовать при любых запросах про аккаунты Codex/ChatGPT, переключение аккаунтов, прокси, 2FA, привязку телефона, релогин, проверку квот и экспорт/импорт настроек.
---

# `codex-manager` — Универсальный протокол работы AI-агента (Antigravity, Codex CLI, Claude Code, Cursor)

## Как запускать `codex-mgr` из любого проекта

Скилл работает **из любой рабочей директории** — жёстко привязываться к папке проекта не нужно.

1. **Основной способ (после установки из `CodexManager.app` → Настройки → «Установить CLI и скилл» или `./install.sh`):**
   ```bash
   codex-mgr <команда> --json
   ```
2. **Если `codex-mgr` не найден в `PATH`**, используй первый доступный фоллбэк:
   - `~/.local/bin/codex-mgr <команда> --json`
   - `~/Library/Application\ Support/CodexManager/runtime/app/.venv/bin/codex-mgr <команда> --json` (standalone `.dmg`)
   - Если сохранён `~/.config/codex-mgr/home`: `"$(cat ~/.config/codex-mgr/home)/.venv/bin/codex-mgr" <команда> --json`
   - Внутри клонированного репозитория `codex-manager`: `uv run codex-mgr <команда> --json`
3. **Поиск рабочей папки данных (`data/vault.db` и `.env`):** `codex-mgr` сам находит корень по приоритету `CODEX_MGR_HOME` → текущая папка (если это репо/данные `codex-mgr`) → `~/.config/codex-mgr/home`.

---

## Главные правила экономии токенов и антифрода

1. **Всегда CLI `--json` вместо пошагового браузера:**
   - Штатные операции (переключение акка, проверка квот/джейла, скан прокси, логин, 2FA, телефон, OAuth, экспорт/импорт) выполняются **одной командой** `codex-mgr ... --json`.
   - **Запрещено** вручную кликать ChatGPT/OpenAI через браузерные инструменты/MCP, если есть команда `codex-mgr`.
2. **Строгая изоляция `1:1:1`:**
   - 1 аккаунт ↔ 1 статичная HTTP-прокси ↔ 1 Chromium-профиль AliasMode (опционально, нужен только для браузера) ↔ 1 постоянная директория `data/accounts/<alias>/codex_home/`.
   - Никогда не обходить прокси и не делиться одной прокси между двумя аккаунтами.
3. **AliasMode не обязателен на рабочем Mac:**
   - `acc switch`, встроенный прокси-роутер, `acc check --probe-jail`, `acc 2fa-code`, `backup export/import` работают **полностью без AliasMode**.
   - Если браузерная команда вернула `status="aliasmode_unavailable"` — это не баг: сообщи пользователю, что AliasMode не установлен/не запущен на этой машине и нужен только для браузерных действий.
4. **Защита `refresh_token` и Circuit Breaker:**
   - `acc check` по умолчанию **не** вызывает refresh; передавать `--refresh` только при явной необходимости.
   - Если команда вернула `status="blocked_by_cooldown"` или `status="jailed_403"` — **не ретраить** и не передавать `--force` без прямого указания пользователя.
5. **CAPTCHA:**
   - При `status="needs_human"` и `next_action="human_captcha"` — **никогда не пытаться решать или обходить капчу**. Браузер оставлен открытым: сообщи пользователю `profile_id` и попроси пройти капчу вручную.
6. **ЗАПРЕТ очистки cookies / ручного разлогина в профиле:**
   - **НИКОГДА** не вызывать `clear_cookies()`, не чистить сессию браузера и не разлогинивать аккаунт ради «свежего входа» или попытки обойти step-up — особенно на покупных аккаунтах без доступа к почте (OpenAI может потребовать код с недоступной почты при повторном входе и убить веб-сессию).
7. **Гигиена секретов:**
   - Никогда не печатай пароли, `totp_secret`, `HERO_SMS_API_KEY`, пароли прокси, `access_token`/`refresh_token` и содержимое JSON-бэкапов в чат и не коммить `.env`, `data/` или `*backup*.json`.

---

## Маппинг фраз пользователя → команды `codex-mgr`

| Что сказал пользователь | Команда |
|---|---|
| «Покажи статус всех акков» | `codex-mgr acc list --json` |
| «Переключи активный аккаунт Codex» | `codex-mgr acc switch acc02 [--force] [--restart-codex] --json` (sync-back `refresh_token`, hot-swap прокси, `installation_id` по умолчанию ВКЛ) |
| «Открой Codex под нужным аккаунтом и его прокси» | `codex-mgr acc launch [acc02] [--force] --json` (переключает акк + роутер и запускает `Codex.app`/`ChatGPT.app` с `--proxy-server` и `TZ` прокси) |
| «Проверь квоты / подписку» | `codex-mgr acc check acc01 --json` (только `wham/usage`, не тратит генерацию) |
| «Проверь capacity jail / живой ли акк» | `codex-mgr acc check acc01 --probe-jail --json` (Deep Probe `gpt-6.3-astra` + сравнение с 2 здоровыми акками пула + резервная прокси; при общем лаге OpenAI пауза 30м, при мягком троттлинге 6ч, при подтверждённом джейле метка `post_jail` и снятие из авто-пула) |
| «Просканируй прокси / проверь пул прокси» | `codex-mgr proxy scan data/proxies.txt --concurrency 10 --json` |
| «Отсей медленные прокси и оставь топ-25» | `codex-mgr proxy scan data/proxies.txt --max-latency-ms 2500 --top 25 --prune-bad --json` |
| «Покажи свободные прокси» | `codex-mgr proxy list --free-only --json` |
| «Заведи акк `acc01` с авто-прокси» | `codex-mgr acc add acc01 --email ... --password ... [--totp ...] --auto-proxy --json` |
| «Перевесь прокси на акке» | `codex-mgr acc set-proxy acc01 <proxy_or_id> --json` |
| «Залогинь акк» | `codex-mgr acc login acc01 --json` (после успеха закрывает браузер; `--keep-open` чтобы оставить; `--headless` для теневого режима) |
| «Закрой окно браузера акка» | `codex-mgr acc close acc01 --json` |
| «Привяжи временный виртуальный Passkey» | `codex-mgr acc bind-passkey acc01 --json` |
| «Снеси все Passkeys на акке» | `codex-mgr acc clear-passkeys acc01 --json` |
| «Смени 2FA и покажи QR» | `codex-mgr acc bind-passkey acc01 --json` → `codex-mgr acc rotate-2fa acc01 --json` → `codex-mgr acc clear-passkeys acc01 --json` → `codex-mgr acc 2fa-qr acc01 --save-png` |
| «Полный автомат онбординга акка одной командой» | `codex-mgr acc onboard acc10 --email ... --password ... [--totp ...] [--rotate-2fa] --json` |
| «Дай текущий 2FA код» | `codex-mgr acc 2fa-code acc01 --json` |
| «Проверь, прошла ли отлёжка 24ч под смену почты» | `codex-mgr acc check-email-ready acc01 --json` (или `--all`) |
| «Смени почту» | Шаг 1: `codex-mgr acc change-email acc09 --new-email new@mail.com --json` (сам проходит `/sso` step-up паролем + TOTP и ждёт 6-значный код с новой почты). Шаг 2: `codex-mgr acc change-email acc09 --new-email new@mail.com --code 123456 --json` (подтверждает код, обновляет БД + `2fa_qr.png`, перелогинивается под новой почтой после авто-логаута OpenAI, перевыпускает `codex_auth.json` и закрывает браузер). Затем `acc check acc09 --probe-jail --json`. |
| «Смени пароль» | `codex-mgr acc change-password acc01 --new-password ... [--code ...] [--logout-all] --json` |
| «Привяжи номер телефона» | `codex-mgr acc bind-phone acc01 --json` (Hero-SMS, сервис `dr`, страны `4,16,10,52`, авто-возврат `setStatus=8`) |
| «Получи `codex_auth.json` / релогинь Codex» | `codex-mgr acc codex-auth acc01 --json` (с `--manual` — без AliasMode: выдаёт `OAUTH_AUTHORIZE_URL` для обычного браузера) |
| «Добавь личный акк без антидетекта» | `codex-mgr acc add main --email <e> --no-create-profile --auto-proxy --json` → `codex-mgr acc codex-auth main --manual --json` → `codex-mgr acc check main --probe-jail --json` |
| «Удали мёртвый акк и занеси в ЧС» | `codex-mgr acc delete acc06 --blacklist --reason account_deactivated --json` |
| «Покажи чёрный список email» | `codex-mgr acc blacklist --json` |
| «Сбрось все сессии и отправь в отлёгу» | `codex-mgr acc logout-all acc03 --cooldown-hours 48 --force --json` |
| «Поставь на паузу / сними cooldown» | `codex-mgr acc cooldown acc01 --hours 48 --json` / `--clear` |
| «Сделай экспорт / бэкап всех акков и настроек» | `codex-mgr backup export -o ~/Desktop/codex-mgr-backup.json --json` (`--no-env` чтобы не включать `.env`) |
| «Импортируй бэкап с другого Mac» | `codex-mgr backup import ~/Desktop/codex-mgr-backup.json --mode merge --json` (`--mode replace` для полной замены; профили AliasMode сбрасываются по умолчанию) |
| «Поставь / обнови скилл и глобальный CLI» | `codex-mgr skill install --json` (`codex-mgr skill status --json` для проверки) |
| «Проверь или установи обновление с GitHub» | `codex-mgr update check --json` / `codex-mgr update skill --json` / `codex-mgr update app --json` |
| «Запусти UI и встроенный прокси-роутер» | `codex-mgr serve [--port 8787] [--router-port 18088]` или `codex-mgr up` |
| «Настрой туннель / системный прокси на этом Mac» | См. раздел ниже «Настройка прокси-туннеля на новом Mac» (PAC `http://127.0.0.1:8787/proxy.pac` + алиасы `codex`/`cx` в `~/.zshrc`) |

---

## Настройка прокси-туннеля на новом Mac (PAC + CLI + проверка)

Если пользователь просит настроить туннель / прокси-маршрутизацию Codex на новом Mac (после установки `CodexManager.app` и импорта JSON):

1. **Убедиться, что `CodexManager.app` (или `codex-mgr serve`) запущен и узнать актуальный порт роутера** (по умолчанию `18088` или перенесённый из бэкапа, например `18080`):
   ```bash
   curl -s http://127.0.0.1:8787/api/settings
   ```
   Поле `settings.router_port` (или `router.port`) — это порт встроенного fail-closed HTTP/CONNECT роутера.
2. **Активировать нужный аккаунт** (чтобы роутер вышел из fail-closed):
   ```bash
   codex-mgr acc list --json
   codex-mgr acc switch <alias> --json
   ```
3. **Настроить системный PAC в macOS** (для `Codex.app` / `ChatGPT.app` — заворачивает в роутер только `chatgpt.com`, `*.chatgpt.com`, `auth.openai.com`, `api.openai.com`, остальной трафик идёт `DIRECT`):
   - Определить активный интерфейс (`networksetup -listallnetworkservices`, обычно `Wi-Fi` или `Ethernet` / `USB 10/100/1000 LAN`).
   - Включить Auto Proxy URL на активном интерфейсе:
     ```bash
     networksetup -setautoproxyurl "Wi-Fi" "http://127.0.0.1:8787/proxy.pac"
     networksetup -setautoproxystate "Wi-Fi" on
     ```
   - *(Опционально для `Codex.app` Desktop, если нужно форсировать прокси напрямую: `open -a Codex --args --proxy-server="http://127.0.0.1:<PORT>"`.)*
4. **Добавить в `~/.zshrc` путь к CLI и прокси-алиасы для `codex` CLI** (с разрешения пользователя; сначала проверить, нет ли уже старых конфликтующих `CODEX_PROXY_BRIDGE` / `alias codex=`):
   ```bash
   export PATH="$HOME/.local/bin:$PATH"
   export CODEX_MGR_PROXY="http://127.0.0.1:<PORT>"
   alias codex='HTTP_PROXY="$CODEX_MGR_PROXY" HTTPS_PROXY="$CODEX_MGR_PROXY" NO_PROXY="" /Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex'
   alias cx='HTTP_PROXY="$CODEX_MGR_PROXY" HTTPS_PROXY="$CODEX_MGR_PROXY" NO_PROXY="" /Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex --dangerously-bypass-approvals-and-sandbox'
   ```
5. **Проверить, что туннель работает и выходной IP совпадает с прокси активного аккаунта:**
   ```bash
   curl -s --noproxy '' --proxy "http://127.0.0.1:<PORT>" https://ipinfo.io/json
   ```
   - Если активный аккаунт выбран — должен вернуться `ip` и `country` его прокси.
   - Если активный аккаунт не выбран — роутер обязан вернуть `503` (fail-closed: трафик никогда не утекает с реального IP).

---

## Типовой порядок онбординга: «добавь акк» vs «новый акк»

Различай с полуслова две формулировки пользователя:

### A. «Добавь акк / добавь акки / закинь акки» (ПО ДЕФОЛТУ — без смены кредов!)
Когда пользователь просит просто добавить существующий аккаунт(ы) в пул, **НЕ менять пароль, почту, 2FA**:
1. `codex-mgr proxy scan data/proxies.txt --json` (только если свободных проверенных прокси ещё нет).
2. `codex-mgr acc onboard <alias> --email <e> --password <p> [--totp <t>] --json`
   - В одном окне: `add --auto-proxy → login → codex-auth (+ Hero-SMS при запросе телефона) → close browser → check --probe-jail`.

### B. «Новый акк» (с безопасной сменой 2FA!)
**Только если пользователь явно сказал «новый акк»** (или прямо попросил сменить 2FA):
1. `codex-mgr acc onboard <alias> --email <e> --password <p> [--totp <t>] --rotate-2fa --json`
   - Цикл: `add → login → bind-passkey → rotate-2fa → clear-passkeys → codex-auth + Hero-SMS → close → check --probe-jail`.
2. После отлёжки 24ч+ (по команде пользователя): смена почты по протоколу ниже → при необходимости `change-password`.

### C. «Смени почту на акке» (универсальный 2-шаговый протокол)
Требуется прошедшая 24ч отлёжка с `first_login_at` и рабочая 2FA/пароль в `vault.db` (доступ к **старой** почте НЕ нужен):
1. **Шаг 1 (запрос кода на новую почту):**
   `codex-mgr acc change-email <alias> --new-email <new_email> --json`
   - В `Settings → Account` находит кнопку смены почты по `aria-label` (работает в любой локали: DE/NL/EN/FR/PL/RU — `aria-label` всегда содержит текущий email).
   - Вводит `<new_email>`, нажимает отправку.
   - OpenAI кидает на `auth.openai.com/sso` (step-up) → скрипт сам жмёт «Продолжить с Email» → «Продолжить с паролем» → вводит пароль + TOTP из `vault.db` (или Passkey).
   - Возвращается на модалку 6-значного кода для `<new_email>` и возвращает `status="needs_human", next_action="email_code"` (окно остаётся открытым).
2. **Попросить у пользователя 6-значный код с новой почты.**
3. **Шаг 2 (подтверждение и авто-переподключение):**
   `codex-mgr acc change-email <alias> --new-email <new_email> --code <CODE> --json`
   - Находит открытую вкладку с модалкой `verification_code`, вводит код и ждёт до 12с: после подтверждения OpenAI **автоматически разлогинивает все устройства** (редирект на `/auth/login` через 5–7с — это штатный признак успеха!).
   - Обновляет `email` в `vault.db` (старый в `credential_history`) + перегенерирует `2fa_qr.png`.
   - Автоматически перелогинивается уже под `<new_email>` (с обходом `<dialog id="mobile-auth-dialog">` через прямой переход на `/auth/login`), перевыпускает `codex_auth.json` и **закрывает браузер**.
4. **Финал:** `codex-mgr acc check <alias> --probe-jail --json`.

**Типовые грабли смены почты (уже зашиты в код):**
- Не искать кнопку по английскому тексту `"Change email"` — использовать `button[aria-label*="<current_email>"]` / `main button[aria-label*="@"]`.
- После сабмита нового email почти всегда вылетает `auth.openai.com/sso` — на экране `email-verification` **никогда не вводить TOTP в поле email-кода**, сразу переключаться на пароль (`/log-in/password`) → TOTP.
- После ввода кода с новой почты OpenAI обрабатывает смену + глобальный logout ~5–8с; редирект на `/auth/login` означает успех, а старые `codex_auth.json` становятся невалидны — обязательно сразу перевыпускать через `login` + `codex-auth`.
- После глобального logout на `chatgpt.com/` всплывает `<dialog open id="mobile-auth-dialog">`, перекрывающий кнопку входа в шапке — при таймауте клика (5с) `login.py` переходит прямо на `https://chatgpt.com/auth/login`.

---

## Протокол перехвата руля (`needs_agent`, `needs_human`, `aliasmode_unavailable`)

Браузерные команды возвращают единый `FlowResult`:
```json
{
  "ok": false,
  "status": "needs_agent | needs_human | aliasmode_unavailable | ok | error | blocked_by_cooldown",
  "account": "acc01",
  "profile_id": "prof_id",
  "cdp_url": "ws://127.0.0.1:9333/devtools/browser/...",
  "current_url": "https://...",
  "next_action": "agent_takeover | human_captcha | email_code | none",
  "message": "...",
  "data": {}
}
```

- **`status == "aliasmode_unavailable"`:** AliasMode не установлен или не запущен. Сообщи пользователю, что для `acc switch` / `acc check` / прокси-роутера он не нужен, а для браузерных действий нужно запустить AliasMode (или использовать `acc codex-auth --manual`).
- **`status == "needs_agent"`:** окно AliasMode открыто и ждёт.
  - Если в текущей среде доступен MCP AliasMode — подключись к `profile_id`, сделай один снимок экрана/DOM, довыполни шаг (или обнови селектор в `src/codex_mgr/flows/*.py` и прогони `uv run pytest -v`).
  - Если MCP AliasMode недоступен (например, в чистом Codex CLI) — сообщи пользователю `profile_id`, `current_url` и `message`, чтобы завершить шаг в открытом окне браузера, затем повтори команду.
  - Если `totp_secret` или токены обновились вручную — обязательно синхронизируй их в `vault.db` и `data/accounts/<alias>/`.
- **`status == "needs_human"`:**
  - `next_action == "human_captcha"` → не трогай браузер, попроси пользователя пройти CAPTCHA вручную, затем повтори команду.
  - `next_action == "email_code"` → попроси у пользователя код с почты и вызови команду повторно с `--code <CODE>`.

---

## Диагностика квот и Capacity Jail (`acc check`)

1. **Два разных режима — не путать:**
   - `codex-mgr acc check <alias> --json` — только `GET /backend-api/wham/usage` (план, 5h/weekly квоты, срок JWT). Генерацию не тратит и **не** проверяет capacity jail.
   - `codex-mgr acc check <alias> --probe-jail --json` — проверяет capacity jail в режиме **Deep Probe** (`--via deep`, модель `gpt-6.3-astra`):
     - Фаза 1: 3 реалистичных heavy SSE-запроса (~4KB кода + `tools` + `reasoning=medium`) с замером чистого времени серверной очереди `queue_wait_ms` (порог `>=4000ms` x2 или `>=5000ms` total) — **fail-fast Circuit Breaker** без ретраев.
     - Фаза 2: 2 прогона реального `codex-cli exec` (`responses_websocket` + постоянный `CODEX_HOME`).
     - При ошибке или троттлинге в Web UI дополнительно запускается **базлайн-сравнение с 2 здоровыми аккаунтами пула** (1 лёгкий HTTP-запрос через их 1:1:1 прокси):
       - `diagnosis="openai_global_overload"` → штормит сам OpenAI, короткая пауза **30 мин** без джейла и без метки `post_jail`.
       - `diagnosis="throttled_mild"` → `200 OK` с умеренным замедлением, мягкая пауза **6ч** без эскалации и без `post_jail`.
   - Если `wham/usage` показал `limit_reached=True` (0% квоты), запрос к модели пропускается (`skipped_quota_exhausted`).
2. **Разделение «сдох прокси» vs «джейл аккаунта» (`--verify-reserve`):**
   - При сбое/таймауте прогоняй `codex-mgr acc check <alias> --probe-jail --verify-reserve 1 --json` (можно с `--auto-swap-proxy`):
     - `diagnosis="proxy_issue"` → аккаунт **живой** (cooldown не ставится), перевесь прокси через `acc set-proxy`;
     - `diagnosis="account_capacity_jail"` → подтверждён джейл аккаунта: ставится настраиваемая отлёга (по умолчанию **`12ч → 24ч → 48ч → 96ч`**), метка **`post_jail = true`** («После джейла», 2-й приоритет в L7 Gateway) и автоматически снимается `auto_switch_enabled = false`.
3. **Режимы `--via`:**
   - По умолчанию `--via deep` (HTTP heavy + `codex-cli` WebSocket). Для быстрой массовой проверки можно `--via http` (heavy SSE); `--via cli` — только CLI.
4. **OAuth-токены и рефреш:**
   - `access_token` живёт ~10 дней и продлевается фоновым POST-запросом через `refresh_token` (`acc check <alias> --refresh`) — **браузер не нужен**. `refresh_token` одноразовый: никогда не рефрешить во временной папке без сохранения новой пары обратно.
5. **Протокол отлёжки и восстановления после `account_capacity_jail`:**
   1. Отлёжка по настраиваемым шагам (`12ч → 24ч → 48ч → 96ч` по умолчанию; задаётся в Настройках `jail_cooldown_steps_hours`) — не дёргать до окончания таймера.
   2. После отлёжки: `recover` (если `access_token` ещё жив — сразу проверяет API без открытия AliasMode; браузер и OAuth запускаются только если токен истёк или отклонён сервером).
   3. При чистой пробе аккаунт сразу становится `codex_ready`, сохраняя метку **`post_jail`** и выключенную галочку автопереключения (снять/вернуть вручную: `codex-mgr acc edit <alias> --clear-post-jail` / `--post-jail`).
