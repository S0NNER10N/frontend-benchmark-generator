"""Контракты замера: анатомия итерации (AD-7) и наблюдатель прогресса (FR-19).

Типы живут в core.benchmark, а не в models: контракт отчёта заморожен до
истории 7, сериализоваться они будут оттуда без переезда. Реплей производит
анатомию, раннер собирает; длительности — миллисекунды (соглашение эпика).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from fbg.models.scenario import StepType


@dataclass(frozen=True)
class StepTiming:
    """Анатомия одного завершённого шага (AD-7): три интервала окна шага, мс.

    ``ready_wait_ms`` — переходы и ожидание полной загрузки и стабильной
    отрисовки после действий; ``action_dispatch_ms`` — вызовы гейта действия,
    включая перебор кандидатов и внутреннее автоожидание;
    ``harness_overhead_ms`` — остаток окна шага. Инвариант суммы — структурный: overhead
    определяется как остаток окна, поэтому ``duration_ms`` равен сумме интервалов.
    ``recorded_duration_ms`` — исходная action-to-ready длительность шага;
    ``duration_delta_ms`` — длительность replay минус исходную запись;
    ``page_overrun_ms`` — превышение readiness ожидания над исходным baseline.
    """

    step_number: int
    step_type: StepType
    ready_wait_ms: float
    action_dispatch_ms: float
    harness_overhead_ms: float
    recorded_duration_ms: float | None = None
    duration_delta_ms: float | None = None
    page_overrun_ms: float = 0.0

    @property
    def duration_ms(self) -> float:
        """Длительность окна шага — сумма трёх интервалов (инвариант AD-7)."""

        return self.ready_wait_ms + self.action_dispatch_ms + self.harness_overhead_ms


@dataclass(frozen=True)
class IterationTiming:
    """Анатомия одной итерации реплея (AD-7): возврат на start_path плюс шаги.

    ``return_start_ms`` — загрузка возврата на start_path либо ожидание
    готовности уже открытого точного URL в первой итерации; время входит в
    per-iteration время раннера
    (FR-13, R3). Бюджетная задержка между шагами внутрь окон шагов не входит —
    она лежит между окнами и расходится с Σ длительностей известной величиной.
    """

    return_start_ms: float
    steps: tuple[StepTiming, ...]

    @property
    def ready_wait_ms(self) -> float:
        """Σ ready_wait по шагам итерации, мс."""

        return sum(step.ready_wait_ms for step in self.steps)

    @property
    def action_dispatch_ms(self) -> float:
        """Σ action_dispatch по шагам итерации, мс."""

        return sum(step.action_dispatch_ms for step in self.steps)

    @property
    def harness_overhead_ms(self) -> float:
        """Σ harness_overhead по шагам итерации, мс."""

        return sum(step.harness_overhead_ms for step in self.steps)

    @property
    def steps_duration_ms(self) -> float:
        """Σ длительностей окон шагов, мс (без return_start_ms и задержек)."""

        return sum(step.duration_ms for step in self.steps)

    @property
    def total_ms(self) -> float:
        """Возврат на start_path плюс все окна шагов, мс; настенное время
        итерации больше этого значения на межшаговые задержки и накладные цикла."""

        return self.return_start_ms + self.steps_duration_ms


class ProgressObserver(Protocol):
    """Наблюдатель прогресса прогона (FR-19, NFR-5); интерфейс объявляет core.benchmark.

    Такт по шагам сохранён: тик — один завершённый шаг; тики идут и во время
    warmup — честный прогресс. Потребителей больше не ноль (история 8): cli
    ведёт verbose-журнал расширенным наблюдателем. Контракт наблюдателя: не
    бросать исключений и быть быстрым — вызовы размещаются вне окон замера и
    не искажают тайминги (AD-7); защитных обёрток вокруг наблюдателя нет.
    observer=None — фича выключена, не семантическая ручка.
    """

    def on_step(self, timing: StepTiming) -> None:
        """Вызывается реплеером после каждого завершённого шага (в порядке исполнения)."""
        ...

    def on_iteration_start(self, index: int, warmup: bool) -> None:
        """Вызывается раннером до начала итерации: индексы сквозные по прогону
        (прогрев и замеряемые — одна нумерация), ``warmup`` помечает фазу."""
        ...

    def on_iteration_end(self, index: int, wall_ms: float, warmup: bool) -> None:
        """Вызывается раннером после завершения итерации с её настенным временем,
        мс; у прогревочной итерации время измерено локально и в метрики не попадает."""
        ...

    def on_abort(self, reason: str) -> None:
        """Вызывается раннером при срыве/прерывании с каноничной причиной (AD-8):
        failed — дословное человекочитаемое сообщение RunAborted, cancelled —
        фиксированная константа CANCELLED_REASON."""
        ...
