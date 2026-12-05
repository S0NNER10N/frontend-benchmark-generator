---
title: 'Параметризация размера окна браузера: ключи window_width/window_height, дефолт 1920×900'
type: feature
ticket: '23'
created: '2026-12-05'
status: done
baseline_revision: '98eeb52923c7fad675655a78afdbfbf2ff0af7a5'
route: full
route_source: auto
risk: low
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context: []
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Размер окна записи зашит константой 1280×800 (cli/main.py:78); настраиваемого ключа нет. Под Xvfb с экраном 640×480 окно не помещается, пока разрешение не поднять аргументами.

**Approach:** Два целых ключа `fbg.toml` `window_width`/`window_height` (≥1, по умолчанию 1920×900) задают окно записи и сохраняемый viewport сценария; прогон продолжает открывать окно по `viewport` самого сценария. Пара задаётся вместе или не задаётся вовсе; невалидные значения отвергаются до старта браузера. README: таблица конфигурации, раздел записи и пример Xvfb согласуются.

**Решения владельца по OQ (2026-12-05):** (1) ключ действует только на запись; прогон всегда берёт viewport сценария — AC3 как написан; (2) формат — два целых ключа window_width/window_height только в fbg.toml, без CLI-флага.

**Решение владельца (2026-12-05, пересмотр дефолта):** дефолт 1920×900 вместо 1920×1200 — оптимален под монитор 1920×1080: viewport — область содержимого страницы, внешнее окно Chromium добавляет ~100 px панелей, ОС ~48 px панели задач; 1920×900 помещается с запасом. Значение в рабочем fbg.toml владельца приведено к 1920×900; пример Xvfb — 1920x1080x24.

## Boundaries & Constraints

**Always:** дефолты в одной точке config.py (AD-10); валидация строгая по образцу _read_int (bool/float не проходят); отказ до браузера с пояснением ожидаемых значений; окно записи и viewport сохраняемого сценария — одно значение; тройка pytest / mypy --strict / ruff зелёная.

**Never:** не расширять схему сценария (viewport остаётся обязательным полем корня); не вводить headless; не менять источник viewport прогона (scenario.viewport); не менять прочие ключи и их дефолты; ранее записанные сценарии открываются со своим viewport; CLI-флага размера нет.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|---------------|----------------------------|----------------|
| Ключи заданы | window_width=1600, window_height=900, record | окно 1600×900; сценарий сохраняет viewport 1600×900 | Нет |
| Ключей нет | record | окно 1920×900; viewport сценария 1920×900 | Нет |
| Прогон | сценарий с любым viewport, ключи любые/отсутствуют | окно прогона = viewport сценария; ключ не влияет | Нет |
| Невалидное значение | дробное, 0, отрицательное, bool | ConfigError с именем ключа и ожиданием до браузера | Отказ конфигурации |
| Одна из пары | задан только width или только height | ConfigError «задавайте оба ключа пары» до браузера | Отказ конфигурации |
| Неизвестный ключ | как прежде | отказ со списком имён | Отказ конфигурации |

</frozen-after-approval>

## Code Map

- `src/fbg/cli/config.py` -- DEFAULT_WINDOW_WIDTH=1920 / DEFAULT_WINDOW_HEIGHT=900; поля window_width/window_height в Config; оба ключа в _KNOWN_KEYS; чтение парой: presence-проверка (ровно один из пары → ConfigError), значения через _read_int(minimum=1).
- `src/fbg/cli/main.py` -- _RECORD_VIEWPORT (:78) удаляется; _record строит Viewport из config и передаёт в session.open (:427) и в _record_loop (новый параметр viewport) для build_scenario (:605); прогон (:346) не трогается.
- `tests/test_cli_config.py` -- пины: дефолт 1920×1200, валидная пара, каждое невалидное значение (float/0/−1/bool), одна из пары; равенство Config (:123) дополняется полями.
- `tests/test_cli_record.py` -- пины viewport записи (:256) и сценария (:308) переезжают на 1920×1200 осознанно (смена дефолта); новый пин TOML→окно по образцу test_css_path_limits_flow_from_toml_to_session_open (:888).
- `README.md` -- таблица «Конфигурация» (:109): две строки; раздел записи (:283): 1920×1200 и ключ; Xvfb (:472): пример `-screen 0 1920x1200x24` и ключ как способ подогнать окно.
- `src/fbg/core/*`, `platform/*`, схема, отчёт -- БЕЗ правок.

## Tasks & Acceptance

**Execution:**
- [x] `src/fbg/cli/config.py` -- ключи, дефолты, парная валидация.
- [x] `src/fbg/cli/main.py` -- окно записи из config, единое значение в session.open и build_scenario.
- [x] `tests/test_cli_config.py`, `tests/test_cli_record.py` -- пины Матрицы и потока TOML→окно.
- [x] `README.md` -- конфигурация, запись, Xvfb.
- [x] Тройка и полный pytest; diff — только перечисленные файлы.

**Acceptance Criteria:**
- Given конфигурация с парой ключей / без ключей, when record, then окно и viewport сценария равны заданным / 1920×900 (Матрица).
- Given сценарий с сохранённым viewport, when run с любыми ключами, then окно прогона — viewport сценария.
- Given тройка и полный набор, when прогнаны, then 0 ошибок; прежние пины зелёные кроме осознанного переезда дефолта.

## Implementation Notes

- 2026-12-05: реализовано сабагентом по плану. config.py (+30: дефолты, поля, _KNOWN_KEYS, _reject_lone_window_key до чтения значений), cli/main.py (_RECORD_VIEWPORT удалён, единый viewport из config в session.open и _record_loop), тесты (+145: дефолты, пара, 8 невалидных форм, одна из пары, run-окно из сценария, TOML→окно поток, отказ до сессии), README (таблица, запись, Xvfb 1920x1200x24).
- Отступление от Code Map (механическое, оправдано): tests/test_record_chrome.py:1022 вызывает _record_loop напрямую — новый обязательный параметр viewport передан дословно прежним дефолтом Viewport(1280, 800); поведение теста не изменилось, иначе mypy strict недостижим.
- Верификация соло: pytest tests/test_cli_config.py tests/test_cli_record.py — 132 passed; mypy --strict — 0 (48 файлов); ruff — 0; полный набор — 750 passed in 218.48s. Аудит Матрицы: 52 поимённых пина (строки 1–6) исполнены и зелёные.
- 2026-12-05, пересмотр дефолта владельцем: 1920×1200 → 1920×900 (монитор 1920×1080). Правки: config.py (дефолт + комментарий), fbg.toml владельца (window_height 900, список ключей в шапке), пины дефолта в test_cli_config.py/test_cli_record.py, README (таблица, запись, Xvfb 1920x1080x24), лист тикета 23 (title/AC2). Frozen-блок обновлён по прямому решению владельца (human renegotiation).

## Plan Change Log

## Review Triage Log

- 2026-12-05, quick pass 1: находок нет. Линза проверила дифф против плана и кода: строгая валидация пары до браузера, единая точка дефолтов (AD-10), один Viewport в окно и сценарий, прогон не тронут, все строки Матрицы покрыты пинами, README согласован в трёх местах, отступление по chrome-тесту задокументировано. ✅ Clean review.

## Design Notes

Парная presence-проверка до чтения значений: «ровно один из пары» — отдельный класс отказа, который _read_int с дефолтом не различает (молча подставил бы дефолт второго). Дефолт 1920×900 меняет абсолютные тайминги будущих записей — сравнение отчётов при разных размерах окна некорректно (note тикета); README называет это явно. Высота 900 выбрана под монитор 1920×1080: viewport — область содержимого (Playwright new_context), внешнее окно добавляет панели браузера (~100 px) и панели задач ОС (~48 px).

## Verification

**Commands:**
- `uv run pytest -q tests/test_cli_config.py tests/test_cli_record.py` -- ожидание: зелёные с новыми пинами.
- `uv run mypy --strict src tests` -- ожидание: 0 ошибок.
- `uv run ruff check .` -- ожидание: 0 нарушений.
- `uv run pytest -q` -- ожидание: весь набор зелёный.
