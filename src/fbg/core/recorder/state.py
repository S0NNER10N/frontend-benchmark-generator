"""Состояние автомата записи и результат разбора потока."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from fbg.models.scenario import (
    Coords,
    DragCoords,
    SaveEvent,
    Step,
    StepType,
    Target,
    Transition,
    WheelCoords,
)


def _fresh_step(
    step_type: StepType,
    *,
    targets: tuple[Target, ...] = (),
    value: str | None = None,
    key: str | None = None,
    coords: Coords | WheelCoords | DragCoords | None = None,
    before_value: str | tuple[str, ...] | None = None,
    editor: str | None = None,
    transition: Transition = Transition.NONE,
) -> Step:
    """Шаг модели со свежим UUIDv4 — единая точка порождения идентификаторов
    шага (идентификаторы уникальны в пределах сценария)."""

    return Step(
        id=str(uuid.uuid4()),
        type=step_type,
        targets=targets,
        value=value,
        key=key,
        coords=coords,
        before_value=before_value,
        editor=editor,
        transition=transition,
    )


@dataclass
class _PendingStep:
    """Открытый шаг, ожидающий классификации первым наблюдаемым исходом (AD-5).

    Хранит ещё не закрытый click (с упорядоченными целями), keypress (с
    дословной клавишей, без целей), select (цели + значение опции) либо drag
    (координаты переноса, без целей); при появлении исхода превращается в Step.
    Якорь — позиция факта, открывшего шаг: хронология материализации (шаги
    идут в порядке действий даже при общем событии закрытия).
    """

    step_type: StepType
    targets: tuple[Target, ...]
    key: str | None
    value: str | None = None
    coords: Coords | WheelCoords | DragCoords | None = None
    before_value: str | tuple[str, ...] | None = None
    editor: str | None = None
    transition: Transition = Transition.NONE
    anchor: int = 0
    started_t: int | None = None
    ended_t: int | None = None

    def materialize(self) -> Step:
        """Собирает иммутабельный шаг модели со свежим UUIDv4."""

        return _fresh_step(
            self.step_type,
            targets=self.targets,
            value=self.value,
            key=self.key,
            coords=self.coords,
            before_value=self.before_value,
            editor=self.editor,
            transition=self.transition,
        )


@dataclass
class _FocusPeriod:
    """Открытый период фокуса поля: копит последний снимок значения до границы.

    Цели фиксируются дескриптором открытия периода (field_focus или
    самодостаточный field_input); поле без единого кандидата цели шага type не
    даёт — значение такого периода нигде не сохраняется. Якорь освежается
    каждым снимком значения: шаг type представляет состояние поля на последний
    input.
    """

    targets: tuple[Target, ...]
    value: str | None = None
    anchor: int = 0
    started_t: int | None = None
    ended_t: int | None = None
    before_value: str | tuple[str, ...] | None = None
    editor: str | None = None


@dataclass(frozen=True)
class CollectionResult:
    """Результат разбора потока записи: шаги сценария и диагностика журнала.

    orphan_spa — счётчик SPA-фактов без открытого шага-владельца: схема v1 не
    выражает их шагом (navigate — только смена документа), журнал записи cli
    печатает их число при stop (Матрица «SPA без владельца»).
    editor_final_states — конечные состояния чиповых ячеек (модель наборов
    2.26): последний срез после мутации (факт editor_state) по идентификатору
    редактора — набор чипов, одиночный чип или пустота; сборщик сценария ставит
    его after последнего действия истории редактора.
    saves — события сохранения сегмента (слой сохранений v8): клик-триггер
    и исход его запроса; ``step`` — индекс шага-триггера внутри сегмента,
    cli пересчитывает его в глобальный индекс шагов при сливе сегментов.
    """

    steps: tuple[Step, ...]
    orphan_spa: int = 0
    editor_targets: tuple[tuple[str, tuple[Target, ...]], ...] = ()
    editor_final_states: tuple[tuple[str, str | tuple[str, ...]], ...] = ()
    saves: tuple[SaveEvent, ...] = ()
