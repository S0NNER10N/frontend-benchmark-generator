---
title: 'Pointer-линия записи: select_option, hover, scroll, drag_and_drop'
type: feature
ticket: '4'
created: '2026-11-20'
status: built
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

**Problem:** Запись ловит клики и ввод, но выбор опции, наведение, прокрутка и перетаскивание (половина таксономии AD-6) не перехватываются — сценарии бенчмарка не выражают половину действий над порталом, хотя схема v1 и реплей этих типов готовы с истории «Реплей непереходных шагов и локаторы».

**Approach:** Те же конвейер буфера/флуша и единственный биндинг записи (AD-4) расширяются четырьмя capture-слушателями инъекции (change на `<select>`, mouseover с дедупликацией подряд идущих сигнатур, оконный scroll, пара dragstart/dragend); core.recorder собирает из новых фактов шаги SELECT_OPTION/HOVER/SCROLL/DRAG_AND_DROP с полями схемы (targets/value/coords), применяя правила значимости серий (последний факт серии) и владельцев поглощения границы. Session, cli, models, replayer не меняются.

## Boundaries & Constraints

**Always:** форма фактов — транспортная деталь platform, но шаги собирает только core.recorder (spine); select_option: value — element.value дословно (значение опции, контракт схемы v1), цель — собственные атрибуты select'а (data-testid, aria-label/label[for]) — цель обязана указывать на сам `<select>` (реплей locator.select_option работает только на нём); координаты scroll/drag — page-координаты (client + scroll), округляются до целых на странице (Math.round); классификация каждого шага — по наблюдаемому исходу (AD-5): открытый select/drag ждёт исхода как click/keypress (pending), SPA-факт даёт spa, граница — full; владельцы поглощения границы — только действия-навигаторы (click/keypress/select/drag): открытая hover-серия или scroll-серия закрывается на границе full, но поглощения не отвечает и navigate синтезируется (урок 2.3 раунда 2: набор текста не навигирует — симметрично); серии hover/scroll (подряд идущие одноимённые факты) сворачиваются к последнему, чужой факт их закрывает, SPA и диагностические факты не рвут (как период фокуса); scroll учитывает только прокрутку окна/документа (event.target — document/window) — точка {x, y}=scrollX/scrollY; drag учитывает только HTML5 DnD: from — точка dragstart, to — точка dragend, dragend без парного dragstart (файл, перетащенный извне окна) игнорируется молча; hover-серия, закрываемая click-фактом, материализуется только если цель последнего hover отличается от цели клика по (kind, value): совпадение целей — наведение к тому же элементу — серия отбрасывается (клик сам достигает hover-состояния при реплее), разные цели — цепочка наведения выживает (решение CHECKPOINT-опроса 2026-11-20, вариант «в»).

**Never:** не трогать models/scenario.py, replayer, session.py, cli/main.py (формы и диспетчер готовы; поток фактов generic); не перехватывать mousemove/wheel/mousedown/submit; не записывать контейнерные скроллы и мышиные имитации переносов (sortable на mousedown/mouseup) — вне v1, шага из них не собрать; кастомные выпадашки компонентных библиотек (не `<select>`) записываются как клики по их DOM-элементам — select_option только для нативного change; без маскирования/чтения сверх механики 2.2 (password-логика не трогается); без правок README (2.6); без SIGINT-хендлеров; NO_VCS.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Выбор опции | change на `<select data-testid>` | Step(SELECT_OPTION, targets=[test-id], value=опция), ждёт исхода; SPA после — spa, граница — full, без исхода — none | Нет ошибки |
| Select без цели | change на select без test-id/aria-label/label[for] | факт пропускается, шага нет; остальные факты не затронуты | Нет ошибки |
| Серия наведений | mouseover по A, B, C подряд (между ними только mouseover) | один hover-шаг по C (последняя цель серии) | Нет ошибки |
| Наведение перед кликом | mouseover(X) … click(X) | hover-серия отброшена: клик сам достигает hover-состояния при реплее | Нет ошибки |
| Цепочка наведения | mouseover(родитель) … click(ребёнок) | hover-шаг по родителю перед click (меню по наведению воспроизводится) | Нет ошибки |
| Прокрутка колёсиком | серия scroll-фактов окна | один scroll-шаг с последней точкой {x,y}; закрыт кликом → scroll перед click | Нет ошибки |
| Контейнерный скролл | scroll внутри div (target ≠ document/window) | факт не пишется вовсе (реплей умеет только scrollTo окна) | Нет ошибки |
| Перетаскивание | dragstart(F)+dragend(T) на draggable | Step(DRAG_AND_DROP, coords={from:F, to:T}), ждёт исхода как действие | Нет ошибки |
| Чужой dragend | dragend без своего dragstart (файл извне) | игнорируется молча, шага нет | Нет ошибки |
| Граница при открытых сериях | scroll-серия/hover-серия открыта, смена документа без действия-владельца | серии закрываются full (без поглощения), navigate синтезируется | Нет ошибки |

</frozen-after-approval>

## Code Map

- `src/fbg/platform/injection.py` — `_RECORD_SOURCE`: добавить 4 capture-слушателя к существующим пяти (buffer/flush/describe/boundLabel переиспользовать как есть): change на `SELECT` (fact `{type:'select', value: String(el.value), test_id, label}` — собственные атрибуты, boundLabel), mouseover (describe() как у кликов; дедуп подряд идущих сигнатур переменной lastHoverSig — повторное наведение на тот же элемент после ухода на неописанный элемент не переписывается), scroll (фильтр `target===document||window`, факт `{type:'scroll', x, y}` c Math.round(scrollX/Y)), dragstart/dragend (пара: origin копится при dragstart, факт `{type:'drag', from_x, from_y, to_x, to_y}` при dragend, Math.round(client+scroll)); docstring дополнить.
- `src/fbg/core/recorder/__init__.py` — константы `_FACT_SELECT/_FACT_HOVER/_FACT_SCROLL/_FACT_DRAG`; `_FACT_ACTION_TYPES` += select, drag (владельцы перехода; hover/scroll не включать); новый приоритет `_SELECT_TARGET_PRIORITY` (test_id → label, без placeholder/text); `_PendingStep` расширить полями `value` и `coords` (materialize пишет их, когда заданы); состояние серии: `hover_target: Target|None`, `scroll_point: Coords|None`; закрытие серий во всех ветках: чужой факт закрывает (keydown/select/drag — materialize NONE; field_focus серии НЕ закрывает — в живом Chrome focusin всегда предшествует клику по фокусируемому элементу, поток hover(X), field_focus, click(X) обиходен), click закрывает hover-серию по правилу значимости (последний hover == цель клика → серия отбрасывается, иначе материализуется), scroll-серию материализует всегда; SPA/diag не рвут серии; `absorb_open_steps_full()` закрывает серии FULL до pending/period, возвращает было ли ДЕЙСТВИЕ (pending — селект/драг/клик/клавиша); конец потока закрывает серии NONE.
- `src/fbg/models/scenario.py` — НЕ МЕНЯТЬ: правила полей, Coords/DragCoords, сериализация pointer-типов готовы (`_TYPE_RULES`, `_COORD_TYPES`, `_step_payload`).
- `src/fbg/core/replayer/replayer.py` — НЕ МЕНЯТЬ: ветки SELECT_OPTION/HOVER/SCROLL/DRAG_AND_DROP готовы (:142-160).
- `src/fbg/platform/session.py` — НЕ МЕНЯТЬ: `_receive_record_batch`/`consume_record_facts` generic, гейт и барьер доставки готовы.
- `src/fbg/cli/main.py` — НЕ МЕНЯТЬ: stop-ветка собирает через collect_result, pointer-факты проходят тем же потоком.
- `tests/test_injection_observe.py` — `test_record_source_listens_actions_capture_only` (:135) кодифицирует «select/hover/scroll/drag — 2.4 вне пули» и счётчик «}, true);» == 5 — переформулировать под 9 capture-слушателей; forbidden-список сузить до mousemove/wheel/mousedown/submit/keypress; добавить проверки форм новых фактов (по образцу соседних тестов).
- `tests/test_recorder.py` — юниты Матрицы (таблица выше) по образцу существующих helper'ов фактов; strict-parse roundtrip новых типов.
- `tests/test_cli_record.py` — сегмент с четырьмя pointer-действиями → шаги в сценарии (capsys, DIAG-подобный сегмент).
- `tests/test_record_chrome.py` — живой Chrome: страница-фикстура с select/hover-зоной/скроллом/draggable; e2e запись select+hover+scroll и реплей; drag — только запись+строгий разбор (синтетическая мышь Playwright не водит HTML5 DnD — известный риск R-6 архитектуры; реплей drag покрыт юнитами/живыми тестами реплея, не записи).

## Tasks & Acceptance

**Execution:**
- [x] `src/fbg/platform/injection.py` -- 4 capture-слушателя pointer-линии -- facts select/hover/scroll/drag тем же буфером и биндингом.
- [x] `src/fbg/core/recorder/__init__.py` -- сбор шагов pointer-типов -- серии, владельцы поглощения, расширение _PendingStep, приоритет select.
- [x] `tests/test_recorder.py` -- юниты Матрицы I/O -- контракт значимости серий и поглощения.
- [x] `tests/test_injection_observe.py` -- capture-тест под 9 слушателей, формы новых фактов -- инъекция не выходит за таксономию.
- [x] `tests/test_cli_record.py` и `tests/test_record_chrome.py` -- сегмент CLI с 4 типами; живой Chrome: select/hover/scroll запись+реплей, drag запись+парс -- сквозной цикл и AC.

**Acceptance Criteria:**
- Given запись с выбором опции, наведением, прокруткой и HTML5-перетаскиванием, when stop и save, then каждое из четырёх действий собрано шагом нужного типа с корректными полями схемы (targets/value/coords) и классификацией по наблюдаемому исходу.
- Given сохранённый файл с pointer-шагами, when строгий разбор и реплей, then parse/serialize идемпотентны, шаги исполняются готовым диспетчером реплея.
- Given серия однотипных pointer-фактов, then она сворачивается к последнему факту и не множит шаги; клик после наведения той же цели не оставляет лишний hover-шаг.
- Spine: сбор шагов только в core.recorder; session/cli/models/replayer без изменений.

## Implementation Notes

## Plan Change Log

- 2026-11-20 — Механика закрытия серий реализована «отложенным закрытием с якорями» вместо веточных закрытий из Code Map: открытые состояния (pending, период фокуса, hover/scroll-серии) закрываются не в ветках чужих фактов, а в точках закрытия (`close_pending`/`close_period`/`close_hover_series`/`close_scroll_series`), каждая материализация несёт якорь — индекс факта, открывшего/обновившего состояние; перед возвратом шаги сортируются по якорю. Наблюдаемое поведение Матрицы сохранено полностью (сворачивание серий к последнему факту, правило значимости hover-перед-кликом, владельцы поглощения — только действия, SPA/diag серии не рвут); выигрыш — восстановленная хронология шагов при общем событии закрытия («select → hover → scroll» ложится в порядке действий, включая «scroll перед click») без дублирования логики закрытия по всем веткам.
- 2026-11-20 — Пара dragstart/dragend регистрируется одним блоком `['dragstart','dragend'].forEach` с общим capture-обработчиком: счётчик capture-слушателей остаётся ровно 9 (5 прежних + change + mouseover + window-scroll + одна пара), форма фактов и поведение без изменений.
- 2026-11-20 — Уточнение классификации на границе при открытом действии: открытый pending select/drag поглощает doc_start как владелец (navigate не синтезируется); тест strict-roundtrip построен с закрытием select своим SPA-исходом до ownerless-границы, чтобы границы серий (hover/scroll → full + navigate) и действия проверялись в одном потоке.
- 2026-11-20 — Патч раунда ревью (линза quick, находки №1+№2): закрытия серий возвращены в ветки чужих действий поверх якорного механизма (клик по правилу значимости + scroll-серия всегда; keypress/select/drag — NONE). Живой прогон Chrome вскрыл поправку к первоначальной формулировке: field_focus из списка закрывающих исключён — focusin в живом Chrome всегда предшествует клику по фокусируемому элементу (поток hover(X), field_focus, click(X) обиходен: mousedown ставит фокус до click-события), и закрытие серии на нём лишило бы правило значимости шанса сравнить цели, порождая лишний hover-шаг перед каждым кликом по полю. Известное плохое состояние, которого избегать: close_hover_series/close_scroll_series внутри ветки _FACT_FIELD_FOCUS; Code Map поправлен там же. Регресс-юниты: hover переживает первый клик к другой цели и не выбрасывается вторым; серия, закрытая своим событием, не получает full чужой границы; field_focus между hover и кликом не крадёт правило значимости.

## Review Triage Log

Линза: quick (2026-11-20), 2 находки; обе верифицированы воспроизведением на коде (`collect_result` на фактах потока).

1. **Открытая hover-серия не закрывается чужими действиями — клик по другой цели молча теряет hover-шаг** — вердикт: `medium`, маршрут: patch. Проверено: `[hover(menu), click(item), click(menu)]` даёт `[click(item), click(menu)]` — серия доживает до второго клика и выбрасывается правилом равенства целей; Code Map требует «чужой факт закрывает» (click закрывает серию: равенство — отброс, различие — материализация NONE). Воспроизведено: вывод collect_result = два click без hover.
2. **Серия, пережившая своё событие закрытия, получает full на чужой границе** — вердикт: `low`, маршрут: patch. Проверено: `[hover(menu), click(item), epoch_end]` даёт `hover(full)` — исход границы приписан наведению, хотя его событие закрытия (клик) наступило раньше и исхода не наблюдалось (AD-5 «исхода не было — none»); replayer классификацию игнорирует, но файл сценария несёт неверные метаданные.

Группировка: №1+№2 — одна первопричина (реализация «отложенного закрытия с якорями» оставляет серии открытыми мимо их планных событий закрытия — click/keypress/select/drag/field_focus не вызывают close_hover_series/close_scroll_series; хронология якорями корректна, но устаревшая серия позже теряется или получает чужой исход) → patch: в ветках чужих действий добавить закрытия серий по Code Map (click — правило значимости + материализация scroll-серии всегда; keypress/select/drag/field_focus — materialize NONE; hover/scroll взаимно серии НЕ закрывают — Матрица «Граница при открытых сериях» требует сосуществование обеих до границы), регресс-юниты на оба потока.

## Design Notes

Владение границей — прямое продолжение урока 2.3 (раунд 2): absorb_pending ставит только действие-навигатор; период фокуса, hover-серия и scroll-серия закрываются full, но поглощения не отвечают — «навёл/прокрутил и ушёл в адресную строку» даёт navigate на общих основаниях. Серии зеркалят период фокуса: открытые состояния ввода, которые SPA и diag-факты не рвут; чужой факт закрывает. Правило значимости hover при клике сравнивает Target последнего hover с целью клика по (kind, value) — одна проверка, без таймеров; серия транзита курсора к клику исчезает целиком, а цепочка «меню по наведению» (разные цели) выживает. Scroll собирается только оконный: scroll-шаг схемы не имеет targets и реплеится scrollTo — контейнерную прокрутку v1 не выражает. Select-цель — только собственные атрибуты select'а: реплей вызывает locator.select_option, который осмыслен лишь на `<select>`; Vuetify-дропдауны без нативного select записываются кликами и этой историей не лечатся.

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все зелёные (380 прежних + новые), Chrome-интеграции PASSED или skip без Chrome
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Manual checks (if no CLI):**
- Локальная страница с select, зоной hover, длинным телом и draggable-блоком: `xvfb-run fbg record …`, start → выбрать опцию → навести на зону → прокрутить → перетащить блок → stop: сценарий содержит select_option, hover, scroll, drag_and_drop с полями схемы; `fbg run` на той же странице завершается completed.
