---
title: 'Refactor sweep эпика benchmark-run'
type: refactor
ticket: '10'
created: '2026-11-20'
status: done
baseline_revision: 'NO_VCS'
route: oneshot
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

**Problem:** После девяти построительных историй накопились точечные дубли и прослойки без единой чистки: формула межитерационных накладных продублирована в раннере (свойство и инлайн в `_build_report`), три page-операции сессии повторяют одинаковый wrap-паттерн таксономии отказов, а отложенный журнал несёт запись, уже закрытую историей 6 (page-level срывы → ActionFailed → RunAborted).

**Approach:** Точечный свип без изменения поведения: (1) `core/benchmark/runner.py` — `_build_report` берёт значение из свойства `inter_iteration_overhead_ms`, не повторяя формулу; (2) `platform/session.py` — общий приватный хелпер обёртки page-операций для `press_key`/`scroll_to`/`drag`: гейт + try/except → ActionFailed, дословные сообщения и таксономия сохраняются; (3) `deferred-work.md` — под запись про page-level срывы дописывается маркер закрытия («устранено историей 6») без правки её текста; (4) рассмотренные и отклонённые кандидаты (двойной goto-wrap реплеера с разными семантиками сообщений; уже факторизованные conftest/render/report) фиксируются в Implementation Notes. Всё сверх этого списка — новая запись в deferred-work.md, не объём этого свипа.

</frozen-after-approval>

## Implementation Notes

Oneshot-маршрут: объём (~25 строк) реализуется напрямую, без субагента; границы и точный список — в Intent. Заполняется по ходу работы.

Реализация (2026-11-20, оркестратором, один заход):

- `core/benchmark/runner.py`: `_build_report` использует `self.inter_iteration_overhead_ms`
  вместо повторения формулы `wall − Σ iteration_ms` инлайном; единственная точка формулы —
  свойство.
- `platform/session.py`: новый `_page_action(operation, message)` (гейт + try/except →
  ActionFailed); press_key — лямбда, scroll_to и drag — именованные локальные функции
  `_scroll`/`_drag` (многошаговые тела с cast; scroll_to стала функцией после mypy-фикса:
  evaluate возвращает object, а хелпер ждёт Callable[[PortalPage], None]).
  Дословные сообщения сохранены вместе с родом глагола («не удалось» /
  «не удалась» / «не удался») — человекочитаемая фраза целиком осталась на вызывающей
  стороне, хелпер добавляет только «: {exc}». Докстринги методов сокращены до описания
  операции — правила таксономии теперь живут в докстринге хелпера.
- `deferred-work.md`: под запись истории 3 дописана строка `resolved:` (закрыто историей 6);
  текст записи не менялся. Запись истории 7 (устаревший fbg-report.json) остаётся открытой —
  решение за владельцем.
- Рассмотрены и отклонены (не проводились): второй goto→RunAborted-wrap реплеера
  (`run_iteration` для start_path и `_execute_navigate`) — две точки с разными семантиками
  сообщений, три строки образца; конформность слоёв проверена аудитом импортов — нарушений
  spine нет; conftest/render/report-валидаторы уже факторизованы; root `fbg.toml` валиден.

## Plan Change Log

## Review Triage Log

Quick-линза (2026-11-20): все AC верифицированы выполненными, нарушений spine/AD нет;
2 находки, обе подтверждены триажем по коду.

1. Implementation Notes неточны («press_key/scroll_to — лямбды»): фактически в
   `session.py` только press_key — лямбда (строка 366), scroll_to обёрнута именованной
   `_scroll` (строки 373–376). Вердикт low → patch: исправлена одна строка этого раздела
   (секция оркестратора), код не затронут.
2. `run()` раннера не сбрасывает `_wall_ms` в блоке сброса (runner.py ~147–153) —
   публичное свойство `inter_iteration_overhead_ms` (строка 116) при чтении между
   повторными прогонами возвращает wall прогона №1 минус частичные итерации №2,
   вопреки докстрингу «чистый снимок». Подтверждена; отчёты не затронуты
   (`_build_report` перезаписывает `_wall_ms` до чтения свойства), CLI не читает
   посреди прогона. Вердикт low → defer: pre-existing — свойство существовало до свипа
   с той же зависимостью от `_wall_ms`, инлайн-формула была семантически идентична,
   свип поведение не менял; запись добавлена в deferred-work.md.

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все 280 тестов зелёные (поведение не меняется, Chrome-интеграции PASSED)
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Manual checks (if no CLI):**
- Демо-прогон пули на той же связке, что в истории 9 (локальный сайт из main/about, portal_url=http://127.0.0.1:<порт>/, examples/demo.json, xvfb-run, Enter в stdin): Исход completed, отчёт создан, Настенное время того же порядка, что до свипа (~160 мс; допуск — не вдвое выше), iterations=2.

**Результат (2026-11-20):**
- `.venv/bin/python -m pytest -q`: 280 passed (~82 c), Chrome-интеграции PASSED.
- `.venv/bin/python -m mypy --strict src tests`: 0 ошибок в 33 файлах (после фикса: лямбда scroll_to заменена на именованную `_scroll` — evaluate возвращает object, хелпер ждёт Callable[[PortalPage], None]).
- `.venv/bin/python -m ruff check .`: 0 нарушений.
- Демо-прогон пули (Xvfb, локальный сайт из main/about, examples/demo.json): Исход completed, отчёт создан, настенное время 163,6 мс — того же порядка, что референс истории 9 (159,1 мс; допуск «не вдвое выше» соблюдён), выход 0. Пара прогонов на неизменном окружении даёт сопоставимые значения (159,1 → 163,6 мс).
