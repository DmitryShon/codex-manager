# Smart Jail Management & Post-Jail Priority Implementation Plan

**Goal:** Убрать жёсткую привязку к пиковому окну `16:00 МСК`, внедрить сравнение с 2 здоровыми аккаунтами пула (baseline check), ввести флаг «После джейла» (`post_jail`) с 2-м приоритетом в L7 Gateway и автоснятием галочки автопереключения, сделать гибкую настраиваемую отлёгу и умный `recover` без лишнего браузера.

**Architecture:** Изменения разделены на 4 независимых слоя: (1) модель данных и конфиг (`db.py`, `settings_store.py`, `backup.py`), (2) чистая логика диагностики и отлёги (`checker.py`), (3) оркестрация и приоритезация (`gateway.py`, `web/api.py`, `cli.py`, `switcher.py`), (4) веб-интерфейс (`ui/src/*`). Все сетевые вызовы строго идут через `1:1:1` прокси, тесты работают исключительно на моках.

**Tech Stack:** Python 3.12/3.13 (`uv`, SQLite, FastAPI, Typer, pytest), React + TypeScript + Vite (`ui/`).

## Global Constraints
- Изоляция `1:1:1`: каждый запрос референсных аккаунтов идёт строго через их собственный статичный HTTP-прокси (`trust_env=False`).
- Не рефрешить `refresh_token` без явного `--refresh`.
- Никаких реальных запросов в `uv run pytest -v` (только моки).
- Сохранять совместимость существующих БД (автомиграция `ALTER TABLE`) и портативных бэкапов (`backup.py`).
- Язык UI и `.md` — русский; код и CLI-флаги — английский.

---

### Task 1: БД, SettingsStore и портативный Backup (`post_jail` + `jail_cooldown_steps_hours`)
**Files:**
- Modify: `src/codex_mgr/db.py`
- Modify: `src/codex_mgr/settings_store.py`
- Modify: `src/codex_mgr/backup.py`
- Test: `tests/test_db.py`, `tests/test_settings_store.py`, `tests/test_backup.py`

**Steps:**
- [ ] Добавить `post_jail INTEGER NOT NULL DEFAULT 0` в `db.py` (`ALLOWED_ACCOUNT_COLUMNS`, `CREATE TABLE accounts`, `ALTER TABLE` миграция, `create_account`, `set_auto_switch_pool(..., include_post_jail: bool = False)`).
- [ ] Добавить `DEFAULT_JAIL_COOLDOWN_STEPS_HOURS = (12, 24, 48, 96)` и поле `jail_cooldown_steps_hours: list[int]` в `AppSettings`, `ALLOWED_SETTING_KEYS`, `_validate_jail_cooldown_steps()` и `SettingsStore.load()/update()`.
- [ ] Добавить сохранение/восстановление `post_jail` в `backup.py` (`export_portable_backup`, `import_portable_backup`).
- [ ] Добавить и прогнать юнит-тесты для `db.py`, `settings_store.py`, `backup.py`.

---

### Task 2: Логика Baseline-сравнения и гибкой отлёги в `checker.py`
**Files:**
- Modify: `src/codex_mgr/checker.py`
- Test: `tests/test_checker.py`

**Steps:**
- [ ] Обновить константы в `checker.py`:
  - `ESCALATION_COOLDOWN_STEPS_HOURS: tuple[int, ...] = (12, 24, 48, 96)`
  - `GLOBAL_OVERLOAD_COOLDOWN_MINUTES = 30`
  - `MILD_THROTTLE_COOLDOWN_HOURS = 6`
  - `BASELINE_RELATIVE_SLOW_RATIO = 2.2`
- [ ] Добавить чистую функцию `evaluate_baseline_comparison(target_res, reference_results)` возвращающую структурированный вердикт:
  - `verdict`: `"global_overload"` | `"confirmed_jail"` | `"mild_throttle"` | `"healthy"` | `"inconclusive"`
  - `ref_count`, `healthy_ref_count`, `median_ref_latency_ms`, `median_ref_queue_ms`, `ratio_latency`
- [ ] Обновить `compute_escalated_cooldown_hours(db, account_id, base_hours=..., steps=...)`:
  - принимает `steps: Sequence[int] | None = None` (из `AppSettings`),
  - сбрасывает стрик на любой чистой проверке (`event_type == 'check'`, `status == 'healthy'`, `jail_probe_status == 'ok'`) независимо от `peak_window`,
  - игнорирует `openai_global_overload` и `throttled_mild` в подсчёте стрика джейлов.
- [ ] Написать и прогнать юнит-тесты в `tests/test_checker.py`.

---

### Task 3: L7 Gateway 2-й приоритет и автоснятие галочки при джейле
**Files:**
- Modify: `src/codex_mgr/gateway.py`
- Test: `tests/test_gateway.py`

**Steps:**
- [ ] Добавить `post_jail: bool = False` в `CandidateAccount` и заполнять из `acc.get("post_jail")`.
- [ ] В `_pick_best_candidate()` реализовать строгое разделение на 1-й эшелон (`not c.post_jail`) и 2-й эшелон (`c.post_jail`): 2-й эшелон рассматривается только если среди здоровых нет ни одного кандидата с `max(quota_5h, quota_weekly) < fail_thresh`.
- [ ] В `_record_account_failure(..., kind="jail")`:
  - брать шаги отлёги из `self.settings_store.load().jail_cooldown_steps_hours`;
  - обновлять аккаунт с `status="jailed_403", post_jail=1, auto_switch_enabled=0, cooldown_until=cd_until`.
- [ ] Написать и прогнать юнит-тесты в `tests/test_gateway.py`.

---

### Task 4: Web API, CLI и Switcher (Baseline Check, умный Recover, отмена блока 16:00)
**Files:**
- Modify: `src/codex_mgr/web/api.py`
- Modify: `src/codex_mgr/cli.py`
- Modify: `src/codex_mgr/switcher.py`
- Test: `tests/test_web_api.py`

**Steps:**
- [ ] В `web/api.py`:
  - отдавать `post_jail` в `_serialize_account()`, принимать `post_jail` в `AccountUpdateRequest` (`PATCH /api/accounts/{alias}`);
  - в `AutoSwitchPoolRequest` и `POST /api/accounts/auto-switch-pool` при `enabled=True` и `aliases=None` по умолчанию пропускать `post_jail == 1` (`include_post_jail: bool = False`);
  - в `_execute_account_check_job`:
    - добавить helper `_run_baseline_reference_checks(...)` (выбирает до 2 здоровых `codex_ready`, `post_jail=0`, не в cooldown, квота `<90%`, живой токен; прогоняет по 1 HTTP-запросу через их прокси; обновляет их квоты);
    - вызывать `evaluate_baseline_comparison()` когда первичный результат `jailed_403` / `throttled_suspect` / capacity error;
    - при `global_overload` → `status='cooldown'`, `cooldown_until=+30m`, без `post_jail`, без снятия `auto_switch_enabled`;
    - при `mild_throttle` → `status='cooldown'`, `cooldown_until=+6h`, без `post_jail`, без эскалации;
    - при подтверждённом `jailed_403` (после опциональной проверки резервной прокси) → `status='jailed_403'`, `post_jail=1`, `auto_switch_enabled=0`, `cooldown_until` по настраиваемым шагам;
    - **убрать** принудительный перевод чистой пробы в `probation` при `not peak_now` → сразу `codex_ready`, сохраняя `post_jail` и `auto_switch_enabled`;
    - сохранять в event details `baseline_checks` и `baseline_summary` (для UI-тултипа);
  - удалить фоновую джобу `verify-probation` по расписанию пикового окна из `_background_auto_check_loop`;
  - в `_execute_browser_action_job` для `action == "recover"`: если `acc["status"] != "session_expired"` и локальный `access_token` валиден (`>300s` до истечения), сразу запускать `_execute_account_check_job(..., probe_jail=True)`; открывать AliasMode + OAuth только если токена нет/истёк или API вернул `session_expired` (401).
  - в `warmup` при `jailed_403` также выставлять `post_jail=1`, `auto_switch_enabled=0` и использовать настраиваемые шаги отлёги.
- [ ] В `cli.py`:
  - аналогично убрать принудительный `off_peak_probation`, поддержать `post_jail` в `acc list`, `acc edit --post-jail / --clear-post-jail`, и настраиваемые шаги отлёги + `post_jail=1, auto_switch_enabled=0` при `jailed_403`.
- [ ] В `switcher.py`:
  - оставить безопасную поддержку legacy `probation` (если осталась в старых БД), не блокируя `codex_ready` + `post_jail`.
- [ ] Обновить и добавить тесты в `tests/test_web_api.py`.

---

### Task 5: Web UI (`AccountsView`, `AccountMetaModal`, `SettingsView`) и сборка
**Files:**
- Modify: `ui/src/types.ts`
- Modify: `ui/src/api.ts`
- Modify: `ui/src/components/AccountsView.tsx`
- Modify: `ui/src/components/modals/AccountMetaModal.tsx`
- Modify: `ui/src/components/SettingsView.tsx`

**Steps:**
- [ ] Обновить типы (`AccountItem.post_jail`, `AppSettings.jail_cooldown_steps_hours`, `last_baseline_summary` в overview).
- [ ] В `AccountsView.tsx`:
  - убрать баннер «Тихие часы / Ждёт пик до 16:00 МСК» и упоминания `48ч → 96ч → 168ч → 336ч`;
  - показывать бейдж **`После джейла`** рядом со статусом, когда `acc.post_jail === true`, с тултипом про 2-й приоритет в L7 Gateway и кликом на редактирование;
  - в тултипе последней пробы показывать результат базлайна (`Базлайн пула: ...`) и мягкую пометку времени (`тихие часы` / `пик`);
  - обновить тултип кнопки «Включить все в пул» (пояснить, что `После джейла` пропускаются).
- [ ] В `AccountMetaModal.tsx`: добавить переключатель `post_jail` («После джейла — 2-й приоритет в Gateway»).
- [ ] В `SettingsView.tsx`: добавить секцию настройки `jail_cooldown_steps_hours` (шаги отлёги в часах + быстрые пресеты + пояснение про 30м общий лаг и 6ч мягкий троттлинг).
- [ ] Собрать фронтенд: `cd ui && npm run build`.

---

### Task 6: Финальная верификация
**Steps:**
- [ ] Прогнать `uv run pytest -v` (все тесты зелёные).
- [ ] Прогнать `./scripts/check_leaks.sh`.
- [ ] Проверить `git status` и `git diff --stat`.
