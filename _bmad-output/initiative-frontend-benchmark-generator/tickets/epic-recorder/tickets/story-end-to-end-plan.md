---
title: 'Пуля записи: клик перед навигацией end-to-end'
type: feature
ticket: '1'
created: '2026-11-20'
status: built
baseline_revision: 'NO_VCS'
route: full
route_source: auto
risk: high
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context:
  - _bmad-output/initiative-frontend-benchmark-generator/architecture-frontend-benchmark-generator/architecture-frontend-benchmark-generator.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Движок прогона готов, но сценарий можно только написать руками: режим перехвата `record` объявлен (`InjectionMode.RECORD`), а источник скрипта бросает NotImplementedError; пользователь не может получить валидный JSON v1 живыми действиями — это самый технически рискованный пробел инициативы (R-4 PRD).

**Approach:** Минимальный сквозной цикл записи в одной живой сессии: record-источник инъекции (буфер страницы → пакетная доставка биндингом → принудительный флуш перед выгрузкой, обёртки history + SPA по AD-4/AD-5), подкоманда `fbg record <путь>` со строчными командами консоли start/stop/save/quit после гейта входа, чистый сборщик в core.recorder (событие → шаг click с минимальной семантической целью и классификацией transition), сериализация через `serialize_scenario`; сохранённый файл реплеится движком без правок.

## Boundaries & Constraints

**Always:** инъекция ставится только владельцем `platform.injection` через addScriptToEvaluateOnNewDocument + Runtime.addBinding, скрипт — до первого документа; доставка событий записи — ровно один биндинг, приёмник регистрирует session; шаги собирает только `core.recorder` (чистые функции, без доступа к Playwright); клик непосредственно перед полной навигацией обязан попасть в файл (флуш, R-9); id шагов — свежие UUIDv4, уникальные; классификация transition — по наблюдаемому исходу (SPA-биндинг → spa, флуш нового документа → full, иначе none); start_path — pathname без хоста на момент start; файл валиден строгим `parse_scenario`.

**Never:** не перехватывать type/keypress/select_option/hover/scroll/drag/navigate-переходы между страницами как navigate-шаги (истории 2–3); не маскировать и не собирать поля ввода (2.2); без второй вкладки, нативных диалогов, загрузок (2.3/2.7); без стратегии упорядоченных целей (2.5 — здесь одна цель на шаг); без правок README (2.6); не менять форматы схемы v1 и публичные формы models/replayer; не ставить SIGINT-обработчики в cli.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Счастливый путь | start → клик по ссылке (полная навигация) → stop → save | Файл создан: ≥1 шаг click, клик перед навигацией сохранён; parse_scenario проходит | Нет ошибки |
| save без шагов | start → save (стоп без действий) | Файл НЕ создаётся | Сообщение «нет записанных шагов», цикл продолжается |
| Неизвестная команда | строка не из start/stop/save/quit | Подсказка со списком команд | Цикл продолжается |
| EOF stdin | поток закрыт в цикле | Завершение без сохранения, код 1 | Как quit с предупреждением |
| Ctrl+C в цикле | KeyboardInterrupt после старта цикла | Завершение без сохранения, код 1 | Подсказка про save; окно закрывается в finally |
| Портал недоступен | probe не прошёл до открытия окна | Окно не открывается | ConfigError, код 2 (как в run) |
| Повторный start/stop без stop | start дважды | Второй start игнорируется (уже активна) | Подсказка, без дублей шагов |

</frozen-after-approval>

## Code Map

- `src/fbg/platform/injection.py` — владелец режима (AD-4): `InjectionMode.RECORD` объявлен, `source_for(RECORD)` бросает NotImplementedError; сюда record-скрипт (JS-строка: capture-listener кликов, буфер, батчи, флуш на pagehide/visibilitychange, обёртки history + popstate) и имя биндинга по образцу `SPA_BINDING_NAME`.
- `src/fbg/platform/session.py` — `BrowserSession.open(viewport, injection_mode)` монтирует инъекцию и регистрирует `on_transition=self._receive_transition`; по образцу `consume_transitions()` добавить регистрацию приёмника record-биндинга при RECORD и метод слива накопленных событий; гейт `_require_run_state` для операций после login.
- `src/fbg/core/recorder/` — НОВЫЙ чистый модуль: сборщик сырых событий (dict из JSON биндинга) → шаги; минимум на пулю: клик → `Step(id=UUIDv4, type=CLICK, targets=(Target(kind,value),), transition=…)`, выбор одной цели: data-testid→test-id, aria-label→label, иначе видимый текст→text; `build_scenario(start_path, viewport, steps)`; пустой список шагов — явная ошибка сборщика.
- `src/fbg/models/scenario.py` — НЕ МЕНЯТЬ: `parse_scenario`, `serialize_scenario`, `MASKED_VALUE`, `Scenario/Step/Target/Coords/Viewport`, `SCHEMA_VERSION`; использовать как есть.
- `src/fbg/cli/main.py` — `_build_parser` (подкоманда `run`) и `_run`: добавить парсер `record` (общий `--config`, позиционный путь сохранения) и отдельный поток: load_config → probe → `BrowserSession.open(injection_mode=RECORD)` → `_await_login_confirmation` → подсказка команд → построчный цикл stdin (start/stop/save/quit); save: `build_scenario` → `serialize_scenario` → запись файла; KeyboardInterrupt/EOF — код 1 без сохранения; `finally: session.close()`.
- `tests/test_injection_observe.py` — фикстуры FakePortalPage/chrome_site и `test_record_mode_not_implemented_yet` (ЗАМЕНИТЬ на реальные проверки record-источника).
- `tests/conftest.py` — `FakePortalPage` (init_scripts, bindings/binding_callbacks, evaluate, mouse), паттерн skip: `pytest.skip(f"системный Chrome недоступен: …")`.
- `tests/test_scenario.py` — образцы юнит-тестов parse/serialize (`test_mixed_scenario_roundtrip_is_idempotent`).
- `src/fbg/cli/config.py`, `src/fbg/cli/journal.py` — не меняются (конфиг и verbose-журнал вне пули).

## Tasks & Acceptance

**Execution:**
- [ ] `src/fbg/platform/injection.py` -- record-скрипт и константа биндинга, убрать NotImplementedError -- механика AD-4/AD-5: capture-слушатель кликов, буфер страницы, батч-доставка, флуш перед выгрузкой, SPA-обёртки.
- [ ] `src/fbg/platform/session.py` -- приёмник record-событий + метод слива -- по образцу `_receive_transition`/`consume_transitions`; events копятся только при mounted RECORD.
- [ ] `src/fbg/core/recorder/__init__.py` -- чистый сборщик событий в Scenario -- события→шаги (id/цель/transition), `build_scenario`, ошибка на пустой набор.
- [ ] `src/fbg/cli/main.py` -- подкоманда `record` с командным циклом -- start/stop/save/quit, границы ошибок как в матрице, файл через `serialize_scenario`.
- [ ] `tests/` -- юниты сборщика и record-скрипта, session-drain, сквозной cli-record, замена `test_record_mode_not_implemented_yet` -- контракт Матрицы I/O и AC.

**Acceptance Criteria:**
- Given активная запись, when пользователь кликает ссылку и происходит полная навигация, then сохранённый файл содержит шаг click этого действия (флуш не потерял действие перед выгрузкой).
- Given сохранённый файл, when он прогоняется `fbg run` без правок, then строгий разбор проходит и реплей исполняет шаги (файл валиден по схеме v1).
- Given подтверждённый вход, when вводятся строки start/stop/save/quit, then команды управляют записью и файлом по Матрице I/O.
- Given любой собранный сценарий, when его пересериализуют через serialize→parse→serialize, then форма идемпотентна (канон схемы).
- Инъекция и сборка соответствуют spine: доставка одним биндингом, сбор только в core.recorder, id UUIDv4 уникальны.

## Implementation Notes

## Plan Change Log

## Review Triage Log

Линза: quick (2026-11-20), 3 находки; каждая верифицирована по коду за пределами изменённых строк.

1. **`src/fbg/platform/session.py`, `_receive_record_batch` — «защита от порченой пачки нежизнеспособна с реальным транспортом»** — вердикт: `low`, маршрут: patch (применён). Проверено: playwright `BindingCall.call` оборачивает колбэк биндинга в `try/except Exception → fire_and_forget(channel.reject(...))` (.venv/.../playwright/_impl/page.py:1858–1887) — `SessionError` из приёмника никогда не доходит до CLI, страница получает отклонённый промис; юнит-тест проходит, потому что фейк вызывает колбэк напрямую. Триггер (порченая пачка) через продемонстрированные пути недостижим: единственный продюсер — наш собственный скрипт. Комментарий обещал не-тишину, которую транспорт не даёт. Фикс: комментарий выправлен на контракт прямого вызова (поведение сохранено).
2. **`tests/test_record_chrome.py:3–9,126–128` и `tests/test_cli_record.py:26–28` — docstring/комментарии описывают R-9 механизмом, который реализация опровергла** — вердикт: `low`, маршрут: patch (применён). Тексты утверждали «флуш перед выгрузкой доставляет клик», тогда как injection.py:91–102 фиксирует проверенную на живом Chrome правду: вызовы биндинга из pagehide конвейером CDP не доставляются, надёжный канал — немедленная capture-доставка клика + маркер doc_start нового документа, флуш с epoch_end — best-effort механика буфера. Два взаимоисключающих описания несущей механики R-9; поверивший docstring'у сопровождающий мог бы удалить capture-доставку и вернуть молчаливую потерю кликов. Фикс: оба текста приведены к формулировкам injection.py.
3. **`src/fbg/platform/injection.py:128` → `_target_of` → `cli/main.py` save — крэш записи UnicodeEncodeError на усечённой суррогатной паре** — вердикт: `medium`, маршрут: patch (применён). Цепь проверена: `slice(0, 200)` режет по UTF-16-единицам и может оставить одинокую половину пары (эмодзи на границе 199/200 длинного текста без testid/aria-label); эмпирическая проба подтвердила `json.loads('\ud83d')` → `write_text(encoding='utf-8')` бросает `UnicodeEncodeError: surrogates not allowed`; `main()` ловит только ContractValidationError/ConfigError/SessionError/OSError → трейсбек вместо сообщения цикла, сессия записи теряется. Фикс: нормализация значения цели на границе факт→модель в `_target_of` (encode/decode utf-8 replace — покрывает все виды целей, включая атрибутные) + регрессионный тест `test_target_text_with_lone_surrogate_survives_utf8_serialization`. После патчей тройка зелёная: 326 passed / mypy --strict 0 в 37 файлах / ruff чисто.

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все тесты зелёные (прежние 280 + новые), Chrome-интеграции PASSED или skip без Chrome
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Manual checks (if no CLI):**
- Локальный сайт из двух страниц со ссылкой (как в демо историй 8–10): `xvfb-run fbg record /tmp-подобный-путь/recorded.json` (в/home, не /tmp — исполнение), Enter для входа, start → клик по ссылке → stop → save → quit; затем `fbg run recorded.json` на том же сайте: прогон completed, шаг click воспроизведён; файл не содержит ничего кроме канона схемы (id, type, targets, transition, start_path, viewport, schema_version).
