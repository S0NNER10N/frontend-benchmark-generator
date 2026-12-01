---
title: 'Именованная константа окна сворачивания быстрых кликов (500 мс)'
type: chore
ticket: '21'
created: '2026-12-01'
status: built
baseline_revision: 'ac379b25f03d296423130b7afdc274bf956d6d7c'
route: oneshot
route_source: auto
risk: low
review: none
review_source: auto
lenses_ran: []
review_loop_iteration: 0
context: []
---

## Intent

Чистка с code review рефакторинга 2026-12-01: окно 500 мс живёт безымянным литералом в трёх местах collector.py (_is_fast_nested_click и две ветки discard_constituent_clicks). Извлечь именованную модульную константу — единая точка чтения; поведение не меняется.

## Change

- `_FAST_CLICK_WINDOW_MS: Final[int] = 500` рядом с _HOVER_STOP_MS; три литерала заменены; docstring хелпера ссылается на константу.
- Пины сворачивания и dblclick-составляющих — без правок (поведение то же).

## Verification

- `uv run pytest -q tests/test_recorder.py` -- ожидание: 144 зелёных без правок.
- `uv run mypy --strict src tests`, `uv run ruff check .` -- ожидание: 0.
