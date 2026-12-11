"""Живая строка прогресса прогона (второй потребитель FR-19): итерация из скольких, шаг из скольких.

Строка пишется в stderr — stdout остаётся каналом результата (принцип
verbose-журнала). Перерисовка одной строки возвратом каретки включается только
когда поток — терминал: при перенаправлении потоков прогон молчит, вывод
дословен. Под --verbose наблюдателем остаётся verbose-журнал: живая строка его
не дублирует — журнал показывает те же события с разложением шагов.

Контракт наблюдателя соблюдён (см. ProgressObserver): методы быстры и не
бросают исключений при исправном потоке, вызовы приходят из раннера и реплеера
вне окон замера (AD-7). Причина срыва не дублируется: её печатает сводка stdout
(«Причина: …»). Позиция внутри фазы считается своим счётчиком стартов (прогрев
и замеряемые нумеруются раздельно, в отличие от сквозного индекса раннера);
номер шага берётся из тика как есть — номер шага сценария.
"""

from __future__ import annotations

import sys
from typing import TextIO

from fbg.core.benchmark.anatomy import StepTiming


class RunProgress:
    """Реализация ProgressObserver: живая однострочная прогрессия прогона.

    Формат: ``Итерация 1/2 · шаг 34/99``; прогрев помечен фазой —
    ``Прогрев 1/2 · шаг 34/99``. По завершении итерации строка фиксируется её
    настенным временем (``Итерация 1/2: завершена за 190.4 с``), при срыве или
    прерывании гасится переводом строки — терминал не залипает на статусе.
    """

    def __init__(
        self,
        total_steps: int,
        repeat: int,
        warmup: int,
        *,
        stream: TextIO | None = None,
        live: bool | None = None,
    ) -> None:
        """``total_steps`` — шагов сценария (знаменатель прогресса шага),
        ``repeat``/``warmup`` — знаменатели фаз. ``stream=None`` — sys.stderr
        на момент создания; ``live=None`` — терминальность потока (``isatty``):
        не-терминал глушит строку полностью.
        """

        self._stream: TextIO = sys.stderr if stream is None else stream
        self._live = self._stream.isatty() if live is None else live
        self._total_steps = total_steps
        self._repeat = repeat
        self._warmup_total = warmup
        self._warmup_seen = 0
        self._measured_seen = 0
        self._label = ""
        self._open = False  # на экране есть незафиксованная строка статуса

    def on_iteration_start(self, index: int, warmup: bool) -> None:
        """Старт итерации: метка фазы с позицией в ней, шаг 0 из общего числа."""

        if not self._live:
            return
        if warmup:
            self._warmup_seen += 1
            self._label = f"Прогрев {self._warmup_seen}/{self._warmup_total}"
        else:
            self._measured_seen += 1
            self._label = f"Итерация {self._measured_seen}/{self._repeat}"
        self._open = True
        self._render(f"{self._label} · шаг 0/{self._total_steps}")

    def on_step(self, timing: StepTiming) -> None:
        """Тик завершённого шага: номер шага сценария — из тика (AD-7)."""

        if not self._live or not self._open:
            return
        self._render(f"{self._label} · шаг {timing.step_number}/{self._total_steps}")

    def on_iteration_end(self, index: int, wall_ms: float, warmup: bool) -> None:
        """Завершение итерации: строка фиксируется настенным временем итерации.
        Время — в секундах: статусная строка читаемее миллисекунд отчёта."""

        if not self._live or not self._open:
            return
        self._open = False
        self._settle(f"{self._label}: завершена за {wall_ms / 1000.0:.1f} с")

    def on_abort(self, reason: str) -> None:
        """Срыв/прерывание: открытая строка гасится переводом; причина не
        дублируется — её печатает сводка stdout («Причина: …»)."""

        if not self._live or not self._open:
            return
        self._open = False
        self._settle()

    def _render(self, line: str) -> None:
        """Строка статуса поверх прежней (возврат каретки) с немедленным сбросом."""

        self._stream.write(f"\r{line}")
        self._stream.flush()

    def _settle(self, line: str | None = None) -> None:
        """Фиксация строки переводом; переданная строка заменяет статус итогом."""

        if line is not None:
            self._stream.write(f"\r{line}")
        self._stream.write("\n")
        self._stream.flush()