"""Контракт схемы v1 сценария: типы и строгий parse/validate/serialize (AD-6, AD-11).

Единственное место разбора и сериализации сценария: службы слоёв собственных
парсеров не содержат. Парсер толерантности к новому формату не имеет — она
появится только с новой ``schema_version``. После валидации сценарий иммутабелен.

Внутренние формы элементов контракта (id = UUIDv4, элементы targets[] = {kind,
value}, адрес navigate в ``value``, координаты ``coords``, sentinel маскированного
значения, по-типовая обязательность полей) зафиксированы в schema-v1.md эпика и
меняются только вместе с ``schema_version``.
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Final, cast

from fbg.models.errors import ScenarioValidationError, step_error

SCHEMA_VERSION: Final[int] = 1

#: Маркер маскированного значения (NFR-6): записывается вместо секрета при записи;
#: реплей вводит его в поле дословно — это значение-подстановка, а не секрет
#: (решение зафиксировано схемой v1; секретов в сценарии нет по построению).
MASKED_VALUE: Final[str] = "__FBG_MASKED__"

_ABSOLUTE_SCHEMES: Final[tuple[str, ...]] = ("http://", "https://")

_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {"schema_version", "start_path", "viewport", "steps", "duration_ms"},
)
_REQUIRED_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {"schema_version", "start_path", "viewport", "steps"}
)
_STEP_KEYS: Final[frozenset[str]] = frozenset(
    {"id", "type", "targets", "value", "transition", "key", "coords", "duration_ms"},
)
_REQUIRED_STEP_KEYS: Final[frozenset[str]] = frozenset({"id", "type"})
_VIEWPORT_KEYS: Final[frozenset[str]] = frozenset({"width", "height"})
_TARGET_KEYS: Final[frozenset[str]] = frozenset({"kind", "value"})
_POINT_COORD_KEYS: Final[frozenset[str]] = frozenset({"x", "y"})
_WHEEL_COORD_KEYS: Final[frozenset[str]] = frozenset({"events"})
_WHEEL_EVENT_KEYS: Final[frozenset[str]] = frozenset(
    {"x", "y", "delta_x", "delta_y", "shift"}
)
_DRAG_COORD_KEYS: Final[frozenset[str]] = frozenset({"from_x", "from_y", "to_x", "to_y"})


class StepType(Enum):
    """Таксономия шагов схемы v1 (AD-6); все восемь типов исполнимы реплеем."""

    CLICK = "click"
    TYPE = "type"
    KEYPRESS = "keypress"
    SELECT_OPTION = "select_option"
    HOVER = "hover"
    SCROLL = "scroll"
    DRAG_AND_DROP = "drag_and_drop"
    NAVIGATE = "navigate"


class Transition(Enum):
    """Классификация перехода, фиксируемая при записи (AD-5)."""

    FULL = "full"
    SPA = "spa"
    NONE = "none"


class TargetKind(Enum):
    """Закрытое множество видов целей ``targets[]`` (форма — в schema-v1.md)."""

    CSS = "css"  # структурный селектор
    TEXT = "text"  # семантическая цель: видимый текст
    LABEL = "label"  # семантическая цель: подпись поля/кнопки
    PLACEHOLDER = "placeholder"  # семантическая цель: placeholder ввода
    TEST_ID = "test-id"  # семантическая цель: тестовый атрибут


@dataclass(frozen=True)
class _TypeRule:
    """По-типовая обязательность полей шага (формы фиксированы в schema-v1.md)."""

    required: frozenset[str]
    forbidden: frozenset[str]


_TYPE_RULES: Final[dict[StepType, _TypeRule]] = {
    StepType.CLICK: _TypeRule(
        required=frozenset({"targets"}), forbidden=frozenset({"value", "key", "coords"})
    ),
    StepType.TYPE: _TypeRule(
        required=frozenset({"targets", "value"}), forbidden=frozenset({"key", "coords"})
    ),
    StepType.KEYPRESS: _TypeRule(
        required=frozenset({"key"}), forbidden=frozenset({"targets", "value", "coords"})
    ),
    StepType.SELECT_OPTION: _TypeRule(
        required=frozenset({"targets", "value"}), forbidden=frozenset({"key", "coords"})
    ),
    StepType.HOVER: _TypeRule(
        required=frozenset({"targets"}), forbidden=frozenset({"value", "key", "coords"})
    ),
    StepType.SCROLL: _TypeRule(
        required=frozenset({"coords"}), forbidden=frozenset({"value", "key"})
    ),
    StepType.DRAG_AND_DROP: _TypeRule(
        required=frozenset({"coords"}), forbidden=frozenset({"targets", "value", "key"})
    ),
    StepType.NAVIGATE: _TypeRule(
        required=frozenset({"value"}), forbidden=frozenset({"key", "coords"})
    ),
}

_VALUE_TYPES: Final[frozenset[StepType]] = frozenset(
    {StepType.NAVIGATE, StepType.TYPE, StepType.SELECT_OPTION}
)
_TARGETED_TYPES: Final[frozenset[StepType]] = frozenset(
    {
        StepType.NAVIGATE,
        StepType.CLICK,
        StepType.TYPE,
        StepType.SELECT_OPTION,
        StepType.HOVER,
        StepType.SCROLL,
    }
)
#: Типы, для которых непустой targets[] обязателен; navigate сохраняет прежнее
#: поведение (цели допустимы, но не требуются).
_TARGET_REQUIRED_TYPES: Final[frozenset[StepType]] = frozenset(
    {StepType.CLICK, StepType.TYPE, StepType.SELECT_OPTION, StepType.HOVER}
)
_COORD_TYPES: Final[frozenset[StepType]] = frozenset({StepType.SCROLL, StepType.DRAG_AND_DROP})


@dataclass(frozen=True)
class Viewport:
    """Размер окна, применяемый при реплее один раз перед первой итерацией (R-8)."""

    width: int
    height: int


@dataclass(frozen=True)
class Target:
    """Элемент упорядоченного набора резервных селекторов (AD-6).

    Порядок в ``targets[]`` выражает приоритет выбора цели.
    """

    kind: TargetKind
    value: str


@dataclass(frozen=True)
class Coords:
    """Смещения прокрутки окна или элемента в пикселях (scroll, AD-6)."""

    x: int
    y: int


@dataclass(frozen=True)
class WheelEvent:
    """Одно событие колёсика: viewport-точка, дельты и состояние Shift."""

    x: int
    y: int
    delta_x: int | float
    delta_y: int | float
    shift: bool


@dataclass(frozen=True)
class WheelCoords:
    """Серия событий колёсика, воспроизводимых в исходном порядке."""

    events: tuple[WheelEvent, ...]


@dataclass(frozen=True)
class DragCoords:
    """Перенос: страница-координаты «откуда» и «куда» в пикселях (drag_and_drop)."""

    from_x: int
    from_y: int
    to_x: int
    to_y: int


@dataclass(frozen=True)
class Step:
    """Шаг сценария; мутация невозможна после загрузки (AD-11).

    ``key`` заполнен только у keypress, ``coords`` — только у scroll ({x, y}
    либо {events}) и drag_and_drop ({from_x, from_y, to_x, to_y}); у scroll
    необязательные targets задают элемент; прочие поля равны None.
    """

    id: str
    type: StepType
    targets: tuple[Target, ...] = ()
    value: str | None = None
    transition: Transition = Transition.FULL
    key: str | None = None
    coords: Coords | WheelCoords | DragCoords | None = None
    duration_ms: float | None = None


@dataclass(frozen=True)
class Scenario:
    """Загруженный сценарий схемы v1; иммутабелен (AD-11).

    ``schema_version`` не хранится полем: парсер принимает только значение 1,
    сериализатор всегда пишет константу SCHEMA_VERSION.
    """

    start_path: str
    viewport: Viewport
    steps: tuple[Step, ...]
    duration_ms: float | None = None


def is_absolute_url(value: str) -> bool:
    """Верно ли, что адрес — абсолютный http(s)-URL."""
    return value.startswith(_ABSOLUTE_SCHEMES)


def resolve_url(address: str, origin: str) -> str:
    """Адрес navigate / start_path → абсолютный URL (семантика значения, AD-6).

    Абсолютный http(s)-URL возвращается как есть; путь приклеивается к origin.
    После валидации путь гарантированно начинается с ``/``.
    """
    if is_absolute_url(address):
        return address
    return origin.rstrip("/") + address


def parse_scenario(data: str | bytes) -> Scenario:
    """Единственная точка загрузки сценария (AD-11): строгая валидация, ошибки с номером шага."""

    try:
        raw: object = json.loads(data)
    except json.JSONDecodeError as exc:
        position = f"строка {exc.lineno}, столбец {exc.colno}"
        raise ScenarioValidationError(
            f"некорректный JSON: {exc.msg}", json_position=position
        ) from exc
    except UnicodeDecodeError as exc:
        raise ScenarioValidationError(f"сценарий не в UTF-8: {exc}") from exc
    if not isinstance(raw, dict):
        raise ScenarioValidationError("корень сценария должен быть JSON-объектом")
    root = cast(dict[str, object], raw)
    _check_root_keys(root)
    _check_schema_version(root["schema_version"])
    start_path = _check_start_path(root["start_path"])
    viewport = _parse_viewport(root["viewport"])
    steps = _parse_steps(root["steps"])
    duration_ms = (
        _optional_duration(root["duration_ms"], "duration_ms")
        if "duration_ms" in root
        else None
    )
    return Scenario(
        start_path=start_path,
        viewport=viewport,
        steps=steps,
        duration_ms=duration_ms,
    )


def serialize_scenario(scenario: Scenario) -> str:
    """Единственная точка сериализации сценария (AD-11); каноническая форма — schema-v1.md."""

    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "start_path": scenario.start_path,
        "viewport": {"width": scenario.viewport.width, "height": scenario.viewport.height},
        "steps": [_step_payload(step) for step in scenario.steps],
    }
    if scenario.duration_ms is not None:
        payload["duration_ms"] = scenario.duration_ms
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _check_root_keys(root: dict[str, object]) -> None:
    keys = frozenset(root)
    unknown = sorted(keys - _ROOT_KEYS)
    if unknown:
        raise ScenarioValidationError(
            "неизвестные поля корня: "
            + ", ".join(unknown)
            + "; допустимые: schema_version, start_path, viewport, steps, duration_ms"
        )
    missing = sorted(_REQUIRED_ROOT_KEYS - keys)
    if missing:
        raise ScenarioValidationError(
            "отсутствуют обязательные поля корня: " + ", ".join(missing)
        )


def _check_schema_version(raw: object) -> None:
    if type(raw) is not int or raw != SCHEMA_VERSION:
        raise ScenarioValidationError(
            f"поддерживается только schema_version={SCHEMA_VERSION}, получено: {raw!r}"
        )


def _check_start_path(raw: object) -> str:
    if not isinstance(raw, str) or not raw.startswith("/"):
        raise ScenarioValidationError("start_path должен быть маршрутом без хоста, начиная с '/'")
    return raw


def _optional_duration(raw: object, what: str) -> float:
    if (
        not isinstance(raw, (int, float))
        or isinstance(raw, bool)
        or raw < 0
        or not math.isfinite(raw)
    ):
        raise ScenarioValidationError(
            f"{what} должен быть конечным неотрицательным числом, получено: {raw!r}"
        )
    return float(raw)


def _parse_positive_int(raw: object, what: str) -> int:
    if type(raw) is not int or raw <= 0:
        raise ScenarioValidationError(f"{what} должен быть целым числом > 0, получено: {raw!r}")
    return raw


def _parse_viewport(raw: object) -> Viewport:
    if not isinstance(raw, dict):
        raise ScenarioValidationError("viewport должен быть объектом {width, height}")
    viewport = cast(dict[str, object], raw)
    if frozenset(viewport) != _VIEWPORT_KEYS:
        raise ScenarioValidationError("viewport допускает ровно поля width и height")
    return Viewport(
        width=_parse_positive_int(viewport["width"], "viewport.width"),
        height=_parse_positive_int(viewport["height"], "viewport.height"),
    )


def _parse_steps(raw: object) -> tuple[Step, ...]:
    if not isinstance(raw, list):
        raise ScenarioValidationError("steps должен быть массивом шагов")
    if not raw:
        raise ScenarioValidationError("сценарий без шагов отвергается (FR-21)")
    steps: list[Step] = []
    seen_ids: set[uuid.UUID] = set()
    for index, item in enumerate(raw):
        steps.append(_parse_step(index, item, seen_ids))
    return tuple(steps)


def _parse_step(index: int, raw: object, seen_ids: set[uuid.UUID]) -> Step:
    if not isinstance(raw, dict):
        raise step_error(index, f"шаг должен быть JSON-объектом, получено: {type(raw).__name__}")
    step_raw = cast(dict[str, object], raw)
    keys = frozenset(step_raw)
    unknown = sorted(keys - _STEP_KEYS)
    if unknown:
        raise step_error(index, "неизвестные поля шага: " + ", ".join(unknown))
    missing = sorted(_REQUIRED_STEP_KEYS - keys)
    if missing:
        raise step_error(index, "отсутствуют обязательные поля шага: " + ", ".join(missing))
    step_type = _parse_step_type(index, step_raw["type"])
    rule = _TYPE_RULES[step_type]
    absent = sorted(rule.required - keys)
    if absent:
        raise step_error(
            index,
            f"для типа '{step_type.value}' отсутствуют обязательные поля: " + ", ".join(absent),
        )
    inapplicable = sorted(rule.forbidden & keys)
    if inapplicable:
        raise step_error(
            index,
            f"для типа '{step_type.value}' поля не применимы: " + ", ".join(inapplicable),
        )
    step_id = _parse_step_id(index, step_raw["id"], seen_ids)
    value = (
        _parse_value(index, step_raw["value"], step_type) if step_type in _VALUE_TYPES else None
    )
    targets = _parse_targets(index, step_raw.get("targets", []))
    if step_type in _TARGET_REQUIRED_TYPES and not targets:
        raise step_error(
            index, f"targets[] должен содержать хотя бы одну цель для типа '{step_type.value}'"
        )
    key = _parse_key(index, step_raw["key"]) if "key" in step_raw else None
    coords = _parse_coords_field(index, step_raw["coords"]) if "coords" in step_raw else None
    if step_type is StepType.SCROLL and not isinstance(coords, (Coords, WheelCoords)):
        raise step_error(index, "scroll.coords должен быть объектом {x, y} либо {events}")
    if step_type is StepType.DRAG_AND_DROP and not isinstance(coords, DragCoords):
        raise step_error(
            index,
            "drag_and_drop.coords должен быть объектом {from_x, from_y, to_x, to_y}",
        )
    if "transition" in step_raw:
        transition = _parse_transition(index, step_raw["transition"])
    else:
        transition = Transition.FULL  # значение по умолчанию (schema-v1.md)
    duration_ms = (
        _optional_duration(step_raw["duration_ms"], "duration_ms")
        if "duration_ms" in step_raw
        else None
    )
    return Step(
        id=step_id,
        type=step_type,
        targets=targets,
        value=value,
        transition=transition,
        key=key,
        coords=coords,
        duration_ms=duration_ms,
    )


def _parse_step_type(index: int, raw: object) -> StepType:
    if not isinstance(raw, str):
        raise step_error(index, f"type должен быть строкой, получено: {raw!r}")
    try:
        return StepType(raw)
    except ValueError:
        known = ", ".join(item.value for item in StepType)
        raise step_error(
            index, f"неизвестный тип шага '{raw}'; известные типы: {known}"
        ) from None


def _parse_step_id(index: int, raw: object, seen_ids: set[uuid.UUID]) -> str:
    if not isinstance(raw, str):
        raise step_error(index, "id должен быть строкой UUIDv4")
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        raise step_error(index, f"id '{raw}' не является корректным UUID") from None
    if parsed.version != 4:
        raise step_error(index, f"id '{raw}' должен быть UUID версии 4")
    if parsed in seen_ids:
        raise step_error(index, f"дубликат id '{raw}' внутри сценария")
    seen_ids.add(parsed)
    return raw


def _parse_value(index: int, raw: object, step_type: StepType) -> str:
    if not isinstance(raw, str) or not raw:
        raise step_error(index, "поле value должно быть непустой строкой")
    if step_type is StepType.NAVIGATE and not (
        raw.startswith("/") or is_absolute_url(raw)
    ):
        raise step_error(
            index,
            "navigate.value — путь от origin портала (начинается с '/') "
            "или абсолютный http(s)-URL",
        )
    return raw


def _parse_key(index: int, raw: object) -> str:
    """``key`` — значение KeyboardEvent.key дословно (AD-6); форма — schema-v1.md."""
    if not isinstance(raw, str) or not raw:
        raise step_error(index, "поле key должно быть непустой строкой")
    return raw


def _coord_int(index: int, raw: object, what: str) -> int:
    # type(...) is int отсекает и bool (подкласс int), и дробные пиксели.
    if type(raw) is not int:
        raise step_error(index, f"{what} должен быть целым числом (пиксели), получено: {raw!r}")
    return raw


def _parse_coords_field(index: int, raw: object) -> Coords | WheelCoords | DragCoords:
    if not isinstance(raw, dict):
        raise step_error(
            index,
            "coords должен быть объектом {x, y}, {events} либо {from_x, from_y, to_x, to_y}",
        )
    coords = cast(dict[str, object], raw)
    keys = frozenset(coords)
    if keys == _POINT_COORD_KEYS:
        return Coords(
            x=_coord_int(index, coords["x"], "coords.x"),
            y=_coord_int(index, coords["y"], "coords.y"),
        )
    if keys == _WHEEL_COORD_KEYS:
        return _parse_wheel_coords(index, coords["events"])
    if keys == _DRAG_COORD_KEYS:
        return DragCoords(
            from_x=_coord_int(index, coords["from_x"], "coords.from_x"),
            from_y=_coord_int(index, coords["from_y"], "coords.from_y"),
            to_x=_coord_int(index, coords["to_x"], "coords.to_x"),
            to_y=_coord_int(index, coords["to_y"], "coords.to_y"),
        )
    raise step_error(
        index,
        "coords допускает ровно поля {x, y}, {events} либо {from_x, from_y, to_x, to_y}",
    )


def _parse_wheel_coords(index: int, raw: object) -> WheelCoords:
    if not isinstance(raw, list) or not raw:
        raise step_error(index, "scroll.coords.events должен быть непустым массивом")
    events: list[WheelEvent] = []
    for position, item in enumerate(raw):
        where = f"coords.events[{position}]"
        if not isinstance(item, dict) or frozenset(item) != _WHEEL_EVENT_KEYS:
            raise step_error(
                index,
                f"{where} допускает ровно поля {{x, y, delta_x, delta_y, shift}}",
            )
        event = cast(dict[str, object], item)
        shift = event["shift"]
        if type(shift) is not bool:
            raise step_error(index, f"{where}.shift должен быть boolean")
        events.append(
            WheelEvent(
                x=_coord_int(index, event["x"], f"{where}.x"),
                y=_coord_int(index, event["y"], f"{where}.y"),
                delta_x=_wheel_delta(index, event["delta_x"], f"{where}.delta_x"),
                delta_y=_wheel_delta(index, event["delta_y"], f"{where}.delta_y"),
                shift=shift,
            )
        )
    return WheelCoords(events=tuple(events))


def _wheel_delta(index: int, raw: object, what: str) -> int | float:
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        raise step_error(index, f"{what} должен быть конечным числом, получено: {raw!r}")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise step_error(index, f"{what} должен быть конечным числом, получено: {raw!r}")
    return raw


def _parse_targets(index: int, raw: object) -> tuple[Target, ...]:
    if not isinstance(raw, list):
        raise step_error(index, "targets должен быть массивом")
    targets: list[Target] = []
    for position, item in enumerate(raw):
        targets.append(_parse_target(index, position, item))
    return tuple(targets)


def _parse_target(index: int, position: int, raw: object) -> Target:
    where = f"targets[{position}]"
    if not isinstance(raw, dict):
        raise step_error(index, f"{where} должен быть объектом {{kind, value}}")
    target_raw = cast(dict[str, object], raw)
    if frozenset(target_raw) != _TARGET_KEYS:
        raise step_error(index, f"{where} допускает ровно поля kind и value")
    kind_raw = target_raw["kind"]
    if not isinstance(kind_raw, str):
        raise step_error(index, f"{where}.kind должен быть строкой")
    try:
        kind = TargetKind(kind_raw)
    except ValueError:
        known = ", ".join(item.value for item in TargetKind)
        raise step_error(
            index, f"{where}: неизвестный kind '{kind_raw}'; допустимые: {known}"
        ) from None
    value = target_raw["value"]
    if not isinstance(value, str) or not value:
        raise step_error(index, f"{where}.value должен быть непустой строкой")
    return Target(kind=kind, value=value)


def _parse_transition(index: int, raw: object) -> Transition:
    # Дефолт подставляет вызывающий код только при отсутствующем ключе;
    # явный JSON null — неверная форма и отвергается (AD-11).
    if not isinstance(raw, str):
        raise step_error(index, "transition должен быть строкой full|spa|none")
    try:
        return Transition(raw)
    except ValueError:
        raise step_error(
            index, f"неизвестное transition '{raw}'; допустимые: full, spa, none"
        ) from None


def _step_payload(step: Step) -> dict[str, object]:
    """Канон шага (schema-v1.md): применимые поля типа пишутся, неприменимые опускаются."""
    payload: dict[str, object] = {"id": step.id, "type": step.type.value}
    if step.type in _VALUE_TYPES:
        if step.value is None:  # не встречается после строгой валидации; защита типов
            raise ValueError(f"шаг типа '{step.type.value}' без value (шаг id={step.id})")
        payload["value"] = step.value
    if step.type in _TARGETED_TYPES and (step.targets or step.type is not StepType.SCROLL):
        payload["targets"] = [
            {"kind": target.kind.value, "value": target.value} for target in step.targets
        ]
    if step.type is StepType.KEYPRESS:
        if step.key is None:  # не встречается после строгой валидации; защита типов
            raise ValueError(f"шаг keypress без key (шаг id={step.id})")
        payload["key"] = step.key
    if step.type in _COORD_TYPES:
        coords = step.coords
        if isinstance(coords, Coords):
            payload["coords"] = {"x": coords.x, "y": coords.y}
        elif isinstance(coords, WheelCoords):
            payload["coords"] = {
                "events": [
                    {
                        "x": event.x,
                        "y": event.y,
                        "delta_x": event.delta_x,
                        "delta_y": event.delta_y,
                        "shift": event.shift,
                    }
                    for event in coords.events
                ]
            }
        elif isinstance(coords, DragCoords):
            payload["coords"] = {
                "from_x": coords.from_x,
                "from_y": coords.from_y,
                "to_x": coords.to_x,
                "to_y": coords.to_y,
            }
        else:  # не встречается после строгой валидации; защита типов
            raise ValueError(f"шаг типа '{step.type.value}' без coords (шаг id={step.id})")
    if step.duration_ms is not None:
        payload["duration_ms"] = step.duration_ms
    payload["transition"] = step.transition.value
    return payload
