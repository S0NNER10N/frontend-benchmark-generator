"""Общие подмены платформенной грани: страница и узкий интерфейс сессии.

Грани асинхронны (playwright.async_api): действия/чтения — корутины (включая
add_init_script и expose_binding), симуляции событий ждут асинхронных
обработчиков сессии; синхронными остаются locator/nth, on-подписки и
синхронные обработчики записи (диалог-закрытие, скачивание, биндинги) —
как в живой сессии.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from fbg.models.scenario import Target, TargetKind, ValueChange, WheelEvent
from fbg.platform.injection import RECORD_BINDING_NAME, SPA_BINDING_NAME
from fbg.platform.session import ActionFailed, NavigationFailed, TargetNotFound


async def _deliver(handler: Callable[..., object], payload: object) -> None:
    """Доставка события обработчику: асинхронные корутины ожидаются, синхронные
    вызываются как есть (playwright.async_api принимает обе формы обработчика)."""

    result = handler(payload)
    if isinstance(result, Awaitable):
        await result


class FakeLocator:
    """Грань элемента: действия записываются; помеченная цель может «не находиться»."""

    def __init__(
        self, page: FakePortalPage, description: str, index: int | None = None
    ) -> None:
        self._page = page
        self.description = description
        #: Индекс ограничения nth() (None — исходная грань без ограничения).
        self._index = index

    @property
    def _action_label(self) -> str:
        """Метка исполненного действия: описание с индексом для nth-ограниченной
        грани — пины дизамбигуации различают, над каким из клонов исполнилась
        операция (follow-up V-2); исходная грань метит действия как прежде."""

        if self._index is None:
            return self.description
        return f"{self.description}[{self._index}]"

    def _perform(self, operation: str, value: str, timeout: float) -> None:
        self._page.action_attempts.append((operation, self._action_label, value, timeout))
        if (
            self.description in self._page.timeout_descriptions
            or self._action_label in self._page.timeout_descriptions
        ):
            raise PlaywrightTimeoutError(f"имитация таймаута готовности: {self.description}")
        custom_message = self._page.error_messages.get(self.description)
        if custom_message is not None:
            raise RuntimeError(custom_message)
        if self.description in self._page.error_descriptions:
            raise RuntimeError(f"имитация отказа браузера: {self.description}")
        self._page.actions.append((operation, self._action_label, value, timeout))

    async def click(self, *, timeout: float) -> None:
        self._perform("click", "", timeout)

    async def dblclick(self, *, timeout: float) -> None:
        self._perform("double_click", "", timeout)

    async def hover(self, *, timeout: float) -> None:
        self._perform("hover", "", timeout)

    async def fill(self, value: str, *, timeout: float) -> None:
        self._perform("fill", value, timeout)
        self._page.field_values[self.description] = value

    async def select_option(self, value: str, *, timeout: float) -> None:
        self._perform("select_option", value, timeout)

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self._page, f"{self.description} {selector}")

    async def count(self) -> int:
        """Число совпадений локатора без ожидания (грань playwright Locator):
        описания из ``absent_descriptions`` отсутствуют в DOM, записи из
        ``multi_counts`` (механика дизамбигуации/диагностики, follow-up V-2)
        задают своё число, прочие — ровно один элемент."""

        if self.description in self._page.absent_descriptions:
            return 0
        multi = self._page.multi_counts.get(self.description)
        if multi is not None:
            return multi
        return 1

    def nth(self, index: int) -> FakeLocator:
        """Локатор, ограниченный одним совпадением по порядковому индексу
        (грань playwright Locator, механика follow-up V-2)."""

        return FakeLocator(self._page, self.description, index)

    async def is_visible(self) -> bool:
        """Видимость без ожидания (грань playwright Locator): флаги из
        ``match_visibility`` по индексу ограничения; без записи — все
        совпадения видимы (механика follow-up V-2)."""

        flags = self._page.match_visibility.get(self.description)
        if flags is None:
            return True
        if self._index is None:
            return all(flags)
        if self._index >= len(flags):
            return False
        return flags[self._index]

    async def chain(self) -> list[str] | None:
        """Родословная клона без ожидания (грань follow-up V-3): цепь сегментов
        снизу вверх по индексу ограничения из маркера ``match_chains``;
        исходная грань (без индекса), клоны за пределами маркера и шаги без
        записи читаются как «цепь недоступна» (None, best-effort argmax)."""

        chains = self._page.match_chains.get(self.description)
        if chains is None or self._index is None:
            return None
        if self._index >= len(chains):
            return None
        return list(chains[self._index])

    async def evaluate(
        self, script: str, arg: object = None, *, timeout: float | None = None
    ) -> object:
        """Живая грань Playwright умеет evaluate; подмена отвечает маркером
        «метка контейнера» из ``container_label_descriptions`` — механика
        пропуска контейнерных label-целей при реплее (HITL IFT 2026-11-25).
        Скрипт и аргумент не разбираются: маркер задаёт описание локатора."""

        if "element.scrollLeft" in script:
            assert isinstance(arg, list) and len(arg) == 2
            assert timeout is not None
            self._perform("scroll", f"{arg[0]},{arg[1]}", timeout)
            return None
        if "fbg-covered-editable-cell" in script:
            return self.description in self._page.editable_covers
        if "fbg-scroll-if-covered" in script:
            self._page.scroll_probes.append(
                (self._action_label, timeout if timeout is not None else 0.0)
            )
            return self.description in self._page.scroll_covers
        if "fbg-center-covered" in script:
            return self.description in self._page.center_covers
        if "fbg-face-text" in script:
            return self._page.face_texts.get(self._action_label)
        if "fbg-choice-value" in script:
            return self._page.choice_values.get(self.description)
        if "labels.some" in script:
            return self._page.hidden_choices.get(self.description)
        if "querySelector" in script and "radio" in script:
            return self.description in self._page.choice_containers
        if "HTMLInputElement" in script:
            return self._page.field_values.get(self.description)
        return self.description in self._page.container_label_descriptions


class FakeKeyboard:
    """Грань клавиатуры: нажатия записываются."""

    def __init__(self, page: FakePortalPage) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        self._page.keys_pressed.append(key)

    async def down(self, key: str) -> None:
        self._page.key_events.append(("down", key))

    async def up(self, key: str) -> None:
        self._page.key_events.append(("up", key))


class FakeMouse:
    """Грань мыши: последовательность координатных событий записывается."""

    def __init__(self, page: FakePortalPage) -> None:
        self._page = page

    async def move(self, x: float, y: float) -> None:
        self._page.mouse_events.append(("move", x, y))

    async def wheel(self, delta_x: float, delta_y: float) -> None:
        self._page.mouse_events.append(("wheel", delta_x, delta_y))

    async def down(self) -> None:
        self._page.mouse_events.append(("down", 0.0, 0.0))

    async def up(self) -> None:
        self._page.mouse_events.append(("up", 0.0, 0.0))


class FakeDialog:
    """Нативный диалог: тип, accept/dismiss и необязательный ответ prompt."""

    def __init__(self, method: str, message: str = "не журналировать") -> None:
        self.type = method
        self.message = message
        self.dismiss_calls = 0
        self.accept_calls: list[str | None] = []

    async def dismiss(self) -> None:
        self.dismiss_calls += 1

    async def accept(self, prompt_text: str | None = None) -> None:
        self.accept_calls.append(prompt_text)


class FakeDownload:
    """Скачивание, начатое страницей; URL записи не читается принципиально (NFR-6)."""


class FakePopupPage:
    """Новая вкладка/окно контекста; немедленное закрытие отслеживается."""

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeCdpSession:
    """CDP-фейк: Page.enable и javascriptDialogClosed."""

    def __init__(self) -> None:
        self.event_handlers: dict[str, list[Callable[..., object]]] = {}
        self.commands: list[str] = []

    def on(self, event: str, f: Callable[..., object]) -> None:
        self.event_handlers.setdefault(event, []).append(f)

    async def send(self, method: str, params: dict[str, object] | None = None) -> object:
        self.commands.append(method)
        return None

    def emit(self, event: str, payload: dict[str, object]) -> None:
        for handler in self.event_handlers.get(event, []):
            handler(payload)


class FakePortalContext:
    """Подмена грани контекста страницы: подписки на события уровня контекста
    (новые страницы записи, OQ-3/R8); симуляция доставки сохранённым обработчикам."""

    def __init__(self) -> None:
        #: Имена событий контекста в порядке подписки; обработчики по имени.
        self.event_handlers: dict[str, list[Callable[..., object]]] = {}
        self.cdp = FakeCdpSession()

    def on(self, event: str, f: Callable[..., object]) -> None:
        self.event_handlers.setdefault(event, []).append(f)

    async def new_cdp_session(self, page: object) -> FakeCdpSession:
        return self.cdp


class FakePortalPage:
    """Подмена минимальной грани страницы: переходы, скрипты и действия прогона."""

    def __init__(self) -> None:
        self.closed = False
        self.visited: list[tuple[str, str]] = []
        self.goto_timeouts: list[float] = []
        self.init_scripts: list[str] = []
        self.fail_urls: tuple[str, ...] = ()
        self.actions: list[tuple[str, str, str, float]] = []
        self.action_attempts: list[tuple[str, str, str, float]] = []
        self.keys_pressed: list[str] = []
        self.field_values: dict[str, str] = {}
        self.hidden_choices: dict[str, dict[str, object] | None] = {}
        self.choice_containers: set[str] = set()
        self.editable_covers: set[str] = set()
        #: Описания целей, центр которых закрыт чужим элементом (липкая панель
        #: портала, прогон #5): зонд fbg-scroll-if-covered отвечает True для
        #: этих описаний; вызовы зонда копятся в scroll_probes (метка → timeout).
        self.scroll_covers: set[str] = set()
        self.scroll_probes: list[tuple[str, float]] = []
        #: Описания целей, центр которых закрыт чужим элементом по зонду
        #: fbg-center-covered: наведение по такой цели пропускается сразу.
        self.center_covers: set[str] = set()
        self.choice_values: dict[str, str] = {}
        self.key_events: list[tuple[str, str]] = []
        self.mouse_events: list[tuple[str, float, float]] = []
        self.evaluations: list[tuple[str, object]] = []
        #: Имена зарегистрированных биндингов в порядке регистрации.
        self.bindings: list[str] = []
        self.binding_callbacks: dict[str, Callable[..., None]] = {}
        #: Подписки на события страницы (диалог/скачивание записи):
        #: имена в порядке подписки, обработчики по имени события.
        self.event_handlers: dict[str, list[Callable[..., object]]] = {}
        #: Контекст страницы — подписки уровня контекста (новые страницы записи).
        self.context = FakePortalContext()
        #: Счётчик SPA-переходов страницы (как window.__fbgSpaCount в скрипте record).
        self.spa_count: int = 0
        #: Путь и query текущего документа (как location.pathname/search):
        #: читаются аксессором session.current_path().
        self.location_path: str = "/index.html"
        self.location_search: str = ""
        #: Снимок документа для зонда диагностики записи
        #: (session.record_diagnostics): объект полей либо None — «страница
        #: вернула не объект». По умолчанию снимка нет.
        self.record_diagnostics_value: object = None
        #: Текст отказа чтения зонда; не None — evaluate зонда падает этим
        #: исключением (страница недоступна, контекст уничтожен переходом).
        self.record_diagnostics_error: str | None = None
        #: Текущая прокрутка страницы для скриптов чтения scrollX/scrollY.
        self.scroll_position: tuple[float, float] = (0.0, 0.0)
        #: Описания целей, для которых действие заканчивается таймаутом Playwright.
        self.timeout_descriptions: frozenset[str] = frozenset()
        #: Описания целей, для которых действие заканчивается иным отказом браузера.
        self.error_descriptions: frozenset[str] = frozenset()
        #: Описания целей с кастомным сообщением отказа браузера (описание →
        #: текст исключения); например сообщение «strict mode violation» — пин
        #: типизации StrictAmbiguity в session._element_action.
        self.error_messages: dict[str, str] = {}
        #: Описания локаторов, отсутствующих в DOM (мгновенный count() == 0) —
        #: механика пред-проверки зонда материализации (follow-up V-1).
        self.absent_descriptions: frozenset[str] = frozenset()
        #: Число совпадений локаторов по описаниям (описание → количество):
        #: механика мульти-совпадений дизамбигуации/диагностики (follow-up V-2);
        #: нет записи — прежняя механика (absent → 0, иначе 1).
        self.multi_counts: dict[str, int] = {}
        #: Видимость совпадений по индексам (описание → кортеж флагов):
        #: механика is_visible() дизамбигуации/диагностики (follow-up V-2);
        #: нет записи — все совпадения видимы.
        self.match_visibility: dict[str, tuple[bool, ...]] = {}
        #: Родословные клонов по индексам (описание → кортеж цепей сегментов
        #: «тег[:nth-child(k)]» снизу вверх, follow-up V-3): механика chain()
        #: структурного уточнения; нет записи — чтение родословной не удаётся.
        self.match_chains: dict[str, tuple[tuple[str, ...], ...]] = {}
        #: Описания label-целей, чья метка принадлежит контейнеру (механика
        #: пропуска контейнерных меток при реплее, HITL IFT 2026-11-25):
        #: FakeLocator.evaluate отвечает True для этих описаний.
        self.container_label_descriptions: frozenset[str] = frozenset()
        #: Тексты элементов по меткам клонов (метка действия → innerText):
        #: механика семантической сверки структурного победителя с записанным
        #: текстом шага (регрессия меню ДЗО 2026-12-03); нет записи — текст не
        #: читается (конфликта нет, прежний путь). Ключ — метка действия
        #: («описание» или «описание[i]»), как у face.nth(i).evaluate.
        self.face_texts: dict[str, str] = {}

    async def close(self) -> None:
        self.closed = True

    async def goto(self, url: str, *, wait_until: str, timeout: float) -> object:
        if url in self.fail_urls:
            raise RuntimeError(f"имитация сбоя загрузки страницы: {url}")
        self.visited.append((url, wait_until))
        self.goto_timeouts.append(timeout)
        return None

    async def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    async def expose_binding(self, name: str, callback: Callable[..., None]) -> None:
        self.bindings.append(name)
        self.binding_callbacks[name] = callback

    def on(self, event: str, f: Callable[..., object]) -> None:
        """Подписка на событие страницы: имя копится, обработчик сохраняется."""

        self.event_handlers.setdefault(event, []).append(f)

    async def _emit_page_event(self, event: str, payload: object) -> None:
        """Доставка события сохранённым обработчикам страницы (как emit
        playwright): асинхронные обработчики (диалог, новая вкладка) ожидаются."""

        for handler in self.event_handlers.get(event, []):
            await _deliver(handler, payload)

    async def simulate_dialog(self, method: str = "alert", message: str = "не журналировать") -> FakeDialog:
        dialog = FakeDialog(method, message)
        await self._emit_page_event("dialog", dialog)
        return dialog

    def simulate_dialog_closed(self, result: bool, user_input: str | None = None) -> None:
        payload: dict[str, object] = {"result": result}
        if user_input is not None:
            payload["userInput"] = user_input
        self.context.cdp.emit("Page.javascriptDialogClosed", payload)

    async def simulate_download(self) -> FakeDownload:
        """Скачивание, начатое страницей: событие download без действий."""

        download = FakeDownload()
        await self._emit_page_event("download", download)
        return download

    async def simulate_context_page(self) -> FakePopupPage:
        """Вторая вкладка/окно, открытая в контексте (ссылкой target=_blank или
        пользователем): событие 'page' уровня контекста; возвращённый объект
        позволяет проверить немедленное закрытие."""

        new_page = FakePopupPage()
        for handler in self.context.event_handlers.get("page", []):
            await _deliver(handler, new_page)
        return new_page

    def simulate_spa_transition(self) -> None:
        """Имитация наблюдаемого SPA-перехода: страница инкрементирует счётчик
        и доставляет переход зарегистрированным биндингом (как скрипт record)."""

        self.spa_count += 1
        callback = self.binding_callbacks.get(SPA_BINDING_NAME)
        if callback is not None:
            callback(self.spa_count)

    def simulate_record_batch(self, payload: str) -> None:
        """Имитация пачки событий записи: страница передаёт JSON-строку
        зарегистрированным record-биндингом (как скрипт record, AD-4)."""

        callback = self.binding_callbacks.get(RECORD_BINDING_NAME)
        if callback is not None:
            callback(payload)

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, f"css:{selector}")

    def get_by_text(self, text: str) -> FakeLocator:
        return FakeLocator(self, f"text:{text}")

    def get_by_label(self, text: str) -> FakeLocator:
        return FakeLocator(self, f"label:{text}")

    def get_by_placeholder(self, text: str) -> FakeLocator:
        return FakeLocator(self, f"placeholder:{text}")

    def get_by_test_id(self, test_id: str) -> FakeLocator:
        return FakeLocator(self, f"test-id:{test_id}")

    @property
    def keyboard(self) -> FakeKeyboard:
        return FakeKeyboard(self)

    @property
    def mouse(self) -> FakeMouse:
        return FakeMouse(self)

    async def evaluate(self, script: str, arg: object = None) -> object:
        if "window.scrollX" in script:
            return list(self.scroll_position)
        if "location.pathname + location.search" in script:
            return self.location_path + self.location_search
        if "location.pathname" in script:
            return self.location_path
        if "document.querySelectorAll('iframe')" in script:
            if self.record_diagnostics_error is not None:
                raise RuntimeError(self.record_diagnostics_error)
            return self.record_diagnostics_value
        self.evaluations.append((script, arg))
        return None


class FakeGateway:
    """Подмена узкого интерфейса сессии для тестов реплея (сигнатура NavigationGateway).

    Проверяет navigate-адреса локальных HTML-файлов и записывает commit-переходы.
    Действия над целями записываются; цели из ``missing_targets`` отвергаются
    TargetNotFound. wait_ready учитывает вызовы и искусственную задержку;
    ``fail_ready`` имитирует таймаут готовности. Задержки
    ``goto_delay_s``/``action_delay_s``/``ready_delay_s`` дают управляемую
    атрибуцию интервалов AD-7.
    Структурный якорь шага (follow-up V-3): элементные методы принимают keyword
    hint, каждая попытка кандидата журналируется в ``hint_calls`` (маркер цели,
    hint | None).
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self.visited: list[tuple[str, str]] = []
        self.fail_urls: frozenset[str] = frozenset()
        self.actions: list[tuple[str, str, str, int]] = []
        self.keys_pressed: list[str] = []
        self.scrolls: list[tuple[int, int]] = []
        self.wheels: list[tuple[WheelEvent, ...]] = []
        self.drags: list[tuple[int, int, int, int]] = []
        self.missing_targets: frozenset[str] = frozenset()
        #: Цели, материализуемые зондом (follow-up V-1): до вызова
        #: probe_materialize отсутствуют в DOM (как missing_targets), после —
        #: появляются и исполняются штатным перебором.
        self.materializable_targets: frozenset[str] = frozenset()
        #: Проверки присутствия целей (пред-проверка зонда): списки маркеров
        #: в порядке вызовов.
        self.presence_checks: list[list[str]] = []
        #: Вызовы зонда материализации: (маркеры целей, кап мс) в порядке вызовов.
        self.materialize_probes: list[tuple[list[str], int]] = []
        #: Маркеры целей, материализованные уже исполненным зондом.
        self.materialized_by_probe: set[str] = set()
        #: Цели, присутствующие в DOM, но невидимые (follow-up V-2): вердикт
        #: диагностики — «1 совпадение, не видим».
        self.hidden_targets: frozenset[str] = frozenset()
        #: Число совпадений по маркерам целей (маркер → N > 1, follow-up V-2):
        #: вердикт диагностики — «N совпадений, видимы M».
        self.multi_counts: dict[str, int] = {}
        #: Число видимых среди мульти-совпадений (маркер → M, follow-up V-2);
        #: нет записи — ни одно из N не видно.
        self.multi_visible: dict[str, int] = {}
        #: Вызовы diagnose_targets: списки маркеров в порядке вызовов (пин
        #: «аудит исполнен мгновенно ровно при исчерпании», follow-up V-2).
        self.diagnose_calls: list[list[str]] = []
        #: Задержка каждого goto (загрузка страницы — ready_wait, AD-7).
        self.goto_delay_s: float = 0.0
        #: Задержка каждого гейт-вызова действия (включая перебор кандидатов —
        #: action_dispatch, AD-7).
        self.action_delay_s: float = 0.0
        self.ready_waits: int = 0
        self.ready_delay_s: float = 0.0
        self.fail_ready: bool = False
        #: Журнал hint-проброса (follow-up V-3): (маркер цели, структурный якорь
        #: шага | None) на каждый вызов элементного метода — включая попытки
        #: отсутствующих целей (каждая попытка перебора); None — шаг без
        #: цепочного css-кандидата, вызов дословно прежнего вида.
        self.hint_calls: list[tuple[str, str | None]] = []
        #: Ожидания семантической сверки клика (регрессия меню ДЗО 2026-12-03):
        #: (маркер цели, кортеж записанных text-значений) на каждый вызов click;
        #: пустой кортеж — вызов без ожиданий (шаг без text-целей).
        self.click_expectations: list[tuple[str, tuple[str, ...]]] = []
        self.dialog_arms: list[tuple[bool, str | None]] = []
        self.dialog_consumes = 0
        self.dialog_timeouts: list[int] = []
        self.dialog_missing = False
        self._dialog_armed = False
        self.field_values: dict[str, str] = {}
        self.choice_values: dict[str, str] = {}
        self.read_calls: list[tuple[str, int]] = []
        #: Мульти-ячейки чипов (модель наборов, 2.26): маркер ячейки → текущий
        #: набор чипов. read_value отдаёт набор списком; клик по крестику снимает
        #: именованный в точном пути (или первый при общем) чип, клик по
        #: text/label-опции добавляет чип в единственную смоделированную ячейку.
        self.chip_cells: dict[str, list[str]] = {}
        #: Чипы, которые JS-снятие (правка 2.26) не находит в DOM: смоделировать
        #: расхождение разметки без живого портала.
        self.chip_cross_missing: frozenset[str] = frozenset()
        #: Вызовы JS-снятия чипа: (маркер ячейки, текст чипа) в порядке вызовов.
        self.chip_cross_calls: list[tuple[str, str]] = []
        #: Вызовы закрытия меню выбора после добавления чипа (2.26).
        self.popup_dismiss_calls: int = 0
        #: Ячейка, чей список чипов открыт кликом по стрелке: опция добавляет
        #: чип именно ей, а закрытие меню сбрасывает привязку.
        self.open_chip_cell: str | None = None

    async def _pause(self, seconds: float) -> None:
        """Реальная пауза для управляемой атрибуции таймингов; 0 — мгновенно."""

        if seconds > 0:
            await asyncio.sleep(seconds)

    async def goto(self, url: str) -> None:
        await self._pause(self.goto_delay_s)
        if url in self.fail_urls:
            raise NavigationFailed(f"нет локальной страницы: {url}")
        if url.startswith("file://"):
            target = Path(url.removeprefix("file://"))
            assert target.is_file(), f"реплей должен вести на существующий файл: {url}"
        self.visited.append((url, "commit"))

    async def click(
        self,
        target: Target,
        timeout_ms: int,
        *,
        hint: str | None = None,
        choice: bool = False,
        expect_texts: Sequence[str] = (),
    ) -> None:
        await self._target_action("click", target, "", timeout_ms, hint)
        self.click_expectations.append((self._marker(target), tuple(expect_texts)))
        marker = self._marker(target)
        if target.kind is TargetKind.CSS:
            for key in self.chip_cells:
                if marker.startswith(f"{key} ") and "mdi-chevron-down" in target.value:
                    self.open_chip_cell = key
                    break
        if target.kind in {TargetKind.TEXT, TargetKind.LABEL}:
            self.choice_values[marker] = target.value
            if self.open_chip_cell in self.chip_cells:
                chip_key: str | None = self.open_chip_cell
            elif len(self.chip_cells) == 1:
                chip_key = next(iter(self.chip_cells))
            else:
                chip_key = None
            if chip_key is not None:
                chips = self.chip_cells[chip_key]
                if target.value not in chips:
                    chips.append(target.value)
        elif target.kind is TargetKind.CSS and "mdi-close-circle" in target.value:
            self._remove_chip(marker, target.value)
        elif self.choice_values.get(marker) in {"true", "false"}:
            self.choice_values[marker] = (
                "false" if self.choice_values[marker] == "true" else "true"
            )

    def _remove_chip(self, marker: str, css: str) -> None:
        """Клик по крестику мульти-ячейки: снять чип, названный точным путём
        (:has-text), а при общем пути — первый чип набора."""

        for key, chips in self.chip_cells.items():
            if marker == key or marker.startswith(key):
                chip = chips[0] if chips else None
                if ':has-text("' in css:
                    chip = css.split(':has-text("', 1)[1].split('")', 1)[0]
                if chip in chips:
                    chips.remove(chip)

    async def double_click(
        self, target: Target, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        await self._target_action("double_click", target, "", timeout_ms, hint)

    async def hover(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        await self._target_action("hover", target, "", timeout_ms, hint)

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
        key = f"{target.kind.value}:{target.value}"
        current = self.field_values.get(key)
        next_cursor: int | None = None
        if editor_history is not None:
            history = tuple(editor_history)
            if not history:
                raise ActionFailed("история редактора пуста")
            start = (len(history) - 1 if editor_cursor is None else editor_cursor) % len(history)
            indices = [(start - offset) % len(history) for offset in range(len(history))]
            undo = [i for i in indices if history[i].after == current]
            redo = [i for i in indices if history[i].before == current]
            preferred = redo if forward else undo
            fallback = undo if forward else redo
            index = next(iter(preferred), next(iter(fallback), start))
            change = history[index]
            raw_selected = change.before if change.after == current else change.after
            next_cursor = (index - 1) % len(history)
        else:
            raw_selected = (
                before_value if current == value and before_value is not None else value
            )
        # FakeGateway имитирует гейт текст-поля: набор чипов (tuple)
        # канонизируется в склеенную строку (канон значения v6).
        selected = (
            raw_selected if isinstance(raw_selected, str) else " ".join(raw_selected)
        )
        self.field_values[key] = selected
        await self._target_action("type", target, selected, timeout_ms, hint)
        return next_cursor

    async def read_value(
        self, target: Target, timeout_ms: int, *, hint: str | None = None
    ) -> str | list[str] | None:
        await self._pause(self.action_delay_s)
        marker = self._marker(target)
        self.read_calls.append((marker, timeout_ms))
        if self._target_absent(marker):
            raise TargetNotFound(f"цель {marker} не найдена за {timeout_ms} мс")
        if marker in self.chip_cells:
            return list(self.chip_cells[marker])
        return self.choice_values.get(marker)

    async def click_chip_cross(self, cell: str, chip: str) -> bool:
        """JS-снятие чипа (правка 2.26): чип снимается точным текстом из
        смоделированной ячейки; вызовы копятся для пинов."""

        await self._pause(self.action_delay_s)
        marker = f"{TargetKind.CSS.value}:{cell}"
        self.chip_cross_calls.append((marker, chip))
        if chip in self.chip_cross_missing:
            return False
        for key, chips in self.chip_cells.items():
            if marker == key or marker.startswith(key) or key.startswith(marker):
                if chip in chips:
                    chips.remove(chip)
                    return True
        return False

    async def dismiss_choice_popup(self) -> None:
        """Закрытие меню выбора (clickOutside): в подмене меню нет — no-op,
        вызовы копятся для пинов."""

        await self._pause(self.action_delay_s)
        self.popup_dismiss_calls += 1
        self.open_chip_cell = None

    async def select_option(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        await self._target_action("select_option", target, value, timeout_ms, hint)
        self.choice_values[self._marker(target)] = value

    async def press_key(self, key: str) -> None:
        await self._pause(self.action_delay_s)
        self.keys_pressed.append(key)

    async def scroll_to(self, x: int, y: int) -> None:
        await self._pause(self.action_delay_s)
        self.scrolls.append((x, y))

    async def scroll_target_to(
        self,
        target: Target,
        x: int,
        y: int,
        timeout_ms: int,
        *,
        hint: str | None = None,
    ) -> None:
        await self._target_action("scroll", target, f"{x},{y}", timeout_ms, hint)

    async def wheel(self, events: Sequence[WheelEvent]) -> None:
        await self._pause(self.action_delay_s)
        self.wheels.append(tuple(events))

    async def targets_present(self, targets: Sequence[Target]) -> bool:
        """Пред-проверка зонда (follow-up V-1): цель присутствует, если маркер
        не числится отсутствующим; проверки копятся для пинов."""

        markers = [self._marker(target) for target in targets]
        self.presence_checks.append(markers)
        return any(not self._target_absent(marker) for marker in markers)

    async def probe_materialize(self, targets: Sequence[Target], max_ms: int) -> bool:
        """Зонд материализации (follow-up V-1): материализуемые цели появляются
        в DOM (последующий перебор их исполняет); прочие отсутствуют как прежде.
        Вызовы записываются с переданным капом — пин прокола конфигурации."""

        markers = [self._marker(target) for target in targets]
        self.materialize_probes.append((markers, max_ms))
        materialized = False
        for marker in markers:
            if marker in self.materializable_targets:
                self.materialized_by_probe.add(marker)
                materialized = True
        return materialized

    async def diagnose_targets(self, targets: Sequence[Target]) -> list[str]:
        """Мгновенный аудит целей (follow-up V-2): вердикт по маркеру —
        «нет в DOM» (missing либо не материализована зондом), «1 совпадение,
        не видим» (hidden_targets), «N совпадений, видимы M» (multi_counts),
        иначе «1 совпадение, видим»; порядок результатов = порядку targets.
        Вызовы копятся для пинов; ожиданий нет по построению."""

        markers = [self._marker(target) for target in targets]
        self.diagnose_calls.append(markers)
        verdicts: list[str] = []
        for marker in markers:
            if self._target_absent(marker):
                verdicts.append("нет в DOM")
            elif marker in self.hidden_targets:
                verdicts.append("1 совпадение, не видим")
            elif marker in self.multi_counts:
                total = self.multi_counts[marker]
                visible = self.multi_visible.get(marker, 0)
                verdicts.append(f"{total} совпадений, видимы {visible}")
            else:
                verdicts.append("1 совпадение, видим")
        return verdicts

    async def drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> None:
        await self._pause(self.action_delay_s)
        self.drags.append((from_x, from_y, to_x, to_y))

    async def arm_dialog(self, accept: bool, value: str | None) -> None:
        await self._pause(self.action_delay_s)
        self.dialog_arms.append((accept, value))
        self._dialog_armed = True

    async def consume_dialog_response(self, timeout_ms: int) -> None:
        await self._pause(self.action_delay_s)
        self.dialog_consumes += 1
        self.dialog_timeouts.append(timeout_ms)
        if not self._dialog_armed:
            raise ActionFailed("ответ нативному диалогу не был вооружён")
        self._dialog_armed = False
        if self.dialog_missing:
            raise ActionFailed("ожидаемый нативный диалог не открылся")

    async def wait_ready(self) -> None:
        self.ready_waits += 1
        await self._pause(self.ready_delay_s)
        if self.fail_ready:
            raise NavigationFailed("страница не загрузилась и не отрисовалась")

    async def _target_action(
        self,
        operation: str,
        target: Target,
        value: str,
        timeout_ms: int,
        hint: str | None = None,
    ) -> None:
        await self._pause(self.action_delay_s)
        marker = self._marker(target)
        self.hint_calls.append((marker, hint))
        if self._target_absent(marker):
            raise TargetNotFound(f"цель {marker} не найдена за {timeout_ms} мс")
        self.actions.append((operation, marker, value, timeout_ms))

    @staticmethod
    def _marker(target: Target) -> str:
        return f"{target.kind.value}:{target.value}"

    def _target_absent(self, marker: str) -> bool:
        """Цель отсутствует в DOM: числится в missing_targets либо ещё не
        материализована зондом (materializable_targets, follow-up V-1)."""

        if marker in self.missing_targets:
            return True
        return marker in self.materializable_targets and (
            marker not in self.materialized_by_probe
        )
