"""Реплей непереходных шагов: юнит на FakeGateway и интеграция с системным Chrome.

Юнит-часть проверяет диспетчер типов, порядок исполнения, перебор targets[]
(порядок массива = приоритет), исчерпание целей (RunAborted, AD-8) и дословный
ввод MASKED_VALUE (NFR-6). Интеграционная часть исполняет сценарий всех 8 типов
против локальной HTML-фикстуры в headless системном Chrome (запрет headless
ограничивает прогон инструмента FR-14, не тесты); вход подтверждается
программно — гейт обходит input().
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Final

import pytest
import pytest_asyncio

from fbg import diaglog
from fbg.core.benchmark.anatomy import StepTiming
from fbg.core.benchmark.errors import RunAborted
from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.replayer.replayer import (
    DEFAULT_MATERIALIZE_PROBE_MAX_MS,
    DEFAULT_STEP_TIMEOUT_MS,
    Replayer,
    _boolean_cell_control_editor,
    _boolean_editor_ids,
    _chip_editor_ids,
    _choice_popup_editor_ids,
    _editors_for_replay,
    _popup_gesture_editor,
)
from fbg.models.report import EnvProfile, Outcome
from fbg.models.scenario import (
    MASKED_VALUE,
    Scenario,
    Target,
    TargetKind,
    ValueChange,
    Viewport,
    WheelEvent,
    parse_scenario,
)
from fbg.platform.session import (
    ActionFailed,
    BrowserSession,
    SessionError,
    StrictAmbiguity,
    _scroll_if_covered,
)

from .conftest import FakeGateway

# Все тесты модуля исполняются на одном module-лупе событий: браузерная
# фикстура chrome_site — module-scoped (loop_scope="module").
pytestmark = pytest.mark.asyncio(loop_scope="module")

#: Механическая подмена профиля окружения: раннер обязан его получить (AD-9).
_ENV_PROFILE = EnvProfile(
    portal_profile="unspecified",
    portal_url="https://portal.example",
    browser_version="unknown",
    mode="headed",
    machine="test-machine",
    python_version="3.11.0",
)


def _step(step_type: str, **fields: object) -> dict[str, object]:
    step: dict[str, object] = {"id": str(uuid.uuid4()), "type": step_type}
    step.update(fields)
    return step


def _raw(steps: list[dict[str, object]], schema_version: int = 1) -> str:
    return json.dumps(
        {
            "schema_version": schema_version,
            "start_path": "/index.html",
            "viewport": {"width": 1280, "height": 800},
            "steps": steps,
        }
    )


def _replayer(gateway: FakeGateway, root: Path) -> Replayer:
    return Replayer(gateway, f"file://{root}", step_delay_ms=0)


class _SwitcherGateway(FakeGateway):
    async def click(
        self,
        target: Target,
        timeout_ms: int,
        *,
        hint: str | None = None,
        choice: bool = False,
        expect_texts: Sequence[str] = (),
        popup_scope: str | None = None,
    ) -> None:
        await super().click(
            target,
            timeout_ms,
            hint=hint,
            choice=choice,
            expect_texts=expect_texts,
            popup_scope=popup_scope,
        )
        if target == Target(TargetKind.CSS, "button.arch-switcher__trigger"):
            self.missing_targets = frozenset()


# ---------------------------------------------------------------- юнит на фейках


async def test_all_eight_types_execute_in_order(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    (tmp_path / "a.html").write_text("<html><body>a</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого"})
    raw = _raw(
        [
            _step("navigate", value="/a.html"),
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
            ),
            _step("type", targets=[{"kind": "label", "value": "Логин"}], value=MASKED_VALUE),
            _step("keypress", key="Enter"),
            _step(
                "select_option",
                targets=[{"kind": "test-id", "value": "sel"}],
                value="opt2",
            ),
            _step("hover", targets=[{"kind": "placeholder", "value": "искать"}]),
            _step("scroll", coords={"x": 0, "y": 600}),
            _step(
                "drag_and_drop",
                coords={"from_x": 10, "from_y": 20, "to_x": 30, "to_y": 40},
            ),
        ]
    )
    scenario = parse_scenario(raw)

    await _replayer(gateway, tmp_path).run_iteration(scenario)

    assert [url for url, _ in gateway.visited] == [
        f"file://{tmp_path}/index.html",
        f"file://{tmp_path}/a.html",
    ]
    assert gateway.actions == [
        ("click", "css:#btn", "", DEFAULT_STEP_TIMEOUT_MS),
        ("type", "label:Логин", MASKED_VALUE, DEFAULT_STEP_TIMEOUT_MS),
        ("select_option", "test-id:sel", "opt2", DEFAULT_STEP_TIMEOUT_MS),
        ("hover", "placeholder:искать", "", DEFAULT_STEP_TIMEOUT_MS),
    ]
    assert gateway.keys_pressed == ["Enter"]
    assert gateway.scrolls == [(0, 600)]
    assert gateway.drags == [(10, 20, 30, 40)]


async def test_double_click_dispatches_once_with_target_fallback(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:missing"})
    scenario = parse_scenario(
        _raw(
            [
                _step(
                    "double_click",
                    targets=[
                        {"kind": "text", "value": "missing"},
                        {"kind": "css", "value": "#cell"},
                    ],
                )
            ],
            schema_version=2,
        )
    )

    await _replayer(gateway, tmp_path).run_iteration(scenario)

    assert gateway.actions == [
        ("double_click", "css:#cell", "", DEFAULT_STEP_TIMEOUT_MS)
    ]


async def test_before_after_values_alternate_and_alias_text_targets_across_iterations(
    tmp_path: Path,
) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:4"})
    scenario = parse_scenario(
        _raw(
            [
                _step(
                    "double_click",
                    targets=[
                        {"kind": "text", "value": "4"},
                        {"kind": "css", "value": "#cell"},
                    ],
                ),
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "#editor"}],
                    value="6",
                    before_value="4",
                ),
            ],
            schema_version=3,
        )
    )
    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=2, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)

    assert report.outcome is Outcome.COMPLETED
    assert gateway.actions == [
        ("double_click", "text:6", "", DEFAULT_STEP_TIMEOUT_MS),
        ("type", "css:#editor", "6", DEFAULT_STEP_TIMEOUT_MS),
        ("double_click", "text:6", "", DEFAULT_STEP_TIMEOUT_MS),
        ("type", "css:#editor", "4", DEFAULT_STEP_TIMEOUT_MS),
    ]


async def test_legacy_editor_history_replays_backward_without_consuming_pairs(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.field_values["css:#editor"] = "9"
    raw = json.loads(
        _raw(
            [
                _step(
                    "double_click",
                    targets=[
                        {"kind": "text", "value": "4"},
                        {"kind": "css", "value": "#cell"},
                    ],
                ),
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "#editor"}],
                    value="6",
                    before_value="4",
                    editor="editor-1",
                ),
            ],
            schema_version=4,
        )
    )
    raw["editors"] = {
        "editor-1": {
            "targets": [{"kind": "css", "value": "#editor"}],
            "values": ["4", "6", "9"],
        }
    }

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=3, warmup=0, env_profile=_ENV_PROFILE
    ).run(parse_scenario(json.dumps(raw)))

    assert report.outcome is Outcome.COMPLETED
    # Направление цепочки type — по чётности итерации (правка 2.26): чётная
    # откатывает (9→6), нечётная идёт вперёд (6→9), чётная снова откатывает.
    assert [
        action[2] for action in gateway.actions if action[0] == "type"
    ] == ["6", "9", "6"]


async def test_v6_checkbox_and_native_select_reverse_and_repeat(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#color"] = "true"
    gateway.choice_values["test-id:city"] = "msk"
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#color"}],
                    value="true",
                    before_value="false",
                    editor="editor-color",
                ),
                _step(
                    "select_option",
                    targets=[{"kind": "test-id", "value": "city"}],
                    value="msk",
                    before_value="",
                    editor="editor-city",
                ),
            ],
            schema_version=6,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "false", "after": "true"}],
        },
        "editor-city": {
            "targets": [{"kind": "test-id", "value": "city"}],
            "history": [{"before": "", "after": "msk"}],
        },
    }

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=2, warmup=0, env_profile=_ENV_PROFILE
    ).run(parse_scenario(json.dumps(raw)))

    assert report.outcome is Outcome.COMPLETED
    assert gateway.actions == [
        ("click", "css:#color", "", DEFAULT_STEP_TIMEOUT_MS),
        ("select_option", "test-id:city", "", DEFAULT_STEP_TIMEOUT_MS),
        ("click", "css:#color", "", DEFAULT_STEP_TIMEOUT_MS),
        ("select_option", "test-id:city", "msk", DEFAULT_STEP_TIMEOUT_MS),
    ]
    assert gateway.choice_values["css:#color"] == "true"
    assert gateway.choice_values["test-id:city"] == "msk"


async def test_v5_choice_cycles_by_current_value_and_prioritizes_selected_text(
    tmp_path: Path,
) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#flavor"] = "ванильное"
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "шоколадное"},
                        {"kind": "css", "value": "body > div > label:nth-child(2) > span"},
                    ],
                    value="шоколадное",
                    editor="editor-choice",
                )
            ],
            schema_version=5,
        )
    )
    raw["editors"] = {
        "editor-choice": {
            "targets": [{"kind": "css", "value": "#flavor"}],
            "values": ["шоколадное", "ванильное"],
        }
    }
    scenario = parse_scenario(json.dumps(raw))

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario)
    gateway.choice_values["css:#flavor"] = "шоколадное"
    await replayer.run_iteration(scenario, reuse_current_start=True)

    # Обратная итерация открывает список ячейки перед кликом опции (правка
    # прогона #8): в действиях и журнале hint-проброса двойной клик идёт
    # перед кликом опции.
    assert [action[1] for action in gateway.actions] == [
        "css:#flavor",
        "text:шоколадное",
        "css:#flavor",
        "text:ванильное",
    ]
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("шоколадное", "ванильное")]
    assert gateway.read_calls == [
        ("css:#flavor", 250),
        ("css:#flavor", 250),
    ]
    assert gateway.hint_calls == [
        ("css:#flavor", None),
        ("text:шоколадное", "body > div > label:nth-child(2) > span"),
        ("css:#flavor", None),
        ("text:ванильное", "body > div > label:nth-child(2) > span"),
    ]


async def test_v6_editor_chain_direction_follows_iteration_parity(
    tmp_path: Path,
) -> None:
    """2.26/AC4: направление обхода цепочки задаёт чётность итерации, а не только
    состояние страницы. История — именованные значения той формы, которую даёт
    запись контрола-чекбокса после 2.26/AC1; состояние ячейки между итерациями
    намеренно не меняется, поэтому расхождение исходов — исключительно вклад
    номера итерации."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#color"] = "Зеленый"
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "label.options-item"}],
                    value="Зеленый",
                    before_value="Красный",
                    editor="editor-color",
                )
            ],
            schema_version=6,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "Красный", "after": "Зеленый"},
                {"before": "Зеленый", "after": "Белый"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario, iteration=0)
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)

    # Обе итерации открывают список ячейки перед кликом опции: чтение
    # состояния закрывает открытый список (правка прогона #9), поэтому
    # открытие нужно и прямой итерации.
    assert [action[1] for action in gateway.actions] == [
        "css:#color",
        "text:Красный",
        "css:#color",
        "text:Белый",
    ]


async def test_v6_empty_chain_value_is_executed_as_clearing(
    tmp_path: Path,
) -> None:
    """2.26/AC5 + прогон 10: пустое состояние — член цепочки (в записи оно
    приходит как «до» пустой ячейки), но исполнять его выбором нельзя: опция
    в открытом списке переключает чип произвольно, а крестик чипа под
    открытым списком скрыт. Пустота достижима только снятием чипа — точечным,
    JS-кандидатом первым, без перебора записанных целей шага."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Зеленый"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "label.options-item"}],
                    value="Зеленый",
                    before_value="Зеленый",
                    editor="editor-color",
                )
            ],
            schema_version=6,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Зеленый", "after": ""}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    assert gateway.actions == []
    assert gateway.chip_cross_calls == [("css:#color", "Зеленый")]


async def test_v6_recorded_clear_step_keeps_its_own_crosses(tmp_path: Path) -> None:
    """2.26/AC5: шаг, записанный стиранием, уже несёт крестики, которые нажал
    пользователь, — синтезированный путь из css-пути ячейки их не заменяет. У
    мульти-ячейки (значение «Синий Белый») под ячейкой несколько крестиков, и
    descendant-селектор ``<ячейка> i.mdi-close-circle` сматчил бы их все:
    строгая неоднозначность перебирается дальше по списку кандидатов, а
    синтезированный путь здесь единственный — шаг бы исчерпал цели."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#color"] = "Синий Белый"
    gateway.missing_targets = frozenset({"css:#color > div:nth-child(1) > button > i"})
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "#color > div:nth-child(1) > button > i"},
                        {"kind": "css", "value": "#color > div > button > i"},
                    ],
                    value="",
                    before_value="Синий Белый",
                    editor="editor-color",
                )
            ],
            schema_version=6,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Синий Белый", "after": ""}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    assert [action[1] for action in gateway.actions] == ["css:#color > div > button > i"]
    assert [marker for marker, _ in gateway.hint_calls] == [
        "css:#color > div:nth-child(1) > button > i",
        "css:#color > div > button > i",
    ]


async def test_v6_ambiguous_synthesized_clear_removes_chips_pointwise(
    tmp_path: Path,
) -> None:
    """2.26/AC5 + прогон 10: у мульти-ячейки под ячейкой несколько крестиков и
    descendant-путь стирания неоднозначен, а стирание набора в один клик не
    выражается. Стирание исполняется точечно — снятием чипов (JS-кандидат
    первым); записанные цели шага в переборе не участвуют: опция в открытом
    списке переключает чип произвольно."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Синий Белый"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "label.options-item"},
                        {"kind": "text", "value": "Синий"},
                    ],
                    value="Синий",
                    before_value="",
                    editor="editor-color",
                )
            ],
            schema_version=6,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Синий Белый", "after": ""}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    assert gateway.actions == []
    assert gateway.chip_cross_calls == [("css:#color", "Синий Белый")]


async def test_v7_chip_editor_single_target_moves_pointwise(tmp_path: Path) -> None:
    """2.26 v7.1 (живой прогон): цепочка просит у мульти-ячейки одиночное
    значение или пустоту — откат изменения набора чипов. Клик по записанной
    опции такое состояние не задаёт (опция лишь добавляет чип), ячейка
    рассинхронизировалась: обратная итерация уходила не в то состояние.
    Любое состояние цепочки для чип-редактора исполняется точечно: лишние
    чипы снимаются своими крестиками (точный путь), недостающие добавляются
    опциями."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Зеленый", "Красный"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "#color i.mdi-close-circle"},
                        {"kind": "css", "value": "#color"},
                    ],
                    value="",
                    before_value="Синий",
                    editor="editor-color",
                ),
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Зеленый"},
                        {"kind": "css", "value": "#color"},
                    ],
                    value="Зеленый",
                    before_value="",
                    editor="editor-color",
                ),
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "Синий", "after": ""},
                {"before": "", "after": ["Зеленый", "Красный"]},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    # Снятие чипов — JS-кандидат (правка 2.26): клик по css-крестику в
    # действиях не остаётся, клик по ячейке в снятии не участвует вовсе;
    # добавление чипа открывает список кликом по иконке-стрелке ячейки.
    assert [(action[0], action[1]) for action in gateway.actions] == [
        ("click", "css:#color i.mdi-chevron-down"),
        ("click", "text:Синий"),
    ]
    assert gateway.chip_cross_calls == [
        ("css:#color", "Зеленый"),
        ("css:#color", "Красный"),
    ]
    assert gateway.chip_cells["css:#color"] == ["Синий"]


async def test_v7_chip_editor_two_iterations_restore_recorded_states(
    tmp_path: Path,
) -> None:
    """2.26/AC4+AC7 офлайн: пара итераций воспроизводит записанный цикл на
    мульти-ячейке — чётная откатывает набор к записанному «до», нечётная
    возвращает в «после» (набор чипов, включая финальный срез после мутации)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Зеленый", "Красный"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "#color i.mdi-close-circle"},
                        {"kind": "css", "value": "#color"},
                    ],
                    value="",
                    before_value="Синий",
                    editor="editor-color",
                ),
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Зеленый"},
                        {"kind": "css", "value": "#color"},
                    ],
                    value="Зеленый",
                    before_value="",
                    editor="editor-color",
                ),
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "Синий", "after": ""},
                {"before": "", "after": ["Зеленый", "Красный"]},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario, iteration=0)
    assert gateway.chip_cells["css:#color"] == ["Синий"]
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert gateway.chip_cells["css:#color"] == ["Зеленый", "Красный"]


async def test_v7_editor_cursor_reset_at_iteration_start(tmp_path: Path) -> None:
    """Курсор цепочки — состояние одной итерации: на старте следующей он
    сброшен, иначе откат читает курсор предыдущей итерации и просит другую
    запись истории."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Z"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "#color i.mdi-close-circle"},
                        {"kind": "css", "value": "#color"},
                    ],
                    value="",
                    before_value="Z",
                    editor="editor-color",
                )
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "A", "after": ["B1", "B2"]},
                {"before": "C", "after": "D"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    replayer = _replayer(gateway, tmp_path)
    # Курсор предыдущей итерации: без сброса на старте откат взял бы запись 0.
    replayer._editor_cursors["editor-color"] = 0
    await replayer.run_iteration(scenario, iteration=0)

    assert [action[1] for action in gateway.actions] == [
        "css:#color i.mdi-chevron-down",
        "text:C",
    ]
    assert gateway.chip_cross_calls == [("css:#color", "Z")]
    assert gateway.chip_cells["css:#color"] == ["C"]


async def test_v7_type_step_walks_chain_in_iteration_direction(
    tmp_path: Path,
) -> None:
    """2.26 правка (прогон 3, колонка возраста): шаг type вводит значение
    цепочки, а не записанное step.value; направление задаёт чётность итерации —
    чётная откатывает (85→8→30), нечётная идёт вперёд (30→8→85). Без
    направления цепочка type сидела на откате и ставила одно и то же
    состояние в обеих итерациях."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = json.loads(
        _raw(
            [
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "textarea.age"}],
                    value="70",
                    before_value="30",
                    editor="editor-age",
                ),
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "textarea.age"}],
                    value="85",
                    before_value="8",
                    editor="editor-age",
                ),
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-age": {
            "targets": [{"kind": "css", "value": "textarea.age"}],
            "history": [
                {"before": "30", "after": "8"},
                {"before": "8", "after": "85"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    gateway.field_values["css:textarea.age"] = "85"
    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)
    assert [action[2] for action in gateway.actions if action[0] == "type"] == [
        "8",
        "30",
    ]

    gateway.field_values["css:textarea.age"] = "30"
    gateway.actions.clear()
    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=1)
    assert [action[2] for action in gateway.actions if action[0] == "type"] == [
        "8",
        "85",
    ]


class _ReopeningFieldGateway(FakeGateway):
    """Гейт с переоткрытием текст-ячейки: двойной клик между вводами
    отбрасывает незакоммиченный ввод, поле показывает закоммиченное значение
    (дефект колонки «Имя», прогон 2026-12-30). enter_text запоминает, была ли
    передана история редактора (False — живое чтение, True — ввод по модели)."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.reopen_value = "AB CD"
        self.history_flags: list[bool] = []

    async def double_click(
        self, target: Target, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        for key in list(self.field_values):
            if key.startswith("css:textarea."):
                self.field_values[key] = self.reopen_value
                break
        await super().double_click(target, timeout_ms, hint=hint)

    async def enter_text(
        self,
        target: Target,
        value: str,
        timeout_ms: int,
        *,
        before_value: str | None = None,
        editor_history: Sequence[ValueChange] | None = None,
        editor_cursor: int | None = None,
        forward: bool = False,
        hint: str | None = None,
    ) -> int | None:
        self.history_flags.append(editor_history is None)
        return await super().enter_text(
            target,
            value,
            timeout_ms,
            before_value=before_value,
            editor_history=editor_history,
            editor_cursor=editor_cursor,
            forward=forward,
            hint=hint,
        )


async def test_stale_field_between_types_walks_chain_positionally(
    tmp_path: Path,
) -> None:
    """Колонка «Имя» (прогон 2026-12-30): записанный жест между вводами —
    двойной клик по телу ячейки — переоткрывает редактор с закоммиченным
    значением и отбрасывает незакоммиченный ввод. Чтение поля перед вторым
    вводом врут, цепочка применяла одну пару дважды и теряла последнюю
    («e» вместо «EF GH»). Первый ввод идёт через живое чтение гейта, следующие
    вводы того же редактора шагают по цепочке позиционно от курсора — без
    чтения поля; отставшее значение на выбор пары не влияет."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = _ReopeningFieldGateway(tmp_path)
    raw = json.loads(
        _raw(
            [
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "textarea.name"}],
                    value="",
                    before_value="AB CD",
                    editor="editor-name",
                ),
                _step(
                    "double_click",
                    targets=[{"kind": "css", "value": "div.cell-body"}],
                ),
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "textarea.name"}],
                    value="e",
                    before_value="",
                    editor="editor-name",
                ),
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "textarea.name"}],
                    value="EF GH",
                    before_value="e",
                    editor="editor-name",
                ),
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-name": {
            "targets": [{"kind": "css", "value": "textarea.name"}],
            "history": [
                {"before": "AB CD", "after": ""},
                {"before": "", "after": "e"},
                {"before": "e", "after": "EF GH"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    gateway.field_values["css:textarea.name"] = "AB CD"
    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=1)

    assert [action[2] for action in gateway.actions if action[0] == "type"] == [
        "",
        "e",
        "EF GH",
    ]
    assert gateway.field_values["css:textarea.name"] == "EF GH"
    # Первый ввод доверяет живому чтению (история передана), последующие
    # исполняются по модели реплеера — без истории редактора.
    assert gateway.history_flags == [False, True, True]


async def test_text_chain_model_resets_between_iterations(tmp_path: Path) -> None:
    """Модель цепочки текст-поля — состояние одной итерации: первый ввод
    следующей итерации снова читает поле через гейт (история редактора
    передана), иначе накопленная позиция уводила бы цепочку от живого
    документа после возврата на start_path."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = _ReopeningFieldGateway(tmp_path)
    raw = json.loads(
        _raw(
            [
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "textarea.name"}],
                    value="",
                    before_value="AB CD",
                    editor="editor-name",
                ),
                _step(
                    "type",
                    targets=[{"kind": "css", "value": "textarea.name"}],
                    value="e",
                    before_value="",
                    editor="editor-name",
                ),
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-name": {
            "targets": [{"kind": "css", "value": "textarea.name"}],
            "history": [
                {"before": "AB CD", "after": ""},
                {"before": "", "after": "e"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    replayer = _replayer(gateway, tmp_path)
    gateway.field_values["css:textarea.name"] = "AB CD"
    await replayer.run_iteration(scenario, iteration=1)
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)

    assert gateway.history_flags == [False, True, False, True]


async def test_v8_type_steps_replay_recorded_ticks_in_both_directions(
    tmp_path: Path,
) -> None:
    """Schema v8: история TYPE-редактора восстанавливается по записанным
    step.value — опережение по before следующего фокуса теряло такты очистки
    и набранного «FE». Обратная итерация идёт к исходному тексту, прямая —
    к конечному, с промежуточными состояниями."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    steps = [
        _step(
            "type",
            targets=[{"kind": "css", "value": "textarea.name"}],
            value=value,
            before_value=before,
            editor="editor-name",
        )
        for before, value in (
            ("AB CD EF", ""),
            ("F", "FE"),
            (" ", " FE DC"),
            (" FE DC", " FE DC BA"),
        )
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-name": {
            "targets": [{"kind": "css", "value": "textarea.name"}],
            "history": [
                {"before": "AB CD EF", "after": "F"},
                {"before": "F", "after": " "},
                {"before": " ", "after": " FE DC"},
                {"before": " FE DC", "after": " FE DC BA"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    gateway.field_values["css:textarea.name"] = " FE DC BA"
    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario, iteration=0)
    assert [action[2] for action in gateway.actions if action[0] == "type"] == [
        " FE DC",
        "FE",
        "",
        "AB CD EF",
    ]

    gateway.actions.clear()
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert [action[2] for action in gateway.actions if action[0] == "type"] == [
        "",
        "FE",
        " FE DC",
        " FE DC BA",
    ]


async def test_v7_repeated_states_replay_exact_reverse_then_forward_order(
    tmp_path: Path,
) -> None:
    """2.26/AC4 (регрессия B2): при повторяющихся состояниях в цепочке
    редактора ("" → Красный → Зеленый → "" → [Красный, Зеленый] → "")
    чётная итерация проходит ровно обратный порядок, а нечётная — ровно прямой
    порядок записи, не перепрыгивая сразу в поздний переход из того же состояния."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = []
    steps = [
        _step(
            "click",
            targets=[{"kind": "text", "value": "Красный"}, {"kind": "css", "value": "#color"}],
            value="Красный",
            before_value="",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[{"kind": "text", "value": "Зеленый"}, {"kind": "css", "value": "#color"}],
            value="Зеленый",
            before_value="Красный",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "#color i.mdi-close-circle"},
                {"kind": "css", "value": "#color"},
            ],
            value="",
            before_value="Зеленый",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[{"kind": "text", "value": "Зеленый"}, {"kind": "css", "value": "#color"}],
            value="Зеленый",
            before_value="",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "#color i.mdi-close-circle"},
                {"kind": "css", "value": "#color"},
            ],
            value="",
            before_value=["Красный", "Зеленый"],
            editor="editor-color",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=7))
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "", "after": "Красный"},
                {"before": "Красный", "after": "Зеленый"},
                {"before": "Зеленый", "after": ""},
                {"before": "", "after": ["Красный", "Зеленый"]},
                {"before": ["Красный", "Зеленый"], "after": ""},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))
    observed: list[list[str]] = []

    class _Recorder:
        def on_iteration_start(self, index: int, warmup: bool) -> None:
            pass

        def on_step(self, timing: StepTiming) -> None:
            observed.append(sorted(gateway.chip_cells["css:#color"]))

        def on_iteration_end(self, index: int, wall_ms: float, warmup: bool) -> None:
            pass

        def on_abort(self, reason: str) -> None:
            pass

    replayer = Replayer(
        gateway,
        origin=f"file://{tmp_path}",
        step_delay_ms=0,
        step_timeout_ms=DEFAULT_STEP_TIMEOUT_MS,
        observer=_Recorder(),
    )
    await replayer.run_iteration(scenario, iteration=0)
    assert observed == [
        ["Зеленый", "Красный"],
        [],
        ["Зеленый"],
        ["Красный"],
        [],
    ]

    observed.clear()
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert observed == [
        ["Красный"],
        ["Зеленый"],
        [],
        ["Зеленый", "Красный"],
        [],
    ]


async def test_v8_click_history_normalization_repairs_stale_final_multi_set(
    tmp_path: Path,
) -> None:
    """Schema v8: история CLICK-редактора нормализуется по шагам и не держит
    устаревший конечный мульти-набор. Обратная итерация возвращает A
    (Белый+Синий), прямая приходит к записанному одиночному «Красный»."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    steps = [
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "#color i.mdi-close-circle"},
                {"kind": "css", "value": "#color"},
            ],
            value="",
            before_value=["Белый", "Синий"],
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "#color i.mdi-close-circle"},
                {"kind": "css", "value": "#color"},
            ],
            value="",
            before_value="Синий",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[
                {"kind": "text", "value": "Красный"},
                {"kind": "css", "value": "#color"},
            ],
            value="Красный",
            before_value="",
            editor="editor-color",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": ["Белый", "Синий"], "after": "Синий"},
                {"before": "Синий", "after": ""},
                {"before": "", "after": ["Белый", "Синий"]},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    normalized = _editors_for_replay(scenario)["editor-color"]
    assert [
        (change.before, change.after) for change in normalized.history
    ] == [
        (("Белый", "Синий"), "Синий"),
        ("Синий", ""),
        ("", "Красный"),
    ]

    reverse = FakeGateway(tmp_path)
    reverse.chip_cells["css:#color"] = ["Красный"]
    await _replayer(reverse, tmp_path).run_iteration(scenario, iteration=0)
    assert sorted(reverse.chip_cells["css:#color"]) == ["Белый", "Синий"]

    forward = FakeGateway(tmp_path)
    forward.chip_cells["css:#color"] = ["Белый", "Синий"]
    await _replayer(forward, tmp_path).run_iteration(scenario, iteration=1)
    assert forward.chip_cells["css:#color"] == ["Красный"]


async def test_v8_click_final_after_preserves_four_chip_superset_across_iterations(
    tmp_path: Path,
) -> None:
    """Пункт 1: для уже записанного v8-сценария, где промежуточный шаг нёс
    одиночное before="Синий" и value="Белый", а финальный срез хранит все 4
    чипа, _editors_for_replay сохраняет 4-чиповый набор (а не сбрасывает его
    до 2 чипов), и все 3 итерации симметрично проходят цикл 4→0→4→0."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    four = ["Красный", "Зеленый", "Синий", "Белый"]
    steps = [
        _step(
            "click",
            targets=[{"kind": "text", "value": value}, {"kind": "css", "value": "span.option-text"}],
            value=value,
            before_value=before,
            editor="editor-color",
        )
        for before, value in (
            ("", "Красный"),
            ("Красный", "Зеленый"),
            ("Зеленый", "Синий"),
            ("Синий", "Белый"),
        )
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "", "after": "Красный"},
                {"before": "Красный", "after": "Зеленый"},
                {"before": "Зеленый", "after": "Синий"},
                {"before": "Синий", "after": four},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    normalized = _editors_for_replay(scenario)["editor-color"]
    assert normalized.history[-1].after == tuple(four)

    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = list(four)
    replayer = _replayer(gateway, tmp_path)

    await replayer.run_iteration(scenario, iteration=0)
    assert gateway.chip_cells["css:#color"] == []

    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert sorted(gateway.chip_cells["css:#color"]) == sorted(four)

    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=2)
    assert gateway.chip_cells["css:#color"] == []


async def test_v8_boolean_checkbox_skips_click_when_already_in_target_state(
    tmp_path: Path,
) -> None:
    """Пункт 2: на уже записанном сценарии с парой false→false и false→true
    реплей не кликает по чекбоксу, если он уже в целевом состоянии, — чекбокс
    не залипает в инвертированном состоянии и не тратит лишний wait_ready."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    steps = [
        _step(
            "click",
            targets=[{"kind": "css", "value": "#flag"}],
            value="false",
            before_value="false",
            editor="editor-flag",
        ),
        _step(
            "click",
            targets=[{"kind": "css", "value": "#flag"}],
            value="true",
            before_value="false",
            editor="editor-flag",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-flag": {
            "targets": [{"kind": "css", "value": "#flag"}],
            "history": [
                {"before": "false", "after": "false"},
                {"before": "false", "after": "true"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#flag"] = "true"
    replayer = _replayer(gateway, tmp_path)

    # Итерация 0 (откат): шаг 1 ставит false (1 клик, 1 wait), шаг 2 видит
    # current=='false'==selected и пропускает клик (0 кликов, 0 wait).
    await replayer.run_iteration(scenario, iteration=0)
    assert gateway.choice_values["css:#flag"] == "false"
    assert len(gateway.actions) == 1
    assert gateway.ready_waits == 1

    # Итерация 1 (прямая): шаг 1 пропускает (уже false), шаг 2 ставит true.
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert gateway.choice_values["css:#flag"] == "true"
    assert len(gateway.actions) == 2
    assert gateway.ready_waits == 2

    # Итерация 2 (откат): снова ровно false.
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=2)
    assert gateway.choice_values["css:#flag"] == "false"
    assert len(gateway.actions) == 3
    assert gateway.ready_waits == 3


async def test_v8_boolean_checkbox_unapplied_toggle_aborts_iteration(
    tmp_path: Path,
) -> None:
    """Пункт 2: если клик по чекбоксу не изменил его состояние в DOM, реплей
    срывает итерацию RunAborted вместо тихого продолжения в неверном состоянии."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class _StuckCheckboxGateway(FakeGateway):
        async def click(
            self,
            target: Target,
            timeout_ms: int,
            *,
            hint: str | None = None,
            choice: bool = False,
            expect_texts: Sequence[str] = (),
        ) -> None:
            # Имитация клика по обёртке, который не переключил чекбокс.
            await self._target_action("click", target, "", timeout_ms, hint)

    gateway = _StuckCheckboxGateway(tmp_path)
    gateway.choice_values["css:#flag"] = "true"
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#flag"}],
                    value="true",
                    before_value="false",
                    editor="editor-flag",
                )
            ],
            schema_version=8,
        )
    )
    raw["editors"] = {
        "editor-flag": {
            "targets": [{"kind": "css", "value": "#flag"}],
            "history": [{"before": "false", "after": "true"}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    with pytest.raises(RunAborted, match="состояние чекбокса не применилось"):
        await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)


async def test_v8_boolean_checkbox_skips_unattached_label_click_and_input_dblclick(
    tmp_path: Path,
) -> None:
    """Живой прогон 2026-12-29 (шаги 75–81, editor-f5e42c): на уже записанном
    сценарии сырой click по label.wrapper внутри ячейки чекбокса переключал
    input до первого шага цепочки и ломал чередование на всех итерациях, а
    double_click по input.checkbox тратил время на двойное переключение.
    Реплей пропускает непривязанные click/double_click по label/input внутри
    ячейки булева редактора (не трогая double_click по самой ячейке div), и
    цепочка из 3 переключений симметрично чередуется true→false→true→false."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    cell = "body > div > div:nth-child(16)"
    label_path = f"{cell} > div > label"
    input_path = f"{cell} > div > label > input"
    steps = [
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "label.wrapper"},
                {"kind": "css", "value": label_path},
            ],
        ),
        _step(
            "double_click",
            targets=[
                {"kind": "css", "value": "input.checkbox.focus-element"},
                {"kind": "css", "value": input_path},
            ],
        ),
        _step(
            "click",
            targets=[{"kind": "css", "value": input_path}],
            value="true",
            before_value="false",
            editor="editor-bool",
        ),
        _step(
            "double_click",
            targets=[
                {"kind": "css", "value": "input.checkbox.focus-element"},
                {"kind": "css", "value": input_path},
            ],
        ),
        _step(
            "click",
            targets=[{"kind": "css", "value": input_path}],
            value="false",
            before_value="true",
            editor="editor-bool",
        ),
        _step(
            "double_click",
            targets=[
                {"kind": "css", "value": "input.checkbox.focus-element"},
                {"kind": "css", "value": input_path},
            ],
        ),
        _step(
            "click",
            targets=[{"kind": "css", "value": input_path}],
            value="true",
            before_value="false",
            editor="editor-bool",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-bool": {
            "targets": [{"kind": "css", "value": cell}],
            "history": [
                {"before": "false", "after": "true"},
                {"before": "true", "after": "false"},
                {"before": "false", "after": "true"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))
    editors = _editors_for_replay(scenario)
    bool_ids = _boolean_editor_ids(scenario, set())
    assert bool_ids == {"editor-bool"}
    bool_editors = {"editor-bool": editors["editor-bool"]}
    assert _boolean_cell_control_editor(scenario.steps[0], bool_editors) == "editor-bool"
    assert _boolean_cell_control_editor(scenario.steps[1], bool_editors) == "editor-bool"
    assert _boolean_cell_control_editor(scenario.steps[2], bool_editors) is None
    # double_click по самой ячейке div (а не по label/input) не пропускается.
    cell_dbl = parse_scenario(
        _raw(
            [_step("double_click", targets=[{"kind": "css", "value": cell}])],
            schema_version=8,
        )
    ).steps[0]
    assert _boolean_cell_control_editor(cell_dbl, bool_editors) is None

    gateway = FakeGateway(tmp_path)
    gateway.choice_values[f"css:{input_path}"] = "true"
    replayer = _replayer(gateway, tmp_path)

    # Итерация 0 (обратная): true → false → true → false (итог false, 3 клика).
    await replayer.run_iteration(scenario, iteration=0)
    assert gateway.choice_values[f"css:{input_path}"] == "false"
    assert len(gateway.actions) == 3

    # Итерация 1 (прямая): false → true → false → true (итог true, +3 клика).
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert gateway.choice_values[f"css:{input_path}"] == "true"
    assert len(gateway.actions) == 6

    # Итерация 2 (обратная): true → false → true → false (итог false, +3 клика).
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=2)
    assert gateway.choice_values[f"css:{input_path}"] == "false"
    assert len(gateway.actions) == 9


async def test_popup_gesture_ignores_page_ancestors_text_and_boolean_editors_and_expires_cache(
    tmp_path: Path,
) -> None:
    """Пункт 3: жест открытия списка не срабатывает на предках страницы
    (div.space), на текстовых type-ячейках и на булевых чекбоксах; кэш
    предчтения живёт ровно один шаг и сбрасывается, если не потреблён."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    text_cell = "body > div.space > div:nth-child(10)"
    bool_cell = "body > div.space > div:nth-child(16)"
    choice_cell = "body > div.space > div:nth-child(14)"
    steps = [
        # Клик по предку страницы (div.space) — НЕ жест списка!
        _step("click", targets=[{"kind": "css", "value": "body > div.space"}]),
        # Двойной клик по текстовой ячейке и ввод — НЕ жест списка!
        _step("double_click", targets=[{"kind": "css", "value": text_cell}]),
        _step(
            "type",
            targets=[{"kind": "css", "value": f"{text_cell} > textarea"}],
            value="новое",
            before_value="старое",
            editor="editor-text",
        ),
        # Двойной клик по ячейке чекбокса и булев клик — НЕ жест списка!
        _step("double_click", targets=[{"kind": "css", "value": bool_cell}]),
        _step(
            "click",
            targets=[{"kind": "css", "value": f"{bool_cell} > input"}],
            value="true",
            before_value="false",
            editor="editor-bool",
        ),
        # Открытие списка editor-ice, затем ПОСТОРОННИЙ шаг (#other), затем
        # выбор опции — кэш предчтения обязан протухнуть за один шаг.
        _step(
            "double_click",
            targets=[
                {"kind": "css", "value": "div.select-content"},
                {"kind": "css", "value": f"{choice_cell} > div"},
            ],
        ),
        _step("click", targets=[{"kind": "css", "value": "#other"}]),
        _step(
            "click",
            targets=[{"kind": "text", "value": "Шоколадное"}],
            value="Шоколадное",
            before_value="Ванильное",
            editor="editor-ice",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-text": {
            "targets": [{"kind": "css", "value": text_cell}],
            "history": [{"before": "старое", "after": "новое"}],
        },
        "editor-bool": {
            "targets": [{"kind": "css", "value": bool_cell}],
            "history": [{"before": "false", "after": "true"}],
        },
        "editor-ice": {
            "targets": [{"kind": "css", "value": choice_cell}],
            "history": [{"before": "Ванильное", "after": "Шоколадное"}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))
    editors = _editors_for_replay(scenario)

    assert _choice_popup_editor_ids(scenario, set()) == {"editor-ice"}
    assert _popup_gesture_editor(scenario.steps[0], editors) is None
    assert _popup_gesture_editor(scenario.steps[5], {"editor-ice": editors["editor-ice"]}) == "editor-ice"

    gateway = FakeGateway(tmp_path)
    gateway.field_values[f"css:{text_cell} > textarea"] = "новое"
    gateway.choice_values[f"css:{bool_cell} > input"] = "true"
    gateway.choice_values[f"css:{choice_cell}"] = "Шоколадное"

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    # Текстовая ячейка и ячейка чекбокса (родитель без > input) вообще не
    # читались как жесты открытия списка; editor-ice прочитан дважды (на жесте
    # и заново на шаге выбора, т.к. кэш истёк после постороннего шага #other).
    read_markers = [marker for marker, _ in gateway.read_calls]
    assert f"css:{text_cell}" not in read_markers
    assert f"css:{bool_cell}" not in read_markers
    assert read_markers.count(f"css:{choice_cell}") == 2


async def test_chip_set_and_skipped_steps_avoid_redundant_readiness_waits(
    tmp_path: Path,
) -> None:
    """Пункт 4: чип-шаг ждёт готовность ровно один раз (и относит время в
    ready_wait_ms, а не action_dispatch_ms); no-op чип-шаг, пропущенная
    очистка пустой ячейки и отсутствующий toast не вызывают wait_ready вовсе."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    # 1) Обычный чип-шаг с реальной мутацией: ровно 1 wait_ready в ready_wait_ms.
    gateway = FakeGateway(tmp_path)
    gateway.ready_delay_s = 0.02
    gateway.chip_cells["css:#color"] = ["Красный"]
    chip_raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Зеленый"},
                        {"kind": "css", "value": "span.option-text"},
                    ],
                    value="Зеленый",
                    before_value="Красный",
                    editor="editor-color",
                )
            ],
            schema_version=8,
        )
    )
    chip_raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Красный", "after": ["Красный", "Зеленый"]}],
        },
    }
    timing = await _replayer(gateway, tmp_path).run_iteration(
        parse_scenario(json.dumps(chip_raw)), iteration=1
    )
    assert gateway.ready_waits == 1
    assert timing.steps[0].ready_wait_ms >= 15.0
    assert timing.steps[0].action_dispatch_ms < timing.steps[0].ready_wait_ms

    # 2) No-op чип-шаг (уже в целевом наборе), пропуск очистки пустой ячейки
    # и отсутствующий ephemeral toast — суммарно 0 вызовов wait_ready.
    skip_gateway = FakeGateway(tmp_path)
    skip_gateway.chip_cells["css:#color"] = ["Красный", "Зеленый"]
    skip_gateway.choice_values["css:#empty"] = ""
    skip_gateway.missing_targets = frozenset(
        {"text:×", "css:button.Vue-Toastification__close-button"}
    )
    skip_raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Зеленый"},
                        {"kind": "css", "value": "span.option-text"},
                    ],
                    value="Зеленый",
                    before_value="Красный",
                    editor="editor-color",
                ),
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "i.mdi.mdi-close-circle"}],
                    value="",
                    before_value="Синий Белый",
                    editor="editor-empty",
                ),
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "×"},
                        {
                            "kind": "css",
                            "value": "button.Vue-Toastification__close-button",
                        },
                    ],
                ),
            ],
            schema_version=7,
        )
    )
    skip_raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {
                    "before": ["Красный", "Зеленый"],
                    "after": ["Красный", "Зеленый"],
                }
            ],
        },
        "editor-empty": {
            "targets": [{"kind": "css", "value": "#empty"}],
            "history": [{"before": "Синий Белый", "after": ""}],
        },
    }
    await _replayer(skip_gateway, tmp_path).run_iteration(
        parse_scenario(json.dumps(skip_raw)), iteration=1
    )
    assert skip_gateway.actions == []
    assert skip_gateway.chip_cross_calls == []
    assert skip_gateway.ready_waits == 0


async def test_v7_chip_set_unapplied_state_aborts_iteration(tmp_path: Path) -> None:
    """2.26 правка (прогон 3): клик, не изменивший состояние ячейки, не
    проходит как «ИСПОЛНЕН» — после точечного движения набор перечитывается,
    и расхождение с целью срывает итерацию явным срывом, а не тихим no-op."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Красный"]
    gateway.missing_targets = frozenset({"text:Белый", "label:Белый"})
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "text", "value": "Белый"}],
                    value="Белый",
                    before_value="Красный",
                    editor="editor-color",
                )
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "Красный", "after": ["Красный", "Белый"]},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    with pytest.raises(RunAborted) as excinfo:
        await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)
    assert "состояние не применилось" in str(excinfo.value)


async def test_v7_chip_add_opens_cell_list_before_option_click(
    tmp_path: Path,
) -> None:
    """2.26 правка (прогон #6 + #12): добавление чипа открывает список кликом
    по иконке-стрелке в углу ячейки (двойной клик по телу бьёт в центр ячейки
    и при чипе там попадает в крестик, снимая значение), затем клик по опции
    и закрытие меню — при закрытом списке text-кандидат попадал в чипы других
    строк, а оставшееся открытым меню перекрывало следующую ячейку."""

    (tmp_path / "index.html").write_text(
        "<html><body>start</body></html>", encoding="utf-8"
    )
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = []
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "text", "value": "Зеленый"}],
                    value="Зеленый",
                    before_value=[],
                    editor="editor-color",
                )
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": [], "after": ["Зеленый"]}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    assert [(action[0], action[1]) for action in gateway.actions] == [
        ("click", "css:#color i.mdi-chevron-down"),
        ("click", "text:Зеленый"),
    ]
    assert gateway.popup_dismiss_calls == 1
    assert gateway.chip_cells["css:#color"] == ["Зеленый"]


async def test_v8_reverse_single_value_option_opens_cell_list_first(
    tmp_path: Path,
) -> None:
    """2.26 правка (прогон #8): в обратной итерации записанный шаг «Открыть
    список» может стоять в сценарии после шага-значения своего редактора.
    Клик по опции при закрытом списке попадал в чипы других строк и тихо
    исполнялся мимо ячейки, а цепочка, прочитав прежнее состояние, уходила в
    не то состояние и заканчивалась лишним стиранием. Список открывается
    двойным кликом по телу ячейки перед кликом по опции."""

    (tmp_path / "index.html").write_text(
        "<html><body>start</body></html>", encoding="utf-8"
    )
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#ice"] = "Шоколадное"
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "text", "value": "Шоколадное"}],
                    value="Шоколадное",
                    before_value="Ванильное",
                    editor="editor-ice",
                ),
            ],
            schema_version=8,
        )
    )
    raw["editors"] = {
        "editor-ice": {
            "targets": [{"kind": "css", "value": "#ice"}],
            "history": [{"before": "Ванильное", "after": "Шоколадное"}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    assert [(action[0], action[1]) for action in gateway.actions] == [
        ("double_click", "css:#ice"),
        ("click", "text:Ванильное"),
    ]
    assert gateway.choice_values["text:Ванильное"] == "Ванильное"


async def test_v8_double_click_opens_menu_when_next_click_targets_absent(
    tmp_path: Path,
) -> None:
    """Записанный double_click по триггеру меню без редактора (следствие
    потерянного третьего клика быстрой серии) закрывает toggle-меню; если
    непозиционные цели следующего клика отсутствуют в DOM, реплей добавляет
    одиночный клик по записанной цели double_click, и выбор строки проходит."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = _SwitcherGateway(tmp_path)
    gateway.missing_targets = frozenset(
        {
            "text:Berezka",
            "text:ecogroup.berezka",
            "css:button.arch-switcher-menu__row",
        }
    )
    scenario = parse_scenario(
        _raw(
            [
                _step(
                    "double_click",
                    targets=[
                        {"kind": "css", "value": "button.arch-switcher__trigger"},
                        {"kind": "text", "value": "СПб 21"},
                    ],
                ),
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Berezka"},
                        {"kind": "text", "value": "ecogroup.berezka"},
                        {"kind": "css", "value": "button.arch-switcher-menu__row"},
                    ],
                ),
            ],
            schema_version=8,
        )
    )

    await _replayer(gateway, tmp_path).run_iteration(scenario)

    assert gateway.actions == [
        (
            "double_click",
            "css:button.arch-switcher__trigger",
            "",
            DEFAULT_STEP_TIMEOUT_MS,
        ),
        (
            "click",
            "css:button.arch-switcher__trigger",
            "",
            DEFAULT_STEP_TIMEOUT_MS,
        ),
        ("click", "text:Berezka", "", DEFAULT_STEP_TIMEOUT_MS),
    ]


async def test_v8_reverse_skips_cell_body_gesture_without_editor(
    tmp_path: Path,
) -> None:
    """2.26 правка (прогон #8): в обратной итерации записанный клик по телу
    мульти-ячейки без редактора попадал в чип и снимал его, а цепочка,
    прочитав опустевшую ячейку, возвращала чип обратно — набор расходился с
    записанным. Жест значения не несёт: в обратной итерации он пропускается,
    в прямой — исполняется как записанный."""

    (tmp_path / "index.html").write_text(
        "<html><body>start</body></html>", encoding="utf-8"
    )
    steps = [
        _step(
            "click",
            targets=[{"kind": "text", "value": "Шоколадное"}],
            value="Шоколадное",
            before_value="Ванильное",
            editor="editor-ice",
        ),
        _step("click", targets=[{"kind": "css", "value": "div.selected-list"}]),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-ice": {
            "targets": [{"kind": "css", "value": "#ice"}],
            "history": [{"before": "Ванильное", "after": "Шоколадное"}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#ice"] = "Шоколадное"
    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)
    assert [(action[0], action[1]) for action in gateway.actions] == [
        ("double_click", "css:#ice"),
        ("click", "text:Ванильное"),
    ]

    forward = FakeGateway(tmp_path)
    forward.choice_values["css:#ice"] = "Ванильное"
    await _replayer(forward, tmp_path).run_iteration(scenario, iteration=1)
    assert [(action[0], action[1]) for action in forward.actions] == [
        ("double_click", "css:#ice"),
        ("click", "text:Шоколадное"),
        ("click", "css:div.selected-list"),
    ]


async def test_v9_chain_read_uses_state_read_before_open_gesture(
    tmp_path: Path,
) -> None:
    """Прогон #9: при открытом списке дисплей ячейки скрыт и живое чтение
    отдаёт '' (портал Escape не слушает). Состояние ячейки для цепочки
    читается ДО записанного жеста открытия списка и кэшируется до клика
    опции; жест закрытия списка состояния не читает."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    steps = [
        _step(
            "double_click",
            targets=[
                {"kind": "css", "value": "div.select-content"},
                {"kind": "css", "value": "body > div > div:nth-child(32)"},
            ],
        ),
        _step(
            "click",
            targets=[{"kind": "text", "value": "Шоколадное"}],
            value="Шоколадное",
            before_value="Ванильное",
            editor="editor-ice",
        ),
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "div.select-content"},
                {"kind": "css", "value": "body > div > div:nth-child(32)"},
            ],
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-ice": {
            "targets": [{"kind": "css", "value": "body > div > div:nth-child(32)"}],
            "history": [{"before": "Ванильное", "after": "Шоколадное"}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:body > div > div:nth-child(32)"] = "Шоколадное"
    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    assert gateway.keys_pressed == []
    assert len(gateway.read_calls) == 1
    assert [action[1] for action in gateway.actions] == [
        "css:div.select-content",
        "css:body > div > div:nth-child(32)",
        "text:Ванильное",
        "css:div.select-content",
    ]


async def test_v11_open_gesture_skipped_when_chain_needs_closed_popup(
    tmp_path: Path,
) -> None:
    """Прогон 11: при открытом списке чипы ячейки исчезают из DOM, поэтому
    стирание по крестику требует закрытого списка. Решение цепочки принимается
    на предчтении (до записанного жеста открытия): когда цепочка просит
    пустое состояние, жест открытия пропускается, а стирание исполняется на
    закрытом списке."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    steps = [
        _step(
            "double_click",
            targets=[
                {"kind": "css", "value": "div.selected-list"},
                {"kind": "css", "value": "body > div > div:nth-child(32)"},
            ],
        ),
        _step(
            "click",
            targets=[{"kind": "text", "value": "Зеленый"}],
            value="Зеленый",
            before_value="Зеленый",
            editor="editor-color",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "body > div > div:nth-child(32)"}],
            "history": [{"before": "Зеленый", "after": ""}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:body > div > div:nth-child(32)"] = ["Зеленый"]
    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    assert gateway.actions == []
    assert gateway.chip_cross_calls == [
        ("css:body > div > div:nth-child(32)", "Зеленый")
    ]
    assert len(gateway.read_calls) == 2


async def test_v7_chip_removal_unreachable_aborts_iteration(tmp_path: Path) -> None:
    """2.26 правка (прогон 3): JS-кандидат чип не нашёл и css-крестики ячейки
    отсутствуют — снятие недостижимо: явный срыв шага с перечнем кандидатов,
    а не тихий пропуск (пропуск замирает цепочку)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Красный", "Белый"]
    gateway.chip_cross_missing = frozenset({"Красный"})
    gateway.missing_targets = frozenset(
        {
            'css:#color *:has(> i.mdi-close-circle):has-text("Красный") > i.mdi-close-circle',
            "css:#color i.mdi-close-circle",
        }
    )
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#color i.mdi-close-circle"}],
                    value="",
                    before_value=["Красный", "Белый"],
                    editor="editor-color",
                )
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": ["Красный", "Белый"], "after": ""},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    with pytest.raises(RunAborted) as excinfo:
        await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)
    assert "не найдена" in str(excinfo.value)


async def test_v7_chip_removal_without_css_cell_aborts_loudly(tmp_path: Path) -> None:
    """2.26 правка: ячейка не описана css-путём — JS-кандидат недоступен и
    css-целей нет: снятие чипа недостижимо, шаг срывается явным срывом вместо
    тихого возврата (прогон 3: тихий no-op замирал цепочку)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["text:#color"] = ["Красный", "Белый"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "text", "value": "#color"}],
                    value="Красный",
                    before_value=["Красный", "Белый"],
                    editor="editor-color",
                )
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "text", "value": "#color"}],
            "history": [
                {"before": ["Красный", "Белый"], "after": ["Красный"]},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    with pytest.raises(RunAborted) as excinfo:
        await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)
    assert "нечем" in str(excinfo.value)


async def test_v7_chip_detection_ignores_lone_cross_in_steps() -> None:
    """2.26 v7.1 (живой прогон, колонка мороженого): ячейка с одиночным
    значением тоже показывает крестик очистки, но набор чипов не держит —
    опция задаёт значение целиком, и записанные действия ей достаточны.
    Точечное движение для такой ячейки рисует лишние DOM-предположения:
    крестик в шагах без набора в истории мульти-ячейкой не делает. Мульти-
    ячейкой остаются история с набором чипов и истории из одних стираний
    (цепочке нечем назвать их состояние, кроме пустого)."""

    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#ice i.mdi-close-circle"}],
                    value="",
                    before_value="ванильное",
                    editor="editor-ice",
                ),
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#color i.mdi-close-circle"}],
                    value="",
                    before_value="Синий",
                    editor="editor-clear",
                ),
                _step(
                    "click",
                    targets=[{"kind": "text", "value": "Зеленый"}],
                    value="Зеленый",
                    before_value="",
                    editor="editor-color",
                ),
            ],
            schema_version=7,
        )
    )
    raw["editors"] = {
        "editor-ice": {
            "targets": [{"kind": "css", "value": "#ice"}],
            "history": [
                {"before": "ванильное", "after": ""},
                {"before": "", "after": "шоколадное"},
            ],
        },
        "editor-clear": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Синий Белый", "after": ""}],
        },
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [
                {"before": "Синий", "after": ""},
                {"before": "", "after": ["Зеленый", "Красный"]},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    assert _chip_editor_ids(scenario) == {"editor-clear", "editor-color"}


async def test_v12_option_choice_on_chip_page_marks_single_value_editor_chip() -> None:
    """2.26 (прогон #12, одиночные ячейки мороженого и цвета): именованный выбор
    опции поповера на чиповой странице делает редактор чиповым, даже если его
    история — одиночные значения. Текстовая опция без css-маркера опции и
    выбор на странице без чиповых маркеров чиповыми редакторами не становятся."""

    steps = [
        _step(
            "click",
            targets=[{"kind": "css", "value": "div.selected-list"}],
        ),
        _step(
            "click",
            targets=[
                {"kind": "text", "value": "Красный"},
                {"kind": "css", "value": "span.option-text"},
            ],
            value="Красный",
            before_value="Зеленый",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[{"kind": "text", "value": "Красный"}],
            value="Красный",
            before_value="Синий",
            editor="editor-text",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Зеленый", "after": "Красный"}],
        },
        "editor-text": {
            "targets": [{"kind": "css", "value": "#text"}],
            "history": [{"before": "Синий", "after": "Красный"}],
        },
    }

    assert _chip_editor_ids(parse_scenario(json.dumps(raw))) == {"editor-color"}

    raw["steps"] = raw["steps"][1:]
    assert _chip_editor_ids(parse_scenario(json.dumps(raw))) == set()


async def test_v12_single_value_chip_editors_move_pointwise_both_directions(
    tmp_path: Path,
) -> None:
    """2.26 (прогон #12): одиночные ячейки мороженого и цвета с историей
    «снятие выбранного → выбор нового» повторяются точечно: обратная итерация
    снимает чип JS-кандидатом и добавляет опцию из поповера (стрелка + опция +
    закрытие меню), прямая — обратно. Жесты списка чиповых ячеек пропускаются,
    иначе клик по телу снимал бы чип крестиком и уводил цепочку."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    cell_color = "body > div > div:nth-child(24)"
    cell_ice = "body > div > div:nth-child(14)"
    gateway.chip_cells[f"css:{cell_color}"] = ["Зеленый"]
    gateway.chip_cells[f"css:{cell_ice}"] = ["ванильное"]
    steps = [
        _step(
            "double_click",
            targets=[
                {"kind": "css", "value": "div.selected-list"},
                {"kind": "css", "value": f"{cell_color} > div"},
            ],
        ),
        _step(
            "click",
            targets=[
                {"kind": "text", "value": "Красный"},
                {"kind": "css", "value": "span.option-text"},
                {"kind": "css", "value": "body > div:nth-child(4) > label:nth-child(1) > span"},
            ],
            value="Красный",
            before_value="Зеленый",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[
                {"kind": "text", "value": "Зеленый"},
                {"kind": "css", "value": "span.option-text"},
                {"kind": "css", "value": "body > div:nth-child(4) > label:nth-child(2) > span"},
            ],
            value="Зеленый",
            before_value="",
            editor="editor-color",
        ),
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "div.select-content"},
                {"kind": "css", "value": f"{cell_color} > div"},
            ],
        ),
        _step(
            "click",
            targets=[
                {"kind": "css", "value": "i.mdi-close-circle"},
                {"kind": "css", "value": f"{cell_ice} > div > button > i"},
            ],
            value="",
            before_value="шоколадное",
            editor="editor-ice",
        ),
        _step(
            "click",
            targets=[
                {"kind": "text", "value": "ванильное"},
                {"kind": "css", "value": "span.option-text"},
                {"kind": "css", "value": "body > div:nth-child(4) > label:nth-child(3) > span"},
            ],
            value="ванильное",
            before_value="",
            editor="editor-ice",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": cell_color}],
            "history": [
                {"before": "Красный", "after": ""},
                {"before": "", "after": "Зеленый"},
            ],
        },
        "editor-ice": {
            "targets": [{"kind": "css", "value": cell_ice}],
            "history": [
                {"before": "шоколадное", "after": ""},
                {"before": "", "after": "ванильное"},
            ],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario, iteration=0)
    assert gateway.chip_cells[f"css:{cell_color}"] == ["Красный"]
    assert gateway.chip_cells[f"css:{cell_ice}"] == ["шоколадное"]
    assert [(action[0], action[1]) for action in gateway.actions] == [
        ("click", f"css:{cell_color} i.mdi-chevron-down"),
        ("click", "text:Красный"),
        ("click", f"css:{cell_ice} i.mdi-chevron-down"),
        ("click", "text:шоколадное"),
    ]
    assert gateway.popup_dismiss_calls == 2

    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert gateway.chip_cells[f"css:{cell_color}"] == ["Зеленый"]
    assert gateway.chip_cells[f"css:{cell_ice}"] == ["ванильное"]
    assert [(action[0], action[1]) for action in gateway.actions[4:]] == [
        ("click", f"css:{cell_color} i.mdi-chevron-down"),
        ("click", "text:Зеленый"),
        ("click", f"css:{cell_ice} i.mdi-chevron-down"),
        ("click", "text:ванильное"),
    ]
    assert gateway.chip_cross_calls == [
        (f"css:{cell_color}", "Зеленый"),
        (f"css:{cell_ice}", "ванильное"),
        (f"css:{cell_color}", "Красный"),
        (f"css:{cell_ice}", "шоколадное"),
    ]
    assert gateway.popup_dismiss_calls == 4


class _PopupLayerGateway(FakeGateway):
    """Гейт со слоями-оверлеями: каждый снимок съедает элемент очереди;
    choice-клики запоминают переданный popup_scope."""

    def __init__(self, root: Path, layers_per_op: list[tuple[str, ...]]) -> None:
        super().__init__(root)
        self._layers = list(layers_per_op)
        self.choice_scopes: list[tuple[str, str | None]] = []

    async def click(
        self,
        target: Target,
        timeout_ms: int,
        *,
        hint: str | None = None,
        choice: bool = False,
        expect_texts: Sequence[str] = (),
        popup_scope: str | None = None,
    ) -> None:
        if choice:
            self.choice_scopes.append((self._marker(target), popup_scope))
        await super().click(
            target, timeout_ms, hint=hint, choice=choice, expect_texts=expect_texts
        )

    async def overlay_layer_paths(self) -> tuple[str, ...]:
        return self._layers.pop(0) if self._layers else ()


def _chip_add_scenario() -> Scenario:
    steps = [
        _step(
            "click",
            targets=[
                {"kind": "text", "value": "Зеленый"},
                {"kind": "css", "value": "span.option-text"},
            ],
            value="Зеленый",
            before_value="Красный",
            editor="editor-color",
        )
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Красный", "after": ["Красный", "Зеленый"]}],
        },
    }
    return parse_scenario(json.dumps(raw))


async def test_chip_option_click_is_scoped_to_fresh_popup_layer(tmp_path: Path) -> None:
    """Добавление чипа: слои снимаются до и после клика по иконке списка,
    ровно один новый слой становится областью поиска опции — чужой открытый
    попап с тем же текстом опции больше не перехватывает клик (прогон
    2026-12-30)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = _PopupLayerGateway(
        tmp_path, [(), ("body > div:nth-child(12)",)]
    )
    gateway.chip_cells["css:#color"] = ["Красный"]
    scenario = _chip_add_scenario()

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=1)

    assert gateway.choice_scopes == [("text:Зеленый", "body > div:nth-child(12)")]
    assert gateway.chip_cells["css:#color"] == ["Красный", "Зеленый"]


async def test_chip_option_click_without_fresh_layer_keeps_old_resolution(
    tmp_path: Path,
) -> None:
    """Ни одного нового слоя (гейт не читает оверлеи или меню не открылось) —
    прежний путь разрешения, popup_scope не передаётся вовсе: старые подмены
    гейта без параметра не затронуты."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = _PopupLayerGateway(tmp_path, [(), ()])
    gateway.chip_cells["css:#color"] = ["Красный"]
    scenario = _chip_add_scenario()

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=1)

    assert gateway.choice_scopes == [("text:Зеленый", None)]
    assert gateway.chip_cells["css:#color"] == ["Красный", "Зеленый"]


def _single_chip_scenario() -> Scenario:
    steps = [
        _step(
            "click",
            targets=[
                {"kind": "text", "value": "шоколадное"},
                {"kind": "css", "value": "span.option-text"},
            ],
            value="шоколадное",
            before_value="",
            editor="editor-ice",
        ),
        _step(
            "click",
            targets=[{"kind": "css", "value": "#ice i.mdi-close-circle"}],
            value="",
            before_value="шоколадное",
            editor="editor-ice",
        ),
    ]
    raw = json.loads(_raw(steps, schema_version=8))
    raw["editors"] = {
        "editor-ice": {
            "targets": [{"kind": "css", "value": "#ice"}],
            "history": [
                {"before": "", "after": "шоколадное"},
                {"before": "шоколадное", "after": ""},
            ],
        },
    }
    return parse_scenario(json.dumps(raw))


class _SilentOptionMissGateway(FakeGateway):
    """Опционный клик исполняется, но ячейку не меняет: имитация подмены
    «первого клона вне main», при которой действие проходит, а состояние
    не применяется — перечитывание _execute_chip_set обязано это поймать."""

    async def click(
        self,
        target: Target,
        timeout_ms: int,
        *,
        hint: str | None = None,
        choice: bool = False,
        expect_texts: Sequence[str] = (),
        popup_scope: str | None = None,
    ) -> None:
        if target.kind is TargetKind.TEXT and choice:
            await self._target_action("click", target, "", timeout_ms, hint)
            return
        await super().click(
            target,
            timeout_ms,
            hint=hint,
            choice=choice,
            expect_texts=expect_texts,
            popup_scope=popup_scope,
        )


async def test_single_chip_value_misfire_aborts_on_readback(tmp_path: Path) -> None:
    """Одиночное значение чиповой ячейки исполняется точечным движением по
    чипам с перечитыванием: клик опции прошёл мимо ячейки (действие есть,
    состояния нет) — явный срыв шага вместо тихой порчи документа (2026-12-30).
    Пин readback-гейта _execute_chip_set на истории из одиночных значений."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = _SilentOptionMissGateway(tmp_path)
    gateway.chip_cells["css:#ice"] = []

    with pytest.raises(RunAborted, match="состояние не применилось"):
        await _replayer(gateway, tmp_path).run_iteration(
            _single_chip_scenario(), iteration=1
        )

    assert gateway.chip_cells["css:#ice"] == []


async def test_single_chip_value_applies_and_completes(tmp_path: Path) -> None:
    """Клик опции добавил значение в свою ячейку — перечитывание подтверждает
    целевое состояние, шаг завершается штатно; второй записанный шаг стирает
    его крестиком (JS-снятие), итерация доходит до конца без срыва."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#ice"] = []

    await _replayer(gateway, tmp_path).run_iteration(_single_chip_scenario(), iteration=1)

    assert ("css:#ice", "шоколадное") in gateway.chip_cross_calls
    assert gateway.chip_cells["css:#ice"] == []


async def test_cross_cell_duplicate_state_warns_in_diaglog(tmp_path: Path) -> None:
    """Две мульти-ячейки за итерацию прочитаны в одном наборе чипов —
    вероятно, обе цепочки читают одну физическую ячейку (позиционный дрейф);
    diaglog получает предупреждение, прогон не срывается."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#a"] = ["Белый", "Красный"]
    gateway.chip_cells["css:#b"] = ["Белый", "Красный"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Красный"},
                        {"kind": "css", "value": "span.option-text"},
                    ],
                    value="Красный",
                    before_value="",
                    editor="editor-a",
                ),
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "#b i.mdi-close-circle"},
                    ],
                    value="",
                    before_value="Белый Красный",
                    editor="editor-b",
                ),
            ],
            schema_version=8,
        )
    )
    raw["editors"] = {
        "editor-a": {
            "targets": [{"kind": "css", "value": "#a"}],
            "history": [{"before": "", "after": ["Белый", "Красный"]}],
        },
        "editor-b": {
            "targets": [{"kind": "css", "value": "#b"}],
            "history": [{"before": ["Белый", "Красный"], "after": ""}],
        },
    }
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        await _replayer(gateway, tmp_path).run_iteration(
            parse_scenario(json.dumps(raw)), iteration=1
        )
    finally:
        diaglog.close_diag_log()

    log_text = journal.read_text(encoding="utf-8")
    assert "уже читался как editor=editor-a" in log_text


async def test_foreign_chip_in_state_warns_in_diaglog(tmp_path: Path) -> None:
    """В ячейке прочитан чип, которого нет ни в одном состоянии её истории:
    мусор от чужого клика либо чтение чужой ячейки; diaglog предупреждает,
    исполнение продолжается штатным точечным движением к целевому набору."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#a"] = ["Белый", "Желтый"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Красный"},
                        {"kind": "css", "value": "span.option-text"},
                    ],
                    value="Красный",
                    before_value="",
                    editor="editor-a",
                ),
            ],
            schema_version=8,
        )
    )
    raw["editors"] = {
        "editor-a": {
            "targets": [{"kind": "css", "value": "#a"}],
            "history": [{"before": "", "after": ["Белый", "Красный"]}],
        },
    }
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        await _replayer(gateway, tmp_path).run_iteration(
            parse_scenario(json.dumps(raw)), iteration=1
        )
    finally:
        diaglog.close_diag_log()

    log_text = journal.read_text(encoding="utf-8")
    assert "которых нет в записанной истории" in log_text
    assert "Желтый" in log_text
    assert gateway.chip_cells["css:#a"] == ["Белый", "Красный"]


async def test_missing_toast_step_warns_in_iteration_summary(tmp_path: Path) -> None:
    """Отсутствующий ephemeral toast фиксируется и на шаге, и сводкой
    итерации: если пропущенный тост — сохранение, изменения могли не уйти
    на сервер (прогон 2026-12-30)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset(
        {"text:×", "css:button.Vue-Toastification__close-button"}
    )
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "×"},
                    {"kind": "css", "value": "button.Vue-Toastification__close-button"},
                ],
            )
        ]
    )
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))
    finally:
        diaglog.close_diag_log()

    log_text = journal.read_text(encoding="utf-8")
    assert "тостов Vue-Toastification не появилось: 1 (шаги [1])" in log_text
    assert "изменения могли не примениться" in log_text


async def test_v6_clear_only_editor_clears_instead_of_chasing_the_cell_text(
    tmp_path: Path,
) -> None:
    """2.26/AC3: у редактора, все записи истории которого есть стирания,
    именованная опция не записана вовсе. Цепочка иначе возвращает `before`
    такой записи — у мульти-ячейки это склейка чипов, текст самой ячейки, а
    не опция, — и такого кандидата в DOM нет. Тогда просится пустое
    состояние, и шаг исполняется стиранием: у чип-редактора пустота снимается
    точечно, крестиком самого чипа."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#color"] = ["Синий"]
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#color i.mdi-close-circle"}],
                    value="",
                    before_value="Синий Белый",
                    editor="editor-color",
                )
            ],
            schema_version=6,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Синий Белый", "after": ""}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=0)

    # Пустота снимается точечно JS-кандидатом чипа (правка 2.26); css-клик
    # по крестику в действиях не остаётся.
    assert [action[1] for action in gateway.actions] == []
    assert gateway.chip_cross_calls == [("css:#color", "Синий")]


async def test_v8_clear_only_single_chip_editor_restores_and_clears_value(
    tmp_path: Path,
) -> None:
    """Одиночное значение-чип в редакторе из одних стираний не склейка:
    обратная итерация возвращает чип через стрелку и опцию, прямая — снимает
    его точечно, а не затирает в пустое состояние в обе стороны."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.chip_cells["css:#ice"] = []
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "i.mdi-close-circle"},
                        {"kind": "css", "value": "#ice > div > button > i"},
                    ],
                    value="",
                    before_value="шоколадное",
                    editor="editor-ice",
                )
            ],
            schema_version=8,
        )
    )
    raw["editors"] = {
        "editor-ice": {
            "targets": [{"kind": "css", "value": "#ice"}],
            "history": [{"before": "шоколадное", "after": ""}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario, iteration=0)
    assert gateway.chip_cells["css:#ice"] == ["шоколадное"]
    assert [(action[0], action[1]) for action in gateway.actions] == [
        ("click", "css:#ice i.mdi-chevron-down"),
        ("click", "text:шоколадное"),
    ]
    assert gateway.popup_dismiss_calls == 1
    assert gateway.chip_cross_calls == []

    gateway.actions.clear()
    await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
    assert gateway.chip_cells["css:#ice"] == []
    assert gateway.actions == []
    assert gateway.chip_cross_calls == [("css:#ice", "шоколадное")]


async def test_v6_empty_cell_is_not_cleared_again(tmp_path: Path) -> None:
    """2.26/AC5: цепочка просит пустое состояние, а ячейка к этому моменту
    уже пуста. Записанное действие здесь и есть стирание, а стирать нечего:
    клик по чужому крестику хуже, чем пропуск — состояние и так то, которое
    просит цепочка."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#color"] = ""
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "i.mdi.mdi-close-circle"},
                        {
                            "kind": "css",
                            "value": "body > div > div > div:nth-child(51) > div > button > i",
                        },
                    ],
                    value="",
                    before_value="Синий Белый",
                    editor="editor-color",
                )
            ],
            schema_version=6,
        )
    )
    raw["editors"] = {
        "editor-color": {
            "targets": [{"kind": "css", "value": "#color"}],
            "history": [{"before": "Синий Белый", "after": ""}],
        },
    }
    scenario = parse_scenario(json.dumps(raw))

    await _replayer(gateway, tmp_path).run_iteration(scenario, iteration=1)

    assert gateway.actions == []


async def test_v5_choice_cursor_does_not_advance_after_failed_click(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[{"kind": "css", "value": "#choice"}],
                    value="красный",
                    editor="editor-choice",
                )
            ],
            schema_version=5,
        )
    )
    raw["editors"] = {
        "editor-choice": {
            "targets": [{"kind": "css", "value": "#choice"}],
            "values": ["красный", "синий"],
        }
    }
    scenario = parse_scenario(json.dumps(raw))
    replayer = _replayer(gateway, tmp_path)
    gateway.missing_targets = frozenset({"text:красный", "label:красный", "css:#choice"})

    with pytest.raises(RunAborted):
        await replayer.run_iteration(scenario)
    gateway.missing_targets = frozenset()
    await replayer.run_iteration(scenario)

    # Обратная итерация сначала открывает список ячейки (правка прогона #8);
    # в сорванном прогоне ячейка тоже отсутствовала, но двойной клик не
    # исполняется и в действия не попадает.
    assert gateway.actions == [
        ("double_click", "css:#choice", "", DEFAULT_STEP_TIMEOUT_MS),
        ("click", "text:красный", "", DEFAULT_STEP_TIMEOUT_MS),
    ]


async def test_missing_ephemeral_toast_close_does_not_abort_scenario(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset(
        {"text:×", "css:button.Vue-Toastification__close-button"}
    )
    scenario = parse_scenario(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "×"},
                        {
                            "kind": "css",
                            "value": "button.Vue-Toastification__close-button",
                        },
                    ],
                ),
                _step("click", targets=[{"kind": "css", "value": "#next"}]),
            ]
        )
    )

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)

    assert report.outcome is Outcome.COMPLETED
    assert gateway.actions == [("click", "css:#next", "", DEFAULT_STEP_TIMEOUT_MS)]
    assert gateway.materialize_probes == []
    assert all(step.harness_overhead_ms >= 0 for step in report.iterations[0].steps)


async def test_dialog_response_is_armed_before_trigger_and_waits_after_dialog(
    tmp_path: Path,
) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.ready_delay_s = 0.01
    scenario = parse_scenario(
        _raw(
            [
                _step("click", targets=[{"kind": "css", "value": "#save"}]),
                _step("dialog", key="Enter", value=""),
                _step("keypress", key="Tab"),
            ],
            schema_version=2,
        )
    )

    iteration = await _replayer(gateway, tmp_path).run_iteration(scenario)

    assert gateway.dialog_arms == [(True, "")]
    assert gateway.dialog_consumes == 1
    assert gateway.dialog_timeouts == [DEFAULT_STEP_TIMEOUT_MS]
    assert gateway.actions == [("click", "css:#save", "", DEFAULT_STEP_TIMEOUT_MS)]
    assert gateway.keys_pressed == ["Tab"]
    assert gateway.ready_waits == 2
    assert iteration.steps[0].ready_wait_ms == 0.0
    assert iteration.steps[1].ready_wait_ms >= 5.0
    assert iteration.steps[1].step_type.value == "dialog"


async def test_missing_dialog_aborts_trigger_and_keeps_completed_steps(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.dialog_missing = True
    scenario = parse_scenario(
        _raw(
            [
                _step("keypress", key="Tab"),
                _step("click", targets=[{"kind": "css", "value": "#delete"}]),
                _step("dialog", key="Escape"),
            ],
            schema_version=2,
        )
    )
    replayer = _replayer(gateway, tmp_path)

    with pytest.raises(RunAborted, match="не открылся") as err:
        await replayer.run_iteration(scenario)

    assert "шаг 2 (click)" in str(err.value)
    assert [step.step_number for step in replayer.completed_steps] == [1]
    assert gateway.dialog_arms == [(False, None)]
    assert gateway.dialog_consumes == 1
    assert gateway.ready_waits == 1


async def test_dialog_without_trigger_fails_explicitly(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    scenario = parse_scenario(
        _raw([_step("dialog", key="Enter")], schema_version=2)
    )

    with pytest.raises(RunAborted, match="триггер"):
        await _replayer(gateway, tmp_path).run_iteration(scenario)

    assert gateway.dialog_arms == []
    assert gateway.ready_waits == 0


async def test_wheel_scroll_uses_coordinates_without_target_lookup(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"test-id:missing"})
    targeted_events = [
        {"x": 100, "y": 120, "delta_x": 0, "delta_y": -120, "shift": True},
        {"x": 100, "y": 120, "delta_x": 0, "delta_y": 120, "shift": True},
    ]
    page_event = {"x": 300, "y": 200, "delta_x": 0, "delta_y": 80, "shift": False}
    raw = _raw(
        [
            _step(
                "scroll",
                targets=[
                    {"kind": "test-id", "value": "missing"},
                    {"kind": "css", "value": "#diagram"},
                ],
                coords={"events": targeted_events},
            ),
            _step("scroll", coords={"events": [page_event]}),
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.actions == []
    assert gateway.wheels == [
        (
            WheelEvent(x=100, y=120, delta_x=0, delta_y=-120, shift=True),
            WheelEvent(x=100, y=120, delta_x=0, delta_y=120, shift=True),
        ),
        (WheelEvent(x=300, y=200, delta_x=0, delta_y=80, shift=False),),
    ]
    assert gateway.scrolls == []


async def test_consecutive_wheel_steps_share_one_readiness_wait(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    event = {"x": 100, "y": 120, "delta_x": 0, "delta_y": 100, "shift": False}
    raw = _raw(
        [
            _step("scroll", coords={"events": [event]}),
            _step("scroll", coords={"events": [event]}),
            _step("click", targets=[{"kind": "css", "value": "#next"}]),
        ]
    )

    iteration = await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert len(gateway.wheels) == 2
    assert gateway.ready_waits == 2
    assert iteration.steps[0].ready_wait_ms == 0
    assert iteration.steps[1].ready_wait_ms > 0
    assert gateway.actions == [("click", "css:#next", "", DEFAULT_STEP_TIMEOUT_MS)]


async def test_mixed_continuous_scroll_run_shares_one_readiness_wait(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    event = {"x": 100, "y": 120, "delta_x": 0, "delta_y": 100, "shift": False}
    raw = _raw(
        [
            _step("scroll", coords={"events": [event]}),
            _step(
                "scroll",
                targets=[{"kind": "css", "value": "#scroller"}],
                coords={"x": 0, "y": 100},
            ),
            _step("scroll", coords={"events": [event]}),
            _step("scroll", coords={"x": 0, "y": 200}),
            _step("click", targets=[{"kind": "css", "value": "#next"}]),
        ]
    )

    iteration = await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert len(gateway.wheels) == 2
    assert gateway.scrolls == [(0, 200)]
    assert gateway.actions == [
        ("scroll", "css:#scroller", "0,100", DEFAULT_STEP_TIMEOUT_MS),
        ("click", "css:#next", "", DEFAULT_STEP_TIMEOUT_MS),
    ]
    assert gateway.ready_waits == 2
    assert [step.ready_wait_ms for step in iteration.steps[:3]] == [0.0, 0.0, 0.0]
    assert iteration.steps[3].ready_wait_ms > 0


async def test_replay_reports_recorded_duration_delta_and_page_overrun(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.ready_delay_s = 0.01
    raw = json.loads(
        _raw([_step("click", targets=[{"kind": "css", "value": "#btn"}], duration_ms=1.0)])
    )
    raw["duration_ms"] = 1.0
    runner = BenchmarkRunner(
        _replayer(gateway, tmp_path),
        repeat=1,
        warmup=0,
        env_profile=_ENV_PROFILE,
    )

    report = await runner.run(parse_scenario(json.dumps(raw)))

    step = report.iterations[0].steps[0]
    assert step.recorded_duration_ms == 1.0
    assert step.duration_delta_ms == step.duration_ms - 1.0
    assert step.page_overrun_ms > 0
    assert report.iterations[0].recorded_duration_ms == 1.0
    assert report.iterations[0].duration_delta_ms == step.duration_delta_ms
    assert report.recorded_duration_ms == 1.0
    assert report.duration_delta_ms == step.duration_delta_ms
    assert report.page_overrun_ms == step.page_overrun_ms


async def test_targeted_scroll_tries_fallback_targets(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"test-id:missing"})
    raw = _raw(
        [
            _step(
                "scroll",
                targets=[
                    {"kind": "test-id", "value": "missing"},
                    {"kind": "css", "value": "#scroller"},
                ],
                coords={"x": 120, "y": 80},
            )
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.actions == [("scroll", "css:#scroller", "120,80", DEFAULT_STEP_TIMEOUT_MS)]
    assert gateway.scrolls == []
    assert gateway.materialize_probes == []


async def test_targets_tried_in_array_order_until_first_found(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "label:тоже нет"})
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "label", "value": "тоже нет"},
                    {"kind": "css", "value": "#btn"},
                ],
            ),
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.actions == [("click", "css:#btn", "", DEFAULT_STEP_TIMEOUT_MS)]


async def test_exhausted_targets_abort_with_step_number(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"css:#btn", "css:#other"})
    raw = _raw(
        [
            _step("keypress", key="Tab"),
            _step(
                "click",
                targets=[{"kind": "css", "value": "#btn"}, {"kind": "css", "value": "#other"}],
            ),
            _step("keypress", key="Enter"),
        ]
    )
    scenario = parse_scenario(raw)
    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    assert "шаг 2" in str(err.value)
    assert "css='#btn'" in str(err.value)
    # Fail-fast: шаги после сорванного не исполняются, итерация начинается с start_path.
    assert gateway.keys_pressed == ["Tab"]

    runner = BenchmarkRunner(_replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE)
    report = await runner.run(scenario)
    assert report.outcome is Outcome.FAILED


async def test_hover_exhausted_targets_skips_step_not_abort(tmp_path: Path) -> None:
    """Best-effort наведение (follow-up D-2(vii)): исчерпание кандидатов hover
    не срывает прогон — итерация успешна, номер шага в skipped_hover_steps,
    раннер даёт completed-отчёт со шагом в агрегатах; время попыток реально
    потрачено и вошло в длительность шага."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#btn"})
    gateway.action_delay_s = 0.02  # каждая попытка реально ждёт — время не теряется
    raw = _raw(
        [
            _step(
                "hover",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )
    scenario = parse_scenario(raw)

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario)

    # Перебор честный: обе попытки отвергнуты, ни одна цель не исполнена.
    assert gateway.actions == []
    assert replayer.skipped_hover_steps == (1,)

    replayer_for_runner = _replayer(gateway, tmp_path)
    report = await BenchmarkRunner(
        replayer_for_runner, repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)
    assert report.outcome is Outcome.COMPLETED
    assert replayer_for_runner.skipped_hover_steps == (1,)
    (aggregate,) = [agg for agg in report.step_aggregates if agg.step_number == 1]
    assert aggregate.step_type == "hover"
    assert aggregate.observations == 1
    # Обе попытки (по action_delay_s каждая) вошли в длительность шага.
    assert aggregate.min_ms >= 2 * 0.02 * 1000


async def test_hover_direct_action_failure_skips_step_not_abort(tmp_path: Path) -> None:
    """Best-effort наведение: прямой ActionFailed операции наведения вне перебора
    кандидатов — тоже пропуск, а не abort; последующие шаги исполняются."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class FailingHoverGateway(FakeGateway):
        async def hover(self, target: Target, timeout_ms: int) -> None:
            raise ActionFailed("наведение над целью не удалось: имитация прямого отказа")

    gateway = FailingHoverGateway(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("hover", targets=[{"kind": "css", "value": "#btn"}]),
                _step("keypress", key="Enter"),
            ]
        )
    )

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(scenario)

    assert replayer.skipped_hover_steps == (1,)
    assert gateway.actions == []  # наведение не исполнено
    assert gateway.keys_pressed == ["Enter"]  # маршрут продолжился за пропуском

    report = await BenchmarkRunner(
        _replayer(FailingHoverGateway(tmp_path), tmp_path),
        repeat=1,
        warmup=0,
        env_profile=_ENV_PROFILE,
    ).run(scenario)
    assert report.outcome is Outcome.COMPLETED


async def test_click_exhausted_targets_still_aborts_fail_fast(tmp_path: Path) -> None:
    """Fail-fast мутирующих действий сохранён (follow-up D-2(vii) касается
    только hover): click с теми же вводными — исчерпанные кандидаты — срывает
    шаг RunAborted «шаг N (тип)» и даёт failed-отчёт, как прежде."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#btn"})
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )
    scenario = parse_scenario(raw)
    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    assert "шаг 1" in str(err.value)
    assert "(click)" in str(err.value)
    assert "кандидаты: text='нет такого', css='#btn'" in str(err.value)
    assert gateway.actions == []

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)
    assert report.outcome is Outcome.FAILED


async def test_type_exhausted_targets_still_aborts_fail_fast(tmp_path: Path) -> None:
    """Fail-fast мутирующих действий сохранён (follow-up D-2(vii) касается
    только hover): type с теми же вводными — исчерпанные кандидаты — срывает
    шаг RunAborted «шаг N (тип)» и даёт failed-отчёт, как прежде."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#btn"})
    raw = _raw(
        [
            _step(
                "type",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
                value="текст",
            )
        ]
    )
    scenario = parse_scenario(raw)
    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    assert "шаг 1" in str(err.value)
    assert "(type)" in str(err.value)
    assert "кандидаты: text='нет такого', css='#btn'" in str(err.value)
    assert gateway.actions == []

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)
    assert report.outcome is Outcome.FAILED


async def test_masked_value_passed_verbatim(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw(
        [_step("type", targets=[{"kind": "label", "value": "Пароль"}], value=MASKED_VALUE)]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.actions == [
        ("type", "label:Пароль", "__FBG_MASKED__", DEFAULT_STEP_TIMEOUT_MS)
    ]


async def test_keypress_is_page_level_without_targets(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw([_step("keypress", key="Escape")])

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.keys_pressed == ["Escape"]
    assert gateway.actions == []  # page-уровневое нажатие: цели не подбирались


async def test_session_error_passes_through_unmasked(tmp_path: Path) -> None:
    """SessionError гейта — инфраструктурный отказ, не превращается в RunAborted (AD-8)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class LockedGateway(FakeGateway):
        async def click(self, target: Target, timeout_ms: int) -> None:
            raise SessionError("вход не подтверждён")

    gateway = LockedGateway(tmp_path)
    raw = _raw([_step("click", targets=[{"kind": "css", "value": "#btn"}])])
    with pytest.raises(SessionError):
        await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))


async def test_hover_session_error_passes_through_not_skipped(tmp_path: Path) -> None:
    """SessionError при наведении — не best-effort пропуск (follow-up D-2(vii)):
    skip-ветка HOVER перехватывает только (RunAborted, ActionFailed); SessionError
    гейта проходит насквозь немаскированным, номер шага в пропусках не появляется."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class LockedHoverGateway(FakeGateway):
        async def hover(self, target: Target, timeout_ms: int) -> None:
            raise SessionError("сессия умерла во время наведения")

    gateway = LockedHoverGateway(tmp_path)
    replayer = _replayer(gateway, tmp_path)
    raw = _raw([_step("hover", targets=[{"kind": "css", "value": "#btn"}])])
    with pytest.raises(SessionError):
        await replayer.run_iteration(parse_scenario(raw))
    assert replayer.skipped_hover_steps == ()


# ----------------------------------- отказ исполнения операции прогона (R8, AD-8)


async def test_page_operation_failure_aborts_with_step_number(tmp_path: Path) -> None:
    """Отказ page-операции (keypress) → ActionFailed гейта → RunAborted
    «шаг N (тип)» и failed-отчёт: путь «ошибка мимо отчёта» закрыт (закрытие
    deferred истории 3, R8)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class FailingPressGateway(FakeGateway):
        async def press_key(self, key: str) -> None:
            raise ActionFailed(f"нажатие клавиши {key!r} не удалось: имитация отказа страницы")

    gateway = FailingPressGateway(tmp_path)
    scenario = parse_scenario(_raw([_step("keypress", key="Enter")]))
    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    assert "шаг 1" in str(err.value)
    assert "(keypress)" in str(err.value)
    assert "не удалось" in str(err.value)  # дословная причина операции дошла
    # Шаг без целей дополнения-перечня не получает.
    assert "кандидаты шага" not in str(err.value)

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)
    assert report.outcome is Outcome.FAILED


async def test_element_action_failure_aborts_without_next_candidate(tmp_path: Path) -> None:
    """Не-таймаутный отказ элементной операции БЕЗ strict-violation → ActionFailed
    → RunAborted «шаг N (тип)»; не маскируется под TargetNotFound: следующий
    кандидат targets[] не перебирается (R8; follow-up D-1/D-2 смягчает только
    typed StrictAmbiguity — см. тесты ниже)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class BrokenClickGateway(FakeGateway):
        async def click(self, target: Target, timeout_ms: int) -> None:
            if target.kind is TargetKind.CSS and target.value == "#btn":
                raise ActionFailed("действие над целью css='#btn' не удалось: имитация")
            await super().click(target, timeout_ms)

    gateway = BrokenClickGateway(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "css", "value": "#btn"},
                        {"kind": "css", "value": "#other"},
                    ],
                )
            ]
        )
    )
    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    assert "шаг 1" in str(err.value)
    assert "(click)" in str(err.value)
    # Диагностика срыва: полный упорядоченный перечень кандидатов шага.
    assert "кандидаты шага: css='#btn', css='#other'" in str(err.value)
    # Перебор кандидатов прекращён немедленно: ни один кандидат не исполнен.
    assert gateway.actions == []

    report = await BenchmarkRunner(
        _replayer(BrokenClickGateway(tmp_path), tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)
    assert report.outcome is Outcome.FAILED


async def test_strict_violation_continues_to_next_candidate(tmp_path: Path) -> None:
    """Strict mode violation (typed StrictAmbiguity от гейта) продолжает перебор:
    следующий кандидат targets[] исполняется — минимальное авторизованное
    отступление от R8 (follow-up D-1/D-2: неоднозначный text не срывает шаг,
    если жив более поздний кандидат)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class AmbiguousClickGateway(FakeGateway):
        async def click(
            self,
            target: Target,
            timeout_ms: int,
            *,
            expect_texts: tuple[str, ...] = (),
        ) -> None:
            if target.kind is TargetKind.TEXT and target.value == "Кнопка":
                raise StrictAmbiguity(
                    "действие над целью text='Кнопка' не удалось: "
                    "strict mode violation: locator resolved to 2 elements"
                )
            await super().click(target, timeout_ms)

    gateway = AmbiguousClickGateway(tmp_path)
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "Кнопка"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    # Перебор дошёл до живого кандидата и исполнил его.
    assert gateway.actions == [("click", "css:#btn", "", DEFAULT_STEP_TIMEOUT_MS)]


async def test_strict_violation_exhaustion_aborts_with_full_list(tmp_path: Path) -> None:
    """Исчерпание кандидатов после strict-violation — прежний RunAborted с полным
    перечнем проверенных кандидатов, включая strict-отказавшего (AD-8, FR-22)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class AllStrictGateway(FakeGateway):
        async def click(
            self,
            target: Target,
            timeout_ms: int,
            *,
            expect_texts: tuple[str, ...] = (),
        ) -> None:
            raise StrictAmbiguity(
                f"действие над целью {target.kind.value}={target.value!r} "
                "не удалось: strict mode violation"
            )

    gateway = AllStrictGateway(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "Кнопка"},
                        {"kind": "css", "value": "#btn"},
                    ],
                )
            ]
        )
    )
    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    assert "шаг 1" in str(err.value)
    assert "(click)" in str(err.value)
    assert "кандидаты: text='Кнопка', css='#btn'" in str(err.value)
    assert gateway.actions == []


# ---------------- структурный якорь шага в диспатче кандидатов (follow-up V-3)


async def test_hint_reaches_dispatched_candidate_from_positional_chain(tmp_path: Path) -> None:
    """Перебор передаёт кандидатам структурный якорь шага (follow-up V-3):
    последний kind=css кандидат, чьё value является цепочкой (« > »), а не
    последний кандидат массива; классовый css без цепочки якорем не служит.
    Исполненный кандидат фиксирует (маркер, якорь) в журнале hint_calls."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "ИИ-решения"},
                    {"kind": "css", "value": "nav > a:nth-child(23)"},
                    {"kind": "css", "value": "a.nav-link"},
                ],
            )
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    # text-кандидат исполнен первым — порядок перебора дословно прежний;
    # якорь пошёл с вызовом даже при цели, присутствовавшей с самого начала.
    assert gateway.actions == [("click", "text:ИИ-решения", "", DEFAULT_STEP_TIMEOUT_MS)]
    assert gateway.hint_calls == [("text:ИИ-решения", "nav > a:nth-child(23)")]


async def test_hint_recorded_for_every_attempted_candidate_on_exhaustion(
    tmp_path: Path,
) -> None:
    """Исчерпание перебора: каждая отвергнутая попытка журналировала один и тот
    же якорь шага; abort несёт прежний префикс и хвост-аудит 2.17 дословно."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset(
        {"text:нет такого", "css:nav > a:nth-child(23)", "label:мимо"}
    )
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "nav > a:nth-child(23)"},
                    {"kind": "label", "value": "мимо"},
                ],
            )
        ]
    )

    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert str(err.value) == (
        "шаг 1 (click): цель не найдена; "
        "проверены кандидаты: text='нет такого', css='nav > a:nth-child(23)', label='мимо'; "
        "диагностика: text='нет такого': нет в DOM; css='nav > a:nth-child(23)': нет в DOM; "
        "label='мимо': нет в DOM"
    )
    assert gateway.hint_calls == [
        ("text:нет такого", "nav > a:nth-child(23)"),
        ("css:nav > a:nth-child(23)", "nav > a:nth-child(23)"),
        ("label:мимо", "nav > a:nth-child(23)"),
    ]


async def test_step_without_css_chain_sends_no_hint(tmp_path: Path) -> None:
    """Шаг без цепочного css-кандидата диспетчирует кандидатов с hint=None —
    вызовы гейта дословно прежнего вида (совместимость с подменами прежней
    сигнатуры); page-операции (keypress) журнал hint не касаются вовсе."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "Кнопка"},
                    {"kind": "css", "value": "#btn"},
                ],
            ),
            _step("keypress", key="Enter"),
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.actions == [
        ("click", "text:Кнопка", "", DEFAULT_STEP_TIMEOUT_MS),
    ]
    assert gateway.hint_calls == [("text:Кнопка", None)]
    assert gateway.keys_pressed == ["Enter"]


# ----- ожидания семантической сверки в диспатче клика (регрессия меню ДЗО
# 2026-12-03)


async def test_click_dispatch_carries_text_expectations(tmp_path: Path) -> None:
    """text-значения шага доезжают до гейта ожиданиями expect_texts (регрессия
    меню ДЗО): и на обычном клике (шаг 9 сценария — не choice), и после
    строгого отказа css-кандидата на переборе; ожидания собираются из всех
    text-целей шага единым кортежем для каждого вызова кандидата."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"css:.row-name"})
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "css", "value": ".row-name"},
                    {"kind": "text", "value": "Вторая строка"},
                    {"kind": "text", "value": "алиас-2"},
                ],
            ),
            _step("click", targets=[{"kind": "css", "value": "#btn"}]),
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    # Исполненный кандидат первого шага несёт ожидания всех text-целей; второй
    # шаг без text-целей — пустой кортеж (прежний вид вызова). Отвергнутый
    # css-кандидат в журнал не попадает: гейт отклонил его до вызова.
    assert gateway.click_expectations == [
        ("text:Вторая строка", ("Вторая строка", "алиас-2")),
        ("css:#btn", ()),
    ]


async def test_choice_click_dispatch_carries_text_expectations(tmp_path: Path) -> None:
    """Choice-клик несёт ожидания тем же каналом: редактор выбрал вариант,
    choice_step содержит text-значение варианта (label-цель в ожидания не
    входит — сверка текстовая) — они идут в гейт вместе с choice=True."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.choice_values["css:#flavor"] = "ванильное"
    raw = json.loads(
        _raw(
            [
                _step(
                    "click",
                    targets=[
                        {"kind": "text", "value": "шоколадное"},
                        {"kind": "css", "value": "body > div > label:nth-child(2) > span"},
                    ],
                    value="шоколадное",
                    editor="editor-choice",
                )
            ],
            schema_version=5,
        )
    )
    raw["editors"] = {
        "editor-choice": {
            "targets": [{"kind": "css", "value": "#flavor"}],
            "values": ["шоколадное", "ванильное"],
        }
    }

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(json.dumps(raw)))

    assert gateway.click_expectations == [
        ("text:шоколадное", ("шоколадное",)),
    ]


# ------------------- хвост-аудит исчерпания кандидатов (follow-up V-2)


async def test_exhausted_targets_reason_gets_diagnostics_tail(tmp_path: Path) -> None:
    """Хвост-аудит исчерпания (follow-up V-2): прежний префикс reason дословен,
    после перечня кандидатов добавлена мгновенная диагностика каждой цели;
    порядок вердиктов = порядку targets[], диагностика вызвана ровно один раз
    с полным списком целей шага; добавочных ожиданий нет — сверх сна двух
    попыток перебора abort не растёт. Reason отчёта несёт тот же текст
    (JSON-контракт v1 без новых полей)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#btn"})
    gateway.action_delay_s = 0.05  # две попытки реально ждут; хвост ждать не должен
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )
    scenario = parse_scenario(raw)

    started = time.monotonic()
    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    elapsed_s = time.monotonic() - started

    assert str(err.value) == (
        "шаг 1 (click): цель не найдена; "
        "проверены кандидаты: text='нет такого', css='#btn'; "
        "диагностика: text='нет такого': нет в DOM; css='#btn': нет в DOM"
    )
    assert gateway.diagnose_calls == [["text:нет такого", "css:#btn"]]
    assert elapsed_s < 1.0  # аудит мгновенный: сна двух попыток достаточно

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)
    assert report.outcome is Outcome.FAILED
    assert report.reason == (
        "шаг 1 (click): цель не найдена; "
        "проверены кандидаты: text='нет такого', css='#btn'; "
        "диагностика: text='нет такого': нет в DOM; css='#btn': нет в DOM"
    )


async def test_diagnostics_tail_after_strict_exhaustion_shows_clones_state(tmp_path: Path) -> None:
    """Аудит после исчерпания на strict-violation (follow-up V-2): вердикты
    показывают живых, но неисполнимых кандидатов — скрытый единственный
    («1 совпадение, не видим») и мульти-совпадения («N совпадений, видимы M»);
    прежний перечень кандидатов сохранён дословно."""

    class AllStrictGateway(FakeGateway):
        async def click(
            self,
            target: Target,
            timeout_ms: int,
            *,
            hint: str | None = None,
            expect_texts: tuple[str, ...] = (),
        ) -> None:
            raise StrictAmbiguity(
                f"действие над целью {target.kind.value}={target.value!r} "
                "не удалось: strict mode violation"
            )

    gateway = AllStrictGateway(tmp_path)
    gateway.hidden_targets = frozenset({"text:ИИ-решения"})
    gateway.multi_counts = {"css:a:nth-child(23)": 2}
    gateway.multi_visible = {"css:a:nth-child(23)": 1}
    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "ИИ-решения"},
                    {"kind": "css", "value": "a:nth-child(23)"},
                ],
            )
        ]
    )

    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert str(err.value) == (
        "шаг 1 (click): цель не найдена; "
        "проверены кандидаты: text='ИИ-решения', css='a:nth-child(23)'; "
        "диагностика: text='ИИ-решения': 1 совпадение, не видим; "
        "css='a:nth-child(23)': 2 совпадений, видимы 1"
    )
    assert gateway.diagnose_calls == [["text:ИИ-решения", "css:a:nth-child(23)"]]


async def test_exhaustion_tail_names_current_document(tmp_path: Path) -> None:
    """Хвост-аудит называет документ живой сессии (регрессия HITL ИФТ
    2026-11-25): после полного перехода шага 22 цели отсутствовали, а из отчёта
    нельзя было понять, В КАКОМ документе произошло исчерпание — URL добавляется
    после вердиктов у гейта с current_url; подмены без метода хвост не меняют
    (прежние пины дословны), отказ чтения URL — тоже."""

    class UrlGateway(FakeGateway):
        def __init__(self, root: Path, url: object) -> None:
            super().__init__(root)
            self._url = url

        def current_url(self) -> str:
            url = self._url
            if not isinstance(url, str) or not url:
                raise SessionError("URL текущей страницы не получен")
            return url

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = UrlGateway(tmp_path, "https://portal.example/arch/main")
    gateway.missing_targets = frozenset({"text:нет такого"})
    raw = _raw([_step("click", targets=[{"kind": "text", "value": "нет такого"}])])

    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert str(err.value) == (
        "шаг 1 (click): цель не найдена; "
        "проверены кандидаты: text='нет такого'; "
        "диагностика: text='нет такого': нет в DOM"
        "; документ: https://portal.example/arch/main"
    )


async def test_exhaustion_tail_survives_document_read_failure(tmp_path: Path) -> None:
    """Отказ чтения URL (SessionError гейта) и порченый тип гасятся: хвост
    остаётся дословно прежним — диагностика добавочная и abort не маскирует."""

    class BrokenUrlGateway(FakeGateway):
        def current_url(self) -> str:
            raise SessionError("URL текущей страницы не получен")

    class WrongTypeGateway(FakeGateway):
        def current_url(self) -> str:
            return 12345  # type: ignore[return-value]

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    for gateway_class in (BrokenUrlGateway, WrongTypeGateway):
        gateway = gateway_class(tmp_path)
        gateway.missing_targets = frozenset({"text:нет такого"})
        raw = _raw([_step("click", targets=[{"kind": "text", "value": "нет такого"}])])

        with pytest.raises(RunAborted) as err:
            await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

        assert str(err.value) == (
            "шаг 1 (click): цель не найдена; "
            "проверены кандидаты: text='нет такого'; "
            "диагностика: text='нет такого': нет в DOM"
        )


async def test_action_failed_abort_has_no_diagnostics_tail(tmp_path: Path) -> None:
    """Аудит — только на исчерпании перебора (follow-up V-2): немедленный
    ActionFailed-срыв шага (R8) идёт прежним текстом без хвоста, диагностика
    не вызывается вовсе."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")

    class BrokenClickGateway(FakeGateway):
        async def click(self, target: Target, timeout_ms: int) -> None:
            raise ActionFailed("действие над целью css='#btn' не удалось: имитация")

    gateway = BrokenClickGateway(tmp_path)
    raw = _raw([_step("click", targets=[{"kind": "css", "value": "#btn"}])])

    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert "шаг 1 (click)" in str(err.value)
    assert "кандидаты шага: css='#btn'" in str(err.value)
    assert "диагностика" not in str(err.value)
    assert gateway.diagnose_calls == []


# ------------------------------------------- готовность после действий


async def test_every_non_navigate_action_waits_ready(tmp_path: Path) -> None:

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw(
        [
            _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            _step("keypress", key="Enter"),
        ]
    )

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.ready_waits == 2


async def test_action_without_history_also_waits_ready(tmp_path: Path) -> None:

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw([_step("hover", targets=[{"kind": "css", "value": "#btn"}])])

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.ready_waits == 1


async def test_readiness_timeout_aborts_step(tmp_path: Path) -> None:

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.fail_ready = True
    scenario = parse_scenario(
        _raw([_step("click", targets=[{"kind": "css", "value": "#btn"}])])
    )

    with pytest.raises(RunAborted) as err:
        await _replayer(gateway, tmp_path).run_iteration(scenario)
    assert "шаг 1" in str(err.value)

    report = await BenchmarkRunner(
        _replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE
    ).run(scenario)
    assert report.outcome is Outcome.FAILED


async def test_navigate_steps_do_not_wait_twice(tmp_path: Path) -> None:

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    (tmp_path / "a.html").write_text("<html><body>a</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw([_step("navigate", value="/a.html"), _step("navigate", value="/a.html")])

    await _replayer(gateway, tmp_path).run_iteration(parse_scenario(raw))

    assert gateway.ready_waits == 0


async def test_custom_step_timeout_reaches_target_actions(tmp_path: Path) -> None:

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    (tmp_path / "a.html").write_text("<html><body>a</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    scenario = parse_scenario(
        _raw(
            [
                _step("navigate", value="/a.html"),
                _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            ]
        )
    )

    await Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
        step_timeout_ms=1234,
    ).run_iteration(scenario)

    assert gateway.actions == [("click", "css:#btn", "", 1234)]
    assert gateway.ready_waits == 1


# --------------------------------- тайминги ожидания готовности


async def test_readiness_wait_is_measured_inside_step(tmp_path: Path) -> None:

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.ready_delay_s = 0.03
    raw = _raw(
        [
            _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            _step("keypress", key="Enter"),
        ]
    )

    result = await Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
    ).run_iteration(parse_scenario(raw))

    assert gateway.ready_waits == 2
    assert result.steps[0].ready_wait_ms >= 25.0
    assert 0.0 < result.steps[0].action_dispatch_ms < result.steps[0].ready_wait_ms
    # Следующий шаг исполнен после тишины.
    assert gateway.keys_pressed == ["Enter"]


# ------------------------------------ зонд материализации целей (follow-up V-1)


@pytest.mark.parametrize(
    ("step_type", "fields", "operation"),
    [
        ("click", {}, "click"),
        ("hover", {}, "hover"),
        ("select_option", {"value": "opt1"}, "select_option"),
    ],
)
async def test_probe_materializes_missing_target_then_step_executes(
    tmp_path: Path, step_type: str, fields: dict[str, object], operation: str
) -> None:
    """Матрица follow-up V-1 «цель появляется при прокрутке контейнера»: все
    text/css цели отсутствуют на старте — зонд материализует цель, штатный
    перебор исполняет шаг первым кандидатом дословно прежнего порядка; активация
    зафиксирована номером шага, кап дошёл до гейта как сконфигурирован."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    # Все text/css цели отсутствуют на старте: text материализуем зондом,
    # структурный css-путь отсутствует вовсе (профиль killer-шага 17 сценария №16).
    gateway.missing_targets = frozenset({"css:nav > a:nth-child(23)"})
    gateway.materializable_targets = frozenset({"text:ИИ-решения"})
    raw = _raw(
        [
            _step(
                step_type,
                targets=[
                    {"kind": "text", "value": "ИИ-решения"},
                    {"kind": "css", "value": "nav > a:nth-child(23)"},
                ],
                **fields,
            )
        ]
    )

    replayer = Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
        materialize_probe_max_ms=1234,
    )
    await replayer.run_iteration(parse_scenario(raw))

    expected_value = str(fields.get("value", ""))
    assert gateway.actions == [
        (operation, "text:ИИ-решения", expected_value, DEFAULT_STEP_TIMEOUT_MS)
    ]
    # Зонд исполнен ровно один раз, до перебора, с капом конфигурации; гвард
    # запуска — только не-позиционные text/css цели шага: цепочный css-кандидат
    # (чистая позиция) в проверке не участвует (правка 2026-12-11).
    assert gateway.presence_checks == [["text:ИИ-решения"]]
    assert gateway.materialize_probes == [
        (["text:ИИ-решения", "css:nav > a:nth-child(23)"], 1234)
    ]
    assert replayer.materialize_probe_steps == (1,)
    assert replayer.skipped_hover_steps == ()  # наведение исполнено, а не пропущено


async def test_probe_silent_when_target_present(tmp_path: Path) -> None:
    """Матрица «цель присутствует сразу»: зонд не запускается вовсе — вызовов
    зонда нет, активаций нет, шаг исполняется прежним перебором (текст выигрывает
    первым); label-цели пред-проверкой зонда не охватываются."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "Кнопка"},
                    {"kind": "label", "value": "Подпись"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(parse_scenario(raw))

    assert gateway.actions == [("click", "text:Кнопка", "", DEFAULT_STEP_TIMEOUT_MS)]
    assert gateway.materialize_probes == []
    assert replayer.materialize_probe_steps == ()
    # Пред-проверка исполнена, но только по text/css целям шага.
    assert gateway.presence_checks == [["text:Кнопка", "css:#btn"]]


async def test_probe_exits_when_non_text_css_target_present(tmp_path: Path) -> None:
    """Патч ревью N2 (follow-up V-1): выход зонда — по ЛЮБОЙ цели шага, гвард
    запуска — только по text/css. label-кандидат присутствует с самого начала,
    text/css отсутствуют: пред-проверка их не находит, зонд получает полный
    список целей (завершается на присутствующем label), штатный перебор
    исполняет label первым кандидатом дословно прежнего порядка."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:ИИ-решения"})
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "label", "value": "Поле поиска"},
                    {"kind": "text", "value": "ИИ-решения"},
                ],
            )
        ]
    )

    replayer = Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
        materialize_probe_max_ms=555,
    )
    await replayer.run_iteration(parse_scenario(raw))

    # Гвард запуска — только text/css-подмножество шага...
    assert gateway.presence_checks == [["text:ИИ-решения"]]
    # ...а зонд получил ПОЛНЫЙ список целей (выход по любой из них).
    assert gateway.materialize_probes == [(["label:Поле поиска", "text:ИИ-решения"], 555)]
    # Штатный перебор исполнил присутствующий label-кандидат первым.
    assert gateway.actions == [("click", "label:Поле поиска", "", DEFAULT_STEP_TIMEOUT_MS)]


async def test_probe_cap_exhausted_keeps_normal_dispatch_and_abort(tmp_path: Path) -> None:
    """Матрица «цель отсутствует всегда»: зонд исчерпал кап (гейт не
    материализует) — штатный перебор с прежними таймаутами даёт прежний
    RunAborted с прежним перечнем кандидатов; активация при этом зафиксирована
    (γ-диагностика владельцу), дефолтный кап дошёл до гейта."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#btn"})
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )
    scenario = parse_scenario(raw)

    replayer = _replayer(gateway, tmp_path)
    with pytest.raises(RunAborted) as err:
        await replayer.run_iteration(scenario)

    assert "шаг 1" in str(err.value)
    assert "(click)" in str(err.value)
    assert "кандидаты: text='нет такого', css='#btn'" in str(err.value)
    assert gateway.actions == []
    assert gateway.materialize_probes == [
        (["text:нет такого", "css:#btn"], DEFAULT_MATERIALIZE_PROBE_MAX_MS)
    ]
    assert replayer.materialize_probe_steps == (1,)

    runner = BenchmarkRunner(_replayer(gateway, tmp_path), repeat=1, warmup=0, env_profile=_ENV_PROFILE)
    report = await runner.run(scenario)
    assert report.outcome is Outcome.FAILED


async def test_zero_probe_cap_disables_probe_entirely(tmp_path: Path) -> None:
    """Матрица «зонд выключен конфигом»: materialize_probe_max_ms=0 — прокрутки
    нет и пред-проверки нет, поведение дословно прежнее (RunAborted от перебора
    без единого касания зонда)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#btn"})
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )

    replayer = Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
        materialize_probe_max_ms=0,
    )
    with pytest.raises(RunAborted) as err:
        await replayer.run_iteration(parse_scenario(raw))

    assert "кандидаты: text='нет такого', css='#btn'" in str(err.value)
    assert gateway.presence_checks == []  # пред-проверка тоже не вызывается
    assert gateway.materialize_probes == []
    assert replayer.materialize_probe_steps == ()


# ---------------------------- позиционный кандидат и зонд (правка 2026-12-11)


async def test_probe_gate_ignores_positional_chain_candidate(tmp_path: Path) -> None:
    """Регрессия ИФТ 2026-12-11: присутствующий цепочный css-кандидат (чистая
    позиция в таблице/списке) не блокирует зонд материализации — гвард запуска
    судит только по не-позиционным text/css целям.

    Гейт-часть пина (presence_checks / materialize_probes) — суть F3 тикета 2.23
    и дословно прежняя. Исход перебора переехал тикетом 2.24: цепочка кандидата
    проходит сквозь data-контекст (table/tbody/tr/td), а семантическая цель
    провалилась — позиционный кандидат более не исполняется, шаг срывается на
    месте дрейфа (см. test_positional_data_context_candidate_is_rejected)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:cisco_anyconnect"})
    chain = "body > div > table > tbody > tr:nth-child(6) > td:nth-child(1) > a"
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "cisco_anyconnect"},
                    {"kind": "css", "value": chain},
                ],
            )
        ]
    )

    replayer = Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
        materialize_probe_max_ms=777,
    )
    with pytest.raises(RunAborted):
        await replayer.run_iteration(parse_scenario(raw))

    # гвард запуска — только text-цель; цепочный кандидат в проверке не участвует
    assert gateway.presence_checks == [["text:cisco_anyconnect"]]
    # зонд получил полный список целей (выход по любой — frozen V-1)
    assert gateway.materialize_probes == [(["text:cisco_anyconnect", f"css:{chain}"], 777)]
    assert replayer.materialize_probe_steps == (1,)
    # цель не материализовалась — позиционный кандидат в data-контексте отвергнут (2.24)
    assert gateway.actions == []


async def test_positional_data_context_candidate_is_rejected(tmp_path: Path) -> None:
    """Тикет 2.24: после провала семантической цели позиционный кандидат с
    якорем сквозь data-контекст не исполняется — шаг срывается RunAborted на
    месте дрейфа причиной этого класса, вместо продолжения замера на чужой
    сущности (правка 2.23 ограничивалась маркировкой в журнале)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:sber.softwares.cbsec.cisco_anyconnect"})
    chain = "body > div > table > tbody > tr:nth-child(6) > td:nth-child(1) > a"
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "sber.softwares.cbsec.cisco_anyconnect"},
                    {"kind": "css", "value": chain},
                ],
            )
        ]
    )
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        replayer = Replayer(
            gateway,
            f"file://{tmp_path}",
            step_delay_ms=0,
            materialize_probe_max_ms=0,
        )
        with pytest.raises(RunAborted, match="data-контексте"):
            await replayer.run_iteration(parse_scenario(raw))
    finally:
        diaglog.close_diag_log()

    # позиционный кандидат не исполнен: прогон не ушёл на чужую сущность
    assert gateway.actions == []
    log_text = journal.read_text(encoding="utf-8")
    assert "data-контексте (таблица/список) отвергнут" in log_text
    # AC3: маркировка F2 пишется только для исполненного css-кандидата —
    # на ветке отказа её строки («вместо неё исполнен кандидат») нет
    assert "вместо неё исполнен кандидат" not in log_text


async def test_non_data_context_chain_still_executes_after_semantic_miss(
    tmp_path: Path,
) -> None:
    """Тикет 2.24, граница AC2: якорь вне data-контекста (навигация, формы)
    сохраняет поведение правки 2.23 — позиционный кандидат исполняется после
    провала семантической цели и маркируется в журнале (спасательный кейс
    «значение поля изменилось, css-путь — тот же элемент»)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:ИИ-решения"})
    chain = "body > div > nav > a:nth-child(23)"
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "ИИ-решения"},
                    {"kind": "css", "value": chain},
                ],
            )
        ]
    )

    replayer = Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
        materialize_probe_max_ms=0,
    )
    await replayer.run_iteration(parse_scenario(raw))

    assert gateway.actions == [("click", f"css:{chain}", "", DEFAULT_STEP_TIMEOUT_MS)]


async def test_substitution_marked_when_css_executes_after_semantic_miss(tmp_path: Path) -> None:
    """Правка 2026-12-11: css-кандидат, исполненный после TargetNotFound
    семантической цели того же шага, помечается в диагножурнале строкой
    «возможна подмена сущности» (регрессия ИФТ: позиционный кандидат строки
    таблицы вёл к чужой сущности без следов в диагностике). Зонд выключен
    капом — тест только о маркировке; контракт отчёта (report_version 2)
    не меняется."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:ИИ-решения"})
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "ИИ-решения"},
                    {"kind": "css", "value": "nav > a:nth-child(23)"},
                ],
            )
        ]
    )
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        replayer = Replayer(
            gateway,
            f"file://{tmp_path}",
            step_delay_ms=0,
            materialize_probe_max_ms=0,
        )
        await replayer.run_iteration(parse_scenario(raw))
    finally:
        diaglog.close_diag_log()

    assert gateway.actions == [
        ("click", "css:nav > a:nth-child(23)", "", DEFAULT_STEP_TIMEOUT_MS)
    ]
    assert "возможна подмена сущности" in journal.read_text(encoding="utf-8")


async def test_no_substitution_mark_when_semantic_target_executes(tmp_path: Path) -> None:
    """Правка 2026-12-11: семантическая цель присутствует — метки подмены нет;
    штатный перебор и журнал без добавок (метка — только после провала
    семантической цели того же шага)."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "ИИ-решения"},
                    {"kind": "css", "value": "nav > a:nth-child(23)"},
                ],
            )
        ]
    )
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        replayer = Replayer(
            gateway,
            f"file://{tmp_path}",
            step_delay_ms=0,
            materialize_probe_max_ms=777,
        )
        await replayer.run_iteration(parse_scenario(raw))
    finally:
        diaglog.close_diag_log()

    assert gateway.actions == [("click", "text:ИИ-решения", "", DEFAULT_STEP_TIMEOUT_MS)]
    assert gateway.materialize_probes == []  # text присутствовал — зонд не нужен
    assert "возможна подмена сущности" not in journal.read_text(encoding="utf-8")


async def test_hover_probe_exhausted_still_skips_best_effort(tmp_path: Path) -> None:
    """Матрица «hover с отсутствующей целью»: зонд не нашёл цель — прежняя
    best-effort skip-ветка 2.13 дословно (прогон завершается, номер шага в
    skipped_hover_steps); активация зонда зафиксирована."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#btn"})
    raw = _raw(
        [
            _step(
                "hover",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#btn"},
                ],
            )
        ]
    )

    replayer = _replayer(gateway, tmp_path)
    await replayer.run_iteration(parse_scenario(raw))

    assert gateway.actions == []  # наведение не исполнено
    assert replayer.skipped_hover_steps == (1,)  # skip как раньше
    assert replayer.materialize_probe_steps == (1,)  # зонд был, но не спас
    assert gateway.materialize_probes != []


async def test_navigate_scroll_type_steps_are_not_probed(tmp_path: Path) -> None:
    """Never follow-up V-1: navigate/scroll/type шаги зондом не применяются —
    ни пред-проверок, ни прокрутки; type с отсутствующими целями срывается
    fail-fast как прежде (мутирующий ввод), keypress/scroll исполняются."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    (tmp_path / "a.html").write_text("<html><body>a</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"text:нет такого", "css:#field"})
    raw = _raw(
        [
            _step("navigate", value="/a.html"),
            _step("scroll", coords={"x": 0, "y": 600}),
            _step("keypress", key="Enter"),
            _step(
                "type",
                targets=[
                    {"kind": "text", "value": "нет такого"},
                    {"kind": "css", "value": "#field"},
                ],
                value="текст",
            ),
        ]
    )

    replayer = Replayer(
        gateway,
        f"file://{tmp_path}",
        step_delay_ms=0,
        materialize_probe_max_ms=1234,
    )
    with pytest.raises(RunAborted) as err:
        await replayer.run_iteration(parse_scenario(raw))

    assert "шаг 4" in str(err.value)
    assert "(type)" in str(err.value)
    assert gateway.scrolls == [(0, 600)]
    assert gateway.keys_pressed == ["Enter"]
    assert gateway.presence_checks == []  # ни одного касания зонда за прогон
    assert gateway.materialize_probes == []
    assert replayer.materialize_probe_steps == ()


async def test_step_without_text_css_targets_is_not_probed(tmp_path: Path) -> None:
    """Шаг с целью иного вида (label-only): text/css целей нет — пред-проверке
    не по чему судить об отсутствии, зонд не запускается; исчерпание — прежний
    отказ перебора."""

    (tmp_path / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    gateway = FakeGateway(tmp_path)
    gateway.missing_targets = frozenset({"label:Логин"})
    raw = _raw([_step("click", targets=[{"kind": "label", "value": "Логин"}])])

    replayer = _replayer(gateway, tmp_path)
    with pytest.raises(RunAborted) as err:
        await replayer.run_iteration(parse_scenario(raw))

    assert "кандидаты: label='Логин'" in str(err.value)
    assert gateway.presence_checks == []
    assert gateway.materialize_probes == []
    assert replayer.materialize_probe_steps == ()


# ------------------------------------------------- интеграция с системным Chrome

_DEMO_PAGE: Final[str] = """<!doctype html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0; height:2500px; font-family: sans-serif;">
  <div style="width:130px;">
    <button id="btn" style="display:block; margin:8px;">Нажми</button>
    <input id="field" style="display:block; margin:8px;" placeholder="поле ввода">
    <select id="sel" data-testid="sel" style="display:block; margin:8px;">
      <option value="opt1">Один</option>
      <option value="opt2">Два</option>
    </select>
    <div id="hover" style="width:100px; height:24px; margin:8px;">зона</div>
  </div>
  <div id="log" style="position:fixed; top:4px; right:4px;"></div>
  <script>
    const log = [];
    function mark(tag) {
      log.push(tag);
      document.getElementById('log').textContent = log.join('|');
    }
    document.getElementById('btn').addEventListener('click', () => mark('clicked'));
    document.getElementById('sel').addEventListener(
      'change', e => mark('changed:' + e.target.value));
    document.getElementById('hover').addEventListener('mouseenter', () => mark('hovered'));
    document.addEventListener('keydown', e => mark('key:' + e.key));
    // Клик по кнопке тоже порождает document-level mousedown/mouseup — такие
    // события журналу перебора шагов не нужны, помечаем только перенос координат.
    function markMouse(tag, e) {
      if (e.target.id === 'btn') return;
      mark(tag + '@' + Math.round(e.pageX) + ',' + Math.round(e.pageY));
    }
    document.addEventListener('mousedown', e => markMouse('mousedown', e));
    document.addEventListener('mouseup', e => markMouse('mouseup', e));
  </script>
</body>
</html>
"""


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def chrome_site(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[tuple[BrowserSession, Path]]:
    """Headless системный Chrome против локальной HTML-фикстуры; без Chrome — skip."""

    root = tmp_path_factory.mktemp("demo-site")
    (root / "index.html").write_text(_DEMO_PAGE, encoding="utf-8")
    (root / "lazy-nav.html").write_text(_LAZY_NAV_PAGE, encoding="utf-8")
    session = BrowserSession(f"file://{root}/index.html", headless=True)
    try:
        await session.open(viewport=Viewport(width=1280, height=800))
    except SessionError as exc:
        await session.close()  # драйвер мог уже стартовать: не оставляем его до конца процесса
        pytest.skip(f"системный Chrome недоступен: {exc}")
    # Вход подтверждается программно: гейт обходит input() (Design Notes истории).
    session.confirm_login()
    yield session, root
    await session.close()


def _chrome_replayer(session: BrowserSession, root: Path) -> Replayer:
    return Replayer(session, f"file://{root}", step_delay_ms=0)


async def _evaluate(session: BrowserSession, expression: str) -> object:
    page = session._page  # доступ к грани страницы из теста; публичного ацессора нет
    assert page is not None
    return await page.evaluate(expression)


async def test_full_scenario_executes_all_types_on_chrome(
    chrome_site: tuple[BrowserSession, Path],
) -> None:
    session, root = chrome_site
    raw = _raw(
        [
            _step("navigate", value="/index.html"),
            _step("click", targets=[{"kind": "css", "value": "#btn"}]),
            _step("type", targets=[{"kind": "css", "value": "#field"}], value=MASKED_VALUE),
            _step("keypress", key="Enter"),
            _step(
                "select_option",
                targets=[{"kind": "test-id", "value": "sel"}],
                value="opt2",
            ),
            _step("hover", targets=[{"kind": "text", "value": "зона"}]),
            _step(
                "drag_and_drop",
                coords={"from_x": 150, "from_y": 150, "to_x": 350, "to_y": 400},
            ),
            _step("scroll", coords={"x": 0, "y": 600}),
            _step(
                "drag_and_drop",
                coords={"from_x": 300, "from_y": 650, "to_x": 450, "to_y": 700},
            ),
        ]
    )
    scenario = parse_scenario(raw)

    await _chrome_replayer(session, root).run_iteration(scenario)

    # Клик изменил состояние страницы; маска введена дословно; опция выбрана.
    assert await _evaluate(session, "() => document.getElementById('field').value") == MASKED_VALUE
    assert await _evaluate(session, "() => document.getElementById('sel').value") == "opt2"
    assert await _evaluate(session, "() => window.scrollY") == 600
    log = await _evaluate(session, "() => document.getElementById('log').textContent")
    assert isinstance(log, str)
    # Второй перенос идёт после прокрутки и журнализуется page-координатами —
    # подтверждение перевода page → viewport на реальном браузере.
    assert log.split("|") == [
        "clicked",
        "key:Enter",
        "changed:opt2",
        "hovered",
        "mousedown@150,150",
        "mouseup@350,400",
        "mousedown@300,650",
        "mouseup@450,700",
    ]


async def test_chrome_uses_first_available_target_by_array_order(
    chrome_site: tuple[BrowserSession, Path],
) -> None:
    session, root = chrome_site
    raw = _raw(
        [
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "такого текста на странице нет"},
                    {"kind": "css", "value": "#btn"},
                ],
            ),
        ]
    )
    scenario = parse_scenario(raw)

    await _chrome_replayer(session, root).run_iteration(scenario)

    log = await _evaluate(session, "() => document.getElementById('log').textContent")
    assert isinstance(log, str)
    assert "clicked" in log.split("|")


async def test_chrome_exhausted_targets_fail_fast(
    chrome_site: tuple[BrowserSession, Path],
) -> None:
    session, root = chrome_site
    raw = _raw([_step("click", targets=[{"kind": "css", "value": "#missing"}])])
    scenario = parse_scenario(raw)

    with pytest.raises(RunAborted) as err:
        await _chrome_replayer(session, root).run_iteration(scenario)
    assert "шаг 1" in str(err.value)

    runner = BenchmarkRunner(_chrome_replayer(session, root), repeat=1, warmup=0, env_profile=_ENV_PROFILE)
    report = await runner.run(scenario)
    assert report.outcome is Outcome.FAILED


# ------------------------ зонд материализации на живом Chrome (follow-up V-1)

_LAZY_NAV_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <div id="log" style="position:fixed; top:4px; right:4px;"></div>
  <nav id="rail" style="width:220px; height:300px; overflow-y:auto; border:1px solid #888;">
    <div id="spacer" style="height:1600px;"></div>
  </nav>
  <script>
    const rail = document.getElementById('rail');
    const log = [];
    function mark(tag) {
      log.push(tag);
      document.getElementById('log').textContent = log.join('|');
    }
    // Ленивая материализация пунктов навигации (класс γ follow-up V-1):
    // контейнер рендерит пункты только по событию scroll контейнера; без
    // прокрутки пунктов в DOM нет вовсе, и Playwright их не материализует.
    let materialized = false;
    rail.addEventListener('scroll', () => {
      if (materialized) { return; }
      materialized = true;
      for (let i = 1; i <= 30; i++) {
        const item = document.createElement('button');
        item.className = 'nav-item';
        item.textContent = 'Пункт ' + i;
        item.style.display = 'block';
        item.style.height = '40px';
        item.addEventListener('click', () => mark('clicked:' + item.textContent));
        rail.appendChild(item);
      }
    });
  </script>
</body>
</html>
"""


async def test_chrome_probe_materializes_lazy_nav_item_below_fold(
    chrome_site: tuple[BrowserSession, Path],
) -> None:
    """Живое подтверждение механики зонда (follow-up V-1): пункт «Пункт 25»
    ниже фолда лениво рендерится контейнером по его scroll-событию — пред-
    проверка не находит ни одной цели, зонд прокручивает внутренний контейнер
    (окно не трогается), цель появляется, штатный перебор исполняет клик; окно
    остаётся непрокрученным, navigate-шаг зондом не затронут."""

    session, root = chrome_site
    raw = _raw(
        [
            _step("navigate", value="/lazy-nav.html"),
            _step(
                "click",
                targets=[
                    {"kind": "text", "value": "Пункт 25"},
                    {"kind": "css", "value": "#rail > button:nth-of-type(25)"},
                ],
            ),
        ]
    )
    scenario = parse_scenario(raw)

    replayer = _chrome_replayer(session, root)
    await replayer.run_iteration(scenario)

    # Клик по материализованному пункту исполнен штатным перебором (первый кандидат).
    log = await _evaluate(session, "() => document.getElementById('log').textContent")
    assert isinstance(log, str)
    assert log.split("|") == ["clicked:Пункт 25"]
    # Пункты появились в контейнере именно от его прокрутки зондом...
    count = await _evaluate(session, "() => document.querySelectorAll('#rail > .nav-item').length")
    assert count == 30
    # ...а окно зонда не прокручивалось (Never follow-up V-1).
    assert await _evaluate(session, "() => window.scrollY") == 0
    # Активация зонда — на шаге клика; navigate-шаг зондом не затронут.
    assert replayer.materialize_probe_steps == (2,)


_SAME_CELL_COVER_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"><style>
  body { margin: 0; }
  #spacer { height: 520px; }
  #cell { position: sticky; top: 10px; margin-left: 20px; width: 240px; height: 100px;
          border: 1px solid #888; background: #fff; z-index: 1; }
  #target-inside { position: absolute; left: 20px; top: 20px; width: 200px; height: 60px;
                   background: #eef; }
  #cover-inside { position: absolute; left: 0; top: 0; width: 240px; height: 100px; }
  #outside { margin-left: 400px; margin-top: 40px; width: 200px; height: 60px; background: #fee; }
  #banner { position: fixed; left: 380px; top: 600px; width: 240px; height: 160px;
            background: rgba(0, 0, 255, .2); z-index: 2; }
  #tail { height: 2000px; }
</style></head>
<body>
  <div id="spacer"></div>
  <div class="cell_editable" id="cell">
    <div id="target-inside">имя</div>
    <div id="cover-inside"></div>
  </div>
  <div id="outside">вне ячейки</div>
  <div id="banner"></div>
  <div id="tail"></div>
</body>
</html>
"""


async def test_chrome_scroll_probe_ignores_cover_inside_same_editable_cell(
    chrome_site: tuple[BrowserSession, Path],
) -> None:
    """Живой Chrome: внутренний слой той же закреплённой .cell_editable не
    повод прокручивать страницу (source покрытия и цели — одна ячейка), а
    чужое sticky/fixed-покрытие вне ячейки по-прежнему прокручивает цель."""

    session, root = chrome_site
    (root / "same-cell-cover.html").write_text(_SAME_CELL_COVER_PAGE, encoding="utf-8")
    await session.goto(f"file://{root}/same-cell-cover.html")
    page = session._page
    assert page is not None

    assert await _scroll_if_covered(page.locator("#target-inside")) is False
    assert await page.evaluate("() => window.scrollY") == 0

    assert await _scroll_if_covered(page.locator("#outside")) is True
    assert await page.evaluate("() => window.scrollY") != 0
