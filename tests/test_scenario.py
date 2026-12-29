"""Матрица parse/validate/serialize/иммутабельность схемы v1 (AD-11, AC истории)."""

from __future__ import annotations

import dataclasses
import json
import uuid
from typing import Final

import pytest

from fbg.models.errors import ScenarioValidationError
from fbg.models.scenario import (
    MASKED_VALUE,
    SCHEMA_VERSION,
    Coords,
    DragCoords,
    SaveEvent,
    Scenario,
    Step,
    StepType,
    Target,
    TargetKind,
    ValueChange,
    Viewport,
    WheelCoords,
    WheelEvent,
    _states_match,
    parse_scenario,
    resolve_url,
    select_history_value,
    serialize_scenario,
)


def _step_raw(**overrides: object) -> dict[str, object]:
    step: dict[str, object] = {
        "id": str(uuid.uuid4()),
        "type": "navigate",
        "value": "/page",
    }
    step.update(overrides)
    return step


#: Минимально валидные поля каждого из 8 типов таксономии (AD-6).
_TYPED_STEP_FIELDS: Final[dict[str, dict[str, object]]] = {
    "navigate": {"value": "/page"},
    "click": {"targets": [{"kind": "css", "value": "#btn"}]},
    "hover": {"targets": [{"kind": "text", "value": "Войти"}]},
    "type": {
        "targets": [{"kind": "label", "value": "Логин"}],
        "value": "user@example.com",
    },
    "select_option": {
        "targets": [{"kind": "test-id", "value": "city-select"}],
        "value": "msk",
    },
    "keypress": {"key": "Enter"},
    "scroll": {"coords": {"x": 0, "y": 400}},
    "drag_and_drop": {"coords": {"from_x": 10, "from_y": 20, "to_x": 30, "to_y": 40}},
}


def _typed_step_raw(step_type: str, **overrides: object) -> dict[str, object]:
    step: dict[str, object] = {"id": str(uuid.uuid4()), "type": step_type}
    step.update(_TYPED_STEP_FIELDS[step_type])
    step.update(overrides)
    return step


def _raw(steps: list[dict[str, object]] | None = None, **overrides: object) -> dict[str, object]:
    root: dict[str, object] = {
        "schema_version": 1,
        "start_path": "/main",
        "viewport": {"width": 1280, "height": 800},
        "steps": steps if steps is not None else [_step_raw()],
    }
    root.update(overrides)
    return root


def test_parse_two_navigates() -> None:
    scenario = parse_scenario(json.dumps(_raw([_step_raw(value="/a"), _step_raw(value="/b")])))
    assert len(scenario.steps) == 2
    assert all(step.type is StepType.NAVIGATE for step in scenario.steps)
    assert scenario.start_path == "/main"
    assert scenario.viewport == Viewport(width=1280, height=800)


def test_start_path_query_survives_parse_serialize_and_url_resolution() -> None:
    start_path = "/main?_sfa-orgctx=Apexmed"

    scenario = parse_scenario(json.dumps(_raw(start_path=start_path)))

    assert scenario.start_path == start_path
    assert parse_scenario(serialize_scenario(scenario)).start_path == start_path
    assert resolve_url(scenario.start_path, "https://portal.example") == (
        "https://portal.example/main?_sfa-orgctx=Apexmed"
    )


def test_optional_durations_survive_roundtrip() -> None:
    raw = _raw([_step_raw(duration_ms=125.5)], duration_ms=125.5)

    scenario = parse_scenario(json.dumps(raw))
    payload = json.loads(serialize_scenario(scenario))

    assert scenario.duration_ms == 125.5
    assert scenario.steps[0].duration_ms == 125.5
    assert payload["duration_ms"] == 125.5
    assert payload["steps"][0]["duration_ms"] == 125.5


@pytest.mark.parametrize("bad", [-1, True, "10", None, float("nan")])
def test_invalid_duration_rejected(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw(duration_ms=bad)))
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_step_raw(duration_ms=bad)])))


def test_broken_json_reports_position() -> None:
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario('{"schema_version": ')
    assert err.value.json_position is not None
    assert "строка" in str(err.value)


def test_scenario_not_utf8_rejected() -> None:
    """Байты не-UTF-8 — доменный отказ парсера, а не сырой UnicodeDecodeError."""

    with pytest.raises(ScenarioValidationError, match="UTF-8"):
        parse_scenario('{"start_path": "/путь"}'.encode("cp1251"))


def test_root_not_object_rejected() -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario("[]")


def test_unknown_root_field_rejected() -> None:
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario(json.dumps(_raw(extra="x")))
    assert "extra" in str(err.value)


def test_missing_root_field_rejected() -> None:
    root = _raw()
    del root["viewport"]
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(root))


@pytest.mark.parametrize("bad", [9, "1", True, None])
def test_wrong_schema_version_rejected(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw(schema_version=bad)))


def test_empty_steps_rejected() -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([])))


def test_steps_not_list_rejected() -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw(steps="nope")))  # type: ignore[arg-type]


def test_unknown_step_type_rejected_with_step_number() -> None:
    steps = [_step_raw(value="/a"), _step_raw(type="foo", value="/b")]
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario(json.dumps(_raw(steps)))
    assert err.value.step_index == 2
    assert "шаг 2" in str(err.value)


def test_all_eight_types_parse_with_typed_fields() -> None:
    """Все 8 типов схемы v1 исполнимы и разобраны со своими полями (R4, AD-6)."""

    steps = [_typed_step_raw(name) for name in _TYPED_STEP_FIELDS]
    scenario = parse_scenario(json.dumps(_raw(steps)))
    assert [step.type for step in scenario.steps] == [
        StepType.NAVIGATE,
        StepType.CLICK,
        StepType.HOVER,
        StepType.TYPE,
        StepType.SELECT_OPTION,
        StepType.KEYPRESS,
        StepType.SCROLL,
        StepType.DRAG_AND_DROP,
    ]
    click, hover, type_, select, keypress, scroll, drag = scenario.steps[1:]
    assert click.targets == (Target(TargetKind.CSS, "#btn"),)
    assert hover.value is None and hover.key is None and hover.coords is None
    assert type_.value == "user@example.com"
    assert select.value == "msk"
    assert keypress.key == "Enter" and keypress.targets == () and keypress.value is None
    assert scroll.coords == Coords(x=0, y=400)
    assert drag.coords == DragCoords(from_x=10, from_y=20, to_x=30, to_y=40)


def test_wheel_scroll_roundtrip_preserves_events() -> None:
    events = [
        {"x": 100, "y": 120, "delta_x": 0, "delta_y": -120, "shift": True},
        {"x": 101, "y": 121, "delta_x": 1.5, "delta_y": 80, "shift": False},
    ]
    step = _typed_step_raw(
        "scroll",
        targets=[{"kind": "test-id", "value": "diagram"}],
        coords={"events": events},
    )

    scenario = parse_scenario(json.dumps(_raw([step])))
    payload = json.loads(serialize_scenario(scenario))["steps"][0]

    assert scenario.steps[0].coords == WheelCoords(
        events=(
            WheelEvent(x=100, y=120, delta_x=0, delta_y=-120, shift=True),
            WheelEvent(x=101, y=121, delta_x=1.5, delta_y=80, shift=False),
        )
    )
    assert payload["coords"] == {"events": events}


@pytest.mark.parametrize(
    "bad",
    [
        {"events": []},
        {"events": [{}]},
        {"events": [{"x": 1, "y": 2, "delta_x": 0, "delta_y": 1}]},
        {"events": [{"x": 1, "y": 2, "delta_x": 0, "delta_y": 1, "shift": 1}]},
        {"events": [{"x": 1, "y": 2, "delta_x": True, "delta_y": 1, "shift": False}]},
    ],
)
def test_wheel_scroll_rejects_invalid_events(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_typed_step_raw("scroll", coords=bad)])))


def test_targeted_scroll_roundtrip_preserves_targets_and_offsets() -> None:
    step = _typed_step_raw(
        "scroll",
        targets=[{"kind": "test-id", "value": "table"}],
        coords={"x": 120, "y": 80},
    )

    scenario = parse_scenario(json.dumps(_raw([step])))
    payload = json.loads(serialize_scenario(scenario))["steps"][0]

    assert scenario.steps[0].targets == (Target(TargetKind.TEST_ID, "table"),)
    assert scenario.steps[0].coords == Coords(x=120, y=80)
    assert payload["targets"] == [{"kind": "test-id", "value": "table"}]
    assert payload["coords"] == {"x": 120, "y": 80}


@pytest.mark.parametrize(
    ("step_type", "field"),
    [
        ("click", "targets"),
        ("hover", "targets"),
        ("type", "targets"),
        ("type", "value"),
        ("select_option", "targets"),
        ("select_option", "value"),
        ("keypress", "key"),
        ("scroll", "coords"),
        ("drag_and_drop", "coords"),
        ("navigate", "value"),
    ],
)
def test_missing_required_field_per_type_rejected(step_type: str, field: str) -> None:
    step = _typed_step_raw(step_type)
    del step[field]
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario(json.dumps(_raw([step])))
    assert err.value.step_index == 1


@pytest.mark.parametrize(
    ("step_type", "field"),
    [
        ("click", "value"),
        ("click", "key"),
        ("click", "coords"),
        ("hover", "value"),
        ("hover", "key"),
        ("hover", "coords"),
        ("type", "key"),
        ("type", "coords"),
        ("select_option", "key"),
        ("select_option", "coords"),
        ("keypress", "targets"),
        ("keypress", "value"),
        ("keypress", "coords"),
        ("scroll", "value"),
        ("scroll", "key"),
        ("drag_and_drop", "targets"),
        ("drag_and_drop", "value"),
        ("drag_and_drop", "key"),
        ("navigate", "key"),
        ("navigate", "coords"),
    ],
)
def test_inapplicable_field_per_type_rejected(step_type: str, field: str) -> None:
    step = _typed_step_raw(step_type)
    step[field] = {"targets": [], "value": "x", "key": "Tab", "coords": {"x": 1, "y": 2}}[field]
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario(json.dumps(_raw([step])))
    assert f"'{step_type}'" in str(err.value)
    assert field in str(err.value)


def test_empty_targets_for_targeted_type_rejected() -> None:
    step = _typed_step_raw("click", targets=[])
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario(json.dumps(_raw([step])))
    assert "хотя бы одну цель" in str(err.value)


def test_navigate_still_allows_empty_targets() -> None:
    step = _typed_step_raw("navigate", targets=[])
    scenario = parse_scenario(json.dumps(_raw([step])))
    assert scenario.steps[0].targets == ()


def test_masked_value_is_legal_type_input() -> None:
    """MASKED_VALUE — обычное значение-подстановка для type (NFR-6, решение схемы v1)."""

    step = _typed_step_raw("type", value=MASKED_VALUE)
    scenario = parse_scenario(json.dumps(_raw([step])))
    assert scenario.steps[0].value == "__FBG_MASKED__"


@pytest.mark.parametrize("bad", [{"x": "a", "y": 1}, {"x": 1}, {"x": True, "y": 1},
                                {"x": 1.5, "y": 1}, {"from_x": 1, "from_y": 2, "to_x": 3}])
def test_scroll_rejects_non_point_coords(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_typed_step_raw("scroll", coords=bad)])))


@pytest.mark.parametrize("bad", [{"x": 1, "y": 2}, {"from_x": 1, "from_y": 2, "to_x": 3},
                                 {"from_x": "a", "from_y": 2, "to_x": 3, "to_y": 4}])
def test_drag_rejects_non_drag_coords(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_typed_step_raw("drag_and_drop", coords=bad)])))


def test_negative_coords_are_integers_and_allowed() -> None:
    step = _typed_step_raw("scroll", coords={"x": -10, "y": 0})
    scenario = parse_scenario(json.dumps(_raw([step])))
    assert scenario.steps[0].coords == Coords(x=-10, y=0)


def test_canon_omits_inapplicable_fields_per_type() -> None:
    """Канон сериализации: применимые поля типа пишутся, неприменимые опускаются."""

    steps = [_typed_step_raw(name) for name in _TYPED_STEP_FIELDS]
    payload = json.loads(serialize_scenario(parse_scenario(json.dumps(_raw(steps)))))
    by_type = {item["type"]: item for item in payload["steps"]}
    assert set(by_type["navigate"]) == {"id", "type", "value", "targets", "transition"}
    assert set(by_type["click"]) == {"id", "type", "targets", "transition"}
    assert set(by_type["hover"]) == {"id", "type", "targets", "transition"}
    assert set(by_type["type"]) == {"id", "type", "targets", "value", "transition"}
    assert set(by_type["select_option"]) == {"id", "type", "targets", "value", "transition"}
    assert set(by_type["keypress"]) == {"id", "type", "key", "transition"}
    assert set(by_type["scroll"]) == {"id", "type", "coords", "transition"}
    assert by_type["scroll"]["coords"] == {"x": 0, "y": 400}
    assert set(by_type["drag_and_drop"]) == {"id", "type", "coords", "transition"}
    assert by_type["drag_and_drop"]["coords"] == {
        "from_x": 10, "from_y": 20, "to_x": 30, "to_y": 40,
    }


def test_mixed_scenario_roundtrip_is_idempotent() -> None:
    steps = [_typed_step_raw(name) for name in _TYPED_STEP_FIELDS]
    scenario = parse_scenario(json.dumps(_raw(steps)))
    once = serialize_scenario(scenario)
    reparsed = parse_scenario(once)
    assert reparsed == scenario
    assert serialize_scenario(reparsed) == once


def test_duplicate_step_ids_rejected() -> None:
    same = str(uuid.uuid4())
    steps = [_step_raw(id=same, value="/a"), _step_raw(id=same, value="/b")]
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario(json.dumps(_raw(steps)))
    assert "дубликат" in str(err.value)


@pytest.mark.parametrize("bad", ["not-a-uuid", str(uuid.uuid1()), 12345])
def test_non_uuid4_ids_rejected(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_step_raw(id=bad)])))


def test_missing_navigate_value_rejected() -> None:
    step = _step_raw()
    del step["value"]
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([step])))


@pytest.mark.parametrize("bad", ["main", "", "ftp://host/x"])
def test_navigate_value_shape_rejected(bad: str) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_step_raw(value=bad)])))


def test_invalid_transition_rejected() -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_step_raw(transition="instant")])))


def test_transition_defaults_to_full() -> None:
    scenario = parse_scenario(json.dumps(_raw()))
    assert scenario.steps[0].transition.value == "full"


def test_explicit_null_transition_rejected() -> None:
    steps = [_step_raw(transition=None)]
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw(steps)))


@pytest.mark.parametrize(
    "bad",
    [
        {"width": 1},
        {"width": -5, "height": 5},
        {"width": "x", "height": 5},
        {"width": 1, "height": 2, "depth": 3},
    ],
)
def test_invalid_viewport_rejected(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw(viewport=bad)))


def test_unknown_step_field_rejected_with_step_number() -> None:
    with pytest.raises(ScenarioValidationError) as err:
        parse_scenario(json.dumps(_raw([_step_raw(mouse="left")])))
    assert err.value.step_index == 1
    assert "mouse" in str(err.value)


def test_targets_valid_form_parsed() -> None:
    step = _step_raw(targets=[{"kind": "css", "value": "#id"}, {"kind": "text", "value": "Войти"}])
    scenario = parse_scenario(json.dumps(_raw([step])))
    assert scenario.steps[0].targets == (
        Target(TargetKind.CSS, "#id"),
        Target(TargetKind.TEXT, "Войти"),
    )


@pytest.mark.parametrize(
    "bad",
    [["kind-only"], [{"kind": "xpath", "value": "//a"}], [{"kind": "css"}], [{"value": "v"}]],
)
def test_targets_invalid_forms_rejected(bad: object) -> None:
    with pytest.raises(ScenarioValidationError):
        parse_scenario(json.dumps(_raw([_step_raw(targets=bad)])))


def test_targets_absent_defaults_to_empty_tuple() -> None:
    scenario = parse_scenario(json.dumps(_raw()))
    assert scenario.steps[0].targets == ()


def test_scenario_is_frozen() -> None:
    scenario = parse_scenario(json.dumps(_raw()))
    with pytest.raises(dataclasses.FrozenInstanceError):
        scenario.start_path = "/other"  # type: ignore[misc]


def test_step_is_frozen() -> None:
    scenario = parse_scenario(json.dumps(_raw()))
    with pytest.raises(dataclasses.FrozenInstanceError):
        scenario.steps[0].value = "/other"  # type: ignore[misc]


def test_steps_container_is_immutable_tuple() -> None:
    scenario = parse_scenario(json.dumps(_raw()))
    assert isinstance(scenario.steps, tuple)


def test_serialize_roundtrip_preserves_scenario() -> None:
    original = parse_scenario(
        json.dumps(_raw([_step_raw(value="/a", targets=[{"kind": "text", "value": "Войти"}])]))
    )
    text = serialize_scenario(original)
    reparsed = parse_scenario(text)
    assert reparsed == original
    payload = json.loads(text)
    assert payload["schema_version"] == original.schema_version == 1
    assert SCHEMA_VERSION == 8
    assert payload["steps"][0]["targets"][0]["kind"] == "text"


def test_serialize_is_canonical_idempotent() -> None:
    scenario = parse_scenario(json.dumps(_raw()))
    once = serialize_scenario(scenario)
    assert serialize_scenario(parse_scenario(once)) == once


def test_resolve_url_paths_and_absolute() -> None:
    origin = "http://localhost:9090"
    assert resolve_url("/main", origin) == "http://localhost:9090/main"
    assert resolve_url("http://example.com/x", origin) == "http://example.com/x"
    assert resolve_url("https://example.com/x", "http://localhost:9090/") == "https://example.com/x"


def test_masked_value_sentinel_fixed() -> None:
    assert MASKED_VALUE == "__FBG_MASKED__"


def _v2_step(step_type: str, **fields: object) -> dict[str, object]:
    return _step_raw(type=step_type, **fields)


def test_v2_editing_steps_and_empty_values_roundtrip() -> None:
    double_click = _v2_step(
        "double_click", targets=[{"kind": "css", "value": "#cell"}]
    )
    double_click.pop("value")
    accepted = _v2_step("dialog", key="Enter", value="")
    accepted.pop("targets", None)
    dismissed = _v2_step("dialog", key="Escape")
    dismissed.pop("value")
    empty_edit = _v2_step(
        "type", targets=[{"kind": "css", "value": "[contenteditable]"}], value=""
    )
    raw = _raw(
        [double_click, empty_edit, accepted, dismissed], schema_version=2
    )

    scenario = parse_scenario(json.dumps(raw))
    payload = json.loads(serialize_scenario(scenario))

    assert scenario.schema_version == 2
    assert [step.type for step in scenario.steps] == [
        StepType.DOUBLE_CLICK,
        StepType.TYPE,
        StepType.DIALOG,
        StepType.DIALOG,
    ]
    assert scenario.steps[1].value == ""
    assert scenario.steps[2].key == "Enter" and scenario.steps[2].value == ""
    assert scenario.steps[3].key == "Escape" and scenario.steps[3].value is None
    assert "value" not in payload["steps"][3]
    assert parse_scenario(serialize_scenario(scenario)) == scenario


@pytest.mark.parametrize("step_type", ["double_click", "dialog"])
def test_v1_rejects_v2_step_types(step_type: str) -> None:
    step = _v2_step(step_type, key="Enter")
    step.pop("value")
    with pytest.raises(ScenarioValidationError, match="schema_version=2"):
        parse_scenario(json.dumps(_raw([step])))


def test_v1_rejects_empty_type_value() -> None:
    step = _typed_step_raw("type", value="")
    with pytest.raises(ScenarioValidationError, match="непустой строкой"):
        parse_scenario(json.dumps(_raw([step])))


@pytest.mark.parametrize("key", ["Tab", "", None])
def test_dialog_rejects_non_choice_keys(key: object) -> None:
    step = _v2_step("dialog", key=key)
    step.pop("value")
    with pytest.raises(ScenarioValidationError, match="dialog.key|поле key"):
        parse_scenario(json.dumps(_raw([step], schema_version=2)))


def test_v3_type_roundtrip_preserves_before_value() -> None:
    step = _typed_step_raw("type", value="6", before_value="4")
    scenario = parse_scenario(json.dumps(_raw([step], schema_version=3)))

    assert scenario.schema_version == 3
    assert scenario.steps[0].before_value == "4"
    assert scenario.steps[0].value == "6"
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_v3_before_value_allows_empty_string() -> None:
    step = _typed_step_raw("type", value="6", before_value="")
    scenario = parse_scenario(json.dumps(_raw([step], schema_version=3)))

    assert scenario.steps[0].before_value == ""
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_v2_rejects_before_value() -> None:
    step = _typed_step_raw("type", value="6", before_value="4")
    with pytest.raises(ScenarioValidationError, match="schema_version=3"):
        parse_scenario(json.dumps(_raw([step], schema_version=2)))


def test_v4_editor_history_roundtrip() -> None:
    step = _typed_step_raw(
        "type", value="6", before_value="4", editor="editor-1"
    )
    raw = _raw([step], schema_version=4)
    raw["editors"] = {
        "editor-1": {
            "targets": step["targets"],
            "values": ["4", "6", "", "9"],
        }
    }

    scenario = parse_scenario(json.dumps(raw))

    assert scenario.schema_version == 4
    assert scenario.steps[0].editor == "editor-1"
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("4", "6"), ("6", ""), ("", "9")]
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_v5_click_choice_roundtrip() -> None:
    step = _typed_step_raw("click", value="шоколадное", editor="editor-choice")
    raw = _raw([step], schema_version=5)
    raw["editors"] = {
        "editor-choice": {"targets": step["targets"], "values": ["ванильное", "шоколадное"]}
    }

    scenario = parse_scenario(json.dumps(raw))

    assert scenario.schema_version == 5
    assert scenario.steps[0].value == "шоколадное"
    assert scenario.steps[0].editor == "editor-choice"
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_v6_editor_history_and_native_select_roundtrip() -> None:
    click = _typed_step_raw(
        "click",
        value="шоколадное",
        before_value="ванильное",
        editor="editor-choice",
    )
    select = _typed_step_raw(
        "select_option",
        value="msk",
        before_value="",
        editor="editor-select",
    )
    raw = _raw([click, select], schema_version=6)
    raw["editors"] = {
        "editor-choice": {
            "targets": click["targets"],
            "history": [
                {"before": "ванильное", "after": "шоколадное"},
                {"before": "шоколадное", "after": "ванильное"},
            ],
        },
        "editor-select": {
            "targets": select["targets"],
            "history": [{"before": "", "after": "msk"}],
        },
    }

    scenario = parse_scenario(json.dumps(raw))

    assert scenario.schema_version == 6
    assert scenario.steps[0].before_value == "ванильное"
    assert scenario.steps[1].editor == "editor-select"
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("ванильное", "шоколадное"), ("шоколадное", "ванильное")]
    serialized = serialize_scenario(scenario)
    assert "history" in serialized and '"values"' not in serialized
    assert parse_scenario(serialized) == scenario


#: История мульти-ячейки «Цвет» (модель наборов 2.26): последовательность
#: состояний-наборов — {Зеленый} → {} → {Синий} → {Синий, Белый}. После
#: последнего клика ячейка остаётся в паре чипов; это конечное after истории.
_CHIP_HISTORY: Final[tuple[ValueChange, ...]] = (
    ValueChange(before=("Зеленый",), after=()),
    ValueChange(before=(), after=("Синий",)),
    ValueChange(before=("Синий",), after=("Синий", "Белый")),
)


def test_states_match_normalizes_chip_sets() -> None:
    """Канон состояния (2.26): одиночная строка и набор из одного чипа
    совпадают; порядок чипов не важен; склейка текста чипов набором НЕ является;
    пустое состояние (""/()/пустой набор) совпадает только с пустым."""

    assert _states_match("Синий", ("Синий",))
    assert _states_match(("Белый", "Синий"), ("Синий", "Белый"))
    assert _states_match((), "")
    assert _states_match("Синий  Белый", ("Синий", "Белый")) is False
    assert _states_match("Синий Белый", ("Синий", "Белый")) is False
    assert _states_match("", ("Синий",)) is False


def test_select_history_value_walks_chip_sets_backward() -> None:
    """Обратный ход (чётная итерация) откатывает набор к before совпавшей
    записи: из {Синий, Белый} цепочка просит {Синий} (before последней записи)."""

    selected, cursor = select_history_value(
        _CHIP_HISTORY, ("Синий", "Белый"), None, forward=False
    )
    assert selected == ("Синий",)
    assert cursor == (2 - 1) % 3


def test_select_history_value_walks_chip_sets_forward() -> None:
    """Прямой ход (нечётная итерация) двигает набор к after записи, before
    которой совпал с текущим состоянием: из {Синий} — к {Синий, Белый},
    курсор шагает вперёд по кругу."""

    selected, cursor = select_history_value(
        _CHIP_HISTORY, ("Синий",), None, forward=True
    )
    assert selected == ("Синий", "Белый")
    assert cursor == (2 + 1) % 3


def test_select_history_value_set_match_ignores_order() -> None:
    """Сопоставление набора с записью истории не зависит от порядка чипов:
    текущее {Белый, Синий} совпадает с записанным {Синий, Белый}."""

    ordered, _ = select_history_value(_CHIP_HISTORY, ("Синий", "Белый"), None)
    shuffled, _ = select_history_value(_CHIP_HISTORY, ("Белый", "Синий"), None)
    assert ordered == shuffled


def test_select_history_value_concatenation_falls_back_to_chain() -> None:
    """Склейка чипов «Синий Белый» не совпадает ни с одним набором истории
    (корень бага v6): цепочка не находит совпадения и падает в канонический
    шаг по направлению (before последней записи на откате, after первой — на
    прямом ходе), а не в набор {Синий, Белый}."""

    backward, back_cursor = select_history_value(
        _CHIP_HISTORY, "Синий Белый", None, forward=False
    )
    assert backward == ("Синий",)
    assert back_cursor == (2 - 1) % 3

    forward, fwd_cursor = select_history_value(
        _CHIP_HISTORY, "Синий Белый", None, forward=True
    )
    assert forward == ()
    assert fwd_cursor == 1


def test_select_history_value_repeated_states_walk_exact_reverse_and_forward() -> None:
    """2.26/AC4: при повторяющихся состояниях в цепочке обратная итерация идёт
    строго с конца к началу, а прямая — строго с начала к концу (курсор шагает
    +1 от 0), не перескакивая на последнюю запись с тем же состоянием."""

    def walk(
        history: tuple[ValueChange, ...],
        state: str | tuple[str, ...] | None,
        *,
        forward: bool,
    ) -> list[str | tuple[str, ...]]:
        cursor: int | None = None
        visited: list[str | tuple[str, ...]] = []
        for _ in history:
            value, cursor = select_history_value(
                history, state, cursor, forward=forward
            )
            visited.append(value)
            if state is not None:
                state = value
        return visited

    non_cyclic = (
        ValueChange("", "Красный"),
        ValueChange("Красный", "Зеленый"),
        ValueChange("Зеленый", ""),
        ValueChange("", "Зеленый"),
    )
    assert walk(non_cyclic, "Зеленый", forward=False) == ["", "Зеленый", "Красный", ""]
    assert walk(non_cyclic, "", forward=True) == ["Красный", "Зеленый", "", "Зеленый"]

    owner_chain = (
        ValueChange("", "Красный"),
        ValueChange("Красный", "Зеленый"),
        ValueChange("Зеленый", ""),
        ValueChange("", ("Красный", "Зеленый")),
        ValueChange(("Красный", "Зеленый"), ""),
    )
    assert walk(owner_chain, "", forward=False) == [
        ("Красный", "Зеленый"),
        "",
        "Зеленый",
        "Красный",
        "",
    ]
    assert walk(owner_chain, "", forward=True) == [
        "Красный",
        "Зеленый",
        "",
        ("Красный", "Зеленый"),
        "",
    ]
    # Без прочитанного состояния (current=None) направление также соблюдается.
    assert walk(non_cyclic, None, forward=False) == ["", "Зеленый", "Красный", ""]
    assert walk(non_cyclic, None, forward=True) == ["Красный", "Зеленый", "", "Зеленый"]


def test_chip_set_state_roundtrips_through_serialization() -> None:
    """Канон v7 (2.26): состояние-набор, переходящее через JSON, становится
    массивом строк и читается обратно в tuple; одиночные строки остаются
    строками; пустой набор — пустой массив."""

    click = _typed_step_raw(
        "click",
        value="Белый",
        before_value=["Синий", "Белый"],
        editor="editor-color",
    )
    raw = _raw([click], schema_version=7)
    raw["editors"] = {
        "editor-color": {
            "targets": click["targets"],
            "history": [
                {"before": ["Зеленый"], "after": []},
                {"before": [], "after": ["Синий"]},
                {"before": ["Синий"], "after": ["Синий", "Белый"]},
            ],
        }
    }

    scenario = parse_scenario(json.dumps(raw))

    assert scenario.schema_version == 7
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [
        (("Зеленый",), ()),
        ((), ("Синий",)),
        (("Синий",), ("Синий", "Белый")),
    ]
    assert scenario.steps[0].before_value == ("Синий", "Белый")

    payload = json.loads(serialize_scenario(scenario))
    assert payload["editors"]["editor-color"]["history"][2] == {
        "before": ["Синий"],
        "after": ["Синий", "Белый"],
    }
    assert payload["steps"][0]["before_value"] == ["Синий", "Белый"]
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_parse_restores_joined_chip_string_to_set() -> None:
    """Снимок мульти-ячейки регистратора может не отдать набор, и в историю
    попадает склейка текста чипов (innerText) одной строкой. При загрузке
    такая склейка восстанавливается в набор по точному совпадению с
    конкатенацией элементов записанного набора того же редактора; одиночные
    строки и редакторы без наборов остаются строками (домен v6)."""

    click = _typed_step_raw("click", value="Зеленый", editor="editor-color")
    raw = _raw([click], schema_version=8)
    raw["editors"] = {
        "editor-color": {
            "targets": click["targets"],
            "history": [
                {"before": "Синий Зеленый", "after": "Зеленый"},
                {"before": "Зеленый", "after": ["Синий", "Зеленый"]},
            ],
        },
        "editor-choice": {
            "targets": click["targets"],
            "history": [{"before": "ванильное", "after": "шоколадное"}],
        },
    }

    scenario = parse_scenario(json.dumps(raw))

    assert scenario.editors[0].history[0].before == ("Синий", "Зеленый")
    assert scenario.editors[0].history[0].after == "Зеленый"
    assert scenario.editors[0].history[1].before == "Зеленый"
    assert scenario.editors[0].history[1].after == ("Синий", "Зеленый")
    assert scenario.editors[1].history[0] == ValueChange("ванильное", "шоколадное")


@pytest.mark.parametrize("missing", ["value", "editor"])
def test_v5_click_choice_requires_value_and_editor(missing: str) -> None:
    step = _typed_step_raw("click", value="шоколадное", editor="editor-choice")
    step.pop(missing)
    raw = _raw([step], schema_version=5)
    raw["editors"] = {
        "editor-choice": {"targets": step["targets"], "values": ["ванильное", "шоколадное"]}
    }

    with pytest.raises(ScenarioValidationError, match="задаются вместе"):
        parse_scenario(json.dumps(raw))


def test_v4_rejects_click_editor_and_value() -> None:
    step = _typed_step_raw("click", value="шоколадное", editor="editor-choice")
    raw = _raw([step], schema_version=4)
    raw["editors"] = {
        "editor-choice": {"targets": step["targets"], "values": ["ванильное", "шоколадное"]}
    }

    with pytest.raises(ScenarioValidationError, match="schema_version=5"):
        parse_scenario(json.dumps(raw))


def test_v3_rejects_editor_reference() -> None:
    step = _typed_step_raw("type", value="6", editor="editor-1")
    with pytest.raises(ScenarioValidationError, match="schema_version=4"):
        parse_scenario(json.dumps(_raw([step], schema_version=3)))


def test_v4_rejects_unknown_editor_reference() -> None:
    step = _typed_step_raw("type", value="6", editor="editor-1")
    with pytest.raises(ScenarioValidationError, match="неизвестный editor"):
        parse_scenario(json.dumps(_raw([step], schema_version=4)))


def test_v3_rejects_editors_root() -> None:
    raw = _raw([_typed_step_raw("type", value="6")], schema_version=3)
    raw["editors"] = {}
    with pytest.raises(ScenarioValidationError, match="editors требует schema_version=4"):
        parse_scenario(json.dumps(raw))


def test_v8_saves_and_saved_marks_roundtrip() -> None:
    """Слой сохранений v8: события сохранения корнем и метка ``saved`` в
    истории редактора переживают сериализацию без потерь."""

    raw = _raw(
        [
            _typed_step_raw(
                "type",
                targets=[{"kind": "css", "value": "textarea.age"}],
                value="8",
                before_value="30",
                editor="editor-age",
            )
        ],
        schema_version=8,
    )
    raw["editors"] = {
        "editor-age": {
            "targets": [{"kind": "css", "value": "textarea.age"}],
            "history": [{"before": "30", "after": "8", "saved": 0}],
        },
    }
    raw["saves"] = [
        {
            "step": 0,
            "targets": [{"kind": "label", "value": "Сохранить"}],
            "timestamp": 1234.5,
            "outcome": "success",
        },
    ]

    parsed = parse_scenario(json.dumps(raw))

    assert parsed.saves == (
        SaveEvent(
            step=0,
            targets=(Target(TargetKind.LABEL, "Сохранить"),),
            timestamp=1234.5,
            outcome="success",
        ),
    )
    assert parsed.editors[0].history[0].saved == 0
    serialized = serialize_scenario(parsed)
    assert json.loads(serialized)["saves"][0]["outcome"] == "success"
    assert parse_scenario(serialized) == parsed


def test_v8_rejects_unknown_save_outcome() -> None:
    raw = _raw(
        [_typed_step_raw("type", targets=[{"kind": "css", "value": "#a"}], value="8")],
        schema_version=8,
    )
    raw["saves"] = [
        {
            "step": 0,
            "targets": [{"kind": "label", "value": "Сохранить"}],
            "timestamp": 1.0,
            "outcome": "ok",
        },
    ]

    with pytest.raises(ScenarioValidationError, match="outcome"):
        parse_scenario(json.dumps(raw))


def test_v7_rejects_saves_root() -> None:
    raw = _raw(
        [_typed_step_raw("type", targets=[{"kind": "css", "value": "#a"}], value="8")],
        schema_version=7,
    )
    raw["saves"] = [
        {
            "step": 0,
            "targets": [{"kind": "label", "value": "Сохранить"}],
            "timestamp": 1.0,
            "outcome": "success",
        },
    ]

    with pytest.raises(ScenarioValidationError, match="schema_version=8"):
        parse_scenario(json.dumps(raw))


def test_v7_rejects_saved_mark_in_history() -> None:
    raw = _raw(
        [
            _typed_step_raw(
                "type",
                targets=[{"kind": "css", "value": "#a"}],
                value="8",
                before_value="30",
                editor="editor-age",
            )
        ],
        schema_version=7,
    )
    raw["editors"] = {
        "editor-age": {
            "targets": [{"kind": "css", "value": "#a"}],
            "history": [{"before": "30", "after": "8", "saved": 0}],
        },
    }

    with pytest.raises(ScenarioValidationError, match="допускает поля"):
        parse_scenario(json.dumps(raw))


@pytest.mark.parametrize("schema_version", [6, 8])
@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"before": "30"},
        {"after": "8"},
    ],
)
def test_parse_value_change_rejects_missing_before_or_after(
    schema_version: int, entry: dict[str, object]
) -> None:
    """Отсутствие обязательного before или after даёт ScenarioValidationError,
    а не сырой KeyError."""

    raw = _raw(
        [
            _typed_step_raw(
                "type",
                targets=[{"kind": "css", "value": "#a"}],
                value="8",
                before_value="30",
                editor="editor-age",
            )
        ],
        schema_version=schema_version,
    )
    raw["editors"] = {
        "editor-age": {
            "targets": [{"kind": "css", "value": "#a"}],
            "history": [entry],
        },
    }

    with pytest.raises(ScenarioValidationError, match="обязательные поля"):
        parse_scenario(json.dumps(raw))


def test_serialize_scenario_rejects_out_of_range_save_step() -> None:
    """Сериализация отказывается писать сценарий с saves[].step за границами
    steps, который не сможет прочитать parse_scenario."""

    scenario = Scenario(
        start_path="/index.html",
        viewport=Viewport(width=1280, height=800),
        steps=(Step(id=str(uuid.uuid4()), type=StepType.CLICK, targets=(Target(TargetKind.CSS, "#ok"),)),),
        schema_version=8,
        saves=(
            SaveEvent(
                step=1,
                targets=(Target(TargetKind.LABEL, "Сохранить"),),
                timestamp=100.0,
                outcome="success",
            ),
        ),
    )

    with pytest.raises(ValueError, match="вне диапазона шагов"):
        serialize_scenario(scenario)
