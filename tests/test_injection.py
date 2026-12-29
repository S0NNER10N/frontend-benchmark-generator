"""Проверка record-инъекции и единой готовности страницы на системном Chrome.

Юнит-часть покрывает источник и монтирование RECORD/OFF. Интеграционная часть
проверяет SPA, ввод, задержанный запрос с последующей отрисовкой и постоянный
polling против локального HTTP-сайта.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import AsyncIterator
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

import pytest
import pytest_asyncio

from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.replayer.replayer import Replayer
from fbg.models.report import EnvProfile, Outcome
from fbg.models.scenario import MASKED_VALUE, Target, TargetKind, parse_scenario
from fbg.platform.injection import (
    DEFAULT_CSS_PATH_MAX_CHARS,
    DEFAULT_CSS_PATH_MAX_DEPTH,
    RECORD_BINDING_NAME,
    SPA_BINDING_NAME,
    ActionInjection,
    InjectionMode,
    source_for,
)
from fbg.platform.session import BrowserSession, SessionError

from .conftest import FakePortalPage

#: Chrome-тесты потребителя фикстуры browser_site помечаются точечно
#: (``@pytest.mark.asyncio(loop_scope="module")``): module-scoped loop фикстуры
#: требует того же scope у тестов; module-level pytestmark давал бы PytestWarning
#: на синхронных тестах модуля.

#: Механическая подмена профиля окружения: раннер обязан его получить (AD-9).
_ENV_PROFILE = EnvProfile(
    portal_profile="unspecified",
    portal_url="https://portal.example",
    browser_version="unknown",
    mode="headed",
    machine="test-machine",
    python_version="3.11.0",
)

# ------------------------------------------------------- источники инъекции


def test_injection_sources_are_self_executing() -> None:
    """CDP addScriptToEvaluateOnNewDocument вычисляет строку как скрипт: стрелочная
    функция без вызова не исполнится — источники обязаны быть IIFE."""

    for mode in (InjectionMode.OFF, InjectionMode.RECORD):
        source = source_for(mode)
        assert source.startswith("(() => {"), (
            f"режим {mode.value}: скрипт должен сам исполняться"
        )
        assert source.endswith("})();"), (
            f"режим {mode.value}: скрипт должен сам исполняться"
        )


# ------------------------------------------------------- источник скрипта record


def test_record_source_delivers_by_single_binding_with_spa_mechanics() -> None:
    """Record-скрипт пули: доставка событий ровно одним биндингом; механика
    SPA-наблюдения включена с первого дня (AD-4/AD-5, решение эпика)."""

    source = source_for(InjectionMode.RECORD)
    assert f"window.{RECORD_BINDING_NAME}" in source
    assert "JSON.stringify" in source  # пачки сериализуются в страницу
    assert "__fbgRecordInstalled" in source  # одна установка на документ (AD-4)
    assert f"typeof window.{RECORD_BINDING_NAME} === 'function'" in source
    # SPA-классификация внутри record-скрипта.
    assert "pushState" in source and "replaceState" in source and "popstate" in source
    assert f"window.{SPA_BINDING_NAME}" in source


def test_record_source_flushes_before_unload_and_marks_document_start() -> None:
    """Флуш перед выгрузкой (R-9, механика AD-4) с маркером конца документа;
    надёжный сигнал границы — маркер doc_start нового документа (вызовы биндинга
    из pagehide конвейером CDP не доставляются — проверено на живом Chrome).
    Эпоха документа страхует границу и без маркеров."""

    source = source_for(InjectionMode.RECORD)
    assert "pagehide" in source
    assert "epoch_end" in source
    assert "doc_start" in source
    assert "visibilitychange" in source
    assert "sessionStorage.getItem('__fbgDocEpoch')" in source


def test_record_source_listens_actions_capture_only() -> None:
    """Перехват пули и pointer-линии — все в capture-фазе (раньше обработчиков
    страницы): клик, фокус/увод фокуса, ввод, клавиши, change нативного select,
    наведение, прокрутка окна или элемента и пара dragstart/dragend; слушатель
    scroll висит на window в capture-фазе, пара drag зарегистрирована одним
    блоком forEach. Wheel перехватывается с дельтами и Shift; pointerdown
    снимает состояние checkbox до toggle; прочие события
    (mousemove/mousedown/submit/keypress) вне перехвата."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    for event in (
        "'click'",
        "'dblclick'",
        "'focusin'",
        "'focusout'",
        "'input'",
        "'keydown'",
        "'change'",
        "'mouseover'",
        "'pointerdown'",
    ):
        assert f"document.addEventListener({event}" in normalized, (
            f"нет capture-слушателя {event}"
        )
    # Scroll окна и элементов — capture-фаза на window.
    assert "window.addEventListener('scroll'" in normalized
    # Пара dragstart/dragend зарегистрирована одним блоком forEach.
    assert "['dragstart', 'dragend']" in normalized
    assert "addEventListener(name" in normalized
    assert "document.addEventListener('wheel'" in normalized
    # capture-фаза закрывает каждый слушатель действий, включая dblclick.
    assert normalized.count("}, true);") == 12
    for forbidden in ("'mousemove'", "'mousedown'", "'submit'", "'keypress'"):
        assert forbidden not in source, f"вне перехвата: слушатель {forbidden}"


def test_record_source_captures_pointer_facts_shapes() -> None:
    """Формы фактов pointer-линии: change фильтруется до нативного <select> и
    целится его собственными атрибутами (реплей locator.select_option осмыслен
    лишь на нём); наведение дедуплицируется подряд идущими сигнатурами;
    прокрутка окна или элемента сохраняет целые смещения и цели элемента;
    перенос — один факт пары dragstart/dragend, dragend без
    парного dragstart игнорируется молча."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    # Select: факт только с нативного <select>; value — element.value дословно,
    # цель — собственные атрибуты селекта (test-id, aria-label, label[for]).
    assert "element.tagName.toUpperCase() !== 'SELECT'" in normalized
    assert "type: 'select'," in normalized
    assert "const value = String(element.value == null ? '' : element.value);" in normalized
    assert "before_value: before," in normalized
    assert "label: element.getAttribute('aria-label') || boundLabel(element)," in normalized
    # Hover: дедуп подряд идущих сигнатур; чужая цель переписывает серию.
    # Сигнатура несёт всех кандидатов дескриптора, включая css и css-путь:
    # элементы без семантики различаются классами, classless-соседи (D-1) —
    # структурным путём — два подряд наведения не склеиваются.
    assert "type: 'hover'," in normalized
    assert "lastHoverSig" in normalized
    assert "sig === lastHoverSig" in normalized
    assert (
        "JSON.stringify([ described.test_id, described.label, described.text,"
        " described.css, described.css_path, ])" in normalized
    )
    # Wheel: каждый факт несёт viewport-точку, дельты, Shift и цели.
    assert "type: 'wheel'," in normalized
    assert "x: Math.round(event.clientX)," in normalized
    assert "delta_x: event.deltaX * deltaFactor," in normalized
    assert "delta_y: event.deltaY * deltaFactor," in normalized
    assert "shift: event.shiftKey === true," in normalized
    assert (
        "for (const target of wheelScrollTargets(element)) {"
        " wheelScrollTimes.set(target, event.timeStamp); }"
    ) in normalized
    assert "wheelScrollTimes.set(scrollTarget, event.timeStamp);" in normalized
    # Scroll: окно или элемент; смещения и цели элемента сохраняются.
    assert "const isWindow = source === document || source === window;" in normalized
    assert "type: 'scroll'," in normalized
    assert "x: Math.round(isWindow ? window.scrollX : source.scrollLeft)," in normalized
    assert "y: Math.round(isWindow ? window.scrollY : source.scrollTop)," in normalized
    assert "css_path: described ? described.css_path : null," in normalized
    # Drag: одна точка на событие (client + scroll, целые); from/to в одном
    # факте пары; dragend без парного dragstart — молча.
    assert "type: 'drag'," in normalized
    assert "from_x: dragFrom.x," in normalized and "to_x: point.x," in normalized
    assert "Math.round(event.clientX + window.scrollX)" in normalized
    assert "if (!dragFrom) return;" in normalized


def test_record_source_carries_disambiguators_d1_d2() -> None:
    """Дизамбигуаторы follow-up D-1/D-2 в источнике record: структурный css-путь
    (cssPathOf — якорь body/html, nth-child только при одноимённых соседях,
    пределы глубины и длины пути конфигурируемы follow-up D-2(v) — ключи TOML
    css_path_max_depth/css_path_max_chars, дефолты 100 звеньев / 2000 символов
    подставляются при генерации источника; история констант: 6 → 10 звеньев
    follow-up D-2(iii), кап 200 → 400 символов follow-up D-2(iv)), счётчик
    совпадений текста (textMatches — ранний выход на втором совпадении).
    Потребление: подсчёт текста — только в факте клика (mouseover-поток
    тысячами фактов — дорог), css-путь несут и клик, и наведение; старые пины
    потребления css (четыре потребителя describe, describe+select) не задеты
    добавленными строками."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    # cssPathOf: якорение цепочки на body/html, отсечка глубоких путей,
    # nth-child при коллизии одноимённых соседей. Числа в пинах — дефолты
    # констант injection (follow-up D-2(v)); кастомные значения — отдельный тест.
    assert "const cssPathOf = (element) =>" in normalized
    assert "name === 'body' || name === 'html'" in normalized
    assert "segments.length >= 100" in normalized
    # Кап 2000 — на целом пути, посимвольной обрезки нет: срезанный хвост —
    # либо сломанный селектор, либо селектор предка; перебор капа — кандидат
    # не выдаётся вовсе (семантика ревью follow-up D-2(iv), сохранена дословно).
    assert "path.length <= 2000 ? path : null" in normalized
    assert "':nth-child(' + position + ')'" in normalized
    # textMatches: ранний выход на втором совпадении — детерминированный
    # ответ «неуникально» без полного обхода больших страниц.
    assert "const textMatches = (needle) =>" in normalized
    assert "if (count >= 2) return count;" in normalized
    # Семантика счётчика — равенство, не подстрока: занижение безопасно
    # (недостающее добирает продолжение перебора на StrictAmbiguity), подстрочный
    # учёт двоил бы предка с потомком (ревью follow-up D-1/D-2).
    assert ".trim().toLowerCase() === wanted" in normalized
    # Доставка в факты: подсчёт текста — ровно один потребитель (клик),
    # css-путь — клик, наведение и wheel плюс источник в describe.
    assert "text_matches: textMatches(described.text)," in normalized
    assert normalized.count("text_matches:") == 2
    assert normalized.count("css_path: described.css_path,") == 6
    assert normalized.count("css_path: cssPathOf(element),") == 2
    assert normalized.count(" css_path:") == 9
    assert normalized.count("css: described.css,") == 6
    assert normalized.count("css: cssOf(element),") == 2


def test_record_source_text_matches_counts_visible_elements_only() -> None:
    """textMatches учитывает только видимые элементы (регрессия меню ДЗО
    2026-12-03): скрытый клон оверлея меню делал записанный текст строки
    неуникальным — часть demотировалась ниже class-css, реплей кликал по
    позиционному якорю и уходил на соседнюю строку. Проверка повторяет политику
    готовности страницы (checkOpacity + visibility); без API или при отказе
    элемент считается видимым — прежнее поведение, занижение безопасно."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    # Видимость узла проверяется до подсчёта совпадения; политика повторяет
    # readiness (opacity + visibility).
    assert (
        "!node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })"
        in normalized
    )
    # Отказ механики (API нет) — элемент считается видимым, прежний путь.
    assert "typeof node.checkVisibility !== 'function'" in normalized


def test_css_path_limit_defaults_are_pinned() -> None:
    """Дефолты пределов css-пути — константы injection (follow-up D-2(v)):
    владелец механики пути; cli/config реэкспортирует их без дублирования
    значения (пин реэкспорта — в тестах конфигурации)."""

    assert DEFAULT_CSS_PATH_MAX_DEPTH == 100
    assert DEFAULT_CSS_PATH_MAX_CHARS == 2000


def test_record_source_substitutes_custom_css_path_limits() -> None:
    """Кастомные пределы (TOML → source_for, follow-up D-2(v)) подставляются
    маркерами в источник RECORD: числа появляются в обеих отсечках cssPathOf;
    дефолтных чисел при подстановке не остаётся."""

    source = source_for(
        InjectionMode.RECORD,
        css_path_max_depth=25,
        css_path_max_chars=600,
    )
    normalized = " ".join(source.split())
    assert "segments.length >= 25" in normalized
    assert "path.length <= 600 ? path : null" in normalized
    assert "segments.length >= 100" not in normalized
    assert "path.length <= 2000" not in normalized


def test_injection_sources_leave_no_markers_behind() -> None:
    """Маркеры подстановки заменяются полностью во всех режимах генерации:
    страница никогда не исполняет строку __FBG_CSS_PATH_*__ (маска значения
    пароля __FBG_MASKED__ — не маркер подстановки и остаётся); OFF о
    механике css-пути ничего не знают."""

    for mode in (InjectionMode.OFF, InjectionMode.RECORD):
        source = source_for(mode)
        assert "__FBG_CSS_PATH_MAX_DEPTH__" not in source
        assert "__FBG_CSS_PATH_MAX_CHARS__" not in source
    for mode in (InjectionMode.OFF,):
        source = source_for(mode)
        assert "segments.length" not in source
        assert "cssPathOf" not in source


async def test_record_mount_passes_custom_css_path_limits_to_script() -> None:
    """Пределы, зафиксированные при создании инъекции (follow-up D-2(v)),
    доезжают до монтируемого скрипта record дословно."""

    page = FakePortalPage()
    controller = ActionInjection(css_path_max_depth=7, css_path_max_chars=90)
    controller.set_mode(InjectionMode.RECORD)
    await controller.mount(
        page,
        on_transition=lambda *payload: None,
        on_events=lambda *payload: None,
    )
    expected = source_for(
        InjectionMode.RECORD, css_path_max_depth=7, css_path_max_chars=90
    )
    assert page.init_scripts == [expected]
    assert "segments.length >= 7" in page.init_scripts[0]
    assert "path.length <= 90 ? path : null" in page.init_scripts[0]


def test_record_source_stamps_event_times_for_hover_stop_threshold() -> None:
    """Метки времени событий (follow-up D-2(iii)): факты hover и закрывающих
    серию действий — клик, выбор опции нативного select и пара drag — несут
    t = округлённый performance.timeOrigin + event.timeStamp (мс); материал
    порога транзитных наведений и action-to-ready длительностей. Сигнатура
    дедупа наведений метку НЕ включает (метка — не дескриптор цели)."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    # Метки t записываются для всех действий по абсолютным часам timeOrigin;
    # wheel использует event.timeStamp и для подавления нативного scroll.
    assert normalized.count("t: eventTime(event)") == 11
    assert "performance.timeOrigin + event.timeStamp" in normalized
    assert normalized.count("event.timeStamp") == 6
    # Сигнатура дедупа наведений — только дескрипторы цели, без метки.
    assert (
        "JSON.stringify([ described.test_id, described.label, described.text,"
        " described.css, described.css_path, ])" in normalized
    )
    # Пороговая семантика округления до целых миллисекунд — как координаты.
    assert "Math.round(performance.timeOrigin + event.timeStamp)" in normalized


def test_record_source_streams_input_snapshots_and_masks_password() -> None:
    """Немедленная доставка каждого input со снимком значения — навигация
    посреди ввода ничего не теряет; пароль маскируется на странице по
    input[type=password], реальный секрет за пределы браузера не уходит
    (NFR-6), cookies/localStorage не читаются вовсе."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    assert "type: 'field_focus'" in source
    assert "type: 'field_end'" in source
    assert "type: 'field_input'" in normalized
    assert "type: 'key', epoch: epoch, key: key" in normalized
    # Снимок самодостаточен: дескриптор цели в каждом field_input — фокус мог
    # начаться до старта записи (автофокус, возобновление stop→start).
    assert "test_id: described.test_id," in normalized
    assert MASKED_VALUE in source  # маркер схемы вписан в страницу
    assert "password" in source  # условие маскирования — только тип поля
    assert "document.cookie" not in source
    assert "localStorage" not in source
    # Модификаторы фактами не становятся.
    assert "'Shift'" in source and "'Control'" in source


def test_record_source_captures_contenteditable_and_double_click() -> None:
    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())

    assert "element.isContentEditable === true" in normalized
    assert "element.closest('[contenteditable]')" in normalized
    assert "editingValue(element)" in normalized
    assert "type: 'dblclick'" in normalized
    assert "if (event.detail === 2) return;" in normalized
    assert normalized.count("css_path: described.css_path,") == 6


def test_record_source_describes_fields_without_text_and_with_label_fallbacks() -> None:
    """Дескриптор поля — только собственные атрибуты элемента: свой data-testid
    (не closest к предкам — fill по обёртке невозможен), aria-label, затем
    label[for=id], затем placeholder; видимый текст поля не собирается
    принципиально (никогда не становится целью или значением)."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    assert "label[for=" in normalized
    assert "placeholder" in normalized
    # Цель поля — собственный атрибут; closest оставлен кликам.
    assert (
        "test_id: field ? (element.getAttribute('data-testid') || null) "
        ": (scoped ? scoped.getAttribute('data-testid') : null)," in normalized
    )
    # Текст собирается только для не-полей: для поля raw пуст.
    assert "raw = field ? '' : (element.innerText || element.textContent || '');" in normalized


def test_record_source_descriptor_carries_css_candidate_and_conditional_label() -> None:
    """Дескриптор дополнен css-кандидатом (история targets[]): tagName в нижнем
    регистре + классы, каждый матчится регуляркой с якорями — инъекция в
    селектор исключена; строка обрезается до 200 символов; сборка одинакова для
    полевого и не-полевого режимов. Label не-полевого режима ставится страницей
    только при пустом тексте и только с управляющего узла: контейнерные
    aria-label (nav «Меню», диалоги) не описывают кликнутый узел и на реплее
    уводят действие в центр контейнера (регрессия HITL IFT 2026-11-25;
    осмотр SUT 2026-11-21 — overscope), иконочные кнопки без текста подпись
    сохраняют; чтение closest('[aria-label]') сохранено. Все
    потребители дескриптора несут css в факте, select — css самого элемента."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    # Css-сборка: тег в нижний регистр, классы фильтруются регуляркой с якорями.
    assert "const cssOf = (element) =>" in normalized
    assert "tagName.toLowerCase()" in normalized
    assert "/^[A-Za-z_][\\w-]*$/.test(name)" in normalized
    assert "safe.join('.')" in normalized
    assert ".slice(0, 200)" in normalized
    # Дескриптор и select пишут css-кандидат в факт; пять потребителей
    # describe (клик, фокус, ввод, наведение, wheel) — через описанное поле.
    assert normalized.count("css: described.css,") == 6
    assert normalized.count("css: cssOf(element),") == 2  # describe + select
    # Условность label: только при пустом тексте и только с управляющего узла
    # (контейнерные метки nav/диалогов не пишутся); closest сохранён.
    assert "const LABEL_CONTROL_SELECTOR" in normalized
    assert "const labelOwner = (element, labelled) =>" in normalized
    assert "if (labelled.matches('.cell_editable')) return null;" in normalized
    assert "if (labelled === element) return labelled;" not in normalized
    assert "labelled.matches(LABEL_CONTROL_SELECTOR)" in normalized
    assert (
        "text.length > 0 ? null : semanticLabel" in normalized
    )
    assert "closest('[aria-label]')" in normalized


def test_record_source_restricts_to_top_frame() -> None:
    """Скрипт работает только в главном фрейме: события iframe и их документы
    эпоху записи не ломают."""

    assert "window !== window.top" in source_for(InjectionMode.RECORD)


async def test_record_mount_registers_both_bindings_and_requires_receivers() -> None:
    """Монтаж record регистрирует оба биндинга (события + SPA) и требует оба
    приёмника; вне record приёмник событий игнорируется."""

    page = FakePortalPage()
    controller = ActionInjection()
    controller.set_mode(InjectionMode.RECORD)
    with pytest.raises(RuntimeError):
        await controller.mount(page)  # приёмники не переданы

    events: list[object] = []
    transitions: list[object] = []
    mounted_page = FakePortalPage()
    mounted = ActionInjection()
    mounted.set_mode(InjectionMode.RECORD)
    await mounted.mount(
        mounted_page,
        on_transition=lambda *payload: transitions.append(payload),
        on_events=lambda *payload: events.append(payload),
    )
    assert mounted_page.bindings == [RECORD_BINDING_NAME, SPA_BINDING_NAME]
    assert mounted_page.init_scripts == [source_for(InjectionMode.RECORD)]
    mounted_page.simulate_record_batch('[{"type": "click"}]')
    assert events != []  # приёмник событий получил пачку
    mounted_page.simulate_spa_transition()
    assert transitions != []  # приёмник переходов получил факт


async def test_off_mount_ignores_events_receiver() -> None:
    page = FakePortalPage()
    await ActionInjection().mount(page, on_events=lambda *payload: None)
    assert page.bindings == []  # off ничего не регистрирует
    assert page.init_scripts == [source_for(InjectionMode.OFF)]


# --------------------------------------------------- монтаж биндинга (владелец AD-4)


async def test_off_mount_ignores_receiver() -> None:
    page = FakePortalPage()
    await ActionInjection().mount(page, on_transition=lambda *payload: None)
    assert page.bindings == []  # off ничего не регистрирует
    assert page.init_scripts == [source_for(InjectionMode.OFF)]


# ------------------------------------------- интеграция с системным Chrome (readiness)

_SPA_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="nav" data-testid="open">Открыть раздел</button>
  <button id="close" data-testid="close" style="display:none;">Закрыть раздел</button>
  <div id="view">Главная</div>
  <script>
    function render(section) {
      document.getElementById('view').textContent = section ? 'Раздел' : 'Главная';
      document.getElementById('close').style.display = section ? '' : 'none';
    }
    document.getElementById('nav').addEventListener('click', () => {
      history.pushState({}, '', '?section=1');
      render(true);
    });
    document.getElementById('close').addEventListener('click', () => {
      history.pushState({}, '', '/spa.html');
      render(false);
    });
  </script>
</body>
</html>
"""

_SPA_POP_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="nav" data-testid="open">Открыть раздел</button>
  <button id="close" data-testid="close" style="display:none;">Закрыть раздел</button>
  <div id="view">Главная</div>
  <script>
    function render(section) {
      document.getElementById('view').textContent = section ? 'Раздел' : 'Главная';
      document.getElementById('close').style.display = section ? '' : 'none';
    }
    document.getElementById('nav').addEventListener('click', () => {
      history.pushState({}, '', '?section=1');
      render(true);
    });
    document.getElementById('close').addEventListener('click', () => history.back());
    window.addEventListener('popstate', () =>
      render(new URLSearchParams(location.search).has('section')));
  </script>
</body>
</html>
"""

_PLAIN_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="btn">Нажми</button>
  <input id="field" placeholder="поле ввода">
  <div id="log"></div>
  <script>
    document.getElementById('btn').addEventListener('click', () => {
      document.getElementById('log').textContent = 'clicked';
    });
  </script>
</body>
</html>
"""

_DELAYED_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="load" data-testid="load">Загрузить</button>
  <pre id="result" style="width:100px;">pending</pre>
  <script>
    document.getElementById('load').addEventListener('click', () => {
      fetch('/delayed-data').then(response => response.text()).then(text => {
        setTimeout(() => {
          const result = document.getElementById('result');
          result.textContent = text;
          result.style.width = '240px';
        }, 200);
      });
    });
  </script>
</body>
</html>
"""

_POLL_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <p>Страница уходит в постоянный опрос сети сразу после загрузки.</p>
  <script>
    setInterval(() => fetch('/ping').catch(() => {}), 50);
  </script>
</body>
</html>
"""


class _SiteHandler(SimpleHTTPRequestHandler):
    """Раздаёт фиксированный каталог сайта; журнал запросов в stderr молчит."""

    root: Path

    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0].split("#", 1)[0]
        return str((self.root / clean.lstrip("/")).resolve())

    def do_GET(self) -> None:
        if self.path == "/delayed-data":
            time.sleep(0.5)
            body = b"rendered"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, format: str, *args: object) -> None:
        pass


async def test_chrome_off_mode_installs_no_listener_or_binding(tmp_path: Path) -> None:
    """Off до прогона (матрица I/O): слушателей нет, биндинг не регистрировался,
    синтетический клик, вызвавший pushState, счётчика не создаёт.

    Тест самодостаточен и стоит до модульной фикстуры browser_site: в потоке
    может жить один sync-API playwright — вторая сессия открывается только после
    полного освобождения драйвера предыдущей.
    """

    root = tmp_path / "site"
    root.mkdir()
    (root / "spa.html").write_text(_SPA_PAGE, encoding="utf-8")
    _SiteHandler.root = root
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    session = BrowserSession(f"{origin}/spa.html", headless=True)
    try:
        try:
            await session.open()  # дефолт OFF
        except SessionError as exc:
            pytest.skip(f"системный Chrome недоступен: {exc}")  # finally закроет сессию
        session.confirm_login()
        assert await _evaluate(session, "() => typeof window.__fbgSpaTransition") == "undefined"
        assert await _evaluate(session, "() => typeof window.__fbgObserveInstalled") == "undefined"
        await session.click(Target(TargetKind.TEXT, "Открыть раздел"), 5000)
        assert await _evaluate(session, "() => window.__fbgSpaCount ?? 0") == 0
    finally:
        await session.close()
        server.shutdown()
        server.server_close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def browser_site(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[tuple[str, BrowserSession]]:
    """Headless системный Chrome против локального HTTP-сайта; без Chrome — skip."""

    root = tmp_path_factory.mktemp("browser-site")
    (root / "spa.html").write_text(_SPA_PAGE, encoding="utf-8")
    (root / "spa-pop.html").write_text(_SPA_POP_PAGE, encoding="utf-8")
    (root / "plain.html").write_text(_PLAIN_PAGE, encoding="utf-8")
    (root / "delayed.html").write_text(_DELAYED_PAGE, encoding="utf-8")
    (root / "poll.html").write_text(_POLL_PAGE, encoding="utf-8")
    _SiteHandler.root = root
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    session = BrowserSession(f"{origin}/spa.html", headless=True)
    try:
        try:
            await session.open()
        except SessionError as exc:
            # finally закроет сессию и сервер перед skip (урок ревью истории 2).
            pytest.skip(f"системный Chrome недоступен: {exc}")
        # Вход подтверждается программно: гейт обходит input() (Design Notes истории).
        session.confirm_login()
        yield origin, session
    finally:
        await session.close()
        server.shutdown()
        server.server_close()


def _step(step_type: str, **fields: object) -> dict[str, object]:
    step: dict[str, object] = {"id": str(uuid.uuid4()), "type": step_type}
    step.update(fields)
    return step


def _raw(start: str, steps: list[dict[str, object]]) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "start_path": start,
            "viewport": {"width": 1280, "height": 800},
            "steps": steps,
        }
    )


async def _evaluate(session: BrowserSession, expression: str) -> object:
    page = session._page  # доступ к грани страницы из теста; публичного ацессора нет
    assert page is not None
    return await page.evaluate(expression)


@pytest.mark.asyncio(loop_scope="module")
async def test_chrome_spa_rendering_finishes_before_next_step(
    browser_site: tuple[str, BrowserSession],
) -> None:
    origin, session = browser_site
    raw = _raw(
        "/spa.html",
        [
            _step("click", targets=[{"kind": "text", "value": "Открыть раздел"}]),
            _step("click", targets=[{"kind": "test-id", "value": "close"}]),
        ],
    )
    scenario = parse_scenario(raw)

    await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)

    assert await _evaluate(session, "() => document.getElementById('view').textContent") == "Главная"


@pytest.mark.asyncio(loop_scope="module")
async def test_chrome_synthetic_input_runs_with_readiness_waits(
    browser_site: tuple[str, BrowserSession],
) -> None:
    origin, session = browser_site
    raw = _raw(
        "/plain.html",
        [
            _step("click", targets=[{"kind": "text", "value": "Нажми"}]),
            _step("type", targets=[{"kind": "css", "value": "#field"}], value="текст"),
            _step("keypress", key="Enter"),
        ],
    )

    await Replayer(session, origin, step_delay_ms=0).run_iteration(parse_scenario(raw))

    assert await _evaluate(session, "() => document.getElementById('field').value") == "текст"


@pytest.mark.asyncio(loop_scope="module")
async def test_chrome_popstate_rendering_finishes_before_scenario_ends(
    browser_site: tuple[str, BrowserSession],
) -> None:

    origin, session = browser_site
    raw = _raw(
        "/spa-pop.html",
        [
            _step("click", targets=[{"kind": "test-id", "value": "open"}]),
            _step("click", targets=[{"kind": "test-id", "value": "close"}]),
            _step("keypress", key="Tab"),
        ],
    )

    await Replayer(session, origin, step_delay_ms=0).run_iteration(parse_scenario(raw))

    assert await _evaluate(session, "() => document.getElementById('view').textContent") == "Главная"


@pytest.mark.asyncio(loop_scope="module")
async def test_chrome_continuous_polling_does_not_block_stable_page(
    browser_site: tuple[str, BrowserSession],
) -> None:
    origin, session = browser_site
    raw = _raw("/plain.html", [_step("navigate", value="/poll.html")])
    scenario = parse_scenario(raw)

    report = await BenchmarkRunner(
        Replayer(session, origin, step_delay_ms=0),
        repeat=1,
        warmup=0,
        env_profile=_ENV_PROFILE,
    ).run(scenario)

    assert report.outcome is Outcome.COMPLETED
    assert await session.current_path() == "/poll.html"


@pytest.mark.asyncio(loop_scope="module")
async def test_chrome_waits_for_delayed_request_and_render_without_history(
    browser_site: tuple[str, BrowserSession],
) -> None:
    origin, session = browser_site
    raw = _raw(
        "/delayed.html",
        [_step("click", targets=[{"kind": "test-id", "value": "load"}])],
    )

    result = await Replayer(session, origin, step_delay_ms=0).run_iteration(parse_scenario(raw))

    assert result.steps[0].ready_wait_ms >= 650.0
    assert await _evaluate(session, "() => document.getElementById('result').textContent") == "rendered"
    assert await _evaluate(session, "() => document.getElementById('result').style.width") == "240px"


@pytest.mark.asyncio(loop_scope="module")
async def test_chrome_text_matches_counts_visible_elements_only(
    browser_site: tuple[str, BrowserSession],
) -> None:
    """Счётчик textMatches в живом Chrome учитывает только видимые элементы
    (регрессия меню ДЗО 2026-12-03): видимая строка и её скрытый клон с тем же
    текстом дают счётчик 1 (уникально), а не 2 (демотация ниже class-css).
    Функция извлекается из реального источника RECORD и исполняется на странице
    с подложенным DOM — ровно та механика, что ставит text_matches в факты."""

    _origin, session = browser_site
    source = source_for(InjectionMode.RECORD)
    start = source.index("const textMatches = (needle) => {")
    end = source.index("\n  };", start) + len("\n  };")
    snippet = source[start:end]
    needle = "уникРЯД42-строка"
    expression = (
        "(() => {\n"
        "  const probe = document.createElement('div');\n"
        "  probe.id = 'fbg-text-matches-probe';\n"
        f"  probe.innerHTML = '<div class=\"row\">{needle}</div>' +\n"
        f"    '<div class=\"row\" style=\"display:none\">{needle}</div>';\n"
        "  document.body.appendChild(probe);\n"
        "  try {\n"
        f"    {snippet}\n"
        f"    return String(textMatches('{needle}'));\n"
        "  } finally {\n"
        "    probe.remove();\n"
        "  }\n"
        "})()"
    )

    # Видимая строка + скрытый клон → уникально; прежний код дал бы 2.
    assert await _evaluate(session, expression) == "1"
