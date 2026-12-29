"""Контракт фактов потока записи и их чистый разбор."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Final, TypeGuard

from fbg.models.scenario import DragCoords, WheelEvent

#: Типы фактов потока записи (формат пачек биндинга — интерфейсная деталь
#: platform; контрактами spine AD-11 эти формы не делает).
_FACT_CLICK: Final[str] = "click"
_FACT_DOUBLE_CLICK: Final[str] = "dblclick"
#: Срез состояния мульти-ячейки после мутации (модель наборов 2.26): страница
#: отдаёт css-путь ячейки и набор её чипов, считанный MutationObserver'ом уже
#: ПОСЛЕ изменения DOM. Шага не даёт — это состояние-наблюдение, из которого
#: сборщик достраивает наборы после-состояний истории редактора.
_FACT_EDITOR_STATE: Final[str] = "editor_state"
#: Завершение сетевого запроса при записи (слой сохранений v8): сессия даёт
#: факт для мутирующих xhr/fetch-ответов, collector сопоставляет его с
#: кликом-триггером сохранения и выводит исход запроса.
FACT_SAVE_RESPONSE: Final[str] = "save_response"
_FACT_SAVE_RESPONSE: Final[str] = FACT_SAVE_RESPONSE
_FACT_FIELD_FOCUS: Final[str] = "field_focus"
_FACT_FIELD_INPUT: Final[str] = "field_input"
_FACT_FIELD_END: Final[str] = "field_end"
_FACT_KEY: Final[str] = "key"
_FACT_SELECT: Final[str] = "select"
_FACT_HOVER: Final[str] = "hover"
_FACT_SCROLL: Final[str] = "scroll"
_FACT_WHEEL: Final[str] = "wheel"
_FACT_DRAG: Final[str] = "drag"
_FACT_SPA: Final[str] = "spa"
_FACT_EPOCH_END: Final[str] = "epoch_end"
_FACT_DOC_START: Final[str] = "doc_start"

#: Диагностические факты записи: открытие нативного диалога ({method}), скачивание
#: и вторая вкладка шагов не создают; исход dialog_result становится шагом dialog.
#: URL скачивания/вкладки и сообщение диалога не пишутся. SPA без владельца шагом не
#: выражается (схема v1 не имеет представления) — он считается в orphan_spa.
_FACT_DIALOG: Final[str] = "dialog"
_FACT_DIALOG_RESULT: Final[str] = "dialog_result"
_FACT_DOWNLOAD: Final[str] = "download"
_FACT_TAB: Final[str] = "tab"

#: Публичные имена диагностических типов для потребителей журнала записи (cli):
#: строки значений поля type в потоке фактов; внутренние _FACT_* не экспортируются.
FACT_DIAGNOSTIC_DIALOG: Final[str] = _FACT_DIALOG
FACT_DIAGNOSTIC_DOWNLOAD: Final[str] = _FACT_DOWNLOAD
FACT_DIAGNOSTIC_TAB: Final[str] = _FACT_TAB
FACT_READY: Final[str] = "ready"
_FACT_READY: Final[str] = FACT_READY

#: Факты действий пользователя — владельцев поглощения границы перехода
#: (hover/scroll — состояния курсора и прокрутки, а не действия): любой из них
#: показывает, что поглощённый переход уже принадлежит прошлой смене документа —
#: следующий doc_start вправе синтезировать navigate на общих основаниях.
_FACT_ACTION_TYPES: Final[frozenset[str]] = frozenset(
    {
        _FACT_CLICK,
        _FACT_DOUBLE_CLICK,
        _FACT_DIALOG_RESULT,
        _FACT_FIELD_FOCUS,
        _FACT_FIELD_INPUT,
        _FACT_FIELD_END,
        _FACT_KEY,
        _FACT_SELECT,
        _FACT_DRAG,
    }
)

#: Факты границы документов: новый документ анонсирует себя (надёжно), флуш
#: перед выгрузкой помечает смерть документа (best-effort, R-9).
_FACT_DOCUMENT_BOUNDARY: Final[frozenset[str]] = frozenset(
    {_FACT_DOC_START, _FACT_EPOCH_END}
)

#: Диагностические факты потока записи: сборщик молча пропускает их (шагов
#: нет, открытые шаги и атрибуция переходов не затронуты); сводку печатает cli.
_FACT_DIAGNOSTIC_TYPES: Final[frozenset[str]] = frozenset(
    {_FACT_DIALOG, _FACT_DOWNLOAD, _FACT_TAB}
)

#: Управляющие клавиши (AD-6): завершают шаг type и дают отдельный keypress.
#: Значения — KeyboardEvent.key дословно (канон клавиши Escape — «Escape»).
_CONTROL_KEYS: Final[frozenset[str]] = frozenset({"Enter", "Escape", "Tab"})


def _epoch_of(fact: Mapping[str, object]) -> int | None:
    """Эпоха документа из факта или None; bool подклассом int не считается."""

    epoch = fact.get("epoch")
    return epoch if type(epoch) is int else None


def _fact_time_of(fact: Mapping[str, object]) -> int | None:
    """Абсолютная метка времени: timeOrigin + event.timeStamp, округлённая
    страницей до миллисекунд; None — «страница не дала» (старые
    сегменты без t и битые значения) — трактуется прежним поведением
    материализации. bool подклассом int не считается (та же строгость, что у
    эпохи). Метка — транспортное поле факта: в targets[] не попадает,
    гистограммы и журнал сборки не меняет."""

    return _fact_int_field(fact, "t")


def _fact_int_field(fact: Mapping[str, object], key: str) -> int | None:
    """Целочисленное поле факта (bool не считается int) или None."""

    value = fact.get(key)
    return value if type(value) is int else None


def _wheel_event_of(fact: Mapping[str, object]) -> WheelEvent | None:
    x = fact.get("x")
    y = fact.get("y")
    delta_x = fact.get("delta_x")
    delta_y = fact.get("delta_y")
    shift = fact.get("shift", False)
    if type(x) is not int or type(y) is not int or type(shift) is not bool:
        return None
    if not _valid_wheel_delta(delta_x) or not _valid_wheel_delta(delta_y):
        return None
    return WheelEvent(x=x, y=y, delta_x=delta_x, delta_y=delta_y, shift=shift)


def _valid_wheel_delta(value: object) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _drag_coords_of(fact: Mapping[str, object]) -> DragCoords | None:
    """Координаты переноса из факта drag или None; битый факт (не четверка
    целых — страница округляет page-координаты до целых сама) шага не даёт,
    остальные факты потока не затронуты."""

    from_x = fact.get("from_x")
    from_y = fact.get("from_y")
    to_x = fact.get("to_x")
    to_y = fact.get("to_y")
    if (
        type(from_x) is not int
        or type(from_y) is not int
        or type(to_x) is not int
        or type(to_y) is not int
    ):
        return None
    return DragCoords(from_x=from_x, from_y=from_y, to_x=to_x, to_y=to_y)


def _utf8_clean(text: str) -> str:
    """Нормализует строку к кодируемой в UTF-8: одинокая половина суррогатной
    пары (эмодзи на границе усечения или вставки) заменяется, чтобы запись
    файла не падала UnicodeEncodeError'ом."""

    return text.encode("utf-8", "replace").decode("utf-8")


def _fact_str(fact: Mapping[str, object], key: str) -> str | None:
    """Строковое значение факта, нормализованное к UTF-8; пустое и нестроковое —
    None (та же нормализация, что в _targets_of)."""

    value = fact.get(key)
    if isinstance(value, str) and value:
        return _utf8_clean(value)
    return None
