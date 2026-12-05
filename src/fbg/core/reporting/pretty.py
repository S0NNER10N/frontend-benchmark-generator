"""Самодостаточный HTML-рендер сохранённого отчёта без браузера и сети."""

from __future__ import annotations

import html
import math
import statistics
from pathlib import Path

from fbg.models.errors import ReportValidationError
from fbg.models.report import IterationReport, ReportV1, StepAggregate
from fbg.models.scenario import Scenario, Step, TargetKind

_MISSING = '<span class="missing">нет данных</span>'
_MAX_BINS = 12
_MAX_BARS = 20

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
.chart { margin-top: 1rem; }
.chart svg { display: block; width: 100%; max-width: 780px; height: auto; }
.chart-bar { fill: #2563eb; }
.chart-axis { stroke: #64748b; stroke-width: 1; }
.chart-grid { stroke: #e2e8f0; stroke-width: 1; }
.chart-whisker { stroke: #b45309; stroke-width: 2; }
.chart-label { fill: #475569; font-size: 11px; }
.chart-step { fill: #17202a; font-size: 12px; }
.chart-value { fill: #17202a; font-size: 11px; }
.chart-title { fill: #17202a; font-size: 12px; font-weight: 600; }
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
        f"<tbody>{rows}</tbody></table></div>"
        f'<div class="chart">{_histogram_svg(walls)}</div>'
        "</section>"
    )


def _histogram_svg(walls: list[float]) -> str:
    """Гистограмма сырых wall_ms: бины clamp(ceil(sqrt(n)), 1, 12).

    Границы равные от min до max, последний бин включает max; при min==max —
    один бин без деления на ноль; n<2 — «нет данных» вместо осей.
    """

    n = len(walls)
    if n < 2:
        return _MISSING
    low = min(walls)
    high = max(walls)
    if high == low:
        counts = [n]
        edges = [low]
    else:
        bin_count = max(1, min(_MAX_BINS, math.ceil(math.sqrt(n))))
        step = (high - low) / bin_count
        counts = [0] * bin_count
        for wall in walls:
            index = min(bin_count - 1, int((wall - low) / step))
            counts[index] += 1
        edges = [low + index * step for index in range(bin_count)] + [high]
    left, right, top, base = 48, 748, 24, 184
    plot_width = right - left
    plot_height = base - top
    peak = max(counts)
    bin_width = plot_width / len(counts)
    parts = [
        '<svg viewBox="0 0 780 232" role="img" '
        'aria-label="Гистограмма распределения wall_ms итераций">',
        f'<line class="chart-grid" x1="{left}" y1="{top}" x2="{right}" y2="{top}"/>',
        f'<line class="chart-axis" x1="{left}" y1="{top}" x2="{left}" y2="{base}"/>',
        f'<line class="chart-axis" x1="{left}" y1="{base}" x2="{right}" y2="{base}"/>',
        f'<text class="chart-label" x="{left - 8}" y="{top + 4}" text-anchor="end">{peak}</text>',
        f'<text class="chart-label" x="{left - 8}" y="{base + 4}" text-anchor="end">0</text>',
    ]
    for index, count in enumerate(counts):
        x = left + index * bin_width
        height = plot_height * count / peak
        y = base - height
        parts.append(
            f'<rect class="chart-bar" x="{x + 1:g}" y="{y:g}" '
            f'width="{bin_width - 2:g}" height="{height:g}"/>'
        )
        parts.append(
            f'<text class="chart-value" x="{x + bin_width / 2:g}" y="{y - 6:g}" '
            f'text-anchor="middle">{count}</text>'
        )
    if len(edges) == 1:
        parts.append(
            f'<text class="chart-label" x="{(left + right) / 2:g}" y="{base + 18}" '
            f'text-anchor="middle">{edges[0]:.1f}</text>'
        )
    else:
        for index, edge in enumerate(edges):
            parts.append(
                f'<text class="chart-label" x="{left + index * bin_width:g}" y="{base + 18}" '
                f'text-anchor="middle">{edge:.1f}</text>'
            )
    parts.append(
        f'<text class="chart-title" x="{(left + right) / 2:g}" y="{base + 40}" '
        'text-anchor="middle">wall_ms итерации, мс</text>'
    )
    parts.append("</svg>")
    parts.append('<p class="note">Включает межшаговые задержки и возврат на start.</p>')
    return "".join(parts)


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
            f'<div class="chart">{_aggregates_svg(ordered)}</div>'
        )
    return (
        '<section aria-labelledby="aggregates-heading">'
        '<h2 id="aggregates-heading">Агрегаты шагов</h2>'
        f"{body}</section>"
    )


def _aggregates_svg(ordered: list[StepAggregate]) -> str:
    """Горизонтальные столбики медиан (порядок убывания сохранён), усы min–p95.

    Не более _MAX_BARS столбиков; усечение сопровождается счётчиком скрытых.
    Агрегаты берутся из отчёта как есть, без пересчёта метрик.
    """

    if not ordered:
        return _MISSING
    shown = ordered[:_MAX_BARS]
    hidden = len(ordered) - len(shown)
    row_height = 36
    plot_left, plot_right, top = 200, 680, 8
    axis_y = top + len(shown) * row_height + 6
    height = axis_y + 44
    plot_width = plot_right - plot_left
    scale = max(
        max(aggregate.min_ms, aggregate.median_ms, aggregate.p95_ms) for aggregate in shown
    )
    denominator = scale if scale > 0 else 1.0
    parts = [
        f'<svg viewBox="0 0 780 {height}" role="img" '
        'aria-label="Диаграмма агрегатов шагов по убыванию медианы с диапазоном min–p95">'
    ]
    for fraction in (0.0, 0.5, 1.0):
        x = plot_left + plot_width * fraction
        parts.append(
            f'<line class="chart-grid" x1="{x:g}" y1="{top}" x2="{x:g}" y2="{axis_y}"/>'
        )
        parts.append(
            f'<text class="chart-label" x="{x:g}" y="{axis_y + 16}" '
            f'text-anchor="middle">{scale * fraction:.1f}</text>'
        )
    parts.append(
        f'<line class="chart-axis" x1="{plot_left}" y1="{axis_y}" '
        f'x2="{plot_right}" y2="{axis_y}"/>'
    )
    for index, aggregate in enumerate(shown):
        row_y = top + index * row_height
        label = f"Шаг {aggregate.step_number} · {aggregate.step_type}"
        parts.append(
            f'<text class="chart-label chart-step" x="8" y="{row_y + 16}">{_escape(label)}</text>'
        )
        median_x = plot_left + plot_width * aggregate.median_ms / denominator
        min_x = plot_left + plot_width * aggregate.min_ms / denominator
        p95_x = plot_left + plot_width * aggregate.p95_ms / denominator
        bar_y = row_y + 6
        parts.append(
            f'<rect class="chart-bar" x="{plot_left}" y="{bar_y}" '
            f'width="{median_x - plot_left:g}" height="12"/>'
        )
        parts.append(
            f'<text class="chart-value" x="{median_x + 6:g}" y="{bar_y + 10}">'
            f"{aggregate.median_ms:.1f}</text>"
        )
        whisker_y = row_y + 26
        parts.append(
            f'<line class="chart-whisker" x1="{min_x:g}" y1="{whisker_y}" '
            f'x2="{p95_x:g}" y2="{whisker_y}"/>'
        )
        for cap_x in (min_x, p95_x):
            parts.append(
                f'<line class="chart-whisker" x1="{cap_x:g}" y1="{whisker_y - 4}" '
                f'x2="{cap_x:g}" y2="{whisker_y + 4}"/>'
            )
    parts.append(
        f'<text class="chart-title" x="{(plot_left + plot_right) / 2:g}" y="{axis_y + 36}" '
        'text-anchor="middle">Длительность окна шага, мс: столбик — медиана, усы — min–p95</text>'
    )
    parts.append("</svg>")
    if hidden:
        parts.append(f'<p class="note">скрыто шагов: {hidden}</p>')
    return "".join(parts)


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
