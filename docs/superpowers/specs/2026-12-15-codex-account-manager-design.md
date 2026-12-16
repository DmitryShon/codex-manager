# Спецификация: Локальный менеджер аккаунтов Codex — Подпроект 1 (`codex-mgr`)

**Дата:** 2026-12-15  
**Статус:** Утверждена к реализации (выполнение в отдельном чате по плану)  
**Папка проекта:** корень текущего репозитория (`./`)  
**Область:** Подпроект 1 (Python-ядро, CLI для агентов, утилита-сканер пула прокси под OpenAI, адаптер AliasMode Chromium, Hero-SMS, Playwright-воркфлоу, быстрый HTTP-чекер, `skill/SKILL.md`)  
**Вне области (Подпроект 2):** Локальный Web UI (FastAPI + дашборд), иконка в Menu Bar macOS, per-proxy auto-warmup, визуальный свитчер `CodexProxyBridge` + `~/.codex/auth.json`.

---

## 1. Цель и критерии успеха

Построить локальную, надёжную и дешёвую по токенам систему управления пулом ~10 аккаунтов OpenAI / ChatGPT / Codex на macOS, в которой:
1. Каждый аккаунт жёстко изолирован по схеме **`1 аккаунт ↔ 1 статичный HTTP-прокси ↔ 1 Chromium-профиль AliasMode ↔ 1 постоянная папка CODEX_HOME`** (со своим `installation_id` и `codex_auth.json`).
2. Все типовые операции (сканирование пула прокси под OpenAI, авто-подбор самой быстрой свободной прокси, вход, ротация 2FA + QR, привязка телефона через Hero-SMS, получение/релогин OAuth `codex_auth.json`, проверка подписки/квот/capacity jail, смена почты и пароля) выполняются детерминированными Python/Playwright-скриптами за ~200 токенов на вызов агента вместо 40k–150k токенов пошагового кликанья LLM.
3. При сбое вёрстки скрипт оставляет браузер открытым и передаёт управление агенту (`needs_agent`), а при капче или запросе почтового кода — человеку (`needs_human`).
4. Ядро и SQLite-база изначально готовы к тому, чтобы в Подпроекте 2 без переписывания навесить поверх них локальный Web UI и Menu Bar свитчер на macOS.

---

## 2. Архитектура и структура файлов

Стек: **Python 3.12/3.13** через `uv`, `sqlite3`, `typer` + `rich`, `playwright`, `curl_cffi`, `httpx`, `pyotp`, `qrcode`, `pytest`.

```text
codex-manager/
├── AGENTS.md
├── README.md
├── .gitignore
├── .env.example
├── pyproject.toml
├── docs/superpowers/
│   ├── specs/2026-12-15-codex-account-manager-design.md
│   └── plans/2026-12-15-codex-account-manager-plan.md
├── skill/
│   └── SKILL.md                  # протокол работы для любого агента
├── src/codex_mgr/
│   ├── config.py                 # пути (data/), чтение .env, дефолты
│   ├── db.py                     # SQLite хранилище (proxies, accounts, events)
│   ├── proxy.py                  # парсер HTTP-прокси, массовый сканер под OpenAI, авто-подбор
│   ├── totp.py                   # pyotp коды + парсинг otpauth:// + QR (терминал / PNG)
│   ├── herosms.py                # клиент hero-sms.com (сервис dr, фоллбэк, отмена/возврат)
│   ├── oauth.py                  # OAuth2 PKCE + callback :1455 + обмен токенов через прокси акка
│   ├── checker.py                # быстрый HTTP-чек подписки/квот/джейла через curl_cffi
│   ├── browser/
│   │   ├── base.py               # абстрактный интерфейс BrowserDriver + модели BrowserSession
│   │   └── aliasmode.py          # адаптер AliasMode Local API (127.0.0.1:50400) + CDP
│   ├── flows/
│   │   ├── common.py             # единый FlowResult, детектор капчи, macOS-уведомления
│   │   ├── login.py              # вход (email + pass + TOTP) + снятие подписки + таймер 24ч
│   │   ├── rotate_2fa.py         # выключить старую 2FA → включить новую → сохранить секрет
│   │   ├── phone.py              # привязка телефона через herosms.py + цепочка стран
│   │   ├── codex_oauth.py        # открытие OAuth PKCE в профиле → codex_auth.json (и релогин)
│   │   └── credentials.py        # проверка окна смены почты (24ч+), смена email и пароля
│   └── cli.py                    # точка входа `codex-mgr` (`--json` для агентов + rich-таблицы)
├── tests/                        # pytest юнит-тесты с моками (0 реальных трат / сетевых вызовов)
└── data/                         # локальные данные (в .gitignore, chmod 700/600)
    ├── vault.db
    ├── proxies.txt               # общий файл-пул прокси пользователя
    └── accounts/<alias>/
        ├── codex_auth.json       # точный формат ~/.codex/auth.json
        ├── web_session.json      # снапшот /api/auth/session и подписки
        ├── codex_home/           # постоянный CODEX_HOME (сохраняет installation_id)
        └── 2fa_qr.png            # опциональный QR-код 2FA
```

### Принцип разделения ответственности
- `db.py` отвечает только за схему и транзакции SQLite; не знает про браузер и HTTP.
- `browser/base.py` задаёт контракт (`create_profile`, `open_profile`, `close_profile`, `get_active_session`). `aliasmode.py` — «переводчик» между нашим Python-кодом и локальным HTTP API приложения AliasMode (`127.0.0.1:50400`) + Playwright CDP.
- `flows/*` принимают `Playwright Page` и контекст аккаунта, не знают про CLI/Typer и возвращают строго типизированный `FlowResult`.
- `checker.py` и `oauth.py` работают без запуска браузера, маршрутизируя каждый запрос строго через HTTP-прокси конкретного аккаунта (fail-closed).

---

## 3. Модель данных (`data/vault.db`)

### Таблица `proxies`
| Поле | Тип / ограничения | Назначение |
|---|---|---|
| `id` | `INTEGER PK` | ID прокси |
| `raw_url` | `TEXT UNIQUE NOT NULL` | Нормализованный `http://user:pass@host:port` (или `http://host:port`) |
| `host`, `port`, `username`, `password` | `TEXT / INTEGER` | Разбитые поля для AliasMode и HTTP-клиентов |
| `exit_ip` | `TEXT` | Фактический внешний IP при проверке |
| `country` | `TEXT` | ISO-код страны (напр. `NL`, `DE`) |
| `timezone` | `TEXT` | Целевая таймзона (напр. `Europe/Amsterdam`) |
| `is_hosting` | `INTEGER` | Флаг датацентра (`1` = hosting/warn, `0` = residential/ISP) |
| `openai_latency_ms` | `INTEGER` | Скорость ответа OpenAI (`sentinel/chat-requirements`) в мс |
| `verdict` | `TEXT` | `good` / `warn` / `burned` / `dead` / `unchecked` |
| `verdict_reason` | `TEXT` | Причина (`ok`, `datacenter_ip`, `cf_challenge`, `http_403`, `timeout`) |
| `last_checked_at` | `TEXT` | ISO-8601 UTC |

### Таблица `accounts`
| Поле | Тип / ограничения | Назначение |
|---|---|---|
| `id` | `INTEGER PK` | Внутренний ID |
| `alias` | `TEXT UNIQUE NOT NULL` | Короткое имя (`acc01`, `work-nl-1`) |
| `email` | `TEXT UNIQUE NOT NULL` | Текущий email аккаунта |
| `password` | `TEXT NOT NULL` | Текущий пароль |
| `totp_secret` | `TEXT` | Base32-секрет 2FA (обновляется при `rotate-2fa`) |
| `phone` | `TEXT` | Привязанный номер телефона (если есть) |
| `proxy_id` | `INTEGER UNIQUE FK` | **1:1** с `proxies.id` (nullable, если прокси явно отвязали через `unbind-proxy`) |
| `aliasmode_profile_id` | `TEXT UNIQUE` | ID Chromium-профиля в AliasMode |
| `status` | `TEXT NOT NULL` | См. state machine ниже |
| `plan_type` | `TEXT` | `plus` / `pro` / `team` / `free` / `unknown` |
| `subscription_expires_at` | `TEXT` | Дата окончания подписки |
| `quota_5h_used_pct` | `REAL` | Последний известный расход 5h квоты |
| `quota_weekly_used_pct` | `REAL` | Последний известный расход недельной квоты |
| `token_expires_at` | `TEXT` | JWT `exp` текущего `access_token` |
| `first_login_at` | `TEXT` | Момент первичного входа в браузере |
| `email_change_after` | `TEXT` | `first_login_at + 24h` |
| `email_change_ready` | `INTEGER DEFAULT 0` | Подтверждено ли, что OpenAI разрешил смену email |
| `cooldown_until` | `TEXT` | До какого времени аккаунт заблокирован от обращений |
| `notes` | `TEXT` | Заметки пользователя |
| `created_at`, `updated_at` | `TEXT` | ISO-8601 UTC |

### Таблица `events`
Аудит-лог (`id`, `account_id`, `event_type`, `status`, `details_json`, `created_at`) — без записи секретов/паролей/токенов.

### Жизненный цикл статусов аккаунта
- Штатный поток: `new` → `logged_in` → `email_change_ready` → `secured` → `codex_ready`
- Состояния внимания / защиты: `session_expired`, `cooldown` (до `cooldown_until`, блокирует активные команды без `--force`), `jailed_403`, `proxy_burned`.
- До выхода UI (Подпроект 2) текущие статусы, квоты, таймеры отлёжки и прокси отображаются через `codex-mgr acc list` (таблица в терминале или JSON для агента, который сам красиво показывает сводку в чате).

---

## 4. Детальная механика ключевых модулей

### 4.1. Пул прокси и быстрый OpenAI-сканер (`proxy.py`)
1. **Импорт пула:** поддерживает любые популярные форматы построчно (`ip:port:user:pass`, `user:pass@ip:port`, `http://user:pass@ip:port`, `ip:port`) из файла `data/proxies.txt` (или произвольного файла).
2. **Параллельный скан под OpenAI (`proxy scan`):** для каждой прокси (с очищенным `NO_PROXY`, таймаут 8 сек):
   - Запрос к `ipinfo.io/json` / `ip-api.com` → реальный `exit_ip`, `country`, `timezone`, флаг `hosting` (датацентр).
   - Запрос к `https://chatgpt.com/backend-api/sentinel/chat-requirements` через `curl_cffi` (impersonate Chrome) с замером времени ответа **`openai_latency_ms`**.
   - **Вердикт (мягкая политика):**
     - `dead` — не отвечает / ошибка авторизации прокси / таймаут.
     - `burned` — OpenAI/Cloudflare вернул `403` или `cf-mitigated: challenge`.
     - `warn` — OpenAI отвечает нормально (без 403/challenge), но IP помечен как `hosting`/датацентр (разрешён к использованию с предупреждением!).
     - `good` — OpenAI отвечает нормально и IP не датацентр (`residential`/`isp`).
3. **Авто-подбор свободной прокси (`pick_best_free_proxy`):**
   - Берёт только прокси, не привязанные ни к одному аккаунту.
   - Приоритет: **сначала `good` с минимальным `openai_latency_ms`**, если `good` закончились — **`warn` с минимальным `openai_latency_ms`**. Никогда не выбирает `burned` или `dead`.
4. **Ручное управление привязкой:** команды `acc set-proxy <alias> <proxy>` и `acc unbind-proxy <alias>` позволяют в любой момент безопасно сменить/перевесить прокси без конфликтов в SQLite.

### 4.2. Адаптер AliasMode (`browser/aliasmode.py`)
- Общается с локальным API `http://127.0.0.1:50400`.
- Создание профиля: **строго** `engine="chromium"` (`chromiumRuntime="aliasmode"`), группа `"codex"` и HTTP-прокси аккаунта.
- Открытие: вызывает start/open → получает `ws.puppeteer` через `GET /api/v1/browser/active?user_id=<id>` → подключает Playwright через `chromium.connect_over_cdp(ws_url)`.
- **Важно:** никогда не передаёт `proxy={...}` в Playwright — весь трафик идёт через прокси профиля AliasMode.

### 4.3. Hero-SMS (`herosms.py` + `flows/phone.py`)
- API: `https://hero-sms.com/stubs/handler_api.php`, ключ из `.env` (`HERO_SMS_API_KEY`).
- Код сервиса OpenAI: **`dr`**.
- Цепочка стран по умолчанию: **`[4, 16, 10, 52]`** (Филиппины → Великобритания → Вьетнам → Таиланд).
- При `NO_NUMBERS`, отклонении номера на OpenAI или таймауте SMS (150 сек) — обязательный `setStatus&status=8&id=<id>` (возврат баланса) и переход к следующей стране. Если цепочка исчерпана — окно остаётся открытым, возвращается `needs_human`.

### 4.4. OAuth2 PKCE и `codex_auth.json` (`oauth.py` + `flows/codex_oauth.py`)
- Генерирует `code_verifier`, `code_challenge` (`S256`), `state`, `client_id=app_EMoamEEZ73f0CkXaXp7hrann`, `redirect_uri=http://localhost:1455/auth/callback`.
- Поднимает локальный HTTP callback на `127.0.0.1:1455`, открывает ссылку в профиле AliasMode, обменивает `code` на токены запросом `POST https://auth.openai.com/oauth/token` **строго через HTTP-прокси этого же аккаунта**.
- Сохраняет `data/accounts/<alias>/codex_auth.json` и `data/accounts/<alias>/codex_home/auth.json` (`chmod 600`).
- Эта же команда служит быстрым релогином при вылете сессии.

### 4.5. Быстрый HTTP-чекер квот и джейла (`checker.py`)
- Работает без браузера через `curl_cffi` строго через прокси аккаунта (`NO_PROXY` очищен, fail-closed).
- Локально проверяет JWT `exp` (не сжигает `refresh_token`; рефреш только явным `--refresh` с немедленной записью новой пары токенов).
- `GET /backend-api/wham/usage` → 5h/weekly квоты и план подписки.
- С `--probe-jail`: `POST /backend-api/codex/responses` (`gpt-6.2-sol`, `"Reply with just: pong"`). При `server_is_overloaded` / `Selected model is at capacity` / `403` — немедленный стоп без ретраев и перевод в `jailed_403` / `cooldown`.

---

## 5. CLI-интерфейс (для агентов с `--json` и для ручной проверки)

```bash
# Пул и сканер прокси (отдельная утилита)
codex-mgr proxy import data/proxies.txt [--json]
codex-mgr proxy scan [data/proxies.txt] [--concurrency 10] [--json]
codex-mgr proxy check "http://user:pass@ip:port" [--json]
codex-mgr proxy list [--free-only] [--json]

# Реестр аккаунтов
codex-mgr acc add <alias> --email ... --password ... [--totp ...] [--proxy ... | --auto-proxy] [--json]
codex-mgr acc set-proxy <alias> <proxy_or_id> [--json]
codex-mgr acc unbind-proxy <alias> [--json]
codex-mgr acc list [--json]
codex-mgr acc show <alias> [--json]
codex-mgr acc open <alias> [--url ...]

# Онбординг и перепривязка
codex-mgr acc login <alias> [--json]
codex-mgr acc rotate-2fa <alias> [--json]
codex-mgr acc 2fa-code <alias> [--json]
codex-mgr acc 2fa-qr <alias> [--save-png]
codex-mgr acc check-email-ready <alias|--all> [--json]
codex-mgr acc change-email <alias> --new-email ... [--code ...] [--json]
codex-mgr acc change-password <alias> --new-password ... [--code ...] [--logout-all] [--json]

# Телефон, Codex OAuth и релогин
codex-mgr acc bind-phone <alias> [--countries 4,16,10,52] [--json]
codex-mgr acc codex-auth <alias> [--json]

# Мониторинг и экспорт
codex-mgr acc check <alias> [--probe-jail] [--refresh] [--json]
codex-mgr acc cooldown <alias> --hours 24 | --clear
codex-mgr acc export <alias> [--format codex-auth|json]
```

### Единый JSON-контракт `FlowResult`
```json
{
  "ok": false,
  "status": "needs_human | needs_agent | ok | error | blocked_by_cooldown",
  "account": "acc01",
  "profile_id": "b87mbhxj",
  "cdp_url": "ws://127.0.0.1:9333/devtools/browser/...",
  "current_url": "https://auth.openai.com/...",
  "next_action": "human_captcha | email_code | agent_takeover | none",
  "message": "Краткое описание, что произошло",
  "data": {}
}
```
При `needs_human` и `needs_agent` окно браузера остаётся открытым + отправляется macOS-уведомление.
