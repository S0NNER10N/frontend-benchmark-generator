---
title: 'Раннер итераций и анатомия замера'
type: feature
ticket: '5'
created: '2026-11-20'
status: done
baseline_revision: 'NO_VCS'
route: full
route_source: auto
risk: medium
review: quick
review_source: pinned
lenses_ran: [quick]
context:
  - _bmad-output/initiative-frontend-benchmark-generator/architecture-frontend-benchmark-generator/architecture-frontend-benchmark-generator.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Раннер исполняет только замеряемые итерации: warmup отсутствует (ручка конфига `warmup` без потребителя), время шага не раскладывается на интервалы AD-7 (`ready_wait`/`action_dispatch`/`harness_overhead`), бюджет задержки `step_delay_budget_ms` тоже без потребителя, межитерационные накладные не отделяются от метрики, прогресс прогона некому передавать (FR-19). Проверить «инструмент не искажает замер» (NFR-3) нечем.

**Approach:** Достроить `core`: BenchmarkRunner ведёт цикл warmup + repeat (warmup подряд до замеряемых, таймер главной метрики стартует после них); Replayer измеряет три интервала каждого шага, вставляет задержку между шагами и отдаёт анатомию итерации значением `run_iteration`; интерфейс наблюдателя прогресса объявляется в `core.benchmark`, реплейер тикает его по шагам. Данные публикуются свойствами раннера/реплеера; JSON-отчёт и stdout-рендер остаются истории 7.

## Boundaries & Constraints

**Always:** анатомия по AD-7 («Анатомия итерации»): всего исполнений = `warmup + repeat`, warmup идут подряд до замеряемых и вне метрики; итерация начинается возвратом на `start_path`, его загрузка (ready_wait выбранной стратегии) входит в per-iteration время; главная метрика — настенное время N замеряемых итераций (FR-17), таймер стартует после warmup (TF-13); per-step инвариант `ready_wait + action_dispatch + harness_overhead = длительность шага` — структурный (остаток окна уходит в harness_overhead); расхождение Σ per-iteration с настенным временем — межитерационные накладные; RunAborted остаётся единственным срывом шага, частичный отчёт failed/cancelled (AD-8); завершённые шаги сорванной итерации не теряются (их агрегаты потребует AD-9); задержка между шагами потребляет `step_delay_budget_ms`, передаётся типизированным параметром; интерфейс наблюдателя живёт в `core.benchmark`; mypy --strict и ruff чисты; поведение реплея (обращения к гейту, порядок, отказы) не меняется — тайминги суть обвязка.

**Never:** расширение `ReportV1`/`serialize_report`/`parse_report` и правки `render_stdout`/`write_report` (контракт отчёта и рендер — история 7); печатный наблюдатель прогресса и verbose-режим (история 8; сейчас интерфейс и тики, потребителей-рендеров нет); новые флаги CLI (verify тикета «--warmup 1» читается как значение ручки `warmup=1` — TOML/параметр раннера, состав флагов зафиксирован историей 4, имена запуска вне spine — AD-10); правки `platform/session.py` и деталей подбора локатора (более тонкое разложение dispatch↔локатор потребовало бы нового контракта гейта с таймингами — за рамками); SIGINT-обработчики в cli (единственный обработчик прерываний остаётся в benchmark, AD-8); изменение дефолтов Config.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Цикл warmup+repeat | repeat=3, warmup=1 | 4 полных исполнения сценария, метрик ровно 3 записи; warmup подряд до замеряемых | Нет ошибки |
| Срыв шага в warmup | RunAborted на прогревочной итерации | отчёт failed, wall_time_ms=0.0 (метрика не начиналась), метрик нет; частичные шаги прогрева доступны | Частичный отчёт |
| Срыв шага в замере | RunAborted на итерации 2 из 3 | failed, wall>0; iteration_ms — 1 запись; завершённые шаги сорванной итерации сохранены | Частичный отчёт |
| Ctrl+C | прерывание в warmup / в замере | cancelled, wall 0.0 / wall>0 | Частичный отчёт |
| Интервалы navigate | goto с искусственной задержкой | ready_wait поглощает загрузку (wait-стратегия), action_dispatch=0.0 | Нет ошибки |
| Интервалы действия | click/keypress с задержкой гейта | action_dispatch поглощает вызов (включая перебор кандидатов), ready_wait=0.0; наблюдаемый переход добавляет settle в ready_wait | Нет ошибки |
| Инвариант шага | любой шаг | ready_wait+action_dispatch+harness_overhead = длительность шага | Нет ошибки |
| Бюджет задержки | 50 мс, k шагов | сон ровно между шагами: k−1 раз по 0.05 c; ни до первого, ни после последнего, ни между итерациями; бюджет 0 — ни одного сна | Нет ошибки |
| Наблюдатель | FakeObserver на реплеере | событие на каждый завершённый шаг в порядке исполнения (включая warmup), интервалы = данным run_iteration; наблюдателя нет — тиков нет | Нет ошибки |
| CLI-поток | TOML warmup=2, бюджет=45 | Runner получает 2, Replayer — 45 типизированными параметрами; печать прогона упоминает прогрев | Нет ошибки |

</frozen-after-approval>

## Code Map

- `src/fbg/core/benchmark/anatomy.py` (новый) -- контракты замера: `StepTiming` (frozen: номер шага, тип `StepType`, три интервала в мс; property duration_ms = сумма интервалов), `IterationTiming` (return_start_ms + кортеж шагов; суммы свойствами), `ProgressObserver` (Protocol: on_step(StepTiming))
- `src/fbg/core/replayer/replayer.py` -- `run_iteration` возвращает `IterationTiming`: готовность возврата на start_path меряется вокруг goto (ready_wait); окно шага — perf_counter вокруг `_execute`: вызовы гейта (включая перебор кандидатов) → action_dispatch, settle → ready_wait, остаток окна → harness_overhead; накопление StepTiming с сбросом на старте итерации, property `completed_steps` (частичные шаги сорванной итерации); задержка между шагами: `sleep(step_delay_ms/1000)` перед каждым шагом кроме первого при бюджете > 0; конструктор + keyword-only `step_delay_ms: int`, опциональный `observer: ProgressObserver | None = None`; тик наблюдателя после каждого завершённого шага
- `src/fbg/core/benchmark/runner.py` -- конструктор + keyword-only `warmup: int` (ValueError при <0, стиль repeat); `run()`: warmup-цикл ДО старта таймера (исполняется полностью, результаты отбрасываются), try охватывает оба цикла (срыв/прерывание в warmup → wall 0.0); сбор IterationTiming и частичных шагов; свойства: `iterations`, `harness_overhead_ms` (Σ по завершённым замеряемым шагам), `inter_iteration_overhead_ms` (wall − Σ iteration_ms; 0.0 до прогона), `partial_steps`; docstring обновляет обещание пули
- `src/fbg/cli/main.py` -- `Replayer(..., step_delay_ms=config.step_delay_budget_ms)`, `BenchmarkRunner(..., warmup=config.warmup)`; печать прогона: «Прогон: N итерации(й), прогрев: M, стратегия …»
- `tests/conftest.py` -- FakeGateway: искусственные задержки `goto_delay_s`/`action_delay_s`/`settle_delay_s` (реальный sleep в подменных методах) для управляемой атрибуции
- `tests/test_runner_iterations.py` (новый) -- цикл и warmup вне метрики; тождество межитерационных накладных; срывы в warmup и в замере; Ctrl+C; частичные шаги; тики при warmup
- `tests/test_step_intervals.py` (новый) -- атрибуция интервалов на задержках фейка; структурный инвариант; задержка между шагами (monkeypatch `replayer.time.sleep` — счётчик вызовов); события наблюдателя = возвращённой анатомии
- `tests/test_cli_config.py`, `tests/test_replay_steps.py` -- шпионы ловят `step_delay_ms`/`warmup`; поток обеих ручек из TOML до служб; места конструкции Replayer/BenchmarkRunner в тестах получают новые обязательные параметры (`step_delay_ms=0`)

## Tasks & Acceptance

**Execution:**
- [x] `core/benchmark/anatomy.py` + `core/replayer/replayer.py` -- контракты замера, измерение интервалов, задержка между шагами, наблюдатель, completed_steps -- AD-7, R12, FR-19
- [x] `core/benchmark/runner.py` + `cli/main.py` -- цикл warmup+repeat, таймер после warmup, сбор анатомии и накладных, поток ручек из Config, печать -- AD-7, R3/R6/R9
- [x] тесты (`test_runner_iterations.py`, `test_step_intervals.py`, дополнения conftest/cli/replay) -- вся матрица исполняется юнит-тестами, Chrome-интеграции прежние PASSED -- verify тикета

**Acceptance Criteria:**
- Given repeat=3 и warmup=1, when `runner.run`, then 4 исполнения, `iteration_ms`/`iterations` длиной 3, warmup подряд до замеряемых и вне всех метрик.
- Given прогон завершён, when сверить, then wall − Σ(iteration_ms) = `inter_iteration_overhead_ms` ≥ 0 — «сумма per-iteration меньше настенного ровно на межитерационные накладные».
- Given каждый шаг итерации, when читать StepTiming, then сумма трёх интервалов = duration; navigate даёт action_dispatch=0.0, действие без перехода — ready_wait=0.0.
- Given бюджет 50 мс и k шагов, when итерация, then ровно k−1 снов по 0.05 c между шагами; при бюджете 0 снов нет.
- Given срыв шага в warmup и в замере, Ctrl+C в обоих местах, when `runner.run`, then исходы failed/cancelled, wall 0.0 для warmup, частичные шаги сорванной итерации доступны.
- Given TOML warmup=2 и бюджет=45, when запуск `fbg run`, then Runner/Replayer получают типизированные значения; даны ruff, mypy --strict и pytest, then зелёные.

## Design Notes

Атрибуция (правило среза, проще контракта гейта): всё навигационное ожидание страницы — goto (включая возврат на start_path) и settle — в ready_wait; весь вызов гейта шага — включая перебор кандидатов и внутреннее автоожидание — в action_dispatch; остаток окна шага (consume_transitions, бухгалтерия) — в harness_overhead; подзамеры внутри окна, остаток неотрицателен — инвариант структурный. Более тонкое разложение «подбор локатора» (пример AD-7) требует таймингов от гейта — сознательно отложено. Задержка строго между шагами сценария: не до первого (start_path только что загрузился), не после последнего и не между итерациями — иначе конфигурный сон смешался бы с измеряемыми межитерационными накладными; она попадает в iteration_ms, увеличивая зазор Σшагов↔итерация известной величиной. Verify «--repeat 3 --warmup 1» читается как значения ручек (TOML/конструктор), флага `--warmup` нет. Дефолты приходят из Config (DEFAULT_WARMUP=0, DEFAULT_STEP_DELAY_BUDGET_MS=30); конструкторы core принимают их keyword-only без собственных дефолтов (стиль существующего `repeat`) — одна точка дефолта (AD-10); observer=None — «фича выключена», не семантическая ручка. Тики наблюдателя идут и во время warmup — честный прогресс. Анатомия пока не в models: контракт отчёта заморожен до истории 7, типы сериализуются оттуда без переезда.

## Implementation Notes

Реализация (2026-11-20, один заход контекстно-свободного агента):

- Реализовано ровно по Code Map: новый `core/benchmark/anatomy.py` (StepTiming,
  IterationTiming, ProgressObserver), реплейер с правилом среза и задержкой между
  шагами, раннер с циклом warmup+repeat и свойствами публикаций, cli-поток обеих
  ручек + печать «прогрев: M». Запрещённые зоны не тронуты: models/report.py,
  core/reporting/render.py, platform/session.py, дефолты Config, флаги CLI.
- Интерпретационное решение реализатора: суммарный overhead пополняют частичные
  шаги сорванной замеряемой итерации, но не прогревочной (overhead — про замеряемую
  фазу); точка изменения одна (`_partial_report`).
- Тесты: 18 новых (9 runner-цикл, 9 интервалы/задержки/наблюдатель) + поток ручек
  в test_cli_config.py; FakeGateway получил управляемые задержки
  goto/action/settle для атрибуции.
- Верификация оркестратора: диф 5822 строки прочитан целиком (менялись anatomy.py,
  replayer.py, runner.py, cli/main.py, benchmark/__init__.py, conftest.py,
  test_runner_iterations.py, test_step_intervals.py, test_cli_config.py и места
  конструкции Replayer/BenchmarkRunner в прежних тестах); pytest 199 passed
  (Chrome-интеграции PASSED, skip нет), mypy --strict 0 ошибок в 31 файле,
  ruff clean; матрица I/O 10/10 покрыта исполнившимися тестами.

## Plan Change Log

## Review Triage Log

Проверка 1 (2026-11-20, линза quick): находок 0 — high 0 / medium 0 / low 0 /
false 0 / maybe-false 0. Линза сверила все шесть AC и все десять строк матрицы
I/O с кодом и тестами; границы Never (контракт отчёта, render, platform/session,
дефолты Config, флаги CLI) подтверждены нетронутыми; импорт replayer →
core.benchmark.anatomy — без циклов. Независимая верификация оркестратора
(диф прочитан целиком, тройка команд Verification) сходится с отчётом линзы.

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все тесты зелёные (Chrome-интеграции PASSED, не skip)
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Результат:** pytest — 199 passed (skip нет; Chrome-интеграции PASSED; в том числе 18 новых тестов test_runner_iterations.py и test_step_intervals.py); mypy --strict src tests — 0 ошибок (31 файл); ruff check . — 0 нарушений. Прогон 2026-11-20.
