"""Сборка сценария из шагов записи: финальная модель отдельно от автомата."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from fbg.models.scenario import (
    Editor,
    SaveEvent,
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
    editor_final_states: Mapping[str, str | tuple[str, ...]] | None = None,
    saves: Sequence[SaveEvent] = (),
) -> Scenario:
    """Собирает новый сценарий; пустой набор шагов — явная ошибка.

    Модель наборов (2.26): история редактора строится не как «после =
    кликнутая опция», а как последовательность состояний ячейки. Состояние
    после действия N — это состояние до действия N+1 (before шага N+1), а
    состояние после ПОСЛЕДНЕГО действия ячейка меняет уже без клика-свидетеля,
    поэтому оно берётся из захваченного страницей финального среза набора
    (editor_final_states, факт editor_state). До финального среза after
    выводится опережением (lookahead) по before следующего шага; если before
    следующего шага не записан, after остаётся кликнутой опцией (канон v6).
    Для TYPE-шагов (v8) история непрерывна по записанным ``step.value``:
    before следующего ввода — after предыдущего, промежуточные такты ввода не
    теряются.

    Слой сохранений v8: правка внутри интервала, закрытого кликом-триггером
    сохранения с неуспехом или неизвестным исходом запроса (до ближайшего
    успешного сохранения), в историю не входит — новая история при неуспехе
    не начинается; запись истории получает ``saved`` — индекс первого
    успешного события сохранения после шага (None — не оформлено). Без
    ``saves`` история строится как прежде.
    """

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
    # Шаги-редакторы группируются по редактору с сохранением порядка первого
    # появления: история строится внутри редактора, а after шага выводится по
    # before СЛЕДУЮЩЕГО шага того же редактора (опережение).
    editor_order: list[str] = []
    editor_step_lists: dict[str, list[tuple[int, Step]]] = {}
    for position, step in enumerate(collected):
        if (
            step.type not in {StepType.TYPE, StepType.CLICK, StepType.SELECT_OPTION}
            or step.editor is None
            or step.value is None
        ):
            continue
        if step.editor not in editor_step_lists:
            editor_step_lists[step.editor] = []
            editor_order.append(step.editor)
        editor_step_lists[step.editor].append((position, step))
    #: Слой сохранений v8: интервалы закрытого gate истории — от клика-триггера
    #: с неуспехом или неизвестным исходом запроса до ближайшего успешного
    #: сохранения после него (и до конца сценария, если успешного нет).
    closed_ranges: list[tuple[int, int]] = []
    for position, save in enumerate(saves):
        if save.outcome == "success":
            continue
        end = next(
            (
                success.step
                for success in saves[position + 1 :]
                if success.outcome == "success"
            ),
            len(collected),
        )
        closed_ranges.append((save.step, end))
    exact_targets = editor_targets or {}
    final_states = editor_final_states or {}
    editor_states: dict[str, tuple[tuple[Target, ...], list[ValueChange]]] = {}
    for editor_id in editor_order:
        editor_steps = editor_step_lists[editor_id]
        targets = exact_targets.get(editor_id, editor_steps[0][1].targets)
        history: list[ValueChange] = []
        for index, (position, step) in enumerate(editor_steps):
            step_value = step.value
            if step_value is None:  # недостижимо: группировка отфильтровала None
                continue
            # Gate v8: правка внутри закрытого интервала в историю не входит —
            # новая история при неуспехе сохранения не начинается. Опережение
            # after не трогается: before следующей шаги — состояние портала,
            # а не оформленность, и оно остаётся after предыдущей записи.
            if any(start < position < end for start, end in closed_ranges):
                continue
            saved = next(
                (
                    save_position
                    for save_position, save in enumerate(saves)
                    if save.outcome == "success" and save.step > position
                ),
                None,
            )
            if step.type is StepType.TYPE:
                # Ввод текста (v8): before первого шага — состояние фокуса;
                # далее цепочка непрерывна по введённым значениям, иначе
                # промежуточные такты ввода теряются в опережении по before
                # следующего шага (before следующего — состояние портала).
                if history:
                    type_before = history[-1].after
                elif step.before_value is not None:
                    type_before = step.before_value
                else:
                    type_before = step_value
                type_after = (
                    final_states.get(editor_id, step_value)
                    if index == len(editor_steps) - 1
                    else step_value
                )
                history.append(
                    ValueChange(before=type_before, after=type_after, saved=saved)
                )
                continue
            before = step.before_value
            if before is None:
                before = history[-1].after if history else step_value
            if index < len(editor_steps) - 1:
                after = editor_steps[index + 1][1].before_value
                if after is None:
                    after = step_value
            else:
                after = final_states.get(editor_id, step_value)
            history.append(ValueChange(before=before, after=after, saved=saved))
        editor_states[editor_id] = (targets, history)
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
        saves=tuple(saves),
    )
