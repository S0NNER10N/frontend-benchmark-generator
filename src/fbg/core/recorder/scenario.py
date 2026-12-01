"""Сборка сценария v6 из шагов записи: финальная модель отдельно от автомата."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from fbg.models.scenario import (
    Editor,
    Scenario,
    Step,
    StepType,
    Target,
    ValueChange,
    Viewport,
)


class RecorderError(RuntimeError):
    """Отказ сборщика записи: пустой набор шагов или неверный start_path."""


def build_scenario(
    start_path: str,
    viewport: Viewport,
    steps: Sequence[Step],
    *,
    editor_targets: Mapping[str, tuple[Target, ...]] | None = None,
) -> Scenario:
    """Собирает новый сценарий v6; пустой набор шагов — явная ошибка."""

    if not steps:
        raise RecorderError("нет записанных шагов: сохранение сценария без шагов невозможно")
    if not start_path.startswith("/"):
        raise RecorderError(
            "start_path должен быть маршрутом без хоста начиная с '/', "
            f"получено: {start_path!r}"
        )
    collected = tuple(steps)
    duration_ms = (
        sum(step.duration_ms for step in collected if step.duration_ms is not None)
        if all(step.duration_ms is not None for step in collected)
        else None
    )
    editor_states: dict[str, tuple[tuple[Target, ...], list[ValueChange]]] = {}
    exact_targets = editor_targets or {}
    for step in collected:
        if (
            step.type not in {StepType.TYPE, StepType.CLICK, StepType.SELECT_OPTION}
            or step.editor is None
            or step.value is None
        ):
            continue
        if step.editor not in editor_states:
            editor_states[step.editor] = (
                exact_targets.get(step.editor, step.targets),
                [],
            )
        _targets, history = editor_states[step.editor]
        before = step.before_value
        if before is None:
            before = history[-1].after if history else step.value
        history.append(ValueChange(before=before, after=step.value))
    editors = tuple(
        Editor(id=editor_id, targets=targets, history=tuple(history))
        for editor_id, (targets, history) in editor_states.items()
    )
    return Scenario(
        start_path=start_path,
        viewport=viewport,
        steps=collected,
        duration_ms=duration_ms,
        editors=editors,
    )
