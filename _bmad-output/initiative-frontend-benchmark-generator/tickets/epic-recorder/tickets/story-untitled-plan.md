---
title: 'Коалесцированный ввод и маскирование'
type: feature
ticket: '2'
created: '2026-11-20'
status: built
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

**Problem:** Запись перехватывает только клики: ввод текста (type) и нажатия клавиш (keypress) не записываются, а пароли при будущем вводе попали бы в файл открытым текстом; это вводная линия таксономии эпика recorder (R1/R2, маскирование R7/R15, NFR-6).

**Approach:** Тот же конвейер истории 1 (буфер страницы → единственный биндинг → командный цикл): record-скрипт добавляет слушатели фокуса/ввода/клавиатуры и доставляет факты field_focus/field_input/field_end/key немедленно, снимок значения пароля маскируется на странице; чистый core.recorder коалесцирует снимки одного периода фокуса в шаг type по канону схемы v1 (value, одна семантическая цель) и превращает управляющие клавиши Enter/Esc/Tab в отдельные keypress с key дословно; cookies/токены в факты не читаются вовсе.

## Boundaries & Constraints

**Always:** доставка ввода — тем же единственным record-биндингом и буфером (AD-4), немедленным вызовом из слушателя; key — значение KeyboardEvent.key дословно; коалесинг — по границам, наблюдаемым в потоке фактов: конец фокуса, управляющая клавиша Enter/Esc/Tab, новый документ (doc_start/скачок эпохи); value type-шага — последний снимок значения поля до границы; значение input[type=password] заменяется маркером MASKED_VALUE ещё на странице, реальный пароль за пределы браузера не уходит; шаги собирает только core.recorder (страница отдаёт сырые факты, решения — в core); type валиден канону: непустой targets из одной цели, приоритет test-id → label → placeholder; пустое поле или поле без опознаваемой цели шага type не дают; сохранённый файл валиден строгим parse_scenario.

**Never:** не менять models, реплеер, session и cli (канон type/keypress, MASKED_VALUE, транспорт факт-агностичен, enter_text/press_key готовы — история 1 это доказала); не перехватывать select_option/hover/scroll/drag (2.4); не делать navigate-шаги из навигаций (2.3); не читать document.cookie/localStorage и не искать токены — их отсутствие в файле достигается тем, что их значения никогда не становятся фактами; не маскировать по признакам вне input[type=password] (autocomplete/name); без второй вкладки, нативных диалогов, загрузок (2.3/2.7); без стратегии упорядоченных targets (2.5); без правок README (2.6); не менять форматы схемы v1 и публичные формы models/replayer; SIGINT-хендлеры в cli не ставить.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Ввод в два поля | клик по полю A → текст → клик по полю B → текст → клик мимо | click(A), type(A), click(B), type(B); каждый type — полный текст своего периода фокуса | Нет ошибки |
| Enter завершает ввод | текст → Enter (сабмит формы → навигация) | type с текстом, затем отдельный keypress key="Enter"; исход навигации достаётся keypress | Нет ошибки |
| Esc/Tab | текст → Tab (без навигации) | type закрывается, отдельный keypress key="Tab" | Нет ошибки |
| Пароль-поле | ввод секрета в input[type=password] | type со value ровно "__FBG_MASKED__"; секрета в файле нет | Нет ошибки |
| Пустое поле | фокус → blur без ввода | Шага type нет | Нет ошибки |
| Поле без целей | ввод в поле без data-testid/aria-label/label[for]/placeholder | Шаг type не создаётся (нет допустимой цели), значение нигде не сохраняется | Нет ошибки |
| Навигация во время ввода | текст → сразу переход без выхода из поля | Последний снимок значения уже доставлен (немедленная доставка каждого input), type закрывается на doc_start | Нет ошибки |

</frozen-after-approval>

## Code Map

- `src/fbg/platform/injection.py` — `_RECORD_SOURCE` (:91-174): добавить к существующему клику слушатели focusin/focusout/input/keydown; расширить describe(): для полей ввода собрать label[for=id] при отсутствии aria-label и placeholder, НЕ собирать text; field_input несёт снимок value (или MASKED_VALUE при input[type=password]); keydown не-модификаторов — факт key; всё — немедленный вызов биндинга по паттерну клика (:135-147); комментарий «других слушателей нет» (:104-105) заменить.
- `src/fbg/core/recorder/__init__.py` — расширить `collect_steps` (:75-118): факты _FACT_FIELD_FOCUS/_INPUT/_END/_KEY; автомат периода фокуса: field_focus открывает накопление последнего снимка, границы field_end/ключ из {"Enter","Esc","Tab"}/doc_start/epoch_end/скачок эпохи закрывают → Step(TYPE, targets=(цель из дескриптора: test-id→label→placeholder,), value, transition по правилу «исход достаётся последнему открытому шагу»); key Enter/Esc/Tab → Step(KEYPRESS, key дословно, без targets/value); прочие key игнорируются; build_scenario не меняется.
- `src/fbg/models/scenario.py`, `src/fbg/platform/session.py`, `src/fbg/core/replayer/`, `src/fbg/cli/main.py` — НЕ МЕНЯТЬ: правила типов и канон готовы (scenario.py:28,49-50,302-354,486-515), транспорт кладёт любые dict-факты (session.py:532-568,456-489), реплей fill/press_key есть (replayer.py:167-189, session.py:356-380), cli идёт через collect_steps (main.py:269).
- `tests/test_recorder.py` — юниты коалесера по Матрице в стиле _click_fact (:24-32).
- `tests/test_injection_observe.py` — ЗАМЕНИТЬ `test_record_source_listens_click_capture_only` (:135-153): запрет остаётся на mousemove/wheel/scroll/change/submit, keydown/input/focusin/focusout легальны; строковые ассерты новых фактов и маскирования.
- `tests/test_record_chrome.py` — e2e ввода: страница с двумя input и password, печать page.keyboard (образец test_replay_steps.py:418-450), клики мышью между полями; ассерты шагов и отсутствия секрета в файле.
- `tests/test_cli_record.py` — CLI-потоки с новыми фактами (два поля, Enter-граница, пароль) поверх FakeRecordSession (:43-65).
- `tests/conftest.py` — достаточен: simulate_record_batch, FakeKeyboard/FakeLocator.fill для e2e.

## Tasks & Acceptance

**Execution:**
- [x] `src/fbg/platform/injection.py` — факты ввода в record-скрипте -- слушатели focusin/focusout/input/keydown, расширение describe (label[for], placeholder; без text), пароль-маска на странице, немедленная доставка; обновить комментарий инвентаря слушателей.
- [x] `src/fbg/core/recorder/__init__.py` -- коалесер и keypress в collect_steps -- автомат периода фокуса, управляющие клавиши, цели test-id→label→placeholder, transition последнему шагу, UUIDv4.
- [x] `tests/test_recorder.py` -- юниты Матрицы I/O -- два поля, Enter/Esc/Tab, пароль-снимок, пустое поле, поле без целей, навигация во время ввода, уникальность id, roundtrip.
- [x] `tests/test_injection_observe.py` -- заменить click-capture-only тест -- новый инвентарь слушателей и строковые ассерты фактов ввода.
- [x] `tests/test_record_chrome.py` и `tests/test_cli_record.py` -- e2e и CLI-потоки -- живой Chrome: два поля + password, файл без секрета, реплей completed; CLI-матрица строк ввода.

**Acceptance Criteria:**
- Given активная запись, when пользователь печатает в поле и покидает его, then файл содержит один шаг type с полным текстом этого периода фокуса.
- Given ввод завершён Enter, then файл содержит type, затем отдельный keypress с key="Enter" дословно.
- Given ввод в password-поле, then в файле type со value ровно "__FBG_MASKED__", реального значения нет; cookies и токены в файле отсутствуют по построению.
- Given сохранённый файл, when fbg run, then строгий разбор проходит и реплей исполняет type и keypress (пароль вводится маркером дословно).
- Инъекция и сборка соответствуют spine: один биндинг, немедленная доставка, сбор только в core.recorder, id UUIDv4 уникальны.

## Implementation Notes

- Управляющие клавиши сопоставляются по канону `KeyboardEvent.key`: множество
  {"Enter", "Escape", "Tab"} (формулировка «Esc» плана — каноническое имя
  «Escape», современный Chrome иных значений не шлёт); в keypress значение
  кладётся дословно.
- Выявлено на живом Chrome: неявный сабмит формы по Enter Chrome сопровождает
  синтетическим кликом по default-кнопке (факт click с её текстом сразу после
  факта key). Подавление не вводилось: e2e-форма использует input[type=submit]
  без текстовых целей — синтетический клик даёт неопознаваемый факт и
  пропускается существующим правилом «клик без опознаваемой цели шага не даёт».
  На реальных порталах с текстовыми кнопками сабмита такой клик попадёт в файл
  как обычный шаг click (риск гонки при реплее за пределами этой истории).
- Снимок значения, пришедший с новой эпохой документа без нового field_focus,
  шагу не принадлежит: он физически относится к новому документу; период
  закрывается по скачку эпохи с последним доконавигационным снимком.
- Ревью-патчи (2026-11-20): field_input стал самодостаточным — каждый снимок
  несёт дескриптор цели (describe), а core открывает неявный период, когда
  снимок приходит без открытого периода (фокус старше потока: автофокус до
  start, возобновление stop→start, продолжение набора после управляющей
  клавиши — раньше текст молча терялся). Порядок шагов сохранён: close_period
  материализует открытый keypress перед новым type. describe() для полей берёт
  только собственные атрибуты элемента (свой test-id/aria-label/label[for]/
  placeholder); closest к предкам оставлен кликам — fill по обёртке невозможен.
  Продолжение набора после Enter теперь образует новый период (у многострочного
  поля это type с хвостом; реплей fill заменяет содержимое — ограничение
  таксономии v1 задокументировано выше).

## Plan Change Log

## Review Triage Log

Линза: quick (2026-11-20), 4 находки; каждая верифицирована по коду за пределами изменённых строк.

1. **Ввод без предшествующего `field_focus` молча теряется (автофокус до `start`, возобновление stop→start на том же поле)** — вердикт: `medium`, маршрут: patch (применён). Проверено: `cli/main.py:259` сливает все факты до старта («факты до старта в шаги не попадают»), focusin автофокусного поля уходит в этот слив, а `collect_steps` открывает период только по field_focus (`_FACT_FIELD_INPUT` при period=None отбрасывается) и закрывает его на конце потока при stop — продолжение набора без перевода фокуса фактов фокуса не порождает вовсе. Основной поток записи (поле сфокусировано до начала записи) теряет текст silently, вопреки AC1. Фикс: field_input самодостаточен — страница включает в каждый снимок дескриптор цели, core открывает неявный период из дескриптора факта; юниты `test_field_input_without_field_focus_opens_implicit_period` и `test_typing_continuation_after_control_key_forms_new_period`.
2. **`describe()` для полей поднимается к предкам (`closest`) — type может целиться в обёртку, реплей fill падает** — вердикт: `medium`, маршрут: patch (применён). Проверено: `element.closest('[data-testid]')` матчит и предков (стандарт DOM), `_FIELD_TARGET_PRIORITY` выбирает test_id первым → поле без своего test-id внутри контейнера с test-id получает цель-обёртку вместо своего placeholder; `enter_text` делает Playwright `fill`, который по не-инпуту бросает ошибку — сценарий записан, но не реплеится. E2E не ловит: в `_FORM_PAGE` атрибуты стоят на самих input. Фикс: для полей брать только собственные атрибуты элемента (test-id/aria-label/label[for]/placeholder), closest оставить кликам; строковые ассерты обновлены.
3. **Докстринг recorder утверждает «эпоха несёт любой факт», а SPA-факт транспорта приходит без epoch** — вердикт: `low`, маршрут: patch (применён). Проверено: `session.py:529-530` аппендит `{"type": "spa"}` без epoch; `_epoch_of` возвращает None, скачок для SPA-факта не срабатывает — сегодня последствий нет, но инвариант в докстринге ложен. Фикс: переформулировать точно. После патчей тройка зелёная: 351 passed / mypy --strict 0 в 37 файлах / ruff чисто.
4. **README.md:11-12 называет запись будущей возможностью** — вердикт: `low`, отклонено как вне области по интенту. Противоречие реально, но создано историей 1 (не этим диффом), а правка README прямо назначена истории 2.6 замороженными границами плана («Never: …без правок README (2.6)») и breakdown'ом эпика — человеческий интент исключает её из этой истории.

## Design Notes

Коалесинг живёт в core (AD-6 Binds: models, core.recorder, core.replayer), страница отдаёт сырые факты. Значение стримится на каждый input немедленно — обход ненадёжности pagehide-доставки (урок истории 1: CDP не доставляет биндинги из pagehide-обработчиков), поэтому навигация посреди ввода ничего не теряет. Управляющие клавиши — ровно Enter/Esc/Tab (формулировка AD-6/R2); прочие keydown (стрелки, модификаторы) коалесинг не рвут и шагов не дают. Клик внутри того же поля (перестановка курсора) не рвёт коалесинг — периоды фокуса определяют границы; клик даёт обычный шаг click (не подавляем: лишняя работа реплея безвредна, ложное подавление опаснее). Маскирование решается на странице по input.type === 'password' на момент события.

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все зелёные (326 прежних + новые), Chrome-интеграции PASSED или skip без Chrome
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Manual checks (if no CLI):**
- Локальный сайт с формой логин/пароль: `xvfb-run fbg record …`, start → ввести логин, Tab, пароль, Enter → save → quit; файл: type(логин), keypress(Tab), type("__FBG_MASKED__"), keypress(Enter); секрета в файле нет; затем `fbg run` на том же сайте: прогон completed, пароль заполнен маркером.
