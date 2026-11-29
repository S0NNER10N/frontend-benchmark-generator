"""Самодостаточный HTML-рендер сохранённого отчёта без браузера и сети."""

from __future__ import annotations

import html
import math
import statistics
from pathlib import Path

from fbg.models.errors import ReportValidationError
from fbg.models.report import IterationReport, ReportV1
from fbg.models.scenario import Scenario, Step, TargetKind

_MISSING = '<span class="missing">нет данных</span>'

_STYLE = """
:root { color-scheme: light; font-family: system-ui, -apple-system, sans-serif; }
* { box-sizing: border-box; }
body { margin: 0; background: #f4f6f8; color: #17202a; line-height: 1.45; }
main { width: min(1440px, calc(100% - 2rem)); margin: 2rem auto; }
h1 { margin-bottom: .35rem; }
h2 { margin-top: 0; }
section, details.iteration {
  margin: 1rem 0; padding: 1rem; background: #fff; border: 1px solid #d9e0e7;
  border-radius: .6rem;
}
.summary { color: #4b5563; margin-top: 0; }
dl { display: grid; grid-template-columns: minmax(12rem, 1fr) 2fr; gap: .45rem 1rem; }
dt { font-weight: 600; }
dd { margin: 0; overflow-wrap: anywhere; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
caption { margin-bottom: .6rem; text-align: left; font-weight: 600; }
th, td { padding: .55rem; border-bottom: 1px solid #e5e7eb; text-align: left; }
th { background: #f8fafc; }
td.number, th.number { text-align: right; white-space: nowrap; }
.target { display: block; max-width: 38rem; overflow-wrap: anywhere; word-break: break-word; }
.missing { color: #6b7280; font-style: italic; }
.empty { color: #4b5563; }
details.iteration > summary { cursor: pointer; font-weight: 650; }
details.iteration[open] > summary { margin-bottom: 1rem; }
.note { color: #4b5563; font-size: .92rem; }
@media (max-width: 640px) {
  main { width: min(100% - 1rem, 1440px); margin: .5rem auto; }
  section, details.iteration { padding: .65rem; }
  dl { grid-template-columns: 1fr; gap: .15rem; }
  dd { margin-bottom: .55rem; }
}
""".strip()


def render_pretty_report(report: ReportV1, scenario: Scenario | None = None) -> str:
    """Строит HTML только из DTO отчёта и необязательных подписей сценария."""

    labels = _scenario_labels(report, scenario)
    parts = [
        "<!doctype html>",
        '<html lang="ru">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Отчёт о производительности сценария</title>",
        f"<style>{_STYLE}</style>",
        "</head>",
        "<body>",
        "<main>",
        "<h1>Отчёт о производительности сценария</h1>",
        '<p class="summary">Данные сохранённого JSON-отчёта; повторный прогон не выполняется.</p>',
        _render_summary(report),
        _render_iteration_stats(report),
        _render_comparison(report),
        _render_aggregates(report, labels, scenario),
        _render_iterations(report, labels, scenario),
        _render_environment(report),
        '<p class="note">Все длительности указаны в миллисекундах. '
        "Delta = replay − recording: отрицательное значение означает более быстрый replay. "
        "p95 итераций вычислен методом ближайшего ранга; p95 шагов взят из отчёта. "
        "Превышение готовности страницы — только превышение над исходным baseline.</p>",
        "</main>",
        "</body>",
        "</html>",
    ]
    return "\n".join(parts) + "\n"


def write_pretty_report(
    report: ReportV1, path: Path, scenario: Scenario | None = None
) -> Path:
    """Рендерит до записи и сохраняет UTF-8 HTML, создавая родительские папки."""

    rendered = render_pretty_report(report, scenario)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered, encoding="utf-8", newline="\n")
    return path


def _escape(value: str) -> str:
    return html.escape(value, quote=True)


def _ms(value: float | None, *, signed: bool = False) -> str:
    if value is None:
        return _MISSING
    precision = "+.1f" if signed else ".1f"
    return f"{value:{precision}} мс"


def _definitions(rows: list[tuple[str, str]]) -> str:
    body = "".join(f"<dt>{_escape(term)}</dt><dd>{value}</dd>" for term, value in rows)
    return f"<dl>{body}</dl>"


def _render_summary(report: ReportV1) -> str:
    reason = _MISSING if report.reason is None else _escape(report.reason)
    rows = [
        ("Исход", _escape(report.outcome.value)),
        ("Причина", reason),
        ("Настенное время всего прогона", _ms(report.wall_time_ms)),
        ("Начало прогона (UTC)", _escape(report.started_at)),
        ("Сохранено итераций", str(len(report.iterations))),
        ("Сорвано итераций", str(report.aborted_iterations)),
        ("Межитерационные накладные расходы", _ms(report.inter_iteration_overhead_ms)),
        ("Накладные расходы harness", _ms(report.harness_overhead_ms)),
    ]
    return f'<section aria-labelledby="summary-heading"><h2 id="summary-heading">Сводка</h2>{_definitions(rows)}</section>'


def _render_iteration_stats(report: ReportV1) -> str:
    walls = [iteration.wall_ms for iteration in report.iterations]
    stats: list[tuple[str, float | None]]
    if walls:
        ordered = sorted(walls)
        stats = [
            ("Минимум", ordered[0]),
            ("Медиана", float(statistics.median(ordered))),
            ("p95 (ближайший ранг)", ordered[math.ceil(0.95 * len(ordered)) - 1]),
            ("Максимум", ordered[-1]),
        ]
    else:
        stats = [("Минимум", None), ("Медиана", None), ("p95 (ближайший ранг)", None), ("Максимум", None)]
    rows = "".join(
        f'<tr><th scope="row">{_escape(name)}</th><td class="number">{_ms(value)}</td></tr>'
        for name, value in stats
    )
    return (
        '<section aria-labelledby="iteration-stats-heading">'
        '<h2 id="iteration-stats-heading">Статистика итераций</h2>'
        '<div class="table-wrap"><table><caption>wall_ms сохранённых итераций</caption>'
        f"<tbody>{rows}</tbody></table></div></section>"
    )


def _render_comparison(report: ReportV1) -> str:
    rows = [
        ("Длительность действий replay", _ms(report.duration_ms)),
        ("Исходная запись (action-to-ready)", _ms(report.recorded_duration_ms)),
        ("Delta (replay − recording)", _ms(report.duration_delta_ms, signed=True)),
        ("Превышение готовности страницы", _ms(report.page_overrun_ms)),
    ]
    return (
        '<section aria-labelledby="comparison-heading">'
        '<h2 id="comparison-heading">Сравнение с исходной записью</h2>'
        f"{_definitions(rows)}</section>"
    )


def _scenario_labels(report: ReportV1, scenario: Scenario | None) -> dict[int, str | None]:
    if scenario is None:
        return {}
    references = {
        (step.step_number, step.step_type)
        for iteration in report.iterations
        for step in iteration.steps
    }
    references.update(
        (aggregate.step_number, aggregate.step_type) for aggregate in report.step_aggregates
    )
    labels: dict[int, str | None] = {}
    for number, step_type in sorted(references):
        if number > len(scenario.steps):
            raise ReportValidationError(
                f"шаг отчёта отсутствует в сценарии (всего шагов: {len(scenario.steps)})",
                step_index=number,
            )
        scenario_step = scenario.steps[number - 1]
        if scenario_step.type.value != step_type:
            raise ReportValidationError(
                f"тип отчёта '{step_type}' не совпадает с типом сценария "
                f"'{scenario_step.type.value}'",
                step_index=number,
            )
        labels[number] = _target_label(scenario_step)
    return labels


def _target_label(step: Step) -> str | None:
    semantic = next(
        (target for target in step.targets if target.kind is not TargetKind.CSS), None
    )
    target = semantic if semantic is not None else (step.targets[0] if step.targets else None)
    if target is None:
        return None
    return f"{target.kind.value}: {target.value}"


def _target_html(number: int, labels: dict[int, str | None], scenario: Scenario | None) -> str:
    if scenario is None:
        return '<span class="missing">подпись сценария не задана</span>'
    label = labels.get(number)
    if label is None:
        return '<span class="missing">цель в сценарии не задана</span>'
    return f'<span class="target">{_escape(label)}</span>'


def _render_aggregates(
    report: ReportV1, labels: dict[int, str | None], scenario: Scenario | None
) -> str:
    if not report.step_aggregates:
        body = '<p class="empty">В отчёте нет агрегатов завершённых наблюдений шагов.</p>'
    else:
        ordered = sorted(
            report.step_aggregates, key=lambda aggregate: aggregate.median_ms, reverse=True
        )
        rows = "".join(
            "<tr>"
            f'<td class="number">{rank}</td>'
            f"<td>Шаг {aggregate.step_number} · {_escape(aggregate.step_type)}</td>"
            f"<td>{_target_html(aggregate.step_number, labels, scenario)}</td>"
            f'<td class="number">{aggregate.observations}</td>'
            f'<td class="number">{_ms(aggregate.min_ms)}</td>'
            f'<td class="number">{_ms(aggregate.median_ms)}</td>'
            f'<td class="number">{_ms(aggregate.p95_ms)}</td>'
            "</tr>"
            for rank, aggregate in enumerate(ordered, start=1)
        )
        body = (
            '<div class="table-wrap"><table><caption>Ранжирование по убыванию медианы</caption>'
            "<thead><tr><th>Ранг</th><th>Шаг</th><th>Подпись</th>"
            '<th class="number">Наблюдения</th><th class="number">Минимум</th>'
            '<th class="number">Медиана</th><th class="number">p95</th></tr></thead>'
            f"<tbody>{rows}</tbody></table></div>"
        )
    return (
        '<section aria-labelledby="aggregates-heading">'
        '<h2 id="aggregates-heading">Агрегаты шагов</h2>'
        f"{body}</section>"
    )


def _render_iterations(
    report: ReportV1, labels: dict[int, str | None], scenario: Scenario | None
) -> str:
    if not report.iterations:
        body = '<p class="empty">В отчёте нет сохранённых итераций.</p>'
    else:
        body = "".join(
            _render_iteration(index, iteration, labels, scenario)
            for index, iteration in enumerate(report.iterations, start=1)
        )
    return (
        '<section aria-labelledby="iterations-heading">'
        '<h2 id="iterations-heading">Итерации и фактические интервалы шагов</h2>'
        f"{body}</section>"
    )


def _render_iteration(
    number: int,
    iteration: IterationReport,
    labels: dict[int, str | None],
    scenario: Scenario | None,
) -> str:
    rows = [
        ("Настенное время итерации", _ms(iteration.wall_ms)),
        ("Возврат на start_path", _ms(iteration.return_start_ms)),
        ("Длительность действий replay", _ms(iteration.duration_ms)),
        ("Исходная запись", _ms(iteration.recorded_duration_ms)),
        ("Delta (replay − recording)", _ms(iteration.duration_delta_ms, signed=True)),
        ("Превышение готовности страницы", _ms(iteration.page_overrun_ms)),
    ]
    if iteration.steps:
        step_rows = "".join(
            "<tr>"
            f"<td>Шаг {step.step_number} · {_escape(step.step_type)}</td>"
            f"<td>{_target_html(step.step_number, labels, scenario)}</td>"
            f'<td class="number">{_ms(step.duration_ms)}</td>'
            f'<td class="number">{_ms(step.ready_wait_ms)}</td>'
            f'<td class="number">{_ms(step.action_dispatch_ms)}</td>'
            f'<td class="number">{_ms(step.harness_overhead_ms)}</td>'
            f'<td class="number">{_ms(step.recorded_duration_ms)}</td>'
            f'<td class="number">{_ms(step.duration_delta_ms, signed=True)}</td>'
            f'<td class="number">{_ms(step.page_overrun_ms)}</td>'
            "</tr>"
            for step in iteration.steps
        )
        steps = (
            '<div class="table-wrap"><table><thead><tr><th>Шаг</th><th>Подпись</th>'
            '<th class="number">Длительность окна</th><th class="number">Готовность</th>'
            '<th class="number">Dispatch</th><th class="number">Harness</th>'
            '<th class="number">Запись</th><th class="number">Delta</th>'
            '<th class="number">Превышение готовности</th></tr></thead>'
            f"<tbody>{step_rows}</tbody></table></div>"
        )
    else:
        steps = '<p class="empty">В этой итерации нет завершённых шагов.</p>'
    return (
        f'<details class="iteration" id="iteration-{number}">'
        f"<summary>Итерация {number} · {_ms(iteration.wall_ms)}</summary>"
        f"{_definitions(rows)}{steps}</details>"
    )


def _render_environment(report: ReportV1) -> str:
    profile = report.env_profile
    rows = [
        ("Профиль портала", _escape(profile.portal_profile)),
        ("Адрес портала", _escape(profile.portal_url)),
        ("Браузер", _escape(profile.browser_version)),
        ("Режим", _escape(profile.mode)),
        ("Машина", _escape(profile.machine)),
        ("Python", _escape(profile.python_version)),
    ]
    return (
        '<section aria-labelledby="environment-heading">'
        '<h2 id="environment-heading">Окружение прогона</h2>'
        f"{_definitions(rows)}</section>"
    )
