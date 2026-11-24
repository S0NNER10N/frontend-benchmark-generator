---
title: 'Follow-up D-2(vii): best-effort исполнение наведений при реплее (свобода мыши пользователя)'
type: bugfix
ticket: '13'
created: '2026-11-22'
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
  - _bmad-output/initiative-frontend-benchmark-generator/deferred-work.md
  - _bmad-output/initiative-frontend-benchmark-generator/tickets/epic-recorder/tickets/story-hitl-2-plan.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Реплей исполняет материализованные hover-шаги фатально: невоспроизводимое наведение над данными/контентом (летучий текст + позиционная ячейка таблицы сразу после full-reload смены ДЗО) трижды сорвало живые прогоны (№10 шаг 35, №10-бис, №13 шаг 17) — оба кандидата TargetNotFound по полному таймауту каждый, RunAborted. Решение владельца: пользователь может останавливать мышь когда и где угодно — приложение обязано корректно обрабатывать такие ситуации; дисциплина записи не масштабируется.

**Approach:** Наведение не мутирует состояние страницы, поэтому его отказ не влияет на смысл сценария замера: hover-шаг при реплее исполняется best-effort — честный перебор кандидатов и таймауты сохраняются, но исчерпание целей (и прямой ActionFailed операции наведения) не abort'ирует прогон: шаг пропускается, номер фиксируется в replayer, cli печатает добавочную строку о пропущенных наведениях, маршрут продолжается. Fail-fast мутирующих действий (click/type/select) и материализация наведений при записи (история 4, порог 2.9) не меняются; JSON-контракт отчёта v1 не расширяется.

## Boundaries & Constraints

**Always:** правки только в `core/replayer/replayer.py` (skip-ветка HOVER, счётчик пропусков, докстринги) и `src/fbg/cli/main.py` (добавочная строка печати) + новые юнит-пины в `tests/test_replay_steps.py`; существующие строки консоли и пины тестов дословно; тройка pytest / mypy --strict / ruff зелёная; SessionError проходит насквозь (AD-3); механика перебора `_execute_targeted` (порядок, StrictAmbiguity-продолжение 2.8) и таймауты не меняются.

**Never:** не менять модели отчёта (`models/report.py`, контракт v1 закрыт — расширение только с новой версией), runner, материализацию hover при записи (recorder, порог 2.9), parse/serialize схемы v1, README; не делать hover best-effort для мутирующих типов (click/type/select_OPTION); не сокращать таймауты/перебор попыток hover — **решение владельца (2026-11-22): полный честный перебор, таймауты как есть** (невоспроизводимый hover стоит ~30 с wall, воспроизводимый через деградацию ~15 с; затраты фактические и видны в агрегатах и строке пропусков); не маскировать SessionError.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Все кандидаты hover не найдены | шаг hover, каждый кандидат TargetNotFound за таймаут | RunAborted не поднимается; номер шага в `skipped_hover_steps`; StepTiming с фактическим временем попыток попадает в анатомию итерации и агрегаты; итерация продолжается | Нет |
| Прямой ActionFailed при hover | gateway.hover поднял ActionFailed (не strict) у кандидата | то же — пропуск (наведение не мутирует состояние) | Нет |
| Мутирующий шаг с теми же вводными | click/type с исчерпанными целями | RunAborted «шаг N» как прежде (fail-fast сохранён) | Отчёт failed |
| StrictAmbiguity у кандидата hover | строгий отказ локатора | перебор продолжается к следующему кандидату (механика 2.8 без изменений); исчерпание — пропуск | Нет |
| Cli после прогона с пропусками | `skipped_hover_steps` непуст | добавочная строка «Пропущены наведения: N (шаги: …).» после рендера отчёта; при пустом списке строка не печатается | Нет |
| SessionError гейта | инфраструктурный отказ | проходит насквозь, не превращается в пропуск | Прежнее (AD-3) |

</frozen-after-approval>

## Code Map

- `src/fbg/core/replayer/replayer.py` -- основная правка: ветка HOVER в `_execute` (~:245–254) обернуть в try/except `(RunAborted, ActionFailed)` с ручным замером окна в action_dispatch (время попыток не теряется); исчерпание/отказ → `self._skipped_hover_steps.append(number)` и обычное завершение шага (StepTiming, тик наблюдателя). Конструктор (~:100): поле `_skipped_hover_steps: list[int]` + property `skipped_hover_steps` (tuple[int, ...]); накопление за весь run без сбросов между итерациями (repeat>1 даёт повторные номера — документировать честно). Докстринги: модуля (таксономия отказов — исключение hover), класса, `_execute` (исключение из общего except ActionFailed), `_execute_targeted` (для hover исход иного типа обрабатывает вызывающий). НЕ трогать: перебор, settle, navigate, прочие ветви диспетчера.
- `src/fbg/cli/main.py` -- `_run_cmd` (~:286–290): после `print(render_stdout(report))` — вызов чистой функции рендера `render_skipped_hovers(replayer.skipped_hover_steps)` и печать её результата ровно при не-None. Ссылка `replayer` уже в области видимости.
- `src/fbg/core/reporting/render.py` -- чистая функция `render_skipped_hovers(skipped: Sequence[int]) -> str | None`: строка «Пропущены наведения: N (шаги: …).» или None при пустом списке; место — единый эмиттер человекочитаемого вывода рядом с `render_stdout`; юнит-пин в `tests/test_report_contract.py` рядом с render-тестами (покрытие строки матрицы о cli — cli-run не тестируется без браузера).
- `tests/test_replay_steps.py` -- новые юниты рядом с `test_exhausted_targets_abort_with_step_number` (:142): паттерн FakeGateway + `_raw`/`_step`; (1) hover с исчерпанными целями — итерация успешна, `gateway.missing_targets` покрывает цели, номер в property, runner даёт Outcome.COMPLETED и шаг в агрегатах с большим duration; (2) hover с прямым ActionFailed (новая мутация gateway-фейка) — пропуск, не abort; (3) click с теми же вводными — RunAborted (fail-fast pin). Пины 2.8 (strict-перебор, :282/:318) не переезжают.
- `src/fbg/core/benchmark/runner.py`, `src/fbg/models/report.py`, `src/fbg/core/recorder/__init__.py` -- НЕ МЕНЯТЬ (ад-9 контракт, замер, запись).

## Tasks & Acceptance

**Execution:**
- [ ] `core/replayer/replayer.py` -- skip-ветка HOVER + счётчик/property + докстринги -- луч-effort семантика наведений.
- [ ] `src/fbg/cli/main.py` -- печать строки пропусков через `render_skipped_hovers` -- наблюдаемость пропусков в stdout.
- [ ] `core/reporting/render.py` + юнит в `tests/test_report_contract.py` -- чистый рендер строки пропусков (обе ветви: список/None).
- [ ] `tests/test_replay_steps.py` -- 3 юнит-пина матрицы -- фиксация поведения.

**Acceptance Criteria:**
- Given все кандидаты hover-шага не найдены за таймауты, when `run_iteration`, then исключение не поднимается, номер шага в `skipped_hover_steps`, прогон completed, шаг в step_aggregates с фактической длительностью попыток.
- Given gateway.hover поднимает прямой ActionFailed, when исполнение hover-шага, then пропуск без abort.
- Given click/type с исчерпанными целями, when исполнение, then RunAborted как прежде (юнит-пин).
- Given StrictAmbiguity у кандидата hover, when перебор, then продолжение к следующему кандидату; прежние пины 2.8 зелёные дословно.
- Given прогоны с пропусками и без, when stdout cli, then строка «Пропущены наведения: …» появляется ровно при непустом списке.
- Тройка `.venv/bin/python -m pytest -q` / `-m mypy --strict src tests` / `-m ruff check .` -- 0 ошибок.

## Implementation Notes

Full-маршрут: субагент-имплементер по этому плану; площадь точечная (3 файла), но линия фатальности отказа — системно видимая, потому не oneshot.

Аудит матрицы (step-03, 2026-11-22): строка «cli после прогона с пропусками» не имела юнит-пина (cli-run не тестируется без браузера) — рендер строки вынесен в чистую функцию `render_skipped_hovers` (`core/reporting/render.py`, единый эмиттер stdout рядом с `render_stdout`), cli вызывает её; юнит-пин обеих ветвей добавлен в `tests/test_report_contract.py`. Базлайн тестов при стейджинге: 469 → с 4 новыми пинами 473.

Ревью step-04 (quick-линза, pinned, 2026-11-22): 4 находки — вердикты и маршруты в Review Triage Log. Патчи оркестратора (субагент-имплементер недоступен для ре-энджажа): (1) юнит `test_type_exhausted_targets_still_aborts_fail_fast` — AC fail-fast закреплена и для type; (2) юнит `test_hover_session_error_passes_through_not_skipped` — SessionError при наведении не превращается в best-effort пропуск (матричная строка AD-3). Стейджинг-дифф переписан с исходным exclude-набором -32 (172→73 секции; единичный флейм headless-Chrome интеграционного теста подтверждён повторным зелёным прогоном). Итоговая тройка: **475 passed / mypy --strict 0 (38 файлов) / ruff All checks passed**.

## Plan Change Log

- 2026-11-22 — Направление владельца по срыву шага 17 сессии №13 (дословно в story-hitl-2-plan.md): протокольная дисциплина отвергнута («пользователи могут останавливать мышь когда и где угодно»), лечение кодом на стороне реплея; follow-up-тикет 13 (ref 2.13) создан по реестру, план готовит оркестратор.

## Review Triage Log

- **[quick] «Frozen Always-список противоречит диффу (render.py, test_report_contract.py), записи в Plan Change Log нет» — `low`, rejected.** Заявленный вред «без записи об этом» опровергается самим планом: происхождение расширения задокументировано в не-frozen секциях (Code Map — обе файловые записи; Implementation Notes — «Аудит матрицы (step-03, 2026-11-22)…» с датой и причиной). Расширение — исполнение обязательного шага метода step-03 Matrix Test Audit (непокрытая строка frozen-матрицы «Cli после прогона с пропусками» обязывает устранить audit failure до продолжения), т.е. санкционировано самим планом и методом, не отступление от интента. Единственный остаточный фикс — строка в Plan Change Log этого build'а плана → отвергается правилом «fix is to edit this build's plan»; loopback ради документационной строки соразмерно revert'у всей реализации не является.
- **[quick] «AC „click/type с исчерпанными целями — RunAborted (юнит-пин)“ закреплена только для click; пина type-исчерпания нет» — `low`, patch.** Верифицировано grep'ом по tests/: пины исчерпания покрывают click (:157, :268) и keypress (:337), type-исчерпания нет. Поведение сегодня корректно (общий код-путь `_execute_targeted` → `except ActionFailed` → RunAborted), но AC обещает пин для обоих мутирующих типов. Фикс тривиален и без публичной поверхности: зеркальный type-пин рядом с click-пином.
- **[quick] «Матричная строка SessionError-passthrough не имеет пина для hover-ветки; существующий пин — click» — `medium`, patch.** Верифицировано: единственные реплей-пины SessionError — click (`test_session_error_passes_through_unmasked`, LockedGateway.click) и navigate (test_replay_navigate.py:162); hover+SessionError пина нет. Новая skip-ветка HOVER — ровно та поверхность регрессии, которую защищает строка матрицы: расширение `except (RunAborted, ActionFailed)` (например, до SessionError) прошло бы все тесты зелёными, тихо замаскировав инфраструктурные отказы наведения в «пропуски» (AD-3). Иерархия session.py подтверждена линзой: сегодня passthrough структурно корректен — дефект только в покрытии. Фикс: юнит hover+SessionError по образцу FailingHoverGateway.
- **[quick] «Стейджинг-дифф -33 утратил excludes -32 (.git/.idea/.gigaide/_bmad/_bmad-output/node_modules/*.pyc), 172 секции против 69» — `low`, patch (процедура стейджинга, не код).** Подтверждено сверкой заголовков: -32 нёс 13 excludes, -33 — 6. Вред — ревью-артефакт (линзе потребовалось побайтовое сравнение деревьев), не дефект изменения: линза тем же сравнением подтвердила, что авторская площадь — ровно 5 файлов, Never-список соблюдён (runner/report/recorder идентичны байт-в-байт). Фикс: переписать `{diff_file}` с исходным exclude-набором -32.

Группировка: четыре находки — четыре разных root cause, три patch-записи (два тестовых пина + перестижинг диффа), одна rejected. intent_gap/bad_plan отсутствуют — loopback не запускается, review_loop_iteration остаётся 0. Субагент-имплементер step-03 недоступен для ре-энджажа (не числится в реестре агентов) — патчи применены оркестратором per метод («If it cannot be continued, apply the patches yourself»).

## Design Notes

- Фиксация пропусков — строка stdout cli, не поле JSON: контракт отчёта v1 закрыт ровно одиннадцатью ключами (AD-9, «расширяется только с новой версией»), bump версии непропорционален площади лечения; пронумерованные шаги остаются видимыми в агрегатах по большим durations hover.
- Пропущенный шаг включается в `_completed_steps` (анатомия + агрегаты + тик наблюдателя): время попыток реально потрачено — обратная сторона известного наблюдения №7 (абортивные шаги невидимы в агрегатах); аналитик видит шаг hover c duration ≈ 15–30 с как и у деградаций 2.8.
- Перехват в HOVER-ветке ловит `(RunAborted, ActionFailed)`: RunAborted приходит от `_execute_targeted` при исчерпании целей, ActionFailed — прямой отказ операции вне перебора; SessionError не входит (инфраструктура, AD-3); StrictAmbiguity до skip-ветки не доходит — его продолжает сам перебор (2.8).

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все зелёные (467 + новые пины)
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Manual checks:**
- Живая HITL-сессия №14 (владелец): запись со свободными остановками мыши над данными; прогон без правок доходит до конца — закрывает последний открытый AC истории 2.6.
- **Выполнено (2026-11-23, hitl-scenario-14.json / fbg-report-14.json):** запись по протоколу (46 шагов, hover-фактов 950), прогон `fbg run hitl-scenario-14.json` — исход **completed**, wall 110165.1 мс, 1 итерация, сорвано 0, все 46 шагов в агрегатах; невоспроизводимый hover шаг 23 (летучий текст `2gis.components.personal_account_php_…` + позиционный путь после full-reload смены ДЗО) исчерпал обоих кандидатов за 30005.3 мс (2 × 15 с) и пропущен best-effort — stdout печатает строку «Пропущены наведения: 1 (шаги: 23).»; остальные 3 hover-шага исполнены (шаг 46 — деградация 15056.1 мс к успеху). Все три смены ДЗО (шаги 2/22/34 «2ГИС»/«Дома»/«Юмани») исполнены через штатные деградации ~15 с. AC закрыты, тикет переведён в done (`tickets.py mark 2.13 done`). Первая попытка verify того же дня исполняла по ошибке файл сценария №13 (разбор — story-hitl-2-plan.md, блок сессии №14) — skip-ветку не проверяла.
