"""Единственный владелец живой браузерной сессии (AD-3).

Playwright вызывается только здесь (AD-2). Стейт-машина: new → opened →
login_confirmed; операции прогона до login_confirmed отклоняются самой сессией
(SessionError — инфраструктурный отказ до старта замера, к AD-8 не относится).
Поток фактов записи накапливает consume_record_facts (AD-4). Загрузка и
стабильная отрисовка страницы проверяются единым барьером PageReadiness. При
смонтированном RECORD сессия оставляет нативные диалоги пользователю и читает
CDP-исход accept/dismiss; скачивания и новые страницы остаются диагностикой.
При replay ответ вооружается заранее; неожиданный диалог срывает прогон без
accept/dismiss и закрывает страницу, чтобы Playwright не завис.
Сессия асинхронна (playwright.async_api): все операции прогона и записи —
корутины; единственный event loop принадлежит cli (asyncio.run); обработчики
событий страницы допустимы и синхронными, и асинхронными (playwright сам
обёртывает оба).
Таксономия отказов исполнения прогона (подклассы SessionError): NavigationFailed —
срыв навигации на странице, TargetNotFound — не найденная за отведённое время цель
действия, ActionFailed — отказ страницы/браузера исполнить операцию прогона
(элементную или page-уровневую, вне таймаута готовности), StrictAmbiguity — его
подкласс для отказа «strict mode violation» (локатор цели дал несколько
элементов): все — кандидаты в срыв шага, службы core переводят их в RunAborted
(AD-8, R8); на типизированном StrictAmbiguity core вправе продолжить перебор
кандидатов targets[] — минимальное авторизованное отступление от R8 (follow-up
D-1/D-2). Прочие отказы браузерных действий остаются SessionError —
playwright-типы не покидают platform (AD-2).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from enum import Enum
from typing import Final, Protocol, cast

from playwright.async_api import Browser, BrowserContext, Playwright, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from fbg.diaglog import diag_log
from fbg.models.scenario import (
    Target,
    TargetKind,
    ValueChange,
    Viewport,
    WheelEvent,
    select_history_value,
)
from fbg.platform.injection import (
    DEFAULT_CSS_PATH_MAX_CHARS,
    DEFAULT_CSS_PATH_MAX_DEPTH,
    ActionInjection,
    InjectionMode,
    record_diagnostics_script,
)
from fbg.platform.readiness import (
    PAGE_READY_TIMEOUT_MS,
    PageReadiness,
    Readiness,
    ReadinessFailed,
)

#: Единый дефолт HTTPS-политики для конфигурации, пробы и браузерной сессии.
DEFAULT_IGNORE_HTTPS_ERRORS: Final[bool] = False

_RECORD_BARRIER_MAX_ATTEMPTS: Final[int] = 5
_RECORD_BARRIER_RETRY_DELAY_S: Final[float] = 0.05
_DIALOG_POLL_INTERVAL_S: Final[float] = 0.01
_NAVIGATION_CONTEXT_DESTROYED: Final[str] = "execution context was destroyed"
_NAVIGATION_INTERRUPTED: Final[str] = "is interrupted by another navigation"
_NAVIGATION_MAX_ATTEMPTS: Final[int] = 3
_NAVIGATION_TIMEOUT_MS: Final[float] = float(PAGE_READY_TIMEOUT_MS)
_VOLATILE_FIELD_CLASSES_RE: Final[re.Pattern[str]] = re.compile(
    r"\.(?:v-field--(?:active|dirty|focused)|cell_(?:selected|active))(?![\w-])"
)
_NO_RETRY_RESULT: Final[object] = object()

#: Контейнерные теги data-контекста (таблица/список) в якорной цепи шага
#: (правка 2026-12-11, регрессия ИФТ): позиция строки/ячейки/пункта в данных
#: не гарантирует ту же сущность между записью и реплеем — для якорей сквозь
#: эти теги правило немедленного fallback (schema-v6) не применяется, и
#: семантическая цель получает полное автоожидание вместо мгновенного
#: TargetNotFound по присутствующему позиционному css-пути.
_DATA_CONTEXT_TAGS: Final[frozenset[str]] = frozenset(
    {"table", "thead", "tbody", "tfoot", "tr", "td", "th", "ul", "ol", "li"}
)


#: HTTP-методы мутирующих запросов сохранения (слой сохранений v8): чтения и
#: CORS preflight (GET/HEAD/OPTIONS) не порождают save_response, чтобы фоновые
#: опросы портала не перехватывали исход клика «Сохранить» и не засоряли поток.
_SAVE_HTTP_METHODS: Final[frozenset[str]] = frozenset(
    {"POST", "PUT", "PATCH", "DELETE"}
)


def _response_timings_ms(request: object) -> tuple[int | None, int]:
    """Метки (request_t, response_t) в миллисекундах эпохи браузера (или fallback
    по системным часам Python, если request.timing недоступен)."""

    fallback = round(time.time() * 1000)
    timing = getattr(request, "timing", None)
    if not isinstance(timing, Mapping):
        return None, fallback
    start_time = timing.get("startTime")
    if (
        not isinstance(start_time, (int, float))
        or isinstance(start_time, bool)
        or not math.isfinite(start_time)
        or start_time <= 0
    ):
        return None, fallback
    request_t = round(start_time)
    response_start = timing.get("responseStart")
    if (
        isinstance(response_start, (int, float))
        and not isinstance(response_start, bool)
        and math.isfinite(response_start)
        and response_start >= 0
    ):
        return request_t, round(start_time + response_start)
    return request_t, fallback


def chain_passes_data_context(chain: str) -> bool:
    """Цепочка css-кандидата проходит сквозь data-контекст (тикет 2.24).

    Единая точка чтения ``_DATA_CONTEXT_TAGS`` для слоёв выше platform: core
    спрашивает здесь, не дублируя список тегов. Цепочка — value кандидата
    вида ``body > div > table > tbody > tr:nth-child(6) > td:nth-child(1) >
    a``; тегами звена считается часть до ``:`` (селектор псевдокласса отбрасывается).
    Не-цепочка (классовый css без ``" > "``) — ``False``: позиционным кандидатом
    она не является, вопрос о data-контексте к ней не относится.

    Формат звеньев не валидируется (в отличие от ``_parse_anchor_chain``):
    отказ решения по неканоничной цепочке не должен скрывать data-контекст,
    найденный в явном звене.
    """

    if " > " not in chain:
        return False
    tags = {part.split(":", 1)[0].strip().lower() for part in chain.split(" > ")}
    return bool(tags & _DATA_CONTEXT_TAGS)


def _resolve_debug_log(message: str) -> None:
    """Диагножурнал разрешения целей (HITL №19→20; закреплён follow-up V-4):
    строки stderr только при FBG_RESOLVE_LOG=1 — терминальное эхо остаётся
    env-гейтованным, тексты прежние; та же строка дословно дублируется в
    файловый диагножурнал рядом с отчётом (его открывает cli на каждый ``fbg
    run``), журнал закрыт — дублирование тихо ничего не пишет."""

    line = f"[resolve] {message}"
    if os.environ.get("FBG_RESOLVE_LOG") == "1":
        print(line, file=sys.stderr)
    diag_log(line)


class SessionError(RuntimeError):
    """Инфраструктурный отказ сессии: неверное состояние, гейт входа, недоступность страницы."""


class NavigationFailed(SessionError):
    """Срыв навигационного шага (ошибка загрузки страницы) — кандидат в срыв прогона (AD-8)."""


class TargetNotFound(SessionError):
    """Цель действия не найдена/не готова за отведённый таймаут (FR-22) — кандидат
    в срыв шага (AD-8); core перебирает следующий кандидат targets[]."""


class ActionFailed(SessionError):
    """Отказ исполнения операции прогона: страница/браузер не выполнили действие
    (page-операция или элементная операция, отказ вне таймаута готовности цели,
    R8) — кандидат в срыв шага (AD-8); core переводит его в RunAborted. Не
    маскируется под TargetNotFound: перебор кандидатов на него не реагирует."""


class StrictAmbiguity(ActionFailed):
    """Отказ «strict mode violation»: локатор цели дал несколько элементов
    страницы (дубликаты текста, общие классы — D-1). Подкласс ActionFailed —
    типизированная точка смягчения AD-8/R8, авторизованная follow-up тикетом
    D-1/D-2: core вправе продолжить перебор кандидатов targets[] на этот отказ.
    Семантика родителя сохранена: кандидат в срыв шага, под TargetNotFound не
    маскируется; исчерпание целей по-прежнему RunAborted, прочий ActionFailed
    срывает шаг немедленно."""


#: Один раунд зонда материализации (follow-up V-1): продвигает scrollTop
#: каждого прокручиваемого потомка body на ~0.8 его высоты с заворотом к
#: началу; возвращает число продвинутых контейнеров. Контейнер прокручиваем,
#: если computed overflowY равен auto|scroll и scrollHeight больше clientHeight.
#: Окно и сам document не трогаются (R1): перебираются только descendants
#: элемента body, window.scrollTo зонда не касается.
_PROBE_SCROLL_ROUND_JS: Final[str] = """() => {
    if (!document.body) {
        return 0;
    }
    let moved = 0;
    const nodes = document.body.querySelectorAll('*');
    for (const node of nodes) {
        // Дешёвый фильтр до getComputedStyle: почти все узлы страницы не
        // прокручиваются, а чтение scrollHeight/clientHeight заметно дешевле
        // разрешения стилей — раунд тяжёлого DOM укладывается ближе к капу.
        const limit = node.scrollHeight - node.clientHeight;
        if (limit <= 0) {
            continue;
        }
        const overflowY = window.getComputedStyle(node).overflowY;
        if (overflowY !== 'auto' && overflowY !== 'scroll') {
            continue;
        }
        const advance = Math.max(1, Math.round(node.clientHeight * 0.8));
        let top;
        if (node.scrollTop >= limit) {
            top = 0;  // у дна — заворот к началу (следующий виток покрытия)
        } else {
            // Мелкий контейнер (limit меньше шага) тоже двигается: первый
            // виток зажимается к дну, ленивые пункты чуть ниже фолда
            // материализуются сразу.
            top = Math.min(node.scrollTop + advance, limit);
        }
        if (top !== node.scrollTop) {
            node.scrollTop = top;
            moved += 1;
        }
    }
    return moved;
}"""

#: Пауза раунда зонда на отрисовку после прокрутки контейнеров, секунд
#: (матрица follow-up V-1: «короткая пауза на отрисовку»).
_PROBE_RENDER_PAUSE_S: Final[float] = 0.12

_PAGE_STATE_JS: Final[str] = """() => {
    const countRendered = selector => {
        let count = 0;
        for (const element of document.querySelectorAll(selector)) {
            if (element.getClientRects().length > 0 &&
                element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) {
                count += 1;
            }
        }
        return count;
    };
    const main = document.querySelector('main');
    return {
        visibility: document.visibilityState,
        ready_state: document.readyState,
        progress_indicators: countRendered(
            '[aria-busy="true"], [role="progressbar"], progress',
        ),
        tables: countRendered('table'),
        rows: countRendered('tbody tr'),
        links: countRendered('main a'),
        alerts: countRendered('[role="alert"]'),
        main_text_chars: main ? (main.textContent || '').trim().length : 0,
    };
}"""


class SessionState(Enum):
    """Состояния стейт-машины сессии (AD-3)."""

    NEW = "new"
    OPENED = "opened"
    LOGIN_CONFIRMED = "login_confirmed"


class ElementFace(Protocol):
    """Минимальная грань элемента (playwright Locator): действие с автоожиданием.

    Асинхронная грань (playwright.async_api): действия и чтения — корутины;
    locator()/nth() остаются синхронными (у playwright они таковы же).
    """

    async def click(self, *, timeout: float) -> None:
        """Клик по элементу; ожидание готовности элемента Playwright (R7)."""
        ...

    async def dblclick(self, *, timeout: float) -> None:
        """Физический двойной клик по элементу с автоожиданием."""
        ...

    async def hover(self, *, timeout: float) -> None:
        """Наведение курсора; ожидание готовности элемента Playwright."""
        ...

    async def fill(self, value: str, *, timeout: float) -> None:
        """Коалесцированный ввод текста в поле (замена содержимого целиком)."""
        ...

    async def select_option(self, value: str, *, timeout: float) -> None:
        """Выбор опции по значению option."""
        ...

    async def evaluate(
        self, script: str, arg: object = None, *, timeout: float | None = None
    ) -> object:
        """Вычисление JS на найденном элементе с таймаутом ожидания."""
        ...

    def locator(self, selector: str) -> ElementFace:
        """Относительный локатор для связанного видимого control."""
        ...

    async def count(self) -> int:
        """Число элементов страницы, совпадающих с локатором; без ожидания
        (мгновенная проверка присутствия — пред-проверка зонда материализации).
        """
        ...

    def nth(self, index: int) -> ElementFace:
        """Локатор, ограниченный одним совпадением по порядковому индексу
        (механика дизамбигуации по видимости — follow-up V-2); без ожидания.
        """
        ...

    async def is_visible(self) -> bool:
        """Видимость элемента страницы; мгновенная проверка без ожидания
        (механика дизамбигуации и аудита целей — follow-up V-2).
        """
        ...

    async def chain(self) -> list[str] | None:
        """Родословная элемента (follow-up V-3): сегменты «тег[:nth-child(k)]»
        снизу вверх, без html/body — мгновенное чтение по nth-грани без единого
        ожидания; механика недоступна или элемент вне родословной — None
        (клон без цепи, best-effort для argmax структурного уточнения).
        """
        ...


class KeyboardFace(Protocol):
    """Минимальная грань клавиатуры страницы: page-уровневое нажатие."""

    async def press(self, key: str) -> None:
        """Нажатие клавиши по значению KeyboardEvent.key дословно (AD-6)."""
        ...

    async def down(self, key: str) -> None:
        """Удержание модификатора для последующих событий мыши."""
        ...

    async def up(self, key: str) -> None:
        """Отпускание удерживаемого модификатора."""
        ...


class MouseFace(Protocol):
    """Минимальная грань мыши страницы: координатная механика переноса (R-6)."""

    async def move(self, x: float, y: float) -> None:
        """Перемещение курсора в точку страницы (page-координаты, px)."""
        ...

    async def wheel(self, delta_x: float, delta_y: float) -> None:
        """Событие колёсика мыши с дельтами в пикселях."""
        ...

    async def down(self) -> None:
        """Нажатие основной кнопки мыши."""
        ...

    async def up(self) -> None:
        """Отпускание основной кнопки мыши."""
        ...


class CdpFace(Protocol):
    """Узкая CDP-грань записи исходов нативных диалогов Chromium."""

    def on(self, event: str, f: Callable[..., object]) -> None:
        ...

    async def send(self, method: str, params: dict[str, object] | None = None) -> object:
        ...


class PortalContext(Protocol):
    """Минимальная грань контекста страницы (playwright BrowserContext):
    подписка на события уровня контекста — новые страницы, открытые кем угодно
    (записываемой страницей или пользователем headed-окна)."""

    def on(self, event: str, f: Callable[..., object]) -> None:
        """Подписка на событие контекста ('page'); объект передаётся обработчику.
        Обработчик может быть async-функцией: playwright.async_api запускает
        вернувшуюся корутину как задачу (event_emitter, awaitable-listener)."""
        ...

    async def new_cdp_session(self, page: PortalPage) -> CdpFace:
        """CDP-канал страницы для Page.javascriptDialogClosed."""
        ...


class PortalPage(Protocol):
    """Минимальная грань страницы, необходимая сессии; подменяется фейками в тестах."""

    async def goto(self, url: str, *, wait_until: str, timeout: float) -> object:
        """Начало перехода по URL с wait_until=commit и таймаутом в мс."""
        ...

    async def add_init_script(self, script: str) -> None:
        """Регистрация скрипта инициализации (доставка инъекции, AD-4);
        в playwright.async_api — корутина."""
        ...

    async def expose_binding(self, name: str, callback: Callable[..., None]) -> None:
        """Регистрация биндинга доставки (механика инъекции, AD-4/AD-5);
        в playwright.async_api — корутина."""
        ...

    def on(self, event: str, f: Callable[..., object]) -> None:
        """Подписка на событие страницы (нативные диалоги и скачивания записи);
        объект события передаётся обработчику аргументом. Обработчик может быть
        async-функцией: playwright.async_api запускает вернувшуюся корутину как
        задачу на следующей итерации цикла событий (event_emitter)."""
        ...

    @property
    def context(self) -> PortalContext:
        """Контекст страницы — подписка уровня контекста (новые страницы записи)."""
        ...

    def locator(self, selector: str) -> ElementFace:
        """Структурная цель: CSS-селектор."""
        ...

    def get_by_text(self, text: str) -> ElementFace:
        """Семантическая цель: видимый текст элемента."""
        ...

    def get_by_label(self, text: str) -> ElementFace:
        """Семантическая цель: подпись поля/кнопки."""
        ...

    def get_by_placeholder(self, text: str) -> ElementFace:
        """Семантическая цель: placeholder поля ввода."""
        ...

    def get_by_test_id(self, test_id: str) -> ElementFace:
        """Семантическая цель: тестовый атрибут (дефолтный data-testid)."""
        ...

    @property
    def keyboard(self) -> KeyboardFace:
        """Клавиатура страницы для page-уровневых нажатий."""
        ...

    @property
    def mouse(self) -> MouseFace:
        """Мышь страницы для координатных действий."""
        ...

    async def evaluate(self, script: str, arg: object = None) -> object:
        """Вычисление JS на странице (внутренняя механика platform, AD-2)."""
        ...


class NavigationGateway(Protocol):
    """Узкий интерфейс сессии для служб core (AD-2/AD-3).

    Объявляется только здесь; свои Protocol-срезы в core запрещены.
    Таксономия отказов (AD-3 vs AD-8): до подтверждения входа любая операция
    отклоняется гейтом — SessionError (инфраструктурный отказ, проходит насквозь);
    срывы исполнения прогона — подклассы-кандидаты в RunAborted: NavigationFailed
    (навигация/готовность), TargetNotFound (цель не готова за таймаут), ActionFailed
    (отказ исполнить действие).
    """

    async def goto(self, url: str) -> None:
        """Переход и ожидание полной готовности страницы."""
        ...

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
        """Клик по первому доступному кандидату; до подтверждения входа отклоняется гейтом.

        hint (follow-up V-3) — записанная позиционная css-цепочка шага
        («тег[:nth-child(k)] > …»): подсказка структурного уточнения при кратных
        видимых клонах кандидата; None — у шага цепочного css-кандидата нет.
        expect_texts — text-значения того же шага: структурный победитель
        css-кандидата сверяется с ними, конфликтный по тексту элемент
        отбрасывается в пользу перебора остальных кандидатов (страховка от
        тихого клика мимо — регрессия меню ДЗО 2026-12-03).
        popup_scope — путь слоя попапа, открытого этой же ячейкой («body >
        div:nth-child(k)», дифф детей body): text-вариант ищется только внутри
        него; None — прежние пути разрешения (choice).
        """
        ...

    async def double_click(
        self, target: Target, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Двойной клик по цели с обычными fallback и готовностью элемента."""
        ...

    async def hover(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        """Наведение на цель; перебор кандидатов — забота core (порядок targets[]).
        hint — структурный якорь шага (follow-up V-3), как у click.
        """
        ...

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
        """Ввод value/before_value или перехода истории редактора.

        forward — направление цепочки истории для шага type (чётность итерации
        прогона, 2.26/AC4): True — вперёд (ставит after записи), False — вспять
        (откатывает к before). Без editor_history направление не применяется.
        """
        ...

    async def read_value(
        self, target: Target, timeout_ms: int, *, hint: str | None = None
    ) -> str | list[str] | None:
        """Текущее значение редактора через уже разрешённую цель.

        Мульти-ячейка с выбором нескольких значений (2.26) отдаёт набор чипов
        (список строк); одиночная — строку; состояние не прочитано — None.
        """
        ...

    async def click_chip_cross(self, cell: str, chip: str) -> bool:
        """JS-снятие чипа мульти-ячейки (2.26): чип ищется точным текстом внутри
        ячейки по css-пути ``cell``, крестик очистки — любой вложенности внутри
        чипа; разметка чипа не предполагается. True — клик отправлен; False —
        чип или его крестик в DOM не найдены."""
        ...

    async def overlay_layer_paths(self) -> tuple[str, ...]:
        """Пути видимых слоёв-оверлеев страницы и их детей-попапов.

        Слои — прямые дети body («body > div:nth-child(k)»), чьё поддерево не
        содержит main и несёт видимый контент; рядом с каждым слоем идут пути
        его видимых детей («… > div:nth-child(m)») — уровень экземпляров
        попапов: портал монтирует все меню детьми одного постоянного оверлея,
        поэтому новый попап может не появиться среди прямых детей body.

        Диагностический снимок для привязки опции к попапу своей ячейки:
        реплеер снимает до и после клика по иконке списка и ищет новый путь.
        Best-effort: отказ чтения — пустой кортеж, прежние пути разрешения."""
        ...

    async def dismiss_choice_popup(self) -> None:
        """Закрыть открытое меню выбора внешним событием указателя (clickOutside
        слоя меню): клик по телу ячейки ради закрытия рискует попасть в крестик
        чипа. Best-effort: меню не открыто — no-op."""
        ...

    async def select_option(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Выбор опции по значению в выпадающем списке цели.
        hint — структурный якорь шага (follow-up V-3), как у click.
        """
        ...

    async def press_key(self, key: str) -> None:
        """Page-уровневое нажатие клавиши KeyboardEvent.key дословно, без цели;
        отказ исполнения — ActionFailed (кандидат в срыв шага, AD-8)."""
        ...

    async def scroll_to(self, x: int, y: int) -> None:
        """Прокрутка окна к точке страницы {x, y} (page-координаты, px);
        отказ исполнения — ActionFailed."""
        ...

    async def scroll_target_to(
        self,
        target: Target,
        x: int,
        y: int,
        timeout_ms: int,
        *,
        hint: str | None = None,
    ) -> None:
        """Прокрутка найденного элемента к его scrollLeft/scrollTop."""
        ...

    async def wheel(self, events: Sequence[WheelEvent]) -> None:
        """Серия событий колёсика в записанных viewport-координатах."""
        ...

    async def targets_present(self, targets: Sequence[Target]) -> bool:
        """Есть ли в DOM хоть одна из целей: мгновенная проверка count() без
        ожидания — пред-проверка зонда материализации (follow-up V-1); отказ
        проверки одной цели трактуется как её отсутствие (best-effort)."""
        ...

    async def probe_materialize(self, targets: Sequence[Target], max_ms: int) -> bool:
        """Ограниченный зонд материализации (follow-up V-1): пошаговая прокрутка
        внутренних прокручиваемых контейнеров страницы (не окна, R1) с проверкой
        появления целей между раундами; True — какая-то цель появилась в DOM до
        истечения дедлайна max_ms, False — кап исчерпан, прокручиваемых
        контейнеров нет либо механика зонда недоступна (штатный перебор
        кандидатов продолжается как прежде)."""
        ...

    async def diagnose_targets(self, targets: Sequence[Target]) -> list[str]:
        """Мгновенный аудит целей (follow-up V-2): по каждой цели вердикт без
        единого ожидания — «нет в DOM», «1 совпадение, видим», «1 совпадение,
        не видим», «N совпадений, видимы M»; порядок результатов соответствует
        порядку targets[]. Отказ диагностики одной цели — честная пометка
        «неизвестно» (best-effort: аудит причины отказа не срывает abort и не
        маскирует реальную поломку — её вскроет сам отчёт).
        """
        ...

    async def drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> None:
        """Перенос координатной механикой мыши: move → down → move → up (R-6);
        отказ исполнения — ActionFailed."""
        ...

    async def wait_ready(self) -> None:
        """Ожидание загрузки ресурсов и стабильной отрисовки текущей страницы."""
        ...

    async def arm_dialog(self, accept: bool, value: str | None) -> None:
        """Вооружает единственный ответ до действия-триггера диалога."""
        ...

    async def consume_dialog_response(self, timeout_ms: int) -> None:
        """Ждёт фактический диалог в пределах step timeout."""
        ...


class BrowserSession:
    """Живая видимая сессия Chromium вокруг системного Google Chrome.

    Единственный владелец playwright-объектов (AD-3): открытие окна на
    portal_url, стейт-машина, гейт входа, навигация и действия прогона. Запуск —
    ``launch(channel="chrome", headless=False)``, скачивание браузеров не нужно.
    Тесты подменяют страницу параметром ``page``; рабочий путь создаёт её сам.
    Параметр ``headless`` — только для интеграционных тестов (запрет headless
    ограничивает прогон инструмента FR-14, не тесты).
    """

    def __init__(
        self,
        portal_url: str,
        page: PortalPage | None = None,
        *,
        headless: bool = False,
        ignore_https_errors: bool = DEFAULT_IGNORE_HTTPS_ERRORS,
        readiness: Readiness | None = None,
    ) -> None:
        self._portal_url = portal_url.rstrip("/")
        self._ignore_https_errors = ignore_https_errors
        self._state = SessionState.NEW
        self._page: PortalPage | None = page
        self._injection: ActionInjection | None = None
        self._injection_mode = InjectionMode.OFF
        self._readiness = readiness
        #: Факты записи (пачки событий биндинга, SPA-маркеры и диагностические
        #: факты диалога/скачивания/вкладки) в порядке прибытия; наполняется
        #: только при смонтированном RECORD, слив — consume_record_facts.
        self._record_facts: list[dict[str, object]] = []
        self._record_cdp: CdpFace | None = None
        self._dialog_response: tuple[bool, str | None] | None = None
        self._dialog_consumed = False
        self._dialog_error: str | None = None
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._headless = headless

    @property
    def state(self) -> SessionState:
        """Текущее состояние стейт-машины."""

        return self._state

    def browser_version(self) -> str:
        """Версия браузера живой сессии (профиль отчёта, AD-9): ``Browser.version``
        после запуска Playwright; «unknown» до запуска или на подменной странице —
        настоящий браузер не стартовал.

        Аксессор cli для снапшота окружения; NavigationGateway не расширяет
        (службам core версия браузера не нужна).
        """

        browser = self._browser
        if browser is None:
            return "unknown"
        return browser.version

    def runtime_mode(self) -> str:
        """Режим окна сессии для профиля отчёта (AD-9): «headless»/«headed»."""

        return "headless" if self._headless else "headed"

    async def open(
        self,
        viewport: Viewport | None = None,
        injection_mode: InjectionMode = InjectionMode.OFF,
        *,
        css_path_max_depth: int = DEFAULT_CSS_PATH_MAX_DEPTH,
        css_path_max_chars: int = DEFAULT_CSS_PATH_MAX_CHARS,
    ) -> None:
        """Открывает видимое окно на portal_url; состояние → opened (AD-3, FR-14).

        Viewport сценария применяется один раз при создании контекста (R-8).
        Прогон использует OFF и единый барьер готовности страницы; запись —
        RECORD с приёмниками событий и SPA-переходов для классификации шагов.
        Пределы структурного css-пути записи (follow-up D-2(v)) передаются в
        инъекцию и действуют только в record. Повторное open() после неудачи
        инъекцию не перемонтирует — действует режим первого монтирования.
        """

        if self._state is not SessionState.NEW:
            raise SessionError(f"сессия уже открыта (состояние: {self._state.value})")
        page = self._page
        if page is None:
            page = await self._launch_page(viewport)
            self._page = page
            if self._readiness is None:
                self._readiness = PageReadiness(page)
        if self._injection is None:
            injection = ActionInjection(
                css_path_max_depth=css_path_max_depth,
                css_path_max_chars=css_path_max_chars,
            )
            injection.set_mode(injection_mode)
            await injection.mount(
                page,
                on_transition=self._receive_transition,
                on_events=self._receive_record_batch,
            )
            self._injection = injection
            self._injection_mode = injection_mode
            page.on("dialog", self._on_dialog)
            if injection_mode is InjectionMode.RECORD:
                cdp = await page.context.new_cdp_session(page)
                await cdp.send("Page.enable")
                cdp.on("Page.javascriptDialogClosed", self._on_record_dialog_closed)
                self._record_cdp = cdp
                page.on("download", self._on_record_download)
                page.on("response", self._on_record_response)
                page.context.on("page", self._on_record_page)
        try:
            await page.goto(
                self._portal_url,
                wait_until="commit",
                timeout=_NAVIGATION_TIMEOUT_MS,
            )
            if self._readiness is not None:
                await self._readiness.wait()
        except Exception as exc:
            raise SessionError(f"портал {self._portal_url} не открылся: {exc}") from exc
        self._state = SessionState.OPENED

    def confirm_login(self) -> None:
        """Фиксирует подтверждённый пользователем ручной вход: opened → login_confirmed (AD-3)."""

        if self._state is not SessionState.OPENED:
            raise SessionError(
                f"подтвердить вход можно только из состояния opened, текущее: {self._state.value}"
            )
        self._state = SessionState.LOGIN_CONFIRMED

    async def goto(self, url: str) -> None:
        """Начинает переход по commit и ждёт полной готовности итогового документа."""

        page = self._require_run_state()
        for attempt in range(_NAVIGATION_MAX_ATTEMPTS):
            try:
                await page.goto(url, wait_until="commit", timeout=_NAVIGATION_TIMEOUT_MS)
            except Exception as exc:
                if self._dialog_error is not None:
                    raise ActionFailed(self._dialog_error) from exc
                interrupted = _NAVIGATION_INTERRUPTED in str(exc).lower()
                if not interrupted or attempt == _NAVIGATION_MAX_ATTEMPTS - 1:
                    raise NavigationFailed(f"переход на {url} не удался: {exc}") from exc
                try:
                    await self.wait_ready()
                except NavigationFailed as wait_exc:
                    raise NavigationFailed(
                        f"переход на {url} не удался: {exc}; "
                        f"ожидание параллельного перехода не удалось: {wait_exc}"
                    ) from wait_exc
            else:
                await self.wait_ready()
                return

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
        """Клик по цели; choice ограничивает вариант записанным popup-контейнером.

        expect_texts — text-значения того же шага: у css-кандидата структурный
        победитель сверяется с ними, противоречащий текстом элемент отбрасывается
        (страховка от тихого клика мимо — регрессия меню ДЗО 2026-12-03).
        popup_scope — слой попапа, открытый этой же ячейкой; text-вариант
        ищется только внутри него (прогон 2026-12-30: «первый клон вне main»
        попадал в чужой открытый попап и добавлял чип не в ту ячейку).
        """

        await self._element_action(
            target,
            timeout_ms,
            lambda face, action_timeout: face.click(timeout=action_timeout),
            hint=hint,
            choice_option=choice,
            expect_texts=expect_texts,
            popup_scope=popup_scope,
        )

    async def double_click(
        self, target: Target, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Двойной клик по ячейке, даже если её псевдоэлемент закрывает textarea."""

        await self._element_action(
            target,
            timeout_ms,
            lambda face, action_timeout: face.dblclick(timeout=action_timeout),
            hint=hint,
            editable_cell=True,
        )

    async def hover(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        """Наведение на цель с автоожиданием готовности; hint — якорь шага (V-3)."""

        await self._element_action(
            target,
            timeout_ms,
            lambda face, action_timeout: face.hover(timeout=action_timeout),
            hint=hint,
            covered_hover_skip=True,
        )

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
        """Ввод значения с сохранением позиции обратной истории редактора."""

        async def _fill(face: ElementFace, action_timeout: float) -> int | None:
            cell = await _covered_editable_cell(face)
            if cell is not face:
                await cell.dblclick(timeout=action_timeout)
            selected = value
            next_cursor: int | None = None
            if editor_history is not None or before_value is not None:
                current = await face.evaluate(
                    """(element) => {
                        if (element instanceof HTMLInputElement ||
                            element instanceof HTMLTextAreaElement ||
                            element instanceof HTMLSelectElement) return element.value;
                        return element.isContentEditable ? element.innerText : null;
                    }""",
                    timeout=action_timeout,
                )
                if editor_history is not None:
                    history_selected, next_cursor = select_history_value(
                        editor_history,
                        current if isinstance(current, str) else None,
                        editor_cursor,
                        forward=forward,
                    )
                    # enter_text — текст-поле: цепочка возвращает строку; набор
                    # чипов (tuple) канонизируется в склеенную строку (канон v6).
                    selected = (
                        history_selected
                        if isinstance(history_selected, str)
                        else " ".join(history_selected)
                    )
                    _resolve_debug_log(
                        f"ввод: текущее={current!r}, выбрано={selected!r}, "
                        f"прямо={forward}"
                    )
                elif current == value and before_value is not None:
                    selected = before_value
            await face.fill(selected, timeout=action_timeout)
            return next_cursor

        result = await self._element_action(target, timeout_ms, _fill, hint=hint)
        return cast("int | None", result)

    async def read_value(
        self, target: Target, timeout_ms: int, *, hint: str | None = None
    ) -> str | list[str] | None:
        """Читает значение resolved-контрола, подпись radio-группы или набор
        чипов мульти-ячейки (2.26)."""

        result = await self._element_action(
            target,
            timeout_ms,
            lambda face, action_timeout: face.evaluate(
                _CHOICE_VALUE_JS, timeout=action_timeout
            ),
            hint=hint,
        )
        if isinstance(result, str):
            return result
        # Модель наборов (2.26): мульти-ячейка отдаёт набор чипов (список строк).
        if isinstance(result, list) and all(isinstance(item, str) for item in result):
            return result
        return None

    async def click_chip_cross(self, cell: str, chip: str) -> bool:
        """JS-снятие чипа мульти-ячейки (2.26): чип точным текстом, крестик
        любой вложенности внутри чипа; разметка чипа не предполагается."""

        page = self._require_run_state()
        try:
            result = await page.evaluate(_CHIP_CROSS_JS, [cell, chip])
            self._raise_dialog_error()
        except ActionFailed:
            raise
        except Exception as exc:
            if self._dialog_error is not None:
                raise ActionFailed(self._dialog_error) from exc
            raise ActionFailed(f"JS-снятие чипа {chip!r} не удалось: {exc}") from exc
        return bool(result)

    async def overlay_layer_paths(self) -> tuple[str, ...]:
        """Снимок видимых слоёв-оверлеев и их детей-попапов; best-effort —
        отказ чтения даёт ()."""

        page = self._require_run_state()
        try:
            result: object = await page.evaluate(_OVERLAY_LAYERS_JS)
            self._raise_dialog_error()
        except Exception as exc:
            if self._dialog_error is not None:
                raise ActionFailed(self._dialog_error) from exc
            _resolve_debug_log(
                f"слои оверлеев не прочитаны ({type(exc).__name__}) — "
                "привязка опции к попапу недоступна"
            )
            return ()
        if not isinstance(result, list):
            return ()
        return tuple(str(item) for item in result if isinstance(item, str))

    async def dismiss_choice_popup(self) -> None:
        """Закрывает открытое меню выбора синтетическим внешним pointerdown."""

        page = self._require_run_state()
        try:
            await page.evaluate(_DISMISS_POPUP_JS)
        except ActionFailed:
            raise
        except Exception as exc:
            if self._dialog_error is not None:
                raise ActionFailed(self._dialog_error) from exc
            return

    async def select_option(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Выбор опции по значению в списке цели с автоожиданием; hint — якорь шага (V-3)."""

        await self._element_action(
            target,
            timeout_ms,
            lambda face, action_timeout: face.select_option(value, timeout=action_timeout),
            hint=hint,
        )

    async def press_key(self, key: str) -> None:
        """Page-уровневое нажатие клавиши без цели (фокус управляется шагами ввода)."""

        await self._page_action(
            lambda page: page.keyboard.press(key),
            f"нажатие клавиши {key!r} не удалось",
        )

    async def scroll_to(self, x: int, y: int) -> None:
        """Прокрутка окна к точке страницы {x, y} (page-координаты, px)."""

        async def _scroll(page: PortalPage) -> None:
            await page.evaluate("([x, y]) => window.scrollTo(x, y)", [x, y])

        await self._page_action(_scroll, f"прокрутка к ({x}, {y}) не удалась")

    async def scroll_target_to(
        self,
        target: Target,
        x: int,
        y: int,
        timeout_ms: int,
        *,
        hint: str | None = None,
    ) -> None:
        """Прокрутка элемента к записанным горизонтальному и вертикальному смещениям."""

        async def _scroll(face: ElementFace, action_timeout: float) -> None:
            await face.evaluate(
                "(element, [x, y]) => { element.scrollLeft = x; element.scrollTop = y; }",
                [x, y],
                timeout=action_timeout,
            )

        await self._element_action(target, timeout_ms, _scroll, hint=hint)

    async def wheel(self, events: Sequence[WheelEvent]) -> None:
        """Воспроизведение записанных событий колёсика без целевого селектора."""

        await self._page_action(
            lambda page: _dispatch_wheel(page, events),
            "события колёсика мыши не удались",
        )

    async def targets_present(self, targets: Sequence[Target]) -> bool:
        """Проверка присутствия целей в DOM без ожидания (реализация
        NavigationGateway, follow-up V-1): пред-проверка зонда материализации —
        цели есть, зонд не запускается вовсе. Playwright-механика count() без
        автоожидания; отказ проверки одной цели трактуется как её отсутствие
        (best-effort: последующий перебор кандидатов вскроет реальный отказ).
        """

        page = self._require_run_state()
        return await _targets_in_dom(page, targets)

    async def probe_materialize(self, targets: Sequence[Target], max_ms: int) -> bool:
        """Ограниченный зонд материализации (реализация NavigationGateway,
        follow-up V-1): раундами прокручивает внутренние прокручиваемые
        контейнеры страницы и между раундами проверяет появление целей.

        Раунд = один JS-проход по scrollable-потомкам body (overflowY auto|scroll,
        scrollHeight > clientHeight; шаг ~0.8 высоты контейнера с заворотом к
        началу от дна) + пауза на отрисовку; окно не прокручивается
        (window.scrollTo зонда не касается) и wheel-события не эмулируются.
        Дедлайн — max_ms, проверяется между раундами: один непрерываемый
        JS-раунд тяжёлого DOM может его перейти (кап best-effort). Появление
        любой цели из переданного списка завершает зонд немедленно (True).
        Проход без продвинутых контейнеров (прокручиваемых нет) завершает зонд
        немедленно (False) — раундам нечего двигать и в дальнейшем. Кап исчерпан
        — False: вызывающий core продолжит штатный перебор кандидатов дословно
        прежним порядком. Отказ механики зонда (evaluate/locator недоступны) —
        тоже False, не отказ прогона: зонд добавочный механизм, реальная поломка
        страницы всплывёт в переборе.
        """

        page = self._require_run_state()
        if max_ms <= 0:  # защитно: core не вызывает зонд при выключенном капе
            return False
        deadline = time.monotonic() + max_ms / 1000.0
        while time.monotonic() < deadline:
            try:
                moved = await page.evaluate(_PROBE_SCROLL_ROUND_JS)
                if not moved:
                    # Прокручиваемых контейнеров нет — зонд завершается немедленно
                    # (матрица follow-up V-1); дальнейшие раунды нечего двигать.
                    return False
                await asyncio.sleep(_PROBE_RENDER_PAUSE_S)
                if await _targets_in_dom(page, targets):
                    return True
            except Exception:
                return False  # механика зонда недоступна — перебор продолжится как прежде
        return False

    async def diagnose_targets(self, targets: Sequence[Target]) -> list[str]:
        """Мгновенный аудит целей (реализация NavigationGateway, follow-up V-2):
        по каждой цели счётчик совпадений и видимость без единого ожидания —
        хвост-аудит причины исчерпания кандидатов делает класс отказа
        диагностируемым из отчёта («нет в DOM» / «есть, но невидим» /
        «неоднозначен»). Механика — count()/is_visible() локаторов; отказ
        проверки одной цели — честная пометка «неизвестно», аудит остальных
        продолжается (best-effort: реальная поломка страницы вскроется отчётом
        и самим срывом шага).
        """

        page = self._require_run_state()
        return [await _target_diagnosis(page, target) for target in targets]

    async def diagnose_page(self) -> str:
        """Счётчики DOM и состояние документа без текстового содержимого страницы."""

        page = self._require_run_state()
        state = await page.evaluate(_PAGE_STATE_JS)
        if not isinstance(state, dict):
            raise SessionError("диагностика страницы вернула неверный формат")
        return json.dumps(state, ensure_ascii=False, sort_keys=True)

    async def drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> None:
        """Перенос координатной механикой мыши: move → down → move → up (R-6).

        Схема v1 задаёт coords в page-координатах документа; мышь Playwright
        ходит в viewport-координатах, поэтому перед перемещениями вычитается
        текущая прокрутка страницы.
        """

        async def _drag(page: PortalPage) -> None:
            scroll = cast(
                "tuple[float, float]",
                await page.evaluate("() => [window.scrollX, window.scrollY]"),
            )
            scroll_x, scroll_y = scroll
            mouse = page.mouse
            await mouse.move(float(from_x) - scroll_x, float(from_y) - scroll_y)
            await mouse.down()
            await mouse.move(float(to_x) - scroll_x, float(to_y) - scroll_y)
            await mouse.up()

        await self._page_action(
            _drag,
            f"перенос ({from_x}, {from_y}) → ({to_x}, {to_y}) не удался",
        )

    async def arm_dialog(self, accept: bool, value: str | None) -> None:
        """Вооружает ответ до trigger; неожиданные диалоги не разрешает."""

        self._require_run_state()
        self._raise_dialog_error()
        if self._dialog_response is not None:
            raise ActionFailed("ответ нативному диалогу уже вооружён")
        self._dialog_response = (accept, value)
        self._dialog_consumed = False

    async def consume_dialog_response(self, timeout_ms: int) -> None:
        """Ждёт асинхронный диалог до configured step timeout."""

        page = self._require_run_state()
        deadline = time.monotonic() + timeout_ms / 1000.0
        try:
            self._raise_dialog_error()
            if self._dialog_response is None:
                raise ActionFailed("ответ нативному диалогу не был вооружён")
            while not self._dialog_consumed:
                self._raise_dialog_error()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ActionFailed(
                        f"ожидаемый нативный диалог не открылся за {timeout_ms} мс"
                    )
                try:
                    await page.evaluate("() => 0")
                except Exception as exc:
                    if self._dialog_error is not None:
                        raise ActionFailed(self._dialog_error) from exc
                    raise ActionFailed(f"ожидание нативного диалога не удалось: {exc}") from exc
                self._raise_dialog_error()
                if not self._dialog_consumed:
                    await asyncio.sleep(
                        min(_DIALOG_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic()))
                    )
            self._dialog_error = None
        finally:
            self._dialog_response = None
            self._dialog_consumed = False

    async def wait_ready(self) -> None:
        """Ждёт загрузки ресурсов и стабильной отрисовки текущей страницы."""

        self._require_run_state()
        self._raise_dialog_error()
        if self._readiness is None:
            return
        try:
            await self._readiness.wait()
        except ReadinessFailed as exc:
            if self._dialog_error is not None:
                raise ActionFailed(self._dialog_error) from exc
            raise NavigationFailed(str(exc)) from exc
        self._raise_dialog_error()

    async def record_timestamp(self) -> int:
        """Абсолютная метка timeOrigin + performance.now для action-to-ready замера."""

        page = self._require_run_state()
        try:
            value = await page.evaluate(
                "() => Math.round(performance.timeOrigin + performance.now())"
            )
        except Exception as exc:
            raise SessionError(f"не удалось прочитать часы страницы: {exc}") from exc
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise SessionError("часы страницы вернули нечисловое значение")
        return int(value)

    async def consume_record_facts(self) -> tuple[dict[str, object], ...]:
        """Факты записи, накопленные с прошлого чтения; чтение обнуляет
        накопитель (реализация приёмника записи, AD-4).

        Факты — упорядоченный поток транспортного слоя: события кликов из пачек
        record-биндинга, SPA-маркеры от переходов и диагностические факты
        (нативный диалог {method}, скачивание, вторая вкладка — без URL и
        значений), в порядке прибытия. Копятся только при смонтированном RECORD;
        классификацию в шаги выполняет core.recorder — session только накапливает
        и сливает.

        Перед чтением выполняется холостая evaluate — барьер доставки:
        конвейер CDP доносит уже испущенные
        биндинг-вызовы до Python, иначе слитый набор может не содержать действия,
        совершённого непосредственно перед командой (проверено на живом Chrome:
        без барьера доставка стоит до ближайшего обращения к странице). Навигация
        может уничтожить контекст несколько раз подряд при цепочке переходов —
        этот временный отказ повторяется с короткой паузой ограниченное число раз.
        Прочие отказы не повторяются; исчерпание попыток остаётся SessionError.
        """

        page = self._require_run_state()  # гейт: операции записи — после входа (AD-3)
        if self._injection_mode is InjectionMode.RECORD:
            for attempt in range(_RECORD_BARRIER_MAX_ATTEMPTS):
                try:
                    await page.evaluate("() => 0")
                except Exception as exc:
                    context_destroyed = _NAVIGATION_CONTEXT_DESTROYED in str(exc).lower()
                    if (
                        not context_destroyed
                        or attempt == _RECORD_BARRIER_MAX_ATTEMPTS - 1
                    ):
                        raise SessionError(
                            f"синхронизация доставки биндинга не удалась: {exc}"
                        ) from exc
                    await asyncio.sleep(_RECORD_BARRIER_RETRY_DELAY_S)
                else:
                    break
        facts = tuple(self._record_facts)
        self._record_facts.clear()
        return facts

    def current_url(self) -> str:
        """Полный URL текущего документа — диагностика срыва шага (хвост-аудит
        исчерпания кандидатов и журналы разрешения, регрессия HITL ИФТ
        2026-11-25: после полного перехода отчёт не показывал, В КАКОМ документе
        цели отсутствуют). NavigationGateway не расширяет (AD-3): replayer
        обращается утино через getattr — подмены гейта метода не несут и прежних
        дополнений не видят."""

        page = self._require_run_state()
        url = getattr(page, "url", None)
        if not isinstance(url, str) or not url:
            raise SessionError("URL текущей страницы не получен")
        return url

    async def current_path(self) -> str:
        """Путь и query текущего документа без хоста — аксессор cli для
        start_path сценария на момент start; NavigationGateway не расширяет
        (службам core путь не нужен), как browser_version (AD-9). Query может
        содержать обязательный контекст портала, поэтому сохраняется вместе с
        pathname."""

        page = self._require_run_state()
        try:
            path = await page.evaluate("() => location.pathname + location.search")
        except Exception as exc:
            raise SessionError(f"текущий путь страницы не получен: {exc}") from exc
        if not isinstance(path, str):
            raise SessionError(
                "текущий путь страницы должен быть строкой, получено: "
                f"{type(path).__name__}"
            )
        return path

    async def record_diagnostics(self) -> str:
        """Однострочная сводка о записываемом документе для журнала записи.

        Потребитель — cli: строка пишется, когда сегмент закрылся без единого
        факта, и обязана ответить, почему поток не дошёл до Python, без
        повторного живого прогона. Снимок читается одним evaluate
        (platform.injection.record_diagnostics_script — владелец имён биндинга
        доставки и флага установившегося скрипта, AD-4): адрес и готовность
        документа, наличие биндинга, признак установившегося record-скрипта,
        наблюдение верхнего фрейма, число iframe и объём отрисованного тела.

        Отказ чтения — SessionError, как у соседних аксессоров: права рвать
        сессию записи у аксессора нет, best-effort глушит его потребитель (cli).
        """

        page = self._require_run_state()
        try:
            raw = await page.evaluate(record_diagnostics_script())
        except Exception as exc:
            raise SessionError(
                f"диагностика записываемого документа не прочитана: {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise SessionError(
                "диагностика записываемого документа вернула не объект, "
                f"получено: {type(raw).__name__}"
            )

        def _value(key: str) -> str:
            """Одно поле снимка человеческим языком: булево — да/нет, число —
            числом, непустая строка — как есть. Отсутствие поля не должно ронять
            строку журнала: частичный снимок всё ещё диагностика."""

            found: object = raw.get(key)
            if isinstance(found, bool):
                return "да" if found else "нет"
            if isinstance(found, (int, float)):
                return str(found)
            if isinstance(found, str) and found:
                return found
            return "нет данных"

        return "; ".join(
            (
                f"адрес {_value('href')}",
                f"готовность {_value('ready')}",
                f"заголовок {_value('title')}",
                f"биндинг доставки {_value('binding')}",
                f"record-скрипт установлен {_value('installed')}",
                f"верхний фрейм {_value('top')}",
                f"iframe {_value('iframes')}",
                f"символов в теле {_value('body_chars')}",
            )
        )

    async def close(self) -> None:
        """Закрывает браузер; идемпотентно. Операции прогона после close отклоняются."""

        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
        self._context = None
        self._page = None
        self._record_cdp = None
        self._dialog_response = None
        self._dialog_consumed = False

    async def _on_dialog(self, *payload: object) -> None:
        if self._injection_mode is InjectionMode.RECORD:
            self._on_record_dialog(*payload)
        else:
            await self._on_replay_dialog(*payload)

    def _on_record_dialog(self, *payload: object) -> None:
        """Оставляет диалог пользователю и фиксирует границу action-to-ready."""

        dialog = payload[-1] if payload else None
        raw_method = getattr(dialog, "type", "unknown")
        method = raw_method if isinstance(raw_method, str) and raw_method else "unknown"
        opened_t = round(time.time() * 1000)
        self._record_facts.append({"type": "dialog", "method": method})
        self._record_facts.append({"type": "ready", "t": opened_t})

    def _on_record_dialog_closed(self, *payload: object) -> None:
        """Читает только исход Page.javascriptDialogClosed, не текст диалога."""

        raw = payload[-1] if payload else None
        if not isinstance(raw, dict):
            return
        accepted = raw.get("result")
        if type(accepted) is not bool:
            return
        fact: dict[str, object] = {
            "type": "dialog_result",
            "accepted": accepted,
            "t": round(time.time() * 1000),
        }
        user_input = raw.get("userInput")
        if isinstance(user_input, str):
            fact["value"] = user_input
        self._record_facts.append(fact)

    async def _on_replay_dialog(self, *payload: object) -> None:
        """Применяет только предварительно вооружённый ответ."""

        if self._state is not SessionState.LOGIN_CONFIRMED:
            return
        response = self._dialog_response
        if response is None or self._dialog_consumed:
            self._dialog_error = "неожиданный нативный диалог: ответ не вооружён"
            await self._close_page_for_dialog_error()
            return
        accept, value = response
        self._dialog_consumed = True
        dialog = payload[-1] if payload else None
        try:
            if accept:
                accept_dialog = getattr(dialog, "accept", None)
                if not callable(accept_dialog):
                    raise RuntimeError("dialog.accept unavailable")
                if value is None:
                    await accept_dialog()
                else:
                    await accept_dialog(prompt_text=value)
            else:
                dismiss = getattr(dialog, "dismiss", None)
                if not callable(dismiss):
                    raise RuntimeError("dialog.dismiss unavailable")
                await dismiss()
        except Exception:
            self._dialog_error = "не удалось применить вооружённый ответ нативному диалогу"
            await self._close_page_for_dialog_error()

    async def _close_page_for_dialog_error(self) -> None:
        close = getattr(self._page, "close", None)
        if callable(close):
            try:
                await close()
            except Exception:
                pass

    def _raise_dialog_error(self) -> None:
        if self._dialog_error is not None:
            raise ActionFailed(self._dialog_error)

    def _on_record_download(self, *payload: object) -> None:
        """Слушатель скачиваний при записи (page.on('download'), OQ-3, R8).

        Диагностический факт {type: 'download'} без URL (NFR-6) идёт в общий
        поток записи; скачивание не блокируется и не отменяется — прежнее
        поведение окна сохраняется. Payload (объект Download) намеренно не
        читается.
        """

        self._record_facts.append({"type": "download"})

    def _on_record_response(self, *payload: object) -> None:
        """Слушатель сетевых ответов при записи (page.on('response'), v8).

        Слой сохранений: только для мутирующих xhr/fetch-запросов
        (POST/PUT/PATCH/DELETE) в поток записи идёт факт
        ``{type: 'save_response', status, method, t, [request_t]}``; collector
        сопоставляет его с кликом-триггером сохранения по методу и временному
        окну (2xx/3xx — успех, иначе неуспех). Чтения/preflight (GET/HEAD/
        OPTIONS) и ответы ресурсов (document, image, …) факт не дают.
        Временные метки берутся из ``request.timing`` браузера (единые часы с
        метками кликов страницы), при отсутствии — fallback на ``time.time()``.
        Payload (объект Response) читается только через getattr: слушатель
        вызывается из транспорта, падение колбэка не должно рвать запись.
        """

        if self._injection_mode is not InjectionMode.RECORD:
            return
        response = payload[-1] if payload else None
        if response is None:
            return
        request = getattr(response, "request", None)
        resource_type = getattr(request, "resource_type", None)
        if resource_type not in {"xhr", "fetch"}:
            return
        method = getattr(request, "method", None)
        if not isinstance(method, str) or method.upper() not in _SAVE_HTTP_METHODS:
            return
        status = getattr(response, "status", None)
        if type(status) is not int:
            return
        request_t, response_t = _response_timings_ms(request)
        fact: dict[str, object] = {
            "type": "save_response",
            "status": status,
            "method": method.upper(),
            "t": response_t,
        }
        if request_t is not None:
            fact["request_t"] = request_t
        self._record_facts.append(fact)

    async def _on_record_page(self, *payload: object) -> None:
        """Слушатель новых страниц контекста при записи (context.on('page'),
        OQ-3, R8): вторая вкладка/окно — ссылка target=_blank, window.open или
        действие пользователя headed-окна.

        Подписка уровнем контекста, а не page.on('popup'): popup ловит только
        страницы, открытые самой записываемой страницей, а инвариант одной
        живой сессии (AD-3) обязан накрывать любые новые страницы контекста.
        Диагностический факт {type: 'tab'} без URL (NFR-6) идёт в общий поток
        записи; лишняя вкладка закрывается немедленно. Отказ закрытия (вкладка
        закрылась сама) гасится: диагностический путь не должен ломать запись.
        """

        self._record_facts.append({"type": "tab"})
        new_page = payload[-1] if payload else None
        close = getattr(new_page, "close", None)
        if callable(close):
            try:
                await close()
            except Exception:
                pass  # вкладка могла закрыться сама до команды

    def _receive_transition(self, *payload: object) -> None:
        """Биндинг-приёмник переходов (AD-5): факт перехода накапливает счётчик,
        а при смонтированном RECORD ещё и SPA-маркер в потоке записи — им
        core.recorder классифицирует предшествующий клик как spa (AD-4/AD-5).

        Значение счётчика страницы не используется: порядок фактов записи
        определяется порядком доставки биндинга.
        """

        if self._injection_mode is InjectionMode.RECORD:
            self._record_facts.append({"type": "spa"})

    def _receive_record_batch(self, *payload: object) -> None:
        """Биндинг-приёмник пачек событий записи (AD-4): строка JSON разбирается,
        события-append'ятся в общий поток фактов в порядке прибытия.

        Копятся только при смонтированном RECORD (в OFF приёмник не
        регистрируется вовсе). Playwright передаёт описатель источника вызова
        первым аргументом; скрипт отправляет ровно одну пачку — она последняя.
        Порченая пачка — SessionError как контракт прямого вызова (юнит-тест):
        через реальный транспорт исключение из колбэка биндинга до вызывающего
        кода не доходит, BindingCall.call гасит его в отклонённый промис
        страницы. Продюсер пачек — только наш скрипт, поэтому порченая пачка
        означала бы поломку инъекции, а не потерю действий пользователя.
        """

        if self._injection_mode is not InjectionMode.RECORD:
            return
        if not payload:
            raise SessionError("пачка событий записи пуста")
        raw = payload[-1]
        if not isinstance(raw, str):
            raise SessionError(
                "пачка событий записи должна быть строкой JSON, получено: "
                f"{type(raw).__name__}"
            )
        try:
            decoded: object = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SessionError(f"пачка событий записи не разобрана: {exc}") from exc
        if not isinstance(decoded, list):
            raise SessionError("пачка событий записи должна быть JSON-массивом")
        for item in decoded:
            if not isinstance(item, dict):
                raise SessionError(
                    "событие записи должно быть JSON-объектом, получено: "
                    f"{type(item).__name__}"
                )
            self._record_facts.append(cast("dict[str, object]", item))

    async def _launch_page(self, viewport: Viewport | None) -> PortalPage:
        """Запускает системный Chrome и открывает страницу (единственное место запуска)."""

        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                channel="chrome", headless=self._headless
            )
            self._context = await _new_context(
                self._browser,
                viewport,
                ignore_https_errors=self._ignore_https_errors,
            )
            # Единственная точка адаптации playwright-страницы к узкой грани PortalPage:
            # mypy не выводит структурную совместимость (Literal-тип wait_until, kwargs-
            # сигнатуры локаторов, add_init_script и expose_binding у playwright),
            # но контракт соблюдается: наружу передаются строковые значения,
            # позиционный timeout/script/имя биндинга и ElementFace/KeyboardFace/MouseFace.
            return cast(PortalPage, await self._context.new_page())
        except Exception as exc:
            raise SessionError(
                f"не удалось открыть окно Chromium (системный Chrome): {exc}"
            ) from exc

    def _require_run_state(self) -> PortalPage:
        """Гейт операций прогона: только после подтверждённого входа (AD-3)."""

        if self._state is not SessionState.LOGIN_CONFIRMED:
            raise SessionError(
                f"операция прогона отклонена: вход не подтверждён (состояние: {self._state.value})"
            )
        return self._require_page()

    async def _element_action(
        self,
        target: Target,
        timeout_ms: int,
        operation: Callable[[ElementFace, float], Awaitable[object]],
        *,
        hint: str | None = None,
        editable_cell: bool = False,
        choice_option: bool = False,
        expect_texts: Sequence[str] = (),
        covered_hover_skip: bool = False,
        popup_scope: str | None = None,
    ) -> object:
        """Действие над целью с автоожиданием готовности Playwright (R7).

        Перед операцией — дизамбигуация кандидата (follow-up V-2, расширена
        follow-up V-3, родокандидатная fallback — follow-up V-4): локатор
        резолвится более чем в один элемент, а ровно один из них видим —
        операция исполняется над видимым; при кратных видимых клонах —
        структурное уточнение по записанному позиционному css-якорю шага
        (hint, вычислен core из targets[]): операция идёт над клоном, чья
        родословная лучше всего совпадает с якорем; якорь — только подсказка
        разрешения локатора, сам он не исполняется. Без ясного победителя:
        все совпадения видимы — первый видимый (узкое правило) семантическому
        кандидату (любой kind кроме css — текстовые дубли взаимозаменяемы);
        css-кандидату — грань дословно прежняя (строгий путь: StrictAmbiguity →
        демотация, клоны css-цели взаимозаменяемыми не бывают); частичная
        видимость — грань дословно прежняя. В остальных случаях (count<=1,
        видим 0) операция идёт над исходной гранью дословно прежним путём.

        Правило немедленного fallback (schema-v6): кандидат мгновенно отсутствует,
        а точный css-path-якорь присутствует → TargetNotFound без ожидания
        (перебор идёт к позиционному кандидату сразу). Правило НЕ применяется,
        когда якорная цепь проходит сквозь data-контекст (таблица/список —
        _DATA_CONTEXT_TAGS): позиция в данных не гарантирует ту же сущность,
        цель получает полное автоожидание (правка 2026-12-11, регрессия ИФТ).

        Таймаут кандидата истёк → TargetNotFound (ядро перебирает следующий
        кандидат targets[]); отказ «strict mode violation» (локатор дал
        несколько элементов) → StrictAmbiguity — типизированный подкласс
        ActionFailed, на котором ядро продолжает перебор (follow-up D-1/D-2);
        прочий отказ браузера (страница не исполнила действие) → ActionFailed —
        кандидат в срыв шага, не маскируется под TargetNotFound (AD-8, R8);
        playwright-типы не покидают platform (AD-2).
        """

        page = self._require_run_state()
        anchor = _parse_anchor_chain(hint)
        _resolve_debug_log(
            f"цель {target.kind.value}={target.value!r}: якорь="
            + (
                " > ".join(
                    tag + (f":nth-child({index})" if index is not None else "")
                    for tag, index in anchor
                )
                if anchor is not None
                else "нет"
            )
        )
        candidate = _locator_for(page, target)
        # Якорь сквозь data-контекст (таблица/список) не гарантирует ту же
        # сущность: строка/ячейка/пункт на этой позиции может принадлежать
        # другому элементу данных (регрессия ИФТ 2026-12-11). Для таких
        # якорей правило немедленного fallback (schema-v6) не применяется —
        # семантическая цель получает полное автоожидание.
        anchor_is_data_context = anchor is not None and any(
            tag in _DATA_CONTEXT_TAGS for tag, _ in anchor
        )
        try:
            candidate_absent = await candidate.count() == 0
            hint_present = hint is not None and (await page.locator(hint).count()) > 0
        except Exception:
            candidate_absent = False
            hint_present = False
        exact_fallback_available = (
            anchor is not None
            and candidate_absent
            and hint_present
            and not anchor_is_data_context
        )
        if exact_fallback_available:
            _resolve_debug_log(
                f"цель {target.kind.value}={target.value!r}: отсутствует, "
                "точный css-path доступен → немедленный fallback"
            )
            raise TargetNotFound(
                f"цель {target.kind.value}={target.value!r} отсутствует; "
                "доступен точный css-path"
            )
        if anchor_is_data_context and candidate_absent and hint_present:
            _resolve_debug_log(
                f"цель {target.kind.value}={target.value!r}: отсутствует, "
                "точный css-path доступен, но якорь в data-контексте "
                "(таблица/список) → немедленный fallback не применяется, "
                "полное ожидание цели"
            )
        scoped_choice: ElementFace | None = None
        if choice_option and popup_scope is not None and target.kind is TargetKind.TEXT:
            scoped_choice = await _candidate_in_popup_layer(candidate, popup_scope)
            if scoped_choice is not None:
                _resolve_debug_log(
                    f"цель text={target.value!r}: слой попапа {popup_scope} → choice в нём"
                )
            else:
                _resolve_debug_log(
                    f"цель text={target.value!r}: в слое попапа {popup_scope} "
                    "видимых совпадений нет → прежние пути"
                )
        if scoped_choice is None:
            recorded = (
                await _choice_in_recorded_popup(candidate, anchor)
                if choice_option
                and anchor is not None
                and target.kind in {TargetKind.TEXT, TargetKind.LABEL}
                else None
            )
            if recorded is not None:
                scoped_choice = recorded
        if scoped_choice is None and choice_option and target.kind is TargetKind.TEXT:
            scoped_choice = await _overlay_visible_match(candidate)
            if scoped_choice is not None:
                _resolve_debug_log(
                    f"цель text={target.value!r}: видимый клон вне main "
                    "(слой popup-меню) → choice в нём"
                )
        face = (
            scoped_choice
            if scoped_choice is not None
            else await _resolve_single_visible(
                candidate,
                anchor,
                semantic=target.kind is not TargetKind.CSS,
                allow_first_semantic=target.kind is not TargetKind.LABEL,
                expect_texts=tuple(expect_texts),
            )
        )
        face = await _visible_choice_control(page, face, anchor)
        if await _scroll_if_covered(face):
            _resolve_debug_log(
                "центр цели закрыт чужим элементом → прокрутка в середину вьюпорта"
            )
        if covered_hover_skip and await _center_covered(face):
            _resolve_debug_log(
                f"цель {target.kind.value}={target.value!r}: центр закрыт "
                "чужим элементом → наведение пропускаю"
            )
            raise TargetNotFound(
                f"цель {target.kind.value}={target.value!r}: центр закрыт "
                "чужим элементом, наведение пропущено"
            )
        if editable_cell:
            face = await _covered_editable_cell(face)
        if target.kind is TargetKind.LABEL and await _label_owner_is_container(face):
            if await _label_contains_choice(face):
                face = await _resolve_single_visible(
                    page.get_by_text(target.value), anchor, semantic=True
                )
                _resolve_debug_log(
                    f"цель label={target.value!r}: используется видимый текст choice control"
                )
            else:
                # Контейнерная aria-label без choice control по-прежнему не исполняется.
                _resolve_debug_log(
                    f"цель {target.kind.value}={target.value!r}: "
                    "метка контейнера (не управляющий узел) → TargetNotFound"
                )
                raise TargetNotFound(
                    f"цель label={target.value!r}: метка принадлежит контейнеру, "
                    "действие над ним не исполняется"
                )
        try:
            result = await operation(face, float(timeout_ms))
        except PlaywrightTimeoutError as exc:
            if self._dialog_error is not None:
                raise ActionFailed(self._dialog_error) from exc
            if target.kind is not TargetKind.CSS:
                retried = await _retry_visible_clones(candidate, operation)
                if retried is not _NO_RETRY_RESULT:
                    self._raise_dialog_error()
                    return retried
            details = await _timeout_details(face, exc)
            message = (
                f"цель {target.kind.value}={target.value!r} не найдена "
                f"за {timeout_ms} мс (FR-22)"
            )
            if details:
                message += f"; состояние: {details}"
            _resolve_debug_log(
                f"цель {target.kind.value}={target.value!r}: TargetNotFound (таймаут)"
                + (f"; {details}" if details else "")
            )
            raise TargetNotFound(message) from exc
        except Exception as exc:
            if self._dialog_error is not None:
                raise ActionFailed(self._dialog_error) from exc
            message = (
                f"действие над целью {target.kind.value}={target.value!r} "
                f"не удалось: {exc}"
            )
            if "strict mode violation" in str(exc):
                _resolve_debug_log(f"цель {target.kind.value}={target.value!r}: StrictAmbiguity")
                raise StrictAmbiguity(message) from exc
            _resolve_debug_log(f"цель {target.kind.value}={target.value!r}: ActionFailed: {exc}")
            raise ActionFailed(message) from exc
        self._raise_dialog_error()
        return result

    async def _page_action(
        self, operation: Callable[[PortalPage], Awaitable[None]], message: str
    ) -> None:
        """Page-уровневая операция прогона: гейт и таксономия отказов (AD-3/AD-8).

        Гейт как у всех операций прогона; отказ исполнения — ActionFailed
        (кандидат в срыв шага), playwright-типы не покидают platform (AD-2).
        Человекочитаемое описание отказа формирует вызывающий метод.
        """

        page = self._require_run_state()
        try:
            await operation(page)
            self._raise_dialog_error()
        except ActionFailed:
            raise
        except Exception as exc:
            if self._dialog_error is not None:
                raise ActionFailed(self._dialog_error) from exc
            raise ActionFailed(f"{message}: {exc}") from exc

    def _require_page(self) -> PortalPage:
        page = self._page
        if page is None:
            raise SessionError("страница недоступна: сессия не открыта")
        return page


async def _dispatch_wheel(page: PortalPage, events: Sequence[WheelEvent]) -> None:
    shift_down = False
    try:
        for event in events:
            if event.shift != shift_down:
                if event.shift:
                    await page.keyboard.down("Shift")
                else:
                    await page.keyboard.up("Shift")
                shift_down = event.shift
            await page.mouse.move(float(event.x), float(event.y))
            await page.mouse.wheel(float(event.delta_x), float(event.delta_y))
    finally:
        if shift_down:
            await page.keyboard.up("Shift")


def _locator_for(page: PortalPage, target: Target) -> ElementFace:
    """Маппинг вида цели на механизм поиска страницы (schema-v1.md); механика
    Playwright остаётся внутри platform (AD-2)."""

    kind = target.kind
    if kind is TargetKind.CSS:
        return page.locator(_VOLATILE_FIELD_CLASSES_RE.sub("", target.value))
    if kind is TargetKind.TEXT:
        return page.get_by_text(target.value)
    if kind is TargetKind.LABEL:
        return page.get_by_label(target.value)
    if kind is TargetKind.PLACEHOLDER:
        return page.get_by_placeholder(target.value)
    if kind is TargetKind.TEST_ID:
        return page.get_by_test_id(target.value)
    raise SessionError(f"неизвестный вид цели: {kind}")


async def _targets_in_dom(page: PortalPage, targets: Sequence[Target]) -> bool:
    """Есть ли в DOM хоть одна из целей: мгновенный count() по _locator_for,
    без ожидания (механика follow-up V-1). Отказ проверки одной цели
    (локатор/драйвер) трактуется как её отсутствие — best-effort проверка;
    последующий перебор кандидатов вскроет реальный отказ страницы."""

    for target in targets:
        try:
            if await _locator_for(page, target).count() > 0:
                return True
        except Exception:
            continue
    return False


#: Форма сегмента якорной цепочки и родословной: тег с опциональным
#: positional-индексом nth-child — «nav», «a:nth-child(23)» (форма записанного
#: css-пути инъекции); классы, псевдоклассы и прочие чужеродные звенья якорем
#: не служат.
_CHAIN_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"^([a-z][a-z0-9-]*)(?::nth-child\(\s*(\d+)\s*\))?$"
)

#: Сегмент цепочки: (тег в нижнем регистре, positional-индекс nth-child или None).
_ChainSegment = tuple[str, int | None]

#: Порог глубины совпадения цепей (follow-up V-3): победитель обязан совпасть
#: с якорем минимум на два сегмента — совпадение только собственного тега
#: (глубина 1) структурной информации не несёт (у дубликатов он общий).
_MIN_CHAIN_MATCH_DEPTH: Final[int] = 2

#: Мгновенное чтение родословной элемента живой страницей (follow-up V-3):
#: подъем от элемента к предкам без html/body; каждый сегмент — тег + позиция
#: среди детей родителя (:nth-child(k), счёт с единицы). Отозванные узлы дают
#: сегмент без индекса; у detached-элемента цепь из одного сегмента.
_CHAIN_ANCESTRY_JS: Final[str] = """(el) => {
    const segments = [];
    let node = el;
    while (
        node &&
        node.nodeType === 1 &&
        node !== document.body &&
        node !== document.documentElement
    ) {
        let segment = node.tagName.toLowerCase();
        const parent = node.parentElement;
        if (parent) {
            const position =
                Array.prototype.indexOf.call(parent.children, node) + 1;
            segment += ':nth-child(' + position + ')';
        }
        segments.push(segment);
        node = parent;
    }
    return segments;
}"""

#: Окно разрешения локатора при чтении родословной живой гранью (мс).
#: Locator.evaluate обязан дождаться разрешения локатора перед вычислением
#: (дефолт playwright — 30 с, timeout=0 означает «ждать вечно»), поэтому
#: «мгновенность» здесь — малое положительное окно: элемент только что прошёл
#: is_visible(), здоровый DOM резолвится за миллисекунды; отказ по окну течёт
#: прежним best-effort (None — клон без цепи).
_CHAIN_EVAL_TIMEOUT_MS: Final[int] = 250
_VISIBLE_CLONE_RETRY_TIMEOUT_MS: Final[float] = 500.0

#: Мгновенная проверка «label-цель указывает на контейнер, а не на
#: управляющий узел» (регрессия HITL IFT 2026-11-25): контейнерная aria-label
#: (nav «Меню», диалог, список) описывает область, и клик по ней Playwright
#: исполняет в центре контейнера — событие получает произвольный потомок.
#: Запись теперь такую метку не пишет (injection.labelOwner), но сценарии
#: прежних записей её несут: кандидат отвергается, перебор идёт к css и
#: структурному пути. Метки управляющих узлов (button, a, поля, роли пунктов
#: меню/дерева/табов) контейнерами не считаются.
_LABEL_CONTAINER_JS: Final[str] = """(el) => {
    if (!el || el.nodeType !== 1) {
        return false;
    }
    const containerTags = [
        'html', 'body', 'nav', 'main', 'header', 'footer', 'aside', 'section',
        'article', 'form', 'dialog', 'ul', 'ol', 'table', 'thead', 'tbody',
        'tfoot', 'tr',
    ];
    if (containerTags.indexOf(el.tagName.toLowerCase()) !== -1) {
        return true;
    }
    const containerRoles = [
        'navigation', 'main', 'banner', 'contentinfo', 'complementary',
        'region', 'form', 'dialog', 'group', 'list', 'listbox', 'menu',
        'menubar', 'tree', 'treegrid', 'grid', 'table', 'tablist', 'toolbar',
        'radiogroup', 'article', 'document',
    ];
    const role = (el.getAttribute('role') || '').toLowerCase();
    return containerRoles.indexOf(role) !== -1;
}"""


def _parse_chain_segment(segment: str) -> _ChainSegment | None:
    """Сегмент цепочки «тег[:nth-child(k)]» → (тег в нижнем регистре, индекс).

    Чужеродное звено (класс, псевдокласс, пустое, универсальный селектор) —
    None: парсинг терпим к пропускам индексов, но не к чужим формам звеньев.
    """

    match = _CHAIN_SEGMENT_RE.match(segment.strip().lower())
    if match is None:
        return None
    index_raw = match.group(2)
    index = int(index_raw) if index_raw is not None else None
    return (match.group(1), index)


def _parse_anchor_chain(value: str | None) -> tuple[_ChainSegment, ...] | None:
    """Структурный якорь шага (follow-up V-3) — парсинг записанной css-цепочки.

    value обязан быть цепочкой (« > »), звенья — «тег[:nth-child(k)]»; порядок
    записи (сверху вниз, внешний первым) переводится к снизу-вверх — общий
    формат с родословной клона. Не цепочка, пустые или чужеродные звенья —
    None («якоря нет»): лестница уходит в ветки прежнего пути.
    """

    if value is None or " > " not in value:
        return None
    segments: list[_ChainSegment] = []
    for part in value.split(" > "):
        segment = _parse_chain_segment(part)
        if segment is None:
            return None
        segments.append(segment)
    segments.reverse()
    return tuple(segments)


def _normalized_chain(raw: object) -> list[str] | None:
    """Проверка wire-формата родословной: список непустых строк; порченый
    формат трактуется как отказ чтения (None — клон без цепи, best-effort)."""

    if not isinstance(raw, list):
        return None
    segments: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            return None
        segments.append(item)
    return segments


async def _read_element_chain(face: ElementFace) -> list[str] | None:
    """Чтение родословной клона (follow-up V-3) в ограниченном окне.

    Грани с собственной механикой chain() (подмены тестов) отвечают сами; живая
    грань Playwright читает родословную evaluate-JS по nth-грани (скрипт
    _CHAIN_ANCESTRY_JS). Locator.evaluate обязан ждать разрешения локатора,
    поэтому окно ограничено (_CHAIN_EVAL_TIMEOUT_MS) — никаких дефолтных 30 с.
    Отказ механики (evaluate недоступен, элемент отозван, окно истекло)
    или порченый wire-формат — None: клон исключается из argmax, а не срывает
    уточнение (best-effort).
    """

    try:
        raw: object = await face.chain()
    except AttributeError:
        raw = None  # живая грань Playwright без chain(): ниже — evaluate-механика
    except Exception:
        return None  # отказ механики чтения — клон без цепи
    else:
        return _normalized_chain(raw)
    evaluate = getattr(face, "evaluate", None)
    if not callable(evaluate):
        return None
    try:
        raw = await evaluate(_CHAIN_ANCESTRY_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS)
    except Exception:
        return None
    return _normalized_chain(raw)


async def _label_owner_is_container(face: ElementFace) -> bool:
    """Проверка «метка описывает контейнер» для label-цели (регрессия HITL IFT
    2026-11-25): контейнерные aria-label (nav «Меню», диалоги, списки) не
    описывают кликнутый узел — операция по такому кандидату попадает в центр
    контейнера и уводит состояние страницы от записи; кандидат уступает css и
    структурному пути штатным перебором targets[].

    Живая грань Playwright проверяется evaluate-JS в окне _CHAIN_EVAL_TIMEOUT_MS
    (никаких дефолтных 30 с); грань без evaluate (подмены тестов прежней
    сигнатуры) и отказ механики — False: прежний путь операции сохраняется,
    реальную поломку вскроет сам перебор. Проверка выполняется только для
    kind=label, остальные цели её не касаются.
    """

    evaluate = getattr(face, "evaluate", None)
    if not callable(evaluate):
        return False
    try:
        raw: object = await evaluate(_LABEL_CONTAINER_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS)
    except Exception:
        return False
    return raw is True


_COVERED_EDITABLE_CELL_JS: Final[str] = """(element) => {
    // fbg-covered-editable-cell
    if (!element.getClientRects().length) return false;
    const rect = element.getBoundingClientRect();
    const cover = document.elementFromPoint(
        rect.left + rect.width / 2, rect.top + rect.height / 2
    );
    if (!cover || cover === element || element.contains(cover)) return false;
    const cell = cover.closest('.cell_editable');
    return cell !== null && cell !== element && cell.contains(element);
}"""


async def _covered_editable_cell(face: ElementFace) -> ElementFace:
    try:
        covered = await face.evaluate(
            _COVERED_EDITABLE_CELL_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS
        )
    except Exception:
        return face
    if covered is not True:
        return face
    cell = face.locator(
        "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), "
        "' cell_editable ')][1]"
    )
    _resolve_debug_log("textarea закрыт псевдоэлементом → двойной клик по родителю cell_editable")
    return cell


_SCROLL_IF_COVERED_JS: Final[str] = """(element) => {
    // fbg-scroll-if-covered
    const rect = element.getBoundingClientRect();
    if (!rect.width && !rect.height) return false;
    const cover = document.elementFromPoint(
        rect.left + rect.width / 2, rect.top + rect.height / 2
    );
    if (!cover || cover === element) return false;
    if (element.contains(cover) || cover.contains(element)) return false;
    const cell = element.closest ? element.closest('.cell_editable') : null;
    const coverCell = cover.closest ? cover.closest('.cell_editable') : null;
    if (cell && cell === coverCell) return false;
    // Прокручиваем только sticky/fixed-покрытия (липкая панель портала,
    // прогон #5): цель формально в вьюпорте, автопрокрутка Playwright молчит,
    // а hit-target проверки hover/click падают на чужом cover. Чужие покрытия
    // вне sticky-слоёв прежний путь оставляют (прогон #7: лишние скроллы
    // вверх/вниз при правке текстовой ячейки).
    let sticky = false;
    for (let n = cover; n && n !== document.body; n = n.parentElement) {
        const position = getComputedStyle(n).position;
        if (position === 'fixed' || position === 'sticky') {
            sticky = true;
            break;
        }
    }
    if (!sticky) return false;
    element.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
    return true;
}"""


_CENTER_COVERED_JS: Final[str] = """(element) => {
    // fbg-center-covered
    if (!element.getClientRects().length) return false;
    const rect = element.getBoundingClientRect();
    const cover = document.elementFromPoint(
        rect.left + rect.width / 2, rect.top + rect.height / 2
    );
    if (!cover || cover === element || element.contains(cover)) return false;
    return true;
}"""


async def _center_covered(face: ElementFace) -> bool:
    """Закрыт ли центр цели чужим элементом (hit-target наведения)."""

    evaluate = getattr(face, "evaluate", None)
    if not callable(evaluate):
        return False
    try:
        raw: object = await evaluate(
            _CENTER_COVERED_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS
        )
    except Exception:
        return False
    return raw is True


async def _scroll_if_covered(face: ElementFace) -> bool:
    """Прокручивает цель в середину вьюпорта, если её центр закрыт чужим
    sticky/fixed-элементом (липкая панель/шапка портала, прогон #5, тикет 2.26).

    Чужие покрытия вне sticky-слоёв прокрутку не вызывают (прогон #7: лишние
    скроллы вверх/вниз при правке текстовой ячейки). Грань без evaluate и
    отказ механики — False: операция идёт прежним путём, реальную непоправимость
    закрытия вскроет сам перебор кандидатов.
    """

    evaluate = getattr(face, "evaluate", None)
    if not callable(evaluate):
        return False
    try:
        raw: object = await evaluate(
            _SCROLL_IF_COVERED_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS
        )
    except Exception:
        return False
    return raw is True


_FACE_TEXT_JS: Final[str] = """(element) => {
    // fbg-face-text
    const raw = element.innerText || element.textContent || '';
    return String(raw).replace(/\\s+/g, ' ').trim();
}"""


async def _face_text_conflicts(
    face: ElementFace, expect_texts: tuple[str, ...]
) -> bool:
    """Семантическая сверка структурного победителя с записанным текстом шага.

    Регрессия HITL 2026-12-03 (меню переключения ДЗО): css-класс общий для всех
    строк меню, позиционный якорь указал на соседнюю строку — клик исполнился
    «успешно», а переход ушёл в чужую организацию. Структурный победитель у
    css-кандидата обязан согласовываться с записанной семантикой шага: текст
    найденного элемента сравнивается с text-целями того же шага (нормализация
    пробелов, регистронезависимо, совпадение в любую сторону подстрокой);
    ни одна text-цель не относится к элементу — конфликт. Отказ чтения текста,
    пустой текст или отсутствие ожиданий — конфликта нет (прежний путь):
    проверка страховочная, а не источник новых отказов.
    """

    if not expect_texts:
        return False
    evaluate = getattr(face, "evaluate", None)
    if not callable(evaluate):
        return False
    try:
        raw: object = await evaluate(_FACE_TEXT_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS)
    except Exception:
        return False
    if not isinstance(raw, str):
        return False
    text = " ".join(raw.split()).casefold()
    if not text:
        return False
    expected_normalized = tuple(
        " ".join(item.split()).casefold() for item in expect_texts
    )
    return not any(
        expected and (expected in text or text in expected)
        for expected in expected_normalized
    )


_CHIP_CROSS_JS: Final[str] = """([cellSelector, chipText]) => {
    // fbg-chip-cross
    const clean = value => String(value == null ? '' : value).replace(/\\s+/g, ' ').trim();
    const cell = document.querySelector(cellSelector);
    if (!cell) return false;
    const wanted = clean(chipText);
    // Признак чипа тот же, что у чтения набора (_CHOICE_VALUE_JS): контейнер —
    // closest по classes чипа/тега/selected-item от крестика очистки; крестик
    // внутри контейнера ищется на любой вложенности (chip.querySelector),
    // а не предполагается прямым потомком (правка 2.26: прямое предположение
    // о разметке не совпало с порталом).
    const crosses = Array.from(cell.querySelectorAll('i.mdi-close-circle'));
    for (const cross of crosses) {
        const chip = cross.closest('.selected-item, [class*="tag"], [class*="chip"]') ||
            cross.parentElement;
        if (!chip || !cell.contains(chip)) continue;
        const raw = clean(chip.innerText || chip.textContent || '');
        if (raw !== wanted) continue;
        const target = chip.querySelector('i.mdi-close-circle') || cross;
        target.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
        target.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
        target.click();
        return true;
    }
    return false;
}"""


_DISMISS_POPUP_JS: Final[str] = """() => {
    // fbg-dismiss-popup
    const target = document.body || document.documentElement;
    if (!target) return false;
    const opts = { bubbles: true, cancelable: true, button: 0, pointerType: 'mouse' };
    for (const type of ['pointerdown', 'mousedown', 'click']) {
        const EventCtor = type.startsWith('pointer') && typeof PointerEvent === 'function'
            ? PointerEvent : MouseEvent;
        target.dispatchEvent(new EventCtor(type, opts));
    }
    return true;
}"""


_OVERLAY_LAYERS_JS: Final[str] = """() => {
    // fbg-overlay-layers
    const body = document.body;
    if (!body) return [];
    const layers = [];
    const subtreeVisible = (node) => {
        const probes = [node].concat(Array.from(node.querySelectorAll('*')));
        for (let j = 0; j < probes.length; j++) {
            const rect = probes[j].getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) return true;
        }
        return false;
    };
    const children = Array.from(body.children);
    for (let i = 0; i < children.length; i++) {
        const node = children[i];
        if (node.nodeType !== 1) continue;
        if (node.matches('main') || node.querySelector('main')) continue;
        if (!subtreeVisible(node)) continue;
        const layerPath =
            'body > ' + node.tagName.toLowerCase() + ':nth-child(' + (i + 1) + ')';
        layers.push(layerPath);
        // Дети слоя — уровень экземпляров попапов: портал монтирует все меню
        // детьми одного постоянного оверлея, новое меню не видно на уровне
        // прямых детей body.
        const inner = Array.from(node.children);
        for (let k = 0; k < inner.length; k++) {
            const child = inner[k];
            if (child.nodeType !== 1) continue;
            const rect = child.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) continue;
            layers.push(
                layerPath + ' > ' + child.tagName.toLowerCase() +
                ':nth-child(' + (k + 1) + ')'
            );
        }
    }
    return layers;
}"""


_CHOICE_VALUE_JS: Final[str] = """(element) => {
    // fbg-choice-value
    const clean = value => String(value == null ? '' : value).replace(/\\s+/g, ' ').trim();
    const labelText = control => {
        const labels = control.labels ? Array.from(control.labels) : [];
        for (const label of labels) {
            const text = clean(label.textContent);
            if (text) return text;
        }
        return null;
    };
    if (element.matches && element.matches('.cell_editable')) {
        const selected = Array.from(element.querySelectorAll('input[type="radio"]')).find(
            input => input.checked
        );
        if (selected) return labelText(selected);
        const checkboxes = Array.from(element.querySelectorAll('input[type="checkbox"]'));
        if (checkboxes.length === 1) return String(checkboxes[0].checked);
        // Модель наборов (2.26): мульти-ячейка держит набор чипов, каждый со
        // своим крестиком очистки. Её текстовое состояние — склейка чипов
        // (innerText), и такая склейка не совпадает ни с одним before/after
        // истории. Чипы читаются по крестику очистки (тот же признак, что у
        // регистратора); меньше двух чипов набор не отдаём — одиночная ячейка
        // описывается склейкой, как прежде.
        const crosses = Array.from(element.querySelectorAll('i.mdi-close-circle'));
        if (crosses.length >= 2) {
            const texts = [];
            const seen = new Set();
            for (const cross of crosses) {
                const chip = cross.closest('.selected-item, [class*="tag"], [class*="chip"]') ||
                    cross.parentElement;
                if (!chip) continue;
                const raw = clean(chip.innerText || chip.textContent || '');
                if (!raw || seen.has(raw)) continue;
                seen.add(raw);
                texts.push(raw);
                if (texts.length >= 8) break;
            }
            if (texts.length >= 2) return texts;
        }
        return clean(element.innerText || element.textContent);
    }
    const label = element.closest ? element.closest('label') : null;
    const control = label && label.control ? label.control : element;
    if (control instanceof HTMLInputElement && control.type === 'radio') {
        const root = control.form || document;
        const selected = Array.from(root.querySelectorAll('input[type="radio"]')).find(
            input => input.name === control.name && input.checked
        );
        return selected ? labelText(selected) : null;
    }
    if (control instanceof HTMLInputElement && control.type === 'checkbox') {
        return String(control.checked);
    }
    if (control instanceof HTMLOptionElement) {
        return control.selected ? clean(control.textContent) : null;
    }
    const role = control.getAttribute && control.getAttribute('role');
    if (role === 'option' || role === 'menuitemradio' || role === 'menuitemcheckbox') {
        if (control.hasAttribute('aria-checked')) {
            return String(control.getAttribute('aria-checked') === 'true');
        }
        return control.getAttribute('aria-selected') === 'true'
            ? clean(control.textContent) : null;
    }
    if (control instanceof HTMLInputElement || control instanceof HTMLTextAreaElement ||
        control instanceof HTMLSelectElement) return control.value;
    return control.isContentEditable ? clean(control.innerText) : null;
}"""


_HIDDEN_CHOICE_JS: Final[str] = """(element) => {
    if (!(element instanceof HTMLInputElement) ||
        (element.type !== 'radio' && element.type !== 'checkbox')) return null;
    if (element.getClientRects().length > 0 &&
        element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return null;
    const labels = element.labels ? Array.from(element.labels) : [];
    if (labels.length === 0) return null;
    return {
        for_id: element.id ? CSS.escape(element.id) : '',
        nested: labels.some(label => label.contains(element)),
    };
}"""


async def _visible_choice_control(
    page: PortalPage, face: ElementFace, anchor: tuple[_ChainSegment, ...] | None
) -> ElementFace:
    try:
        raw = await face.evaluate(_HIDDEN_CHOICE_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS)
    except Exception:
        return face
    if not isinstance(raw, dict):
        return face
    for_id = raw.get("for_id")
    nested = raw.get("nested")
    if isinstance(for_id, str) and for_id:
        label = page.locator(f'label[for="{for_id}"]')
    elif nested is True:
        label = face.locator("xpath=ancestor::label[1]")
    else:
        return face
    return await _resolve_single_visible(label, anchor, semantic=True)


async def _label_contains_choice(face: ElementFace) -> bool:
    try:
        raw = await face.evaluate(
            """(element) => Boolean(element.querySelector(
                'input[type="radio"], input[type="checkbox"]'
            ))""",
            timeout=_CHAIN_EVAL_TIMEOUT_MS,
        )
    except Exception:
        return False
    return raw is True


_TIMEOUT_STATE_JS: Final[str] = """(element) => {
    const rect = element.getBoundingClientRect();
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const cover = document.elementFromPoint(x, y);
    const describe = node => node ? node.tagName.toLowerCase() +
        (node.id ? '#' + node.id : '') +
        (typeof node.className === 'string' && node.className ? '.' + node.className.trim().replace(/\\s+/g, '.') : '') : '';
    const style = getComputedStyle(element);
    return {
        tag: element.tagName.toLowerCase(),
        visible: element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}),
        disabled: 'disabled' in element ? element.disabled : null,
        readonly: 'readOnly' in element ? element.readOnly : null,
        pointer_events: style.pointerEvents,
        rect: [rect.x, rect.y, rect.width, rect.height].map(Math.round),
        cover: describe(cover),
    };
}"""


async def _timeout_details(face: ElementFace, exc: Exception) -> str:
    try:
        raw = await face.evaluate(_TIMEOUT_STATE_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS)
    except Exception:
        raw = None
    markers = [
        marker
        for marker in (
            "element is disabled",
            "element is not visible",
            "element intercepts pointer events",
            "element is not stable",
        )
        if marker in str(exc).lower()
    ]
    if not isinstance(raw, dict) and not markers:
        return ""
    return json.dumps(
        {"state": raw if isinstance(raw, dict) else None, "error": markers},
        ensure_ascii=False,
        sort_keys=True,
    )


async def _retry_visible_clones(
    candidate: ElementFace,
    operation: Callable[[ElementFace, float], Awaitable[object]],
) -> object:
    try:
        total = await candidate.count()
    except Exception:
        return _NO_RETRY_RESULT
    if total <= 1:
        return _NO_RETRY_RESULT
    for index in range(total):
        clone = candidate.nth(index)
        try:
            if not await clone.is_visible():
                continue
            _resolve_debug_log(f"повтор видимого семантического кандидата → nth({index})")
            return await operation(clone, _VISIBLE_CLONE_RETRY_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            continue
        except Exception as exc:
            raise ActionFailed(f"повтор семантического кандидата не удался: {exc}") from exc
    return _NO_RETRY_RESULT


def _common_suffix_depth(
    anchor: Sequence[_ChainSegment], chain: Sequence[str]
) -> int:
    """Глубина общего нижнего суффикса якорной цепи и родословной клона.

    Обе цепи снизу вверх; сравнение начинается с собственных сегментов клона
    против хвоста якоря. Теги сравниваются дословно; positional-индексы —
    только когда есть у ОБЕИХ сторон: звено без индекса допускает любой индекс
    клона (дрейф части звеньев снижает глубину совпадения, но не обнуляет
    matching). Первое расхождение останавливает суффикс.
    """

    depth = 0
    for anchor_segment, chain_segment_raw in zip(anchor, chain, strict=False):
        anchor_tag, anchor_index = anchor_segment
        chain_segment = _parse_chain_segment(chain_segment_raw)
        if chain_segment is None:
            break  # чужеродное звено цепи — суффикс кончился
        chain_tag, chain_index = chain_segment
        if anchor_tag != chain_tag:
            break
        if (
            anchor_index is not None
            and chain_index is not None
            and anchor_index != chain_index
        ):
            break
        depth += 1
    return depth


async def _select_structural_clone(
    face: ElementFace,
    visible: list[int],
    anchor: tuple[_ChainSegment, ...],
) -> int | None:
    """Структурное уточнение при кратных видимых клонах (follow-up V-3).

    Родословные читаются только у ВИДИМЫХ клонов (человек кликал видимое,
    скрытые клоны-дубликаты не были его целью); отказ чтения цепи одного клона
    исключает его из argmax, остальные участвуют. Победитель — строго
    единственный максимум глубины общего нижнего суффикса при пороге >=2
    сегментов; ничья глубин, мелкий лучший или отказ всех цепей — None:
    вызывающий уходит в ветки прежнего пути (узкое правило либо строгий отказ).
    """

    depths: dict[int, int] = {}
    for index in visible:
        chain = await _read_element_chain(face.nth(index))
        if chain is None:
            continue  # чтение цепи не удалось — клон вне argmax
        depth = _common_suffix_depth(anchor, chain)
        if depth >= _MIN_CHAIN_MATCH_DEPTH:
            depths[index] = depth
    _resolve_debug_log(
        "структурный матчинг: глубины="
        + (
            ", ".join(f"nth({index}):{depth}" for index, depth in sorted(depths.items()))
            or "пусто (цепи не читаются или мелкие)"
        )
        # Якорь в полном виде (теги+индексы) — позиционный дрейф звеньев
        # (класс диагностике №20) должен быть виден прямо в строке матчинга.
        + "; якорь="
        + " > ".join(
            tag + (f":nth-child({index})" if index is not None else "")
            for tag, index in anchor
        )
    )
    if not depths:
        return None
    best_depth = max(depths.values())
    winners = [index for index, depth in depths.items() if depth == best_depth]
    if len(winners) != 1:
        _resolve_debug_log(
            f"структурный матчинг: ничья глубин {best_depth} у {sorted(winners)} — победителя нет"
        )
        return None  # ничья глубин — структурной подсказки недостаточно
    return winners[0]


async def _choice_in_recorded_popup(
    face: ElementFace, anchor: tuple[_ChainSegment, ...]
) -> ElementFace | None:
    """Выбирает текстовый вариант только внутри записанного popup-контейнера.

    Контейнер сопоставляется с внешним концом родословной клона, а не со
    сдвигом от внутреннего: записанная цель и живой клон могут лежать на
    разной глубине под одной и той же опцией (запись берёт `label`,
    `get_by_text` — вложенный в него `span.option-text`), и сдвиг от
    внутреннего конца тогда съезжает на звено и не находит ничего.
    Внешний конец обеих цепей общий — он и сразу под `body`, — поэтому
    сопоставление по нему не зависит от глубины.

    Якорь сквозь `main` — табличный/страничный, а не popup-контейнер (оверлеи
    меню портала телепортируются под корень документа): дизамбигуация по нему
    выбирала клоны таблицы вместо опций popup (прогон #7: hint клика по опции
    наследовал якорь ячейки — «записанный popup» садился в чип чужой строки).
    Такой якорь уступает место приоритету клона вне `main`.
    """

    if any(tag == "main" for tag, _ in anchor):
        return None
    segments = anchor[:-1] if anchor[-1][0] in {"body", "html"} else anchor
    offset = 2 if len(segments) > 1 and segments[1][0] == "label" else 1
    if len(segments) <= offset:
        return None
    container = segments[offset:]
    try:
        total = await face.count()
        visible = [
            index for index in range(total) if await face.nth(index).is_visible()
        ]
    except Exception:
        return None
    matches: list[int] = []
    for index in visible:
        chain = await _read_element_chain(face.nth(index))
        if chain is None or len(chain) < len(container):
            continue
        matched = True
        for anchor_segment, chain_raw in zip(
            container, chain[len(chain) - len(container):], strict=False
        ):
            chain_segment = _parse_chain_segment(chain_raw)
            if chain_segment is None:
                matched = False
                break
            anchor_tag, anchor_index = anchor_segment
            chain_tag, chain_index = chain_segment
            if anchor_tag != chain_tag or (
                anchor_index is not None
                and chain_index is not None
                and anchor_index != chain_index
            ):
                matched = False
                break
        if matched:
            matches.append(index)
    if not matches:
        return None
    _resolve_debug_log(f"choice в записанном popup → nth({matches[0]})")
    return face.nth(matches[0])


async def _candidate_in_popup_layer(
    face: ElementFace, popup_scope: str
) -> ElementFace | None:
    """Опция кликается только внутри попапа, открытого этой же ячейкой.

    Scope захвачен реплеером диффом видимых слоёв-оверлеев и их детей до и
    после клика по иконке списка (прогон 2026-12-30: добавление чипа уходило
    в чужой открытый попап по правилу «первый клон вне main»; портал монтирует
    все меню детьми одного постоянного оверлея, поэтому scope может указывать
    на ребёнка слоя, а не только на прямого ребёнка body). Принадлежность —
    по родословной клона: хвост цепи кандидата совпадает со scope без звеньев
    body/html, потому что цепь поднимается ровно до прямого ребёнка body.
    Отказ механики чтения или пусто в попапе — None (прежние пути разрешения).
    """

    anchor = _parse_anchor_chain(popup_scope)
    if anchor is None or not anchor or anchor[0][0] in {"body", "html"}:
        return None
    scope_segments = tuple(
        segment for segment in anchor if segment[0] not in {"body", "html"}
    )
    try:
        total = await face.count()
        visible = [
            index for index in range(total) if await face.nth(index).is_visible()
        ]
    except Exception:
        return None
    for index in visible:
        chain = await _read_element_chain(face.nth(index))
        if not chain:
            continue
        segments = [_parse_chain_segment(part) for part in chain]
        if len(segments) < len(scope_segments):
            continue
        tail: list[_ChainSegment] = []
        for raw in segments[len(segments) - len(scope_segments) :]:
            if raw is None:
                tail.clear()
                break
            tail.append(raw)
        if len(tail) == len(scope_segments) and tuple(tail) == scope_segments:
            _resolve_debug_log(f"choice в слое попапа {popup_scope} → nth({index})")
            return face.nth(index)
    return None


async def _overlay_visible_match(face: ElementFace) -> ElementFace | None:
    """Среди видимых совпадений choice-текста выбирает первый клон, чья
    родословная не проходит через main, иначе None.

    Прогон #6 (тикет 2.26): чипы чужих ячеек таблицы стоят в DOM раньше
    popup-оверлея, поэтому разрешение text-кандидата «первое видимое» попадало
    в чужой чип даже при открытом списке целевой ячейки — клик тихо исполнялся
    над другой строкой, а состояние ячейки не менялось. Операции popup-слоя —
    именно клоны вне main; когда их нет, остаётся прежний путь семантического
    разрешения. Отказ механики чтения родословной — None (прежний путь).
    """

    try:
        total = await face.count()
    except Exception:
        return None
    for index in range(total):
        nth = face.nth(index)
        try:
            if not await nth.is_visible():
                continue
            chain = await _read_element_chain(nth)
        except Exception:
            continue
        if not chain:
            continue
        tags = {
            segment[0]
            for segment in (_parse_chain_segment(raw) for raw in chain)
            if segment is not None
        }
        if "main" not in tags:
            return nth
    return None


async def _resolve_single_visible(
    face: ElementFace,
    anchor: tuple[_ChainSegment, ...] | None,
    *,
    semantic: bool = True,
    allow_first_semantic: bool = True,
    expect_texts: tuple[str, ...] = (),
) -> ElementFace:
    """Дизамбигуация кандидата: лестница видимости и структурного уточнения
    (follow-up V-2, расширена follow-up V-3, родокандидатная fallback —
    follow-up V-4).

    Лестница (Design Notes V-3/V-4): count <= 1 — грань дословно прежняя
    (ветка прежнего пути :806/:819); ровно один видимый — операция над ним
    (V-2 дословно); кратные видимые — структурное уточнение по записанному
    css-якорю: клон с наилучшим снизу-вверх совпадением цепей (строгий argmax
    при глубине >= 2); без ясного победителя (ничья, мелкий лучший, якоря нет,
    цепи недоступны): ВСЕ совпадения видимы — семантическому кандидату (любой
    kind кроме css; текстовые дубли взаимозаменяемы, дубль-рельсы ведут в один
    раздел) — первый видимый, nth(0) (узкое правило); label без ясного победителя
    идёт строгим путём к следующему кандидату, css-кандидату — грань
    дословно прежняя: строгий отказ StrictAmbiguity и демотация остаются на
    прежнем пути (клоны css-цели не взаимозаменяемы никогда); частичная
    видимость — грань дословно прежняя: строгий отказ и таймаут остаются на
    прежнем пути (пин :769). Видимых 0 — грань прежняя (пин :787). Проверки
    мгновенные (count()/is_visible()/chain() без ожидания, время abort не
    растёт ощутимо); механика проверки недоступна — face возвращается дословно
    прежним. semantic — keyword с дефолтом True: прежние вызовы (без проброса
    kind) сохраняют поведение V-3.
    """

    try:
        total = await face.count()
        if total <= 1:
            _resolve_debug_log(f"лестница: count={total} → ветка count<=1 (грань дословно)")
            return face
        visible = [
            index for index in range(total) if await face.nth(index).is_visible()
        ]
    except Exception:
        _resolve_debug_log("лестница: механика проверки недоступна → грань дословно")
        return face  # механика проверки недоступна — прежний путь операции
    if len(visible) == 1:
        _resolve_debug_log(
            f"лестница: {total} совпадений, видим 1 → nth({visible[0]}) [V-2]"
        )
        return face.nth(visible[0])
    if len(visible) >= 2 and anchor is not None:
        winner = await _select_structural_clone(face, visible, anchor)
        if (
            winner is not None
            and not semantic
            and await _face_text_conflicts(face.nth(winner), expect_texts)
        ):
            _resolve_debug_log(
                f"лестница: структурный победитель nth({winner}) противоречит "
                "записанному тексту шага → прежний строгий путь"
            )
            winner = None
        if winner is not None:
            _resolve_debug_log(f"лестница: структурный победитель → nth({winner}) из {total}")
            return face.nth(winner)
    if len(visible) == total:
        if semantic and allow_first_semantic:
            _resolve_debug_log(
                f"лестница: все видимы ({total}) без победителя → nth(0) fallback узкого правила"
            )
            return face.nth(0)  # все видимы без победителя — узкое правило первого видимого
        if semantic:
            _resolve_debug_log(
                f"лестница: все видимы ({total}), label-неоднозначность → строгий путь"
            )
            return face
        _resolve_debug_log(
            f"лестница: все видимы ({total}) без победителя у css-цели → "
            "прежний строгий путь [V-4]"
        )
        return face  # css без структурного победителя — слепой клик запрещён (V-4)
    _resolve_debug_log(
        f"лестница: частичная видимость ({len(visible)} из {total}) → прежний строгий путь"
    )
    return face


async def _target_diagnosis(page: PortalPage, target: Target) -> str:
    """Вердикт аудита одной цели без единого ожидания (механика follow-up V-2).

    Формы вердиктов: «нет в DOM» (count == 0), «1 совпадение, видим» /
    «1 совпадение, не видим» (count == 1), «N совпадений, видимы M» (count > 1),
    «неизвестно» — отказ проверки (локатор/драйвер): аудит best-effort, отказ
    одной цели не мешает вердиктам остальных.
    """

    try:
        face = _locator_for(page, target)
        total = await face.count()
        if total <= 0:
            return "нет в DOM"
        if total == 1:
            visible = await face.is_visible()
            return "1 совпадение, видим" if visible else "1 совпадение, не видим"
        visible_count = 0
        for index in range(total):
            if await face.nth(index).is_visible():
                visible_count += 1
        return f"{total} совпадений, видимы {visible_count}"
    except Exception:
        return "неизвестно"


async def _new_context(
    browser: Browser,
    viewport: Viewport | None,
    *,
    ignore_https_errors: bool = DEFAULT_IGNORE_HTTPS_ERRORS,
) -> BrowserContext:
    if viewport is None:
        return await browser.new_context(ignore_https_errors=ignore_https_errors)
    return await browser.new_context(
        viewport={"width": viewport.width, "height": viewport.height},
        ignore_https_errors=ignore_https_errors,
    )
