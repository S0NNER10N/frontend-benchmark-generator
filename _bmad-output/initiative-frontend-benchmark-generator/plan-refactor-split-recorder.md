---
title: 'Разбиение core.recorder на специализированные модули'
type: refactor
ticket: ''
created: '2026-11-30'
status: in-progress
baseline_revision: 'dd4cb36a765ad0416a41492f810afe99470d42c0'
route: full
route_source: auto
risk: medium
review: ''
review_source: ''
lenses_ran: []
review_loop_iteration: 0
context: []
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** `src/fbg/core/recorder/__init__.py` занимает 1327 строк и совмещает контракт фактов, разбор целей, состояние и автомат записи, а также сборку `Scenario`. Это затрудняет навигацию и стирает границы ответственности.

**Approach:** Механически распределить код по специализированным модулям внутри `src/fbg/core/recorder/`, оставив `__init__.py` точкой входа с реэкспортами. Поведение и формат данных не меняются.

## Boundaries & Constraints

**Always:** изменять только `src/fbg/core/recorder/` и этот план; каждый объект определять один раз, а прежние пути импорта сохранять прямыми реэкспортами; сохранить имена и сигнатуры `FACT_*`, `CollectionResult`, `RecorderError`, `collect_steps`, `collect_result`, `build_scenario` и используемых тестами `_HOVER_STOP_MS`, `_stable_text_prefix`, `_targets_of`; внутренние модули импортируют друг друга напрямую, не через package facade; перенести сопутствующую документацию и обновить ставшие неверными упоминания «в этом модуле».

**Never:** не менять алгоритмы `_classify`, приоритеты целей, модели, CLI, platform/injection и тестовые ожидания; не добавлять функции-обёртки, дубли классов/исключений, зависимости или `__all__`; не разделять замыкания `_classify`; не исправлять сопутствующие дефекты.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|---------------|----------------------------|----------------|
| Импорт пакета | Прежний `from fbg.core.recorder import ...` | Доступен тот же объект с прежней сигнатурой | Без ошибок импорта |
| Поток записи | Существующие факты и `stream_from_open` | Те же шаги, порядок, `orphan_spa`, `editor_targets`, длительности | Прежний пропуск битых фактов |
| Сборка сценария | Путь, viewport, шаги, editor targets | Тот же `Scenario` и истории редакторов | Тот же `RecorderError` и текст для пустых шагов/неверного пути |
| Цели шага | Дескрипторы field/click/hover/select | Идентичные `Target`, приоритет и dedup | Прежняя обработка невалидных значений |

</frozen-after-approval>

## Code Map

- `src/fbg/core/recorder/__init__.py` — текущий монолит; станет кратким facade с реэкспортами.
- `src/fbg/core/recorder/facts.py` (новый) — `_FACT_*`, публичные `FACT_*`, наборы типов, `_CONTROL_KEYS`; чистые `_epoch_of`, `_fact_time_of`, `_wheel_event_of`, `_valid_wheel_delta`, `_drag_coords_of`, `_utf8_clean`, `_fact_str`.
- `src/fbg/core/recorder/state.py` (новый) — `_fresh_step`, `_PendingStep`, `_FocusPeriod`, `CollectionResult`.
- `src/fbg/core/recorder/targets.py` (новый) — `_TargetPriority`, планы field/select, текстовые константы и хелперы, `_targets_of`, `_stable_text_prefix`, `_interaction_targets`; использует `facts.py`.
- `src/fbg/core/recorder/collector.py` (новый) — `_HOVER_STOP_MS`, `collect_steps`, `collect_result`, `_classify` целиком; зависит от `facts.py`, `state.py`, `targets.py` и моделей.
- `src/fbg/core/recorder/scenario.py` (новый) — `RecorderError`, `build_scenario`; не зависит от collector.
- `tests/test_recorder.py`, `tests/test_record_chrome.py`, `src/fbg/cli/main.py` — потребители facade; импорты остаются без правок. CLI передаёт `editor_targets` из результата в `build_scenario`.

## Tasks & Acceptance

**Execution:**
- [x] `facts.py`, `state.py`, `targets.py` — вынести константы, чистые разборы, состояние и target-стратегии без переписывания тел — установить однонаправленные зависимости.
- [x] `scenario.py` — вынести ошибку и сборку `Scenario` — отделить финальную модель от автомата.
- [x] `collector.py` — перенести `_classify` со всеми замыканиями и обёртками — сохранить совместное состояние и хронологию.
- [x] `__init__.py` — оставить документацию и прямые реэкспорты — сохранить единую точку входа без дублей.
- [x] Прогнать проверки и сверить diff на предмет только перемещений, импортов и документации.

**Acceptance Criteria:**
- Given прежние импорты из `fbg.core.recorder`, when пакет загружен, then все имена доступны и ссылаются на определения из новых модулей.
- Given существующие тесты recorder/record CLI, when они выполняются без изменений, then все результаты зелёные.
- Given итоговый diff, when он просмотрен, then нет алгоритмических правок, повторных определений и зависимостей внутренних модулей от facade.
- Given полный набор проверок, when он запущен, then pytest, mypy strict и ruff завершаются без ошибок.

## Implementation Notes

- 2026-11-30: перенос завершён. Все 54 символа монолита определены ровно один раз в новых модулях; AST-сверка с `HEAD:__init__.py` — тела идентичны (без алгоритмических правок, дублей и потерь). Документация facade отличается единственной заменой «в этом модуле» → «в этом пакете».
- Реэкспорты facade — явные алиасы (`import X as X`): mypy strict (`no_implicit_reexport`) и ruff F401 без `__all__` (запрещён планом). Потребители (tests, cli) не правились; тесты модуль не патчат, поэтому прямые реэкспорты безопасны.
- Зависимости подтверждены: `collector → facts/state/targets`, `targets → facts`; `scenario`, `state` самостоятельны; внутренних импортов facade нет.
- Проверки: `ruff check .` — 0 нарушений (одна автоправка сортировки импортов collector.py); `mypy --strict src tests` — 0 ошибок (48 файлов); `pytest tests/test_recorder.py tests/test_record_chrome.py tests/test_cli_record.py` — 213 passed; полный `pytest -q` — 710 passed.

## Plan Change Log

## Review Triage Log

## Design Notes

Зависимости направлены так: `collector → facts/state/targets`, `targets → facts`; `scenario` и `state` самостоятельны. `_classify` остаётся единой единицей, поскольку его замыкания совместно владеют pending/focus/hover/scroll/editor-состоянием. Дальнейшая декомпозиция автомата — отдельная задача, не необходимая для устранения монолитного `__init__.py`.

## Verification

**Commands:**
- `uv run pytest -q tests/test_recorder.py tests/test_record_chrome.py tests/test_cli_record.py` — ожидание: исходные 213 тестов зелёные.
- `uv run mypy --strict src tests` — ожидание: 0 ошибок.
- `uv run ruff check .` — ожидание: 0 нарушений.
- `uv run pytest -q` — ожидание: весь набор зелёный.

**Manual checks:**
- Все исходные символы перемещены один раз; facade содержит только документацию и реэкспорты; потребители и тестовые ожидания не изменены.
