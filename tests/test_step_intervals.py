"""Атрибуция интервалов AD-7 на задержках фейкового гейта; бюджет задержки; наблюдатель.

Правило среза (Design Notes): goto и settle — ready_wait, вызовы гейта действия
(включая перебор кандидатов) — action_dispatch, остаток окна шага —
harness_overhead; инвариант суммы структурный. Задержка между шагами потребляет
бюджет: k−1 снов по step_delay_ms/1000 между шагами — ни до первого, ни после
последнего, ни между итерациями; бюджет 0 — снов нет (счётчик на monkeypatch
replayer.time.sleep). События наблюдателя — возвращённая анатомия (FR-19).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from fbg.core.benchmark.anatomy import ProgressObserver, StepTiming
from fbg.core.replayer.replayer import Replayer
from fbg.models.enums import WaitStrategy
from fbg.models.scenario import parse_scenario

from .conftest import FakeGateway


class RecordingObserver:
    """Собирает тики наблюдателя (FR-19).

    Расширенный протокол (история 8) требует и итерационных событий с срывом;
    этому тесту реплеера важны только шаги — остальные методы пустые.
    """

    def __init__(self) -> None:
        self.events: list[StepTiming] = []

    def on_step(self, timing: StepTiming) -> None:
        self.events.append(timing)

    def on_iteration_start(self, index: int, warmup: bool) -> None:
        ...

    def on_iteration_end(self, index: int, wall_ms: float, warmup: bool) -> None:
        ...

    def on_abort(self, reason: str) -> None:
        ...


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


def _replayer(
    gateway: FakeGateway,
    root: Path,
    *,
    step_delay_ms: int = 0,
    observer: ProgressObserver | None = None,
) -> Replayer:
    return Replayer(
        gateway, f"file://{root}", WaitStrategy.LOAD, step_delay_ms=step_delay_ms, observer=observer
    )


def _assert_step_invariant(step: StepTiming) -> None:
    """Инвариант шага: сумма трёх интервалов = длительность; каждый ≥ 0."""

    assert step.duration_ms == (
        step.ready_wait_ms + step.action_dispatch_ms + step.harness_overhead_ms
    )
    assert step.ready_wait_ms >= 0.0
    assert step.action_dispatch_ms >= 0.0
    assert step.harness_overhead_ms >= 0.0


# ------------------------------------------------- атрибуция на задержках фейка


def test_navigate_absorbs_loading_into_ready_wait(tmp_path: Path) -> None:
    """navigate: goto с искусственной загрузкой — ready_wait, action_dispatch = 0.0."""

    _site(tmp_path)
    gateway = FakeGateway(tmp_path)
    gateway.goto_delay_s = 0.05
    scenario = parse_scenario(_raw([_step("navigate", value="/a.html")]))

    result = _replayer(gateway, tmp_path).run_iteration(scenario)

    assert len(result.steps) == 1
    step = result.steps[0]
    assert step.step_number == 1
    assert step.step_type.value == "navigate"
    assert step.action_dispatch_ms == 0.0  # у navigate нет гейт-вызова действия
    assert step.ready_wait_ms >= 45.0  # загрузка поглощена готовностью
    assert step.harness_overhead_ms < step.ready_wait_ms  # остаток окна мал
    _assert_step_invariant(step)
    # Возврат на start_path тоже ждал загрузку — его время входит в итерацию (FR-13).
    assert result.return_start_ms >= 45.0


def test_action_gate_call_absorbed_into_action_dispatch(tmp_path: Path) -> None:
    """click/keypress с задержкой гейта: action_dispatch поглощает вызов,
    ready_wait = 0.0 — переходов не наблюдалось (матрица I/O)."""

    _site(tmp_path)
    gateway = FakeGateway(tmp_path)
    gateway.action_delay_s = 0.04
    scenario = parse_scenario(
        _raw([_step("click", targets=[{"kind": "css", "value": "#btn"}]), _step("keypress", key="Enter")])
    )

    result = _replayer(gateway, tmp_path).run_iteration(scenario)

    click, key = result.steps
    assert click.ready_wait_ms == 0.0
    assert click.action_dispatch_ms >= 39.0
    assert click.harness_overhead_ms < click.action_dispatch_ms
    assert key.ready_wait_ms == 0.0
    assert key.action_dispatch_ms >= 39.0
    for step in result.steps:
        _assert_step_invariant(step)


def test_candidate_retry_counts_into_action_dispatch(tmp_path: Path) -> None:
    """Перебор кандидатов остаётся в action_dispatch (правило среза AD-7):
    каждая попытка спит 30 мс, две попытки дают ≈ 60 мс dispatch при нулевом ready."""

    _site(tmp_path)
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:призрак"})
    gateway.action_delay_s = 0.03
    scenario = parse_scenario(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "призрак"},
                        {"kind": "css", "value": "#btn"},
                    ],
                )
            ]
        )
    )

    result = _replayer(gateway, tmp_path).run_iteration(scenario)

    step = result.steps[0]
    assert step.action_dispatch_ms >= 55.0
    assert step.ready_wait_ms == 0.0
    _assert_step_invariant(step)


def test_settle_after_observed_transition_lands_in_ready_wait(tmp_path: Path) -> None:
    """Наблюдаемый переход добавляет settle в ready_wait поверх dispatch клика."""

    _site(tmp_path)
    gateway = FakeGateway(tmp_path)
    gateway.pending_transitions = 1
    gateway.settle_delay_s = 0.03
    scenario = parse_scenario(_raw([_step("click", targets=[{"kind": "css", "value": "#btn"}])]))

    result = _replayer(gateway, tmp_path).run_iteration(scenario)

    step = result.steps[0]
    assert step.ready_wait_ms >= 25.0  # settle поглощён ready_wait
    assert 0.0 < step.action_dispatch_ms < step.ready_wait_ms  # гейт-вызов тоже был
    assert step.duration_ms == (
        step.ready_wait_ms + step.action_dispatch_ms + step.harness_overhead_ms
    )
    assert gateway.consumed == [1]


def test_structural_invariant_across_all_step_types(tmp_path: Path) -> None:
    """На шагах всех типов: инвариант суммы, суммы анатомии итерации по свойствам."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("navigate", value="/a.html"),
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
                _step("type", targets=[{"kind": "label", "value": "Логин"}], value="текст"),
                _step("keypress", key="Enter"),
                _step("scroll", coords={"x": 0, "y": 600}),
                _step("hover", targets=[{"kind": "placeholder", "value": "искать"}]),
                _step(
                    "drag_and_drop",
                    coords={"from_x": 10, "from_y": 20, "to_x": 30, "to_y": 40},
                ),
            ]
        )
    )

    result = _replayer(FakeGateway(tmp_path), tmp_path).run_iteration(scenario)

    assert [s.step_number for s in result.steps] == list(range(1, 8))
    for step in result.steps:
        _assert_step_invariant(step)
    # Суммы итерации — свойства над теми же шагами.
    assert result.ready_wait_ms == sum(s.ready_wait_ms for s in result.steps)
    assert result.action_dispatch_ms == sum(s.action_dispatch_ms for s in result.steps)
    assert result.harness_overhead_ms == sum(s.harness_overhead_ms for s in result.steps)
    assert result.steps_duration_ms == sum(s.duration_ms for s in result.steps)
    assert result.total_ms == result.return_start_ms + result.steps_duration_ms


# ------------------------------------------------------- бюджет задержки шагов


def test_step_delay_budget_sleeps_between_steps_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Бюджет 50 мс, k шагов → k−1 снов по 0.05 c между шагами."""

    calls: list[float] = []

    def counting_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr("fbg.core.replayer.replayer.time.sleep", counting_sleep)
    _site(tmp_path)
    scenario = parse_scenario(
        _raw([_step("keypress", key="Tab"), _step("keypress", key="Enter"), _step("keypress", key="Esc")])
    )

    _replayer(FakeGateway(tmp_path), tmp_path, step_delay_ms=50).run_iteration(scenario)

    assert calls == [50 / 1000.0, 50 / 1000.0]


def test_zero_budget_never_sleeps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Бюджет 0 — ни одного сна (матрица I/O)."""

    calls: list[float] = []

    def counting_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr("fbg.core.replayer.replayer.time.sleep", counting_sleep)
    _site(tmp_path)
    scenario = parse_scenario(_raw([_step("keypress", key="Tab"), _step("keypress", key="Enter")]))

    _replayer(FakeGateway(tmp_path), tmp_path, step_delay_ms=0).run_iteration(scenario)

    assert calls == []


def test_delay_not_between_iterations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Задержка внутри итерации между шагами; между итерациями снов нет: две
    итерации двухшагового сценария — ровно два сна (по одному на итерацию)."""

    calls: list[float] = []

    def counting_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr("fbg.core.replayer.replayer.time.sleep", counting_sleep)
    _site(tmp_path)
    scenario = parse_scenario(_raw([_step("keypress", key="Tab"), _step("keypress", key="Enter")]))
    replayer = _replayer(FakeGateway(tmp_path), tmp_path, step_delay_ms=50)

    replayer.run_iteration(scenario)
    replayer.run_iteration(scenario)

    assert calls == [50 / 1000.0, 50 / 1000.0]


# ------------------------------------------------------------------ наблюдатель


def test_observer_events_equal_returned_anatomy(tmp_path: Path) -> None:
    """Событие на каждый завершённый шаг в порядке исполнения; события — те же
    значения, что вернула run_iteration (FR-19)."""

    _site(tmp_path)
    scenario = parse_scenario(
        _raw([_step("navigate", value="/a.html"), _step("keypress", key="Enter")])
    )
    observer = RecordingObserver()

    result = _replayer(FakeGateway(tmp_path), tmp_path, observer=observer).run_iteration(scenario)

    assert observer.events == list(result.steps)
    assert all(got is expected for got, expected in zip(observer.events, result.steps, strict=True))
    assert [e.step_number for e in observer.events] == [1, 2]
