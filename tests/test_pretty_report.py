"""Матрица статического HTML-рендера сохранённых отчётов v1/v2."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from fbg.core.reporting.pretty import render_pretty_report, write_pretty_report
from fbg.models.errors import ReportValidationError
from fbg.models.report import (
    EnvProfile,
    IterationReport,
    Outcome,
    ReportV1,
    StepAggregate,
    StepReport,
    parse_report,
    serialize_report,
)
from fbg.models.scenario import Scenario, parse_scenario

ENV_PROFILE = EnvProfile(
    portal_profile="dev",
    portal_url="https://portal.example",
    browser_version="Chrome/130",
    mode="headed",
    machine="Test machine",
    python_version="3.11.9",
)

_STEP = StepReport(
    step_number=1,
    step_type="click",
    ready_wait_ms=10.0,
    action_dispatch_ms=4.0,
    harness_overhead_ms=1.5,
    duration_ms=15.5,
)
_AGGREGATE = StepAggregate(
    step_number=1,
    step_type="click",
    observations=1,
    min_ms=15.5,
    median_ms=15.5,
    p95_ms=15.5,
)
_ITERATION = IterationReport(wall_ms=120.0, return_start_ms=45.0, steps=(_STEP,))


def _report() -> ReportV1:
    return ReportV1(
        outcome=Outcome.COMPLETED,
        wall_time_ms=125.0,
        started_at="2026-11-20T10:15:30.123456+00:00",
        reason=None,
        aborted_iterations=0,
        iterations=(_ITERATION,),
        step_aggregates=(_AGGREGATE,),
        inter_iteration_overhead_ms=5.0,
        harness_overhead_ms=1.5,
        env_profile=ENV_PROFILE,
    )


def _step_payload(step_type: str, **fields: object) -> dict[str, object]:
    step: dict[str, object] = {"id": str(uuid.uuid4()), "type": step_type}
    step.update(fields)
    return step


def _scenario(
    steps: list[dict[str, object]], editors: dict[str, object] | None = None
) -> Scenario:
    payload: dict[str, object] = {
        "schema_version": 6,
        "start_path": "/index.html",
        "viewport": {"width": 1280, "height": 800},
        "steps": steps,
    }
    if editors is not None:
        payload["editors"] = editors
    return parse_scenario(json.dumps(payload, ensure_ascii=False))


def _click_scenario() -> Scenario:
    return _scenario(
        [
            _step_payload(
                "click", targets=[{"kind": "text", "value": "Открыть документ"}]
            )
        ]
    )


def test_completed_report_ranks_stored_aggregates_and_exposes_step_details() -> None:
    first = _STEP
    second = StepReport(
        step_number=2,
        step_type="keypress",
        ready_wait_ms=20.0,
        action_dispatch_ms=5.0,
        harness_overhead_ms=2.0,
        duration_ms=27.0,
        recorded_duration_ms=30.0,
        duration_delta_ms=-3.0,
        page_overrun_ms=1.0,
    )
    iterations = (
        IterationReport(wall_ms=120.0, return_start_ms=45.0, steps=(first, second)),
        IterationReport(
            wall_ms=140.0,
            return_start_ms=50.0,
            steps=(replace(first, duration_ms=25.5), replace(second, duration_ms=37.0)),
        ),
    )
    aggregates = (
        replace(_AGGREGATE, observations=2, median_ms=20.5, p95_ms=25.5),
        StepAggregate(
            step_number=2,
            step_type="keypress",
            observations=2,
            min_ms=27.0,
            median_ms=32.0,
            p95_ms=41.0,
        ),
    )
    report = replace(
        _report(),
        wall_time_ms=270.0,
        iterations=iterations,
        step_aggregates=aggregates,
        duration_ms=99.0,
        recorded_duration_ms=105.0,
        duration_delta_ms=-6.0,
        page_overrun_ms=1.0,
    )
    scenario = _scenario(
        [
            _step_payload("click", targets=[{"kind": "text", "value": "Открыть"}]),
            _step_payload("keypress", key="Enter"),
        ]
    )

    rendered = render_pretty_report(report, scenario)

    assert "Настенное время всего прогона</dt><dd>270.0 мс" in rendered
    assert "Минимум</th><td class=\"number\">120.0 мс" in rendered
    assert "Медиана</th><td class=\"number\">130.0 мс" in rendered
    assert "Максимум</th><td class=\"number\">140.0 мс" in rendered
    assert rendered.index("Шаг 2 · keypress") < rendered.index("Шаг 1 · click")
    assert "41.0 мс" in rendered  # готовый p95, без пересчёта
    assert rendered.count('<details class="iteration"') == 2
    assert '<summary>Итерация 1 · 120.0 мс</summary>' in rendered
    assert "text: Открыть" in rendered
    assert "20.0 мс" in rendered  # фактический ready_wait_ms
    assert "5.0 мс" in rendered  # фактический action_dispatch_ms
    assert "-3.0 мс" in rendered
    assert "Delta = replay − recording" in rendered
    assert "<script" not in rendered


def test_iteration_p95_uses_nearest_rank_and_empty_stats_are_not_zero() -> None:
    iterations = tuple(
        IterationReport(wall_ms=wall, return_start_ms=0.0, steps=())
        for wall in [*range(1, 20), 1000]
    )
    rendered = render_pretty_report(
        replace(_report(), iterations=iterations, step_aggregates=())
    )

    assert "Минимум</th><td class=\"number\">1.0 мс" in rendered
    assert "Медиана</th><td class=\"number\">10.5 мс" in rendered
    assert "p95 (ближайший ранг)</th><td class=\"number\">19.0 мс" in rendered
    assert "Максимум</th><td class=\"number\">1000.0 мс" in rendered

    empty = render_pretty_report(
        replace(_report(), iterations=(), step_aggregates=())
    )
    assert empty.count(
        '<th scope="row">'
    ) == 4
    assert empty.count(
        '<td class="number"><span class="missing">нет данных</span></td>'
    ) == 4
    assert "В отчёте нет сохранённых итераций." in empty
    assert "В отчёте нет агрегатов завершённых наблюдений шагов." in empty


def test_v1_nullable_comparison_without_scenario_uses_generic_labels() -> None:
    payload = json.loads(serialize_report(_report()))
    payload["report_version"] = 1
    for key in ("duration_ms", "recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        payload.pop(key)
    iterations = cast(list[object], payload["iterations"])
    iteration = cast(dict[str, object], iterations[0])
    for key in ("duration_ms", "recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        iteration.pop(key)
    steps = cast(list[object], iteration["steps"])
    step = cast(dict[str, object], steps[0])
    for key in ("recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        step.pop(key)
    parsed = parse_report(json.dumps(payload))

    rendered = render_pretty_report(parsed)

    assert "Шаг 1 · click" in rendered
    assert "подпись сценария не задана" in rendered
    assert (
        "<dt>Delta (replay − recording)</dt>"
        '<dd><span class="missing">нет данных</span></dd>'
    ) in rendered
    assert rendered.count(
        '<td class="number"><span class="missing">нет данных</span></td>'
    ) == 2
    assert "+0.0 мс" not in rendered
    assert "None" not in rendered


@pytest.mark.parametrize(
    ("outcome", "reason", "aborted"),
    [
        (Outcome.FAILED, "цель <save> не найдена", 1),
        (Outcome.CANCELLED, "interrupted", 2),
    ],
)
def test_failed_cancelled_and_empty_reports_show_only_available_data(
    outcome: Outcome, reason: str, aborted: int
) -> None:
    report = replace(
        _report(),
        outcome=outcome,
        reason=reason,
        aborted_iterations=aborted,
        iterations=(),
        step_aggregates=(),
        duration_ms=None,
        recorded_duration_ms=None,
        duration_delta_ms=None,
    )

    rendered = render_pretty_report(report)

    assert f"Исход</dt><dd>{outcome.value}</dd>" in rendered
    assert f"Сорвано итераций</dt><dd>{aborted}</dd>" in rendered
    if outcome is Outcome.FAILED:
        assert "цель &lt;save&gt; не найдена" in rendered
        assert "цель <save> не найдена" not in rendered
    else:
        assert "Причина</dt><dd>interrupted</dd>" in rendered
    assert '<details class="iteration"' not in rendered
    assert "В отчёте нет сохранённых итераций." in rendered
    assert "В отчёте нет агрегатов завершённых наблюдений шагов." in rendered


def test_partial_report_keeps_completed_steps_without_inventing_iteration_status() -> None:
    report = replace(
        _report(),
        outcome=Outcome.FAILED,
        reason="шаг 2: цель не найдена",
        aborted_iterations=1,
    )

    rendered = render_pretty_report(report)

    assert "Исход</dt><dd>failed</dd>" in rendered
    assert '<summary>Итерация 1 · 120.0 мс</summary>' in rendered
    assert "Шаг 1 · click" in rendered
    assert "Итерация 1 · completed" not in rendered


def test_semantic_target_wins_over_css_and_dynamic_html_is_escaped() -> None:
    long_css = 'div[data-kind="first"]'
    scenario = _scenario(
        [
            _step_payload(
                "type",
                targets=[
                    {"kind": "css", "value": long_css},
                    {"kind": "label", "value": 'Пароль <>&"'},
                ],
                value="input-secret",
                before_value="before-secret",
                editor="editor-secret",
            )
        ],
        editors={
            "editor-secret": {
                "targets": [{"kind": "label", "value": "Пароль"}],
                "history": [{"before": "cookie-secret", "after": "token-secret"}],
            }
        },
    )
    report = replace(
        _report(),
        iterations=(_replace_step_type("type"),),
        step_aggregates=(replace(_AGGREGATE, step_type="type"),),
    )

    rendered = render_pretty_report(report, scenario)

    assert "label: Пароль &lt;&gt;&amp;&quot;" in rendered
    assert long_css not in rendered
    for secret in (
        "input-secret",
        "before-secret",
        "cookie-secret",
        "token-secret",
        "editor-secret",
    ):
        assert secret not in rendered
    assert "overflow-wrap: anywhere" in rendered


def _replace_step_type(step_type: str) -> IterationReport:
    return replace(
        _ITERATION,
        steps=(replace(_STEP, step_type=step_type),),
    )


def test_css_fallback_and_dialog_values_are_safe() -> None:
    long_css = "div." + "x" * 3000 + '<>&"'
    scenario = _scenario(
        [
            _step_payload("click", targets=[{"kind": "css", "value": long_css}]),
            _step_payload("dialog", key="Enter", value="dialog-message-secret"),
        ]
    )
    steps = (
        _STEP,
        replace(_STEP, step_number=2, step_type="dialog"),
    )
    aggregates = (
        _AGGREGATE,
        replace(_AGGREGATE, step_number=2, step_type="dialog"),
    )
    report = replace(
        _report(),
        iterations=(replace(_ITERATION, steps=steps),),
        step_aggregates=aggregates,
    )

    rendered = render_pretty_report(report, scenario)

    assert "css: div." in rendered
    assert "&lt;&gt;&amp;&quot;" in rendered
    assert long_css not in rendered
    assert "dialog-message-secret" not in rendered
    assert "Шаг 2 · dialog" in rendered


@pytest.mark.parametrize("mismatch", ["number", "type"])
def test_scenario_mismatch_is_validation_error(mismatch: str) -> None:
    if mismatch == "number":
        report = replace(
            _report(),
            iterations=(
                replace(
                    _ITERATION,
                    steps=(replace(_STEP, step_number=2),),
                ),
            ),
            step_aggregates=(replace(_AGGREGATE, step_number=2),),
        )
        fragment = "отсутствует в сценарии"
    else:
        report = _report()
        fragment = "не совпадает"
    scenario = (
        _scenario([_step_payload("navigate", value="/next")])
        if mismatch == "type"
        else _click_scenario()
    )

    with pytest.raises(ReportValidationError, match=fragment):
        render_pretty_report(report, scenario)


def test_writer_creates_parents_and_writes_utf8_without_changing_dto(tmp_path: Path) -> None:
    report = _report()
    scenario = _click_scenario()
    before = serialize_report(report)
    output = tmp_path / "новые" / "вложения" / "отчёт.html"

    returned = write_pretty_report(report, output, scenario)

    assert returned == output
    data = output.read_bytes()
    assert data.startswith(b"<!doctype html>\n")
    assert not data.startswith(b"\xef\xbb\xbf")
    assert "text: Открыть документ" in data.decode("utf-8")
    assert serialize_report(report) == before


def _stats_section(rendered: str) -> str:
    return rendered.split('<section aria-labelledby="iteration-stats-heading">')[1].split(
        "</section>"
    )[0]


def _aggregates_section(rendered: str) -> str:
    return rendered.split('<section aria-labelledby="aggregates-heading">')[1].split(
        "</section>"
    )[0]


def _svg(section: str) -> str:
    return section.split("<svg", 1)[1].split("</svg>", 1)[0]


def _walls_report(walls: list[float]) -> ReportV1:
    iterations = tuple(
        IterationReport(wall_ms=wall, return_start_ms=0.0, steps=()) for wall in walls
    )
    return replace(_report(), iterations=iterations, step_aggregates=())


def test_histogram_bins_use_sqrt_edges_and_last_bin_includes_max() -> None:
    rendered = render_pretty_report(_walls_report([10.0, 10.0, 10.0, 20.0]))

    section = _stats_section(rendered)
    assert section.count('<rect class="chart-bar"') == 2  # ceil(sqrt(4)) = 2 бина
    assert "wall_ms итерации, мс" in section
    assert "Включает межшаговые задержки и возврат на start." in section
    for edge in ("10.0", "15.0", "20.0"):
        assert f'text-anchor="middle">{edge}</text>' in section
    assert 'text-anchor="middle">3</text>' in section  # счётчик первого бина (не пик оси)
    assert 'text-anchor="middle">1</text>' in section  # max попал в последний бин


def test_histogram_bin_count_is_clamped_to_twelve() -> None:
    rendered = render_pretty_report(_walls_report([float(wall) for wall in range(1, 1001)]))

    section = _stats_section(rendered)
    assert section.count('<rect class="chart-bar"') == 12


def test_histogram_equal_walls_render_single_bin_without_zero_division() -> None:
    rendered = render_pretty_report(_walls_report([50.0, 50.0, 50.0]))

    section = _stats_section(rendered)
    assert section.count('<rect class="chart-bar"') == 1
    assert 'text-anchor="middle">3</text>' in section  # счётчик единственного бина (не пик оси)
    assert section.count(">50.0</text>") == 1


@pytest.mark.parametrize("walls", [[], [120.0]])
def test_histogram_without_two_iterations_shows_missing_instead_of_axes(
    walls: list[float],
) -> None:
    rendered = render_pretty_report(_walls_report(walls))

    section = _stats_section(rendered)
    assert "<svg" not in section
    assert '<span class="missing">нет данных</span>' in section


def _aggregate(number: int, median: float) -> StepAggregate:
    return StepAggregate(
        step_number=number,
        step_type="click",
        observations=2,
        min_ms=median - 5.0,
        median_ms=median,
        p95_ms=median + 10.0,
    )


def test_aggregates_chart_sorts_descending_and_truncates_to_twenty() -> None:
    aggregates = tuple(_aggregate(number, float(number)) for number in range(1, 26))
    report = replace(_report(), step_aggregates=aggregates)

    rendered = render_pretty_report(report)

    section = _aggregates_section(rendered)
    svg = _svg(section)
    assert svg.count('<rect class="chart-bar"') == 20
    assert svg.index("Шаг 25 · click") < svg.index("Шаг 24 · click") < svg.index("Шаг 6 · click")
    assert "Шаг 5 · click" not in svg  # усечён из диаграммы
    assert "скрыто шагов: 5" in section
    assert section.count('class="chart-whisker"') == 60  # линия + 2 уса на шаг
    assert ">25.0</text>" in svg  # медиана самого медленного шага подписана
    assert "<td>Шаг 5 · click</td>" in section  # таблица сохраняет все шаги


def test_aggregates_chart_whiskers_span_min_to_p95_under_median_bar() -> None:
    aggregate = StepAggregate(
        step_number=1,
        step_type="click",
        observations=3,
        min_ms=10.0,
        median_ms=20.0,
        p95_ms=40.0,
    )

    rendered = render_pretty_report(replace(_report(), step_aggregates=(aggregate,)))

    svg = _svg(_aggregates_section(rendered))
    assert '<rect class="chart-bar" x="200" y="14" width="240" height="12"/>' in svg
    assert '<line class="chart-whisker" x1="320" y1="34" x2="680" y2="34"/>' in svg


def test_empty_aggregates_keep_text_without_chart() -> None:
    rendered = render_pretty_report(replace(_report(), step_aggregates=()))

    section = _aggregates_section(rendered)
    assert "<svg" not in section
    assert "В отчёте нет агрегатов завершённых наблюдений шагов." in section


def test_chart_step_labels_are_escaped() -> None:
    hostile = '<script>"&'
    aggregate = replace(_AGGREGATE, step_type=hostile)

    rendered = render_pretty_report(replace(_report(), step_aggregates=(aggregate,)))

    svg = _svg(_aggregates_section(rendered))
    assert hostile not in svg
    assert "Шаг 1 · &lt;script&gt;&quot;&amp;" in svg
    assert "<script" not in rendered


def test_charts_are_embedded_in_their_sections() -> None:
    iterations = tuple(
        IterationReport(wall_ms=wall, return_start_ms=0.0, steps=())
        for wall in (120.0, 140.0, 160.0)
    )

    rendered = render_pretty_report(replace(_report(), iterations=iterations))

    stats = _stats_section(rendered)
    aggregates = _aggregates_section(rendered)
    assert "<svg" in stats
    assert "wall_ms итерации, мс" in stats
    assert "<svg" in aggregates
    assert "Шаг 1 · click" in aggregates


def test_no_script_or_external_resources_in_any_rendered_variant() -> None:
    partial = replace(
        _report(), outcome=Outcome.FAILED, reason="срыв", aborted_iterations=1
    )
    empty = replace(
        _report(),
        outcome=Outcome.CANCELLED,
        reason="interrupted",
        aborted_iterations=2,
        iterations=(),
        step_aggregates=(),
    )
    payload = json.loads(serialize_report(_report()))
    payload["report_version"] = 1
    for key in ("duration_ms", "recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        payload.pop(key)
    iterations = cast(list[object], payload["iterations"])
    iteration = cast(dict[str, object], iterations[0])
    for key in ("duration_ms", "recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        iteration.pop(key)
    steps = cast(list[object], iteration["steps"])
    step = cast(dict[str, object], steps[0])
    for key in ("recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        step.pop(key)
    v1 = parse_report(json.dumps(payload))

    for report in (_report(), partial, empty, v1):
        rendered = render_pretty_report(report)
        assert "<script" not in rendered
        assert "src=" not in rendered
        assert "<link" not in rendered
        assert "@import" not in rendered
        assert "url(" not in rendered
        assert re.search(r"<[^>]*https?://", rendered) is None
