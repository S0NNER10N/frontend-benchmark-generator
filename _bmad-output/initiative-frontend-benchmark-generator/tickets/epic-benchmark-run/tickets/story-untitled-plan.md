---
title: 'Реплей непереходных шагов и локаторы'
type: feature
ticket: '2'
created: '2026-11-19'
status: done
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

**Problem:** Реплейер исполняет только navigate: строгий парсер отвергает 7 объявленных схемой типов, поэтому рукописный или записанный сценарий с кликами/вводом прогнать нельзя — закрываются R4 (выбор цели из targets[]), R7 (непереходный шаг завершается готовностью элемента) и R14 (замаскированное значение по схеме v1).

**Approach:** Расширить контракт схемы v1 в models (поля `key`/`coords`, по-типовые правила обязательности, канон) с фиксацией форм в schema-v1.md; добавить в platform.session узкие методы действий над элементами (локатор по kind цели, автоожидание готовности Playwright); в core.replayer — диспетчер по типу шага с перебором targets[] по порядку и RunAborted при исчерпании.

## Boundaries & Constraints

**Always:** Playwright только внутри platform (AD-2); единственный Protocol сессии остаётся в platform.session, core своих срезов не создаёт (AD-3); срыв шага — только RunAborted с «шаг N» (AD-8); parse/validate/serialize только в models, строгие, формы фиксируются в schema-v1.md этой историей (AD-11 — doc обещал «поля key/coords появятся в каноне вместе с исполнимыми типами, истории 2–3»); готовность цели — автоожидание действия Playwright с таймаутом из одной константы в core.replayer (FR-22, одна точка дефолта AD-10); сценарий иммутабелен, адаптация только внутри исполнения шага (AD-11); mypy --strict и ruff чисты (NFR-2).

**Never:** SPA-наблюдение и ожидание по классификации переходов на реплее (история 3, AD-5 observe-биндинг); per-step тайминги и интервалы AD-7 (истории 5 и 7); verbose-журнал и прогресс (истории 8/5); альтернативные стратегии эмуляции drag&drop и select (отложено Deferred R-6 — одна первичная механика сейчас); трактовка MASKED_VALUE как секрета или его расшифровка — sentinel это значение-подстановка, секретов в сценарии нет по построению.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Все 8 типов исполняются | сценарий с navigate+click+type+keypress+select_option+hover+scroll+drag_and_drop против локальной HTML-страницы | каждый шаг исполняется в порядке следования | Нет ошибки |
| Перебор целей | click с targets=[text «нет такого», css «#btn»] | берётся первый доступный по порядку массива (семантика приоритета — порядок записи) | Нет ошибки |
| Исчерпание целей | ни один кандидат не найден за таймаут | RunAborted «шаг N: цель не найдена …» | Fail-fast прогона (AD-8) |
| Замаскированный ввод | type с value=MASKED_VALUE | маркер "__FBG_MASKED__" вводится в поле как есть (решение при фиксации v1, adversarial M2) | Нет ошибки |
| Неверные поля по типу | click с value; keypress с coords/targets; scroll без coords; hover без targets | ScenarioValidationError с «шаг N» до старта браузера | Отказ загрузки сценария |
| keypress | key="Enter" (KeyboardEvent.key дословно) | page-уровневое нажатие, targets запрещены | Нет ошибки |

</frozen-after-approval>

## Code Map

- `src/fbg/models/scenario.py` -- добавить Step.key/Step.coords (frozen Coords{x,y}, DragCoords{from_x,from_y,to_x,to_y}), по-типовую валидацию в `_parse_step` (сейчас запрещает всё, кроме navigate), канон в `_step_payload` (пишет применимые поля типа, опускает неприменимые); `MASKED_VALUE` уже есть
- `_bmad-output/.../epic-benchmark-run/schema-v1.md` -- дописать: семантика value для type (коалесцированный текст) и select_option (значение опции), форма key/coords, правило канона «неприменимые поля опускаются»
- `src/fbg/platform/session.py` -- расширить NavigationGateway: методы click/hover/enter_text/select_option(target, timeout) и press_key/scroll_to/drag(без целей); маппинг kind→локатор: css→locator, text→get_by_text, label→get_by_label, placeholder→get_by_placeholder, test-id→get_by_test_id (дефолтный атрибут data-testid); TargetNotFound(SessionError) при таймауте кандидата
- `src/fbg/core/replayer/replayer.py` -- диспетчер по StepType вместо защиты «не исполним»; цикл по targets[] (порядок массива = приоритет), TargetNotFound → следующий кандидат, исчерпание → RunAborted «шаг N»; константа DEFAULT_STEP_TIMEOUT_MS
- `src/fbg/core/benchmark/errors.py`, `runner.py`, `cli/` -- без изменений
- `tests/conftest.py` -- FakeGateway получает методы действий (запись вызовов, симуляция отсутствия целей)
- `tests/test_scenario.py` -- матрица по-типовых правил и round-trip канона
- `tests/test_replay_steps.py` (новый) -- unit-реплей на FakeGateway; интеграция с реальным системным Chrome (channel="chrome", headless только в тестах) против HTML-фикстуры в tmp_path

## Tasks & Acceptance

**Execution:**
- [x] `src/fbg/models/scenario.py` -- поля key/coords + по-типовые правила: click/hover требуют непустой targets и запрещают value/key/coords; type требует targets+value; select_option требует targets+value; keypress требует key и запрещает targets/value/coords; scroll требует coords{x,y}; drag_and_drop требует coords{from_x,from_y,to_x,to_y}; navigate как раньше -- контракт схемы v1 (R4/R14)
- [x] `_bmad-output/.../schema-v1.md` -- зафиксировать формы value/key/coords по типам и канон сериализации -- AD-11
- [x] `src/fbg/platform/session.py` -- локаторы и методы действий с автоожиданием (timeout), TargetNotFound -- механика Playwright внутри platform (AD-2)
- [x] `src/fbg/core/replayer/replayer.py` -- исполнение 7 непереходных типов, перебор targets, таймаут-константа, RunAborted при исчерпании -- R4/R7/FR-22
- [x] `tests/conftest.py` + `tests/test_scenario.py` + `tests/test_replay_steps.py` -- юнит-матрица парсера, реплей на фейках, интеграция с реальным Chrome против локальной HTML (все 8 типов, перебор, исчерпание, masked) -- verify тикета
- [x] `examples/demo-steps.json` -- демонстрационный сценарий всех 8 типов против локальной HTML-страницы -- вход для ручной проверки

**Acceptance Criteria:**
- Given сценарий из 8 типов и локальная HTML-страница, when run_iteration на реальном Chromium, then все шаги исполнились: клик меняет состояние страницы, текст введён в поле, опция выбрана, страница прокручена, перенос выполнен.
- Given click с несколькими targets, when первые кандидаты отсутствуют, then используется первый найденный по порядку массива без ошибки.
- Given шаг, ни одна цель которого не находится, when исполнение, then RunAborted с «шаг N», итерация сорвана (fail-fast).
- Given type с value=MASKED_VALUE, when реплей, then в поле вводится буквальный маркер "__FBG_MASKED__" — значения-подстановки, секретов в сценарии нет по построению.
- Given click с value / keypress с coords / scroll без coords / hover без targets, when parse_scenario, then ScenarioValidationError с «шаг N».
- Given `ruff check .` и `mypy --strict src tests`, then зелёные; `pytest` зелёный.

## Implementation Notes

Реализация (2026-11-20, первый прогон субагента прерван пользователем, повторный прогон завершил срез):

- Реализация велась двумя заходами контекстно-свободного агента: первый был остановлен после основных файлов (models/session/replayer/conftest/часть тестов), второй дозаполнил schema-v1.md и examples, исправил дефекты тестовой стороны первого захода (select_option по label без <label> на странице → test-id; фильтрация побочных document-level mousedown/mouseup от клика в журнале фикстуры) и прогнал верификацию.
- По-типовые правила оформлены таблицей `_TypeRule` (required/forbidden по каждому из 8 типов); формы coords различаются набором ключей ({x,y} — точка scroll, {from_x,from_y,to_x,to_y} — перенос), тип значения (bool/дробные) отсекается `type(...) is int`.
- platform: грани ElementFace/KeyboardFace/MouseFace (Protocol) сужают Playwright до вызываемых действий; маппинг kind→механика `_locator_for`; PlaywrightTimeoutError → TargetNotFound, прочее → SessionError; гейт `_require_run_state` покрывает все операции прогона, включая действия; параметр `headless=False` дефолтен, True — только для интеграционных тестов (FR-14 не нарушен).
- replayer: перебор кандидатов копит перечень проверенных (`kind='value'`) и включает его в RunAborted; press_key/scroll_to/drag без целей — вне цикла кандидатов.
- `examples/demo-steps.html` добавлен сверх Code Map (оценка агента): JSON-демо без страницы не выполнял бы свою роль «входа для ручной проверки»; сгенерирован через serialize_scenario, побайтово совпадает с каноном.
- Верификация оркестратора: pytest 123 passed (3 интеграционных Chrome-теста PASSED, не skip), mypy --strict 0 ошибок / 26 файлов, ruff clean; диф прочитан целиком, матрица I/O покрыта исполнившимися тестами.

Патчи по ревью 1 (2026-11-20, применены оркестратором — повторный заход реализатора не адресуем; находки 1, 2, 4, 5 из Review Triage Log):

- `BrowserSession.drag`: page-координаты схемы v1 переводятся в viewport-координаты мыши Playwright вычитанием window.scrollX/scrollY (один evaluate перед перемещениями); FakePortalPage получил scroll_position и отдаёт его скрипту чтения прокрутки.
- Тесты: добавлен unit-тест `test_drag_translates_page_coords_to_viewport` (математика перевода на фейке); интеграционный сценарий расширен вторым drag ПОСЛЕ scroll с проверкой page-координат в журнале событий реального Chrome; фикстура chrome_site закрывает сессию перед skip (утечка драйвера).
- Документация: инструкция ручного прогона demo-steps переписана на локальный HTTP-сервер (config принимает только http(s)); schema-v1.md уточняет дефолт transition=full для любого типа без явного ключа (расхождение канона снято).
- Реверификация после патчей: pytest 124 passed, mypy --strict 0, ruff clean.

## Plan Change Log

## Review Triage Log

Проверка 1 (2026-11-20, линза quick): находок 6 — high 0 / medium 1 / low 3 / false 2 / maybe-false 0.

- finding 1 — `examples/demo-steps.html` (заголовок-инструкция) + `src/fbg/cli/config.py`: инструкция ручного прогона предписывает `portal_url = "file://…"`, но `load_config` принимает только http(s), и `navigate.value` не может быть file:// — документированный ручной путь неисполним. Verdict: low. Route: patch. Evidence: проверено по коду config.py (startswith http/https) и `_parse_value` (путь от origin или абсолютный http(s)). Действие: инструкция переписана на локальный HTTP-сервер (`python3 -m http.server` в examples, portal_url = http://localhost:8000).
- finding 2 — `src/fbg/platform/session.py`, `BrowserSession.drag`: координаты схемы v1 объявлены page-координатами, а `mouse.move` Playwright принимает viewport-координаты; после прокрутки перенос уводит мышь не туда (расхождение со scroll_to, который использует документные координаты). Verdict: medium. Route: patch. Evidence: документация Playwright («relative to the main frame's viewport»); тесты не ловят — drag идёт до scroll в обоих сценариях. Действие: drag переводит page→viewport вычитанием window.scrollX/scrollY.
- finding 3 — `src/fbg/platform/session.py`, `_element_action`: не-таймаутные отказы действия (например strict-mode у семантических локаторов) уходят в SessionError, минуя перебор кандидатов и частичный отчёт. Verdict: false. Route: — (отклонено). Evidence: контракт AD-8 покрывает только «цель не найдена за отведённое время» (FR-22); пропуск SessionError наскрозь — утверждённое решение истории-пули (тест `test_session_error_passes_through_unmasked`, матрица I/O «SessionError проходит насквозь»); громкий отказ на не показанном программой пути — корректное поведение, смена таксономии ошибок не тривиальный патч.
- finding 4 — `tests/test_replay_steps.py`, фикстура `chrome_site`: при SessionError внутри `session.open()` pytest.skip обходит teardown — `session.close()` не вызывается, playwright-драйвер/браузер остаются до конца процесса. Verdict: low. Route: patch. Evidence: проверено по коду фикстуры и `_launch_page` (исключение глотается после старта драйвера). Действие: `session.close()` перед skip.
- finding 5 — `src/fbg/models/scenario.py` (`_parse_step`) vs `schema-v1.md`: парсер ставит transition=full любому типу без явного ключа, текст схемы закрепляет дефолт только для navigate — расхождение канона, вводящее в заблуждение историю 3. Verdict: low. Route: patch. Evidence: проверено по коду и тексту схемы. Действие: в schema-v1.md дефолт уточнён (full при отсутствии ключа для любого типа — консервативный дефолт, классификацию уточняет запись).
- finding 6 — `src/fbg.egg-info/*`, `fbg-report.json` в дифе: артефакты сборки/прогона как часть изменения. Verdict: false. Route: — (отклонено). Evidence: файлы возникли в истории-пули 2026-11-19 (mtime), изменение их не создавало; VCS в проекте нет, «коммита» артефактов не происходит; псевдо-диф от пустого базлайна включает всё дерево по построению.

## Design Notes

Приоритет целей: перебор строго в порядке массива; «семантические раньше структурных» обеспечивается порядком при записи (забота рекордера) — вторая сортировка на реплее усложнила бы без пользы (простота важнее полноты). Классификация transition на этом срезе игнорируется вне navigate: непереходный шаг завершается готовностью цели (автоожидание Playwright), переходное ожидание при наблюдаемых SPA-переходах приходит с observe-режимом в истории 3 (AD-5 называет классификацию подсказкой планировщику). Keypress — page-уровневый `keyboard.press(key)` без цели (фокус управляется предшествующим type/click). Drag — координатная механика мыши (move→down→move(steps)→up); select — `select_option(value)`. Таймаут кандидата — одна константа в replayer (5 с, калибровка позже). Интеграционные тесты запускают системный Chrome headless — запрет headless ограничивает прогон инструмента (FR-14), не тесты; вход подтверждается программно, гейт обходит input().

## Verification

**Commands:**
- `.venv/bin/python -m pytest` -- ожидание: все тесты зелёные, включая интеграцию с реальным Chrome
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Manual checks (if no CLI):**
- `examples/demo-steps.json` доступен для ручного прогона против локального файла (не блокирует AC — интеграционный тест покрывает то же самое)
