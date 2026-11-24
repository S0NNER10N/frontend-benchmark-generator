"""Verbose-журнал прогона: построчная диагностика итераций и шагов в stderr (NFR-5, R13).

Единственный потребитель расширенного наблюдателя прогресса (история 8): cli
передаёт один экземпляр и реплееру, и раннеру под флагом ``--verbose``. Журнал
печатает только метаданные исполнения — номера, типы, длительности и причины
срыва; это те же данные, что уходят в отчёт, секретов схемы там нет по
построению (NFR-6). Префикс ``[fbg]`` отделяет диагностику от чужого вывода на
общем stderr; stdout остаётся каналом результата. Причины срыва переиспользуют
канонизацию раннера (AD-8/AD-9): failed — дословное сообщение RunAborted,
cancelled — фиксированная константа CANCELLED_REASON, различаются сравнением
с ней.
"""

from __future__ import annotations

import sys
from typing import Final

from fbg.core.benchmark.anatomy import StepTiming
from fbg.core.benchmark.errors import CANCELLED_REASON

#: Префикс каждой строки журнала на общем stderr.
_PREFIX: Final[str] = "[fbg]"


class VerboseJournal:
    """Реализация расширенного ProgressObserver: построчный журнал в stderr.

    Контракт наблюдателя соблюдён (см. Protocol): методы быстры и не бросают
    исключений при исправном stderr; вызовы приходят из раннера и реплеера вне
    окон замера, тайминги не искажают.
    """

    def on_step(self, timing: StepTiming) -> None:
        """Тик завершённого шага: номер, тип и разложение интервала AD-7, мс."""

        self._emit(
            f"  шаг {timing.step_number} ({timing.step_type.value}): "
            f"{timing.duration_ms:.1f} мс "
            f"(готовность {timing.ready_wait_ms:.1f}, "
            f"действие {timing.action_dispatch_ms:.1f}, "
            f"накладные {timing.harness_overhead_ms:.1f})"
        )

    def on_iteration_start(self, index: int, warmup: bool) -> None:
        """Старт итерации: сквозной индекс и пометка фазы."""

        self._emit(f"итерация {index} ({_phase(warmup)}): старт")

    def on_iteration_end(self, index: int, wall_ms: float, warmup: bool) -> None:
        """Завершение итерации: настенное время, мс."""

        self._emit(f"итерация {index} ({_phase(warmup)}): завершена за {wall_ms:.1f} мс")

    def on_abort(self, reason: str) -> None:
        """Причина срыва/прерывания: канонизирована раннером (AD-8), печатается дословно."""

        if reason == CANCELLED_REASON:
            self._emit(f"прогон прерван: {reason}")
        else:
            self._emit(f"прогон сорван: {reason}")

    def _emit(self, message: str) -> None:
        print(f"{_PREFIX} {message}", file=sys.stderr)


def _phase(warmup: bool) -> str:
    """Метка фазы итерации для строк журнала."""

    return "прогрев" if warmup else "замеряемая"
