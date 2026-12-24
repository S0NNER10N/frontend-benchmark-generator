"""Общие фабрики фактов потока записи для тестов recorder и командного цикла cli.

Единая точка форм фактов биндинга (формат транспортного слоя platform.session):
тесты recorder строят из них сценарии сборки шагов, тесты cli record — очереди
FakeRecordSession. Фабрики возвращают мутируемые словари с дефолтами осмотренного
SUT; любые поля переопределяются ключевыми аргументами.
"""

from __future__ import annotations


def _fact(base: dict[str, object], **overrides: object) -> dict[str, object]:
    fact: dict[str, object] = dict(base)
    fact.update(overrides)
    return fact


def _click_fact(**overrides: object) -> dict[str, object]:
    """Факт клика: дизамбигуаторы follow-up D-1/D-2 — text_matches (счётчик
    совпадений текста, ставит страница с ранним выходом на втором совпадении)
    и css_path (структурный путь от body); None означает «страница не дала».
    t — метка события (event.timeStamp, мс, D-2(iii)); None — «страница не
    дала», трактуется прежним поведением материализации серий наведений."""

    return _fact(
        {
            "type": "click",
            "epoch": 1,
            "test_id": None,
            "label": None,
            "text": "Кнопка",
            "css": None,
            "text_matches": None,
            "css_path": None,
            "t": None,
        },
        **overrides,
    )


def _double_click_fact(**overrides: object) -> dict[str, object]:
    return _click_fact(type="dblclick", **overrides)


def _field_focus_fact(**overrides: object) -> dict[str, object]:
    return _fact(
        {
            "type": "field_focus",
            "epoch": 1,
            "test_id": None,
            "label": None,
            "placeholder": None,
            "css": None,
        },
        **overrides,
    )


def _field_input_fact(value: str, **overrides: object) -> dict[str, object]:
    return _fact(
        {"type": "field_input", "epoch": 1, "value": value, "css": None}, **overrides
    )


def _field_end_fact(**overrides: object) -> dict[str, object]:
    return _fact({"type": "field_end", "epoch": 1}, **overrides)


def _key_fact(key: str, **overrides: object) -> dict[str, object]:
    return _fact({"type": "key", "epoch": 1, "key": key}, **overrides)


def _select_fact(**overrides: object) -> dict[str, object]:
    """Факт change нативного <select> (форма биндинга): value — element.value
    дословно, цель — собственные атрибуты селекта и css самого элемента.
    t — метка события (D-2(iii)); None — «страница не дала», прежнее поведение."""

    return _fact(
        {
            "type": "select",
            "epoch": 1,
            "value": "msk",
            "test_id": None,
            "label": None,
            "css": None,
            "t": None,
        },
        **overrides,
    )


def _hover_fact(**overrides: object) -> dict[str, object]:
    """Факт mouseover (дескриптор как у кликов); счётчика совпадений текста нет —
    подсчёт на каждом mouseover дорог, hover несёт только css-путь. t — метка
    события (D-2(iii), точка отсчёта паузы серии); None — «страница не дала»,
    прежнее поведение."""

    return _fact(
        {
            "type": "hover",
            "epoch": 1,
            "test_id": None,
            "label": None,
            "text": "Зона",
            "css": None,
            "css_path": None,
            "t": None,
        },
        **overrides,
    )


def _scroll_fact(x: int = 0, y: int = 0, **overrides: object) -> dict[str, object]:
    """Факт прокрутки: смещения окна либо элемента с необязательными целями."""

    return _fact({"type": "scroll", "epoch": 1, "x": x, "y": y}, **overrides)


def _wheel_fact(
    x: int = 100,
    y: int = 120,
    delta_x: int | float = 0,
    delta_y: int | float = 80,
    shift: bool = False,
    **overrides: object,
) -> dict[str, object]:
    return _fact(
        {
            "type": "wheel",
            "epoch": 1,
            "x": x,
            "y": y,
            "delta_x": delta_x,
            "delta_y": delta_y,
            "shift": shift,
        },
        **overrides,
    )


def _drag_fact(**overrides: object) -> dict[str, object]:
    """Факт пары dragstart/dragend HTML5-переноса: page-координаты from/to.
    t — метка события dragend (D-2(iii)); None — «страница не дала», прежнее
    поведение."""

    return _fact(
        {
            "type": "drag",
            "epoch": 1,
            "from_x": 40,
            "from_y": 60,
            "to_x": 140,
            "to_y": 260,
            "t": None,
        },
        **overrides,
    )


def _editor_state_fact(**overrides: object) -> dict[str, object]:
    """Финальный срез набора чипов мульти-ячейки после мутации (2.26): страница
    донесла набор чипов ячейки (editor_values — список строк) по её css-пути
    (editor_css_path) после мутации DOM. Сборщик кладёт последний срез как
    конечное after истории редактора (editor_final_states); шаг не создаёт."""

    return _fact(
        {
            "type": "editor_state",
            "epoch": 1,
            "editor_css_path": None,
            "editor_values": [],
            "t": None,
        },
        **overrides,
    )


def _spa_fact() -> dict[str, object]:
    """SPA-маркер транспорта: без эпохи, границей документов не считается."""

    return {"type": "spa"}


def _epoch_end_fact(epoch: int = 2) -> dict[str, object]:
    """Маркер флуша перед выгрузкой документа (граница, best-effort R-9)."""

    return {"type": "epoch_end", "epoch": epoch}


def _doc_start_fact(epoch: int = 2, path: str | None = None) -> dict[str, object]:
    """Анонс нового документа; путь — pathname+search, когда доставлен."""

    fact: dict[str, object] = {"type": "doc_start", "epoch": epoch}
    if path is not None:
        fact["path"] = path
    return fact


def _dialog_fact(method: str = "alert") -> dict[str, object]:
    """Диагностический факт нативного диалога: шагов не создаёт (OQ-3, R8)."""

    return {"type": "dialog", "method": method}


def _dialog_result_fact(accepted: bool = True, **overrides: object) -> dict[str, object]:
    """Факт CDP-исхода нативного диалога; value необязателен, включая пустой."""

    return _fact({"type": "dialog_result", "accepted": accepted, "t": None}, **overrides)


def _download_fact() -> dict[str, object]:
    """Диагностический факт скачивания файла: шагов не создаёт."""

    return {"type": "download"}


def _tab_fact() -> dict[str, object]:
    """Диагностический факт второй вкладки: шагов не создаёт."""

    return {"type": "tab"}
