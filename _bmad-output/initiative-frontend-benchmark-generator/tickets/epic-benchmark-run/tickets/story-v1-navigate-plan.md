---
title: 'Трассировочная пуля fbg: каркас, схема v1, navigate, отчёт'
type: feature
ticket: '1'
created: '2026-11-19'
status: done
baseline_revision: 'NO_VCS'
route: full
route_source: auto
risk: medium
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context:
  - _bmad-output/initiative-frontend-benchmark-generator/architecture-frontend-benchmark-generator/architecture-frontend-benchmark-generator.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Инструмента нет вообще — репозиторий пуст. Нужен первый вертикальный срез: пакет fbg, который открывает портал из конфига, ждёт ручного входа, исполняет простейший JSON-сценарий (navigate-шаги) и фиксирует время с минимальным отчётом.

**Approach:** Контракт-центричный конвейер по spine: строгая схема v1 в листовом `models`, сессия Chromium с гейтом входа в `platform`, replayer navigate-шагов в `core.replayer`, таймер в `core.benchmark`, минимальный эмиттер отчёта в `core.reporting`, CLI в `cli`. Браузер — системный Google Chrome (без скачивания).

## Boundaries & Constraints

**Always:** Импорты только вниз cli→core→platform, models без зависимостей (AD-2); весь код с полной типизацией, mypy --strict и ruff чисты (NFR-2); единственный parse/validate/serialize в models, строгий парсер, ошибка с номером шага, сценарий иммутабелен после загрузки — frozen (AD-11); гейт login_confirmed внутри platform.session, операции до него отклоняются (AD-3); инъекция только в режиме off на этом срезе (AD-4); Playwright/CDP только внутри platform (AD-2); Python ≥ 3.11, playwright 1.65.2 (Stack spine).

**Never:** Никаких других типов шагов, кроме navigate, в исполнимой части (click/type/... придут в историях 2–3; типы в схеме уже есть); никакого автологина, headless, хранения состояния; никакой записи (это epic-recorder); no README/требования к дисплею (история 9); никаких сторонних TOML-парсеров и фреймворков сверх Playwright/pytest.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Валидный сценарий | demo.json: schema_version=1, start_path, viewport, 2×navigate | Объект Scenario с 2 шагами, frozen | Нет ошибки |
| Битый JSON | синтаксически неверный файл | отказ до браузера | ScenarioValidationError с позицией |
| Неизвестное поле/тип шага | лишний ключ корня или type:"foo" | отказ при валидации | ошибка с «шаг N» |
| Операция до гейта | run при состоянии opened | отказ сессии | SessionError (инфраструктурный, не RunAborted) |
| Успешный прогон | подтверждённый вход, --repeat 1 | 2 navigate, время в stdout, отчёт-файл report_version=1 | Нет ошибки |

</frozen-after-approval>

## Code Map

- `_bmad-output/.../architecture-...md` -- spine: AD-2/3/4/11 законы среза; слой за слоем дерево src/fbg
- репозиторий -- greenfield: только `_bmad*`, `.gigaide`, `.idea`; пишем src/ с нуля
- `../seaf-archtool-core` -- SUT (dev-портал :9090, `npm run serve`); только потребляем, не меняем
- `/usr/bin/google-chrome` -- системный Chrome: playwright `launch(channel="chrome")`, скачивание браузеров НЕ нужно (CDN контура недоступен — обход найден)
- окружение машины -- системный python3 3.13.5; pip под PEP 668 → рабочее окружение: `python3 -m venv .venv` в корне проекта (зонд: venv исполняем из /tmp; если из каталога проекта exec заблокирован — фолбэк venv в /tmp/fbg-venv, вызов всегда через абсолютный путь интерпретатора, не через '#!' из «плохих» путей); pypi.org доступен
- memlog эпика и story-файл -- источник AC; `uv` для этого скрипта НЕ использовать (зеркало PyPI требует credentials)

## Tasks & Acceptance

**Execution:**
- [x] `pyproject.toml` -- пакет fbg, requires-python >=3.11, playwright==1.65.2, dev: pytest/mypy/ruff с нижними границами, script `fbg` -- ядро установки одной командой (полная версия — история 9)
- [x] `src/fbg/models/scenario.py` + `errors.py` -- frozen dataclasses схемы v1 (корень: schema_version=1, start_path, viewport; шаги navigate-only исполнимые, все 8 типов объявлены; id=UUIDv4-строка; navigate несёт адрес в `value` — путь от origin портала или абсолютный URL; элементы targets[] — объекты {kind, value}), строгий parse/validate/serialize, ScenarioValidationError с шагом -- единственный контракт (AD-11, R5)
- [x] `_bmad-output/.../tickets/epic-benchmark-run/schema-v1.md` -- фиксация внутренних форм (id, элемент targets[], sentinel маскированного значения) до критериев реплея -- требование AD-11
- [x] `src/fbg/models/report.py` -- ReportV1: report_version=1, outcome, wall_time_ms (минимум пули; расширится в истории 7) -- контракт отчёта с первого дня
- [x] `src/fbg/platform/session.py` -- BrowserSession: launch(channel="chrome", headless=False), goto(portal_url), стейт-машина opened→login_confirmed, методы confirm_login(); операции прогона до гейта поднимают SessionError -- AD-3 (R3)
- [x] `src/fbg/platform/injection.py` -- монтирование инъекции в режиме off: интерфейс set_mode, скрипт в off не буферизует и не вызывает биндинг -- заготовка AD-4 без механики записи
- [x] `src/fbg/core/replayer/replayer.py` -- исполнение navigate-шагов: page.goto(url, wait_until=<стратегия load>), возврат на start_path перед итерацией -- R7, готов к расширению таксономии
- [x] `src/fbg/core/benchmark/runner.py` -- раннер одной итерации: wall-clock замер, доменное исключение RunAborted, hook-точки для трёх интервалов -- AD-7/8 минимум
- [x] `src/fbg/core/reporting/render.py` -- сериализация отчёта в JSON-файл + человекочитаемый рендер stdout, разделены -- AD-9 (R9)
- [x] `src/fbg/cli/main.py` + `config.py` -- `fbg --version`; `fbg run <file> --repeat N`: tomllib читает portal_url (однократно, типизированный Config), подтверждение входа через input(), вызов benchmark, печать времени -- AD-10
- [x] `tests/test_scenario.py`, `tests/test_session_gate.py`, `tests/test_replay_navigate.py` -- parse/validate/serialize/immability/edge-cases матрицы; гейт сессии на fake-странице; navigate-реплей против локального HTML в tmp
- [x] `examples/demo.json` -- сценарий navigate+navigate с start_path=/main -- вход для ручной демонстрации

**Acceptance Criteria:**
- Given `pip install -e .`, when `fbg --version`, then печатает версию пакета.
- Given валидный `examples/demo.json`, when parse, then Scenario с 2 navigate-шагами; Given битый JSON / неизвестное поле / неизвестный тип, then ScenarioValidationError с номером шага.
- Given загруженный Scenario, when присвоение полю шага, then исключение (frozen) — мутация невозможна.
- Given работающий портал (SUT dev :9090) и ручной вход с подтверждением, when `fbg run examples/demo.json --repeat 1`, then окно открывается, оба navigate исполняются, настенное время напечатано, отчёт-файл создан с report_version=1 и outcome=completed.
- Given вход не подтверждён, when запуск прогона, then SessionError, браузерных действий нет.
- Given `ruff check .` и `mypy --strict src tests`, then оба зелёные; `pytest` зелёный.

## Implementation Notes

## Plan Change Log

## Review Triage Log

Проверка 1 (2026-11-19, линза quick): находок 2 — high 0 / medium 0 / low 2 / false 0 / maybe-false 0.

- finding 1 — `src/fbg/models/scenario.py` (`_parse_step`/`_parse_transition`): явный JSON `null` в поле `transition` принимался как значение по умолчанию вместо отказа; для `id`/`value`/`targets` тот же парсер явный `null` отвергает — несогласованность строгого разбора (AD-11). Verdict: low. Route: patch. Evidence: проверено по коду — `step_raw.get("transition")` не различал отсутствие ключа и `null`; ветка `raw is None` возвращала `FULL`. Действие: отсутствие ключа и `null` различены на месте вызова; `_parse_transition` отвергает `None`; добавлен тест `test_explicit_null_transition_rejected`.
- finding 2 — `src/fbg/platform/session.py` (`BrowserSession.open`): повторный вызов после неудачного `goto` портала монтировал инжектируемый скрипт заново — накопление копий, эрозия однократного монтирования AD-4 (опасно для режимов записи историй 2–3). Verdict: low (в текущем срезе инертно: off-скрипт no-op, ретраящих вызывателей нет). Route: patch. Evidence: блок монтирования был безусловным; состояние после неудачи остаётся `NEW`; `ActionInjection.mount` без защиты от повторного вызова. Действие: монтирование один раз на сессию (guard `self._injection is None`); добавлен тест `test_retry_after_failed_open_mounts_script_once`.

## Design Notes

Простота важнее полноты механизмов (решение пользователя): runner делает ровно одну итерацию цикла, но структура функций оставляет место для warmup/repeat без переписывания; отчёт — два поля сверх версии, расширение — история 7. Стейт-машина — enum + guard в методах, без библиотеки автоматов. Sentinel маскированных значений («__FBG_MASKED__») и формы targets[] фиксируются в schema-v1.md ДО написания replayer-критериев (истории 2–3 потребляют). Внутренние формы (id=UUIDv4, элементы targets[]={kind, value}, адрес navigate в `value`) — предложение эпика, принятое по его Notes при нарезке; имена ключей конфига финализирует история 4.

Реализация (2026-11-19, пуля собрана):

- `RunAborted` объявлен в `core/benchmark/errors.py` (модуль без импортов): replayer поднимает, runner обрабатывает единственным обработчиком (AD-8); вынос исключает цикл импортов replayer↔runner. Срыв загрузки страницы сессия оборачивает в `NavigationFailed` (подкласс SessionError, playwright-типы не выходят из platform), replayer переводит его в RunAborted; SessionError гейта проходит насквозь — инфраструктурный отказ не маскируется под срыв шага (I/O-матрица).
- «Сценарий без шагов» отвергается строгим парсером models — FR-21 выполняется строже предстартовой проверки, отдельная проверка не вводилась.
- `open()` применяет viewport сценария при создании контекста (R-8) и монтирует инъекцию off до первого перехода; `wait_until` передаётся значениями enum `models.enums.WaitStrategy`, совпадающими со строками Playwright.
- mypy --strict: единственный `cast(PortalPage, page)` в `platform.session._launch_page` — Literal-тип `wait_until` у Playwright не даёт вывести структурную совместимость; контракт грани соблюдается вручную.
- Конфиг пули — только обязательный `portal_url`; `--repeat`/`--report` — ключи запуска CLI, дефолт wait-стратегии `load` — одна точка в `cli/config.py`.

## Verification

**Commands:**
- `.venv/bin/python -m pytest` -- ожидание: все тесты зелёные
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений
- Ручная демонстрация (hitl): пользователь поднимает SUT (`npm run serve` в ../seaf-archtool-core), агент запускает `.venv/bin/fbg run examples/demo.json --repeat 1`, пользователь логинится и подтверждает; ожидание: шаги исполнились, время напечатано, отчёт-файл создан
