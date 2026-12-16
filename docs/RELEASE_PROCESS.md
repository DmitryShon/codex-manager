# Релизный процесс, GitHub и перенос на другой Mac (`RELEASE_PROCESS.md`)

Инструкция для разработчика и AI-агентов: как устроен цикл сборки, тестирования, проверки утечек и выкатки обновлений `CodexManager` на GitHub Releases.

---

## 1. Как устроен репозиторий и окружение GitHub

- **Публичный репозиторий:** `https://github.com/DmitryShon/codex-manager` (`git@github.com:DmitryShon/codex-manager.git`, ветка `main`).
- **Аутентификация:**
  - `git push` работает по SSH (ключ прописан в `~/.ssh/config` под `Host github.com` с `IdentitiesOnly yes`).
  - Создание релизов и загрузка `CodexManager.dmg` выполняются через GitHub CLI (`gh`). Проверить статус: `gh auth status`.
- **Гигиена коммитов:**
  - Автор коммитов — публичный GitHub-логин + безопасный noreply-адрес (`<id>+<login>@users.noreply.github.com`), без локального hostname (`*.local`) и без личной почты.
  - В `.git/hooks/pre-commit` подключён `./scripts/check_leaks.sh --staged`: он физически блокирует коммит `.env`, `data/`, `vault.db`, `proxies.txt`, `*backup*.json`, `*export*.json`, `*.png`, `*.dmg`, реальных ключей/токенов и личных путей `/Users/<name>/`.

---

## 2. Как выпустить новую версию (`vX.Y.Z`) — пошаговый протокол

Выполнять **строго в этом порядке**:

1. **Поднять версию в двух файлах:**
   - `src/codex_mgr/__init__.py` → `__version__ = "X.Y.Z"`
   - `pyproject.toml` → `version = "X.Y.Z"`
   *(Скрипт `macos/build_app.sh` автоматически читает версию из `src/codex_mgr/__init__.py` и подставляет её в `Info.plist`.)*

2. **Обязательно синхронизировать `uv.lock`:**
   ```bash
   uv lock
   ```
   > **Критично:** standalone `CodexManager.app` на новом Mac запускает `uv sync --frozen --no-dev`. Если обновить версию в `pyproject.toml` и забыть `uv lock`, установка на новом Mac упадёт!

3. **Пересобрать фронтенд (если менялись файлы в `ui/`):**
   ```bash
   cd ui && npm run build && cd ..
   ```
   Собранная статика попадает в `src/codex_mgr/web/static/` и коммитится в git (чтобы на новом Mac не требовался `node`/`npm`).

4. **Собрать автономный `CodexManager.app` и `dist/CodexManager.dmg`:**
   ```bash
   ./macos/build_app.sh
   ```
   Скрипт компилирует Swift-хост (`macos/CodexManager.swift`), упаковывает внутрь `Contents/Resources/app/` исходники `src/`, `pyproject.toml`, `uv.lock`, `skill/SKILL.md`, `.env.example`, считает хеш `BUNDLE_REV`, подписывает ad-hoc (`codesign --force --deep --sign -`) и пакует `dist/CodexManager.dmg`. Личные пути в `Info.plist` не пишутся.

5. **Прогнать все тесты (должно быть 100% зелёных):**
   ```bash
   uv run pytest -v
   ```
   *(Тесты работают полностью на моках; `tests/conftest.py` автоматически изолирует `HOME_POINTER_FILE`, чтобы тесты никогда не трогали боевую `data/vault.db`.)*

6. **Обновить локальный скилл и проверить утечки:**
   ```bash
   uv run codex-mgr skill install --json
   git add -A
   ./scripts/check_leaks.sh --staged
   ```

7. **Закоммитить и запушить в `main`:**
   ```bash
   git commit -m "feat: краткое описание (vX.Y.Z)"
   git push origin main
   ```

8. **Опубликовать GitHub Release с прикреплённым `dist/CodexManager.dmg`:**
   ```bash
   gh release create vX.Y.Z dist/CodexManager.dmg \
     --title "CodexManager vX.Y.Z (macOS)" \
     --notes "## Что нового в vX.Y.Z\n- ..."
   ```
   *(Если нужно перезалить `.dmg` в уже существующий тег без нового номера версии: `gh release upload vX.Y.Z dist/CodexManager.dmg --clobber`.)*

---

## 3. Как устроено обновление и работа на втором (рабочем) Mac

### Автономный режим `.dmg`
- На домашнем Mac (если `.app` запущен из `<repo>/dist/` или `~/.config/codex-mgr/home` указывает на клон репо с `.venv`) приложение работает с папкой репозитория.
- На рабочем Mac (после перетаскивания из `.dmg` в `/Applications/CodexManager.app`) приложение автоматически использует `~/Library/Application Support/CodexManager/`:
  - `data/` (`vault.db`, `accounts/`, `app_settings.json`, `proxies.txt`) и `.env` — пользовательские данные (**никогда не затираются при обновлении**).
  - `runtime/app/` — распакованные из `.app` исходники + `.venv` (при первом старте `CodexManager.swift` сам находит/ставит `uv` и выполняет `uv sync --frozen --no-dev`; при обновлении `.app` сверяет `BUNDLE_REV` и инкрементально обновляет `runtime/app`).

### Обновление в 1 клик (начиная с `v2.2.0+`)
- **UI:** Настройки → **«Обновления (GitHub)»** → «Проверить» → «Установить vX.Y.Z» (или CLI `codex-mgr update app --json`).
  - Бэкенд (`src/codex_mgr/updater.py`) качает `CodexManager.dmg` строго с `github.com` / `githubusercontent.com`, монтирует `hdiutil`, атомарно меняет `/Applications/CodexManager.app` через `ditto`, снимает `com.apple.quarantine`, обновляет `SKILL.md` для установленных агентов и перезапускает `CodexManager.app`.
- **Обновить только скилл (без выхода нового `.dmg`):** кнопка «Обновить скилл» в Настройках или `codex-mgr update skill --json` (качает свежий `skill/SKILL.md` из `main`).

### Перенос аккаунтов, проксей, токенов и `.env`
- **Экспорт / импорт:** один JSON-файл (`codex-mgr-backup.json`, `chmod 600`) через Настройки → «Перенос и бэкап», модалку «Добавить аккаунт → Импорт JSON» или `codex-mgr backup export|import`.
- По умолчанию при импорте включён `reset_aliasmode_profiles=True`: `aliasmode_profile_id` сбрасывается в `NULL`, потому что локальных профилей AliasMode на новом Mac нет.
- **AliasMode на рабочем Mac не обязателен:** свитчер, прокси-роутер, запуск Codex и HTTP-чекер квот/джейла работают без него; при попытке браузерного действия без AliasMode возвращается аккуратная заглушка (`AliasModeUnavailableError` / HTTP 503).

### Запуск Codex под активным аккаунтом и его прокси
- **Кнопка «▶ Открыть Codex»** (на карточке активного аккаунта, в сайдбаре и в меню `⋯`) или CLI `codex-mgr acc launch [alias] --json`.
- `src/codex_mgr/switcher.py:launch_codex_app()` гарантирует активацию аккаунта и его upstream в роутере, мягко закрывает старый `Codex.app` / `codex app-server`, выставляет `launchctl setenv` и открывает `Codex.app` (или `ChatGPT.app`) с `--proxy-server=http://127.0.0.1:<router_port>`, `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`, `--disable-quic`, `LANG=en_US.UTF-8` и `TZ=<proxy.timezone>`.
- Для системного трафика OpenAI также доступен PAC-файл `http://127.0.0.1:8787/proxy.pac` (настройка описана в `skill/SKILL.md`).

---

## 4. Частые грабли (не повторять)

1. **Забытый `uv lock` после бампа версии** → ломает `uv sync --frozen` при первом запуске `.dmg` на другом Mac.
2. **Тесты без изоляции `HOME_POINTER_FILE`** → `pytest` в `tmp_path` проваливается в реальную `data/vault.db`. Держать `tests/conftest.py` с `autouse` подменой `HOME_POINTER_FILE`.
3. **Нативные диалоги в macOS `WKWebView`** → `<input type="file">` и `<a download>` работают только благодаря `runOpenPanelWith` (`NSOpenPanel`) и `WKDownloadDelegate` (`NSSavePanel`) в `macos/CodexManager.swift` — не удалять их при правках Swift-хоста.
4. **Секреты и личные пути** → никогда не писать `/Users/<username>/...` в tracked-файлы и `Info.plist`; всегда прогонять `./scripts/check_leaks.sh` перед пушем.
