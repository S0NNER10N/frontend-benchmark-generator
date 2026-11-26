"""Наблюдение SPA-переходов: скрипт observe и монтаж биндинга (AD-4/AD-5).

Юнит-часть проверяет источник скрипта observe (обёртки history.pushState/
replaceState, слушатель popstate, отсутствие DOM-слушателей ввода) и монтаж
биндинга владельцем инъекции. Интеграционная часть исполняет SPA-сценарии на
реальном системном Chrome (headless в тестах — запрет headless ограничивает
прогон инструмента FR-14, не тесты) против локального HTTP-сайта: переход после
непереходного шага активирует settle, синтетический ввод реплея счётчик переходов
не двигает, off ничего не монтирует, недостижимая networkidle даёт управляемый
таймаут и срыв шага.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator, Sequence
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

import pytest

from fbg.core.benchmark.errors import RunAborted
from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.replayer.replayer import DEFAULT_STEP_TIMEOUT_MS, Replayer
from fbg.models.enums import WaitStrategy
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

#: Механическая подмена профиля окружения: раннер обязан его получить (AD-9).
_ENV_PROFILE = EnvProfile(
    portal_profile="unspecified",
    portal_url="https://portal.example",
    browser_version="unknown",
    mode="headed",
    machine="test-machine",
    python_version="3.11.0",
)

# ------------------------------------------------------- источник скрипта observe


def test_observe_source_wraps_history_and_delivers_by_binding() -> None:
    source = source_for(InjectionMode.OBSERVE)
    assert "pushState" in source
    assert "replaceState" in source
    assert "popstate" in source
    # Доставка ровно одним биндингом; имя в скрипте совпадает с регистрируемым.
    assert f"window.{SPA_BINDING_NAME}" in source
    assert "__fbgSpaCount" in source  # счётчик переходов в странице


def test_observe_source_listens_only_popstate() -> None:
    """Скрипт слушает только историю: DOM-слушателей ввода нет — синтетический
    ввод реплея не порождает призрачных переходов (AD-4/AD-5)."""

    source = source_for(InjectionMode.OBSERVE)
    listeners = [line.strip() for line in source.splitlines() if "addEventListener" in line]
    assert len(listeners) == 1
    assert "popstate" in listeners[0]


def test_observe_source_installs_once_per_document() -> None:
    """Один инжектируемый скрипт на документ (AD-4): повторная установка отфильтрована."""

    assert "__fbgObserveInstalled" in source_for(InjectionMode.OBSERVE)


def test_observe_source_guards_missing_binding() -> None:
    """Вызов биндинга защищён проверкой: недоступная окно-функция не рвёт
    обработчики портала сразу после настоящей history-операции."""

    assert f"typeof window.{SPA_BINDING_NAME} === 'function'" in source_for(
        InjectionMode.OBSERVE
    )


def test_injection_sources_are_self_executing() -> None:
    """CDP addScriptToEvaluateOnNewDocument вычисляет строку как скрипт: стрелочная
    функция без вызова не исполнится — источники обязаны быть IIFE."""

    for mode in (InjectionMode.OFF, InjectionMode.OBSERVE, InjectionMode.RECORD):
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
    # SPA-механика observe внутри record-скрипта.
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
    наведение, оконная прокрутка и пара dragstart/dragend; слушатели scroll
    висят на window (фильтр источника), пара drag зарегистрирована одним
    блоком forEach. Прочие события (mousemove/wheel/mousedown/submit/keypress)
    вне перехвата — лишних фактов страница не порождает."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    for event in (
        "'click'",
        "'focusin'",
        "'focusout'",
        "'input'",
        "'keydown'",
        "'change'",
        "'mouseover'",
    ):
        assert f"document.addEventListener({event}" in normalized, (
            f"нет capture-слушателя {event}"
        )
    # Оконный scroll — тоже capture-фаза, но на window с фильтром источника.
    assert "window.addEventListener('scroll'" in normalized
    # Пара dragstart/dragend зарегистрирована одним блоком forEach.
    assert "['dragstart', 'dragend']" in normalized
    assert "addEventListener(name" in normalized
    # capture-фаза закрывает каждый слушатель действий: 5 старых + change +
    # mouseover + window-scroll + пара drag = 9; pagehide/visibilitychange/
    # popstate — без неё.
    assert normalized.count("}, true);") == 9
    for forbidden in ("'mousemove'", "'wheel'", "'mousedown'", "'submit'", "'keypress'"):
        assert forbidden not in source, f"вне перехвата: слушатель {forbidden}"


def test_record_source_captures_pointer_facts_shapes() -> None:
    """Формы фактов pointer-линии: change фильтруется до нативного <select> и
    целится его собственными атрибутами (реплей locator.select_option осмыслен
    лишь на нём); наведение дедуплицируется подряд идущими сигнатурами;
    прокрутка — только окна/документа (контейнерные скроллы вне v1) с целыми
    page-координатами; перенос — один факт пары dragstart/dragend, dragend без
    парного dragstart игнорируется молча."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    # Select: факт только с нативного <select>; value — element.value дословно,
    # цель — собственные атрибуты селекта (test-id, aria-label, label[for]).
    assert "element.tagName.toUpperCase() !== 'SELECT'" in normalized
    assert "type: 'select'," in normalized
    assert "value: String(element.value == null ? '' : element.value)," in normalized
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
    # Scroll: только окно/документ; координаты — округлённые scrollX/scrollY.
    assert "source !== document && source !== window" in normalized
    assert "type: 'scroll'," in normalized
    assert "x: Math.round(window.scrollX)," in normalized
    assert "y: Math.round(window.scrollY)," in normalized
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
    # css-путь — два (клик + наведение) плюс источник в describe.
    assert "text_matches: textMatches(described.text)," in normalized
    assert normalized.count("text_matches:") == 1
    assert normalized.count("css_path: described.css_path,") == 2
    assert normalized.count("css_path: cssPathOf(element),") == 1
    assert normalized.count("css_path:") == 3
    # Старые пины css-потребления не тронуты (тест ниже фиксирует их же).
    assert normalized.count("css: described.css,") == 4
    assert normalized.count("css: cssOf(element),") == 2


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
    пароля __FBG_MASKED__ — не маркер подстановки и остаётся); observe/off о
    механике css-пути ничего не знают."""

    for mode in (InjectionMode.OFF, InjectionMode.OBSERVE, InjectionMode.RECORD):
        source = source_for(mode)
        assert "__FBG_CSS_PATH_MAX_DEPTH__" not in source
        assert "__FBG_CSS_PATH_MAX_CHARS__" not in source
    for mode in (InjectionMode.OFF, InjectionMode.OBSERVE):
        source = source_for(mode)
        assert "segments.length" not in source
        assert "cssPathOf" not in source


def test_record_mount_passes_custom_css_path_limits_to_script() -> None:
    """Пределы, зафиксированные при создании инъекции (follow-up D-2(v)),
    доезжают до монтируемого скрипта record дословно."""

    page = FakePortalPage()
    controller = ActionInjection(css_path_max_depth=7, css_path_max_chars=90)
    controller.set_mode(InjectionMode.RECORD)
    controller.mount(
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
    t = округлённый event.timeStamp (мс); материал порога транзитных наведений
    сборщика. Сигнатура дедупа наведений метку НЕ включает (метка — не
    дескриптор цели); scroll и прочие факты меток не пишут."""

    source = source_for(InjectionMode.RECORD)
    normalized = " ".join(source.split())
    # Ровно четыре носителя метки: click, select, hover, drag; event.timeStamp
    # нигде больше не читается (describe — только кандидаты цели, время —
    # свойство события).
    assert normalized.count("t: Math.round(event.timeStamp),") == 4
    assert normalized.count("event.timeStamp") == 4
    # Сигнатура дедупа наведений — только дескрипторы цели, без метки.
    assert (
        "JSON.stringify([ described.test_id, described.label, described.text,"
        " described.css, described.css_path, ])" in normalized
    )
    # Пороговая семантика округления до целых миллисекунд — как координаты.
    assert "Math.round(event.timeStamp)" in normalized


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
    # Дескриптор и select пишут css-кандидат в факт; четыре потребителя
    # describe (клик, фокус, ввод, наведение) — через описанное поле.
    assert normalized.count("css: described.css,") == 4
    assert normalized.count("css: cssOf(element),") == 2  # describe + select
    # Условность label: только при пустом тексте и только с управляющего узла
    # (контейнерные метки nav/диалогов не пишутся); closest сохранён.
    assert "const LABEL_CONTROL_SELECTOR" in normalized
    assert "const labelOwner = (element, labelled) =>" in normalized
    assert "labelled.matches(LABEL_CONTROL_SELECTOR)" in normalized
    assert (
        "text.length > 0 || owner === null "
        "? null : owner.getAttribute('aria-label')" in normalized
    )
    assert "closest('[aria-label]')" in normalized


def test_record_source_restricts_to_top_frame() -> None:
    """Скрипт работает только в главном фрейме: события iframe и их документы
    эпоху записи не ломают."""

    assert "window !== window.top" in source_for(InjectionMode.RECORD)


def test_record_mount_registers_both_bindings_and_requires_receivers() -> None:
    """Монтаж record регистрирует оба биндинга (события + SPA) и требует оба
    приёмника; вне record приёмник событий игнорируется."""

    page = FakePortalPage()
    controller = ActionInjection()
    controller.set_mode(InjectionMode.RECORD)
    with pytest.raises(RuntimeError):
        controller.mount(page)  # приёмники не переданы

    events: list[object] = []
    transitions: list[object] = []
    mounted_page = FakePortalPage()
    mounted = ActionInjection()
    mounted.set_mode(InjectionMode.RECORD)
    mounted.mount(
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


def test_off_mount_ignores_events_receiver() -> None:
    page = FakePortalPage()
    ActionInjection().mount(page, on_events=lambda *payload: None)
    assert page.bindings == []  # off ничего не регистрирует
    assert page.init_scripts == [source_for(InjectionMode.OFF)]


# --------------------------------------------------- монтаж биндинга (владелец AD-4)


def test_observe_mount_requires_receiver() -> None:
    controller = ActionInjection()
    controller.set_mode(InjectionMode.OBSERVE)
    with pytest.raises(RuntimeError):
        controller.mount(FakePortalPage())


def test_observe_mount_registers_binding_and_script() -> None:
    page = FakePortalPage()
    received: list[object] = []
    controller = ActionInjection()
    controller.set_mode(InjectionMode.OBSERVE)
    controller.mount(page, on_transition=lambda *payload: received.append(payload))
    assert page.bindings == [SPA_BINDING_NAME]
    assert page.init_scripts == [source_for(InjectionMode.OBSERVE)]
    page.simulate_spa_transition()
    assert received != []  # приёмник получил факт перехода
    assert page.spa_count == 1


def test_off_mount_ignores_receiver() -> None:
    page = FakePortalPage()
    ActionInjection().mount(page, on_transition=lambda *payload: None)
    assert page.bindings == []  # off ничего не регистрирует
    assert page.init_scripts == [source_for(InjectionMode.OFF)]


# ------------------------------------------- интеграция с системным Chrome (observe)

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

    def log_message(self, format: str, *args: object) -> None:
        pass


class RecordingGateway:
    """Делегирующая обёртка реальной сессии: consume/settle записываются.

    Сигнатура повторяет NavigationGateway (mypy сверяет структурно); остальное
    делегируется сессии — replayer работает с обёрткой как с гейтом.
    """

    def __init__(self, session: BrowserSession) -> None:
        self._session = session
        self.consumed: list[int] = []
        self.settles: list[tuple[WaitStrategy, int]] = []
        self.network_idles: list[int] = []

    def goto(self, url: str, wait_until: WaitStrategy) -> None:
        self._session.goto(url, wait_until)

    def click(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        self._session.click(target, timeout_ms, hint=hint)

    def hover(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        self._session.hover(target, timeout_ms, hint=hint)

    def enter_text(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        self._session.enter_text(target, value, timeout_ms, hint=hint)

    def select_option(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        self._session.select_option(target, value, timeout_ms, hint=hint)

    def press_key(self, key: str) -> None:
        self._session.press_key(key)

    def scroll_to(self, x: int, y: int) -> None:
        self._session.scroll_to(x, y)

    def targets_present(self, targets: Sequence[Target]) -> bool:
        return self._session.targets_present(targets)

    def probe_materialize(self, targets: Sequence[Target], max_ms: int) -> bool:
        return self._session.probe_materialize(targets, max_ms)

    def diagnose_targets(self, targets: Sequence[Target]) -> list[str]:
        return self._session.diagnose_targets(targets)

    def drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> None:
        self._session.drag(from_x, from_y, to_x, to_y)

    def consume_transitions(self) -> int:
        count = self._session.consume_transitions()
        self.consumed.append(count)
        return count

    def settle(self, strategy: WaitStrategy, timeout_ms: int) -> None:
        self.settles.append((strategy, timeout_ms))
        self._session.settle(strategy, timeout_ms)

    def wait_network_idle(self, timeout_ms: int) -> bool:
        self.network_idles.append(timeout_ms)
        return self._session.wait_network_idle(timeout_ms)


def test_chrome_off_mode_installs_no_listener_or_binding(tmp_path: Path) -> None:
    """Off до прогона (матрица I/O): слушателей нет, биндинг не регистрировался,
    синтетический клик, вызвавший pushState, счётчика не создаёт.

    Тест самодостаточен и стоит до модульной фикстуры observe_site: в потоке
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
            session.open()  # дефолт OFF
        except SessionError as exc:
            pytest.skip(f"системный Chrome недоступен: {exc}")  # finally закроет сессию
        session.confirm_login()
        assert _evaluate(session, "() => typeof window.__fbgSpaTransition") == "undefined"
        assert _evaluate(session, "() => typeof window.__fbgObserveInstalled") == "undefined"
        session.click(Target(TargetKind.TEXT, "Открыть раздел"), 5000)
        assert _evaluate(session, "() => window.__fbgSpaCount ?? 0") == 0
    finally:
        session.close()
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def observe_site(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, BrowserSession]]:
    """Headless системный Chrome в режиме observe против локального HTTP-сайта;
    без Chrome — skip. Сессия одна на модуль: каждый сценарий начинает с goto
    start_path, документ (и счётчик страницы) пересоздаётся."""

    root = tmp_path_factory.mktemp("observe-site")
    (root / "spa.html").write_text(_SPA_PAGE, encoding="utf-8")
    (root / "spa-pop.html").write_text(_SPA_POP_PAGE, encoding="utf-8")
    (root / "plain.html").write_text(_PLAIN_PAGE, encoding="utf-8")
    (root / "poll.html").write_text(_POLL_PAGE, encoding="utf-8")
    _SiteHandler.root = root
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    session = BrowserSession(f"{origin}/spa.html", headless=True)
    try:
        try:
            session.open(injection_mode=InjectionMode.OBSERVE)
        except SessionError as exc:
            # finally закроет сессию и сервер перед skip (урок ревью истории 2).
            pytest.skip(f"системный Chrome недоступен: {exc}")
        # Вход подтверждается программно: гейт обходит input() (Design Notes истории).
        session.confirm_login()
        yield origin, session
    finally:
        session.close()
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


def _evaluate(session: BrowserSession, expression: str) -> object:
    page = session._page  # доступ к грани страницы из теста; публичного ацессора нет
    assert page is not None
    return page.evaluate(expression)


def test_chrome_spa_transition_activates_settle_and_next_step_runs(
    observe_site: tuple[str, BrowserSession],
) -> None:
    origin, session = observe_site
    gateway = RecordingGateway(session)
    raw = _raw(
        "/spa.html",
        [
            _step("click", targets=[{"kind": "text", "value": "Открыть раздел"}]),
            _step("click", targets=[{"kind": "test-id", "value": "close"}]),
        ],
    )
    scenario = parse_scenario(raw)

    Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(scenario)

    # Оба клика дали по одному наблюдаемому переходу; после каждого — settle
    # выбранной стратегии с общим таймаутом шага.
    assert gateway.consumed == [1, 1]
    assert gateway.settles == [
        (WaitStrategy.LOAD, DEFAULT_STEP_TIMEOUT_MS),
        (WaitStrategy.LOAD, DEFAULT_STEP_TIMEOUT_MS),
    ]
    # Счётчик страницы видел ровно настоящие history-переходы (pushState × 2):
    # синтетический ввод реплея призрачных переходов не добавил.
    assert _evaluate(session, "() => window.__fbgSpaCount ?? 0") == 2
    # Второй шаг исполнился по установившейся странице: кнопка закрытия, появившаяся
    # после SPA-перехода, кликнулась и вернула главную.
    assert _evaluate(session, "() => document.getElementById('view').textContent") == "Главная"
    # Реплей потребил все факты: хвостов в сессии не осталось.
    assert session._observed_transitions == 0


def test_chrome_synthetic_input_does_not_mark_transitions(
    observe_site: tuple[str, BrowserSession],
) -> None:
    origin, session = observe_site
    gateway = RecordingGateway(session)
    raw = _raw(
        "/plain.html",
        [
            _step("click", targets=[{"kind": "text", "value": "Нажми"}]),
            _step("type", targets=[{"kind": "css", "value": "#field"}], value="текст"),
            _step("keypress", key="Enter"),
        ],
    )

    Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(parse_scenario(raw))

    # Переходов нет — никакого ожидания после шагов (матрица I/O).
    assert gateway.consumed == [0, 0, 0]
    assert gateway.settles == []
    # Счётчик страницы пуст: скрипт слушает только историю, не события ввода.
    assert _evaluate(session, "() => window.__fbgSpaCount ?? 0") == 0
    assert _evaluate(session, "() => document.getElementById('field').value") == "текст"


def test_chrome_popstate_delivery_is_consumed_by_later_step(
    observe_site: tuple[str, BrowserSession],
) -> None:
    """popstate от history.back() — асинхронный: факт может дойти после чтения
    шага 2 и тогда потребляется следующим шагом (наблюдение определяет момент);
    все факты в итоге потреблены, хвостов нет."""

    origin, session = observe_site
    gateway = RecordingGateway(session)
    raw = _raw(
        "/spa-pop.html",
        [
            _step("click", targets=[{"kind": "test-id", "value": "open"}]),
            _step("click", targets=[{"kind": "test-id", "value": "close"}]),
            _step("keypress", key="Tab"),
        ],
    )

    Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(parse_scenario(raw))

    assert gateway.consumed[0] == 1  # pushState доходит синхронно — этим же шагом
    assert len(gateway.consumed) == 3
    assert sum(gateway.consumed) == 2  # оба факта: pushState и popstate
    # Страница увидела оба перехода; popstate вернул главную.
    assert _evaluate(session, "() => window.__fbgSpaCount ?? 0") == 2
    assert _evaluate(session, "() => document.getElementById('view').textContent") == "Главная"
    assert session._observed_transitions == 0


def test_chrome_networkidle_on_polling_page_times_out_and_aborts_step(
    observe_site: tuple[str, BrowserSession],
) -> None:
    """Стратегия не достижима (матрица I/O): networkidle на вечно polling-странице
    даёт управляемый таймаут navigate-шага — RunAborted «шаг N», раннер даёт отчёт
    failed (AD-8). Замер на navigate, а не на settle: networkidle-состояние
    документа после goto уже «достигнуто», и повторный wait_for_load_state
    разрешается немедленно, не дожидаясь затишья; managed-timeout settle при этом
    покрыт юнитами (FakeGateway.fail_settle → RunAborted «шаг 1»)."""

    origin, session = observe_site
    gateway = RecordingGateway(session)
    raw = _raw(
        "/plain.html",
        [_step("navigate", value="/poll.html")],
    )
    scenario = parse_scenario(raw)

    with pytest.raises(RunAborted) as err:
        Replayer(gateway, origin, WaitStrategy.NETWORK_IDLE, step_delay_ms=0).run_iteration(scenario)
    assert "шаг 1" in str(err.value)
    assert "/poll.html" in str(err.value)
    # navigate сорвался до пост-шагового чтения переходов.
    assert gateway.consumed == []

    fresh = RecordingGateway(session)
    report = BenchmarkRunner(
        Replayer(fresh, origin, WaitStrategy.NETWORK_IDLE, step_delay_ms=0),
        repeat=1,
        warmup=0,
        env_profile=_ENV_PROFILE,
    ).run(scenario)
    assert report.outcome is Outcome.FAILED
