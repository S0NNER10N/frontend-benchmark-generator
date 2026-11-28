"""Единственный владелец живой браузерной сессии (AD-3).

Playwright вызывается только здесь (AD-2). Стейт-машина: new → opened →
login_confirmed; операции прогона до login_confirmed отклоняются самой сессией
(SessionError — инфраструктурный отказ до старта замера, к AD-8 не относится).
Поток фактов записи накапливает consume_record_facts (AD-4). Загрузка и
стабильная отрисовка страницы проверяются единым барьером PageReadiness. При
смонтированном RECORD сессия подписана и на события страницы вне биндинга —
нативные диалоги (dismiss), скачивания и новые страницы контекста (закрытие
лишней вкладки): диагностические факты без URL и значений идут в тот же поток
записи (OQ-3, R8).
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

import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from enum import Enum
from typing import Final, Protocol, cast

from playwright.sync_api import Browser, BrowserContext, Playwright, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from fbg.diaglog import diag_log
from fbg.models.scenario import Target, TargetKind, Viewport, WheelEvent
from fbg.platform.injection import (
    DEFAULT_CSS_PATH_MAX_CHARS,
    DEFAULT_CSS_PATH_MAX_DEPTH,
    ActionInjection,
    InjectionMode,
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
_NAVIGATION_CONTEXT_DESTROYED: Final[str] = "execution context was destroyed"
_NAVIGATION_INTERRUPTED: Final[str] = "is interrupted by another navigation"
_NAVIGATION_MAX_ATTEMPTS: Final[int] = 3
_NAVIGATION_TIMEOUT_MS: Final[float] = float(PAGE_READY_TIMEOUT_MS)
_VOLATILE_FIELD_CLASSES_RE: Final[re.Pattern[str]] = re.compile(
    r"\.v-field--(?:active|dirty|focused)(?![\w-])"
)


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
    """Минимальная грань элемента (playwright Locator): действие с автоожиданием."""

    def click(self, *, timeout: float) -> None:
        """Клик по элементу; ожидание готовности элемента Playwright (R7)."""
        ...

    def hover(self, *, timeout: float) -> None:
        """Наведение курсора; ожидание готовности элемента Playwright."""
        ...

    def fill(self, value: str, *, timeout: float) -> None:
        """Коалесцированный ввод текста в поле (замена содержимого целиком)."""
        ...

    def select_option(self, value: str, *, timeout: float) -> None:
        """Выбор опции по значению option."""
        ...

    def evaluate(
        self, script: str, arg: object = None, *, timeout: float | None = None
    ) -> object:
        """Вычисление JS на найденном элементе с таймаутом ожидания."""
        ...

    def count(self) -> int:
        """Число элементов страницы, совпадающих с локатором; без ожидания
        (мгновенная проверка присутствия — пред-проверка зонда материализации).
        """
        ...

    def nth(self, index: int) -> ElementFace:
        """Локатор, ограниченный одним совпадением по порядковому индексу
        (механика дизамбигуации по видимости — follow-up V-2); без ожидания.
        """
        ...

    def is_visible(self) -> bool:
        """Видимость элемента страницы; мгновенная проверка без ожидания
        (механика дизамбигуации и аудита целей — follow-up V-2).
        """
        ...

    def chain(self) -> list[str] | None:
        """Родословная элемента (follow-up V-3): сегменты «тег[:nth-child(k)]»
        снизу вверх, без html/body — мгновенное чтение по nth-грани без единого
        ожидания; механика недоступна или элемент вне родословной — None
        (клон без цепи, best-effort для argmax структурного уточнения).
        """
        ...


class KeyboardFace(Protocol):
    """Минимальная грань клавиатуры страницы: page-уровневое нажатие."""

    def press(self, key: str) -> None:
        """Нажатие клавиши по значению KeyboardEvent.key дословно (AD-6)."""
        ...

    def down(self, key: str) -> None:
        """Удержание модификатора для последующих событий мыши."""
        ...

    def up(self, key: str) -> None:
        """Отпускание удерживаемого модификатора."""
        ...


class MouseFace(Protocol):
    """Минимальная грань мыши страницы: координатная механика переноса (R-6)."""

    def move(self, x: float, y: float) -> None:
        """Перемещение курсора в точку страницы (page-координаты, px)."""
        ...

    def wheel(self, delta_x: float, delta_y: float) -> None:
        """Событие колёсика мыши с дельтами в пикселях."""
        ...

    def down(self) -> None:
        """Нажатие основной кнопки мыши."""
        ...

    def up(self) -> None:
        """Отпускание основной кнопки мыши."""
        ...


class PortalContext(Protocol):
    """Минимальная грань контекста страницы (playwright BrowserContext):
    подписка на события уровня контекста — новые страницы, открытые кем угодно
    (записываемой страницей или пользователем headed-окна)."""

    def on(self, event: str, f: Callable[..., None]) -> None:
        """Подписка на событие контекста ('page'); объект передаётся обработчику."""
        ...


class PortalPage(Protocol):
    """Минимальная грань страницы, необходимая сессии; подменяется фейками в тестах."""

    def goto(self, url: str, *, wait_until: str, timeout: float) -> object:
        """Начало перехода по URL с wait_until=commit и таймаутом в мс."""
        ...

    def add_init_script(self, script: str) -> None:
        """Регистрация скрипта инициализации (доставка инъекции, AD-4)."""
        ...

    def expose_binding(self, name: str, callback: Callable[..., None]) -> None:
        """Регистрация биндинга доставки (механика инъекции, AD-4/AD-5)."""
        ...

    def on(self, event: str, f: Callable[..., None]) -> None:
        """Подписка на событие страницы (нативные диалоги и скачивания записи);
        объект события передаётся обработчику аргументом."""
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

    def evaluate(self, script: str, arg: object = None) -> object:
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

    def goto(self, url: str) -> None:
        """Переход и ожидание полной готовности страницы."""
        ...

    def click(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        """Клик по первому доступному кандидату; до подтверждения входа отклоняется гейтом.

        hint (follow-up V-3) — записанная позиционная css-цепочка шага
        («тег[:nth-child(k)] > …»): подсказка структурного уточнения при кратных
        видимых клонах кандидата; None — у шага цепочного css-кандидата нет.
        """
        ...

    def hover(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        """Наведение на цель; перебор кандидатов — забота core (порядок targets[]).
        hint — структурный якорь шага (follow-up V-3), как у click.
        """
        ...

    def enter_text(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Коалесцированный ввод value в цель (замаскированный маркер вводится дословно).
        hint — структурный якорь шага (follow-up V-3), как у click.
        """
        ...

    def select_option(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Выбор опции по значению в выпадающем списке цели.
        hint — структурный якорь шага (follow-up V-3), как у click.
        """
        ...

    def press_key(self, key: str) -> None:
        """Page-уровневое нажатие клавиши KeyboardEvent.key дословно, без цели;
        отказ исполнения — ActionFailed (кандидат в срыв шага, AD-8)."""
        ...

    def scroll_to(self, x: int, y: int) -> None:
        """Прокрутка окна к точке страницы {x, y} (page-координаты, px);
        отказ исполнения — ActionFailed."""
        ...

    def scroll_target_to(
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

    def wheel(self, events: Sequence[WheelEvent]) -> None:
        """Серия событий колёсика в записанных viewport-координатах."""
        ...

    def targets_present(self, targets: Sequence[Target]) -> bool:
        """Есть ли в DOM хоть одна из целей: мгновенная проверка count() без
        ожидания — пред-проверка зонда материализации (follow-up V-1); отказ
        проверки одной цели трактуется как её отсутствие (best-effort)."""
        ...

    def probe_materialize(self, targets: Sequence[Target], max_ms: int) -> bool:
        """Ограниченный зонд материализации (follow-up V-1): пошаговая прокрутка
        внутренних прокручиваемых контейнеров страницы (не окна, R1) с проверкой
        появления целей между раундами; True — какая-то цель появилась в DOM до
        истечения дедлайна max_ms, False — кап исчерпан, прокручиваемых
        контейнеров нет либо механика зонда недоступна (штатный перебор
        кандидатов продолжается как прежде)."""
        ...

    def diagnose_targets(self, targets: Sequence[Target]) -> list[str]:
        """Мгновенный аудит целей (follow-up V-2): по каждой цели вердикт без
        единого ожидания — «нет в DOM», «1 совпадение, видим», «1 совпадение,
        не видим», «N совпадений, видимы M»; порядок результатов соответствует
        порядку targets[]. Отказ диагностики одной цели — честная пометка
        «неизвестно» (best-effort: аудит причины отказа не срывает abort и не
        маскирует реальную поломку — её вскроет сам отчёт).
        """
        ...

    def drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> None:
        """Перенос координатной механикой мыши: move → down → move → up (R-6);
        отказ исполнения — ActionFailed."""
        ...

    def wait_ready(self) -> None:
        """Ожидание загрузки ресурсов и стабильной отрисовки текущей страницы."""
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

    def open(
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
            page = self._launch_page(viewport)
            self._page = page
            if self._readiness is None:
                self._readiness = PageReadiness(page)
        if self._injection is None:
            injection = ActionInjection(
                css_path_max_depth=css_path_max_depth,
                css_path_max_chars=css_path_max_chars,
            )
            injection.set_mode(injection_mode)
            injection.mount(
                page,
                on_transition=self._receive_transition,
                on_events=self._receive_record_batch,
            )
            self._injection = injection
            self._injection_mode = injection_mode
            if injection_mode is InjectionMode.RECORD:
                # Диагностические слушатели записи (OQ-3, R8): страница,
                # заблокированная модальным диалогом, не исполняет JS и биндинг
                # инъекции такие события не доставит — детекция возможна только
                # Python-стороной. Факты без URL и значений идут в общий поток
                # записи; диалог закрывается dismiss (прежнее авто-поведение
                # окна без записи), лишняя вкладка закрывается немедленно
                # (инвариант одной живой сессии, AD-3), скачивание не
                # блокируется и не отменяется. Подписка на новые страницы —
                # уровнем контекста: popup самой страницы их не накрывает
                # (вкладку может открыть пользователь headed-окна).
                page.on("dialog", self._on_record_dialog)
                page.on("download", self._on_record_download)
                page.context.on("page", self._on_record_page)
        try:
            page.goto(
                self._portal_url,
                wait_until="commit",
                timeout=_NAVIGATION_TIMEOUT_MS,
            )
            if self._readiness is not None:
                self._readiness.wait()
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

    def goto(self, url: str) -> None:
        """Начинает переход по commit и ждёт полной готовности итогового документа."""

        page = self._require_run_state()
        for attempt in range(_NAVIGATION_MAX_ATTEMPTS):
            try:
                page.goto(url, wait_until="commit", timeout=_NAVIGATION_TIMEOUT_MS)
            except Exception as exc:
                interrupted = _NAVIGATION_INTERRUPTED in str(exc).lower()
                if not interrupted or attempt == _NAVIGATION_MAX_ATTEMPTS - 1:
                    raise NavigationFailed(f"переход на {url} не удался: {exc}") from exc
                try:
                    self.wait_ready()
                except NavigationFailed as wait_exc:
                    raise NavigationFailed(
                        f"переход на {url} не удался: {exc}; "
                        f"ожидание параллельного перехода не удалось: {wait_exc}"
                    ) from wait_exc
            else:
                self.wait_ready()
                return

    def click(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        """Клик по цели с автоожиданием готовности (реализация NavigationGateway);
        hint — структурный якорь шага для уточнения кратных видимых клонов (V-3)."""

        self._element_action(
            target,
            timeout_ms,
            lambda face: face.click(timeout=float(timeout_ms)),
            hint=hint,
        )

    def hover(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        """Наведение на цель с автоожиданием готовности; hint — якорь шага (V-3)."""

        self._element_action(
            target,
            timeout_ms,
            lambda face: face.hover(timeout=float(timeout_ms)),
            hint=hint,
        )

    def enter_text(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Коалесцированный ввод в цель; MASKED_VALUE вводится дословно (NFR-6);
        hint — якорь шага (V-3)."""

        self._element_action(
            target,
            timeout_ms,
            lambda face: face.fill(value, timeout=float(timeout_ms)),
            hint=hint,
        )

    def select_option(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        """Выбор опции по значению в списке цели с автоожиданием; hint — якорь шага (V-3)."""

        self._element_action(
            target,
            timeout_ms,
            lambda face: face.select_option(value, timeout=float(timeout_ms)),
            hint=hint,
        )

    def press_key(self, key: str) -> None:
        """Page-уровневое нажатие клавиши без цели (фокус управляется шагами ввода)."""

        self._page_action(
            lambda page: page.keyboard.press(key),
            f"нажатие клавиши {key!r} не удалось",
        )

    def scroll_to(self, x: int, y: int) -> None:
        """Прокрутка окна к точке страницы {x, y} (page-координаты, px)."""

        def _scroll(page: PortalPage) -> None:
            page.evaluate("([x, y]) => window.scrollTo(x, y)", [x, y])

        self._page_action(_scroll, f"прокрутка к ({x}, {y}) не удалась")

    def scroll_target_to(
        self,
        target: Target,
        x: int,
        y: int,
        timeout_ms: int,
        *,
        hint: str | None = None,
    ) -> None:
        """Прокрутка элемента к записанным горизонтальному и вертикальному смещениям."""

        def _scroll(face: ElementFace) -> None:
            face.evaluate(
                "(element, [x, y]) => { element.scrollLeft = x; element.scrollTop = y; }",
                [x, y],
                timeout=float(timeout_ms),
            )

        self._element_action(target, timeout_ms, _scroll, hint=hint)

    def wheel(self, events: Sequence[WheelEvent]) -> None:
        """Воспроизведение записанных событий колёсика без целевого селектора."""

        self._page_action(
            lambda page: _dispatch_wheel(page, events),
            "события колёсика мыши не удались",
        )

    def targets_present(self, targets: Sequence[Target]) -> bool:
        """Проверка присутствия целей в DOM без ожидания (реализация
        NavigationGateway, follow-up V-1): пред-проверка зонда материализации —
        цели есть, зонд не запускается вовсе. Playwright-механика count() без
        автоожидания; отказ проверки одной цели трактуется как её отсутствие
        (best-effort: последующий перебор кандидатов вскроет реальный отказ).
        """

        page = self._require_run_state()
        return _targets_in_dom(page, targets)

    def probe_materialize(self, targets: Sequence[Target], max_ms: int) -> bool:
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
                moved = page.evaluate(_PROBE_SCROLL_ROUND_JS)
                if not moved:
                    # Прокручиваемых контейнеров нет — зонд завершается немедленно
                    # (матрица follow-up V-1); дальнейшие раунды нечего двигать.
                    return False
                time.sleep(_PROBE_RENDER_PAUSE_S)
                if _targets_in_dom(page, targets):
                    return True
            except Exception:
                return False  # механика зонда недоступна — перебор продолжится как прежде
        return False

    def diagnose_targets(self, targets: Sequence[Target]) -> list[str]:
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
        return [_target_diagnosis(page, target) for target in targets]

    def diagnose_page(self) -> str:
        """Счётчики DOM и состояние документа без текстового содержимого страницы."""

        page = self._require_run_state()
        state = page.evaluate(_PAGE_STATE_JS)
        if not isinstance(state, dict):
            raise SessionError("диагностика страницы вернула неверный формат")
        return json.dumps(state, ensure_ascii=False, sort_keys=True)

    def drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> None:
        """Перенос координатной механикой мыши: move → down → move → up (R-6).

        Схема v1 задаёт coords в page-координатах документа; мышь Playwright
        ходит в viewport-координатах, поэтому перед перемещениями вычитается
        текущая прокрутка страницы.
        """

        def _drag(page: PortalPage) -> None:
            scroll = cast(
                "tuple[float, float]",
                page.evaluate("() => [window.scrollX, window.scrollY]"),
            )
            scroll_x, scroll_y = scroll
            mouse = page.mouse
            mouse.move(float(from_x) - scroll_x, float(from_y) - scroll_y)
            mouse.down()
            mouse.move(float(to_x) - scroll_x, float(to_y) - scroll_y)
            mouse.up()

        self._page_action(
            _drag,
            f"перенос ({from_x}, {from_y}) → ({to_x}, {to_y}) не удался",
        )

    def wait_ready(self) -> None:
        """Ждёт загрузки ресурсов и стабильной отрисовки текущей страницы."""

        self._require_run_state()
        if self._readiness is None:
            return
        try:
            self._readiness.wait()
        except ReadinessFailed as exc:
            raise NavigationFailed(str(exc)) from exc

    def record_timestamp(self) -> int:
        """Абсолютная метка timeOrigin + performance.now для action-to-ready замера."""

        page = self._require_run_state()
        try:
            value = page.evaluate("() => Math.round(performance.timeOrigin + performance.now())")
        except Exception as exc:
            raise SessionError(f"не удалось прочитать часы страницы: {exc}") from exc
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise SessionError("часы страницы вернули нечисловое значение")
        return int(value)

    def consume_record_facts(self) -> tuple[dict[str, object], ...]:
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
                    page.evaluate("() => 0")
                except Exception as exc:
                    context_destroyed = _NAVIGATION_CONTEXT_DESTROYED in str(exc).lower()
                    if (
                        not context_destroyed
                        or attempt == _RECORD_BARRIER_MAX_ATTEMPTS - 1
                    ):
                        raise SessionError(
                            f"синхронизация доставки биндинга не удалась: {exc}"
                        ) from exc
                    time.sleep(_RECORD_BARRIER_RETRY_DELAY_S)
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

    def current_path(self) -> str:
        """Путь и query текущего документа без хоста — аксессор cli для
        start_path сценария на момент start; NavigationGateway не расширяет
        (службам core путь не нужен), как browser_version (AD-9). Query может
        содержать обязательный контекст портала, поэтому сохраняется вместе с
        pathname."""

        page = self._require_run_state()
        try:
            path = page.evaluate("() => location.pathname + location.search")
        except Exception as exc:
            raise SessionError(f"текущий путь страницы не получен: {exc}") from exc
        if not isinstance(path, str):
            raise SessionError(
                "текущий путь страницы должен быть строкой, получено: "
                f"{type(path).__name__}"
            )
        return path

    def close(self) -> None:
        """Закрывает браузер; идемпотентно. Операции прогона после close отклоняются."""

        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None
        self._context = None
        self._page = None

    def _on_record_dialog(self, *payload: object) -> None:
        """Слушатель нативных диалогов при записи (page.on('dialog'), OQ-3, R8).

        Пока модальный диалог открыт, JS страницы не исполняется и биндинг
        инъекции событие не доставит — детекция возможна только Python-стороной.
        Диагностический факт {type: 'dialog', method} без текста и значений
        идёт в общий поток записи; сам диалог закрывается dismiss — прежнее
        авто-поведение окна без записи сохраняется (без слушателя Playwright
        гасит диалоги автоматически). Отказ dismiss гасится: диагностический
        путь не должен ломать запись.
        """

        dialog = payload[-1] if payload else None
        raw_method = getattr(dialog, "type", "unknown")
        method = raw_method if isinstance(raw_method, str) and raw_method else "unknown"
        self._record_facts.append({"type": "dialog", "method": method})
        dismiss = getattr(dialog, "dismiss", None)
        if callable(dismiss):
            try:
                dismiss()
            except Exception:
                pass  # диалог мог быть закрыт тем временем — авто-поведение сохранилось

    def _on_record_download(self, *payload: object) -> None:
        """Слушатель скачиваний при записи (page.on('download'), OQ-3, R8).

        Диагностический факт {type: 'download'} без URL (NFR-6) идёт в общий
        поток записи; скачивание не блокируется и не отменяется — прежнее
        поведение окна сохраняется. Payload (объект Download) намеренно не
        читается.
        """

        self._record_facts.append({"type": "download"})

    def _on_record_page(self, *payload: object) -> None:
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
                close()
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

    def _launch_page(self, viewport: Viewport | None) -> PortalPage:
        """Запускает системный Chrome и открывает страницу (единственное место запуска)."""

        try:
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(
                channel="chrome", headless=self._headless
            )
            self._context = _new_context(
                self._browser,
                viewport,
                ignore_https_errors=self._ignore_https_errors,
            )
            # Единственная точка адаптации playwright-страницы к узкой грани PortalPage:
            # mypy не выводит структурную совместимость (Literal-тип wait_until, kwargs-
            # сигнатуры локаторов, add_init_script и expose_binding у playwright),
            # но контракт соблюдается: наружу передаются строковые значения,
            # позиционный timeout/script/имя биндинга и ElementFace/KeyboardFace/MouseFace.
            return cast(PortalPage, self._context.new_page())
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

    def _element_action(
        self,
        target: Target,
        timeout_ms: int,
        operation: Callable[[ElementFace], None],
        *,
        hint: str | None = None,
    ) -> None:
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
        face = _resolve_single_visible(
            _locator_for(page, target),
            anchor,
            semantic=target.kind is not TargetKind.CSS,
        )
        if target.kind is TargetKind.LABEL and _label_owner_is_container(face):
            # Контейнерная aria-label (nav «Меню», диалог) описывает область, а
            # не кликнутый узел: клик по контейнеру попадает в его центр —
            # произвольный потомок, состояние страницы уходит от записи
            # (регрессия HITL IFT 2026-11-25). Кандидат уступает css и
            # структурному пути штатным перебором targets[].
            _resolve_debug_log(
                f"цель {target.kind.value}={target.value!r}: "
                "метка контейнера (не управляющий узел) → TargetNotFound"
            )
            raise TargetNotFound(
                f"цель label={target.value!r}: метка принадлежит контейнеру, "
                "действие над ним не исполняется"
            )
        try:
            operation(face)
        except PlaywrightTimeoutError as exc:
            _resolve_debug_log(
                f"цель {target.kind.value}={target.value!r}: TargetNotFound (таймаут)"
            )
            raise TargetNotFound(
                f"цель {target.kind.value}={target.value!r} не найдена "
                f"за {timeout_ms} мс (FR-22)"
            ) from exc
        except Exception as exc:
            message = (
                f"действие над целью {target.kind.value}={target.value!r} "
                f"не удалось: {exc}"
            )
            if "strict mode violation" in str(exc):
                _resolve_debug_log(f"цель {target.kind.value}={target.value!r}: StrictAmbiguity")
                raise StrictAmbiguity(message) from exc
            _resolve_debug_log(f"цель {target.kind.value}={target.value!r}: ActionFailed: {exc}")
            raise ActionFailed(message) from exc

    def _page_action(self, operation: Callable[[PortalPage], None], message: str) -> None:
        """Page-уровневая операция прогона: гейт и таксономия отказов (AD-3/AD-8).

        Гейт как у всех операций прогона; отказ исполнения — ActionFailed
        (кандидат в срыв шага), playwright-типы не покидают platform (AD-2).
        Человекочитаемое описание отказа формирует вызывающий метод.
        """

        page = self._require_run_state()
        try:
            operation(page)
        except Exception as exc:
            raise ActionFailed(f"{message}: {exc}") from exc

    def _require_page(self) -> PortalPage:
        page = self._page
        if page is None:
            raise SessionError("страница недоступна: сессия не открыта")
        return page


def _dispatch_wheel(page: PortalPage, events: Sequence[WheelEvent]) -> None:
    shift_down = False
    try:
        for event in events:
            if event.shift != shift_down:
                if event.shift:
                    page.keyboard.down("Shift")
                else:
                    page.keyboard.up("Shift")
                shift_down = event.shift
            page.mouse.move(float(event.x), float(event.y))
            page.mouse.wheel(float(event.delta_x), float(event.delta_y))
    finally:
        if shift_down:
            page.keyboard.up("Shift")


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


def _targets_in_dom(page: PortalPage, targets: Sequence[Target]) -> bool:
    """Есть ли в DOM хоть одна из целей: мгновенный count() по _locator_for,
    без ожидания (механика follow-up V-1). Отказ проверки одной цели
    (локатор/драйвер) трактуется как её отсутствие — best-effort проверка;
    последующий перебор кандидатов вскроет реальный отказ страницы."""

    for target in targets:
        try:
            if _locator_for(page, target).count() > 0:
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


def _read_element_chain(face: ElementFace) -> list[str] | None:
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
        raw: object = face.chain()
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
        raw = evaluate(_CHAIN_ANCESTRY_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS)
    except Exception:
        return None
    return _normalized_chain(raw)


def _label_owner_is_container(face: ElementFace) -> bool:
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
        raw: object = evaluate(_LABEL_CONTAINER_JS, timeout=_CHAIN_EVAL_TIMEOUT_MS)
    except Exception:
        return False
    return raw is True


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


def _select_structural_clone(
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
        chain = _read_element_chain(face.nth(index))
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


def _resolve_single_visible(
    face: ElementFace,
    anchor: tuple[_ChainSegment, ...] | None,
    *,
    semantic: bool = True,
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
    раздел) — первый видимый, nth(0) (узкое правило), css-кандидату — грань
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
        total = face.count()
        if total <= 1:
            _resolve_debug_log(f"лестница: count={total} → ветка count<=1 (грань дословно)")
            return face
        visible = [index for index in range(total) if face.nth(index).is_visible()]
    except Exception:
        _resolve_debug_log("лестница: механика проверки недоступна → грань дословно")
        return face  # механика проверки недоступна — прежний путь операции
    if len(visible) == 1:
        _resolve_debug_log(
            f"лестница: {total} совпадений, видим 1 → nth({visible[0]}) [V-2]"
        )
        return face.nth(visible[0])
    if len(visible) >= 2 and anchor is not None:
        winner = _select_structural_clone(face, visible, anchor)
        if winner is not None:
            _resolve_debug_log(f"лестница: структурный победитель → nth({winner}) из {total}")
            return face.nth(winner)
    if len(visible) == total:
        if semantic:
            _resolve_debug_log(
                f"лестница: все видимы ({total}) без победителя → nth(0) fallback узкого правила"
            )
            return face.nth(0)  # все видимы без победителя — узкое правило первого видимого
        _resolve_debug_log(
            f"лестница: все видимы ({total}) без победителя у css-цели → "
            "прежний строгий путь [V-4]"
        )
        return face  # css без структурного победителя — слепой клик запрещён (V-4)
    _resolve_debug_log(
        f"лестница: частичная видимость ({len(visible)} из {total}) → прежний строгий путь"
    )
    return face


def _target_diagnosis(page: PortalPage, target: Target) -> str:
    """Вердикт аудита одной цели без единого ожидания (механика follow-up V-2).

    Формы вердиктов: «нет в DOM» (count == 0), «1 совпадение, видим» /
    «1 совпадение, не видим» (count == 1), «N совпадений, видимы M» (count > 1),
    «неизвестно» — отказ проверки (локатор/драйвер): аудит best-effort, отказ
    одной цели не мешает вердиктам остальных.
    """

    try:
        face = _locator_for(page, target)
        total = face.count()
        if total <= 0:
            return "нет в DOM"
        if total == 1:
            return "1 совпадение, видим" if face.is_visible() else "1 совпадение, не видим"
        visible = sum(1 for index in range(total) if face.nth(index).is_visible())
        return f"{total} совпадений, видимы {visible}"
    except Exception:
        return "неизвестно"


def _new_context(
    browser: Browser,
    viewport: Viewport | None,
    *,
    ignore_https_errors: bool = DEFAULT_IGNORE_HTTPS_ERRORS,
) -> BrowserContext:
    if viewport is None:
        return browser.new_context(ignore_https_errors=ignore_https_errors)
    return browser.new_context(
        viewport={"width": viewport.width, "height": viewport.height},
        ignore_https_errors=ignore_https_errors,
    )
