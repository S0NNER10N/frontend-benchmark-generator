"""Чистый сборщик записи: факты → шаги, build_scenario (AD-4/AD-5/AD-6).

Юниты без браузера: классификация transition по наблюдаемому исходу (spa-факт,
маркер epoch_end, скачок эпохи), упорядоченный targets[] — решённый порядок
follow-up D-1/D-2, D-2(vi) и D-1(4) для клика/наведения (test-id → уникальные
части конкатената → text при ≤ 1
совпадении → его стабилизированный префикс → label → css → демотированный
text → префикс рядом с ним → css-путь),
планы поля и select (поле test-id → label → placeholder → css; select —
test-id → label → css; dedup пар (kind, value);
осмотр SUT 2026-11-21), пропуск кликов/select'ов/hover'ов без единого
кандидата, коалесинг периодов фокуса в
шаги type и управляющие клавиши Enter/Escape/Tab в keypress, pointer-линия —
SELECT_OPTION/HOVER/SCROLL/DRAG_AND_DROP, включая серии исходных wheel-событий,
правилом значимости наведения перед кликом и владельцами поглощения границы,
свежие уникальные UUIDv4, канон сериализации.
"""

from __future__ import annotations

import json
import uuid

import pytest

from fbg.core.recorder import (
    _HOVER_STOP_MS,
    CollectionResult,
    RecorderError,
    _stable_text_prefix,
    _targets_of,
    build_scenario,
    collect_result,
    collect_steps,
)
from fbg.models.scenario import (
    MASKED_VALUE,
    Coords,
    DragCoords,
    SaveEvent,
    Step,
    StepType,
    Target,
    TargetKind,
    Transition,
    Viewport,
    WheelCoords,
    WheelEvent,
    parse_scenario,
    serialize_scenario,
)

# Фабрики форм фактов записи — общие с test_cli_record (tests/recorder_facts).
from .recorder_facts import (
    _click_fact,
    _dialog_result_fact,
    _double_click_fact,
    _drag_fact,
    _editor_state_fact,
    _field_end_fact,
    _field_focus_fact,
    _field_input_fact,
    _hover_fact,
    _key_fact,
    _scroll_fact,
    _select_fact,
    _wheel_fact,
)


def test_empty_facts_collect_no_steps() -> None:
    assert collect_steps([]) == ()


def test_ready_markers_set_action_durations_and_scenario_total() -> None:
    facts = [
        _click_fact(t=100),
        {"type": "ready", "t": 250},
        _click_fact(t=300, test_id="second", text=None),
        {"type": "ready", "t": 500},
    ]

    steps = collect_steps(facts)
    scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)

    assert [step.duration_ms for step in steps] == [150.0, 200.0]
    assert scenario.duration_ms == 350.0


def test_full_navigation_duration_uses_new_document_readiness() -> None:
    steps = collect_steps(
        [
            _click_fact(t=100),
            {"type": "ready", "t": 150},
            {"type": "doc_start", "epoch": 2, "path": "/next", "t": 200},
            {"type": "ready", "t": 500},
        ]
    )

    assert len(steps) == 1
    assert steps[0].transition is Transition.FULL
    assert steps[0].duration_ms == 400.0


def test_wheel_duration_starts_at_first_event_and_ends_when_ready() -> None:
    steps = collect_steps(
        [
            _wheel_fact(t=100, test_id="diagram"),
            _wheel_fact(t=250, test_id="diagram"),
            {"type": "ready", "t": 600},
        ]
    )

    assert len(steps) == 1
    assert steps[0].duration_ms == 500.0


def test_single_click_is_step_with_text_target_and_none_transition() -> None:
    steps = collect_steps([_click_fact()])
    assert len(steps) == 1
    step = steps[0]
    assert step.type is StepType.CLICK
    assert step.transition is Transition.NONE  # исхода не наблюдалось
    assert step.targets[0].kind is TargetKind.TEXT
    assert step.targets[0].value == "Кнопка"


def test_click_targets_ordered_test_id_text_label_css() -> None:
    """Матрица «Несколько семантик»: targets[] упорядочен планом
    test-id → text → label → css; каждая валидная семантика — своя цель,
    css замыкает при наличии классов."""

    (step,) = collect_steps(
        [
            _click_fact(
                test_id="submit",
                label="Отправить",
                text="Отправить форму",
                css="button.primary",
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEST_ID, "submit"),
        Target(TargetKind.TEXT, "Отправить форму"),
        Target(TargetKind.LABEL, "Отправить"),
        Target(TargetKind.CSS, "button.primary"),
    )


def test_text_ranks_above_label_and_label_only_without_text() -> None:
    """Порядок text → label зафиксирован осмотром SUT: предковые aria-label
    висят на контейнерах и не должны опережать текст элемента; при пустом
    тексте (иконочная кнопка, Матрица «Иконочная кнопка») подпись остаётся
    опознаваемой целью перед css-рубежом."""

    (step,) = collect_steps([_click_fact(label="Отправить", text="Отправить форму")])
    assert step.targets == (
        Target(TargetKind.TEXT, "Отправить форму"),
        Target(TargetKind.LABEL, "Отправить"),
    )
    (icon_button,) = collect_steps(
        [_click_fact(text=None, label="Добавить", css="svg.icon-plus")]
    )
    assert icon_button.targets == (
        Target(TargetKind.LABEL, "Добавить"),
        Target(TargetKind.CSS, "svg.icon-plus"),
    )


def test_container_label_not_recorded_when_text_present() -> None:
    """Матрица «Оверскоп подписи»: клик по пункту внутри nav[aria-label="Меню"]
    — дескриптор страницы ставит label только при пустом тексте, поэтому
    метки контейнера в targets[] нет: пункт опознан текстом с css-хвостом."""

    (step,) = collect_steps([_click_fact(text="Пункт меню", css="a.dh-menu__item")])
    assert step.targets == (
        Target(TargetKind.TEXT, "Пункт меню"),
        Target(TargetKind.CSS, "a.dh-menu__item"),
    )
    assert not any(target.kind is TargetKind.LABEL for target in step.targets)


def test_css_only_click_records_step() -> None:
    """Матрица «Только классы»: span.dh-nav__toggle без текста/атрибутов
    впервые записывается css-целью — шаг реплеится locator(css).click."""

    (step,) = collect_steps(
        [_click_fact(test_id=None, label=None, text=None, css="span.dh-nav__toggle")]
    )
    assert step.type is StepType.CLICK
    assert step.targets == (Target(TargetKind.CSS, "span.dh-nav__toggle"),)
    assert step.transition is Transition.NONE


def test_targets_dedup_by_kind_value_pair() -> None:
    """Матрица «Дубликаты кандидатов»: одинаковые пары (kind, value) пишутся
    однократно — первая по плану; равное значение другого вида не склеивается.
    Реальные планы вид-ключей коллизий kinds не дают — dedup страхует инвариант
    схемы v1."""

    plan = (
        ("test_id", TargetKind.TEST_ID),
        ("label", TargetKind.LABEL),
        ("extra", TargetKind.TEST_ID),
    )
    fact: dict[str, object] = {"test_id": "same", "label": "same", "extra": "same"}
    assert _targets_of(fact, plan) == (
        Target(TargetKind.TEST_ID, "same"),
        Target(TargetKind.LABEL, "same"),
    )
    # Равные значения разных видов остаются двумя целями (план клика).
    (step,) = collect_steps([_click_fact(text="Отправить", label="Отправить")])
    assert len(step.targets) == 2


def test_click_text_target_stays_first_for_single_match() -> None:
    """Решённый порядок D-1: счётчик страницы ≤ 1 — полный text ведёт targets[]
    как раньше (поведение для уникального текста не задето)."""

    (step,) = collect_steps([_click_fact(text="Уникальная кнопка", text_matches=1)])
    assert step.targets == (Target(TargetKind.TEXT, "Уникальная кнопка"),)


def test_unique_text_tail_puts_prefix_immediately_after_text() -> None:
    """Первичный запасной рубеж D-2(vi): при уникальном на странице text с
    летучим статусным хвостом стабилизированный префикс встаёт сразу за полным
    text — до label/css (перебор деградирует к содержательному тексту раньше
    структурных кандидатов; карточки данных с тех-id и значками — срыв №11,
    шаг 7). Хвостовой пробел после среза сохраняется Notrim'ом по плану; lax-
    матч get_by_text нормализует пробелы иглы, так что при нескольких
    совпадениях защиту даёт StrictAmbiguity и перебор, а не граница слова."""

    (step,) = collect_steps(
        [
            _click_fact(
                label="Оценки Архитектуры",
                text="2gis.2026_2 ✅",
                css="a.dh-nav__item",
                css_path="body > div:nth-child(1) > div > div > nav > a:nth-child(7)",
                text_matches=1,
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEXT, "2gis.2026_2 ✅"),
        Target(TargetKind.TEXT, "2gis.2026_2 "),
        Target(TargetKind.LABEL, "Оценки Архитектуры"),
        Target(TargetKind.CSS, "a.dh-nav__item"),
        Target(
            TargetKind.CSS,
            "body > div:nth-child(1) > div > div > nav > a:nth-child(7)",
        ),
    )


def test_unique_text_without_tail_keeps_previous_order() -> None:
    """Дополнение D-2(vi): без декоративного хвоста префикса нет — прежний
    порядок уникальной ветви (text → label → css → css-путь) дословно."""

    (step,) = collect_steps(
        [
            _click_fact(
                label="Оценки Архитектуры",
                text="Оценки Архитектуры",
                css="a.dh-nav__item",
                css_path="body > div:nth-child(1) > div > div > nav > a:nth-child(3)",
                text_matches=1,
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEXT, "Оценки Архитектуры"),
        Target(TargetKind.LABEL, "Оценки Архитектуры"),
        Target(TargetKind.CSS, "a.dh-nav__item"),
        Target(
            TargetKind.CSS,
            "body > div:nth-child(1) > div > div > nav > a:nth-child(3)",
        ),
    )


def test_nonunique_text_demoted_below_semantic_and_css() -> None:
    """Матрица «Неуникальный текст» (D-1): text_matches ≥ 2 — полный text
    уступает место label и css (строгий режим Playwright при реплее дал бы
    strict mode violation на дублях), но цели не лишается вовсе."""

    (step,) = collect_steps(
        [
            _click_fact(
                label="Отправить",
                text="Кнопка",
                css="button.dh-primary",
                text_matches=2,
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.LABEL, "Отправить"),
        Target(TargetKind.CSS, "button.dh-primary"),
        Target(TargetKind.TEXT, "Кнопка"),
    )


def test_missing_or_none_text_matches_means_unique() -> None:
    """Старая форма фактов без счётчика (и факты с None) трактуется как
    единственное совпадение: прежний состав целей сохраняется."""

    (step,) = collect_steps([_click_fact(text="Кнопка")])  # text_matches=None в базе
    assert step.targets == (Target(TargetKind.TEXT, "Кнопка"),)
    fact = _click_fact(text="Кнопка")
    del fact["text_matches"]  # сегменты прошлых историй без ключа вовсе
    (step,) = collect_steps([fact])
    assert step.targets == (Target(TargetKind.TEXT, "Кнопка"),)


def test_zero_and_non_integer_matches_are_treated_as_unique() -> None:
    """Счётчик 0 (страница не нашла совпадений) и нецелое значение (битый факт
    со строкой вместо числа) демотацию не включают: text остаётся первой целью
    — решающий порог «неуникально» начинается с 2."""

    (zero,) = collect_steps([_click_fact(text="Кнопка", text_matches=0)])
    assert zero.targets[0] == Target(TargetKind.TEXT, "Кнопка")
    (string,) = collect_steps([_click_fact(text="Кнопка", text_matches="2")])
    assert string.targets[0] == Target(TargetKind.TEXT, "Кнопка")


def test_classless_click_survives_by_css_path_only() -> None:
    """Матрица «Classless-соседи» (D-1): элемент без семантики и классов, чей
    текст неуникален, опознаётся структурным css-путём — цель замыкает
    targets[], реплей ведёт locator(css_path).click к нужному соседу."""

    (step,) = collect_steps(
        [
            _click_fact(
                text="Дубль",
                css=None,
                css_path="body > div:nth-child(3) > span",
                text_matches=2,
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEXT, "Дубль"),
        Target(TargetKind.CSS, "body > div:nth-child(3) > span"),
    )


def test_click_solved_order_with_every_disambiguator() -> None:
    """Полный решённый порядок D-1/D-2 со всеми ключами факта: test-id →
    label → css → полный text → стабилизированный префикс → css-путь; префикс
    срезает хвостовые декоративные символы («Готово ✅»: хвост S-категорий,
    пробел-разделитель категории Zs остаётся)."""

    (step,) = collect_steps(
        [
            _click_fact(
                test_id="submit",
                label="Отправить",
                text="Готово ✅",
                css="button.primary",
                css_path="body > button:nth-child(1)",
                text_matches=2,
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEST_ID, "submit"),
        Target(TargetKind.LABEL, "Отправить"),
        Target(TargetKind.CSS, "button.primary"),
        Target(TargetKind.TEXT, "Готово ✅"),
        Target(TargetKind.TEXT, "Готово "),
        Target(TargetKind.CSS, "body > button:nth-child(1)"),
    )


# ---------------------------------------------- части конкатената (follow-up D-1(4))


def test_click_text_parts_precede_full_text_when_unique() -> None:
    """Матрица D-1(4) «Строка из ≥2 текстовых узлов»: факт клика по строке
    switcher несёт text_parts (дети «имя» + «алиас», обе части уникальны на
    странице) — part-кандидаты встают перед полным text-конкатенатом, полный
    text сохраняется ниже всегда (совместимость и запасной рубеж); прежние
    кандидаты своих позиций не сдвигают, дедуп пар общий."""

    (step,) = collect_steps(
        [
            _click_fact(
                label="Смена ДЗО",
                text="Звук sber.company.sber-zvuk",
                css="button.arch-switcher-menu__row",
                css_path="body > div:nth-child(4) > button:nth-child(20)",
                text_matches=1,
                text_parts=[
                    {"value": "Звук", "matches": 1},
                    {"value": "sber.company.sber-zvuk", "matches": 1},
                ],
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEXT, "Звук"),
        Target(TargetKind.TEXT, "sber.company.sber-zvuk"),
        Target(TargetKind.TEXT, "Звук sber.company.sber-zvuk"),
        Target(TargetKind.LABEL, "Смена ДЗО"),
        Target(TargetKind.CSS, "button.arch-switcher-menu__row"),
        Target(TargetKind.CSS, "body > div:nth-child(4) > button:nth-child(20)"),
    )


def test_click_without_text_parts_keeps_previous_candidates() -> None:
    """Матрица D-1(4) «Единственный текстовый узел»: частей меньше двух —
    страница пишет text_parts=None либо ключа нет вовсе (старые сегменты);
    сборщик даёт прежний состав кандидатов дословно — вставка только
    добавляет."""

    base: dict[str, object] = {
        "label": "Оценки Архитектуры",
        "text": "Оценки Архитектуры",
        "css": "a.dh-nav__item",
        "css_path": "body > div:nth-child(1) > nav > a:nth-child(3)",
        "text_matches": 1,
    }
    expected = (
        Target(TargetKind.TEXT, "Оценки Архитектуры"),
        Target(TargetKind.LABEL, "Оценки Архитектуры"),
        Target(TargetKind.CSS, "a.dh-nav__item"),
        Target(TargetKind.CSS, "body > div:nth-child(1) > nav > a:nth-child(3)"),
    )
    (without_key,) = collect_steps([_click_fact(**base)])
    assert without_key.targets == expected  # у фабрики поля text_parts нет
    (with_none,) = collect_steps([_click_fact(text_parts=None, **base)])
    assert with_none.targets == expected
    (empty,) = collect_steps([_click_fact(text_parts=[], **base)])
    assert empty.targets == expected


def test_nonunique_text_part_is_not_written() -> None:
    """Матрица D-1(4) «Неуникальная часть»: часть с двумя и больше
    совпадениями текста на странице кандидатом не пишется вовсе (решение
    владельца 2026-11-23); уникальная часть пишется; полный text ведёт себя
    как прежде — демотация по его собственному счётчику не задета."""

    (step,) = collect_steps(
        [
            _click_fact(
                label="Отправить",
                text="Кнопка",
                css="button.dh-primary",
                text_matches=2,
                text_parts=[
                    {"value": "Кнопка", "matches": 2},
                    {"value": "Иконка", "matches": 1},
                ],
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEXT, "Иконка"),
        Target(TargetKind.LABEL, "Отправить"),
        Target(TargetKind.CSS, "button.dh-primary"),
        Target(TargetKind.TEXT, "Кнопка"),
    )


def test_text_part_equal_to_existing_candidate_is_deduped() -> None:
    """Матрица D-1(4) «Часть равна полному text/префиксу»: дедуп пар
    (kind, value) общий — дубль второй цели не даёт; полный text-конкатенат в
    перечне перебора остаётся (его пара уже записана частью)."""

    (equal_text,) = collect_steps(
        [
            _click_fact(
                text="Оценки Архитектуры",
                text_matches=1,
                text_parts=[{"value": "Оценки Архитектуры", "matches": 1}],
            )
        ]
    )
    assert [(target.kind, target.value) for target in equal_text.targets] == [
        (TargetKind.TEXT, "Оценки Архитектуры")
    ]
    (equal_prefix,) = collect_steps(
        [
            _click_fact(
                text="Готово ✅",
                text_matches=1,
                text_parts=[{"value": "Готово ", "matches": 1}],
            )
        ]
    )
    assert [(target.kind, target.value) for target in equal_prefix.targets] == [
        (TargetKind.TEXT, "Готово "),
        (TargetKind.TEXT, "Готово ✅"),
    ]


def test_broken_text_parts_are_ignored_silently() -> None:
    """Матрица D-1(4) «Старые сегменты / битое поле»: text_parts не список,
    запись не словарь, value пустое или не строка, matches ни целое (bool не
    считается), ни None — молча пропадают; валидные соседи по списку и
    остальные факты потока не затронуты; счётчик None трактуется как
    единственное совпадение."""

    base: dict[str, object] = {"text": "Кнопка", "text_matches": 1}
    expected = (Target(TargetKind.TEXT, "Кнопка"),)
    for broken in (
        "не-список",
        42,
        {"value": "Кнопка", "matches": 1},  # словарь вместо списка записей
        [["Кнопка"]],  # вложенный список вместо словаря
        [{"value": 42, "matches": 1}],  # value не строка
        [{"value": "", "matches": 1}],  # пустое value
        [{"value": "Кнопка", "matches": "2"}],  # matches не целое
        [{"value": "Кнопка", "matches": True}],  # bool не считается int'ом
    ):
        (step,) = collect_steps([_click_fact(text_parts=broken, **base)])
        assert step.targets == expected, f"битая форма дала кандидата: {broken!r}"
    (mixed,) = collect_steps(
        [
            _click_fact(
                text_parts=[
                    "мусор",
                    {"value": "Хвост", "matches": None},
                    {"value": "Кнопка", "matches": 1},
                ],
                **base,
            )
        ]
    )
    assert mixed.targets == (
        Target(TargetKind.TEXT, "Хвост"),
        Target(TargetKind.TEXT, "Кнопка"),
    )


def test_field_and_select_facts_do_not_collect_parts() -> None:
    """Матрица D-1(4) «Поле ввода / select»: field/select факты дают цели по
    прежним планам атрибутов поля — ключ text_parts в их потоке инертен
    (текст поля не собирается принципиально; частей у полей страница не
    собирает вовсе)."""

    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="login", text_parts=[{"value": "Логин", "matches": 1}]),
        _field_input_fact("админ", text_parts=[{"value": "Логин", "matches": 1}]),
        _field_end_fact(),
        _select_fact(test_id="city", text_parts=[{"value": "Город", "matches": 1}]),
    ]
    steps = collect_steps(facts)
    assert [(step.type.value, step.targets) for step in steps] == [
        ("type", (Target(TargetKind.TEST_ID, "login"),)),
        ("select_option", (Target(TargetKind.TEST_ID, "city"),)),
    ]


def test_text_parts_cap_four_first_in_dom_order() -> None:
    """Матрица D-1(4) «>4 детей-текстов»: кап четырёх частей — первые в
    порядке DOM (порядке списка); лишние кандидатов не дают, полный text и
    прочие кандидаты идут прежним порядком."""

    long_line = "one two three four five six"
    (step,) = collect_steps(
        [
            _click_fact(
                text=long_line,
                text_matches=1,
                text_parts=[
                    {"value": "one", "matches": 1},
                    {"value": "two", "matches": 1},
                    {"value": "three", "matches": 1},
                    {"value": "four", "matches": 1},
                    {"value": "five", "matches": 1},
                    {"value": "six", "matches": 1},
                ],
            )
        ]
    )
    assert [target.value for target in step.targets] == [
        "one",
        "two",
        "three",
        "four",
        long_line,
    ]


def test_hover_fact_ignores_text_parts_key() -> None:
    """Граница D-1(4): части живут только в факте клика — hover-факт даже с
    посторонним ключом text_parts даёт прежний состав кандидатов наведения
    (hover-ветка и её сигнатура дедупа не тронуты)."""

    (step,) = collect_steps(
        [
            _hover_fact(
                text="Зона",
                css_path="body > div:nth-child(2)",
                text_parts=[{"value": "Зона", "matches": 1}],
            )
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEXT, "Зона"),
        Target(TargetKind.CSS, "body > div:nth-child(2)"),
    )


def test_hover_before_click_dropped_even_when_click_carries_parts() -> None:
    """Правило значимости наведения при частях (D-1(4)): сравнение клика с
    серией наведений идёт по виду целей без счётчика совпадений и без частей —
    hover-факт их не несёт; клик по элементу с text_parts гасит серию к тем же
    целям, лишний шаг hover не материализуется."""

    element: dict[str, object] = {
        "text": "Звук sber.company.sber-zvuk",
        "css": "button.arch-switcher-menu__row",
    }
    hover = _hover_fact(**element)
    click = _click_fact(
        **element,
        text_matches=1,
        text_parts=[
            {"value": "Звук", "matches": 1},
            {"value": "sber.company.sber-zvuk", "matches": 1},
        ],
    )
    steps = collect_steps([hover, click])
    assert [step.type.value for step in steps] == ["click"]
    assert steps[0].targets == (
        Target(TargetKind.TEXT, "Звук"),
        Target(TargetKind.TEXT, "sber.company.sber-zvuk"),
        Target(TargetKind.TEXT, "Звук sber.company.sber-zvuk"),
        Target(TargetKind.CSS, "button.arch-switcher-menu__row"),
    )


def test_stable_text_prefix_matrix() -> None:
    """Матрица стабилизированного префикса (D-2): хвосты Unicode-категорий S*
    (эмодзи-основания, math-символы вроде '+') и кодпоинты U+1F000+ (статусы,
    флаги, тона кожи) срезаются; буквы/цифры/точки не режутся; резать нечего
    или текст целиком декоративен — None."""

    assert _stable_text_prefix("Готово✅") == "Готово"
    assert _stable_text_prefix("Готово ✅") == "Готово "  # пробел — Zs, не S*
    assert _stable_text_prefix("Загрузка 🚀🔥") == "Загрузка "
    assert _stable_text_prefix("Статус 👍🏻") == "Статус "  # основание и тон кожи ≥ U+1F000
    assert _stable_text_prefix("C++") == "C"  # '+' — категория Sm
    assert _stable_text_prefix("Шаг 5.") is None
    assert _stable_text_prefix("Готово") is None
    assert _stable_text_prefix(None) is None
    assert _stable_text_prefix("") is None
    assert _stable_text_prefix("✅🔥") is None


def test_hover_targets_carry_css_path_last() -> None:
    """Hover-факт несёт css_path (дизамбигуатор D-1 без счётчика текста —
    подсчёт на mouseover-потоке дорог): кандидат замыкает targets[] наведения,
    classless-цель серии опознаётся структурой."""

    steps = collect_steps(
        [_hover_fact(test_id="zone", text="Зона", css_path="body > div:nth-child(2)")]
    )
    (hover_step,) = steps
    assert hover_step.type is StepType.HOVER
    assert hover_step.targets == (
        Target(TargetKind.TEST_ID, "zone"),
        Target(TargetKind.TEXT, "Зона"),
        Target(TargetKind.CSS, "body > div:nth-child(2)"),
    )


def test_hover_before_click_dropped_even_when_click_text_demoted() -> None:
    """Правило значимости наведения перед кликом сохраняется при демотации:
    клик по элементу с неуникальным текстом сравнивается с серией наведений
    по виду целей без счётчика совпадений — лишний шаг hover не материализуется
    (ревью follow-up D-1/D-2: hover-факт счётчика не несёт)."""

    element = {"text": "Кнопка", "label": "Отправить", "css": "button.dh-primary"}
    hover = _hover_fact(**element)
    click = _click_fact(**element, text_matches=2)
    steps = collect_steps([hover, click])
    assert [step.type.value for step in steps] == ["click"]
    assert steps[0].targets == (
        Target(TargetKind.LABEL, "Отправить"),
        Target(TargetKind.CSS, "button.dh-primary"),
        Target(TargetKind.TEXT, "Кнопка"),
    )


def test_old_form_facts_without_css_key_still_collect() -> None:
    """Матрица «Старая форма фактов»: поток сегментов прошлых историй без ключа
    css собирается прежним составом — обратная совместимость потока; для
    фактов с единственным признаком состав целей совпадает с прежним."""

    old_click = {
        "type": "click",
        "epoch": 1,
        "test_id": None,
        "label": "Отправить",
        "text": None,
    }
    old_field = {
        "type": "field_focus",
        "epoch": 1,
        "test_id": None,
        "label": None,
        "placeholder": "поиск",
    }
    steps = collect_steps(
        [
            old_click,
            old_field,
            {"type": "field_input", "epoch": 1, "value": "запрос"},
            {"type": "field_end", "epoch": 1},
        ]
    )
    assert [(step.type.value, step.targets) for step in steps] == [
        ("click", (Target(TargetKind.LABEL, "Отправить"),)),
        ("type", (Target(TargetKind.PLACEHOLDER, "поиск"),)),
    ]


def test_click_without_any_target_is_skipped_silently() -> None:
    """Матрица «Ни одной цели»: клик по элементу без атрибутов/текста/классов
    пропускается целиком — шага нет и открытая серия наведения им не
    закрывается (остальные факты потока не затронуты)."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu", text=None),
            _click_fact(test_id=None, label=None, text=None, css=None),
            {"type": "epoch_end", "epoch": 2},
        ]
    )
    assert [step.type.value for step in steps] == ["hover"]
    assert steps[0].targets == (Target(TargetKind.TEST_ID, "menu"),)
    assert steps[0].transition is Transition.FULL


def test_unidentifiable_click_is_skipped() -> None:
    assert collect_steps([_click_fact(test_id=None, label=None, text=None)]) == ()
    # Опознаваемый сосед не затронут.
    steps = collect_steps(
        [_click_fact(text="Первый"), _click_fact(test_id=None, label=None, text=None)]
    )
    assert len(steps) == 1
    assert steps[0].targets[0].value == "Первый"


def test_spa_after_click_classifies_spa() -> None:
    steps = collect_steps([_click_fact(), {"type": "spa"}])
    assert steps[0].transition is Transition.SPA


def test_epoch_end_after_click_classifies_full() -> None:
    steps = collect_steps([_click_fact(), {"type": "epoch_end", "epoch": 2}])
    assert steps[0].transition is Transition.FULL


def test_doc_start_after_click_classifies_full() -> None:
    """Новый документ анонсирует себя маркером doc_start — надёжная граница
    (вызовы биндинга из pagehide не доставляются конвейером CDP)."""

    facts: list[dict[str, object]] = [
        _click_fact(epoch=1, text="Уйти"),
        {"type": "doc_start", "epoch": 2},
        _click_fact(epoch=2, text="Здесь"),
    ]
    steps = collect_steps(facts)
    assert [step.transition for step in steps] == [Transition.FULL, Transition.NONE]


def test_doc_start_before_any_click_is_ignored() -> None:
    """Маркер первого документа (до записи действий) шагов не создаёт и ничего
    не классифицирует."""

    steps = collect_steps(
        [{"type": "doc_start", "epoch": 1}, _click_fact(epoch=1), {"type": "spa"}]
    )
    assert len(steps) == 1
    assert steps[0].transition is Transition.SPA


def test_first_observed_outcome_wins() -> None:
    """SPA и смена документа после одного клика: классифицирует первый исход."""

    steps = collect_steps([_click_fact(), {"type": "spa"}, {"type": "epoch_end", "epoch": 2}])
    assert steps[0].transition is Transition.SPA


def test_epoch_jump_between_clicks_classifies_previous_full() -> None:
    """Потерянный маркер: границу документов видно по скачку эпохи (страховка)."""

    steps = collect_steps([_click_fact(epoch=3), _click_fact(epoch=4, text="Дальше")])
    assert [step.transition for step in steps] == [Transition.FULL, Transition.NONE]
    assert steps[1].targets[0].value == "Дальше"


def test_same_epoch_clicks_stay_none() -> None:
    steps = collect_steps([_click_fact(epoch=1), _click_fact(epoch=1)])
    assert [step.transition for step in steps] == [Transition.NONE, Transition.NONE]


def test_click_without_epoch_does_not_break_stream() -> None:
    steps = collect_steps([_click_fact(epoch=None), _click_fact(text="Ещё")])
    assert len(steps) == 2
    assert [step.transition for step in steps] == [Transition.NONE, Transition.NONE]


def test_unknown_fact_types_are_ignored() -> None:
    assert collect_steps([{"type": "hover_preview"}, {"type": "noise"}]) == ()


def test_two_clicks_one_boundary_each_side_classified() -> None:
    """Клик A в документе 1, клик B в документе 2 после full-перехода: A — full
    по маркеру, B открыт новый документ и остаётся none до своего исхода."""

    facts: list[dict[str, object]] = [
        _click_fact(epoch=1, text="Уйти"),
        {"type": "epoch_end", "epoch": 1},
        _click_fact(epoch=2, text="Здесь"),
    ]
    steps = collect_steps(facts)
    assert [step.transition for step in steps] == [Transition.FULL, Transition.NONE]


def test_step_ids_are_fresh_unique_uuid4() -> None:
    steps = collect_steps([_click_fact(), _click_fact(text="Другая")])
    ids = [step.id for step in steps]
    assert len(set(ids)) == len(ids)
    for raw_id in ids:
        parsed = uuid.UUID(raw_id)
        assert parsed.version == 4


def test_build_scenario_rejects_empty_steps() -> None:
    with pytest.raises(RecorderError, match="нет записанных шагов"):
        build_scenario("/main", Viewport(width=1280, height=800), [])


@pytest.mark.parametrize("bad_path", ["portal.example/main", "", "https://host/p"])
def test_build_scenario_rejects_non_path_start(bad_path: str) -> None:
    steps = collect_steps([_click_fact()])
    with pytest.raises(RecorderError, match="start_path"):
        build_scenario(bad_path, Viewport(width=1280, height=800), steps)


def test_built_scenario_passes_strict_parse_and_roundtrip_is_idempotent() -> None:
    """AC пули: собранный сценарий строгим разбором принимается; форма
    serialize→parse→serialize идемпотентна (канон схемы v1, AD-11)."""

    steps = collect_steps(
        [
            _click_fact(test_id="go", text="Перейти"),
            {"type": "epoch_end", "epoch": 2},
        ]
    )
    scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)
    once = serialize_scenario(scenario)
    reparsed = parse_scenario(once)
    assert reparsed == scenario
    assert serialize_scenario(reparsed) == once
    payload = json.loads(once)
    assert set(payload) == {"schema_version", "start_path", "viewport", "steps"}
    click_payload = payload["steps"][0]
    assert set(click_payload) == {"id", "type", "targets", "transition"}
    assert click_payload["transition"] == "full"


def test_target_text_with_lone_surrogate_survives_utf8_serialization() -> None:
    """Усечение текста в браузере режет строку по UTF-16-единицам и может
    оставить одинокую половину суррогатной пары (эмодзи на границе); такая
    цель не должна убить сохранение файла UnicodeEncodeError'ом на UTF-8-
    записи — значение нормализуется на границе факт→модель."""

    steps = collect_steps([_click_fact(text="кнопка\ud83d")])
    assert len(steps) == 1
    scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)
    once = serialize_scenario(scenario).encode("utf-8")
    reparsed = parse_scenario(once.decode("utf-8"))
    assert reparsed == scenario
    assert "\ud83d" not in reparsed.steps[0].targets[0].value


# ------------------------------------------------ коалесинг ввода (Матрица I/O)


def test_typing_into_two_fields_yields_click_then_type_pairs() -> None:
    """Матрица «Ввод в два поля»: клик по полю A → текст → клик по полю B →
    текст → клик мимо; каждый type — полный текст своего периода фокуса,
    порядок шагов повторяет порядок действий."""

    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="login"),
        _click_fact(test_id="login", text=None),
        _field_input_fact("админ"),
        _field_end_fact(),
        _field_focus_fact(test_id="city"),
        _click_fact(test_id="city", text=None),
        _field_input_fact("Москва"),
        _field_end_fact(),  # клик мимо уводит фокус второго поля
    ]
    steps = collect_steps(facts)
    assert [(step.type.value, step.transition) for step in steps] == [
        ("click", Transition.NONE),
        ("type", Transition.NONE),
        ("click", Transition.NONE),
        ("type", Transition.NONE),
    ]
    assert [step.value for step in steps if step.type is StepType.TYPE] == ["админ", "Москва"]
    assert [
        step.targets[0].value for step in steps if step.type is StepType.TYPE
    ] == ["login", "city"]


def test_enter_closes_type_and_becomes_separate_keypress_with_navigation_outcome() -> None:
    """Матрица «Enter завершает ввод»: type с текстом, затем отдельный keypress
    key='Enter'; исход навигации (doc_start) достаётся keypress."""

    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="login"),
        _click_fact(test_id="login", text=None),
        _field_input_fact("логин"),
        _key_fact("Enter"),
        {"type": "doc_start", "epoch": 2},
    ]
    steps = collect_steps(facts)
    assert [(step.type.value, step.transition) for step in steps] == [
        ("click", Transition.NONE),
        ("type", Transition.NONE),
        ("keypress", Transition.FULL),
    ]
    assert steps[1].value == "логин"
    assert steps[2].key == "Enter"
    assert steps[2].targets == ()
    assert steps[2].value is None


def test_tab_and_escape_close_type_without_breaking_into_value() -> None:
    """Матрица «Esc/Tab»: type закрывается, отдельный keypress с key дословно;
    клавиша не попадает в value и не даёт шаг после конца потока."""

    for key in ("Tab", "Escape"):
        facts: list[dict[str, object]] = [
            _field_focus_fact(test_id="search"),
            _field_input_fact("запрос"),
            _key_fact(key),
        ]
        steps = collect_steps(facts)
        assert [(step.type.value, step.key, step.value) for step in steps] == [
            ("type", None, "запрос"),
            ("keypress", key, None),
        ]


def test_password_snapshot_is_recorded_only_as_masked_marker() -> None:
    """Матрица «Пароль-поле»: страница отдаёт value ровно MASKED_VALUE; секрета
    в собранном сценарии нет (NFR-6)."""

    secret = "супер-секрет"
    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="password"),
        _click_fact(test_id="password", text=None),
        _field_input_fact(MASKED_VALUE),
        _field_input_fact(MASKED_VALUE),
        _field_end_fact(),
    ]
    steps = collect_steps(facts)
    (type_step,) = [step for step in steps if step.type is StepType.TYPE]
    assert type_step.value == MASKED_VALUE
    scenario = build_scenario("/form", Viewport(width=1280, height=800), steps)
    raw = serialize_scenario(scenario)
    assert secret not in raw
    assert MASKED_VALUE in raw


def test_empty_field_yields_no_type_step() -> None:
    """Матрица «Пустое поле»: фокус → blur без ввода — шага type нет; клик по
    опознаваемому полю остаётся."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="login"),
            _click_fact(test_id="login", text=None),
            _field_end_fact(),
        ]
    )
    assert [step.type.value for step in steps] == ["click"]


def test_typed_then_deleted_to_empty_yields_clearing_type_step() -> None:
    (step,) = collect_steps(
        [
            _field_focus_fact(test_id="login"),
            _field_input_fact("черновик"),
            _field_input_fact(""),
            _field_end_fact(),
        ]
    )
    assert step.type is StepType.TYPE
    assert step.value == ""
    scenario = build_scenario("/form", Viewport(width=1280, height=800), [step])
    assert json.loads(serialize_scenario(scenario))["schema_version"] == 8


def test_field_without_targets_yields_no_type_step_and_keeps_value_unstored() -> None:
    """Матрица «Поле без целей»: ввод в поле без data-testid/label/placeholder
    шага type не создаёт; соседний опознаваемый период не затронут."""

    steps = collect_steps(
        [
            _field_focus_fact(),
            _field_input_fact("потерянное значение"),
            _field_end_fact(),
            _field_focus_fact(label="Город"),
            _field_input_fact("Казань"),
            _field_end_fact(),
        ]
    )
    (only,) = steps
    assert only.type is StepType.TYPE
    assert only.targets[0].kind is TargetKind.LABEL
    assert only.value == "Казань"


def test_navigation_mid_typing_closes_click_and_type_full_on_doc_start() -> None:
    """Матрица «Навигация во время ввода»: последний снимок уже доставлен
    немедленной доставкой каждого input, type закрывается на doc_start; клик,
    открывший период, относится к тому же документу до границы."""

    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="comment"),
        _click_fact(test_id="comment", text=None),
        _field_input_fact("часть текста"),
        _field_input_fact("часть текста и ещё"),
        {"type": "doc_start", "epoch": 2},
    ]
    steps = collect_steps(facts)
    assert [(step.type.value, step.transition) for step in steps] == [
        ("click", Transition.FULL),
        ("type", Transition.FULL),
    ]
    assert steps[1].value == "часть текста и ещё"


def test_epoch_jump_during_typing_closes_period_full_without_markers() -> None:
    """Страховка границы без маркеров: скачок эпохи на первом факте нового
    документа закрывает период full со снимком до границы (доконавигационные
    снимки доставлены немедленно и несут старую эпоху); снимок, пришедший с
    новой эпохой без нового фокуса, шагу не принадлежит."""

    steps = collect_steps(
        [
            _field_focus_fact(epoch=3, test_id="note"),
            _field_input_fact("черновик", epoch=3),
            _field_input_fact("черновик дописан", epoch=4),
        ]
    )
    (type_step,) = steps
    assert type_step.type is StepType.TYPE
    assert type_step.transition is Transition.FULL
    assert type_step.value == "черновик"


def test_type_targets_test_id_label_placeholder_then_css() -> None:
    """Матрица «Поле ввода»: targets[] поля упорядочен test-id → label →
    placeholder → css самого input; fill работает по каждой цели по порядку;
    поле без семантики, но с классом, шаг type впервые даёт css-целью."""

    (step,) = collect_steps(
        [
            _field_focus_fact(
                test_id="go",
                label="Имя",
                placeholder="введите имя",
                css="input.form-field",
            ),
            _field_input_fact("значение"),
            _field_end_fact(),
        ]
    )
    assert step.targets == (
        Target(TargetKind.TEST_ID, "go"),
        Target(TargetKind.LABEL, "Имя"),
        Target(TargetKind.PLACEHOLDER, "введите имя"),
        Target(TargetKind.CSS, "input.form-field"),
    )
    (by_label,) = collect_steps(
        [
            _field_focus_fact(label="Имя", placeholder="введите имя"),
            _field_input_fact("значение"),
            _field_end_fact(),
        ]
    )
    assert by_label.targets == (
        Target(TargetKind.LABEL, "Имя"),
        Target(TargetKind.PLACEHOLDER, "введите имя"),
    )
    (by_placeholder,) = collect_steps(
        [
            _field_focus_fact(placeholder="введите имя"),
            _field_input_fact("значение"),
            _field_end_fact(),
        ]
    )
    assert by_placeholder.targets == (Target(TargetKind.PLACEHOLDER, "введите имя"),)
    (by_css,) = collect_steps(
        [
            _field_focus_fact(css="input.flat"),
            _field_input_fact("значение"),
            _field_end_fact(),
        ]
    )
    assert by_css.targets == (Target(TargetKind.CSS, "input.flat"),)


def test_non_control_keys_are_ignored_and_do_not_break_coalescing() -> None:
    """Прочие keydown (буквы, стрелки) шагов не дают и коалесинг не рвут;
    период собирает весь набор символов в один type."""

    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="search"),
        _key_fact("ф"),
        _field_input_fact("ф"),
        _key_fact("ArrowLeft"),
        _field_input_fact("флоу"),
        _key_fact("CapsLock"),
        _field_end_fact(),
    ]
    (type_step,) = collect_steps(facts)
    assert type_step.type is StepType.TYPE
    assert type_step.value == "флоу"


def test_spa_does_not_close_type_period() -> None:
    """SPA-переход классифицирует открытый клик, но период фокуса не рвёт:
    границы периода — конец фокуса, управляющая клавиша и документ (AD-5)."""

    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="search"),
        _click_fact(test_id="search", text=None),
        _field_input_fact("запрос"),
        {"type": "spa"},
        _field_end_fact(),
    ]
    steps = collect_steps(facts)
    assert [(step.type.value, step.transition) for step in steps] == [
        ("click", Transition.SPA),
        ("type", Transition.NONE),
    ]


def test_control_key_without_field_context_is_own_keypress_with_outcome() -> None:
    """Enter вне периода фокуса — самостоятельный keypress; исход достаётся
    последнему открытому шагу, предшествующий клик остаётся none."""

    facts: list[dict[str, object]] = [
        _click_fact(test_id="send", text=None),
        _key_fact("Enter"),
        {"type": "doc_start", "epoch": 2},
    ]
    steps = collect_steps(facts)
    assert [(step.type.value, step.transition) for step in steps] == [
        ("click", Transition.NONE),
        ("keypress", Transition.FULL),
    ]
    assert steps[1].key == "Enter"


def test_spa_after_keypress_classifies_latest_open_step() -> None:
    """Клавиша открыла keypress — SPA-исход достаётся ему, не предшествующему
    типу: последний открытый шаг выигрывает."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="search"),
            _field_input_fact("запрос"),
            _key_fact("Enter"),
            {"type": "spa"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("type", Transition.NONE),
        ("keypress", Transition.SPA),
    ]


def test_repeated_enter_yields_one_keypress_per_press() -> None:
    """Каждое нажатие управляющей клавиши — свой keypress; повторное нажатие
    разрешает предыдущий как none (исхода не было)."""

    steps = collect_steps([_key_fact("Enter"), _key_fact("Enter"), _key_fact("Tab")])
    assert [step.key for step in steps] == ["Enter", "Enter", "Tab"]
    assert [step.transition for step in steps] == [
        Transition.NONE,
        Transition.NONE,
        Transition.NONE,
    ]


def test_mixed_step_ids_are_fresh_unique_uuid4() -> None:
    steps = collect_steps(
        [
            _click_fact(test_id="btn", text=None),
            _field_focus_fact(test_id="login"),
            _field_input_fact("значение"),
            _field_end_fact(),
            _key_fact("Tab"),
        ]
    )
    ids = [step.id for step in steps]
    assert len(set(ids)) == len(ids) == 3
    for raw_id in ids:
        parsed = uuid.UUID(raw_id)
        assert parsed.version == 4


def test_type_and_keypress_scenario_passes_strict_parse_roundtrip() -> None:
    """AC пули: сценарий с type и keypress валиден строгим разбором; форма
    serialize→parse→serialize идемпотентна; канон полей соблюдён."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="login"),
            _click_fact(test_id="login", text=None),
            _field_input_fact("логин"),
            _key_fact("Enter"),
            {"type": "doc_start", "epoch": 2},
            _field_focus_fact(placeholder="поиск"),
            _field_input_fact("кнопка\ud83d"),
            _field_end_fact(),
        ]
    )
    scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)
    once = serialize_scenario(scenario)
    reparsed = parse_scenario(once)
    assert reparsed == scenario
    assert serialize_scenario(reparsed) == once
    payload = json.loads(once)
    click_payload = payload["steps"][0]
    assert set(click_payload) == {"id", "type", "targets", "transition"}
    type_payloads = [step for step in payload["steps"] if step["type"] == "type"]
    assert all(
        set(item) == {"id", "type", "targets", "value", "editor", "transition"}
        for item in type_payloads
    )
    keypress_payloads = [step for step in payload["steps"] if step["type"] == "keypress"]
    assert [set(item) for item in keypress_payloads] == [{"id", "type", "key", "transition"}]
    typed_values = [item["value"] for item in type_payloads]
    assert typed_values[0] == "логин"
    assert "\ud83d" not in typed_values[1]  # суррогат нормализован, файл в UTF-8


def test_field_input_without_field_focus_opens_implicit_period() -> None:
    """Фокус старше потока (автофокус до старта записи, возобновление stop→start):
    факты field_focus могли не дожить — снимок самодостаточен и открывает период
    своим дескриптором; пустой снимок шага по-прежнему не даёт."""

    steps = collect_steps(
        [
            _field_input_fact("поиск", test_id="search"),
            _field_end_fact(),
        ]
    )
    assert [(step.type.value, step.value) for step in steps] == [("type", "поиск")]
    assert steps[0].targets[0].kind is TargetKind.TEST_ID
    (empty,) = collect_steps([_field_input_fact("", label="Город"), _field_end_fact()])
    assert empty.value == ""


def test_typing_continuation_after_control_key_forms_new_period() -> None:
    """Продолжение набора после управляющей клавиши без смены фокуса (многострочный
    ввод) образует новый период из дескриптора снимка — текст больше не теряется
    молча; порядок шагов повторяет действия: type, keypress, type."""

    facts: list[dict[str, object]] = [
        _field_focus_fact(test_id="note"),
        _field_input_fact("первая строка"),
        _key_fact("Enter"),
        _field_input_fact("вторая строка", test_id="note"),
        _field_end_fact(),
    ]
    steps = collect_steps(facts)
    assert [step.type.value for step in steps] == ["type", "keypress", "type"]
    assert steps[0].value == "первая строка"
    assert steps[2].value == "вторая строка"


# --------------------------------------- navigate-синтез на границах (Матрица I/O)


def test_ownerless_cross_document_boundary_yields_navigate_step() -> None:
    """Матрица «адресная строка / назад-вперёд»: смена документа без записанного
    действия-владельца даёт navigate со значением пути нового документа,
    transition=full явно, целей нет, id — свежий UUIDv4."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="query"),
            _field_input_fact("поиск"),
            _field_end_fact(),
            {"type": "doc_start", "epoch": 2, "path": "/results?q=1"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("type", Transition.NONE),
        ("navigate", Transition.FULL),
    ]
    navigate = steps[1]
    assert navigate.value == "/results?q=1"
    assert navigate.targets == ()
    assert navigate.key is None and navigate.coords is None
    assert uuid.UUID(navigate.id).version == 4


def test_click_absorbs_boundary_and_navigate_is_not_duplicated() -> None:
    """Матрица «переход из действия»: doc_start поглощён открытым кликом —
    исход достаётся действию (AD-5), navigate НЕ дублируется."""

    steps = collect_steps(
        [
            _click_fact(text="Уйти"),
            {"type": "doc_start", "epoch": 2, "path": "/next.html"},
        ]
    )
    assert [step.type.value for step in steps] == ["click"]
    assert steps[0].transition is Transition.FULL


def test_epoch_end_absorption_blocks_paired_doc_start_navigate() -> None:
    """Двойное представление одной границы: epoch_end поглотил клик — парный
    doc_start той же смены navigate больше не даёт (поглощение гасится
    однократно парным приходом)."""

    steps = collect_steps(
        [
            _click_fact(text="Уйти"),
            {"type": "epoch_end", "epoch": 1},
            {"type": "doc_start", "epoch": 2, "path": "/next.html"},
        ]
    )
    assert [step.type.value for step in steps] == ["click"]
    assert steps[0].transition is Transition.FULL


def test_consecutive_ownerless_changes_each_yield_navigate() -> None:
    """Матрица «назад-вперёд» подряд: две ownerless-смены документа без действия
    между ними дают ДВА navigate — подавление дубля не переживает свою смену
    (регресс позиционного флага первой реализации)."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="note"),
            _field_input_fact("черновик"),
            _field_end_fact(),
            {"type": "doc_start", "epoch": 2, "path": "/second.html"},
            {"type": "doc_start", "epoch": 3, "path": "/third.html"},
        ]
    )
    assert [(step.type.value, step.value) for step in steps] == [
        ("type", "черновик"),
        ("navigate", "/second.html"),
        ("navigate", "/third.html"),
    ]


def test_absorbed_change_does_not_suppress_next_ownerless_change() -> None:
    """Поглощённая действие-смена не глушит следующую ownerless-смену: клик
    забрал переход на /next, новая смена /after без действий — свой navigate."""

    steps = collect_steps(
        [
            _click_fact(text="Уйти"),
            {"type": "doc_start", "epoch": 2, "path": "/next.html"},
            {"type": "doc_start", "epoch": 3, "path": "/after.html"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("click", Transition.FULL),
        ("navigate", Transition.FULL),
    ]
    assert steps[1].value == "/after.html"


def test_mixed_transitions_click_type_then_address_bar_navigate() -> None:
    """Матрица «смешанные переходы»: клик по ссылке → действие на второй
    странице → адресная строка на третью; классификация каждого шага корректна:
    click(full) — исход достался действию, тип — none, navigate(/third, full) —
    действие второй страницы сбросило поглощение."""

    steps = collect_steps(
        [
            _click_fact(epoch=1, text="Перейти"),
            {"type": "doc_start", "epoch": 2, "path": "/second.html"},
            _field_focus_fact(epoch=2, test_id="note"),
            _field_input_fact("черновик", epoch=2),
            _field_end_fact(epoch=2),
            {"type": "doc_start", "epoch": 3, "path": "/third.html"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("click", Transition.FULL),
        ("type", Transition.NONE),
        ("navigate", Transition.FULL),
    ]
    assert steps[2].value == "/third.html"


def test_leading_doc_start_is_recording_start_not_navigation() -> None:
    """Первый факт потока с открытия сессии — анонс стартового документа:
    navigate не создаётся (начало записи); e2e-помощники собирают факты с
    момента открытия сессии — поток-лидирующий doc_start означает начало записи."""

    steps = collect_steps(
        [
            {"type": "doc_start", "epoch": 1, "path": "/index.html"},
            _click_fact(text="Кнопка"),
            {"type": "spa"},
        ]
    )
    assert [step.type.value for step in steps] == ["click"]
    assert steps[0].transition is Transition.SPA


def test_stream_window_controls_leading_doc_start_meaning() -> None:
    """Окно потока решает смысл ведущего doc_start: с открытия сессии
    (stream_from_open=True по умолчанию) — анонс; сегмент после CLI-слива на
    start (False) — всегда настоящая навигация (стартовый анонс слит на start
    и в сегмент попасть не может)."""

    facts: list[dict[str, object]] = [
        {"type": "doc_start", "epoch": 5, "path": "/somewhere.html"},
        _click_fact(text="Дальше"),
    ]
    open_window = collect_steps(facts)
    assert [step.type.value for step in open_window] == ["click"]

    cli_segment = collect_steps(facts, stream_from_open=False)
    assert [(step.type.value, step.value) for step in cli_segment] == [
        ("navigate", "/somewhere.html"),
        ("click", None),
    ]
    assert cli_segment[0].transition is Transition.FULL


def test_typing_without_blur_then_ownerless_navigation_gives_navigate() -> None:
    """Ввод без размытия (field_end из pagehide не доставляется — период жив до
    границы) и уход назад/в адресную строку: период — состояние ввода, а не
    действие-владелец перехода — type закрывается full (AD-5), но navigate
    синтезируется; маршрут не теряется (регресс поглощения периодом)."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="note"),
            _field_input_fact("черновик"),
            {"type": "doc_start", "epoch": 2, "path": "/next.html"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("type", Transition.FULL),
        ("navigate", Transition.FULL),
    ]
    assert steps[0].value == "черновик"
    assert steps[1].value == "/next.html"


def test_typing_without_blur_and_boundary_without_path_yields_no_navigate() -> None:
    """Тот же поток с границей без пути формы схемы v1: только закрытый период."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="note"),
            _field_input_fact("черновик"),
            {"type": "doc_start", "epoch": 2},
        ]
    )
    assert [step.type.value for step in steps] == ["type"]
    assert steps[0].transition is Transition.FULL


def test_spa_without_owner_yields_no_step_and_leaves_boundary_free() -> None:
    """SPA-переход без действия-владельца шагом не выражается (схема v1 не имеет
    представления); атрибуцию границ он не меняет — следующий неучтённый
    doc_start вправе дать navigate."""

    steps = collect_steps(
        [
            {"type": "spa"},
            {"type": "doc_start", "epoch": 2, "path": "/somewhere.html"},
        ]
    )
    assert [step.type.value for step in steps] == ["navigate"]
    assert steps[0].value == "/somewhere.html"
    assert steps[0].transition is Transition.FULL


def test_orphan_spa_counts_ownerless_only() -> None:
    """Матрица «SPA без владельца»: сборщик считает SPA-факты без открытого
    шага-владельца (orphan_spa) — журнал записи cli печатает их число при stop.
    SPA после действия владельцем поглощён и не считается; смешанный поток
    считается ровно по сиротам; пустой поток — ноль."""

    absorbed = collect_result([_click_fact(), {"type": "spa"}])
    assert absorbed.orphan_spa == 0

    mixed = collect_result(
        [
            _click_fact(),  # владелец: первый spa поглощён
            {"type": "spa"},
            {"type": "spa"},  # владелец закрыт — сирота
            _key_fact("Enter"),  # новый открытый шаг
            {"type": "spa"},  # снова поглощён
            {"type": "spa"},  # снова сирота
            {"type": "dialog", "method": "alert"},  # diag-факт счёт не меняет
        ]
    )
    assert mixed.orphan_spa == 2
    assert len(mixed.steps) == 2  # click(spa), keypress(spa)

    empty = collect_result([])
    assert empty.orphan_spa == 0
    assert empty == CollectionResult((), 0)


def test_collect_steps_matches_result_steps() -> None:
    """collect_steps — обёртка над тем же классификатором: шаги обеих функций
    совпадают, публичный контракт прежних потребителей не ломается."""

    facts: list[dict[str, object]] = [
        {"type": "doc_start", "epoch": 1, "path": "/index.html"},
        _click_fact(text="Ссылка"),
        {"type": "spa"},
        {"type": "spa"},  # сирота: в шаги не попадает
    ]

    # id — свежие UUIDv4 при каждом сборе: сравнение по содержимому шагов.
    def shape(steps: tuple[Step, ...]) -> tuple[tuple[object, ...], ...]:
        return tuple(
            (step.type, step.transition, step.value, step.targets) for step in steps
        )

    assert shape(collect_steps(facts)) == shape(collect_result(facts).steps)


def test_diag_facts_create_no_steps_and_do_not_block_navigate() -> None:
    """Матрица «нативный диалог / скачивание / вторая вкладка»: диагностические
    факты шагов не создают, коалесинг и navigate-синтез не ломают (URL и
    значения в них не пишутся принципиально)."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="query"),
            _field_input_fact("поиск"),
            {"type": "dialog", "method": "confirm"},
            {"type": "download"},
            {"type": "tab"},
            _field_end_fact(),
            {"type": "doc_start", "epoch": 2, "path": "/results"},
        ]
    )
    assert [step.type.value for step in steps] == ["type", "navigate"]
    assert steps[1].value == "/results"


def test_diag_facts_do_not_rearm_absorption() -> None:
    """Диагностические факты — не действия пользователя: поглощение открытого
    клика сохраняется и парный doc_start дубля не даёт."""

    steps = collect_steps(
        [
            _click_fact(text="Раз"),
            {"type": "dialog", "method": "alert"},
            {"type": "doc_start", "epoch": 2, "path": "/next.html"},
        ]
    )
    assert [step.type.value for step in steps] == ["click"]
    assert steps[0].transition is Transition.FULL


def test_doc_start_without_usable_path_yields_no_navigate() -> None:
    """doc_start без пути (потерян или не формы схемы v1) шаг navigate не даёт;
    ведущий doc_start окна с открытия остаётся анонсом даже без пути."""

    steps = collect_steps(
        [
            _click_fact(text="Раз"),
            {"type": "doc_start", "epoch": 2},
        ]
    )
    assert [step.type.value for step in steps] == ["click"]
    # Два doc_start подряд без пути: шагов нет вовсе.
    assert (
        collect_steps([{"type": "doc_start", "epoch": 1}, {"type": "doc_start", "epoch": 2}])
        == ()
    )


def test_navigate_scenario_passes_strict_parse_roundtrip() -> None:
    """AC пули: сценарий с navigate валиден строгим разбором; канон шага
    navigate — id/type/targets/value/transition; сериализация идемпотентна."""

    steps = collect_steps(
        [
            _field_focus_fact(test_id="query"),
            _field_input_fact("запрос"),
            _field_end_fact(),
            {"type": "doc_start", "epoch": 2, "path": "/results?q=1"},
            _click_fact(epoch=2, text="Открыть"),
        ]
    )
    scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)
    once = serialize_scenario(scenario)
    reparsed = parse_scenario(once)
    assert reparsed == scenario
    assert serialize_scenario(reparsed) == once
    payload = json.loads(once)
    navigate_payloads = [item for item in payload["steps"] if item["type"] == "navigate"]
    assert [set(item) for item in navigate_payloads] == [
        {"id", "type", "targets", "value", "transition"}
    ]
    assert navigate_payloads[0]["value"] == "/results?q=1"
    assert navigate_payloads[0]["transition"] == "full"
    assert navigate_payloads[0]["targets"] == []


# ------------------------------------- pointer-линия записи (Матрица I/O истории)


def test_select_option_step_classifies_outcome_like_click() -> None:
    """Матрица «Выбор опции»: change на select даёт SELECT_OPTION со значением
    element.value дословно; исход классифицируется по наблюдаемому исходу как у
    клика: SPA после — spa, граница — full, без исхода — none."""

    steps = collect_steps([_select_fact(test_id="city-select"), {"type": "spa"}])
    (select_step,) = steps
    assert select_step.type is StepType.SELECT_OPTION
    assert select_step.targets == (Target(TargetKind.TEST_ID, "city-select"),)
    assert select_step.value == "msk"
    assert select_step.transition is Transition.SPA
    assert select_step.key is None and select_step.coords is None

    (full_step,) = collect_steps(
        [_select_fact(test_id="city-select"), {"type": "epoch_end", "epoch": 2}]
    )
    assert full_step.transition is Transition.FULL

    (none_step,) = collect_steps([_select_fact(test_id="city-select")])
    assert none_step.transition is Transition.NONE


def test_select_without_target_or_with_empty_value_is_skipped() -> None:
    """Матрица «Select без цели»: change на select без test-id/aria-label/
    label[for] шага не даёт; пустое значение опции форму схемы v1 не проходит
    (value обязан быть непустой строкой) — факт тоже пропускается; остальные
    факты потока не затронуты."""

    assert collect_steps([_select_fact(test_id=None, label=None)]) == ()
    assert collect_steps([_select_fact(value="")]) == ()
    steps = collect_steps(
        [
            _click_fact(text="До"),
            _select_fact(test_id=None, label=None),
            _click_fact(text="После"),
        ]
    )
    assert [step.targets[0].value for step in steps] == ["До", "После"]


def test_select_targets_test_id_label_then_css() -> None:
    """Цели select — собственные атрибуты селекта и css самого элемента:
    test-id → label → css; placeholder и текст опций целями не собираются
    (реплей вызывает locator.select_option лишь на самом <select>)."""

    (by_all,) = collect_steps(
        [_select_fact(test_id="city", label="Город", css="select.city-picker")]
    )
    assert by_all.targets == (
        Target(TargetKind.TEST_ID, "city"),
        Target(TargetKind.LABEL, "Город"),
        Target(TargetKind.CSS, "select.city-picker"),
    )
    (by_label,) = collect_steps([_select_fact(test_id=None, label="Город")])
    assert by_label.targets == (
        Target(TargetKind.LABEL, "Город"),
    )
    (by_css,) = collect_steps([_select_fact(test_id=None, label=None, css="select.flat")])
    assert by_css.targets == (Target(TargetKind.CSS, "select.flat"),)


def test_hover_series_collapses_to_last_target() -> None:
    """Матрица «Серия наведений»: mouseover по A, B, C подряд — один hover-шаг
    по последней цели серии; SPA и диагностические факты серию не рвут."""

    facts: list[dict[str, object]] = [
        _hover_fact(text="A"),
        _hover_fact(text="B"),
        {"type": "spa"},
        {"type": "dialog", "method": "alert"},
        _hover_fact(test_id="zone-c", text=None),
    ]
    (hover_step,) = collect_steps(facts)
    assert hover_step.type is StepType.HOVER
    assert hover_step.targets == (Target(TargetKind.TEST_ID, "zone-c"),)
    assert hover_step.transition is Transition.NONE


def test_hover_without_target_is_skipped_silently() -> None:
    """Наведение без опознаваемой цели пропускается молча: открытая серия не
    рвётся, соседние факты не затронуты (симметрично неопознаваемому клику)."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu", text=None),
            _hover_fact(test_id=None, label=None, text=None),
            {"type": "epoch_end", "epoch": 2},
        ]
    )
    (hover_step,) = steps
    assert hover_step.targets == (Target(TargetKind.TEST_ID, "menu"),)
    assert hover_step.transition is Transition.FULL


def test_hover_to_click_target_is_dropped() -> None:
    """Матрица «Наведение перед кликом»: цели последнего hover совпадают с
    целями клика по парам (kind, value) — серия отброшена: клик сам достигает
    hover-состояния при реплее, лишний шаг не множится."""

    steps = collect_steps(
        [
            _hover_fact(test_id="btn", text=None),
            _click_fact(test_id="btn", text=None),
            {"type": "spa"},
        ]
    )
    (click_step,) = steps
    assert click_step.type is StepType.CLICK
    assert click_step.transition is Transition.SPA


def test_hover_chain_before_click_survives() -> None:
    """Матрица «Цепочка наведения»: наведение на родителя, клик по ребёнку —
    hover-шаг по родителю ложится перед click (меню по наведению
    воспроизводится при реплее)."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu", text=None),
            _click_fact(test_id="menu-item", text=None),
        ]
    )
    assert [step.type.value for step in steps] == ["hover", "click"]
    assert steps[0].targets == (Target(TargetKind.TEST_ID, "menu"),)
    assert steps[0].transition is Transition.NONE
    assert steps[1].transition is Transition.NONE


def test_scroll_series_collapses_to_last_point_and_precedes_click() -> None:
    """Матрица «Прокрутка колёсиком»: серия scroll-фактов окна — один шаг с
    последней точкой {x, y}; закрыт кликом — scroll ложится перед click."""

    steps = collect_steps(
        [
            _scroll_fact(x=0, y=100),
            _scroll_fact(x=0, y=600),
            _click_fact(test_id="below", text=None),
            {"type": "spa"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("scroll", Transition.NONE),
        ("click", Transition.SPA),
    ]
    assert steps[0].coords == Coords(x=0, y=600)
    assert steps[0].targets == () and steps[0].value is None


def test_targeted_scroll_coalesces_per_element_and_preserves_horizontal_offset() -> None:
    table = {"test_id": "table", "css": "div.table", "css_path": "body > div"}
    steps = collect_steps(
        [
            _scroll_fact(x=0, y=80, **table),
            _scroll_fact(x=120, y=80, **table),
            _scroll_fact(x=0, y=40, test_id="other"),
            _scroll_fact(x=0, y=600),
        ]
    )

    assert [step.type for step in steps] == [StepType.SCROLL] * 3
    assert steps[0].targets == (
        Target(TargetKind.TEST_ID, "table"),
        Target(TargetKind.CSS, "div.table"),
        Target(TargetKind.CSS, "body > div"),
    )
    assert steps[0].coords == Coords(x=120, y=80)
    assert steps[1].targets == (Target(TargetKind.TEST_ID, "other"),)
    assert steps[1].coords == Coords(x=0, y=40)
    assert steps[2].targets == ()
    assert steps[2].coords == Coords(x=0, y=600)


def test_wheel_series_preserves_each_delta_modifier_and_pointer_position() -> None:
    steps = collect_steps(
        [
            _wheel_fact(x=100, y=120, delta_y=-120, shift=True, test_id="diagram"),
            _wheel_fact(x=100, y=120, delta_y=-120, shift=True, test_id="diagram"),
            _wheel_fact(x=101, y=121, delta_y=120, shift=True, test_id="diagram"),
            _wheel_fact(x=300, y=200, delta_y=80, test_id="table"),
        ]
    )

    assert len(steps) == 1
    assert steps[0].targets == (Target(TargetKind.TEST_ID, "table"),)
    assert steps[0].coords == WheelCoords(
        events=(
            WheelEvent(x=100, y=120, delta_x=0, delta_y=-120, shift=True),
            WheelEvent(x=100, y=120, delta_x=0, delta_y=-120, shift=True),
            WheelEvent(x=101, y=121, delta_x=0, delta_y=120, shift=True),
            WheelEvent(x=300, y=200, delta_x=0, delta_y=80, shift=False),
        )
    )


def test_wheel_fact_with_invalid_values_is_skipped() -> None:
    assert collect_steps([_wheel_fact(delta_x=True)]) == ()
    assert collect_steps([_wheel_fact(delta_y=float("nan"))]) == ()
    broken = _wheel_fact()
    broken["shift"] = 1
    assert collect_steps([broken]) == ()


def test_scroll_fact_with_broken_coords_is_skipped() -> None:
    """Битый факт прокрутки (не пара целых — страница округляет page-координаты
    сама) пропускается молча: сери и соседям не мешает."""

    assert collect_steps([{"type": "scroll", "epoch": 1, "x": 1.5, "y": 0}]) == ()
    assert collect_steps([{"type": "scroll", "epoch": 1, "x": 0}]) == ()
    (only,) = collect_steps([_scroll_fact(x=0, y=42)])
    assert only.coords == Coords(x=0, y=42)


def test_drag_step_waits_outcome_like_action() -> None:
    """Матрица «Перетаскивание»: пара dragstart/dragend приходит одним фактом
    с page-координатами; шаг DRAG_AND_DROP ждёт исхода как действие: SPA после
    — spa, без исхода — none; целей и value у шага нет."""

    steps = collect_steps([_drag_fact(), {"type": "spa"}])
    (drag_step,) = steps
    assert drag_step.type is StepType.DRAG_AND_DROP
    assert drag_step.coords == DragCoords(from_x=40, from_y=60, to_x=140, to_y=260)
    assert drag_step.targets == () and drag_step.value is None and drag_step.key is None
    assert drag_step.transition is Transition.SPA

    (none_step,) = collect_steps([_drag_fact()])
    assert none_step.transition is Transition.NONE


def test_drag_fact_without_pair_or_broken_coords_is_skipped() -> None:
    """Чужой dragend страницей отфильтрован (dragend без парного dragstart —
    файл извне окна); битые координаты факт шага не дают."""

    assert collect_steps([{"type": "drag", "epoch": 1}]) == ()
    assert collect_steps([_drag_fact(to_x=1.5)]) == ()
    assert collect_steps([_drag_fact(from_x=None)]) == ()


def test_open_series_close_full_on_ownerless_boundary_and_navigate_survives() -> None:
    """Матрица «Граница при открытых сериях»: открытая hover/scroll-серия
    закрывается full, но поглощения не отвечает — navigate синтезируется
    (урок 2.3 раунда 2, симметрично периоду фокуса)."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu"),
            _scroll_fact(x=0, y=300),
            {"type": "doc_start", "epoch": 2, "path": "/somewhere.html"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("hover", Transition.FULL),
        ("scroll", Transition.FULL),
        ("navigate", Transition.FULL),
    ]
    assert steps[2].value == "/somewhere.html"


def test_select_absorbs_boundary_as_action_owner() -> None:
    """Select — действие-навигатор: поглощает границу, navigate не
    дублируется."""

    steps = collect_steps(
        [
            _select_fact(test_id="city-select"),
            {"type": "doc_start", "epoch": 2, "path": "/filtered.html"},
        ]
    )
    assert [step.type.value for step in steps] == ["select_option"]
    assert steps[0].transition is Transition.FULL


def test_drag_absorbs_boundary_as_action_owner() -> None:
    """Drag — действие-навигатор: поглощает границу, navigate не дублируется."""

    steps = collect_steps(
        [
            _drag_fact(),
            {"type": "doc_start", "epoch": 2, "path": "/dropped.html"},
        ]
    )
    assert [step.type.value for step in steps] == ["drag_and_drop"]
    assert steps[0].transition is Transition.FULL


def test_series_facts_do_not_rearm_absorption() -> None:
    """Серии — не действия: поглощение границы кликом переживает intervening
    hover/scroll факты, парный doc_start дубля navigate не даёт."""

    steps = collect_steps(
        [
            _click_fact(text="Уйти"),
            _hover_fact(test_id="noise"),
            _scroll_fact(x=0, y=10),
            {"type": "doc_start", "epoch": 2, "path": "/next.html"},
        ]
    )
    assert [step.type.value for step in steps] == ["click", "hover", "scroll"]
    assert steps[0].transition is Transition.FULL


def test_pointer_facts_keep_chronological_order_across_shared_close() -> None:
    """Хронология на общем закрытии: действие, открытое ДО серий, материализуется
    раньше них даже при общем событии закрытия — шаги повторяют порядок действий
    (якоря фактов), а не порядок веток сборщика."""

    steps = collect_steps(
        [
            _select_fact(test_id="city-select"),
            _hover_fact(test_id="hint"),
            _scroll_fact(x=0, y=600),
            {"type": "epoch_end", "epoch": 2},
        ]
    )
    assert [step.type.value for step in steps] == ["select_option", "hover", "scroll"]
    assert all(step.transition is Transition.FULL for step in steps)


def test_series_do_not_own_spa_outcome() -> None:
    """SPA-факт при открытой серии без действия-владельца считается сиротой
    (журнал записи cli); серия закрывается без исхода."""

    result = collect_result([_hover_fact(test_id="menu"), {"type": "spa"}])
    assert result.orphan_spa == 1
    (hover_step,) = result.steps
    assert hover_step.type is StepType.HOVER
    assert hover_step.transition is Transition.NONE


def test_pointer_step_ids_are_fresh_unique_uuid4() -> None:
    steps = collect_steps(
        [
            _select_fact(test_id="a"),
            _hover_fact(test_id="b"),
            _scroll_fact(x=0, y=1),
            _drag_fact(),
        ]
    )
    ids = [step.id for step in steps]
    assert len(set(ids)) == len(ids) == 4
    for raw_id in ids:
        assert uuid.UUID(raw_id).version == 4


def test_pointer_scenario_passes_strict_parse_roundtrip() -> None:
    """AC пули: сценарий со всеми четырьмя pointer-типами валиден строгим
    разбором; канон полей по типам соблюдён; serialize→parse→serialize
    идемпотентна. Select закрывается своим исходом (spa) до границы: открытый
    select — владелец поглощения, и парный к нему doc_start дубля navigate
    не дал бы; здесь граница documents ownerless — серии закрываются full,
    navigate синтезируется."""

    steps = collect_steps(
        [
            _select_fact(test_id="city-select", value="msk"),
            {"type": "spa"},
            _hover_fact(test_id="hover-zone"),
            _scroll_fact(x=0, y=600),
            {"type": "doc_start", "epoch": 2, "path": "/moved.html"},
            _drag_fact(epoch=2),
            {"type": "epoch_end", "epoch": 3},
        ]
    )
    scenario = build_scenario("/pointer.html", Viewport(width=1280, height=800), steps)
    once = serialize_scenario(scenario)
    reparsed = parse_scenario(once)
    assert reparsed == scenario
    assert serialize_scenario(reparsed) == once
    payload = json.loads(once)
    by_type = {item["type"]: item for item in payload["steps"]}
    assert set(by_type["select_option"]) == {
        "id", "type", "targets", "value", "before_value", "editor", "transition"
    }
    assert set(by_type["hover"]) == {"id", "type", "targets", "transition"}
    assert set(by_type["scroll"]) == {"id", "type", "coords", "transition"}
    assert set(by_type["drag_and_drop"]) == {"id", "type", "coords", "transition"}
    assert set(by_type["navigate"]) == {"id", "type", "targets", "value", "transition"}
    assert by_type["select_option"]["value"] == "msk"
    assert by_type["scroll"]["coords"] == {"x": 0, "y": 600}
    assert by_type["drag_and_drop"]["coords"] == {
        "from_x": 40,
        "from_y": 60,
        "to_x": 140,
        "to_y": 260,
    }
    assert [item["transition"] for item in payload["steps"]] == [
        "spa",
        "full",
        "full",
        "full",
        "full",
    ]


def test_hover_series_closed_by_click_survives_second_click_to_other_target() -> None:
    """Регресс триажа №1: чужой факт закрывает серию своим событием — hover
    перед кликом по другой цели материализуется при клике и НЕ дожидается
    второго клика, способного выбросить её правилом равенства целей."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu"),
            _click_fact(test_id="item", text=None),
            _click_fact(test_id="menu", text=None),
            {"type": "spa"},
        ]
    )
    assert [(step.type.value, step.targets[0].value) for step in steps] == [
        ("hover", "menu"),
        ("click", "item"),
        ("click", "menu"),
    ]
    assert steps[0].transition is Transition.NONE


def test_series_closed_by_foreign_action_keep_none_at_later_boundary() -> None:
    """Регресс триажа №2: серия закрыта своим событием (клик) с исходом none —
    чужая граница после клика своего full ей не приписывает; исход границы
    достаётся действию-владельцу."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu"),
            _click_fact(test_id="item", text=None),
            {"type": "epoch_end", "epoch": 2},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("hover", Transition.NONE),
        ("click", Transition.FULL),
    ]
    steps = collect_steps(
        [
            _scroll_fact(x=0, y=100),
            _select_fact(test_id="city-select"),
            {"type": "doc_start", "epoch": 2, "path": "/filtered.html"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("scroll", Transition.NONE),
        ("select_option", Transition.FULL),
    ]


def test_field_focus_between_hover_and_click_does_not_steal_the_significance_rule() -> None:
    """Регресс живого Chrome: focusin всегда предшествует клику по
    фокусируемому элементу (поток hover(X), field_focus, click(X) обиходен);
    открытие фокуса серию не закрывает — правило значимости наведения сравнивает
    цели и отбрасывает серию к той же цели без лишнего hover-шага."""

    steps = collect_steps(
        [
            _hover_fact(test_id="login-field", text=None),
            {"type": "field_focus", "epoch": 1, "test_id": "login-field", "label": None},
            _click_fact(test_id="login-field", text=None),
            {"type": "spa"},
        ]
    )
    assert [(step.type.value, step.targets[0].value) for step in steps] == [
        ("click", "login-field"),
    ]


# ------------------- порог выраженной остановки наведений (follow-up D-2(iii))


def test_transit_hover_closed_by_click_within_threshold_is_dropped() -> None:
    """Матрица «Транзит» (D-2(iii)): наведение за 50 мс до клика — пауза короче
    порога, серия отброшена молча: hover-шага нет, click остаётся со своим
    исходом."""

    steps = collect_steps(
        [
            _hover_fact(test_id="block", text=None, t=1000),
            _click_fact(test_id="item", text=None, t=1050),
            {"type": "spa"},
        ]
    )
    assert [step.type.value for step in steps] == ["click"]
    assert steps[0].targets[0].value == "item"
    assert steps[0].transition is Transition.SPA


def test_expressed_stop_materializes_at_threshold_boundary() -> None:
    """Матрица «Остановка», граница порога ±1 мс: дельта ровно _HOVER_STOP_MS —
    осознанное наведение материализовано перед кликом (переход none); на
    миллисекунду меньше — уже транзит, отброшен."""

    at_threshold = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=1000),
            _click_fact(test_id="item", text=None, t=1000 + _HOVER_STOP_MS),
        ]
    )
    assert [step.type.value for step in at_threshold] == ["hover", "click"]
    assert at_threshold[0].targets == (Target(TargetKind.TEST_ID, "menu"),)
    assert at_threshold[0].transition is Transition.NONE
    assert at_threshold[1].transition is Transition.NONE

    below_threshold = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=1000),
            _click_fact(test_id="item", text=None, t=1000 + _HOVER_STOP_MS - 1),
        ]
    )
    assert [step.type.value for step in below_threshold] == ["click"]


def test_threshold_measures_pause_after_last_hover_fact_of_series() -> None:
    """Метка серии — метка последнего её факта (D-2(iii)): долгая линия
    наведений даёт hover-шаг, если после ПОСЛЕДНЕГО факта до чужого действия
    прошло ≥ порога; короткий хвост серии транзитом не считается."""

    stopped = collect_steps(
        [
            _hover_fact(text="A", t=1000),
            _hover_fact(text="B", t=1100),
            _hover_fact(test_id="zone-c", text=None, t=1800),
            _click_fact(test_id="item", text=None, t=2500),
        ]
    )
    assert [step.type.value for step in stopped] == ["hover", "click"]
    assert stopped[0].targets == (Target(TargetKind.TEST_ID, "zone-c"),)

    transit_tail = collect_steps(
        [
            _hover_fact(text="A", t=1000),
            _hover_fact(text="B", t=1100),
            _hover_fact(test_id="zone-c", text=None, t=2450),
            _click_fact(test_id="item", text=None, t=2500),
        ]
    )
    assert [step.type.value for step in transit_tail] == ["click"]


def test_hover_without_timestamp_closes_as_before() -> None:
    """Матрица «Старые факты» (совместимость сегментов 2.5–2.8): факт без ключа
    t, с t=None или с нецелым t трактуется как прежде — серия материализуется
    при чужом действии; сравнение невозможно с любой стороны — прежнее
    поведение."""

    without_key = _hover_fact(test_id="menu", text=None)
    del without_key["t"]  # сегмент прошлых историй вовсе без ключа
    click_without_key = _click_fact(test_id="item", text=None)
    del click_without_key["t"]
    steps = collect_steps([without_key, click_without_key])
    assert [step.type.value for step in steps] == ["hover", "click"]

    # None и не-int t — «страница не дала»: прежнее поведение.
    steps = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=None),
            _click_fact(test_id="item", text=None, t="1050"),
        ]
    )
    assert [step.type.value for step in steps] == ["hover", "click"]

    # Метка только на одной стороне (hover с t, клик без) — прежнее поведение.
    steps = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=1000),
            _click_fact(test_id="item", text=None, t=None),
        ]
    )
    assert [step.type.value for step in steps] == ["hover", "click"]


def test_equal_targets_rule_beats_threshold_at_any_delta() -> None:
    """Матрица «Равные цели»: серия к целям клика отбрасывается прежним правилом
    значимости независимо от меток — и в транзите (< порога), и после выраженной
    остановки (≥ порога) лишний hover-шаг не множится."""

    for delta in (_HOVER_STOP_MS // 10, _HOVER_STOP_MS * 10):
        steps = collect_steps(
            [
                _hover_fact(test_id="btn", text=None, t=1000),
                _click_fact(test_id="btn", text=None, t=1000 + delta),
                {"type": "spa"},
            ]
        )
        assert [step.type.value for step in steps] == ["click"]
        assert steps[0].transition is Transition.SPA


def test_open_hover_series_materializes_at_end_of_stream_without_threshold() -> None:
    """Матрица «Конец сбора»: серия, оставшаяся открытой к концу потока,
    материализуется всегда — порог проверяет только чужое действие; наведение,
    оставшееся без закрывшего действия, шаг даёт при любой метке."""

    for t in (1000, 1000 + _HOVER_STOP_MS + 500):
        steps = collect_steps([_hover_fact(test_id="zone", text=None, t=t)])
        (hover_step,) = steps
        assert hover_step.type is StepType.HOVER
        assert hover_step.targets == (Target(TargetKind.TEST_ID, "zone"),)
        assert hover_step.transition is Transition.NONE


def test_document_boundary_materializes_hover_series_without_threshold() -> None:
    """Граница документов — не чужое действие: открытая серия материализуется
    full всегда, какой бы свежей ни была метка её последнего факта
    (кросс-документная серия невозможна — полный переход поглощает её как
    прежде); владелец у границы нет — navigate синтезируется на общих
    основаниях."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=1000),
            {"type": "doc_start", "epoch": 2, "path": "/next.html"},
        ]
    )
    assert [(step.type.value, step.transition) for step in steps] == [
        ("hover", Transition.FULL),
        ("navigate", Transition.FULL),
    ]
    assert steps[1].value == "/next.html"


def test_select_and_drag_close_hover_series_by_same_threshold() -> None:
    """Select и drag — те же чужие действия: их метки t закрывают серию по тому
    же порогу; keypress метки не несёт — закрывает серию как прежде."""

    transit_select = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=2000),
            _select_fact(test_id="city-select", t=2050),
        ]
    )
    assert [step.type.value for step in transit_select] == ["select_option"]

    stopped_select = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=2000),
            _select_fact(test_id="city-select", t=2000 + _HOVER_STOP_MS),
        ]
    )
    assert [step.type.value for step in stopped_select] == ["hover", "select_option"]

    transit_drag = collect_steps(
        [_hover_fact(test_id="menu", text=None, t=3000), _drag_fact(t=3010)]
    )
    assert [step.type.value for step in transit_drag] == ["drag_and_drop"]

    # keypress без метки: совместимость — серия материализована.
    keyed = collect_steps(
        [_hover_fact(test_id="menu", text=None, t=1000), _key_fact("Enter")]
    )
    assert [step.type.value for step in keyed] == ["hover", "keypress"]


def test_timestamped_hover_step_scenario_passes_strict_parse() -> None:
    """Метка t — транспортное поле факта: в targets[] и сериализованный сценарий
    не попадает; шаг порога строгим разбором принимается."""

    steps = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=1000),
            _click_fact(test_id="item", text=None, t=1000 + _HOVER_STOP_MS),
            {"type": "spa"},
        ]
    )
    scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)
    payload = json.loads(serialize_scenario(scenario))
    hover_payload = next(item for item in payload["steps"] if item["type"] == "hover")
    assert set(hover_payload) == {"id", "type", "targets", "transition"}
    assert all("t" not in target for step in payload["steps"] for target in step["targets"])


def test_physical_double_click_folds_constituent_clicks() -> None:
    descriptor = {"test_id": "cell", "text": None, "t": 100}
    steps = collect_steps(
        [
            _click_fact(**descriptor),
            _click_fact(**{**descriptor, "t": 140}),
            _double_click_fact(**{**descriptor, "t": 150}),
            {"type": "ready", "t": 300},
        ]
    )

    assert [step.type for step in steps] == [StepType.DOUBLE_CLICK]
    assert steps[0].targets[0] == Target(TargetKind.TEST_ID, "cell")
    assert steps[0].duration_ms == 200.0


def test_triple_click_keeps_extra_click_after_double_click() -> None:
    descriptor = {"test_id": "switcher", "text": None}
    steps = collect_steps(
        [
            _click_fact(**descriptor, detail=1, t=100),
            _double_click_fact(**descriptor, t=150),
            _click_fact(**descriptor, detail=3, t=200),
            {"type": "ready", "t": 300},
        ]
    )

    assert [step.type for step in steps] == [StepType.DOUBLE_CLICK, StepType.CLICK]
    assert steps[0].targets[0] == Target(TargetKind.TEST_ID, "switcher")
    assert steps[1].targets[0] == Target(TargetKind.TEST_ID, "switcher")


def test_spa_materialized_constituent_folds_with_transition_and_earliest_start() -> None:
    steps = collect_steps(
        [
            _click_fact(test_id="cell", text=None, t=100),
            {"type": "spa"},
            _double_click_fact(test_id="cell", text=None, t=150),
            {"type": "ready", "t": 300},
        ]
    )

    assert [step.type for step in steps] == [StepType.DOUBLE_CLICK]
    assert steps[0].transition is Transition.SPA
    assert steps[0].duration_ms == 200.0


def test_spa_constituent_preserves_transition_after_later_full_boundary() -> None:
    steps = collect_steps(
        [
            _click_fact(test_id="cell", text=None, t=100),
            {"type": "spa"},
            _double_click_fact(test_id="cell", text=None, t=150),
            {"type": "epoch_end", "epoch": 2},
        ]
    )

    assert [step.type for step in steps] == [StepType.DOUBLE_CLICK]
    assert steps[0].transition is Transition.SPA


def test_double_click_does_not_remove_earlier_single_click() -> None:
    steps = collect_steps(
        [
            _click_fact(test_id="cell", text=None, detail=1, t=100),
            _click_fact(test_id="cell", text=None, detail=1, t=1000),
            _double_click_fact(test_id="cell", text=None, t=1010),
        ]
    )
    assert [step.type for step in steps] == [StepType.CLICK, StepType.DOUBLE_CLICK]

    with_spa = collect_steps(
        [
            _click_fact(test_id="cell", text=None, detail=1, t=0),
            {"type": "spa"},
            _click_fact(test_id="cell", text=None, detail=1, t=100),
            _double_click_fact(test_id="cell", text=None, t=150),
        ]
    )
    assert [step.type for step in with_spa] == [StepType.CLICK, StepType.DOUBLE_CLICK]
    assert [step.transition for step in with_spa] == [Transition.SPA, Transition.NONE]


def test_double_click_without_constituent_facts_is_single_step() -> None:
    steps = collect_steps([_double_click_fact(test_id="cell", text=None)])
    assert [step.type for step in steps] == [StepType.DOUBLE_CLICK]


def test_fast_nested_click_pair_folds_into_one_step() -> None:
    """Матрица 2.20 «Инцидент»: быстрый двойной клик по строке списка (td, затем
    вложенная a, ~120 мс, оба detail=1, dblclick-факта нет) — один CLICK с целями
    второго клика, началом жеста первого и исходом spa по AD-5."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    text = "Handok.business_objects.mails"
    steps = collect_steps(
        [
            _click_fact(css_path=td_path, text=text, t=1000),
            _click_fact(css_path=td_path + " > a", text=text, t=1119),
            {"type": "spa"},
            {"type": "ready", "t": 1300},
        ]
    )

    (step,) = steps
    assert step.type is StepType.CLICK
    assert step.targets == (
        Target(TargetKind.TEXT, text),
        Target(TargetKind.CSS, td_path + " > a"),
    )
    assert step.transition is Transition.SPA
    assert step.duration_ms == 300.0  # начало жеста — первый клик (t=1000)


def test_slow_nested_click_pair_stays_two_steps() -> None:
    """Матрица 2.20 «Медленная пара»: дельта > 500 — два CLICK с прежними
    transition/duration (исход достаётся последнему открытому)."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    text = "Handok.business_objects.mails"
    steps = collect_steps(
        [
            _click_fact(css_path=td_path, text=text, t=1000),
            _click_fact(css_path=td_path + " > a", text=text, t=1600),
            {"type": "spa"},
            {"type": "ready", "t": 1800},
        ]
    )

    assert [step.type for step in steps] == [StepType.CLICK, StepType.CLICK]
    assert [step.transition for step in steps] == [Transition.NONE, Transition.SPA]
    assert steps[0].targets == (
        Target(TargetKind.TEXT, text),
        Target(TargetKind.CSS, td_path),
    )
    assert steps[1].targets == (
        Target(TargetKind.TEXT, text),
        Target(TargetKind.CSS, td_path + " > a"),
    )
    assert [step.duration_ms for step in steps] == [600.0, 200.0]


def test_nested_click_pair_without_timestamps_stays_two_steps() -> None:
    """Матрица 2.20 «Без меток»: t=None у любого клика пары — прежнее поведение
    «страница не дала», два CLICK."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    text = "Handok.business_objects.mails"
    for first_t, second_t in ((None, 1119), (1000, None), (None, None)):
        steps = collect_steps(
            [
                _click_fact(css_path=td_path, text=text, t=first_t),
                _click_fact(css_path=td_path + " > a", text=text, t=second_t),
            ]
        )
        assert [step.type for step in steps] == [StepType.CLICK, StepType.CLICK]


def test_nested_click_pair_with_different_text_or_css_stays_two_steps() -> None:
    """Матрица 2.20 «Разный текст / не вложенный css»: условия строгие —
    раздельные намеренные клики не сливаются; обратное вложение (a → td)
    тоже вне объёма."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    text = "Handok.business_objects.mails"
    different_text = collect_steps(
        [
            _click_fact(css_path=td_path, text=text, t=1000),
            _click_fact(css_path=td_path + " > a", text="Другая строка", t=1119),
        ]
    )
    assert [step.type for step in different_text] == [StepType.CLICK, StepType.CLICK]

    sibling_css = collect_steps(
        [
            _click_fact(css_path=td_path, text=text, t=1000),
            _click_fact(
                css_path="body > table > tr:nth-child(3) > td:nth-child(2) > a",
                text=text,
                t=1119,
            ),
        ]
    )
    assert [step.type for step in sibling_css] == [StepType.CLICK, StepType.CLICK]

    reverse_nesting = collect_steps(
        [
            _click_fact(css_path=td_path + " > a", text=text, t=1000),
            _click_fact(css_path=td_path, text=text, t=1119),
        ]
    )
    assert [step.type for step in reverse_nesting] == [StepType.CLICK, StepType.CLICK]


def test_fast_clicks_on_equal_css_paths_stay_two_steps() -> None:
    """Матрица 2.20 «Равные css-пути»: оба клика по одному элементу без
    dblclick-факта — вне объёма сворачивания, два CLICK."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    text = "Handok.business_objects.mails"
    steps = collect_steps(
        [
            _click_fact(css_path=td_path, text=text, t=1000),
            _click_fact(css_path=td_path, text=text, t=1119),
        ]
    )
    assert [step.type for step in steps] == [StepType.CLICK, StepType.CLICK]


def test_outcome_between_nested_clicks_closes_pending_before_fold() -> None:
    """Матрица 2.20 «Исход между кликами»: spa закрыл pending первого клика —
    сворачивание невозможно, два шага с прежней атрибуцией исхода."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    text = "Handok.business_objects.mails"
    steps = collect_steps(
        [
            _click_fact(css_path=td_path, text=text, t=1000),
            {"type": "spa"},
            _click_fact(css_path=td_path + " > a", text=text, t=1119),
            {"type": "ready", "t": 1300},
        ]
    )

    assert [step.type for step in steps] == [StepType.CLICK, StepType.CLICK]
    assert [step.transition for step in steps] == [Transition.SPA, Transition.NONE]
    assert [step.duration_ms for step in steps] == [119.0, 181.0]


def test_folded_click_keeps_first_click_anchor_in_chronology() -> None:
    """Свёрнутый шаг наследует якорь первого клика: прокрутка между нажатиями
    материализуется своим якорем, и хронология шагов повторяет порядок действий
    (жест начался до прокрутки), а не порядок закрытия состояний."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    text = "Handok.business_objects.mails"
    steps = collect_steps(
        [
            _click_fact(css_path=td_path, text=text, t=1000),
            _scroll_fact(x=0, y=120, t=1050),
            _click_fact(css_path=td_path + " > a", text=text, t=1119),
        ]
    )

    assert [step.type for step in steps] == [StepType.CLICK, StepType.SCROLL]
    assert steps[0].targets == (
        Target(TargetKind.TEXT, text),
        Target(TargetKind.CSS, td_path + " > a"),
    )


def test_double_click_after_folded_pair_keeps_unrelated_earlier_click() -> None:
    """Композитный поток (аманд итерации 1): клик ссылка → клик td → клик ссылка
    (свёрнутая пара) → dblclick ссылка. Составляющая, соседняя с dblclick, —
    второй клик пары (last_click_index), а не якорь свёрнутого pending:
    посторонний ранний CLICK(t=500) не удовлетворяет смежности и сохраняется;
    DOUBLE_CLICK датируется началом жеста свёрнутой пары (t=1000)."""

    td_path = "body > table > tr:nth-child(3) > td:nth-child(1)"
    link_path = td_path + " > a"
    text = "Handok.business_objects.mails"
    steps = collect_steps(
        [
            _click_fact(css_path=link_path, text=text, t=500),
            _click_fact(css_path=td_path, text=text, t=1000),
            _click_fact(css_path=link_path, text=text, t=1119),
            _double_click_fact(css_path=link_path, text=text, t=1200),
            {"type": "ready", "t": 1400},
        ]
    )

    assert [step.type for step in steps] == [StepType.CLICK, StepType.DOUBLE_CLICK]
    assert steps[0].targets == (
        Target(TargetKind.TEXT, text),
        Target(TargetKind.CSS, link_path),
    )
    assert steps[0].duration_ms == 500.0  # посторонний клик t=500 сохранён (до t=1000)
    assert steps[1].duration_ms == 400.0  # начало жеста — первый клик пары t=1000


def test_field_css_path_is_last_edit_target() -> None:
    (step,) = collect_steps(
        [
            _field_input_fact(
                "", css="div.editor", css_path="body > div:nth-child(2)"
            ),
            _field_end_fact(),
        ]
    )
    assert step.targets == (
        Target(TargetKind.CSS, "div.editor"),
        Target(TargetKind.CSS, "body > div:nth-child(2)"),
    )


def test_focus_without_input_snapshot_creates_no_edit() -> None:
    assert collect_steps([_field_focus_fact(test_id="editor"), _field_end_fact()]) == ()


def test_dialog_results_preserve_choices_prompt_empty_and_timing() -> None:
    steps = collect_steps(
        [
            _click_fact(test_id="save", text=None, t=100),
            {"type": "ready", "t": 150},
            _dialog_result_fact(accepted=True, value="", t=5000),
            {"type": "ready", "t": 5150},
            _click_fact(test_id="delete", text=None, t=5200),
            _dialog_result_fact(accepted=False, t=8000),
        ]
    )

    assert [step.type for step in steps] == [
        StepType.CLICK,
        StepType.DIALOG,
        StepType.CLICK,
        StepType.DIALOG,
    ]
    assert steps[0].duration_ms == 50.0
    assert steps[1].key == "Enter" and steps[1].value == ""
    assert steps[1].duration_ms == 150.0
    assert steps[3].key == "Escape" and steps[3].value is None
    scenario = build_scenario("/form", Viewport(width=1280, height=800), steps)
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_dialog_response_owns_navigation_transition() -> None:
    steps = collect_steps(
        [
            _click_fact(test_id="save", text=None, t=100),
            _dialog_result_fact(accepted=True, t=200),
            {"type": "spa"},
        ]
    )

    assert [step.type for step in steps] == [StepType.CLICK, StepType.DIALOG]
    assert steps[0].transition is Transition.NONE
    assert steps[1].transition is Transition.SPA


def test_type_step_preserves_before_value_from_focus() -> None:
    (step,) = collect_steps(
        [
            _field_focus_fact(test_id="cell", value="4", t=100),
            _field_input_fact("6", t=150),
            _field_end_fact(t=200),
        ]
    )

    assert step.before_value == "4"
    assert step.value == "6"
    scenario = build_scenario("/form", Viewport(width=1280, height=800), [step])
    assert scenario.schema_version == 8
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("4", "6")]
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_build_scenario_type_history_keeps_intermediate_input_states() -> None:
    """Ввод текста v8: история непрерывна по введённым значениям — промежуточные
    такты (очистка поля, набранное «FE») не теряются в опережении по before
    следующего фокуса, а before следующего шага берётся из after предыдущего."""

    targets = (Target(TargetKind.CSS, "textarea.name"),)
    steps = tuple(
        Step(
            id=str(uuid.uuid4()),
            type=StepType.TYPE,
            targets=targets,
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
    )
    scenario = build_scenario("/form", Viewport(width=1280, height=800), steps)

    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [
        ("AB CD EF", ""),
        ("", "FE"),
        ("FE", " FE DC"),
        (" FE DC", " FE DC BA"),
    ]


def test_collector_editor_state_fact_becomes_final_state() -> None:
    """Факт editor_state (срез набора чипов после мутации, 2.26) кладётся в
    editor_final_states по идентификатору редактора и шага не создаёт."""

    facts = [
        _editor_state_fact(
            editor_css_path="div.cell_editable:nth-child(15)",
            editor_values=["Синий", "Белый"],
        ),
    ]
    result = collect_result(facts)
    assert result.steps == ()
    assert len(result.editor_final_states) == 1
    editor_id, chip_set = result.editor_final_states[0]
    assert editor_id.startswith("editor-")
    assert chip_set == ("Синий", "Белый")


def test_collector_keeps_last_editor_state_per_cell() -> None:
    """При нескольких срезах одной ячейки конечным остаётся ПОСЛЕДНИЙ срез
    набора (состояние ячейки после всех кликов записи)."""

    cell = "div.cell_editable:nth-child(15)"
    facts = [
        _editor_state_fact(editor_css_path=cell, editor_values=["Синий"]),
        _editor_state_fact(editor_css_path=cell, editor_values=["Синий", "Белый"]),
    ]
    result = collect_result(facts)
    assert len(result.editor_final_states) == 1
    assert result.editor_final_states[0][1] == ("Синий", "Белый")


def test_build_scenario_final_chip_set_becomes_last_after() -> None:
    """Модель наборов (2.26): конечное after истории — захваченный финальный
    срез набора чипов (editor_final_states), а не кликнутая опция: после
    последнего клика ячейка меняет состояние без клика-свидетеля."""

    targets = (Target(TargetKind.CSS, "div.cell_editable:nth-child(15)"),)
    step1 = Step(
        id=str(uuid.uuid4()),
        type=StepType.CLICK,
        targets=targets,
        value="Синий",
        before_value=("Зеленый",),
        editor="editor-color",
    )
    step2 = Step(
        id=str(uuid.uuid4()),
        type=StepType.CLICK,
        targets=targets,
        value="Белый",
        before_value=("Синий",),
        editor="editor-color",
    )
    scenario = build_scenario(
        "/form",
        Viewport(width=1280, height=800),
        [step1, step2],
        editor_final_states={"editor-color": ("Синий", "Белый")},
    )
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [
        # after шага 1 — before шага 2 (опережение): состояние ячейки между кликами.
        (("Зеленый",), ("Синий",)),
        # after последнего шага — финальный срез, а не кликнутая опция «Белый».
        (("Синий",), ("Синий", "Белый")),
    ]


def test_build_scenario_without_final_state_keeps_clicked_option() -> None:
    """Без финального среза (нет факта editor_state — одиночная ячейка) after
    последнего действия остаётся кликнутой опцией: канон v6 сохраняется."""

    targets = (Target(TargetKind.CSS, "div.cell_editable:nth-child(15)"),)
    step1 = Step(
        id=str(uuid.uuid4()),
        type=StepType.CLICK,
        targets=targets,
        value="Синий",
        before_value=("Зеленый",),
        editor="editor-color",
    )
    step2 = Step(
        id=str(uuid.uuid4()),
        type=StepType.CLICK,
        targets=targets,
        value="Белый",
        before_value=("Синий",),
        editor="editor-color",
    )
    scenario = build_scenario(
        "/form", Viewport(width=1280, height=800), [step1, step2]
    )
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [
        (("Зеленый",), ("Синий",)),
        (("Синий",), "Белый"),
    ]


def test_collector_editor_state_single_chip_and_empty_replace_multi_set() -> None:
    """Уход чиповой ячейки из мульти-набора в одиночный чип и пустоту приходит
    строкой и заменяет устаревший набор в editor_final_states."""

    cell = "div.cell_editable:nth-child(15)"
    multi = _editor_state_fact(
        editor_css_path=cell, editor_values=["Белый", "Синий"]
    )
    single = collect_result(
        [multi, _editor_state_fact(editor_css_path=cell, editor_values="Красный")]
    )
    empty = collect_result(
        [
            multi,
            _editor_state_fact(editor_css_path=cell, editor_values="Красный"),
            _editor_state_fact(editor_css_path=cell, editor_values=""),
        ]
    )
    assert single.editor_final_states == ((single.editor_final_states[0][0], "Красный"),)
    assert empty.editor_final_states == ((empty.editor_final_states[0][0], ""),)


def test_build_scenario_final_single_chip_replaces_stale_multi_set() -> None:
    """Финальный срез одиночного чипа перекрывает устаревший мульти-набор
    истории: после последнего шага становится записанный «Красный», а не
    застрявший набор A."""

    cell = Target(TargetKind.CSS, "div.cell_editable:nth-child(15)")
    cross = Target(TargetKind.CSS, "div.cell_editable:nth-child(15) i.mdi-close-circle")
    option = Target(TargetKind.TEXT, "Красный")
    steps = [
        Step(
            id=str(uuid.uuid4()),
            type=StepType.CLICK,
            targets=(cross, cell),
            value="",
            before_value=("Белый", "Синий"),
            editor="editor-color",
        ),
        Step(
            id=str(uuid.uuid4()),
            type=StepType.CLICK,
            targets=(cross, cell),
            value="",
            before_value="Синий",
            editor="editor-color",
        ),
        Step(
            id=str(uuid.uuid4()),
            type=StepType.CLICK,
            targets=(option, cell),
            value="Красный",
            before_value="",
            editor="editor-color",
        ),
    ]
    scenario = build_scenario(
        "/form",
        Viewport(width=1280, height=800),
        steps,
        editor_final_states={"editor-color": "Красный"},
    )
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [
        (("Белый", "Синий"), "Синий"),
        ("Синий", ""),
        ("", "Красный"),
    ]


def test_editor_histories_are_grouped_per_element_and_append_values() -> None:
    facts = [
        _field_focus_fact(test_id="cell", value="4", t=100),
        _field_input_fact("6", t=150),
        _field_end_fact(t=200),
        _field_focus_fact(test_id="cell", value="6", t=300),
        _field_input_fact("9", t=350),
        _field_end_fact(t=400),
        _field_focus_fact(test_id="other", value="x", t=500),
        _field_input_fact("y", t=550),
        _field_end_fact(t=600),
    ]

    steps = collect_steps(facts)
    scenario = build_scenario("/form", Viewport(width=1280, height=800), steps)

    assert steps[0].editor is not None and steps[0].editor == steps[1].editor
    assert steps[2].editor != steps[0].editor
    assert [
        [(change.before, change.after) for change in editor.history]
        for editor in scenario.editors
    ] == [[("4", "6"), ("6", "9")], [("x", "y")]]
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_editor_id_is_stable_across_record_segments() -> None:
    first = collect_steps(
        [_field_focus_fact(test_id="cell"), _field_input_fact("6")]
    )[0]
    other = collect_steps(
        [_field_focus_fact(test_id="other"), _field_input_fact("y")]
    )[0]
    repeated = collect_steps(
        [_field_focus_fact(test_id="cell"), _field_input_fact("6")]
    )[0]

    assert first.editor == repeated.editor
    assert first.editor != other.editor


def test_choice_clicks_join_active_cell_history_without_modal_buttons() -> None:
    cell_path = "body > main > div:nth-child(2)"
    steps = collect_steps(
        [
            _double_click_fact(test_id="cell", editor_css_path=cell_path, t=100),
            _field_focus_fact(
                test_id="editor", value="4", editor_css_path=cell_path, t=150
            ),
            _field_input_fact("6", test_id="editor", editor_css_path=cell_path, t=200),
            _field_end_fact(t=250),
            _click_fact(text="Открыть", choice_list=True, t=300),
            _click_fact(text="шоколадное", choice_value="шоколадное", t=350),
            _click_fact(text="ванильное", choice_value="ванильное", t=400),
            _click_fact(text="OK", t=450),
        ]
    )

    scenario = build_scenario("/form", Viewport(width=1280, height=800), steps)

    type_step = next(step for step in steps if step.type is StepType.TYPE)
    choices = [step for step in steps if step.value in {"шоколадное", "ванильное"}]
    assert [step.type for step in choices] == [StepType.CLICK, StepType.CLICK]
    assert {step.editor for step in [type_step, *choices]} == {type_step.editor}
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("4", "6"), ("6", "шоколадное"), ("шоколадное", "ванильное")]
    assert scenario.steps[-1].value is None and scenario.steps[-1].editor is None
    assert parse_scenario(serialize_scenario(scenario)) == scenario
    assert type_step.editor is not None


def test_choice_history_uses_exact_cell_and_preserves_before_after() -> None:
    cell_path = "body > main > div:nth-child(2)"
    result = collect_result(
        [
            _click_fact(
                text="Открыть",
                choice_list=True,
                editor_css_path=cell_path,
                editor_value="ванильное",
                t=100,
            ),
            _click_fact(
                text="шоколадное",
                choice_value="шоколадное",
                choice_before="ванильное",
                choice_kind="radio",
                t=150,
            ),
        ]
    )
    scenario = build_scenario(
        "/form",
        Viewport(width=1280, height=800),
        result.steps,
        editor_targets=dict(result.editor_targets),
    )

    choice = result.steps[-1]
    assert choice.before_value == "ванильное"
    assert choice.value == "шоколадное"
    assert choice.editor is not None
    assert scenario.editors[0].targets == (Target(TargetKind.CSS, cell_path),)
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("ванильное", "шоколадное")]


def test_checkbox_and_native_select_record_actual_transitions() -> None:
    """Переходы чекбокса и нативного селекта записываются фактическими before/
    after; чекбокс несёт СВОЙ css-путь ячейки, поэтому его история живёт под
    собственным редактором, а не под последним открытым (прогон #4, 2026-12-24:
    булев клик без пути ячейки писали чужую историю — см. тест на заморозку)."""

    cell_path = "body > main > div:nth-child(2)"
    checkbox_path = "body > main > div:nth-child(3)"
    result = collect_result(
        [
            _double_click_fact(test_id="cell", editor_css_path=cell_path, t=50),
            _click_fact(
                text="Красный",
                choice_value="true",
                choice_before="false",
                choice_kind="checkbox",
                editor_css_path=checkbox_path,
                t=100,
            ),
            _select_fact(
                test_id="city-select",
                value="msk",
                before_value="",
                t=150,
            ),
        ]
    )
    steps = result.steps
    scenario = build_scenario(
        "/form",
        Viewport(width=1280, height=800),
        steps,
        editor_targets=dict(result.editor_targets),
    )

    checkbox = next(step for step in steps if step.type is StepType.CLICK)
    native = next(step for step in steps if step.type is StepType.SELECT_OPTION)
    assert (checkbox.before_value, checkbox.value) == ("false", "true")
    assert (native.before_value, native.value) == ("", "msk")
    assert scenario.editors[0].targets == (Target(TargetKind.CSS, checkbox_path),)
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("false", "true")]
    assert [
        (change.before, change.after) for change in scenario.editors[1].history
    ] == [("", "msk")]


def test_choice_without_active_editor_stays_an_ordinary_click() -> None:
    (step,) = collect_steps([_click_fact(text="Красный", choice_value="Красный")])

    assert step.value is None and step.editor is None
    assert build_scenario(
        "/form", Viewport(width=1280, height=800), [step]
    ).editors == ()


def test_clear_affordance_joins_the_value_chain() -> None:
    """2.26/AC5: клик по крестику очистки внутри редактируемой ячейки — член
    цепочки значений. Контролом выбора он не является и choice_value не несёт,
    но обнуляет редактор: без этой ветки пустое состояние в историю не попадает
    и повтор не умеет его вернуть."""

    (step,) = collect_steps(
        [
            _click_fact(
                text=None,
                css="i.mdi-close-circle",
                editor_css_path="body > div.cell_editable",
                editor_value="Зеленый",
                editor_clear=True,
            )
        ]
    )

    assert step.value == "" and step.editor is not None
    assert step.before_value == "Зеленый"
    scenario = build_scenario("/table", Viewport(width=1280, height=800), [step])
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("Зеленый", "")]


def test_clear_affordance_outside_editor_stays_an_ordinary_click() -> None:
    """Стирание вне редактируемой ячейки (вьюэтовский clearable чужого поля)
    членом цепочки не становится: шаг остаётся обычным кликом."""

    (step,) = collect_steps(
        [_click_fact(text=None, css="i.v-icon--clickable", editor_clear=True)]
    )

    assert step.value is None and step.editor is None


def test_checked_option_click_toggles_chip_off_in_value_chain() -> None:
    """2.26: клик по уже выбранной опции поповера снимает выбор (toggle-off).
    Состояние ячейки после клика — пустое, а «до» берётся из памяти редактора,
    которую ведёт предыдущий жест; без этого история получала самопереход
    «Красный → Красный» и теряла пустое состояние."""

    steps = collect_steps(
        [
            _double_click_fact(
                text="Красный",
                editor_css_path="body > div.cell_editable",
                editor_value="Красный",
            ),
            _click_fact(
                text="Красный",
                choice_value="Красный",
                choice_checked=True,
                choice_list=True,
                t=100,
            ),
            _click_fact(
                text="Зеленый",
                choice_value="Зеленый",
                choice_checked=False,
                choice_list=True,
                t=200,
            ),
        ]
    )
    clicks = [step for step in steps if step.type is StepType.CLICK]

    assert [step.value for step in clicks] == ["", "Зеленый"]
    assert [step.before_value for step in clicks] == ["Красный", ""]
    assert all(step.editor is not None for step in clicks)
    scenario = build_scenario("/table", Viewport(width=1280, height=800), steps)
    restored = parse_scenario(serialize_scenario(scenario))
    assert [
        (change.before, change.after) for change in restored.editors[0].history
    ] == [("Красный", ""), ("", "Зеленый")]


def test_checked_option_click_removes_option_from_chip_set() -> None:
    """2.26: снятие выбранной опции мульти-ячейки убирает её из набора:
    «до» — набор с чипом, «после» — оставшийся одиночный чип."""

    steps = collect_steps(
        [
            _click_fact(
                text=None,
                css="#multi-cell",
                editor_css_path="body > div.multi",
                editor_values=["Красный", "Белый"],
            ),
            _click_fact(
                text="Красный",
                choice_value="Красный",
                choice_checked=True,
                choice_list=True,
                t=100,
            ),
        ]
    )
    click = [step for step in steps if step.type is StepType.CLICK][-1]

    assert click.value == "Белый"
    assert click.before_value == ("Красный", "Белый")
    assert click.editor is not None


def test_unchecked_option_click_uses_remembered_before() -> None:
    """2.26: обычный выбор другой опции (choice_checked=False) берёт «до» из
    памяти редактора, а не из choice_before — память знает текущее состояние
    после предыдущих действий с ячейкой."""

    steps = collect_steps(
        [
            _double_click_fact(
                text="Красный",
                editor_css_path="body > div.cell_editable",
                editor_value="Красный",
            ),
            _click_fact(
                text="Зеленый",
                choice_value="Зеленый",
                choice_checked=False,
                choice_before="Красный",
                choice_list=True,
            ),
        ]
    )
    click = [step for step in steps if step.type is StepType.CLICK][-1]

    assert click.value == "Зеленый"
    assert click.before_value == "Красный"


def test_empty_value_survives_the_record_round_trip() -> None:
    """2.26/AC5: записанный сценарий обязан перечитываться тем же контрактом.

    Пины выше гоняют collect_steps и build_scenario по отдельности и потому
    не ловили асимметрию записи и разбора: сборщик выдавал пустое value на
    click-шаге, а _parse_value его отвергал, — сценарий записывался и не
    запускался. Проверка держит обе стороны в одном тесте."""

    steps = collect_steps(
        [
            _click_fact(
                text=None,
                css="i.mdi-close-circle",
                editor_css_path="body > div.cell_editable",
                editor_value="Зеленый",
                editor_clear=True,
            ),
            _click_fact(
                text="Красный",
                choice_value="Красный",
                editor_css_path="body > div.cell_editable",
                editor_value="",
            ),
        ]
    )
    scenario = build_scenario("/table", Viewport(width=1280, height=800), steps)

    restored = parse_scenario(serialize_scenario(scenario))

    assert [
        (change.before, change.after) for change in restored.editors[0].history
    ] == [("Зеленый", ""), ("", "Красный")]
    assert [step.value for step in restored.steps] == ["", "Красный"]


def test_actions_between_value_choices_are_kept_as_ordered_steps() -> None:
    """2.26/AC2: действия между выборками значений (в том числе «Сохранить»)
    сохраняются шагами сценария в исходном порядке и не привязываются к
    редактору; история редактора при этом остаётся цепочкой значений, а не
    журналом действий. Не нажатое действие просто отсутствует в шагах —
    запись фиксирует фактически случившееся."""

    steps = collect_steps(
        [
            _click_fact(
                text="шоколадное",
                choice_value="шоколадное",
                choice_before="ванильное",
                editor_css_path="body > div.cell_editable",
                editor_value="ванильное",
                t=100,
            ),
            _click_fact(text="Сохранить", css="button.save", t=200),
            _click_fact(
                text="ванильное",
                choice_value="ванильное",
                editor_css_path="body > div.cell_editable",
                editor_value="шоколадное",
                t=300,
            ),
        ]
    )

    assert [step.type for step in steps] == [StepType.CLICK] * 3
    assert [step.value for step in steps] == ["шоколадное", None, "ванильное"]
    assert [step.editor is not None for step in steps] == [True, False, True]
    scenario = build_scenario("/table", Viewport(width=1280, height=800), steps)
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("ванильное", "шоколадное"), ("шоколадное", "ванильное")]


def _save_click_fact(**overrides: object) -> dict[str, object]:
    """Клик-триггер сохранения v8: кнопка с подписью «Сохранить» (реестр
    триггеров collector'а)."""

    return _click_fact(label="Сохранить", text="Сохранить", **overrides)


def _save_response_fact(status: int, t: int) -> dict[str, object]:
    """Факт ответа xhr/fetch после клика-триггера (platform.session)."""

    return {"type": "save_response", "status": status, "t": t}


def test_collector_save_trigger_resolves_outcome_from_response() -> None:
    """Слой сохранений v8: исход события — по статусу первого xhr/fetch-ответа
    после клика-триггера (успех 200–399, иначе отказ); timestamp — ответ."""

    result = collect_result(
        [
            _click_fact(t=100, test_id="edit"),
            _save_click_fact(t=200),
            _save_response_fact(200, 260),
            _save_click_fact(t=300),
            _save_response_fact(500, 360),
        ]
    )

    assert [(save.step, save.outcome) for save in result.saves] == [
        (1, "success"),
        (2, "failure"),
    ]
    assert result.saves[0].timestamp == 260.0
    assert any(
        target.kind is TargetKind.LABEL and target.value == "Сохранить"
        for target in result.saves[0].targets
    )


def test_collector_save_without_response_stays_unknown() -> None:
    """Клик-триггер без ответа к концу потока — исход unknown: история после
    него не считается оформленной."""

    result = collect_result([_click_fact(t=100), _save_click_fact(t=200)])

    assert [(save.step, save.outcome) for save in result.saves] == [(1, "unknown")]


def test_collector_save_response_without_trigger_is_ignored() -> None:
    """Ответ xhr/fetch без ожидания (чтение портала) ни к чему не относим:
    событий сохранения нет."""

    result = collect_result([_click_fact(t=100), _save_response_fact(200, 150)])

    assert result.saves == ()


def test_collector_save_trigger_matches_text_only_button() -> None:
    """Прогон #4: кнопка «Сохранить» портала не несёт ни aria-label, ни <label>
    — подпись приходит TEXT-целью. Реестр триггеров должен ловить и такой клик,
    иначе слой сохранений инертен на живой записи (153 save_response и ноль
    событий сохранения)."""

    result = collect_result(
        [
            _click_fact(t=100),
            _click_fact(text="Сохранить", css="button.save", t=200),
            _save_response_fact(200, 260),
        ]
    )

    assert [(save.step, save.outcome) for save in result.saves] == [(1, "success")]
    assert any(
        target.kind is TargetKind.TEXT and target.value == "Сохранить"
        for target in result.saves[0].targets
    )


def test_collector_boolean_choice_outside_cell_does_not_pollute_active_editor() -> None:
    """Прогон #4: чекбокс без css-пути ячейки (поповер) отдаёт булево
    checked-состояние — это состояние контрола, а не значение колонки последнего
    открытого редактора. Такой клик остаётся обычным кликом и не пишет
    'true'/'false' в историю набора чипов (иначе цепочка запрашивала у
    мульти-ячейки состояние 'true' и реплей срывал итерацию); опция с именем —
    остаётся у последнего открытого редактора."""

    result = collect_result(
        [
            _click_fact(
                t=100,
                editor_css_path="body > div.cell_color",
                editor_values=["Красный", "Синий"],
                editor_value="Красный Синий",
            ),
            _click_fact(
                t=200,
                text=None,
                css="input.checkbox",
                choice_value="false",
                choice_before="true",
            ),
            _click_fact(t=300, text="Синий", choice_value="Синий"),
        ]
    )

    assert result.steps[1].editor is None
    assert result.steps[1].value is None
    assert result.steps[2].editor is not None
    assert result.steps[2].value == "Синий"
    scenario = build_scenario("/table", Viewport(width=1280, height=800), result.steps)
    assert [
        (change.before, change.after)
        for editor in scenario.editors
        for change in editor.history
    ] == [(("Красный", "Синий"), "Синий")]


def test_build_scenario_gates_history_inside_failed_save_interval() -> None:
    """Слой сохранений v8: правка внутри интервала, закрытого кликом-триггером
    с неуспехом (до ближайшего успешного сохранения), в историю не входит —
    новая история при неуспехе не начинается; записи до срыва получают
    метку успешного сохранения."""

    steps = (
        Step(
            id="s0",
            type=StepType.TYPE,
            value="30",
            before_value="20",
            editor="editor-age",
        ),
        Step(
            id="s1",
            type=StepType.TYPE,
            value="8",
            before_value="30",
            editor="editor-age",
        ),
        Step(id="s2", type=StepType.CLICK, targets=(Target(TargetKind.LABEL, "Сохранить"),)),
        Step(
            id="s3",
            type=StepType.TYPE,
            value="85",
            before_value="8",
            editor="editor-age",
        ),
        Step(id="s4", type=StepType.CLICK, targets=(Target(TargetKind.LABEL, "Сохранить"),)),
    )
    saves = (
        SaveEvent(
            step=2,
            targets=(Target(TargetKind.LABEL, "Сохранить"),),
            timestamp=1.0,
            outcome="failure",
        ),
        SaveEvent(
            step=4,
            targets=(Target(TargetKind.LABEL, "Сохранить"),),
            timestamp=2.0,
            outcome="success",
        ),
    )

    scenario = build_scenario(
        "/index.html", Viewport(width=1280, height=800), steps, saves=saves
    )

    # ``saved`` — индекс события в saves (успех — saves[1]), а не индекс шага.
    assert [
        (change.before, change.after, change.saved)
        for change in scenario.editors[0].history
    ] == [("20", "30", 1), ("30", "8", 1)]
    assert scenario.saves == saves


def test_build_scenario_without_saves_keeps_whole_history() -> None:
    """Совместимость v1–v7: без событий сохранения история строится целиком,
    метка ``saved`` не проставляется."""

    steps = (
        Step(
            id="s0",
            type=StepType.TYPE,
            value="30",
            before_value="20",
            editor="editor-age",
        ),
        Step(
            id="s1",
            type=StepType.TYPE,
            value="8",
            before_value="30",
            editor="editor-age",
        ),
        Step(id="s2", type=StepType.CLICK, targets=(Target(TargetKind.LABEL, "Сохранить"),)),
        Step(
            id="s3",
            type=StepType.TYPE,
            value="85",
            before_value="8",
            editor="editor-age",
        ),
        Step(id="s4", type=StepType.CLICK, targets=(Target(TargetKind.LABEL, "Сохранить"),)),
    )

    scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)

    assert [
        (change.before, change.after, change.saved)
        for change in scenario.editors[0].history
    ] == [("20", "30", None), ("30", "8", None), ("8", "85", None)]
    assert scenario.saves == ()


def test_collector_folded_fast_save_click_keeps_valid_step_index_and_roundtrips() -> None:
    """Быстрый двойной вложенный клик по «Сохранить» сворачивается в один шаг:
    событие сохранения ссылается на индекс этого шага (< len(steps)), не
    перезаписывается статусом unknown и переживает serialize → parse."""

    result = collect_result(
        [
            _click_fact(
                t=100,
                label="Сохранить",
                text="Сохранить",
                css="button.save",
                css_path="body > div > button.save",
            ),
            _click_fact(
                t=180,
                label="Сохранить",
                text="Сохранить",
                css="span.save-label",
                css_path="body > div > button.save > span.save-label",
            ),
            _save_response_fact(200, 240),
        ]
    )

    assert len(result.steps) == 1
    assert [(save.step, save.outcome) for save in result.saves] == [(0, "success")]
    scenario = build_scenario(
        "/index.html",
        Viewport(width=1280, height=800),
        result.steps,
        saves=result.saves,
    )
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_collector_double_clicked_save_rebinds_anchor_to_double_click_step() -> None:
    """Двойной клик по «Сохранить» поглощает составляющий клик в шаг
    double_click: событие сохранения переносится на якорь double_click, а не
    указывает за границы массива шагов."""

    result = collect_result(
        [
            _click_fact(t=100, label="Сохранить", text="Сохранить", css="button.save"),
            _double_click_fact(
                t=160, label="Сохранить", text="Сохранить", css="button.save"
            ),
            _save_response_fact(200, 240),
        ]
    )

    assert len(result.steps) == 1
    assert result.steps[0].type is StepType.DOUBLE_CLICK
    assert [(save.step, save.outcome) for save in result.saves] == [(0, "success")]
    scenario = build_scenario(
        "/index.html",
        Viewport(width=1280, height=800),
        result.steps,
        saves=result.saves,
    )
    assert parse_scenario(serialize_scenario(scenario)) == scenario


def test_collector_save_response_filters_method_and_timing() -> None:
    """Сопоставление save_response учитывает HTTP-метод, время инициации
    запроса и окно ожидания: GET/OPTIONS и pre-click in-flight POST не
    перехватывают клик, просроченный немой клик не крадёт чужой POST, а
    конкурентные ответы ложатся на свои клики по request_t."""

    result = collect_result(
        [
            _save_click_fact(t=1_000),
            # Чтение и preflight после клика игнорируются.
            {"type": "save_response", "status": 200, "method": "GET", "t": 1_020, "request_t": 1_010},
            {"type": "save_response", "status": 204, "method": "OPTIONS", "t": 1_025, "request_t": 1_015},
            # In-flight POST, начавшийся до клика, не должен закрыть ожидание.
            {"type": "save_response", "status": 500, "method": "POST", "t": 1_030, "request_t": 800},
            # Реальный ответ на первый клик.
            {"type": "save_response", "status": 200, "method": "POST", "t": 1_200, "request_t": 1_040},
            # Немой клик (кнопка не послала запрос) + через 40 с посторонний POST.
            _save_click_fact(t=2_000),
            {"type": "save_response", "status": 200, "method": "POST", "t": 42_500, "request_t": 42_000},
            # Два клика подряд: первый немой (50_000), второй шлёт POST (52_020).
            _save_click_fact(t=50_000),
            _save_click_fact(t=52_000),
            {"type": "save_response", "status": 201, "method": "PUT", "t": 52_150, "request_t": 52_020},
        ]
    )

    assert [(save.step, save.outcome) for save in result.saves] == [
        (0, "success"),
        (1, "unknown"),
        (2, "unknown"),
        (3, "success"),
    ]


def test_collector_save_response_before_initial_doc_start_does_not_create_navigate() -> None:
    """Фоновый save_response до стартового doc_start в stream_from_open=True не
    считается фактом документа и не порождает ложный шаг navigate."""

    result = collect_result(
        [
            {"type": "save_response", "status": 200, "method": "POST", "t": 50},
            {"type": "doc_start", "epoch": 1, "path": "/table", "t": 100},
            _click_fact(t=200),
        ],
        stream_from_open=True,
    )

    assert [step.type for step in result.steps] == [StepType.CLICK]


def test_collector_editor_state_and_dblclick_preserve_growing_chip_set() -> None:
    """Пункт 1: факты editor_state обновляют текущую память редактора, а не
    только финальный срез; быстрые клики опций и dblclick по мульти-ячейке
    сохраняют растущий набор чипов в before_value и истории сценария."""

    cell = "body > div > div:nth-child(15)"
    result = collect_result(
        [
            _double_click_fact(
                text=None,
                css="div.cell_editable",
                editor_css_path=cell,
                editor_value="",
                t=50,
            ),
            _click_fact(text="Красный", choice_value="Красный", t=100),
            _click_fact(text="Зеленый", choice_value="Зеленый", t=200),
            _editor_state_fact(
                editor_css_path=cell,
                editor_values=["Красный", "Зеленый"],
                t=220,
            ),
            _click_fact(text="Синий", choice_value="Синий", t=300),
            # Следующий клик приходит до очередного editor_state — растущий
            # кортеж всё равно удерживается, а не затирается строкой "Синий".
            _click_fact(text="Белый", choice_value="Белый", t=400),
            _editor_state_fact(
                editor_css_path=cell,
                editor_values=["Красный", "Зеленый", "Синий", "Белый"],
                t=450,
            ),
        ]
    )

    clicks = [step for step in result.steps if step.type is StepType.CLICK]
    assert [step.before_value for step in clicks] == [
        "",
        "Красный",
        ("Красный", "Зеленый"),
        ("Красный", "Зеленый", "Синий"),
    ]
    scenario = build_scenario(
        "/table",
        Viewport(width=1280, height=800),
        result.steps,
        editor_targets=dict(result.editor_targets),
        editor_final_states=dict(result.editor_final_states),
    )
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [
        ("", "Красный"),
        ("Красный", ("Красный", "Зеленый")),
        (("Красный", "Зеленый"), ("Красный", "Зеленый", "Синий")),
        (
            ("Красный", "Зеленый", "Синий"),
            ("Красный", "Зеленый", "Синий", "Белый"),
        ),
    ]

    # dblclick по уже заполненной мульти-ячейке берёт editor_values-кортеж,
    # а не склеенную строку editor_value.
    reopen = collect_result(
        [
            _double_click_fact(
                text="Красный Зеленый",
                css="div.cell_editable",
                editor_css_path=cell,
                editor_value="Красный Зеленый",
                editor_values=["Красный", "Зеленый"],
                t=100,
            ),
            _click_fact(text="Синий", choice_value="Синий", t=200),
        ]
    )
    assert reopen.steps[1].before_value == ("Красный", "Зеленый")


def test_collector_boolean_noop_click_does_not_create_editor_transition() -> None:
    """Пункт 2: булев клик без смены состояния (before == after, например
    клик по обёртке label без переключения input) не создаёт ложную запись
    false→false в истории. Внутри редактируемой ячейки (.cell_editable) сам
    сырой клик по обёртке также не материализуется (иначе повтор кликает в
    центр label и переключает input до шага цепочки), не поглощая при этом
    предшествующий обычный клик; вне ячейки сырой клик остаётся без редактора."""

    cell = "body > div > div:nth-child(16)"
    result = collect_result(
        [
            _click_fact(
                text=None,
                css="label.wrapper",
                editor_css_path=cell,
                choice_value="false",
                choice_before="false",
                t=100,
            ),
            _click_fact(
                text=None,
                css="input.checkbox",
                editor_css_path=cell,
                choice_value="true",
                choice_before="false",
                t=200,
            ),
        ]
    )

    assert len(result.steps) == 1
    assert result.steps[0].editor is not None
    assert result.steps[0].before_value == "false"
    assert result.steps[0].value == "true"

    scenario = build_scenario(
        "/table",
        Viewport(width=1280, height=800),
        result.steps,
        editor_targets=dict(result.editor_targets),
    )
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("false", "true")]

    # Отбрасываемый булев noop внутри ячейки не поглощает предшествующий
    # быстрый родительский клик через _is_fast_nested_click.
    kept_parent = collect_result(
        [
            _click_fact(
                text="Флаг",
                css="div.cell_editable",
                css_path=cell,
                t=100,
            ),
            _click_fact(
                text="Флаг",
                css="label.wrapper",
                css_path=f"{cell} > label.wrapper",
                editor_css_path=cell,
                choice_value="false",
                choice_before="false",
                t=150,
            ),
        ]
    )
    assert len(kept_parent.steps) == 1
    assert kept_parent.steps[0].targets[-1] == Target(TargetKind.CSS, cell)

    # Вне редактируемой ячейки булев noop не привязывается к редактору, но
    # остаётся обычным кликом.
    outside = collect_result(
        [
            _click_fact(
                text=None,
                css="label.standalone",
                choice_value="false",
                choice_before="false",
                t=100,
            ),
        ]
    )
    assert len(outside.steps) == 1
    assert outside.steps[0].editor is None
    assert outside.steps[0].value is None
    assert outside.steps[0].before_value is None


def test_collector_hover_on_active_field_or_same_cell_is_dropped_during_typing() -> None:
    """Наведение на само поле ввода или обёртку внутри той же редактируемой
    ячейки (например, label.wrapper вокруг textarea) при вводе и закрытии
    периода (Enter, field_end, конец потока) не порождает лишний шаг hover,
    даже если пауза ≥ _HOVER_STOP_MS; наведение на другую ячейку сохраняется."""

    cell = "body > div > div:nth-child(12)"
    other_cell = "body > div > div:nth-child(13)"
    textarea_path = f"{cell} > label.wrapper > textarea.input"
    wrapper_path = f"{cell} > label.wrapper"

    # 1) Наведение на обёртку внутри той же ячейки до ввода и перед Enter.
    steps = collect_steps(
        [
            _field_focus_fact(
                css="textarea.input",
                css_path=textarea_path,
                editor_css_path=cell,
                value="",
                t=100,
            ),
            _hover_fact(
                text=None,
                css="label.wrapper",
                css_path=wrapper_path,
                t=200,
            ),
            _field_input_fact(
                "Привет",
                css="textarea.input",
                css_path=textarea_path,
                editor_css_path=cell,
                t=200 + _HOVER_STOP_MS + 100,
            ),
            _hover_fact(
                text=None,
                css="label.wrapper",
                css_path=wrapper_path,
                t=200 + _HOVER_STOP_MS + 200,
            ),
            _key_fact("Enter", t=200 + 2 * _HOVER_STOP_MS + 300),
        ]
    )
    assert [step.type for step in steps] == [StepType.TYPE, StepType.KEYPRESS]
    assert steps[0].value == "Привет"
    assert steps[1].key == "Enter"

    # 2) Наведение на обёртку той же ячейки перед field_end или концом потока
    # также не утекает в отдельный hover-шаг.
    blurred = collect_steps(
        [
            _field_focus_fact(
                css="textarea.input",
                css_path=textarea_path,
                editor_css_path=cell,
                value="",
                t=100,
            ),
            _field_input_fact(
                "Текст",
                css="textarea.input",
                css_path=textarea_path,
                editor_css_path=cell,
                t=200,
            ),
            _hover_fact(
                text=None,
                css="label.wrapper",
                css_path=wrapper_path,
                t=300,
            ),
            _field_end_fact(t=300 + _HOVER_STOP_MS + 100),
        ]
    )
    assert [step.type for step in blurred] == [StepType.TYPE]

    # 3) Поле с placeholder без css_path: hover-факт placeholder не несёт, но
    # совпадающие цели поля всё равно распознаются как наведение на то же поле.
    placeholder_only = collect_steps(
        [
            _hover_fact(text=None, css="input.search", t=100),
            _field_input_fact(
                "запрос",
                placeholder="Поиск",
                css="input.search",
                t=100 + _HOVER_STOP_MS + 100,
            ),
            _field_end_fact(t=100 + _HOVER_STOP_MS + 200),
        ]
    )
    assert [step.type for step in placeholder_only] == [StepType.TYPE]

    # 4) Наведение на другую ячейку таблицы при паузе ≥ порога сохраняется.
    other_hover = collect_steps(
        [
            _field_focus_fact(
                css="textarea.input",
                css_path=textarea_path,
                editor_css_path=cell,
                value="",
                t=100,
            ),
            _hover_fact(
                text=None,
                css="label.wrapper",
                css_path=f"{other_cell} > label.wrapper",
                t=200,
            ),
            _field_input_fact(
                "Привет",
                css="textarea.input",
                css_path=textarea_path,
                editor_css_path=cell,
                t=200 + _HOVER_STOP_MS,
            ),
            _field_end_fact(t=200 + _HOVER_STOP_MS + 50),
        ]
    )
    assert [step.type for step in other_hover] == [StepType.HOVER, StepType.TYPE]


def test_collector_field_input_and_key_apply_hover_stop_threshold() -> None:
    """Чужое наведение перед field_input и управляющей клавишей с меткой t
    проверяется общим порогом _HOVER_STOP_MS; клавиша без t сохраняет прежнюю
    материализацию."""

    transit_input = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=1000),
            _field_input_fact(
                "а",
                test_id="search",
                t=1000 + _HOVER_STOP_MS - 1,
            ),
            _field_end_fact(t=1000 + _HOVER_STOP_MS + 50),
        ]
    )
    assert [step.type for step in transit_input] == [StepType.TYPE]

    paused_input = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=1000),
            _field_input_fact(
                "а",
                test_id="search",
                t=1000 + _HOVER_STOP_MS,
            ),
            _field_end_fact(t=1000 + _HOVER_STOP_MS + 50),
        ]
    )
    assert [step.type for step in paused_input] == [StepType.HOVER, StepType.TYPE]

    transit_key = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=2000),
            _key_fact("Enter", t=2000 + _HOVER_STOP_MS - 1),
        ]
    )
    assert [step.type for step in transit_key] == [StepType.KEYPRESS]

    paused_key = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=2000),
            _key_fact("Enter", t=2000 + _HOVER_STOP_MS),
        ]
    )
    assert [step.type for step in paused_key] == [StepType.HOVER, StepType.KEYPRESS]

    legacy_key_without_t = collect_steps(
        [
            _hover_fact(test_id="menu", text=None, t=2000),
            _key_fact("Enter"),
        ]
    )
    assert [step.type for step in legacy_key_without_t] == [
        StepType.HOVER,
        StepType.KEYPRESS,
    ]


def test_collector_same_css_path_drops_hover_and_absorbs_dblclick_despite_class_change() -> None:
    """Динамический класс на том же узле DOM (например, .cell_freeze_left на
    ячейке таблицы) не мешает отбрасывать предшествующий hover и поглощать
    составляющий click в double_click; hover на родителя и медленный клик
    (> _FAST_CLICK_WINDOW_MS) по-прежнему сохраняются."""

    cell = "body > div > div:nth-child(12)"

    # 1) hover без .cell_freeze_left перед dblclick того же узла с .cell_freeze_left.
    hover_then_dbl = collect_steps(
        [
            _hover_fact(
                text=None,
                css="div.cell_pinned.cell_editable.text",
                css_path=cell,
                t=1000,
            ),
            _double_click_fact(
                text=None,
                css="div.cell_pinned.cell_editable.text.cell_freeze_left",
                css_path=cell,
                editor_css_path=cell,
                t=1000 + _HOVER_STOP_MS + 200,
            ),
        ]
    )
    assert [step.type for step in hover_then_dbl] == [StepType.DOUBLE_CLICK]

    # 2) Быстрый составляющий клик без .cell_freeze_left поглощается dblclick
    # того же узла с .cell_freeze_left; медленный клик остаётся отдельным.
    fast_pair = collect_steps(
        [
            _click_fact(
                text=None,
                css="div.cell_pinned.cell_editable.text",
                css_path=cell,
                editor_css_path=cell,
                t=1000,
            ),
            _double_click_fact(
                text=None,
                css="div.cell_pinned.cell_editable.text.cell_freeze_left",
                css_path=cell,
                editor_css_path=cell,
                t=1391,
            ),
        ]
    )
    assert [step.type for step in fast_pair] == [StepType.DOUBLE_CLICK]

    slow_pair = collect_steps(
        [
            _click_fact(
                text=None,
                css="div.cell_pinned.cell_editable.text",
                css_path=cell,
                editor_css_path=cell,
                t=1000,
            ),
            _double_click_fact(
                text=None,
                css="div.cell_pinned.cell_editable.text.cell_freeze_left",
                css_path=cell,
                editor_css_path=cell,
                t=1700,
            ),
        ]
    )
    assert [step.type for step in slow_pair] == [StepType.CLICK, StepType.DOUBLE_CLICK]

    # 3) Наведение на родительский контейнер перед кликом по потомку сохраняется.
    parent_hover = collect_steps(
        [
            _hover_fact(
                text=None,
                css="div.menu",
                css_path="body > nav > div.menu",
                t=1000,
            ),
            _click_fact(
                text="Пункт",
                css="a.item",
                css_path="body > nav > div.menu > a.item",
                t=1000 + _HOVER_STOP_MS,
            ),
        ]
    )
    assert [step.type for step in parent_hover] == [StepType.HOVER, StepType.CLICK]


def test_collector_double_click_on_inline_checkbox_drops_noop_pair_and_preserves_cell_dblclick() -> None:
    """Двойной клик по инлайновому чекбоксу ячейки (.cell_editable) дважды
    переключает input (false→true→false): составляющий клик и сам double_click
    отбрасываются без следа в шагах и истории, а последующий одиночный клик
    записывает честный переход. Двойной клик по самой текстовой ячейке
    (не чекбоксу) сохраняется как прежде."""

    checkbox_cell = "body > div > div:nth-child(16)"
    checkbox_path = f"{checkbox_cell} > div > label > input"
    result = collect_result(
        [
            _click_fact(
                text=None,
                css="input.checkbox.focus-element",
                css_path=checkbox_path,
                editor_css_path=checkbox_cell,
                choice_value="true",
                choice_before="false",
                t=100,
            ),
            _double_click_fact(
                text=None,
                css="input.checkbox.focus-element",
                css_path=checkbox_path,
                editor_css_path=checkbox_cell,
                editor_value="true",
                t=220,
            ),
            _click_fact(
                text=None,
                css="input.checkbox.focus-element",
                css_path=checkbox_path,
                editor_css_path=checkbox_cell,
                choice_value="true",
                choice_before="false",
                t=900,
            ),
        ]
    )

    assert len(result.steps) == 1
    assert result.steps[0].type is StepType.CLICK
    assert result.steps[0].before_value == "false"
    assert result.steps[0].value == "true"
    scenario = build_scenario(
        "/table",
        Viewport(width=1280, height=800),
        result.steps,
        editor_targets=dict(result.editor_targets),
    )
    assert [
        (change.before, change.after) for change in scenario.editors[0].history
    ] == [("false", "true")]

    # Двойной клик по текстовой ячейке по-прежнему даёт DOUBLE_CLICK.
    text_cell = "body > div > div:nth-child(12)"
    text_dbl = collect_steps(
        [
            _click_fact(
                text=None,
                css="div.cell_editable",
                css_path=text_cell,
                editor_css_path=text_cell,
                t=100,
            ),
            _double_click_fact(
                text=None,
                css="div.cell_editable",
                css_path=text_cell,
                editor_css_path=text_cell,
                t=220,
            ),
        ]
    )
    assert [step.type for step in text_dbl] == [StepType.DOUBLE_CLICK]


def test_collector_burst_sharing_one_ready_does_not_double_count_duration() -> None:
    """Пункт 5b: серия быстрых действий с одной общей меткой ready не считает
    перекрывающиеся интервалы многократно — сумма duration_ms шагов равна
    общей длительности серии, а не кратно завышена."""

    steps = collect_steps(
        [
            _click_fact(test_id="c1", text=None, t=1000),
            _click_fact(test_id="c2", text=None, t=1400),
            _click_fact(test_id="c3", text=None, t=1800),
            _click_fact(test_id="c4", text=None, t=2200),
            {"type": "ready", "t": 4000},
        ]
    )

    assert [step.duration_ms for step in steps] == [400.0, 400.0, 400.0, 1800.0]
    scenario = build_scenario("/table", Viewport(width=1280, height=800), steps)
    assert scenario.duration_ms == 3000.0
