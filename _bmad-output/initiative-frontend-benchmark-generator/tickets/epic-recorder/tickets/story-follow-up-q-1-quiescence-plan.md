---
title: 'Follow-up Q-1: quiescence-ожидание перехода при реплее (покой страницы перед следующим шагом)'
type: feature
ticket: '14'
created: '2026-11-23'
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

**Problem:** Реплей начинает следующий шаг сразу после установки wait-стратегии на документе: критерий 'load' не означает «данные загружены» — Vuetify-портал довозит контент XHR-запросами после load-события, а SPA-переходы критерием 'load' разрешаются мгновенно. Следующий шаг стартует в недогруженный DOM: цели не существует, перебор кандидатов сжигает полные таймауты (деградации ~15 с на каждую смену ДЗО в сессиях №12–№14) либо срывает прогон (№10/№13 — цели над неотрисовавшимся контентом). Наблюдение владельца: «смена представлений происходила слишком быстро — до того как полностью прогружалась страница».

**Approach:** Best-effort ожидание сетевого покоя после наблюдаемого перехода: когда наблюдатель увидел переход и wait-стратегия установилась, реплей дополнительно дожидается затихания сети (Playwright 'networkidle' на текущем документе — значение уже в WaitStrategy, грань PortalPage готова) с ограниченным капом из конфигурации; **дефолт капа включён — 2000 мс (решение владельца 2026-11-23: лечение работает из коробки)**. Истечение капа — не срыв: страница продолжает вести себя как прежде, страховкой остаётся перебор кандидатов 2.8 с полными таймаутами; покой достигнут раньше — следующий шаг стартует немедленно. Непереходные шаги без наблюдаемых переходов не задерживаются вовсе.

## Boundaries & Constraints

**Always:** новый метод гейта (NavigationGateway Protocol + реализация BrowserSession) глотает только срыв критерия за кап (Playwright TimeoutError → «покоя нет»), прочие отказы — SessionError насквозь (AD-3); время ожидания покоя попадает в ready_wait шага (правило среза AD-7 — то же место, что settle); кап — один ключ TOML с одним дефолтом (AD-10), параметр конструктора реплеера по образцу step_timeout_ms; 0 = выключено, поведение дословно прежнее; существующие строки консоли, форматы отчёта и докстринги таксономии сохраняются; тройка pytest / mypy --strict / ruff зелёная; фейки гейта в тестах дополнены новым методом.

**Never:** не менять семантику goto/settle и WaitStrategy (история 1.3 — перечисление, значения, правило «уже достигнутое состояние разрешается немедленно»); не сокращать таймауты готовности и перебор кандидатов (follow-up D-1/D-2, 2.8; Never 2.13); не трогать инъекцию и её потоки фактов (AD-4/AD-5, история 4, порог 2.9, OQ-3); не расширять JSON-контракт отчёта v1 (AD-9); не менять runner, ранний fail-fast мутирующих действий, best-effort hover 2.13; не задерживать первый шаг итерации и navigate-шаги (их goto-критерий уже включает выбранную стратегию); не заводить вторую точку дефолта капа.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Покой достигнут до капа | наблюдаемый переход, сеть затихла в окне капа | после settle вызван wait_network_idle(кап); покой раньше капа — следующий шаг стартует немедленно; время ожидания в ready_wait шага | Нет |
| Покой не достигнут за кап | болтливая страница: соединения не затихают | не срыв: после капа шаг завершается обычным порядком, прогон продолжается; полный кап в ready_wait | Нет |
| Ключ равен 0 | step_idle_wait_ms = 0 | ожидание покоя выключено: wait_network_idle не вызывается, поведение дословно прежнее | Нет |
| Непереходный шаг | consume_transitions() == 0 | ни settle, ни покоя: следующий шаг без добавочной задержки (совместимо с прежним) | Нет |
| Инфраструктурный отказ при ожидании | гейт поднял SessionError вне TimeoutError | проходит насквозь немаскированным (AD-3), шаг не завершается | Прежнее (AD-3) |
| Navigate-шаг | goto с выбранной стратегией | добавочного ожидания покоя нет (goto-критерий уже включает стратегию) | Нет |

</frozen-after-approval>

## Code Map

- `src/fbg/platform/session.py` -- NavigationGateway Protocol (~:340–430: методы, докстринги таксономии) + реализация BrowserSession: settle (~:480) — образец обработки таймаута в NavigationFailed; PortalPage.wait_for_load_state(state, timeout) уже в грани (:150); PlaywrightTimeoutError импортирован (:24). Новый метод wait_network_idle(timeout_ms): require_run_state → wait_for_load_state(NETWORK_IDLE.value, кап) → True; TimeoutError → False (покой не достигнут — нормальный исход); прочий Exception → SessionError насквозь.
- `src/fbg/core/replayer/replayer.py` -- `_settle_after_observed_transition` (~:300–330): единственная точка врезки — после успешного settle при consume_transitions() > 0 вызвать wait_network_idle(кап), время прибавить к ready_s (в ready_wait шага); конструктор (~:90): параметр `step_idle_wait_ms` по образцу step_timeout_ms + константа `DEFAULT_STEP_IDLE_WAIT_MS` рядом с DEFAULT_STEP_TIMEOUT_MS (:55); докстринги модуля (пост-переходная фаза), класса, run_iteration, _settle_after_observed_transition — дополнить одной фразой. НЕ менять: перебор/_execute_targeted, HOVER-ветку 2.13, правило среза, step_delay (сон между шагами — отдельная механика).
- `src/fbg/cli/config.py` -- паттерн ключа: `step_idle_wait_ms` в _KNOWN_KEYS, `DEFAULT_STEP_IDLE_WAIT_MS: Final[int] = 2000` (решение владельца 2026-11-23), Config-поле, `_read_int(..., minimum=0)` в load_config; докстринг модуля — список ключей дополнить.
- `src/fbg/cli/main.py` -- `_run` (~:275): Replayer(..., step_idle_wait_ms=config.step_idle_wait_ms) — одна передача.
- `tests/conftest.py` -- FakeGateway (:253): goto :298, settle :337 — добавить `wait_network_idle(timeout_ms)` (по умолчанию мгновенный успех + счётчик вызовов/значений капа для пинов); фейки в test_injection_observe.py (:592/:621), test_runner_iterations.py (:482), test_replay_navigate.py — минимальные реализации.
- `tests/test_replay_steps.py` / `tests/test_replay_navigate.py` / `tests/test_session_error.py` (пины срыва settle) -- рядом с существующими пинами: покой до капа (вызов состоялся, время в ready_wait), кап исчерпан (False — шаг обычным порядком), 0 = не вызывается, непереходный шаг = не вызывается, SessionError насквозь, navigate-шаг без покоя; `tests/test_cli_config.py` -- пины ключа (дефолт, минимум 0, невалид), образец существующих пинов step_timeout_ms.
- `src/fbg/models/enums.py` -- НЕ МЕНЯТЬ: WaitStrategy.NETWORK_IDLE уже объявлен (1.3).

## Tasks & Acceptance

**Execution:**
- [x] `platform/session.py` -- Protocol-метод NavigationGateway + реализация BrowserSession.wait_network_idle -- единственная точка сетевого покоя, таксономия отказов сохранена.
- [x] `core/replayer/replayer.py` -- параметр конструктора + константа + вызов в _settle_after_observed_transition + докстринги -- врезка пост-переходного покоя в ready_wait.
- [x] `cli/config.py` -- ключ step_idle_wait_ms (дефолт — OQ, минимум 0) -- одна ручка AD-10.
- [x] `cli/main.py` -- передача config.step_idle_wait_ms в Replayer -- проводка конфигурации вниз.
- [x] Тесты: фейки гейта + юнит-пины матрицы (6 строк) + пины ключа конфига -- фиксация поведения.

**Acceptance Criteria:**
- Given наблюдаемый переход и затихающую сеть, when шаг исполнен, then wait_network_idle вызван с капом, покой до капа сокращает окно шага, время в ready_wait; next-шаг стартует после тишины.
- Given сеть не затихает за кап, when переход обработан, then шаг завершается обычным порядком (не RunAborted), полный кап в ready_wait.
- Given step_idle_wait_ms = 0, when любой шаг, then wait_network_idle не вызывается, пины прежнего поведения зелёные.
- Given гейт поднимает SessionError вне TimeoutError, when ожидание покоя, then исключение насквозь, шаг не завершён.
- Given тройка pytest / mypy --strict / ruff, when прогнана, then 0 ошибок.

## Implementation Notes

Full-маршрут: субагент-имплементер по этому плану; площадь — линия ожиданий реплея, системно видимая, потому не oneshot.

**Постройка (2026-11-23):**
- `platform/session.py`: Protocol-метод `NavigationGateway.wait_network_idle(timeout_ms) -> bool` рядом с `settle`; реализация `BrowserSession` — гейт `_require_run_state`, `wait_for_load_state('networkidle', кап)` (значение `WaitStrategy.NETWORK_IDLE` — enum не менялся, история 1.3), `PlaywrightTimeoutError` → `False` («покоя нет» — нормальный исход), прочий `Exception` → `SessionError` насквозь (AD-3), playwright-типы не покидают platform (AD-2).
- `core/replayer/replayer.py`: константа `DEFAULT_STEP_IDLE_WAIT_MS: Final = 2000` рядом с `DEFAULT_STEP_TIMEOUT_MS` (решение владельца 2026-11-23 — дефолт включён); параметр конструктора `step_idle_wait_ms` по образцу `step_timeout_ms`; врезка — единственная точка `_settle_after_observed_transition`: после успешного settle при `consume_transitions() > 0` и капе > 0 вызывается `wait_network_idle(кап)`, суммарное время установки и покоя возвращается в ready_wait шага (правило среза AD-7); `False` гейта глотается (шаг обычным порядком), SessionError проходит насквозь. navigate-шаги и непереходные шаги покоя не получают. Докстринги модуля/класса/run_iteration/метода дополнены фразой пост-переходной фазы; перебор кандидатов, HOVER 2.13, step_delay, goto/settle-семантика не тронуты.
- `cli/config.py`: ключ `step_idle_wait_ms` (в `_KNOWN_KEYS`, Config-поле, `_read_int(..., minimum=0)`); дефолт — реэкспорт `DEFAULT_STEP_IDLE_WAIT_MS` из replayer формой «as» — ровно прецедент `DEFAULT_STEP_TIMEOUT_MS` (AD-10, одна точка значения: core не импортирует cli в кодовой базе — проверено). `cli/main.py`: одна передача `step_idle_wait_ms=config.step_idle_wait_ms` в Replayer.
- Фейки гейта: `FakeGateway.wait_network_idle` (мгновенный успех по умолчанию, счётчик капов `network_idles`, `network_idle_reached=False` — истечение капа, `fail_network_idle` — SessionError насквозь, `network_idle_delay_s` — атрибуция ready_wait); делегирующий `RecordingGateway` (test_injection_observe.py, потребляется и test_record_chrome.py) — запись + делегация сессии; `FakePortalPage.timeout_load_wait_states` — имитация Playwright-таймаута для пина «TimeoutError → False».
- Пины: тест_session_gate.py — критерий на текущем документе, таймаут → False не отказ, прочий отказ → SessionError, гейт до входа (дополнен test_action_operations_blocked_before_login); test_replay_steps.py — 6 строк матрицы (покой до капа с временем в ready_wait и стартом следующего шага после тишины; кап исчерпан — не RunAborted, полный кап в ready_wait, runner completed; 0 = не вызывается при живом settle; непереходный шаг = не вызывается; navigate = не вызывается; SessionError насквозь, шаг не завершён); test_cli_config.py — дефолт 2000, минимум 0 (−1/bool/float/строка отвергнуты), 0 валиден, TOML→Replayer типизированный int, полная/минимальная конфигурация дополнены (11 ключей).

**Верификация (2026-11-23):** `.venv/bin/python -m pytest -q` — 490 passed (включая все новые и расширенные пины: 6 строк матрицы + 3 сессионных пина + 6 пин-элементов конфига; интеграционные Chrome-тесты с переходами исполнили живой путь wait_network_idle через RecordingGateway); `.venv/bin/python -m mypy --strict src tests` — 0 ошибок (38 файлов); `.venv/bin/python -m ruff check .` — 0 нарушений. Целевой ручной чек (HITL-сессия №15 на живом портале) — за владельцем.

## Plan Change Log

## Review Triage Log

- **N1 — README.md не документирует `step_idle_wait_ms`** — вердикт: medium → patch. Verify по README.md (:104–115, :228): таблица ключей обрывается на `css_path_max_chars`, строки нового ключа нет; раздел отчёта описывает `ready_wait_ms` без упоминания пост-переходного покоя (единственные совпадения «networkidle» в README — значение `wait_strategy`). Вред реален: поведение включено по умолчанию (2000 мс после каждого наблюдаемого перехода), меняет темп всех прогонов и интерпретацию `ready_wait`, а пользователь не может обнаружить ручку или узнать про 0=выключено — README канонический справочник, куда отсылают ошибки валидации и устранение неполадок; все прежние ключи (включая добавленные follow-up'ами) задокументированы. Фикс — прямая документационная правка (строка в таблице + уточнение в разделе отчёта), без публичной поверхности.

## Design Notes

- Выбор 'networkidle' Playwright вместо собственного счётчика запросов: критерий уже поддержан платформой (enum-значение с истории 1.3, метод грани есть), покой трактуется как «500 мс без активных сетевых операций»; постоянные WebSocket/SSE-соединения сетевые запросы держат только в момент установления — болтливости не создают. Лучший случай: покой за доли секунды; худший — потеря капа на переходный шаг, видимый в ready_wait.
- Истечение капа сознательно не срыв: строгий критерий породил бы новый класс хрупкости на живых порталах (постоянный поллинг); страховкой недогрузки остаются перебор 2.8 и таймауты готовности — quiescence лишь убирает систематическое начало каждого следующего шага в пустой DOM.
- Честное ограничение эффекта: деградации text-кандидатов строк switcher (~15 с) частично вызваны несматчивающимся конкатенатом «имя+алиас» (класс четвёртой инкарнации D-1, гипотеза β) — их quiescence не устраняет; устраняется класс «следующий шаг в недогруженный DOM» (срывы №10/№13 и деградации прогрузочной природы).

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все зелёные (существующие + новые пины)
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Manual checks:**
- Живая HITL-сессия №15 (владелец): прогон сценария со сменами ДЗО без правок — исход completed; деградации прогрузочной природы исчезают или сокращаются; строка stdout о покое не предусмотрена (тишина — норма).
