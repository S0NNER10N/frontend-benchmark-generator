---
title: 'Полный TOML-конфиг и поток конфигурации'
type: feature
ticket: '4'
created: '2026-11-20'
status: done
baseline_revision: 'NO_VCS'
route: full
route_source: auto
risk: low
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context:
  - _bmad-output/initiative-frontend-benchmark-generator/architecture-frontend-benchmark-generator/architecture-frontend-benchmark-generator.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Конфиг знает единственный обязательный `portal_url`; остальные ручки эпика (wait-стратегия, repeat, warmup, путь отчёта, бюджет задержки) живут флагами CLI и разрозненными константами — значения нельзя задать TOML-конфигом, дефолты не собраны в одной точке, неизвестный ключ конфига проходит молча. R1 закрыт наполовину.

**Approach:** Расширить типизированный `Config` всеми ключами эпика: валидация типов и диапазонов, отказ неизвестному ключу, все дефолты — константы в `cli/config.py` (одна точка чтения, AD-10); строка стратегии резолвится в enum `models` единожды при загрузке; флаги `--repeat`/`--report` перекрывают конфиг; службы получают значения типизированными параметрами, не dict.

## Boundaries & Constraints

**Always:** конфигурация — TOML через stdlib `tomllib`, без сторонних парсеров (AD-10); распознаётся однократно в cli и передаётся вниз типизированными параметрами; каждая семантическая ручка имеет ровно одну точку чтения и один дефолт — оба в `cli/config.py` (AD-10); enum стратегий живёт в `models` (готовый `WaitStrategy`); неизвестный ключ или невалидное значение — `ConfigError` до старта браузера; mypy --strict и ruff чисты; имена ключей фиксируются критериями этой истории.

**Never:** исполнение warmup-итераций и введение задержки между шагами (механики историй 5 и 7 — сейчас только ключи и их поток); verbose-режим (история 8); новые команды и флаги CLI сверх переопределяемых `--repeat`/`--report`; правка контрактов схемы v1 и отчёта; эксперимент над дефолтом wait-стратегии (OQ-1 отложен, дефолт `load` стоит константой).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Полный конфиг | TOML со всеми шестью ключами (валидными) | Config: enum резолвнут, целые нормализованы, путь отчёта Path | Нет ошибки |
| Минимальный конфиг | только `portal_url` | все дефолты применены: load, repeat=1, warmup=0, fbg-report.json, бюджет задержки 30 | Нет ошибки |
| Неизвестный ключ | TOML с лишним ключом верхнего уровня | отказ до браузера | ConfigError с именем ключа |
| Невалидное значение | repeat=0 / warmup=-1 / бюджет=-5 / wait_strategy="lazy" / нестроковый portal_url | отказ до браузера | ConfigError с ключом и причиной |
| Флаг перекрывает конфиг | `--repeat 5` при repeat=3 в TOML; и флаг не задан | раннер получает 5; без флага — 3 из TOML | Нет ошибки |

</frozen-after-approval>

## Code Map

- `src/fbg/cli/config.py` -- сейчас: только `portal_url` (Config из одного поля), `DEFAULT_WAIT_STRATEGY`. Расширить: поля `wait_strategy: WaitStrategy`, `repeat: int`, `warmup: int`, `report_path: Path`, `step_delay_budget_ms: int`; константы дефолтов (`DEFAULT_REPEAT=1`, `DEFAULT_WARMUP=0`, `DEFAULT_REPORT_PATH="fbg-report.json"`, `DEFAULT_STEP_DELAY_BUDGET_MS=30` — допущение A11 «десятки мс», калибруется); строгая проверка типов (`type(...) is int` для целых), диапазонов (repeat>=1, warmup>=0, бюджет>=0) и перечня допустимых стратегий; отказ неизвестному ключу верхнего уровня с его именем; docstring обновляет формулу «история финализирует имена» на фиксацию
- `src/fbg/cli/main.py` -- сейчас: `--repeat` default=1, `--report` default="fbg-report.json", Replayer получает `DEFAULT_WAIT_STRATEGY`. Перевести флаги на `default=None` и слить с конфигом (флаг перекрывает); Replayer ← `config.wait_strategy`; Runner ← слитый repeat; `write_report` ← слитый путь; печать прогона показывает фактические значения
- `tests/test_cli_config.py` (новый) -- матрица I/O: полный конфиг, минимальный (дефолты), неизвестный ключ, каждая невалидная форма из матрицы, резолвинг всех трёх стратегий в члены enum, слитие флаг↔TOML (перекрытие и наследование) — чистые юниты, браузер не нужен
- `src/fbg/core/benchmark/runner.py`, `core/replayer/replayer.py`, `platform/session.py` -- БЕЗ ИЗМЕНЕНИЙ: повторяемость/стратегия уже потребляются типизированными параметрами; warmup и бюджет ждут потребителей (истории 5/7), но резолвятся и хранятся в Config уже сейчас

## Tasks & Acceptance

**Execution:**
- [x] `src/fbg/cli/config.py` -- пять новых полей Config, константы дефолтов, валидация типов/диапазонов/перечня стратегий, отказ неизвестному ключу, резолвинг enum -- AD-10, R1/R2/R6/R12
- [x] `src/fbg/cli/main.py` -- флаги → `default=None`, слитие флаг↔TOML, передача типизированных значений Replayer/Runner/write_report, обновление вывода прогона -- поток конфигурации (verify тикета)
- [x] `tests/test_cli_config.py` -- матрица I/O целиком исполняется юнит-тестами -- verify тикета

**Acceptance Criteria:**
- Given TOML с каждой из трёх допустимых стратегий, when `load_config`, then `Config.wait_strategy` — соответствующий член `WaitStrategy`; Given "lazy" или нестрока, then `ConfigError`.
- Given TOML только с `portal_url`, when `load_config`, then Config несёт дефолты: LOAD, repeat=1, warmup=0, fbg-report.json, бюджет 30 — ровно из констант config.py.
- Given TOML с лишним ключом, repeat=0, warmup=-1, бюджетом=-5, when `load_config`, then ConfigError с именем ключа, и браузер не открывался.
- Given флаг `--repeat 5` и TOML с repeat=3, when запуск `fbg run`, then Runner получает 5; без флага — 3; `--report` слит аналогично.
- Given любой из путей конфигурации, when значения доходят до служб, то это типизированные параметры (`WaitStrategy`, `int`, `Path`), не dict.
- Given `ruff check .` и `mypy --strict src tests`, then зелёные; `pytest` зелёный.

## Implementation Notes

Реализация (2026-11-20, один заход контекстно-свободного агента):

- Две ошибки первой редакции исправлены в ходе прогона: дефолт `wait_strategy` — член
  enum, поэтому отсутствие ключа стало проверяться до чтения значения (иначе
  isinstance(value, str) отвергал собственный дефолт); эталон `write_report` в тестах
  берётся из `fbg.core.reporting.render`, а не из пространства имён `cli.main` (там его
  подменяет шпион).
- CLI-флоу тестируется новым подменным каркасом: FakeSession без Playwright + шпионы
  на конструкторах Replayer/BenchmarkRunner и write_report; проверяются и слитые
  значения у границ служб, и фактические эффекты (число визитов = repeat × [start, /a],
  файл отчёта по слитому пути, сессия закрыта в finally, отказ конфига → код 2 без
  единой созданной сессии).
- `fbg.toml`: изменён только трассировочный комментарий («имена зафиксированы»);
  значение `portal_url` не тронуто — файл остаётся валидным (дымовая загрузка).
- Верификация оркестратора: pytest 174 passed, mypy --strict 0 ошибок в 28 файлах,
  ruff clean; матрица I/O 5/5 покрыта исполнившимися тестами; диф 4803 строки прочитан
  целиком (менялись только config.py, main.py, новый test_cli_config.py, fbg.toml).

Патчи по ревью 1 (2026-11-20, применены оркестратором — находки 1–3 из Review Triage Log):

- `load_config` ловит `UnicodeDecodeError` → `ConfigError` («файл … не в UTF-8»);
  `parse_scenario` — аналогично → `ScenarioValidationError`. Не-UTF-8 вход (например,
  конфиг с кириллицей, сохранённый в cp1251) больше не даёт сырой traceback — тот же
  чистый код возврата 2 до старта браузера.
- `_read_portal_url`: значение очищается от краевых пробелов, после схемы требуется
  непустой адрес хоста — «https://» отвергается валидацией, а не превращается в
  бессмысленный «https:» молчей нормализацией; « https://portal.example » принимается
  как чистый адрес.
- Тесты +5: нестроковая `wait_strategy` в матрице отказов (закрыт второй кейс AC),
  схема без хоста, strip портала, конфиг в cp1251, сценарий в cp1251.
- Реверификация: pytest 179 passed, mypy --strict 0 ошибок в 28 файлах, ruff clean.

## Plan Change Log

## Review Triage Log

Проверка 1 (2026-11-20, линза quick): находок 3 — high 0 / medium 1 / low 2 / false 0 / maybe-false 0.

- finding 1 — `cli/config.py::load_config` и `models/scenario.py::parse_scenario` ловят
  только FileNotFoundError/TOMLDecodeError и json.JSONDecodeError соответственно;
  `UnicodeDecodeError` от не-UTF-8 входа проходит насквозь мимо обработчиков `main()`
  — сырой traceback вместо «Конфигурация: …» с кодом 2, вопреки докстрингу ConfigError
  («не читается») и frozen-правилу отказа до браузера. Путь показан: конфиг с
  кириллицей, сохранённый редактором в cp1251/koi8-r. Verdict: medium. Route: patch.
  Действие: `except UnicodeDecodeError` в обеих точках + тесты на cp1251 вход обоих
  парсеров.
- finding 2 — `_read_portal_url` смотрит только префикс: «https://portal.example »
  принимается как есть (падение позже, SessionError после старта браузера), а
  «https://» после rstrip("/") становится бессмысленным «https:» без ошибки. Verdict:
  low. Route: patch. Действие: strip() значения + требование непустого хоста после
  схемы + тесты.
- finding 3 — AC-фраза «Given "lazy" или нестрока, then ConfigError» для
  `wait_strategy` покрыта наполовину: ветка нестрокового значения в коде есть, теста
  нет (асимметрия с portal_url, чей нестроковый случай покрыт). Verdict: low. Route:
  patch. Действие: параметр `wait_strategy = 5` добавлен в матрицу отказов.

## Design Notes

Имена ключей (фиксация этой историей, эпиковский open question): `portal_url` (обязателен), `wait_strategy`, `repeat`, `warmup`, `report_path`, `step_delay_budget_ms` — все на верхнем уровне TOML, snake_case по конвенции spine. Семантика флага: значение из argv сильнее значения из TOML (переопределение на месте вызова), конфиг сильнее дефолта — единый мердж в `_run`. Дефолт бюджета задержки 30 мс — допущение A11 эпика («порядка десятков мс»); механики задержки ещё нет (история 7), значение доходит туда как готовый параметр. Существующий `fbg.toml` остаётся валидным: остальные ключи опциональны.

## Verification

**Commands:**
- `.venv/bin/python -m pytest` -- ожидание: все тесты зелёные
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Результат (2026-11-20):** pytest — **179 passed** (skip нет), mypy --strict —
**0 ошибок в 28 файлах**, ruff — **0 нарушений**. Финальная реверификация после патчей
ревью 1 (см. Implementation Notes).
