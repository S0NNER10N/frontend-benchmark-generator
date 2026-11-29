---
title: 'Pretty performance report builder'
type: feature
ticket: ''
created: '2026-11-29'
status: built
baseline_revision: '3a295f71f47a0798fc79f9ead3b0f74fb7188982'
route: full
route_source: auto
risk: medium
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context: []
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** JSON содержит измерения, но неудобен человеку; stdout показывает только итог и три безымянных шага. Нужен читаемый отчёт о производительности сценария по сохранённым итерациям.

**Approach:** Добавить HTML-рендер `ReportV1`: сводку, итерации, детали шагов и опциональные подписи сценария. Прогон, JSON и stdout не менять.

**Decision: 2026-11-29:** offline-команда `fbg report <report.json> [--scenario <scenario.json>] [--output <path.html>]` создаёт самодостаточный HTML; default output — `<report-stem>.html`. Без опционального сценария используются номер/тип шага.

## Boundaries & Constraints

**Always:** Использовать `parse_report()`/`parse_scenario()`; сохранять смысл метрик и явно показывать исход, причину, неполные/отсутствующие данные. Не выводить input values, editor history, cookie/token или dialog messages; экранировать динамический HTML. Работать без портала, входа, TOML, браузера и новых зависимостей; исходники не изменять.

**Never:** Не менять runner/replayer, models/serialization, `render_stdout()`, `run`/`record`; не читать метрики из `.log`; не выдумывать iteration statuses или metadata; не сравнивать прогоны/регрессии.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Completed + scenario | Несколько итераций, semantic/CSS targets | Сводка, итерации, агрегаты и раскрываемые step details с observations | Mismatch номера/типа — отказ без нового HTML |
| Без scenario, v1/nullable fields | Номера/типы; comparison может отсутствовать | Generic labels; отсутствующее обозначено, не ноль | Канонические validation errors |
| Failed/cancelled/empty | Причина/aborted count, возможно пустые списки | Только фактические данные, без fabricated statuses | Частичный отчёт разрешён |
| Labels/HTML | Semantic target или CSS fallback; Cyrillic/`<>&"` | Безопасные подписи без edit values; длинный CSS не ломает layout | Ошибки scenario не скрывать |
| Invalid I/O | Невалидный вход, mismatch, недоступный выход | Источники неизменны; частичный HTML не считается успехом | stderr, код 2 |

</frozen-after-approval>

## Code Map

- `src/fbg/core/reporting/render.py:21-59` -- не менять; новый renderer/writer — `pretty.py`.
- `src/fbg/models/report.py:123-214,281-346` -- DTO/parser v1/v2 и готовые aggregates; step p95 не пересчитывать.
- `src/fbg/models/scenario.py` -- связь `Scenario.steps` по 1-based `step_number` с проверкой типа; semantic targets приоритетнее CSS; не читать edit values.
- `src/fbg/cli/main.py:191-237,601-620` -- subparser, `_pretty_report()`, dispatch; существующие validation/OSError handlers дают код 2. Config/browser не вызывать.
- `src/fbg/core/benchmark/runner.py:228-358` -- справочно: partial reports и p95; не менять.
- `tests/test_report_contract.py:548-625`, `tests/test_cli_config.py` -- старые pins/conventions; `README.md:358-405,423-440` — документация. Schema docs не трогать.

## Tasks & Acceptance

**Execution:**
- [ ] `src/fbg/core/reporting/pretty.py` -- `render_pretty_report(report, scenario=None)` и writer: сводка, iteration stats/table, comparison, ranked aggregates, `<details>` с фактическими intervals, labels, units, escaping, parent dirs.
- [ ] `src/fbg/cli/main.py` -- `report` subcommand, canonical loading, output path, печать результата, validation mismatch; без config/browser.
- [ ] `tests/test_pretty_report.py` -- матрица, iteration stats, ordering, labels, escaping, secrets, v1/v2, empty/partial, UTF-8 writer.
- [ ] `tests/test_cli_pretty_report.py` -- offline/default path, errors/exit codes, no BrowserSession, byte-identical источник.
- [ ] `README.md` -- команда, содержимое, optional scenario, метрики/ограничения.

**Acceptance Criteria:**
- Given реальные входы, when выполнен `fbg report fbg-report-scenario-editable-simple.json --scenario hitl-scenario-editable-simple.json`, then без браузера создан HTML: 7 итераций, wall total 824470.1 мс, iteration min/median/max 109842.2/115901.1/132219.1 мс; шаги 6, 117, 138 лидируют по медиане; детали итераций раскрываются.
- Given failed/cancelled/v1/без scenario, when построен HTML, then только доступные данные и generic labels, без fabricated statuses или нулей вместо `null`.
- Given mismatch/HTML-special text/I/O failure, when команда выполняется, then понятная ошибка, код 2, escaped text, неизменный источник.
- Given существующие `run`/`record`/JSON, when выполнены проверки, then поведение не изменилось, тесты/mypy/ruff зелёные.

## Implementation Notes

## Plan Change Log

## Review Triage Log

| Finding | Verdict | Evidence | Route |
| --- | --- | --- | --- |
| `src/fbg/cli/main.py` — output, являющийся hard link входа, проходит проверку `resolve()` и перезаписывает источник. | high | Воспроизведено на временных копиях отдельно для report и scenario: команда вернула 0, а входной JSON начался с `<!doctype html>`. Это необратимо нарушает сохранность источников. | patch — перед записью сравнить file identity существующего output с каждым входом. |
| `src/fbg/cli/main.py` / `src/fbg/core/reporting/pretty.py` — допустимый parser'ом escaped lone surrogate вызывает необработанный `UnicodeEncodeError`. | medium | `_read_reason()` принимает любую строку; временный JSON с `"\\ud800"` прошёл parsing, но запись HTML выбросила `UnicodeEncodeError`, не пойманный существующими handlers. Требуется stderr и код 2 вместо traceback. | patch — отнести `UnicodeError` к существующему файловому error handling. |
| `README.md` — новая таблица кодов возврата не описывает `record`. | low | `record` возвращает 0 на `quit` и 1 на EOF/Ctrl+C (`src/fbg/cli/main.py`), а прежний раздел записи это документирует; изменённая таблица теперь неполна. | patch — прямо восстановить оба случая в таблице. |

## Design Notes

Главная метрика — корневой `wall_time_ms`; iteration stats — из `wall_ms`, p95 nearest-rank `ceil(0.95*n)-1`; inter-iteration overhead отдельно. Delta = replay − recording: отрицательная быстрее; `page_overrun_ms` — только превышение readiness над baseline.

HTML статический, `<details>` без JS/assets; `.log` не источник метрик.

## Verification

**Commands:**
- `.venv/Scripts/python.exe -m pytest -q tests/test_pretty_report.py tests/test_cli_pretty_report.py tests/test_report_contract.py tests/test_cli_config.py` -- focused и старые pins зелёные.
- `.venv/Scripts/python.exe -m pytest -q` -- весь suite зелёный.
- `.venv/Scripts/python.exe -m mypy --strict src tests` и `.venv/Scripts/python.exe -m ruff check .` -- нет замечаний.
- `git diff --check` -- нет whitespace-ошибок.
- Реальный `fbg report` на поставленных JSON -- HTML создан офлайн, числа/подписи/раскрытие проверены, входы byte-identical.
