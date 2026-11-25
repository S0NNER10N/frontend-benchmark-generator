"""Общие подмены платформенной грани: страница и узкий интерфейс сессии."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from fbg.models.enums import WaitStrategy
from fbg.models.scenario import Target
from fbg.platform.injection import RECORD_BINDING_NAME, SPA_BINDING_NAME
from fbg.platform.session import NavigationFailed, SessionError, TargetNotFound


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
        if self.description in self._page.timeout_descriptions:
            raise PlaywrightTimeoutError(f"имитация таймаута готовности: {self.description}")
        custom_message = self._page.error_messages.get(self.description)
        if custom_message is not None:
            raise RuntimeError(custom_message)
        if self.description in self._page.error_descriptions:
            raise RuntimeError(f"имитация отказа браузера: {self.description}")
        self._page.actions.append((operation, self._action_label, value, timeout))

    def click(self, *, timeout: float) -> None:
        self._perform("click", "", timeout)

    def hover(self, *, timeout: float) -> None:
        self._perform("hover", "", timeout)

    def fill(self, value: str, *, timeout: float) -> None:
        self._perform("fill", value, timeout)

    def select_option(self, value: str, *, timeout: float) -> None:
        self._perform("select_option", value, timeout)

    def count(self) -> int:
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

    def is_visible(self) -> bool:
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

    def chain(self) -> list[str] | None:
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

    def evaluate(
        self, script: str, arg: object = None, *, timeout: float | None = None
    ) -> object:
        """Живая грань Playwright умеет evaluate; подмена отвечает маркером
        «метка контейнера» из ``container_label_descriptions`` — механика
        пропуска контейнерных label-целей при реплее (HITL IFT 2026-11-25).
        Скрипт и аргумент не разбираются: маркер задаёт описание локатора."""

        return self.description in self._page.container_label_descriptions


class FakeKeyboard:
    """Грань клавиатуры: нажатия записываются."""

    def __init__(self, page: FakePortalPage) -> None:
        self._page = page

    def press(self, key: str) -> None:
        self._page.keys_pressed.append(key)


class FakeMouse:
    """Грань мыши: последовательность координатных событий записывается."""

    def __init__(self, page: FakePortalPage) -> None:
        self._page = page

    def move(self, x: float, y: float) -> None:
        self._page.mouse_events.append(("move", x, y))

    def down(self) -> None:
        self._page.mouse_events.append(("down", 0.0, 0.0))

    def up(self) -> None:
        self._page.mouse_events.append(("up", 0.0, 0.0))


class FakeDialog:
    """Нативный диалог страницы (грань playwright Dialog): тип и dismiss."""

    def __init__(self, method: str) -> None:
        self.type = method
        self.dismiss_calls = 0

    def dismiss(self) -> None:
        self.dismiss_calls += 1


class FakeDownload:
    """Скачивание, начатое страницей; URL записи не читается принципиально (NFR-6)."""


class FakePopupPage:
    """Новая вкладка/окно контекста; немедленное закрытие отслеживается."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakePortalContext:
    """Подмена грани контекста страницы: подписки на события уровня контекста
    (новые страницы записи, OQ-3/R8); симуляция доставки сохранённым обработчикам."""

    def __init__(self) -> None:
        #: Имена событий контекста в порядке подписки; обработчики по имени.
        self.event_handlers: dict[str, list[Callable[..., object]]] = {}

    def on(self, event: str, f: Callable[..., None]) -> None:
        self.event_handlers.setdefault(event, []).append(f)


class FakePortalPage:
    """Подмена минимальной грани страницы: переходы, скрипты и действия прогона."""

    def __init__(self) -> None:
        self.visited: list[tuple[str, str]] = []
        self.init_scripts: list[str] = []
        self.fail_urls: tuple[str, ...] = ()
        self.actions: list[tuple[str, str, str, float]] = []
        self.keys_pressed: list[str] = []
        self.mouse_events: list[tuple[str, float, float]] = []
        self.evaluations: list[tuple[str, object]] = []
        #: Вызовы wait_for_load_state (settle наблюдаемого перехода).
        self.load_waits: list[tuple[str, float]] = []
        #: Состояния загрузки, для которых ожидание кончается отказом браузера.
        self.fail_load_wait_states: frozenset[str] = frozenset()
        #: Состояния загрузки, для которых ожидание кончается таймаутом
        #: Playwright (пин «TimeoutError → False» в session.wait_network_idle).
        self.timeout_load_wait_states: frozenset[str] = frozenset()
        #: Имена зарегистрированных биндингов в порядке регистрации.
        self.bindings: list[str] = []
        self.binding_callbacks: dict[str, Callable[..., None]] = {}
        #: Подписки на события страницы (диалог/скачивание записи):
        #: имена в порядке подписки, обработчики по имени события.
        self.event_handlers: dict[str, list[Callable[..., object]]] = {}
        #: Контекст страницы — подписки уровня контекста (новые страницы записи).
        self.context = FakePortalContext()
        #: Счётчик SPA-переходов страницы (как window.__fbgSpaCount в скрипте observe).
        self.spa_count: int = 0
        #: Путь текущего документа (как location.pathname у живой страницы):
        #: читается аксессором session.current_path().
        self.location_path: str = "/index.html"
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

    def goto(self, url: str, *, wait_until: str) -> object:
        if url in self.fail_urls:
            raise RuntimeError(f"имитация сбоя загрузки страницы: {url}")
        self.visited.append((url, wait_until))
        return None

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def expose_binding(self, name: str, callback: Callable[..., None]) -> None:
        self.bindings.append(name)
        self.binding_callbacks[name] = callback

    def on(self, event: str, f: Callable[..., None]) -> None:
        """Подписка на событие страницы: имя копится, обработчик сохраняется."""

        self.event_handlers.setdefault(event, []).append(f)

    def _emit_page_event(self, event: str, payload: object) -> None:
        """Доставка события сохранённым обработчикам страницы (как emit playwright)."""

        for handler in self.event_handlers.get(event, []):
            handler(payload)

    def simulate_dialog(self, method: str = "alert") -> FakeDialog:
        """Нативный диалог страницы: сохранённые обработчики получают объект
        диалога (тип + dismiss); возвращённый объект позволяет проверить,
        закрыт ли диалог."""

        dialog = FakeDialog(method)
        self._emit_page_event("dialog", dialog)
        return dialog

    def simulate_download(self) -> FakeDownload:
        """Скачивание, начатое страницей: событие download без действий."""

        download = FakeDownload()
        self._emit_page_event("download", download)
        return download

    def simulate_context_page(self) -> FakePopupPage:
        """Вторая вкладка/окно, открытая в контексте (ссылкой target=_blank или
        пользователем): событие 'page' уровня контекста; возвращённый объект
        позволяет проверить немедленное закрытие."""

        new_page = FakePopupPage()
        for handler in self.context.event_handlers.get("page", []):
            handler(new_page)
        return new_page

    def wait_for_load_state(self, state: str, timeout: float) -> None:
        if state in self.fail_load_wait_states:
            raise RuntimeError(f"имитация недостижимости состояния загрузки: {state}")
        if state in self.timeout_load_wait_states:
            raise PlaywrightTimeoutError(
                f"имитация таймаута состояния загрузки: {state}"
            )
        self.load_waits.append((state, timeout))

    def simulate_spa_transition(self) -> None:
        """Имитация наблюдаемого SPA-перехода: страница инкрементирует счётчик
        и доставляет переход зарегистрированным биндингом (как скрипт observe)."""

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

    def evaluate(self, script: str, arg: object = None) -> object:
        if "window.scrollX" in script:
            return list(self.scroll_position)
        if "location.pathname" in script:
            return self.location_path
        self.evaluations.append((script, arg))
        return None


class FakeGateway:
    """Подмена узкого интерфейса сессии для тестов реплея (сигнатура NavigationGateway).

    Проверяет, что navigate-адреса указывают на существующие локальные HTML-файлы
    во временном каталоге (реплей против локального HTML в tmp); стратегия ожидания
    записывается строковым значением. Действия над целями записываются; цели из
    ``missing_targets`` отвергаются TargetNotFound (симуляция отсутствия элементов).
    Наблюдение переходов (AD-5): ``pending_transitions`` раздаётся consume_transitions
    порциями по одному чтению (чтение обнуляет), settle записывается, ``fail_settle``
    имитирует недостижимость стратегии (управляемый таймаут). Ожидание сетевого
    покоя (follow-up Q-1): wait_network_idle по умолчанию мгновенный успех, вызовы
    и капы записываются; ``network_idle_reached=False`` — истечение капа (False —
    нормальный исход), ``fail_network_idle`` — SessionError насквозь (AD-3).
    Искусственные задержки
    ``goto_delay_s``/``action_delay_s``/``settle_delay_s``/``network_idle_delay_s``
    (реальный sleep в подменных
    методах) дают управляемую атрибуцию интервалов AD-7; по умолчанию нули.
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
        #: Наблюдаемые переходы, ещё не потреблённые реплеем.
        self.pending_transitions: int = 0
        #: Числа переходов, отданные consume_transitions (по одному на чтение).
        self.consumed: list[int] = []
        #: Вызовы settle: (стратегия, таймаут, мс).
        self.settles: list[tuple[WaitStrategy, int]] = []
        #: Имитация недостижимости стратегии в settle.
        self.fail_settle: bool = False
        #: Задержка каждого goto (загрузка страницы — ready_wait, AD-7).
        self.goto_delay_s: float = 0.0
        #: Задержка каждого гейт-вызова действия (включая перебор кандидатов —
        #: action_dispatch, AD-7).
        self.action_delay_s: float = 0.0
        #: Задержка установки wait-стратегии в settle (ready_wait, AD-7).
        self.settle_delay_s: float = 0.0
        #: Вызовы wait_network_idle: значения капа в порядке вызовов (Q-1).
        self.network_idles: list[int] = []
        #: Возвращаемое значение wait_network_idle: False имитирует истечение
        #: капа — «покоя нет» за отведённое окно (нормальный исход, не отказ).
        self.network_idle_reached: bool = True
        #: Имитация инфраструктурного отказа гейта при ожидании покоя (AD-3 —
        #: SessionError проходит насквозь, шаг не завершается).
        self.fail_network_idle: bool = False
        #: Задержка ожидания покоя в wait_network_idle (ready_wait, Q-1/AD-7).
        self.network_idle_delay_s: float = 0.0
        #: Журнал hint-проброса (follow-up V-3): (маркер цели, структурный якорь
        #: шага | None) на каждый вызов элементного метода — включая попытки
        #: отсутствующих целей (каждая попытка перебора); None — шаг без
        #: цепочного css-кандидата, вызов дословно прежнего вида.
        self.hint_calls: list[tuple[str, str | None]] = []

    def _pause(self, seconds: float) -> None:
        """Реальная пауза для управляемой атрибуции таймингов; 0 — мгновенно."""

        if seconds > 0:
            time.sleep(seconds)

    def goto(self, url: str, wait_until: WaitStrategy) -> None:
        self._pause(self.goto_delay_s)
        if url in self.fail_urls:
            raise NavigationFailed(f"нет локальной страницы: {url}")
        if url.startswith("file://"):
            target = Path(url.removeprefix("file://"))
            assert target.is_file(), f"реплей должен вести на существующий файл: {url}"
        self.visited.append((url, wait_until.value))

    def click(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        self._target_action("click", target, "", timeout_ms, hint)

    def hover(self, target: Target, timeout_ms: int, *, hint: str | None = None) -> None:
        self._target_action("hover", target, "", timeout_ms, hint)

    def enter_text(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        self._target_action("type", target, value, timeout_ms, hint)

    def select_option(
        self, target: Target, value: str, timeout_ms: int, *, hint: str | None = None
    ) -> None:
        self._target_action("select_option", target, value, timeout_ms, hint)

    def press_key(self, key: str) -> None:
        self._pause(self.action_delay_s)
        self.keys_pressed.append(key)

    def scroll_to(self, x: int, y: int) -> None:
        self._pause(self.action_delay_s)
        self.scrolls.append((x, y))

    def targets_present(self, targets: Sequence[Target]) -> bool:
        """Пред-проверка зонда (follow-up V-1): цель присутствует, если маркер
        не числится отсутствующим; проверки копятся для пинов."""

        markers = [self._marker(target) for target in targets]
        self.presence_checks.append(markers)
        return any(not self._target_absent(marker) for marker in markers)

    def probe_materialize(self, targets: Sequence[Target], max_ms: int) -> bool:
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

    def diagnose_targets(self, targets: Sequence[Target]) -> list[str]:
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

    def drag(self, from_x: int, from_y: int, to_x: int, to_y: int) -> None:
        self._pause(self.action_delay_s)
        self.drags.append((from_x, from_y, to_x, to_y))

    def consume_transitions(self) -> int:
        count = self.pending_transitions
        self.pending_transitions = 0
        self.consumed.append(count)
        return count

    def settle(self, strategy: WaitStrategy, timeout_ms: int) -> None:
        self._pause(self.settle_delay_s)
        if self.fail_settle:
            raise NavigationFailed(
                f"страница не достигла '{strategy.value}' за {timeout_ms} мс"
            )
        self.settles.append((strategy, timeout_ms))

    def wait_network_idle(self, timeout_ms: int) -> bool:
        """Ожидание сетевого покоя (follow-up Q-1): мгновенный успех по умолчанию;
        истечение капа — ``network_idle_reached=False`` (нормальный исход, шаг
        обычным порядком); инфраструктурный отказ — ``fail_network_idle``
        (SessionError насквозь, AD-3)."""

        self._pause(self.network_idle_delay_s)
        if self.fail_network_idle:
            raise SessionError("имитация отказа гейта при ожидании сетевого покоя")
        self.network_idles.append(timeout_ms)
        return self.network_idle_reached

    def _target_action(
        self,
        operation: str,
        target: Target,
        value: str,
        timeout_ms: int,
        hint: str | None = None,
    ) -> None:
        self._pause(self.action_delay_s)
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
