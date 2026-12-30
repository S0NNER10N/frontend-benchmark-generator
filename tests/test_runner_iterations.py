"""Матрица I/O истории «Раннер итераций»: цикл warmup+repeat, накладные, срывы.

Юниты на FakeGateway без браузера: warmup исполняются полностью подряд до
замеряемых и вне всех метрик (AD-7, TF-13); тождество межитерационных
накладных; срывы (RunAborted, AD-8) в warmup и в замере и Ctrl+C в обоих
местах дают частичные отчёты wall 0.0 / wall > 0 с сохранением завершённых
шагов сорванной итерации; наблюдатель тикает и во время прогрева (FR-19).
Дополнение истории отчёта: полный ReportV1 для всех исходов — причина,
сорванные итерации, агрегаты шагов (шаги сорванной замеряемой итерации учтены,
шаги прогрева вне агрегатов), профиль окружения доезжает тем же объектом (AD-9).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fbg.core.benchmark.anatomy import ProgressObserver, StepTiming
from fbg.core.benchmark.errors import CANCELLED_REASON
from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.replayer.replayer import Replayer
from fbg.models.report import EnvProfile, Outcome, parse_report, serialize_report
from fbg.models.scenario import Target, parse_scenario
from fbg.platform.session import TargetNotFound

from .conftest import FakeGateway

#: Снапшот окружения для всех конструкций раннера в этом модуле (AD-9):
#: cli собирает его один раз после подтверждения входа и передаёт вниз.
_ENV_PROFILE = EnvProfile(
    portal_profile="dev",
    portal_url="https://portal.example",
    browser_version="fake-chrome/1.0",
    mode="headed",
    machine="Linux-test-x86_64",
    python_version="3.11.9",
)


class RecordingObserver:
    """Собирает события наблюдателя для проверок порядка и полноты (FR-19, NFR-5).

    Хронология kinds (timeline) + отдельные списки по видам событий: порядок
    старта/завершения итераций и срыва проверяется по timeline, содержимое —
    по спискам.
    """

    def __init__(self) -> None:
        self.timeline: list[str] = []
        self.iteration_starts: list[tuple[int, bool]] = []
        self.iteration_ends: list[tuple[int, float, bool]] = []
        self.aborts: list[str] = []
        self.steps: list[StepTiming] = []

    def on_step(self, timing: StepTiming) -> None:
        self.timeline.append("step")
        self.steps.append(timing)

    def on_iteration_start(self, index: int, warmup: bool) -> None:
        self.timeline.append("iteration_start")
        self.iteration_starts.append((index, warmup))

    def on_iteration_end(self, index: int, wall_ms: float, warmup: bool) -> None:
        self.timeline.append("iteration_end")
        self.iteration_ends.append((index, wall_ms, warmup))

    def on_abort(self, reason: str) -> None:
        self.timeline.append("abort")
        self.aborts.append(reason)


def _step(step_type: str, **fields: object) -> dict[str, object]:
    step: dict[str, object] = {"id": str(uuid.uuid4()), "type": step_type}
    step.update(fields)
    return step


def _raw(steps: list[dict[str, object]]) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "start_path": "/index.html",
            "viewport": {"width": 1280, "height": 800},
            "steps": steps,
        }
    )


def _site(root: Path) -> None:
    (root / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    (root / "a.html").write_text("<html><body>a</body></html>", encoding="utf-8")


def _runner(
    gateway: FakeGateway,
    root: Path,
    *,
    repeat: int,
    warmup: int,
    observer: ProgressObserver | None = None,
) -> BenchmarkRunner:
    replayer = Replayer(
        gateway, f"file://{root}", step_delay_ms=0, observer=observer
    )
    return BenchmarkRunner(
        replayer, repeat=repeat, warmup=warmup, env_profile=_ENV_PROFILE, observer=observer
    )


# ------------------------------------------------------- цикл warmup + repeat


async def test_warmup_then_repeat_full_executions_metrics_only_measured(tmp_path: Path) -> None:
    """repeat=3, warmup=1: 4 полных исполнения, метрик ровно 3 записи;
    warmup идут подряд до замеряемых и вне всех метрик (AD-7, матрица I/O)."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw([_step("navigate", value="/a.html"), _step("keypress", key="Enter")])
    )
    gateway = FakeGateway(tmp_path)
    observer = RecordingObserver()
    runner = _runner(gateway, tmp_path, repeat=3, warmup=1, observer=observer)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.COMPLETED
    assert report.wall_time_ms > 0
    # Всего исполнений = warmup + repeat = 4; каждое начинается возвратом на start_path.
    start = f"file://{tmp_path}/index.html"
    urls = [url for url, _ in gateway.visited]
    assert urls == [start, f"file://{tmp_path}/a.html"] * 4
    # Прогрев исполняется полностью: каждое из 4 исполнений нажало клавишу.
    assert len(gateway.keys_pressed) == 4
    # Метрика — ровно repeat записей; warmup вне всех метрик.
    assert len(runner.iteration_ms) == 3
    assert len(runner.iterations) == 3
    # Тики наблюдателя идут и во время warmup: 4 исполнения × 2 шага в порядке шагов.
    assert [t.step_number for t in observer.steps] == [1, 2] * 4


def test_fresh_runner_publishes_empty_data(tmp_path: Path) -> None:
    """До прогона: метрик нет, анатомии нет, накладные 0.0, частичных шагов нет,
    причины срыва нет (None)."""

    gateway = FakeGateway(tmp_path)
    runner = _runner(gateway, tmp_path, repeat=2, warmup=0)
    assert runner.iteration_ms == ()
    assert runner.iterations == ()
    assert runner.inter_iteration_overhead_ms == 0.0
    assert runner.harness_overhead_ms == 0.0
    assert runner.partial_steps == ()
    assert runner.abort_reason is None


# ------------------------------------------ межитерационные накладные (AD-7)


async def test_inter_iteration_overhead_identity_on_completed_run(tmp_path: Path) -> None:
    """Σ per-iteration меньше настенного ровно на inter_iteration_overhead_ms ≥ 0."""

    _site(tmp_path)
    scenario = parse_scenario(_raw([_step("keypress", key="Tab")]))
    runner = _runner(FakeGateway(tmp_path), tmp_path, repeat=3, warmup=1)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.COMPLETED
    expected = report.wall_time_ms - sum(runner.iteration_ms)
    assert runner.inter_iteration_overhead_ms == expected  # одно и то же значение wall
    assert runner.inter_iteration_overhead_ms >= 0.0


async def test_inter_iteration_overhead_identity_on_aborted_run(tmp_path: Path) -> None:
    """Тождество накладных держится и на частичном прогоне (wall > 0)."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("keypress", key="Tab"),
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            ]
        )
    )
    # Без прогрева: первая замеряемая проходит (клик 1), вторая срывается (клик 2).
    gateway = FlakyClickGateway(tmp_path, ok_clicks=1)
    runner = _runner(gateway, tmp_path, repeat=2, warmup=0)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.FAILED
    assert report.wall_time_ms > 0
    assert len(runner.iteration_ms) == 1
    expected = report.wall_time_ms - sum(iteration.wall_ms for iteration in report.iterations)
    assert runner.inter_iteration_overhead_ms == expected
    assert runner.inter_iteration_overhead_ms >= 0.0


# ------------------------------------------------------------ срывы (AD-8)


async def test_abort_during_warmup_zero_wall_no_metrics_partial_steps_kept(tmp_path: Path) -> None:
    """RunAborted в прогреве: failed, wall_time_ms = 0.0, метрик нет;
    частичные шаги прогрева доступны, но overhead замеряемых шагов не пополняют."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
                _step("keypress", key="Tab"),
                _step("click", targets=[{"kind": "css", "value": "#missing"}]),
            ]
        )
    )
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"css:#missing"})
    runner = _runner(gateway, tmp_path, repeat=2, warmup=1)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.FAILED
    assert report.wall_time_ms == 0.0  # метрика не начиналась
    assert runner.iteration_ms == ()
    assert runner.iterations == ()
    assert runner.inter_iteration_overhead_ms == 0.0
    assert runner.harness_overhead_ms == 0.0  # прогревочные шаги не считаются
    # Единственное исполнение (прогрев) успело завершить шаги 1–2 перед срывом на шаге 3.
    assert [s.step_number for s in runner.partial_steps] == [1, 2]
    assert [s.step_type.value for s in runner.partial_steps] == ["click", "keypress"]
    # Причина сорванного прогрева установлена даже при wall 0.0 (матрица I/O).
    assert runner.abort_reason is not None
    assert "шаг 3" in runner.abort_reason
    # Отчёт срыва в прогреве: причина в поле, итераций нет, агрегаты пусты —
    # шаги прогрева вне метрик отчёта (AD-7), сорванная итерация посчитана (AD-9).
    assert report.aborted_iterations == 1
    assert report.reason == runner.abort_reason
    assert report.iterations == ()
    assert report.step_aggregates == ()


class FlakyClickGateway(FakeGateway):
    """Клик проходит первые ``ok_clicks`` раз, дальше — TargetNotFound (сорванный шаг)."""

    def __init__(self, root: Path, ok_clicks: int) -> None:
        super().__init__(root)
        self._ok_clicks = ok_clicks
        self._click_calls = 0

    async def click(
        self,
        target: Target,
        timeout_ms: int,
        *,
        hint: str | None = None,
        choice: bool = False,
        expect_texts: Sequence[str] = (),
        popup_scope: str | None = None,
    ) -> None:
        self._click_calls += 1
        if self._click_calls > self._ok_clicks:
            raise TargetNotFound(f"цель {target.kind.value}={target.value!r} не найдена")
        await super().click(
            target,
            timeout_ms,
            hint=hint,
            choice=choice,
            expect_texts=expect_texts,
            popup_scope=popup_scope,
        )


async def test_abort_in_measured_iteration_keeps_partial_steps_and_overhead(tmp_path: Path) -> None:
    """RunAborted на итерации 2 из 3: failed, wall > 0, iteration_ms — 1 запись;
    завершённые шаги сорванной итерации сохранены и входят в суммарный overhead."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("keypress", key="Tab"),
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            ]
        )
    )
    # warmup (клик 1) и первая замеряемая (клик 2) проходят; вторая замеряемая срывается.
    gateway = FlakyClickGateway(tmp_path, ok_clicks=2)
    runner = _runner(gateway, tmp_path, repeat=3, warmup=1)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.FAILED
    assert report.wall_time_ms > 0
    assert len(runner.iteration_ms) == 1
    assert len(runner.iterations) == 1
    # Сорванная (вторая) замеряемая итерация успела завершить шаг 1.
    assert [s.step_number for s in runner.partial_steps] == [1]
    assert runner.partial_steps[0].step_type.value == "keypress"
    # Overhead: шаги завершённой итерации + завершённые шаги сорванной (не теряются, AD-9).
    completed = runner.iterations[0]
    partial = runner.partial_steps[0]
    assert runner.harness_overhead_ms == (
        completed.harness_overhead_ms + partial.harness_overhead_ms
    )
    expected = report.wall_time_ms - sum(iteration.wall_ms for iteration in report.iterations)
    assert runner.inter_iteration_overhead_ms == expected
    # Отчёт срыва замеряемой фазы: причина — дословное сообщение RunAborted,
    # сорванная итерация посчитана, шаги сорванной итерации в агрегатах (AD-9).
    assert report.aborted_iterations == 1
    assert report.reason == runner.abort_reason
    assert "шаг 2" in (report.reason or "")
    assert len(report.iterations) == 2
    assert [step.step_number for step in report.iterations[-1].steps] == [1]
    assert report.iterations[-1].duration_ms == partial.duration_ms
    assert report.iterations[-1].wall_ms >= partial.duration_ms
    assert [(agg.step_number, agg.step_type, agg.observations) for agg in report.step_aggregates] == [
        (1, "keypress", 2),  # шаг 1 исполнен в завершённой и в сорванной итерациях
        (2, "click", 1),  # шаг 2 сорван: одно наблюдение от завершённой итерации
    ]


async def test_aborted_measured_iteration_round_trips_completed_step_metrics(
    tmp_path: Path,
) -> None:
    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("keypress", key="Tab", duration_ms=25.0),
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#missing"}],
                    duration_ms=40.0,
                ),
                _step("keypress", key="Enter", duration_ms=30.0),
            ]
        )
    )
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"css:#missing"})
    runner = _runner(gateway, tmp_path, repeat=1, warmup=0)

    report = await runner.run(scenario)
    restored = parse_report(serialize_report(report))

    assert restored == report
    assert restored.outcome is Outcome.FAILED
    assert len(restored.iterations) == 1
    iteration = restored.iterations[0]
    assert [step.step_number for step in iteration.steps] == [1]
    step = iteration.steps[0]
    assert step.recorded_duration_ms == 25.0
    assert step.duration_delta_ms == step.duration_ms - 25.0
    assert iteration.recorded_duration_ms == 25.0
    assert iteration.duration_ms is not None
    assert iteration.duration_delta_ms == iteration.duration_ms - 25.0
    assert restored.duration_ms == iteration.duration_ms
    assert restored.recorded_duration_ms == 25.0
    assert restored.duration_delta_ms == iteration.duration_delta_ms
    assert restored.duration_delta_ms != step.duration_ms - 95.0
    assert iteration.duration_ms is not None
    assert iteration.wall_ms >= iteration.duration_ms


# ------------------------------------------------- причина частичного отчёта (AD-8)


async def test_failed_reason_carries_run_aborted_message(tmp_path: Path) -> None:
    """Failed при исчерпании целей: abort_reason — дословное сообщение RunAborted
    с «шаг N» и перечнем проверенных кандидатов (человекочитаемое, AD-8)."""

    _site(tmp_path)
    scenario = parse_scenario(_raw([_step("click", targets=[{"kind": "css", "value": "#missing"}])]))
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"css:#missing"})
    runner = _runner(gateway, tmp_path, repeat=1, warmup=0)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.FAILED
    assert runner.abort_reason is not None
    assert "шаг 1" in runner.abort_reason
    assert "css='#missing'" in runner.abort_reason


class SwitchableClickGateway(FakeGateway):
    """Клик срывается TargetNotFound, пока включён ``fail``; иначе исполняется штатно."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.fail = True

    async def click(
        self,
        target: Target,
        timeout_ms: int,
        *,
        hint: str | None = None,
        choice: bool = False,
        expect_texts: Sequence[str] = (),
        popup_scope: str | None = None,
    ) -> None:
        if self.fail:
            raise TargetNotFound(f"цель {target.kind.value}={target.value!r} не найдена")
        await super().click(
            target,
            timeout_ms,
            hint=hint,
            choice=choice,
            expect_texts=expect_texts,
            popup_scope=popup_scope,
        )


async def test_new_run_overwrites_previous_abort_reason(tmp_path: Path) -> None:
    """Новый run() начинает с чистым снимком опубликованных данных: причина
    aborted-прогона перезаписывается успешным прогоном того же раннера (None),
    частичные шаги и метрики первого прогона не переживают — накладные сходятся
    без отрицательного зазора."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("keypress", key="Tab"),
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            ]
        )
    )
    gateway = SwitchableClickGateway(tmp_path)
    runner = _runner(gateway, tmp_path, repeat=1, warmup=0)

    first = await runner.run(scenario)
    assert first.outcome is Outcome.FAILED
    assert runner.abort_reason is not None and "шаг 2" in runner.abort_reason
    # Сорванная итерация успела завершить keypress — частичный шаг есть.
    assert [s.step_number for s in runner.partial_steps] == [1]
    assert first.aborted_iterations == 1

    gateway.fail = False
    second = await runner.run(scenario)
    assert second.outcome is Outcome.COMPLETED
    assert runner.abort_reason is None
    # Снапшот второго прогона чист: частичные шаги и метрики первого не переживают.
    assert runner.partial_steps == ()
    assert len(runner.iteration_ms) == 1
    assert runner.inter_iteration_overhead_ms >= 0.0
    # Новый прогон перезаписывает и поля отчёта прерванного (AD-8/AD-9).
    assert second.reason is None
    assert second.aborted_iterations == 0


async def test_overhead_property_during_second_run_abort_has_no_stale_wall(tmp_path: Path) -> None:
    """Сброс _wall_ms в начале run(): свойство inter_iteration_overhead_ms,
    прочитанное во время срыва повторного прогона (observer on_abort), не
    наследует стену завершённого первого прогона — итерации нового ещё пусты."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("keypress", key="Tab"),
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            ]
        )
    )
    gateway = SwitchableClickGateway(tmp_path)
    gateway.fail = False
    reads: list[float] = []

    class OverheadReader(RecordingObserver):
        runner_ref: BenchmarkRunner | None = None

        def on_abort(self, reason: str) -> None:
            super().on_abort(reason)
            if self.runner_ref is not None:
                reads.append(self.runner_ref.inter_iteration_overhead_ms)

    observer = OverheadReader()
    runner = _runner(gateway, tmp_path, repeat=1, warmup=0, observer=observer)
    observer.runner_ref = runner
    first = await runner.run(scenario)
    assert first.outcome is Outcome.COMPLETED
    assert first.wall_time_ms > 0.0

    gateway.fail = True
    second = await runner.run(scenario)
    assert second.outcome is Outcome.FAILED
    assert reads and reads[-1] == 0.0


# ------------------------------------------------------------- Ctrl+C (AD-8)


class InterruptingKeypressGateway(FakeGateway):
    """N-е page-нажатие поднимает KeyboardInterrupt — имитация Ctrl+C внутри шага."""

    def __init__(self, root: Path, interrupt_on: int) -> None:
        super().__init__(root)
        self._interrupt_on = interrupt_on
        self._key_calls = 0

    async def press_key(self, key: str) -> None:
        self._key_calls += 1
        if self._key_calls == self._interrupt_on:
            raise KeyboardInterrupt
        await super().press_key(key)


async def test_keyboard_interrupt_in_warmup_gives_cancelled_zero_wall(tmp_path: Path) -> None:
    """Ctrl+C в прогреве: cancelled, wall 0.0, метрик нет; успевший завершиться
    шаг прерванной итерации сохранён."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
                _step("keypress", key="Enter"),
            ]
        )
    )
    gateway = InterruptingKeypressGateway(tmp_path, interrupt_on=1)  # первый keypress — в warmup
    runner = _runner(gateway, tmp_path, repeat=2, warmup=1)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.CANCELLED
    assert report.wall_time_ms == 0.0
    assert runner.iteration_ms == ()
    assert runner.iterations == ()
    assert [s.step_number for s in runner.partial_steps] == [1]
    assert runner.partial_steps[0].step_type.value == "click"
    # Причина прерванного прогрева — каноничная константа (AD-8).
    assert runner.abort_reason == CANCELLED_REASON
    # В отчёте: та же причина, сорванная итерация посчитана, агрегатов нет.
    assert report.reason == CANCELLED_REASON
    assert report.aborted_iterations == 1
    assert report.iterations == ()
    assert report.step_aggregates == ()


async def test_keyboard_interrupt_in_measured_iteration_gives_cancelled_partial(
    tmp_path: Path,
) -> None:
    """Ctrl+C в замере: cancelled, wall > 0, одна завершённая итерация в метрике."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
                _step("keypress", key="Enter"),
            ]
        )
    )
    # Вызовы keypress: warmup (1), замеряемая 1 (2), замеряемая 2 (3) — прерывание там.
    gateway = InterruptingKeypressGateway(tmp_path, interrupt_on=3)
    runner = _runner(gateway, tmp_path, repeat=3, warmup=1)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.CANCELLED
    assert report.wall_time_ms > 0
    assert len(runner.iteration_ms) == 1
    assert len(runner.iterations) == 1
    # Прерванная итерация успела завершить клик (шаг 1) до keypress.
    assert [s.step_number for s in runner.partial_steps] == [1]
    assert runner.partial_steps[0].step_type.value == "click"
    assert runner.abort_reason == CANCELLED_REASON
    # Отчёт Ctrl+C в замере: причина-константа, сорванная итерация посчитана,
    # шаг сорванной итерации вошёл в агрегат шага 1 (два наблюдения, AD-9).
    assert report.reason == CANCELLED_REASON
    assert report.aborted_iterations == 1
    assert len(report.iterations) == 2
    assert [step.step_number for step in report.iterations[-1].steps] == [1]
    assert [(agg.step_number, agg.observations) for agg in report.step_aggregates] == [
        (1, 2),  # клик: завершённая итерация + завершённый шаг прерванной
        (2, 1),  # keypress: только завершённая итерация
    ]


class InterruptingReadinessGateway(FakeGateway):
    async def wait_ready(self) -> None:
        raise KeyboardInterrupt


async def test_keyboard_interrupt_from_readiness_gives_cancelled_reason(tmp_path: Path) -> None:
    _site(tmp_path)
    scenario = parse_scenario(_raw([_step("click", targets=[{"kind": "css", "value": "#btn"}])]))
    runner = _runner(InterruptingReadinessGateway(tmp_path), tmp_path, repeat=1, warmup=0)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.CANCELLED
    assert runner.abort_reason == CANCELLED_REASON
    # Отчёт Ctrl+C из readiness: причина-константа доезжает в поле reason (AD-8/AD-9).
    assert report.reason == CANCELLED_REASON
    assert report.aborted_iterations == 1


# ------------------------- события наблюдателя итераций и срыва (NFR-5, история 8)


async def test_observer_event_order_with_through_indices(tmp_path: Path) -> None:
    """Порядок событий: старт → шаги → завершение каждой итерации; прогрев раньше
    замеряемых; индексы сквозные по прогону (прогрев 0, замеряемые продолжают);
    wall_ms события завершения замеряемой итерации — те же записи, что в метрике."""

    _site(tmp_path)
    scenario = parse_scenario(_raw([_step("navigate", value="/a.html")]))
    observer = RecordingObserver()
    runner = _runner(FakeGateway(tmp_path), tmp_path, repeat=2, warmup=1, observer=observer)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.COMPLETED
    # Каждая итерация обёрнута стартом/завершением, шаг внутри.
    assert observer.timeline == [
        "iteration_start",
        "step",
        "iteration_end",
        "iteration_start",
        "step",
        "iteration_end",
        "iteration_start",
        "step",
        "iteration_end",
    ]
    # Индексы сквозные: одна нумерация через прогрев и замер.
    assert observer.iteration_starts == [(0, True), (1, False), (2, False)]
    assert [(index, warmup) for index, _ms, warmup in observer.iteration_ends] == [
        (0, True),
        (1, False),
        (2, False),
    ]
    # wall_ms события завершения — то же значение, что записи главной метрики.
    measured_ends = [ms for _index, ms, warmup in observer.iteration_ends if not warmup]
    assert measured_ends == list(runner.iteration_ms)
    assert all(ms > 0.0 for _index, ms, _warmup in observer.iteration_ends)


async def test_observer_abort_carries_run_aborted_message(tmp_path: Path) -> None:
    """Срыв шага: on_abort с дословным сообщением RunAborted (то же значение, что
    abort_reason); сорванная итерация события завершения не получает."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("keypress", key="Tab"),
                _step("click", targets=[{"kind": "css", "value": "#missing"}]),
            ]
        )
    )
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"css:#missing"})
    observer = RecordingObserver()
    runner = _runner(gateway, tmp_path, repeat=1, warmup=0, observer=observer)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.FAILED
    assert observer.aborts == [runner.abort_reason]
    assert observer.aborts[0] is not None
    assert "шаг 2" in observer.aborts[0]
    # Итерация закрылась событием срыва, а не завершения.
    assert observer.timeline[-1] == "abort"
    assert observer.timeline == ["iteration_start", "step", "abort"]
    assert observer.iteration_ends == []


async def test_observer_abort_carries_cancelled_reason_on_ctrl_c(tmp_path: Path) -> None:
    """Ctrl+C внутри шага: on_abort с каноничной константой CANCELLED_REASON (AD-8)."""

    _site(tmp_path)
    scenario = parse_scenario(_raw([_step("keypress", key="Enter")]))
    observer = RecordingObserver()
    runner = _runner(
        InterruptingKeypressGateway(tmp_path, interrupt_on=1),
        tmp_path,
        repeat=1,
        warmup=0,
        observer=observer,
    )

    report = await runner.run(scenario)

    assert report.outcome is Outcome.CANCELLED
    assert observer.aborts == [CANCELLED_REASON]
    assert observer.timeline[-1] == "abort"


# ------------------------------------------ отчёт прогона для всех исходов (AD-9)


async def test_completed_report_carries_full_contract(tmp_path: Path) -> None:
    """Completed-отчёт: причина null, сорванных нет; итерации с wall_ms попарно
    из iteration_ms и шагами только замеряемых исполнений; агрегаты по шагам
    с числом наблюдений; профиль доезжает тем же объектом; метка времени
    начала run() разбирается как ISO-8601 UTC."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw([_step("keypress", key="Tab"), _step("keypress", key="Enter")])
    )
    runner = _runner(FakeGateway(tmp_path), tmp_path, repeat=3, warmup=1)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.COMPLETED
    assert report.reason is None
    assert report.aborted_iterations == 0
    # Ровно repeat итераций: прогревочные исполнения в отчёте не участвуют.
    assert len(report.iterations) == 3
    assert [it.wall_ms for it in report.iterations] == list(runner.iteration_ms)
    assert all(len(it.steps) == 2 for it in report.iterations)
    assert [
        (agg.step_number, agg.step_type, agg.observations) for agg in report.step_aggregates
    ] == [(1, "keypress", 3), (2, "keypress", 3)]
    for agg in report.step_aggregates:
        assert agg.min_ms <= agg.median_ms <= agg.p95_ms
    assert report.inter_iteration_overhead_ms == runner.inter_iteration_overhead_ms
    assert report.harness_overhead_ms == runner.harness_overhead_ms
    # Неизменяемый снапшот окружения доезжает до отчёта тем же объектом (AD-9).
    assert report.env_profile is _ENV_PROFILE
    stamp = datetime.fromisoformat(report.started_at)
    assert stamp.utcoffset() == timedelta(0)
    assert stamp <= datetime.now(UTC)


# ------------------------------------------------------------- валидация ручек


def test_warmup_below_zero_rejected(tmp_path: Path) -> None:
    """Отрицательный warmup отвергается конструктором, стиль repeat (AD-10)."""

    with pytest.raises(ValueError):
        _runner(FakeGateway(tmp_path), tmp_path, repeat=1, warmup=-1)
