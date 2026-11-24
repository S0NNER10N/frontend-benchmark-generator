---
title: 'Fail-fast и прерывание'
type: feature
ticket: '6'
created: '2026-11-20'
status: done
lenses_ran: [quick]
baseline_revision: 'NO_VCS'
route: full
route_source: auto
risk: medium
review: quick
review_source: pinned
context:
  - _bmad-output/initiative-frontend-benchmark-generator/architecture-frontend-benchmark-generator/architecture-frontend-benchmark-generator.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Механика AD-8 построена (RunAborted, ловля ровно его и Ctrl+C, частичные отчёты), но «частичный отчёт с причиной» не собирается: сообщение RunAborted теряется, у Ctrl+C канонической причины нет — reporting (история 7) не получит данных. Открыта и отложенная запись истории 3: отказ page-операции (keypress/scroll/drag — и не-таймаутный отказ клика) уходит `SessionError` мимо `RunAborted «шаг N»` и мимо JSON-отчёта — cli печатает ошибку и возвращает 1 без write_report; сорванный шаг по R8 обязан давать частичный отчёт failed с причиной. Отсутствует и проверка инварианта «второго SIGINT-обработчика нет».

**Approach:** Достроить таксономию отказов исполнения: платформа различает срыв операции прогона (`ActionFailed(SessionError)`) от инфраструктурного отказа (гейт/состояние — прежний `SessionError`); реплейер переводит `ActionFailed` в `RunAborted «шаг N»` симметрично NavigationFailed/TargetNotFound. Раннер канонизирует причину: failed — дословное сообщение RunAborted, cancelled — фиксированная константа (AD-8), публикует её свойством для reporting; контракт ReportV1 не трогается. Инвариант единственного обработчика закрепляется структурным тестом cli.

## Boundaries & Constraints

**Always:** раннер ловит ровно `RunAborted` и `KeyboardInterrupt` — иных сигналов нет, кодов возврата/nullable-результатов срыва шага не вводится (AD-8); причина cancelled — фиксированная константа в core.benchmark, значение финализирует история 7 со схемой отчёта; причина failed — дословное сообщение `RunAborted` (человекочитаемое, с «шаг N»); отказ исполнения любой операции прогона над страницей (элементной и page-уровневой) — срыв шага через RunAborted «шаг N» с сохранением частичных данных (R8); SessionError гейта (до подтверждения входа) проходит насквозь без отчёта — разделение AD-3/AD-8 сохраняется; во время прогона ровно один обработчик прерывания — в core.benchmark, cli не ставит SIGINT-обработчики (диалоги до и после прогона допустимы); поведение здорового прогона и wait-семантика не меняются; mypy --strict и ruff чисты.

**Never:** расширение `ReportV1`/`serialize_report`/`parse_report` и правки `render_stdout`/`write_report` (причина войдёт в JSON-отчёт историей 7; сейчас только свойство раннера); установка SIGINT-обработчиков где-либо и изменение поведения диалога входа (KeyboardInterrupt до старта прогона → SessionError — прежнее); новые флаги/команды CLI; правка семантики wait-стратегий и таймаута шага; переезд константы причины в models (история 7); правка анатомии замера и цикла warmup+repeat (истории 5, без регрессий).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Ненайденный элемент | цели исчерпаны за таймаут | прогон остановлен: failed, частичные данные собраны, причина = сообщение RunAborted «шаг N» | Частичный отчёт |
| Отказ page-операции | keypress/scroll/drag: страница/браузер не выполнили операцию | ActionFailed → RunAborted «шаг N» → failed-отчёт с причиной (закрытие deferred истории 3) | Частичный отчёт |
| Не-таймаутный отказ действия | клик/ввод: иной отказ страницы | ActionFailed → RunAborted «шаг N»; не маскируется под TargetNotFound | Частичный отчёт |
| Таймаут готовности цели | цель не найдена за таймаут кандидата | TargetNotFound → перебор/исчерпание (без изменений) | RunAborted при исчерпании |
| Ctrl+C во время ожидания | KeyboardInterrupt из goto/settle | cancelled, причина = каноничная константа | Частичный отчёт |
| Срыв/прерывание в warmup | RunAborted/KI на прогреве | wall 0.0, метрик нет, причина установлена (поведение истории 5 + причина) | Частичный отчёт |
| Обычная SessionError | гейт входа, сессия закрыта | проходит насквозь, отчёта нет, код 1 cli (AD-3) | Без отчёта |
| Установки SIGINT | запуск `fbg run` | cli не вызывает signal.signal на время прогона; единственный ловец — runner | Структурный тест |
| Свежий/завершённый раннер | до прогона / outcome completed | причина причины отсутствует (None) | Нет ошибки |

</frozen-after-approval>

## Code Map

- `src/fbg/platform/session.py` -- новый `ActionFailed(SessionError)`: отказ исполнения операции прогона (страница не выполнила действие); `_element_action`: PlaywrightTimeoutError → TargetNotFound, прочее → ActionFailed (вместо SessionError); `press_key`/`scroll_to`/`drag` → ActionFailed; гейт `_require_run_state` и open/goto/close остаются SessionError; докстринги таксономии отказов дополняются
- `src/fbg/core/benchmark/errors.py` -- `CANCELLED_REASON: Final[str] = "interrupted"`: каноничная причина Ctrl+C (AD-8); комментарий: значение финализирует история отчёта в схеме
- `src/fbg/core/replayer/replayer.py` -- ловит `ActionFailed` рядом с NavigationFailed/TargetNotFound → `RunAborted` «шаг N (тип)» для всех ветвей диспетчера; докстринг: полный срыв таксономии, SessionError гейта проходит насквозь
- `src/fbg/core/benchmark/runner.py` -- `self._abort_reason: str | None`; сброс в начале `run()`; на RunAborted → `str(exc)`, на KeyboardInterrupt → `CANCELLED_REASON`; property `abort_reason` (None у свежего/завершённого) — причина уходит в reporting вместе с накопленными данными (AD-8)
- `tests/test_session_gate.py` -- таксономия: не-таймаутный отказ `_element_action` → ActionFailed (и isinstance SessionError, и не TargetNotFound); отказы press_key/scroll_to/drag → ActionFailed; гейт по-прежнему SessionError
- `tests/test_replay_steps.py`, `tests/test_replay_navigate.py` -- ActionFailed гейта → RunAborted «шаг N» (page-операция и элементная операция); passthrough простой SessionError сохранён (существующий LockedGateway-тест без правки)
- `tests/test_runner_iterations.py` -- причина: failed при исчерпании целей несёт сообщение RunAborted; Ctrl+C из settle (ожидание) → cancelled с `CANCELLED_REASON`; aborted-прогон перезаписывает причину нового run(); completed/fresh → None; частичные данные сорванной итерации не теряются (регресс истории 5)
- `tests/test_cli_config.py` -- структурный тест: recorder на `signal.signal`, во время `_run` ни одной установки (особенно SIGINT)

## Tasks & Acceptance

**Execution:**
- [x] `platform/session.py` + `core/replayer/replayer.py` -- ActionFailed в таксономии, перевод в RunAborted «шаг N» по всем ветвям -- AD-8, R8 (закрытие deferred истории 3)
- [x] `core/benchmark/errors.py` + `core/benchmark/runner.py` -- CANCELLED_REASON, захват и публикация причины прогона -- AD-8 (причина частичного отчёта)
- [x] тесты (`test_session_gate`, `test_replay_*`, `test_runner_iterations`, `test_cli_config`) -- вся матрица исполняется юнит-тестами -- verify тикета

**Acceptance Criteria:**
- Given сценарий с неисчерпаемым отсутствующим элементом, when `runner.run`, then failed, частичные шаги/итерации собраны, `abort_reason` содержит сообщение RunAborted с «шаг N».
- Given отказ page-операции или не-таймаутный отказ действия, when реплей, then RunAborted «шаг N» и failed-отчёт с причиной — путь мимо отчёта закрыт.
- Given KeyboardInterrupt из goto/settle (ожидание), when `runner.run`, then cancelled и `abort_reason == CANCELLED_REASON`.
- Given запуск команды run, when перехватывать `signal.signal`, то ни одной установки обработчика (включая SIGINT); единственный ловец — runner.
- Given SessionError гейта, when реплей/раннер, then проходит насквозь без отчёта (прежние тесты зелёные без правки).
- Given healthy прогон, when поведение, then вызовы гейта, тайминги и отчёт идентичны прежним; даны ruff, mypy --strict и pytest, then зелёные.

## Design Notes

ActionFailed — третий доменный отказ операции прогона, симметричный NavigationFailed (срыв загрузки) и TargetNotFound (цель не готова): отличает «страница не смогла исполнить операцию в рамках шага» (срыв шага, R8 → RunAborted) от «среда не в состоянии прогона» (гейт AD-3 → SessionError насквозь). Это закрывает deferred-запись истории 3 выбранным там путём «отдельный подкласс отказа исполнения шага», без расширения контракта AD-8 — replayer уже владеет переводом в RunAborted. Причина failed — человекочитаемое сообщение исключения (уже с «шаг N» и перечнем кандидатов); причина cancelled — каноничный токен `CANCELLED_REASON = "interrupted"` в стиле значений Outcome (completed/failed/cancelled); финальное имя/значение поля причины утвердит история 7 со схемой отчёта, константа доедет без переосмысления. Причина живёт свойством раннера, не полем ReportV1: контракт заморожен до истории 7, а reporting читает накопленные данные раннера так же, как iteration_ms/iterations/partial_steps. Диалог входа cli остаётся вне прогона (AD-8: обработчик один — в benchmark; диалоги до и после допустимы) — структурный тест закрепляет инвариант, который раньше ничто не охраняло.

## Implementation Notes

Реализация (2026-11-20, один заход контекстно-свободного агента): ровно по Code Map — `ActionFailed(SessionError)` в platform.session (не-таймаутный отказ `_element_action` и press_key/scroll_to/drag; гейт и open/goto/close остаются SessionError), `CANCELLED_REASON = "interrupted"` в core.benchmark.errors, перевод `ActionFailed → RunAborted «шаг N (тип)»` вокруг всех ветвей диспетчера реплейера без продолжения перебора кандидатов, `abort_reason` у раннера со сбросом в `run()`, пять тестовых файлов; границы Never (ReportV1/render/cli/флаги/wait-семантика) не тронуты.

Патч ревью оркестратором (находка 1 из Review Triage Log): `run()` теперь сбрасывает весь снапшот опубликованных данных (`_iteration_ms`, `_iterations`, `_harness_overhead_ms`, `_partial_steps`), а не только причину; тест повторного прогона усилен проверками `partial_steps == ()`, длины метрик и `inter_iteration_overhead_ms >= 0`. Реализатор после возврата не адресуем — патч применён оркестратором; диф пересобран.

## Plan Change Log

## Review Triage Log

Проверка 1 (2026-11-20, линза quick): находок 1.

1. `core/benchmark/runner.py` — `run()` сбрасывает только `_abort_reason`: частичные шаги и метрики предыдущего aborted-прогона переживают повторный успешный прогон того же раннера (`partial_steps` противоречит докстрингу «после успешных итераций пусто»; `inter_iteration_overhead_ms = wall второго прогона − Σ итераций обоих` может стать отрицательным вопреки инварианту `>= 0`, закреплённому тестами тождества накладных). Сценарий переиспользования вводится собственным тестом истории — **medium / patch** (причина в этом изменении, минимальная правка тривиальна, публичной поверхности не добавляет, состояние продемонстрировано тестом диффа; выбор семантики планом не запрещён). Исправлено оркестратором (см. Implementation Notes); пост-патч верификация: pytest 210 passed / mypy --strict 0 (31 файл) / ruff clean. Остальные AC и границы Never подтверждены линзой без замечаний.

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все тесты зелёные (Chrome-интеграции PASSED, не skip)
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Результат:** реализация завершена 2026-11-20. Таксономия дополнена `ActionFailed(SessionError)` в platform.session (`_element_action` вне таймаута готовности, press_key/scroll_to/drag; гейт и open/goto/close остаются SessionError); replayer переводит ActionFailed в RunAborted «шаг N (тип)» по всем ветвям диспетчера без маскировки под TargetNotFound (перебор кандидатов прекращается); runner канонизирует причину свойством `abort_reason` (failed — дословное сообщение RunAborted, cancelled — `CANCELLED_REASON = "interrupted"` в core.benchmark.errors), сброс в начале run(); структурный тест cli закрепляет отсутствие установок signal.signal на время прогона. Контракт ReportV1/serialize_report/parse_report, render_stdout/write_report и cli не тронуты.

- `.venv/bin/python -m pytest -q` -- 210 passed, 80.6 s (Chrome-интеграции PASSED, skip нет)
- `.venv/bin/python -m mypy --strict src tests` -- Success: no issues found in 31 source files
- `.venv/bin/python -m ruff check .` -- All checks passed!

Перепрогон после патча ревью (2026-11-20): те же значения — 210 passed / mypy --strict 0 (31 файл) / ruff clean.
