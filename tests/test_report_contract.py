"""Матрица I/O истории «Отчёт: JSON и stdout»: контракт отчёта версии 1 (AD-9, AD-11).

Круглый путь serialize→parse→serialize байт-в-байт; строгое множество ключей
(лишний/недостающий — ошибка валидации) на всех уровнях формы; типы и границы
каждого поля (ISO-UTC метка, неотрицательные числа, observations ≥ 1, тип шага
из таксономии); агрегаты одного наблюдения (min=median=p95) и нескольких
итераций (min ≤ median ≤ p95, число наблюдений); отсутствие секретов в JSON
(MASKED_VALUE, values/coords/key сценария, cookie/token); профиль окружения
в JSON дословно; человекочитаемый stdout-рендер всех исходов.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.replayer.replayer import Replayer
from fbg.core.reporting.render import (
    render_materialize_probes,
    render_skipped_hovers,
    render_stdout,
)
from fbg.models.errors import ReportValidationError
from fbg.models.report import (
    REPORT_VERSION,
    EnvProfile,
    IterationReport,
    Outcome,
    ReportV1,
    StepAggregate,
    StepReport,
    parse_report,
    serialize_report,
)
from fbg.models.scenario import MASKED_VALUE, parse_scenario

from .conftest import FakeGateway

ENV_PROFILE = EnvProfile(
    portal_profile="dev",
    portal_url="https://portal.example",
    browser_version="Chrome/130",
    mode="headed",
    machine="Linux-6.8-x86_64",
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


def _report(
    *,
    outcome: Outcome = Outcome.COMPLETED,
    wall_time_ms: float = 125.0,
    started_at: str = "2026-11-20T10:15:30.123456+00:00",
    reason: str | None = None,
    aborted_iterations: int = 0,
    iterations: tuple[IterationReport, ...] = (_ITERATION,),
    step_aggregates: tuple[StepAggregate, ...] = (_AGGREGATE,),
    inter_iteration_overhead_ms: float = 5.0,
    harness_overhead_ms: float = 1.5,
    env_profile: EnvProfile = ENV_PROFILE,
) -> ReportV1:
    return ReportV1(
        outcome=outcome,
        wall_time_ms=wall_time_ms,
        started_at=started_at,
        reason=reason,
        aborted_iterations=aborted_iterations,
        iterations=iterations,
        step_aggregates=step_aggregates,
        inter_iteration_overhead_ms=inter_iteration_overhead_ms,
        harness_overhead_ms=harness_overhead_ms,
        env_profile=env_profile,
    )


# ------------------------------------------- канон JSON: все поля контракта


def test_json_load_gives_all_contract_fields() -> None:
    """json.load сериализованного отчёта даёт ровно поля контракта с верными
    типами на всех уровнях формы (verify тикета, AD-9)."""

    payload = json.loads(serialize_report(_report()))

    assert set(payload) == {
        "report_version",
        "outcome",
        "wall_time_ms",
        "started_at",
        "reason",
        "aborted_iterations",
        "iterations",
        "step_aggregates",
        "inter_iteration_overhead_ms",
        "harness_overhead_ms",
        "env_profile",
        "duration_ms",
        "recorded_duration_ms",
        "duration_delta_ms",
        "page_overrun_ms",
    }
    assert payload["report_version"] == REPORT_VERSION
    assert payload["outcome"] == "completed"
    assert payload["wall_time_ms"] == 125.0
    assert payload["started_at"] == "2026-11-20T10:15:30.123456+00:00"
    assert payload["reason"] is None
    assert payload["aborted_iterations"] == 0
    (iteration,) = payload["iterations"]
    assert set(iteration) == {
        "wall_ms",
        "return_start_ms",
        "steps",
        "duration_ms",
        "recorded_duration_ms",
        "duration_delta_ms",
        "page_overrun_ms",
    }
    assert iteration["wall_ms"] == 120.0
    assert iteration["return_start_ms"] == 45.0
    (step,) = iteration["steps"]
    assert set(step) == {
        "step_number",
        "step_type",
        "ready_wait_ms",
        "action_dispatch_ms",
        "harness_overhead_ms",
        "duration_ms",
        "recorded_duration_ms",
        "duration_delta_ms",
        "page_overrun_ms",
    }
    assert step["step_number"] == 1
    assert step["step_type"] == "click"
    assert step["duration_ms"] == 15.5
    (aggregate,) = payload["step_aggregates"]
    assert set(aggregate) == {
        "step_number",
        "step_type",
        "observations",
        "min_ms",
        "median_ms",
        "p95_ms",
    }
    assert aggregate["observations"] == 1
    assert payload["inter_iteration_overhead_ms"] == 5.0
    assert payload["harness_overhead_ms"] == 1.5
    assert set(payload["env_profile"]) == {
        "portal_profile",
        "portal_url",
        "browser_version",
        "mode",
        "machine",
        "python_version",
    }
    assert payload["env_profile"]["portal_profile"] == "dev"


def test_started_at_round_trips_as_iso_utc() -> None:
    """Метка времени прогона разбирается как ISO-8601 с нулевым (UTC) смещением;
    обе канонические записи UTC принимаются, строка сохраняется дословно."""

    for stamp in ("2026-11-20T10:15:30.123456+00:00", "2026-11-20T08:15:30Z"):
        payload = json.loads(serialize_report(_report()))
        payload["started_at"] = stamp
        parsed = parse_report(json.dumps(payload, ensure_ascii=False, indent=2))
        assert parsed.started_at == stamp
        assert datetime.fromisoformat(parsed.started_at).utcoffset() == timedelta(0)


# ------------------------------------------------- круглый путь сериализации


@pytest.mark.parametrize(
    "report",
    [
        _report(),
        _report(
            outcome=Outcome.FAILED,
            reason="шаг 2: цель css='#btn' не найдена за 5000 мс (FR-22)",
            aborted_iterations=1,
            wall_time_ms=80.0,
        ),
        _report(outcome=Outcome.CANCELLED, reason="interrupted", aborted_iterations=1),
        _report(iterations=(), step_aggregates=()),
    ],
)
def test_round_trip_is_byte_identical(report: ReportV1) -> None:
    """serialize→parse→serialize идентичен байт-в-байт для всех исходов;
    повторная загрузка воспроизводит поля значениями (матрица I/O)."""

    canonical = serialize_report(report)
    reparsed = parse_report(canonical)

    assert serialize_report(reparsed) == canonical
    assert reparsed.outcome is report.outcome
    assert reparsed.wall_time_ms == report.wall_time_ms
    assert reparsed.started_at == report.started_at
    assert reparsed.reason == report.reason
    assert reparsed.aborted_iterations == report.aborted_iterations
    assert reparsed.iterations == report.iterations
    assert reparsed.step_aggregates == report.step_aggregates
    assert reparsed.inter_iteration_overhead_ms == report.inter_iteration_overhead_ms
    assert reparsed.harness_overhead_ms == report.harness_overhead_ms
    assert reparsed.env_profile == report.env_profile


def test_duration_comparison_roundtrip_and_stdout() -> None:
    step = replace(_STEP, recorded_duration_ms=12.0, duration_delta_ms=3.5, page_overrun_ms=1.0)
    iteration = replace(
        _ITERATION,
        steps=(step,),
        duration_ms=15.5,
        recorded_duration_ms=12.0,
        duration_delta_ms=3.5,
        page_overrun_ms=1.0,
    )
    report = replace(
        _report(),
        iterations=(iteration,),
        duration_ms=15.5,
        recorded_duration_ms=12.0,
        duration_delta_ms=3.5,
        page_overrun_ms=1.0,
    )

    canonical = serialize_report(report)

    assert serialize_report(parse_report(canonical)) == canonical
    output = render_stdout(report)
    assert "Исходная запись (action-to-ready): 12.0 мс" in output
    assert "Разница с исходной записью: +3.5 мс" in output
    assert "Превышение готовности страницы: 1.0 мс" in output


def test_legacy_report_without_duration_comparison_is_accepted() -> None:
    payload = json.loads(serialize_report(_report()))
    for key in ("duration_ms", "recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        payload.pop(key)
    iteration = _at_list(payload, "iterations")[0]
    assert isinstance(iteration, dict)
    for key in ("duration_ms", "recorded_duration_ms", "duration_delta_ms", "page_overrun_ms"):
        iteration.pop(key)
    _first_step_of(payload).pop("recorded_duration_ms")
    _first_step_of(payload).pop("duration_delta_ms")
    _first_step_of(payload).pop("page_overrun_ms")

    parsed = parse_report(json.dumps(payload))

    assert parsed.duration_ms is None
    assert parsed.recorded_duration_ms is None
    assert parsed.duration_delta_ms is None
    assert parsed.page_overrun_ms == 0.0
    assert parsed.iterations[0].steps[0].recorded_duration_ms is None


# ------------------------------------------------------------ строгие ключи


def _canonical_with(mutate: Callable[[dict[str, object]], object]) -> str:
    """Канонический текст отчёта после точечной мутации разобранного JSON."""

    payload = json.loads(serialize_report(_report()))
    mutate(payload)
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _at_dict(parent: dict[str, object], key: str) -> dict[str, object]:
    value = parent[key]
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def _at_list(parent: dict[str, object], key: str) -> list[object]:
    value = parent[key]
    assert isinstance(value, list)
    return value


def _first_step_of(payload: dict[str, object]) -> dict[str, object]:
    (first,) = _at_list(payload, "iterations")
    steps = _at_list(cast(dict[str, object], first), "steps")
    (step,) = steps
    assert isinstance(step, dict)
    return cast(dict[str, object], step)


def _first_aggregate_of(payload: dict[str, object]) -> dict[str, object]:
    (aggregate,) = _at_list(payload, "step_aggregates")
    assert isinstance(aggregate, dict)
    return cast(dict[str, object], aggregate)


def _add_to_first_iteration(payload: dict[str, object]) -> None:
    (first,) = _at_list(payload, "iterations")
    assert isinstance(first, dict)
    first.update(extra=1)


def _drop_from_first_iteration(payload: dict[str, object]) -> None:
    (first,) = _at_list(payload, "iterations")
    assert isinstance(first, dict)
    first.pop("return_start_ms")


def test_extra_top_level_key_rejected() -> None:
    with pytest.raises(ReportValidationError, match="ровно поля"):
        parse_report(_canonical_with(lambda payload: payload.update(extra=1)))


def test_missing_top_level_key_rejected() -> None:
    with pytest.raises(ReportValidationError, match="ровно поля"):
        parse_report(_canonical_with(lambda payload: payload.pop("started_at")))


def test_extra_nested_key_rejected_on_every_level() -> None:
    cases: list[Callable[[dict[str, object]], object]] = [
        lambda payload: _at_dict(payload, "env_profile").update(network="lan"),
        _add_to_first_iteration,
        lambda payload: _first_step_of(payload).update(coords={"x": 1, "y": 2}),
        lambda payload: _first_aggregate_of(payload).update(interpolated=True),
    ]
    for mutate in cases:
        with pytest.raises(ReportValidationError, match="ровно поля"):
            parse_report(_canonical_with(mutate))


def test_missing_nested_key_rejected_on_every_level() -> None:
    cases: list[Callable[[dict[str, object]], object]] = [
        lambda payload: _at_dict(payload, "env_profile").pop("mode"),
        _drop_from_first_iteration,
        lambda payload: _first_step_of(payload).pop("duration_ms"),
        lambda payload: _first_aggregate_of(payload).pop("observations"),
    ]
    for mutate in cases:
        with pytest.raises(ReportValidationError, match="ровно поля"):
            parse_report(_canonical_with(mutate))


# ---------------------------------------------------- валидация типов полей


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda payload: payload.update(outcome="skipped"), "неизвестный исход"),
        (lambda payload: payload.update(outcome=5), "outcome"),
        (lambda payload: payload.update(started_at=7), "started_at"),
        (lambda payload: payload.update(started_at="не метка"), "ISO-8601"),
        (lambda payload: payload.update(started_at="2026-11-20T10:15:30"), "UTC"),
        (lambda payload: payload.update(started_at="2026-11-20T12:15:30+02:00"), "UTC"),
        (lambda payload: payload.update(wall_time_ms="125"), "wall_time_ms"),
        (lambda payload: payload.update(wall_time_ms=-1), "wall_time_ms"),
        (lambda payload: payload.update(wall_time_ms=float("nan")), "wall_time_ms"),
        (lambda payload: payload.update(aborted_iterations=1.5), "aborted_iterations"),
        (lambda payload: payload.update(aborted_iterations=True), "aborted_iterations"),
        (lambda payload: payload.update(aborted_iterations=-1), "aborted_iterations"),
        (lambda payload: payload.update(reason=5), "reason"),
        (lambda payload: payload.update(iterations={}), "iterations"),
        (
            lambda payload: payload.update(inter_iteration_overhead_ms=-0.5),
            "inter_iteration_overhead_ms",
        ),
        (lambda payload: payload.update(harness_overhead_ms="1"), "harness_overhead_ms"),
        (lambda payload: payload.update(env_profile=[]), "env_profile"),
        (lambda payload: _first_step_of(payload).update(step_type="jump"), "тип шага"),
        (lambda payload: _first_step_of(payload).update(step_number=0), "step_number"),
        (lambda payload: _first_step_of(payload).update(ready_wait_ms=-2), "ready_wait_ms"),
        (lambda payload: _first_step_of(payload).update(duration_ms=True), "duration_ms"),
        (
            lambda payload: _first_aggregate_of(payload).update(observations=0),
            "observations",
        ),
        (lambda payload: _first_aggregate_of(payload).update(p95_ms=-1), "p95_ms"),
        (lambda payload: _at_dict(payload, "env_profile").update(mode=7), "mode"),
    ],
)
def test_field_type_violations_rejected(
    mutate: Callable[[dict[str, object]], object], fragment: str
) -> None:
    """Каждая невалидная форма поля — ReportValidationError с путём и причиной (AD-11)."""

    with pytest.raises(ReportValidationError, match=fragment):
        parse_report(_canonical_with(mutate))


# ---------------------------------------- агрегаты наблюдений через прогон


def _step(step_type: str, **fields: object) -> dict[str, object]:
    step: dict[str, object] = {"id": str(uuid.uuid4()), "type": step_type}
    step.update(fields)
    return step


def _scenario_raw(steps: list[dict[str, object]]) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "start_path": "/index.html",
            "viewport": {"width": 1280, "height": 800},
            "steps": steps,
        }
    )


async def _run(raw: str, root: Path, *, repeat: int) -> ReportV1:
    """Здоровый completed-прогон на фейковом гейте против локальных HTML-файлов."""

    (root / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    (root / "a.html").write_text("<html><body>a</body></html>", encoding="utf-8")
    replayer = Replayer(FakeGateway(root), f"file://{root}", step_delay_ms=0)
    runner = BenchmarkRunner(replayer, repeat=repeat, warmup=0, env_profile=ENV_PROFILE)
    return await runner.run(parse_scenario(raw))


async def test_single_observation_min_median_p95_equal(tmp_path: Path) -> None:
    """Шаг исполнен один раз: min = median = p95 = длительность окна шага,
    observations = 1 (матрица I/O, «одно наблюдение»)."""

    raw = _scenario_raw(
        [_step("navigate", value="/a.html"), _step("keypress", key="Enter")]
    )
    report = await _run(raw, tmp_path, repeat=1)

    assert [(agg.step_number, agg.step_type) for agg in report.step_aggregates] == [
        (1, "navigate"),
        (2, "keypress"),
    ]
    first_step = report.iterations[0].steps[0]
    first_aggregate = report.step_aggregates[0]
    assert first_aggregate.observations == 1
    assert first_aggregate.min_ms == first_aggregate.median_ms == first_aggregate.p95_ms
    # Значение агрегата — готовая длительность окна шага (сумма трёх интервалов).
    assert first_aggregate.min_ms == first_step.duration_ms
    second_aggregate = report.step_aggregates[1]
    assert second_aggregate.min_ms == second_aggregate.median_ms == second_aggregate.p95_ms


async def test_multiple_iterations_ordering_and_observations(tmp_path: Path) -> None:
    """Шаг по всем замеряемым итерациям: min ≤ median ≤ p95, observations равен
    числу исполнений шага (матрица I/O, «несколько итераций»)."""

    raw = _scenario_raw(
        [_step("navigate", value="/a.html"), _step("keypress", key="Enter")]
    )
    report = await _run(raw, tmp_path, repeat=3)

    assert len(report.iterations) == 3
    assert [(agg.step_number, agg.step_type) for agg in report.step_aggregates] == [
        (1, "navigate"),
        (2, "keypress"),
    ]
    for aggregate in report.step_aggregates:
        assert aggregate.observations == 3
        assert aggregate.min_ms <= aggregate.median_ms <= aggregate.p95_ms


# --------------------------------------------- отсутствие секретов (NFR-6)


async def test_serialized_report_contains_no_secrets(tmp_path: Path) -> None:
    """Сценарий с маской пароля и «тайным» значением: сериализованный отчёт не
    содержит ни маски, ни значений/целей/ключей сценария, ни cookie/token (R14)."""

    raw = _scenario_raw(
        [
            _step(
                "type",
                targets=[{"kind": "label", "value": "Пароль"}],
                value=MASKED_VALUE,
            ),
            _step("navigate", value="/a.html"),
            _step(
                "type",
                targets=[{"kind": "label", "value": "Карта"}],
                value="hunter2-secret",
            ),
            _step("keypress", key="Enter"),
        ]
    )
    report = await _run(raw, tmp_path, repeat=1)
    text = serialize_report(report)
    lowered = text.lower()

    assert MASKED_VALUE not in text
    assert "hunter2-secret" not in text
    assert "пароль" not in lowered  # цели сценария в отчёт не попадают
    assert '"value"' not in text
    assert '"targets"' not in text
    assert '"key"' not in text
    assert '"coords"' not in text
    assert "cookie" not in lowered
    assert "token" not in lowered


# --------------------------------------- профиль окружения доезжает до JSON


async def test_env_profile_reaches_json_unchanged(tmp_path: Path) -> None:
    """Снапшот окружения, переданный раннеру, попадает в JSON неизменным,
    поле в поле (AD-9; verify тикета)."""

    raw = _scenario_raw([_step("keypress", key="Enter")])
    report = await _run(raw, tmp_path, repeat=1)

    payload = json.loads(serialize_report(report))
    assert payload["env_profile"] == {
        "portal_profile": ENV_PROFILE.portal_profile,
        "portal_url": ENV_PROFILE.portal_url,
        "browser_version": ENV_PROFILE.browser_version,
        "mode": ENV_PROFILE.mode,
        "machine": ENV_PROFILE.machine,
        "python_version": ENV_PROFILE.python_version,
    }


# -------------------------------------------- человекочитаемый stdout-рендер


def test_render_completed_lists_counts_slow_steps_and_profile() -> None:
    """Completed-рендер: исход, время, счёт итераций без срывов, топ медленных
    шагов по медиане (медиана/p95/наблюдения), профиль (адрес, браузер, режим);
    строки причины нет (матрица I/O, «stdout-рендер»)."""

    aggregates = (
        StepAggregate(
            step_number=2, step_type="type", observations=3,
            min_ms=10.0, median_ms=14.0, p95_ms=17.0,
        ),
        StepAggregate(
            step_number=1, step_type="navigate", observations=3,
            min_ms=40.0, median_ms=50.0, p95_ms=60.0,
        ),
        StepAggregate(
            step_number=3, step_type="keypress", observations=3,
            min_ms=1.0, median_ms=2.0, p95_ms=3.0,
        ),
        StepAggregate(
            step_number=4, step_type="click", observations=3,
            min_ms=5.0, median_ms=6.0, p95_ms=7.0,
        ),
    )
    text = render_stdout(_report(step_aggregates=aggregates))

    lines = text.splitlines()
    assert lines[0] == "Исход: completed"
    assert "Причина" not in text
    assert "Настенное время: 125.0 мс" in lines
    assert "Итерации: 1, сорвано 0" in lines
    # Топ медленных — по убыванию медианы; показаны первые три из четырёх
    # (click с медианой 6.0 обгоняет keypress с 2.0, тот не попадает в топ).
    slow_lines = [line for line in lines if line.startswith("  шаг")]
    assert slow_lines == [
        "  шаг 1 (navigate): медиана 50.0 мс, p95 60.0 мс, наблюдений 3",
        "  шаг 2 (type): медиана 14.0 мс, p95 17.0 мс, наблюдений 3",
        "  шаг 4 (click): медиана 6.0 мс, p95 7.0 мс, наблюдений 3",
    ]
    assert "шаг 3 (keypress)" not in text
    assert "Профиль: https://portal.example, Chrome/130, headed" in lines


def test_render_failed_shows_reason_and_abort_count() -> None:
    """Failed-рендер: причина присутствует и читается человеком; секции медленных
    шагов при отсутствии наблюдений нет; сорванная итерация посчитана."""

    text = render_stdout(
        _report(
            outcome=Outcome.FAILED,
            reason="шаг 2: цель css='#btn' не найдена за 5000 мс (FR-22)",
            aborted_iterations=1,
            iterations=(),
            step_aggregates=(),
            wall_time_ms=80.0,
        )
    )

    lines = text.splitlines()
    assert lines[0] == "Исход: failed"
    assert "Причина: шаг 2: цель css='#btn' не найдена за 5000 мс (FR-22)" in lines
    assert "Настенное время: 80.0 мс" in lines
    assert "Итерации: 0, сорвано 1" in lines
    assert "Топ медленных шагов" not in text
    assert "Профиль: https://portal.example, Chrome/130, headed" in lines


def test_render_cancelled_shows_interrupted_reason() -> None:
    """Cancelled-рендер: причина — константа CANCELLED_REASON («interrupted»)."""

    text = render_stdout(
        _report(outcome=Outcome.CANCELLED, reason="interrupted", aborted_iterations=1)
    )

    lines = text.splitlines()
    assert lines[0] == "Исход: cancelled"
    assert "Причина: interrupted" in lines
    assert "Итерации: 1, сорвано 1" in lines


def test_render_skipped_hovers_list_or_none() -> None:
    """Строка пропущенных наведений (follow-up D-2(vii)): при непустом списке —
    счётчик и номера в порядке появления; пустой список — None (строка не
    печатается вовсе)."""

    assert (
        render_skipped_hovers((17, 30)) == "Пропущены наведения: 2 (шаги: 17, 30)."
    )
    assert render_skipped_hovers(()) is None
    assert render_skipped_hovers((5,)) == "Пропущены наведения: 1 (шаги: 5)."


def test_render_materialize_probes_list_or_none() -> None:
    """Строка активаций зонда материализации (follow-up V-1): при непустом
    списке — счётчик и номера шагов; пустой список — None (строка не печатается
    вовсе, stdout прежних прогонов дословен; JSON-отчёт v1 не расширяется)."""

    assert (
        render_materialize_probes((3, 17))
        == "Активирован зонд материализации: 2 (шаги: 3, 17)."
    )
    assert render_materialize_probes(()) is None
    assert render_materialize_probes((9,)) == "Активирован зонд материализации: 1 (шаги: 9)."


def test_report_v2_accepts_editing_step_types() -> None:
    step = replace(_STEP, step_type="double_click")
    aggregate = replace(_AGGREGATE, step_type="dialog")
    iteration = replace(_ITERATION, steps=(step,))
    report = _report(iterations=(iteration,), step_aggregates=(aggregate,))

    canonical = serialize_report(report)

    assert json.loads(canonical)["report_version"] == 2
    assert parse_report(canonical) == report


def test_report_v1_loads_but_rejects_editing_step_types() -> None:
    payload = json.loads(serialize_report(_report()))
    payload["report_version"] = 1

    parsed = parse_report(json.dumps(payload))

    assert parsed == _report()
    assert json.loads(serialize_report(parsed))["report_version"] == 2
    _first_step_of(payload)["step_type"] = "double_click"
    with pytest.raises(ReportValidationError, match="double_click"):
        parse_report(json.dumps(payload))
