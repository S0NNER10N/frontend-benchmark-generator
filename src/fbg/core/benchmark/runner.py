"""Раннер бенчмарк-прогона: цикл warmup + repeat, анатомия замера, fail-fast (AD-7, AD-8).

Ровно один обработчик прерываний — здесь: RunAborted (срыв шага) и KeyboardInterrupt
(Ctrl+C) дают частичный отчёт с исходом failed/cancelled и причиной; сам раннер
файл отчёта не пишет — накопленные данные уходят в reporting (AD-8, AD-9).
Причина канонизируется: failed — дословное человекочитаемое сообщение RunAborted
(уже с «шаг N»), cancelled — фиксированная константа CANCELLED_REASON. Для всех
исходов раннер собирает полный отчёт из уже публикуемых данных (форма —
models.report, AD-9): метку времени старта run(), причину, число сорванных
итераций, per-iteration/per-step тайминги, агрегаты шагов min/медиана/p95
с числом наблюдений и неизменяемый снапшот профиля окружения, полученный от cli.
Пуля исполняет warmup подряд до замеряемых и вне всех метрик: полные исполнения,
результаты отбрасываются, таймер главной метрики стартует после них (TF-13, FR-16);
срыв или прерывание в прогреве дают wall_time_ms = 0.0 — метрика не начиналась,
а их шаги в агрегаты не входят (прогрев вне метрик, AD-7). Замеряемые итерации
дают главную метрику — настенное время N итераций (FR-17), per-iteration времена
и анатомию итераций (AD-7); расхождение Σ per-iteration с настенным временем —
межитерационные накладные; завершённые шаги сорванной замеряемой итерации не
теряются — они пополняют iterations[], overhead и агрегаты (AD-9); сравнение
незавершённой итерации с записью ограничено её завершёнными шагами.
"""

from __future__ import annotations

import math
import statistics
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime

from fbg.core.benchmark.anatomy import IterationTiming, ProgressObserver, StepTiming
from fbg.core.benchmark.errors import CANCELLED_REASON, RunAborted
from fbg.core.replayer.replayer import Replayer
from fbg.models.report import (
    EnvProfile,
    IterationReport,
    Outcome,
    ReportV1,
    StepAggregate,
    StepReport,
)
from fbg.models.scenario import Scenario


class BenchmarkRunner:
    """Ведёт цикл warmup + repeat над реплеем.

    Главная метрика — настенное время N замеряемых итераций (FR-17); таймер
    стартует после прогрева (TF-13). Всего исполнений = warmup + repeat,
    warmup идут подряд до замеряемых (AD-7). Профиль окружения приходит от cli
    неизменяемым снапшотом (собран один раз после подтверждения входа, AD-9)
    и доезжает до отчёта тем же объектом. Опциональный наблюдатель прогресса
    (история 8) получает события старта/завершения каждой итерации и срыва —
    вне окон замера; None — прежнее поведение без вызовов. Первой итерации
    разрешается использовать уже открытый точный start_path без перезагрузки.
    """

    def __init__(
        self,
        replayer: Replayer,
        *,
        repeat: int,
        warmup: int,
        env_profile: EnvProfile,
        observer: ProgressObserver | None = None,
    ) -> None:
        if repeat < 1:
            raise ValueError(f"число итераций должно быть >= 1, получено: {repeat}")
        if warmup < 0:
            raise ValueError(
                f"число прогревочных итераций должно быть >= 0, получено: {warmup}"
            )
        self._replayer = replayer
        self._repeat = repeat
        self._warmup = warmup
        self._env_profile = env_profile
        self._observer = observer
        self._iteration_ms: list[float] = []
        self._iterations: list[IterationTiming] = []
        self._harness_overhead_ms = 0.0
        self._partial_steps: tuple[StepTiming, ...] = ()
        self._partial_wall_ms = 0.0
        self._wall_ms = 0.0
        self._abort_reason: str | None = None
        self._aborted_iterations = 0

    @property
    def iteration_ms(self) -> tuple[float, ...]:
        """Длительности завершённых замеряемых итераций, мс. Вместе с
        длительностью сорванной итерации отчёта расходятся с настенным временем
        ровно на межитерационные накладные (inter_iteration_overhead_ms).
        """

        return tuple(self._iteration_ms)

    @property
    def iterations(self) -> tuple[IterationTiming, ...]:
        """Анатомия завершённых замеряемых итераций (AD-7); прогревочные
        исполнения результатов не оставляют и сюда не попадают.
        """

        return tuple(self._iterations)

    @property
    def harness_overhead_ms(self) -> float:
        """Суммарный overhead инструмента, мс: Σ harness_overhead по завершённым
        замеряемым шагам, включая завершённые шаги сорванной замеряемой итерации
        (терять их нельзя, AD-9); прогревочные шаги не считаются.
        """

        return self._harness_overhead_ms

    @property
    def inter_iteration_overhead_ms(self) -> float:
        """Межитерационные накладные, мс: настенное время минус длительности
        всех итераций отчёта, включая сорванную с завершёнными шагами;
        0.0 до прогона. Публикуется в отчёте вместе с overhead (AD-7).
        """

        partial_wall_ms = self._partial_wall_ms if self._partial_steps else 0.0
        return self._wall_ms - sum(self._iteration_ms) - partial_wall_ms

    @property
    def partial_steps(self) -> tuple[StepTiming, ...]:
        """Завершённые шаги сорванной итерации (warmup или замеряемой); после
        успешных итераций пусто — их шаги живут в анатомии итераций (AD-9).
        """

        return self._partial_steps

    @property
    def abort_reason(self) -> str | None:
        """Причина последнего срыва/прерывания (AD-8): failed — дословное
        человекочитаемое сообщение RunAborted (с «шаг N»), cancelled — каноничная
        константа CANCELLED_REASON. None у свежего раннера и после завершённого
        прогона. Причина уходит в поле reason отчёта (AD-9) вместе с
        накопленными данными — так же, как iteration_ms/iterations/partial_steps.
        """

        return self._abort_reason

    async def run(self, scenario: Scenario) -> ReportV1:
        """Прогрев вне метрики, затем repeat замеряемых итераций; частичный
        отчёт при срыве шага или Ctrl+C (AD-8). Новый прогон начинает с чистым
        снимком опубликованных данных: причина предыдущего aborted-прогона
        перезаписывается, накопленные метрики и частичные шаги не переживают.
        Метка времени ставится в начале run() — до прогрева: частичный отчёт
        срыва в прогреве тоже датирован.
        """

        started: float | None = None
        self._abort_reason = None
        self._aborted_iterations = 0
        self._iteration_ms.clear()
        self._iterations.clear()
        self._harness_overhead_ms = 0.0
        self._partial_steps = ()
        self._partial_wall_ms = 0.0
        self._wall_ms = 0.0
        started_at = datetime.now(UTC).isoformat()
        try:
            for index in range(self._warmup):
                await self._run_warmup(scenario, index)
            started = time.perf_counter()  # таймер главной метрики — после warmup (TF-13)
            for offset in range(self._repeat):
                await self._run_measured(scenario, self._warmup + offset)
        except RunAborted as exc:
            reason = str(exc)
            self._abort_reason = reason
            self._aborted_iterations += 1
            if self._observer is not None:
                self._observer.on_abort(reason)
            return self._build_report(Outcome.FAILED, started_at, started, scenario)
        except KeyboardInterrupt:
            reason = CANCELLED_REASON
            self._abort_reason = reason
            self._aborted_iterations += 1
            if self._observer is not None:
                self._observer.on_abort(reason)
            return self._build_report(Outcome.CANCELLED, started_at, started, scenario)
        return self._build_report(Outcome.COMPLETED, started_at, started, scenario)

    async def _run_warmup(self, scenario: Scenario, index: int) -> None:
        """Одна прогревочная итерация: полное исполнение, результат отбрасывается
        (AD-7: warmup идут подряд до замеряемых и вне всех метрик). События
        наблюдателя — до снятия времени и после него; время засекается локально
        двумя строками perf_counter только для журнала, в метрики не попадает.
        """

        self._notify_iteration_start(index, warmup=True)
        started = time.perf_counter()
        await self._replayer.run_iteration(
            scenario, reuse_current_start=index == 0, iteration=index
        )
        wall_ms = (time.perf_counter() - started) * 1000.0
        self._notify_iteration_end(index, wall_ms, warmup=True)

    async def _run_measured(self, scenario: Scenario, index: int) -> None:
        """Одна замеряемая итерация: настенное время вокруг реплея, включая
        загрузку start_path, если она выполняется; анатомия и overhead шагов
        накапливаются. События
        наблюдателя — до снятия времени и после него, вне окна замера (AD-7);
        значение wall_ms и записи метрики совпадают дословно.
        """

        self._notify_iteration_start(index, warmup=False)
        started = time.perf_counter()
        try:
            timing = await self._replayer.run_iteration(
                scenario, reuse_current_start=index == 0, iteration=index
            )
        except (RunAborted, KeyboardInterrupt):
            self._partial_wall_ms = (time.perf_counter() - started) * 1000.0
            raise
        self._iterations.append(timing)
        self._harness_overhead_ms += timing.harness_overhead_ms
        wall_ms = (time.perf_counter() - started) * 1000.0
        self._iteration_ms.append(wall_ms)
        self._notify_iteration_end(index, wall_ms, warmup=False)

    def _notify_iteration_start(self, index: int, *, warmup: bool) -> None:
        """Старт итерации наблюдателю (до снятия времени, AD-7); без него — no-op."""

        if self._observer is not None:
            self._observer.on_iteration_start(index, warmup)

    def _notify_iteration_end(self, index: int, wall_ms: float, *, warmup: bool) -> None:
        """Завершение итерации наблюдателю (после снятия времени, AD-7); без него — no-op."""

        if self._observer is not None:
            self._observer.on_iteration_end(index, wall_ms, warmup)

    def _build_report(
        self,
        outcome: Outcome,
        started_at: str,
        started: float | None,
        scenario: Scenario,
    ) -> ReportV1:
        """Полный отчёт из накопленных данных для всех исходов (AD-9, AD-8):
        завершённые шаги сорванной итерации сохраняются; overhead и агрегаты
        пополняют только шаги замеряемой фазы (started установлен — срыв/
        прерывание случился после старта таймера), шаги прогрева — вне метрик.
        """

        partial = self._replayer.completed_steps
        measured_phase_abort = started is not None
        if measured_phase_abort:
            self._harness_overhead_ms += sum(step.harness_overhead_ms for step in partial)
        self._partial_steps = partial
        self._wall_ms = _elapsed_ms(started)
        iterations = [
            IterationReport(
                wall_ms=self._iteration_ms[index],
                return_start_ms=timing.return_start_ms,
                steps=tuple(_step_report(step) for step in timing.steps),
                duration_ms=timing.steps_duration_ms,
                recorded_duration_ms=scenario.duration_ms,
                duration_delta_ms=(
                    timing.steps_duration_ms - scenario.duration_ms
                    if scenario.duration_ms is not None
                    else None
                ),
                page_overrun_ms=sum(step.page_overrun_ms for step in timing.steps),
            )
            for index, timing in enumerate(self._iterations)
        ]
        if measured_phase_abort and partial:
            partial_duration_ms = sum(step.duration_ms for step in partial)
            partial_recorded_ms = (
                sum(step.recorded_duration_ms or 0.0 for step in partial)
                if all(step.recorded_duration_ms is not None for step in partial)
                else None
            )
            iterations.append(
                IterationReport(
                    wall_ms=self._partial_wall_ms,
                    return_start_ms=self._replayer.return_start_ms,
                    steps=tuple(_step_report(step) for step in partial),
                    duration_ms=partial_duration_ms,
                    recorded_duration_ms=partial_recorded_ms,
                    duration_delta_ms=(
                        partial_duration_ms - partial_recorded_ms
                        if partial_recorded_ms is not None
                        else None
                    ),
                    page_overrun_ms=sum(step.page_overrun_ms for step in partial),
                )
            )
        observed: list[StepTiming] = [
            step for timing in self._iterations for step in timing.steps
        ]
        if measured_phase_abort:
            observed.extend(partial)
        recorded_duration_ms = (
            sum(iteration.recorded_duration_ms or 0.0 for iteration in iterations)
            if iterations
            and all(iteration.recorded_duration_ms is not None for iteration in iterations)
            else scenario.duration_ms if not iterations else None
        )
        duration_delta_ms = (
            sum(iteration.duration_delta_ms or 0.0 for iteration in iterations)
            if iterations
            and all(iteration.duration_delta_ms is not None for iteration in iterations)
            else None
        )
        return ReportV1(
            outcome=outcome,
            wall_time_ms=self._wall_ms,
            started_at=started_at,
            reason=self._abort_reason,
            aborted_iterations=self._aborted_iterations,
            iterations=tuple(iterations),
            step_aggregates=tuple(_step_aggregates(observed)),
            inter_iteration_overhead_ms=self.inter_iteration_overhead_ms,
            harness_overhead_ms=self._harness_overhead_ms,
            env_profile=self._env_profile,
            duration_ms=sum(iteration.duration_ms or 0.0 for iteration in iterations),
            recorded_duration_ms=recorded_duration_ms,
            duration_delta_ms=duration_delta_ms,
            page_overrun_ms=sum(step.page_overrun_ms for step in observed),
        )


def _step_report(step: StepTiming) -> StepReport:
    """Маппинг анатомии шага в форму отчёта: четыре поля копией, без переезда
    типов (типы анатомии остаются в core.benchmark, promises истории 5)."""

    return StepReport(
        step_number=step.step_number,
        step_type=step.step_type.value,
        ready_wait_ms=step.ready_wait_ms,
        action_dispatch_ms=step.action_dispatch_ms,
        harness_overhead_ms=step.harness_overhead_ms,
        duration_ms=step.duration_ms,
        recorded_duration_ms=step.recorded_duration_ms,
        duration_delta_ms=step.duration_delta_ms,
        page_overrun_ms=step.page_overrun_ms,
    )


def _step_aggregates(steps: Sequence[StepTiming]) -> Iterator[StepAggregate]:
    """Агрегаты шагов группировкой по паре (номер, тип) в порядке появления
    (сценарий один на прогон, нумерация стабильна). min / медиана / p95
    ближайшего ранга (idx = ceil(0.95·n)−1 на отсортированном) от длительности
    окна шага — детерминированно, без интерполяций; при n=1 все три совпадают.
    """

    grouped: dict[tuple[int, str], list[float]] = {}
    for step in steps:
        grouped.setdefault((step.step_number, step.step_type.value), []).append(
            step.duration_ms
        )
    for (number, type_value), durations in grouped.items():
        ordered = sorted(durations)
        yield StepAggregate(
            step_number=number,
            step_type=type_value,
            observations=len(ordered),
            min_ms=ordered[0],
            median_ms=statistics.median(ordered),
            p95_ms=ordered[math.ceil(0.95 * len(ordered)) - 1],
        )


def _elapsed_ms(started: float | None) -> float:
    if started is None:  # срыв/прерывание до старта таймера: метрика не начиналась
        return 0.0
    return (time.perf_counter() - started) * 1000.0
