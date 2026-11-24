---
title: 'README, пользовательская установка и Xvfb'
type: chore
ticket: '9'
created: '2026-11-20'
status: done
baseline_revision: 'NO_VCS'
route: full
route_source: auto
risk: low
review: quick
review_source: pinned
lenses_ran: [quick]
context:
  - _bmad-output/initiative-frontend-benchmark-generator/architecture-frontend-benchmark-generator/architecture-frontend-benchmark-generator.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** У инструмента нет README: инженер не может поставить fbg с нуля одной командой пользовательским путём (не dev-установкой) и не знает, как запустить прогон на Linux-машине без дисплея (R10/R15 эпика; PRD NFR-1 — Xvfb документируется; NFR-4 — установка одной командой, инструкция в README).

**Approach:** Написать README.md в корне репозитория: требования, установка пользователя в venv одной командой `pip install .`, быстрый старт (конфиг, сценарий, запуск, интерактивное подтверждение входа), состав отчёта, раздел запуска под Xvfb; закрепить README в метаданных пакета (pyproject `readme`). Установку проверить в свежем venv демо-прогоном против локальной страницы.

## Boundaries & Constraints

**Always:** README на русском; путь установки — пользовательский: чистый venv + `pip install .` из исходников (PEP 668 Linux-дистрибутивов); Playwright фиксирован pyproject (1.65.2), скачивание браузеров Playwright не выполняется и не документируется — браузер системный через `channel="chrome"`; Python ≥ 3.11; таблица ключей конфигурации совпадает с `cli/config.py` дословно (7 ключей с дефолтами); честная оговорка про вход: подтверждение — интерактивное в консоли, окно браузера видимо (под Xvfb — виртуальный дисплей: локальная страница для демо работает, портал с ручным логином требует реального дисплея/VNC); коды возврата CLI названы верно (0 — completed, 1 — failed/cancelled, 2 — ошибки конфигурации/аргументов); mypy --strict, ruff и pytest остаются зелёными.

**Never:** Изменения кода служб, CLI-поверхности или контрактов; dev-установка (`-e .`, `[dev]`) как основной путь в README; headless-прогон как рекомендованный режим инструмента (FR-14: видимое окно; Xvfb — способ получить дисплей на бездисплейной машине, не отказ от окна); несуществующие возможности (запись сценариев — epic-recorder, сравнение прогонов и хранение истории — вне v1); точечная фиксация версии браузера в README; правки тестов/исходников; новые файлы кроме README.md.

## Tasks & Acceptance

**Execution:**
- [ ] `README.md` -- полный пользовательский README: назначение, требования, установка одной командой, проверка (`fbg --version`), быстрый старт с `examples/demo.json`, таблица 7 ключей конфигурации, структура JSON-сценария (ссылка на схему v1), состав отчёта (JSON-поля кратко + stdout), раздел «Запуск без дисплея (Xvfb)» с командой `xvfb-run`, краткие неполадки (Chrome не найден, цель не найдена за таймаут) -- R10/R15, NFR-1, NFR-4
- [ ] `pyproject.toml` -- поле `readme = "README.md"` в `[project]` -- README попадает в метаданные пакета и PKG-INFO

**Acceptance Criteria:**
- Given свежий venv, when `pip install .`, then `fbg --version` печатает версию без dev-зависимостей; given демо против локальной страницы (http.server + navigate-сценарий), when `fbg run` с подтверждением входа, then outcome completed и отчёт-файл создан.
- Given README, when читать раздел Xvfb, then есть исполняемая команда запуска (xvfb-run) и честная оговорка о ручном входе; команда воспроизводится на этой машине.
- Given README, when сверять таблицу ключей с `cli/config.py`, then расхождений нет (имена, типы, дефолты).
- Given `pytest`, `mypy --strict src tests`, `ruff check .`, then все зелёные (README и readme-поле ничего не ломают).

</frozen-after-approval>

## Code Map

- `pyproject.toml` -- setuptools build-backend; `[project]`: name fbg, version 0.1.0, requires-python >=3.11, dependencies playwright==1.65.2, dev-экстра (нижние границы, комментарий «точная фиксация установки — история 9»), entry point `fbg = "fbg.cli.main:main"`; packages.find where=["src"] -- добавить только `readme`
- `examples/demo.json` -- валидный сценарий 2×navigate (start_path `/main`, переходы `/main` → `/about`) -- пример быстрого старта
- `src/fbg/cli/config.py` -- источник таблицы ключей: portal_url (обязательный, абсолютный http(s) с хостом), wait_strategy (load|networkidle|domcontentloaded, дефолт load), repeat (целое ≥1, дефолт 1), warmup (≥0, дефолт 0), report_path (дефолт fbg-report.json), step_delay_budget_ms (дефолт 30), portal_profile (непустая строка дословно, дефолт "unspecified")
- `src/fbg/cli/main.py` -- поток `fbg run <сценарий> [--repeat N] [--report P]`: окно на portal_url, интерактивное подтверждение входа через input(), прогон, запись отчёта; возвраты: 0 completed / 1 failed-cancelled / 2 config-args
- `src/fbg/platform/session.py` -- `launch(channel="chrome", headless=False)`: обязателен системный Google Chrome, скачивание браузеров Playwright не нужно (CDN контура недоступен)
- `src/fbg/models/report.py` + `src/fbg/core/reporting/render.py` -- состав отчёта для раздела README: report_version=1, wall_time_ms, started_at, outcome+reason, aborted_iterations, iterations, step_aggregates, env_profile; stdout-рендер отдельный
- `_bmad-output/.../tickets/epic-benchmark-run/schema-v1.md` -- внутренние формы схемы v1 (id UUIDv4, targets[] {kind,value}, MASKED_VALUE) -- на что ссылаться при описании сценария

## Design Notes

Версия браузера: эпик R15 упоминает Chromium 159.0.8154.6, но инструмент работает с системным Chrome через `channel="chrome"` (история 1: скачивание браузеров не нужно), а на машине разработки стоит Google Chrome 153.0.8010.36. README не фиксирует точечную версию: требование — «свежий системный Google Chrome (или эквивалентный Chromium)»; фиксированные точки — Python ≥ 3.11 и Playwright 1.65.2. «Одна команда установки» читается как одна команда установки пакета (`pip install .`); создание venv — единственная оговорка PEP 668, оформлена копируемым блоком из двух строк. I/O-матрица отсутствует: дока не имеют исполнимых сценариев ввода-вывода; edge cases проверки установки — в Verification.

Механика verify на этой машине (уроки истории 1): shebang-скрипты из /tmp не исполняются — установленный fbg вызывать как `<venv>/bin/python <venv>/bin/fbg ...`; Xvfb и xvfb-run установлены (/usr/bin), системный Chrome 153.0.8010.36, pypi.org доступен. Локальная страница для демо-прогона создаётся во временном каталоге (index/main/about.html + `python3 -m http.server`), `portal_url=http://127.0.0.1:<порт>/`; подтверждение входа — Enter в stdin; запуск под `xvfb-run -a`.

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все зелёные
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений
- Чистая установка: `rm -rf /tmp/fbg-fresh && python3 -m venv /tmp/fbg-fresh && /tmp/fbg-fresh/bin/pip install "$PWD"` -- ожидание: успех; `"/tmp/fbg-fresh/bin/python" "/tmp/fbg-fresh/bin/fbg" --version` -- печатает 0.1.0
- Демо-прогон в чистом окружении: временный сайт + http.server, fbg.toml с portal_url=http://127.0.0.1:<порт>/, сценарий 2×navigate, `xvfb-run -a /tmp/fbg-fresh/bin/python /tmp/fbg-fresh/bin/fbg run scenario.json --repeat 1` (Enter на подтверждение входа) -- ожидание: Исход: completed, отчёт-файл создан; способ запуска совпадает с Xvfb-разделом README

## Review Triage Log

Quick-линза 2026-11-20: 2 находки (medium 1, low 1) до триажа; вердикты — high 0, medium 0, low 1, false 1, maybe-false 0.

| # | Находка | Вердикт | Маршрут | Доказательство |
| --- | --- | --- | --- | --- |
| 1 | src/fbg.egg-info/ — «артефакты сборки попали в диф, PKG-INFO перезаписан позже README» (medium) | false | -- | egg-info присутствует уже в диффе истории 7 (/tmp/fbg-story7.diff:3196, :3220) — существовал до истории 9 при baseline NO_VCS; новых файлов реализатор не добавлял (сверка с историей 7: NEW = только README.md); обновление PKG-INFO/SOURCES.txt — следствие поля `readme` и требование самого AC («README попадает в метаданные пакета и PKG-INFO»). Отсутствие .gitignore — доменное условие дерева вне скоупа истории (новые файлы запрещены планом) |
| 2 | README.md:20 обещает «(или эквивалентный Chromium)», но `channel="chrome"` подхватывает только брендированный Google Chrome; строка 200 корректна (low) | low | patch | README.md:20 против src/fbg/platform/session.py (`chromium.launch(channel="chrome", ...)`) — подтверждено. Патч оркестратором: ячейка переписана («свежий системный Google Chrome ... только брендированный Google Chrome, чистый Chromium каналом не подхватывается»). Пост-патч: тройка зелёная (259 passed / mypy --strict 0 в 32 файлах / ruff clean), чистая установка пересобрала PKG-INFO (grep-синхронность README:PKG-INFO = 1:1), диф пересобран (/tmp/fbg-story9.diff, 7888 строк, патченная формулировка в обеих копиях) |
