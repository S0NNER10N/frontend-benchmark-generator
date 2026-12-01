---
title: 'Сброс _wall_ms в начале run(): свойство overhead не наследует стену прошлого прогона'
type: bugfix
ticket: '11'
created: '2026-12-01'
status: built
baseline_revision: 'ac379b25f03d296423130b7afdc274bf956d6d7c'
route: oneshot
route_source: auto
risk: medium
review: none
review_source: auto
lenses_ran: []
review_loop_iteration: 0
context: []
---

## Intent

Закрыть хвост deferred-work (запись refactor-sweep): блок сброса `run()` не сбрасывает `_wall_ms`, и публичное свойство `inter_iteration_overhead_ms` при чтении во время повторного прогона возвращает стену прошлого прогона минус итерации нового.

## Investigation & Evidence

- ОТЧЁТ не наследует стену (гипотеза листа в этой части опровергнута): все исходы строят отчёт через `_build_report`, который перезаписывает `_wall_ms = _elapsed_ms(started)` (runner.py:246) до публикации; `_elapsed_ms(None)=0` (:361) покрывает abort в прогреве. Эмпирика: run1 completed wall=0.2 → run2 failed wall=0.1, overhead=0.0.
- СВОЙСТВО во время прогона — реальный low-дефект инварианта: `run()` сбрасывает `_iteration_ms`/`_partial_wall_ms` (:151–158), но не `_wall_ms`; чтение `inter_iteration_overhead_ms` в observer-колбэке `on_abort` второго прогона даёт стену run1 (итерации уже сброшены). Докстрин свойства обещает «0.0 до прогона».
- Фикс: `self._wall_ms = 0.0` в блоке сброса (симметрия с соседними полями); пин — observer читает свойство в on_abort второго прогона, ожидание 0.0.

## Verification

- `uv run pytest -q tests/test_runner_iterations.py` -- ожидание: 17 прежних + новый пин зелёные.
- `uv run mypy --strict src tests` и `uv run ruff check .` -- ожидание: 0.
