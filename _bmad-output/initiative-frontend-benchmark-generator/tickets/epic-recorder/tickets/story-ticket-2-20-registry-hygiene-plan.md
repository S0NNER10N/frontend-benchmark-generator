---
title: 'Гигиена реестра тикета 2.20: синхронизация записи toml и датировка hitl в Notes'
type: chore
ticket: '22'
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

Документационная гигиена с code review 2026-12-01: (а) description записи id=20 в tickets.toml эпика называет открытым вопрос, закрытый AC1 листа; (б) Notes листа содержат устаревшую статусную строку и не фиксируют пройденный hitl владельца.

## Change

- tickets.toml id=20: открытые вопросы заменены решёнными формулировками (окно 500 мс — план; цели пережившего шага — AC1).
- Notes листа: статусная строка обновлена до shipped (d63c887 → PR #6 → master ac379b2); добавлена датированная заметка hitl 2026-12-01 (перезапись editable-simple + прогон + отчёт — ок) и отметка done.
- Поля id/type/title/after/hitl листа и записи не меняются.

## Verification

- `uv run tickets.py status epic-recorder` -- ожидание: без drift/problems; запись и лист согласованы.
- Визуально: description записи без решённых открытых вопросов; Notes с датированным hitl.
