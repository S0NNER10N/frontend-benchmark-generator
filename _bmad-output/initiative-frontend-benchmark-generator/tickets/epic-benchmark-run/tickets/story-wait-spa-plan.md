---
title: 'Wait-стратегии и SPA-наблюдение реплея'
type: feature
ticket: '3'
created: '2026-11-20'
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

**Problem:** Реплей ожидает только полные навигации: navigate применяет wait-стратегию, но SPA-переходы (history.pushState/replaceState, popstate) невидимы, и после непереходного шага, инициировавшего такой переход, следующий стартует по сырой странице — R2 (три стратегии) и R7 (ожидание при любом наблюдаемом переходе) закрыты наполовину.

**Approach:** Владелец инъекции `platform.injection` получает режим observe (AD-4): скрипт оборачивает `history.pushState`/`replaceState`, слушает `popstate` и доставляет переходы биндингом; на реплее это ровно один наблюдатель (AD-5). `core.replayer` после каждого шага проверяет наблюдаемые переходы через узкий интерфейс сессии и активирует выбранную wait-стратегию (wait_for_load_state); три стратегии работают и на navigate.

## Boundaries & Constraints

**Always:** Playwright/CDP только внутри platform (AD-2); единственный Protocol сессии в platform.session (AD-3); один инжектируемый скрипт на документ, режимы у владельца platform.injection, off ничего не слушает и биндинг не вызывает (AD-4); наблюдатель переходов ровно один — биндинг инъекции в observe, свои опросчики URL и вторые наблюдатели в core запрещены (AD-5); ожидание активируется при любом наблюдаемом переходе, классификация transition — подсказка, не сигнал; срыв шага — только RunAborted с «шаг N» (AD-8); стратегия и таймаут — по одной точке дефолта (AD-10); сценарий иммутабелен (AD-11); mypy --strict и ruff чисты.

**Never:** режим record и коалисинг ввода (epic-recorder); выбор имени ключа конфигурации стратегии (история 4); эксперимент над дефолтом wait-стратегии (OQ-1 отложен, дефолт load стоит константой); headless-прогон инструмента; периодические опросы страницы из core (только чтение накопленных биндингом фактов).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Три стратегии на navigate | шаг navigate и каждая из load/networkidle/domcontentloaded | goto получает соответствующее wait_until | Нет ошибки |
| SPA-переход после шага | непереходный шаг инициировал history.pushState | наблюдатель отметил переход; после шага активируется wait-стратегия текущего документа, следующий шаг стартует после установки | Нет ошибки |
| Переходов нет | шаг без наблюдаемого перехода | никакого ожидания после шага, следующий стартует немедленно | Нет ошибки |
| Синтетический ввод | клики/клавиши самого реплея | буфер переходов не наполняется: скрипт слушает только историю, не события ввода | Нет ошибки |
| Стратегия не достижима | networkidle на вечно polling-странице | управляемый таймаут → RunAborted «шаг N», итерация сорвана | Fail-fast (AD-8) |
| off до прогона | сессия открыта в off | скрипт не ставит слушатели, биндинг не регистрируется | Нет ошибки |

</frozen-after-approval>

## Code Map

- `src/fbg/platform/injection.py` -- source_for(OBSERVE): обёртка pushState/replaceState + слушатель popstate, инкремент счётчика в странице и вызов биндинга (без DOM-слушателей ввода, без флаша выгрузки — буферизация действий это record); грань монтажа биндинга расширяет InitScriptMounter (expose_binding)
- `src/fbg/platform/session.py` -- режим инъекции — параметр open() (дефолт OFF, владелец устанавливает до монтирования); при OBSERVE сессия регистрирует биндинг-приёмник переходов; NavigationGateway + consume_transitions() и settle(WaitStrategy) через page.wait_for_load_state(state, timeout); срыв settle → SessionError-подкласс
- `src/fbg/core/replayer/replayer.py` -- после каждого непереходного шага consume_transitions()>0 → settle(стратегия); таймаут — DEFAULT_STEP_TIMEOUT_MS (одна точка); срыв → RunAborted «шаг N»; navigate без изменений
- `src/fbg/cli/main.py` -- run открывает сессию в режиме OBSERVE (реплей обязан иметь наблюдателя, AD-5)
- `tests/conftest.py` -- FakePortalPage: фейк expose_binding и wait_for_load_state, счётчик переходов; FakeGateway: consume/settle
- `tests/test_injection_observe.py` (новый) + дополнения `test_session_gate.py`, `test_replay_steps.py` -- юнит источника скрипта (pushState/popstate есть, слушателей ввода нет), фейк-реплей (переход → settle; нет перехода → нет settle; таймаут → RunAborted), интеграция на реальном Chrome против SPA-страницы с pushState и polling-страницы для управляемого таймаута networkidle
- `examples/spa-demo.html` + `examples/spa-demo.json` -- демонстрация SPA-перехода для ручной проверки (локальный HTTP-сервер, как demo-steps)

## Tasks & Acceptance

**Execution:**
- [x] `src/fbg/platform/injection.py` -- источник observe-скрипта и грань биндинга -- AD-4/AD-5 (R2, R7)
- [x] `src/fbg/platform/session.py` -- режим open(), биндинг-приёмник, consume_transitions/settle, расширение Protocol -- AD-3/AD-5
- [x] `src/fbg/core/replayer/replayer.py` -- пост-шаговое наблюдение переходов и активация wait-стратегии -- R7
- [x] `src/fbg/cli/main.py` -- прогон в observe -- AD-5
- [x] `tests/conftest.py` + `tests/test_injection_observe.py` + `tests/test_session_gate.py` + `tests/test_replay_steps.py` -- матрица и verify тикета
- [x] `examples/spa-demo.html` + `examples/spa-demo.json` -- вход для ручной проверки SPA

**Acceptance Criteria:**
- Given SPA-страница с history.pushState и непереходный шаг, инициирующий переход, when реплей, then после шага активируется выбранная wait-стратегия и следующий шаг начинается по установившейся странице.
- Given navigate-шаги с каждой из трёх стратегий, when реплей, then goto получает ровно значение выбранной стратегии.
- Given синтетический ввод реплея (клик, ввод, клавиша), when observe смонтирован, then счётчик переходов меняется только от настоящих history-переходов, не от событий ввода.
- Given polling-страница и стратегия networkidle, when страница не умолкает, then срабатывает управляемый таймаут, шаг срывается RunAborted «шаг N», раннер даёт отчёт failed.
- Given сессия в off, when какие-то действия совершаются, then слушатели не установлены и биндинг не регистрировался.
- Given `ruff check .` и `mypy --strict src tests`, then зелёные; `pytest` зелёный.

## Implementation Notes

Реализация (2026-11-20, срез собран одним заходом контекстно-свободного агента):

- **IIFE-скрипты (главная находка прогона):** CDP `Page.addScriptToEvaluateOnNewDocument`
  вычисляет строку источника как скрипт — стрелочная функция без вызова лишь создаётся,
  но не исполняется (а верхнеуровневый `return` был бы синтаксической ошибкой). Пулевая
  заготовка off-скрипта `"() => { … }"` несла ту же скрытую неисправность, невидимую
  потому, что off инертен по построению. Оба источника переведены в самовыполняющуюся
  форму `(() => { … })();`; отклонение от байтового кода не влияет на контракт (единственный
  инжектируемый скрипт на документ охраняется флагом `__fbgObserveInstalled`).
  Диагностика на реальном Chrome подтвердила: до исправления биндинг регистрировался
  (`typeof === 'function'`), но скрипт не исполнялся; после — скрипт ставит обёртки,
  счётчик и доставку.
- **Сигнатура settle:** Code Map писал «settle(WaitStrategy)», реализовано
  `settle(strategy: WaitStrategy, timeout_ms: int)` — отклонение в пользу Always-правила
  AD-10 «таймаут — одна точка дефолта»: константа DEFAULT_STEP_TIMEOUT_MS остаётся
  единственной точкой в core.replayer (platform не может импортировать core), таймаут
  передаётся вниз так же, как делают адресованные методы действий. session.settle
  собственной константы не имеет.
- **Барьер доставки биндинга:** доставка биндинг-вызова асинхронна завершению действия
  (событие Runtime.bindingCalled идёт своим рейсом по CDP-конвейеру), а чисто питоновский
  `consume_transitions()` не даёт конвейеру повода их доставить — переход шага N мог быть
  учтён только шагом N+1. Поэтому consume_transitions в observe выполняет одну холостую
  `page.evaluate("() => 0")` перед чтением счётчика: событие уже испущено, evaluate
  ничего не читает и вызывается раз в шаг — это не «периодический опрос страницы из core»
  (запрещён AD-5): факты остаются накопленными биндингом, ядро работает только с ними.
  На реальном Chrome это делает семантику детерминированной: переход, вызванный шагом N,
  учитывается шагом N (`gateway.consumed == [1, 1]`).
- **networkidle-lifecycle находка:** `wait_for_load_state('networkidle')` разрешается
  немедленно, если документ уже достигал networkidle (например, первым goto с той же
  стратегией) — последующая сетевая активность состояние «достигнуто» не отзывает.
  Поэтому матричный сценарий «networkidle на вечно polling-странице» детерминированно
  проявляется на navigate-шаге (goto ждёт затишья и упирается в управляемый таймаут →
  RunAborted «шаг 1», отчёт failed); managed-timeout самого settle при этом покрыт
  юнитами (`FakeGateway.fail_settle` → RunAborted «шаг 1»). Интеграционный тест
  поднимает `ThreadingHTTPServer` (stdlib), страница опрашивает `/ping` каждые 50 мс.
- **Детерминизм интеграции:** SPA-тест использует два синхронных pushState-клика —
  биндинг-вызов испускается внутри обработки ввода и доставляется барьером этого же
  шага. popstate (history.back()) асинхронен: его доставка может опоздать к чтению шага
  и тогда потребляется следующим шагом (семантика «момент наблюдения определяет шаг»,
  согласована с Design Notes «читает и обнуляет после шага»); тест popstate поэтому
  проверяет суммы (`sum(consumed) == 2`, `len == 3`) и счётчик страницы == 2, а не
  дословный список. Счётчик страницы `__fbgSpaCount` — диагностический, авторитет учёта
  в Python (решение Design Notes сохранено).
- **Off-режим на реальном Chrome** проверяется самодостаточным тестом со своим сервером,
  стоящим до модульной фикстуры observe_site: sync-API playwright живёт одним экземпляром
  на поток, вторая сессия возможна только после полного освобождения драйвера предыдущей
  (первый прогон дал skip «Sync API inside asyncio loop» — причина устранена порядком).
- **session.open():** параметр `injection_mode` с дефолтом OFF; повторное open() после
  неудачи не перемонтирует инъекцию — действует режим первого монтирования (охрана
  «одна инъекция на сессию» AD-4 важнее молчаливой смены режима на ретрае).
- **PortalPage/InitScriptMounter:** Protocol расширен `expose_binding` и
  `wait_for_load_state`; fake-страницы в conftest реализуют дословно, реальная
  playwright-страница проходит через прежний `cast` с уточнённым комментарием ручного
  контракта (AD-2). NavigationGateway расширен `consume_transitions()`/`settle`;
  гейт входа покрывает обе операции (AD-3).
- **Тесты:** test_injection_observe.py — 13 (8 юнит: источник/монтаж/RECORD-заглушка;
  5 на системном Chrome: SPA-pipeline, синтетический ввод, popstate-доставка, off,
  polling-networkidle); test_session_gate.py +5 сценариев (биндинг при open в observe,
  consume читает-обнуляет, off без барьера, settle записывает вызов, settle-срыв →
  NavigationFailed; гейт расширен consume/settle); test_replay_steps.py +4 (переход →
  settle, нет перехода → нет settle, таймаут settle → RunAborted «шаг 1» + FAILED,
  navigate не читает переходы).
- **examples/spa-demo.json** сгенерирован через serialize_scenario (канон гарантирован),
  парсится; связка html+json прогнана end-to-end на реальном Chrome (локальный
  HTTP-сервер): журнал маршрута `pushState:route=section|popstate:route=main`, счётчик
  страницы 2, хвостов в Python нет — демонстрация покрывает и pushState, и popstate.

Патчи по ревью 1 (2026-11-20, применены оркестратором — находки 2 и 4 из Review Triage Log):

- `BrowserSession.goto`: после успешной полной навигации счётчик наблюдаемых переходов
  сбрасывается — полный переход открывает новый документ, факты, накопленные вне шагов
  прогона (ручной вход на портал, стартовый роутинг загружаемой страницы), не принадлежат
  пост-шаговому наблюдению и больше не дают ложного settle первому непереходному шагу.
- `_OBSERVE_SOURCE`: вызов биндинга защищён проверкой `typeof` — недоступная окно-функция
  не рвёт обработчики портала сразу после настоящей history-операции (искажение
  бенчмаркуемого приложения принципиально недопустимо для инструмента).
- Тесты: `test_goto_resets_stale_transition_facts` (navigate сбрасывает чужие факты),
  `test_observe_source_guards_missing_binding` (guard источника);
  `test_navigate_uses_selected_wait_strategy_verbatim` добавлен при аудите матрицы —
  domcontentloaded на navigate прежде не прогонялся ни одним тестом.
- Реверификация: pytest 150 passed (Chrome-интеграции PASSED, не skip), mypy --strict
  0 ошибок в 27 файлах, ruff clean.

## Plan Change Log

## Review Triage Log

Проверка 1 (2026-11-20, линза quick): находок 6 — high 0 / medium 0 / low 4 / false 2 / maybe-false 0.

- finding 1 — `session.settle` + пост-шаговое ожидание replayer: заявлено, что settle
  после SPA-перехода всегда мгновенен («состояния sticky после goto») и управляемый
  таймаут networkidle на settle-пути недостижим в принципе. Verdict: low (отклонено).
  Route: —. Evidence: независимый зонд на системном Chrome показал обратное —
  `wait_for_load_state('networkidle')` на вечно polling-странице упирается в таймаут
  (3003 мс); sticky-мгновенность проявляется только когда goto той же стратегией уже
  дождался затишья. При дефолте load мгновенное разрешение соответствует фактической
  семантике SPA-установления (синхронный рендер после pushState), готовность следующего
  шага обеспечена автоожиданием элемента (R7, история 2). Остаточный кейс
  (networkidle-конфиг + пост-SPA сетевая активность) редок; его пересмотр покрыт
  отложенными OQ-1 (выбор стратегии) и историей 7 (per-step учёт AD-7).
- finding 2 — `BrowserSession`: счётчик переходов переживает документы и наполняется
  вне шагов прогона (ручной вход, стартовый replaceState/pushState загружаемых страниц);
  navigate-шаги счётчик не читают (закреплено тестом), поэтому первый непереходный шаг
  итерации поглощает чужой факт и даёт ложный settle — вопреки матрице «Переходов нет».
  Verdict: low. Route: patch. Действие: `goto` сбрасывает счётчик после успешной полной
  навигации (наблюдение начинается с нуля у нового документа) + тест.
- finding 3 — page-level срывы (keypress/scroll/drag) оборачиваются в SessionError мимо
  RunAborted: cli печатает ошибку и возвращает 1, отчёт write_report не пишется;
  невалидный `key` рукописного сценария — показанный путь. Verdict: low. Route: defer
  (pre-existing: обёртки платформенных методов и passthrough-семантика созданы историей
  «Реплей непереходных шагов и локаторы», эта история их не меняла; тест
  test_session_error_passes_through_unmasked закрепляет passthrough гейта). Записано в
  deferred-work.md.
- finding 4 — `_OBSERVE_SOURCE::notify` вызывает `window.__fbgSpaTransition(...)` без
  проверки: недоступная окно-функция дала бы TypeError в коде портала сразу после
  оригинальной history-операции. Verdict: low. Route: patch. Evidence: вызов дословно
  без guard; искажение поведения бенчмаркуемого приложения против духа инструмента.
  Действие: typeof-guard в notify + юнит-тест источника.
- finding 5 — холостая `evaluate("() => 0")` в consume_transitions якобы натягивает
  Never-границу «периодические опросы страницы из core». Verdict: false. Route: —
  (отклонено). Evidence: Never регулирует ядро; синхронизацию доставки выполняет
  platform внутри сессии, core лишь запрашивает накопленные биндингом факты; evaluate
  ничего не читает и вызывается раз в шаг, а не периодически — формулировка границы
  не нарушена.
- finding 6 — Code Map писал «settle(WaitStrategy)», реализовано
  `settle(strategy, timeout_ms)`, Plan Change Log пуст. Verdict: false (отклонено).
  Route: —. Evidence: находки, чей фикс — правка плана, отклоняются правилом triage;
  отклонение сознательно мотивировано AD-10 (одна точка таймаута в core, platform не
  импортирует core) и задокументировано в Implementation Notes до ревью.

## Design Notes

Режим инъекции выбирается вызывающим при open() (cli run → OBSERVE): запрет смены режима после монтирования сохраняется, повторное монтирование уже защищено guard'ом истории-пули. Обсервер не буферизует действия (флаш перед выгрузкой — record-механика эпика-рекордера): переходы накапливаются счётчиком в Python через биндинг, реплей читает и обнуляет его после шага; наблюдение живёт внутри одного документа — goto сбрасывает счётчик, факты вне шагов прогона (ручной вход, стартовый роутинг загружаемой страницы) пост-шаговому ожиданию не принадлежат (патч ревью 1, finding 2). settle — page.wait_for_load_state(state, timeout=DEFAULT_STEP_TIMEOUT_MS): wait_until-стратегии применяются к текущему документу без навигации. Таймаут settle общий со шагами (одна константа, FR-22/AD-10); срыв settle трактуется как NavigationFailed (страница не достигла критерия) → RunAborted «шаг N». Скрипт observe не ставит DOM-слушателей ввода — синтетика реплея не порождает ложных переходов (усиление AD-4/AD-5).

## Verification

**Commands:**
- `.venv/bin/python -m pytest` -- ожидание: все тесты зелёные, включая интеграцию с реальным Chrome (SPA + polling)
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Результат (2026-11-20):** pytest — **150 passed** (skip нет; все интеграционные
Chrome-тесты исполнились: 3 прежних из истории 2 и 5 новых observe-тестов), mypy
--strict — **0 ошибок в 27 файлах**, ruff — **0 нарушений**. Финальная реверификация
после патчей ревью 1 и матричного дополнения (см. Implementation Notes). Дополнительно
спа-связка examples/spa-demo.html+json прогнана на реальном Chrome (локальный
HTTP-сервер, см. Implementation Notes).

**Manual checks (if no CLI):**
- `examples/spa-demo.json` доступен для ручного прогона через локальный HTTP-сервер (не блокирует AC — интеграционный тест покрывает то же самое)
