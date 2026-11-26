"""Интерпретатор схемы v1: реплей всех типов шагов (AD-5, AD-6) и анатомия замера (AD-7).

Работает только через узкий интерфейс сессии platform.session.NavigationGateway
(AD-3); Playwright-типов здесь нет (AD-2). navigate исполняется page.goto с
wait-стратегией; непереходный шаг завершается готовностью цели — автоожиданием
действия Playwright с таймаутом шага step_timeout_ms (параметр конструктора;
дефолт — DEFAULT_STEP_TIMEOUT_MS, конфигурируется ключом TOML step_timeout_ms —
единый рычаг ожиданий кандидатов и settle, follow-up D-1/D-2; одна точка
дефолта AD-10, R7, FR-22). После каждого непереходного шага replayer читает
наблюдаемые переходы (факты, накопленные единственным наблюдателем — биндингом
инъекции в observe, AD-5) и при их наличии активирует wait-стратегию на текущем
документе (settle); срыв установки — срыв шага (RunAborted, AD-8). Пост-переходная
фаза после успешного settle дополнительно дожидается затихания сети (follow-up
Q-1): критерий 'networkidle' текущего документа с капом step_idle_wait_ms —
XHR-довозка портала после load-события утихает до старта следующего шага;
истечение капа — не срыв (best-effort), 0 — ожидание выключено. Классификация
transition шага — подсказка записи, сигналом ожидания служит только наблюдение.
Цели перебираются строго в порядке targets[]: первый доступный кандидат
побеждает, «семантические раньше структурных» обеспечивается порядком при записи
(Design Notes истории). Полный срыв таксономии отказов исполнения переводится в
RunAborted с «шаг N (тип)» (AD-8, R8): исчерпание целей (TargetNotFound), срыв
навигации и settle (NavigationFailed) и отказ страницы исполнить операцию
(ActionFailed — элементную или page-уровневую). Исключение — типизированный
StrictAmbiguity («strict mode violation», подкласс ActionFailed): на нём
перебор продолжается со следующего кандидата, а исчерпание даёт RunAborted
с полным перечнем — минимальное авторизованное отступление от R8 (follow-up
D-1/D-2); прочий ActionFailed срывает шаг немедленно. Второе исключение из
фатальности — hover (follow-up D-2(vii)): наведение не мутирует состояние
страницы, поэтому его отказ при реплее исполняется best-effort — полный честный
перебор кандидатов и таймауты сохраняются, но исчерпание целей и прямой
ActionFailed операции наведения не срывают прогон: шаг пропускается, номер
фиксируется в skipped_hover_steps, маршрут продолжается; клик/type/select
остаются fail-fast. SessionError гейта
(инфраструктурный отказ) проходит насквозь,
не маскируясь под срыв шага. Замаскированное значение (MASKED_VALUE) вводится в
поле дословно — это значение-подстановка схемы v1, секретов в сценарии нет по
построению (NFR-6).

Тайминги — обвязка, поведение реплея (обращения к гейту, порядок, отказы) не
меняют. Окно каждого шага раскладывается на интервалы AD-7 правилом среза:
goto и settle — ready_wait, вызовы гейта действия (включая перебор кандидатов)
— action_dispatch, остаток окна — harness_overhead; инвариант суммы структурный.
Между шагами вставляется задержка в пределах бюджета step_delay_ms: сон перед
каждым шагом кроме первого, ни до первого (start_path только что загрузился),
ни после последнего, ни между итерациями. Каждый завершённый шаг тикает
наблюдателя прогресса (FR-19), включая прогревочные итерации; run_iteration
возвращает анатомию итерации значением.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Final

# RunAborted объявлен в core.benchmark (AD-8); импорт «вбок» внутри core сознателен:
# вынос в errors.py исключает цикл импортов между replayer и runner. Контракты
# замера (анатомия AD-7 и наблюдатель FR-19) объявляет тот же пакет — anatomy.
from fbg.core.benchmark.anatomy import IterationTiming, ProgressObserver, StepTiming
from fbg.core.benchmark.errors import RunAborted
from fbg.models.enums import WaitStrategy
from fbg.models.scenario import (
    Coords,
    DragCoords,
    Scenario,
    Step,
    StepType,
    Target,
    TargetKind,
    resolve_url,
)
from fbg.platform.session import (
    ActionFailed,
    NavigationFailed,
    NavigationGateway,
    StrictAmbiguity,
    TargetNotFound,
    _resolve_debug_log,
)

#: Таймаут готовности одного кандидата цели и установки wait-стратегии, мс
#: (FR-22); дефолт параметра step_timeout_ms конструктора — единый рычаг
#: ожиданий шага (AD-10). Конфигурируется ключом TOML step_timeout_ms
#: (follow-up D-1/D-2 — достаточность для тяжёлых страниц портала);
#: калибровка на реальном портале — позже (Design Notes).
DEFAULT_STEP_TIMEOUT_MS: Final = 5000

#: Кап ожидания сетевого покоя после наблюдаемого перехода, мс (follow-up Q-1):
#: после settle реплей дожидается затихания сети ('networkidle' текущего
#: документа) с этим капом — XHR-довозка портала не уводит следующий шаг в
#: недогруженный DOM; истечение капа — не срыв (best-effort), 0 — ожидание
#: выключено, поведение дословно прежнее. Дефолт включён решением владельца
#: (2026-11-23); конфигурируется ключом TOML step_idle_wait_ms; единая точка
#: дефолта (AD-10).
DEFAULT_STEP_IDLE_WAIT_MS: Final = 2000

#: Кап длительности зонда материализации, мс (follow-up V-1, тикет 16): когда у
#: целевого шага (click/hover/select_option) ВСЕ text/css цели отсутствуют в DOM
#: на старте, реплей перед перебором исполняет ограниченный зонд гейта —
#: пошаговую прокрутку внутренних прокручиваемых контейнеров страницы с
#: проверкой появления целей между раундами: Playwright скроллит в видимость
#: только существующие элементы, а лениво материализуемые пункты (виртуализация/
#: lazy-рендер внутреннего контейнера навигации) появляются лишь при прокрутке.
#: Появившаяся цель исполняется штатным перебором дословно прежнего порядка;
#: исчерпание капа (или отсутствие контейнеров) — штатный перебор как прежде.
#: 0 — зонд выключен; конфигурируется ключом TOML materialize_probe_max_ms;
#: единая точка дефолта (AD-10).
DEFAULT_MATERIALIZE_PROBE_MAX_MS: Final = 2000

#: Типы шагов, к которым применяется зонд материализации (follow-up V-1):
#: клик-навигация, наведения, выбор опции. Мутирующий ввод (type), keypress,
#: navigate, scroll и drag зондом не затрагиваются — их семантика прежняя.
_PROBE_STEP_TYPES: Final[frozenset[StepType]] = frozenset(
    {StepType.CLICK, StepType.HOVER, StepType.SELECT_OPTION}
)

#: Виды целей, отсутствие которых активирует зонд (follow-up V-1): killer-цели
#: серии HITL — text и css (включая структурный css-путь). Шаги без text/css
#: целей зондом не охватываются — пред-проверке не по чему судить об отсутствии.
_PROBE_TARGET_KINDS: Final[frozenset[TargetKind]] = frozenset(
    {TargetKind.TEXT, TargetKind.CSS}
)


class Replayer:
    """Исполнитель шагов загруженного сценария в живой сессии.

    Сценарий потребляется как иммутабельный контракт (AD-11): никакой адаптации
    шагов, кроме выбора URL navigate и выбора кандидата из targets[] внутри
    исполнения шага. run_iteration возвращает анатомию итерации (AD-7);
    наблюдатель и межшаговая задержка — опции конструктора, поведение реплея
    они не меняют. Наведение (hover) исполняется best-effort (follow-up
    D-2(vii)): отказ наведения не срывает итерацию — номер шага попадает
    в skipped_hover_steps. После наблюдаемого перехода реплей дополнительно
    дожидается затихания сети с капом step_idle_wait_ms (follow-up Q-1,
    best-effort). Когда у целевого шага click/hover/select_option все text/css
    цели отсутствуют в DOM на старте, перед перебором исполняется ограниченный
    зонд материализации гейта (follow-up V-1): прокрутка внутренних прокручиваемых
    контейнеров страницы с проверкой появления целей; активации копятся в
    materialize_probe_steps — одну добавочную строку stdout печатает cli.
    """

    def __init__(
        self,
        navigation: NavigationGateway,
        origin: str,
        wait_strategy: WaitStrategy,
        *,
        step_delay_ms: int,
        step_timeout_ms: int = DEFAULT_STEP_TIMEOUT_MS,
        step_idle_wait_ms: int = DEFAULT_STEP_IDLE_WAIT_MS,
        materialize_probe_max_ms: int = DEFAULT_MATERIALIZE_PROBE_MAX_MS,
        observer: ProgressObserver | None = None,
    ) -> None:
        self._navigation = navigation
        self._origin = origin.rstrip("/")
        self._wait_strategy = wait_strategy
        self._step_delay_ms = step_delay_ms
        #: Таймаут готовности одного кандидата цели и установки wait-стратегии
        #: (R7, FR-22): единый рычаг всех ожиданий шага; значение приходит из
        #: конфигурации cli (ключ step_timeout_ms, follow-up D-1/D-2).
        self._step_timeout_ms = step_timeout_ms
        #: Кап ожидания сетевого покоя после наблюдаемого перехода (follow-up
        #: Q-1): 0 — ожидание выключено, поведение дословно прежнее; значение
        #: приходит из конфигурации cli (ключ step_idle_wait_ms).
        self._step_idle_wait_ms = step_idle_wait_ms
        #: Кап длительности зонда материализации (follow-up V-1): 0 — зонд
        #: выключен, поведение дословно прежнее; значение приходит из
        #: конфигурации cli (ключ materialize_probe_max_ms).
        self._materialize_probe_max_ms = materialize_probe_max_ms
        self._observer = observer
        #: Завершённые шаги текущей итерации; переживает срыв итерации (AD-9).
        self._completed_steps: list[StepTiming] = []
        #: Номера hover-шагов, пропущенных best-effort (follow-up D-2(vii)):
        #: исчерпание кандидатов или прямой отказ наведения не срывают прогон.
        #: Копится за весь run без сбросов между итерациями — при repeat > 1
        #: номера повторяющихся пропусков входят повторно, честно.
        self._skipped_hover_steps: list[int] = []
        #: Номера шагов, перед перебором которых исполнялся зонд материализации
        #: (follow-up V-1): активацией считается сам запуск зонда — все text/css
        #: цели шага отсутствовали в DOM на старте. Наблюдаемость — одна
        #: добавочная строка stdout cli; копится за весь run без сбросов между
        #: итерациями, как skipped_hover_steps.
        self._materialize_probe_steps: list[int] = []

    @property
    def completed_steps(self) -> tuple[StepTiming, ...]:
        """Завершённые шаги последней начатой итерации; после срыва — частичные
        шаги сорванной итерации, после успешной — пусто (накопитель очищается).
        """

        return tuple(self._completed_steps)

    @property
    def skipped_hover_steps(self) -> tuple[int, ...]:
        """Номера hover-шагов, пропущенных best-effort за весь run (follow-up
        D-2(vii)): наведение не мутирует состояние страницы, поэтому его отказ
        — исчерпание кандидатов или прямой ActionFailed операции — завершает
        шаг обычным порядком без срыва прогона. Накопление без сбросов между
        итерациями: repeat > 1 даёт повторные номера — по одному на каждый
        пропуск в каждой итерации, честно.
        """

        return tuple(self._skipped_hover_steps)

    @property
    def materialize_probe_steps(self) -> tuple[int, ...]:
        """Номера шагов, перед перебором которых исполнялся зонд материализации
        (follow-up V-1): у click/hover/select_option-шага все text/css цели
        отсутствовали в DOM на старте, и гейт исполнил ограниченный зонд —
        прокрутку внутренних контейнеров с проверкой появления целей.
        Активацией считается сам запуск зонда независимо от исхода (появилась
        цель или кап исчерпан) — наблюдаемость γ-диагностики для владельца.
        JSON-контракт отчёта v1 не расширяется: наблюдаемость — добавочная
        строка stdout cli (render_materialize_probes). Накопление без сбросов
        между итерациями — как skipped_hover_steps.
        """

        return tuple(self._materialize_probe_steps)

    def run_iteration(self, scenario: Scenario) -> IterationTiming:
        """Одна итерация реплея: возврат на start_path и исполнение всех шагов подряд.

        Возвращает анатомию итерации (AD-7). Возврат на start_path открывает
        итерацию, его загрузка (ready_wait выбранной стратегии) входит во время
        итерации (FR-13, R7); непереходный шаг, вызвавший наблюдаемый переход,
        дополнительно дожидается установки wait-стратегии (AD-5), затем —
        затихания сети с капом step_idle_wait_ms (follow-up Q-1, best-effort) —
        следующий шаг стартует по установившейся и утихшей странице; без
        наблюдаемого перехода следующий шаг стартует немедленно. Задержка между
        шагами потребляет бюджет step_delay_ms: сон перед каждым шагом кроме
        первого (при бюджете > 0); наблюдатель получает тик после каждого
        завершённого шага (FR-19).
        """

        self._completed_steps = []  # сброс на старте итерации
        start_url = resolve_url(scenario.start_path, self._origin)
        started = time.perf_counter()
        try:
            self._navigation.goto(start_url, self._wait_strategy)
        except NavigationFailed as exc:
            raise RunAborted(f"возврат на start_path {start_url} не удался: {exc}") from exc
        return_start_ms = (time.perf_counter() - started) * 1000.0
        for number, step in enumerate(scenario.steps, start=1):
            if number > 1 and self._step_delay_ms > 0:
                time.sleep(self._step_delay_ms / 1000.0)
            timing = self._execute(step, number)
            self._completed_steps.append(timing)
            if self._observer is not None:
                self._observer.on_step(timing)
        iteration = IterationTiming(
            return_start_ms=return_start_ms,
            steps=tuple(self._completed_steps),
        )
        self._completed_steps = []  # успешная итерация частичных шагов не оставляет
        return iteration

    def _execute(self, step: Step, number: int) -> StepTiming:
        """Диспетчер по типу шага (таксономия AD-6) с разложением окна шага (AD-7).

        Окно — perf_counter вокруг исполнения; внутри окна подзамеры: вызовы
        гейта (включая перебор кандидатов) — action_dispatch, settle
        наблюдаемого перехода — ready_wait, остаток окна (чтение переходов,
        бухгалтерия) — harness_overhead; остаток неотрицателен, инвариант
        суммы — структурный.

        Отказ страницы исполнить операцию прогона (ActionFailed — элементная или
        page-уровневая операция, R8) переводится в RunAborted «шаг N (тип)» для
        всех ветвей диспетчера, кроме HOVER, наравне с
        NavigationFailed/TargetNotFound; он не
        маскируется под TargetNotFound и перебор кандидатов не продолжает —
        типизированный StrictAmbiguity («strict mode violation») сюда не
        доходит: его перебор продолжает _execute_targeted (follow-up D-1/D-2).
        Единственная ветвь-исключение — HOVER: наведение не мутирует состояние
        страницы (follow-up D-2(vii)), поэтому срыв наведения — исчерпание
        кандидатов (RunAborted от перебора) либо прямой ActionFailed операции —
        перехватывается в самой ветви: шаг завершается обычным порядком
        (StepTiming, тик наблюдателя), номер фиксируется в skipped_hover_steps,
        время попыток остаётся в action_dispatch; клик/type/select_OPTION
        остаются fail-fast.
        SessionError гейта проходит насквозь (AD-3).
        """

        window_started = time.perf_counter()
        gateway = self._navigation
        timeout = self._step_timeout_ms
        ready_s = 0.0
        action_s = 0.0
        try:
            if step.type is StepType.NAVIGATE:
                ready_s += self._execute_navigate(step, number)
            elif step.type is StepType.CLICK:
                action_s += _measure_s(
                    lambda: self._execute_targeted(
                        step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.click, t, timeout, hint=hint
                        ),
                    )
                )
            elif step.type is StepType.TYPE:
                value = _require_value(step, number)
                action_s += _measure_s(
                    lambda: self._execute_targeted(
                        step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.enter_text, t, value, timeout, hint=hint
                        ),
                    )
                )
            elif step.type is StepType.SELECT_OPTION:
                value = _require_value(step, number)
                action_s += _measure_s(
                    lambda: self._execute_targeted(
                        step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.select_option, t, value, timeout, hint=hint
                        ),
                    )
                )
            elif step.type is StepType.HOVER:
                # Best-effort наведение (follow-up D-2(vii)): hover не мутирует
                # состояние страницы, поэтому исчерпание кандидатов (RunAborted
                # от перебора) и прямой отказ операции (ActionFailed) не срывают
                # шаг — наведение пропускается, номер фиксируется. Время попыток
                # замеряется вручную и остаётся в action_dispatch; SessionError
                # мимо этой пары исключений — насквозь (AD-3); StrictAmbiguity
                # сюда не доходит — его продолжает сам перебор (2.8).
                hover_started = time.perf_counter()
                try:
                    self._execute_targeted(
                        step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.hover, t, timeout, hint=hint
                        ),
                    )
                except (RunAborted, ActionFailed):
                    self._skipped_hover_steps.append(number)
                action_s += time.perf_counter() - hover_started
            elif step.type is StepType.KEYPRESS:
                key = _require_key(step, number)
                action_s += _measure_s(lambda: gateway.press_key(key))
            elif step.type is StepType.SCROLL:
                coords = _require_point(step, number)
                action_s += _measure_s(lambda: gateway.scroll_to(coords.x, coords.y))
            elif step.type is StepType.DRAG_AND_DROP:
                drag = _require_drag_coords(step, number)
                action_s += _measure_s(
                    lambda: gateway.drag(drag.from_x, drag.from_y, drag.to_x, drag.to_y)
                )
            else:  # не встречается: типы закрыты перечислением; защита от тихого пропуска
                raise RunAborted(f"шаг {number}: тип '{step.type.value}' пока не исполним")
        except ActionFailed as exc:
            raise RunAborted(
                f"шаг {number} ({step.type.value}): {exc}{_targets_note(step)}"
            ) from exc
        if step.type is not StepType.NAVIGATE:
            ready_s += self._settle_after_observed_transition(number)
        window_s = time.perf_counter() - window_started
        return StepTiming(
            step_number=number,
            step_type=step.type,
            ready_wait_ms=ready_s * 1000.0,
            action_dispatch_ms=action_s * 1000.0,
            harness_overhead_ms=(window_s - ready_s - action_s) * 1000.0,
        )

    def _execute_navigate(self, step: Step, number: int) -> float:
        """navigate-шаг: goto с wait-стратегией; навигационное ожидание страницы
        целиком — ready_wait (правило среза AD-7). Возвращает длительность goto
        в секундах.
        """

        if step.value is None:  # не встречается после строгой валидации; защита типов
            raise RunAborted(f"шаг {number}: navigate без адреса")
        url = resolve_url(step.value, self._origin)
        started = time.perf_counter()
        try:
            self._navigation.goto(url, self._wait_strategy)
        except NavigationFailed as exc:
            raise RunAborted(f"шаг {number} (navigate {url}): {exc}") from exc
        return time.perf_counter() - started

    def _settle_after_observed_transition(self, number: int) -> float:
        """Пост-шаговое ожидание по наблюдению (R7, AD-5).

        Факты переходов накоплены единственным наблюдателем — биндингом инъекции
        (AD-5); классификация transition шага на решение не влияет. Нет
        наблюдаемых переходов — следующий шаг не задерживается (возврат 0.0).
        Наблюдались — активируется выбранная wait-стратегия на текущем документе;
        таймаут — общий со шагами step_timeout_ms (единый рычаг ожиданий,
        follow-up D-1/D-2). Срыв установки (страница не достигла критерия за
        таймаут) — срыв шага (AD-8); SessionError гейта проходит насквозь.
        После установившейся страницы реплей дополнительно дожидается затихания
        сети с капом step_idle_wait_ms (follow-up Q-1): покой раньше капа —
        следующий шаг стартует немедленно, истечение капа — не срыв (False
        гейта — «покоя нет», шаг завершается обычным порядком), кап 0 —
        ожидание выключено дословно. Возвращает суммарную длительность установки
        и покоя в секундах — попадает в ready_wait шага (правило среза AD-7);
        чтение переходов остаётся в остатке окна (harness_overhead).
        """

        if self._navigation.consume_transitions() <= 0:
            return 0.0
        started = time.perf_counter()
        try:
            self._navigation.settle(self._wait_strategy, self._step_timeout_ms)
        except NavigationFailed as exc:
            raise RunAborted(
                f"шаг {number}: страница не установилась после перехода: {exc}"
            ) from exc
        if self._step_idle_wait_ms > 0:
            # Покой не достигнут за кап — False гейта, не отказ: шаг завершается
            # обычным порядком (best-effort, follow-up Q-1); SessionError гейта
            # проходит насквозь немаскированным (AD-3).
            self._navigation.wait_network_idle(self._step_idle_wait_ms)
        return time.perf_counter() - started

    def _execute_targeted(
        self, step: Step, number: int, perform: Callable[[Target, str | None], None]
    ) -> None:
        """Перебор целей строго в порядке массива (порядок записи = приоритет).

        Перед циклом — зонд материализации (follow-up V-1): когда у целевого
        шага click/hover/select_option ВСЕ text/css цели отсутствуют в DOM на
        старте, гейт исполняет ограниченный зонд (пошаговая прокрутка внутренних
        прокручиваемых контейнеров с проверкой появления целей, дедлайн
        materialize_probe_max_ms); появившаяся цель исполняется штатным перебором
        дословно прежнего порядка. Цели есть, кап 0, шаг иного типа или text/css
        целей нет — зонд не запускается вовсе, поведение дословно прежнее.

        Каждому кандидату в диспатч передаётся структурный якорь шага (follow-up
        V-3) — последний kind=css кандидат, чьё value является цепочкой (« > »):
        гейт использует его как подсказку разрешения при кратных видимых клонах;
        у шага без цепочного css-кандидата кандидаты диспетчируются дословно
        прежним вызовом (совместимость с подменами прежней сигнатуры). Якорь не
        исполняется сам и в перебор нового кандидата не добавляет.

        Не найденный за таймаут кандидат уступает следующему; StrictAmbiguity
        («strict mode violation» — типизированный подкласс ActionFailed,
        авторизованное отступление от R8 follow-up тикета D-1/D-2) перебор тоже
        продолжает: неоднозначный локатор не срывает шаг, если жив более
        поздний кандидат. Исчерпание списка — срыв шага с перечнем проверенных
        кандидатов (AD-8, FR-22), к которому добавляется мгновенный хвост-аудит
        целей (follow-up V-2): счётчик совпадений и видимость каждого кандидата
        делают класс отказа диагностируемым из отчёта; следом — документ, в
        котором аудит исполнен (регрессия HITL ИФТ 2026-11-25: после полного
        перехода цели отсутствовали, а документ оставался неизвестным). Прочий ActionFailed
        (отказ исполнения вне таймаута готовности) перебор не продолжает и под
        TargetNotFound не маскируется — всплывает в _execute для перевода в
        RunAborted «шаг N» (R8). Для hover-шагов исход иного рода обрабатывает
        вызывающий: его перехват превращает срыв наведения в best-effort пропуск
        без abort'а (follow-up D-2(vii)). Время вызова целиком, включая перебор
        кандидатов и время зонда, — action_dispatch (подзамер делает вызывающий
        _execute).
        """

        self._materialize_probe(step, number)
        hint = _chain_hint(step)
        document = _document_note(self._navigation)
        _resolve_debug_log(
            f"шаг {number} ({step.type.value}): якорь шага="
            + (repr(hint) if hint is not None else "нет")
            + (f"; документ={document!r}" if document else "")
        )
        tried: list[str] = []
        for target in step.targets:
            try:
                perform(target, hint)
                _resolve_debug_log(
                    f"шаг {number}: кандидат {target.kind.value}={target.value!r} ИСПОЛНЕН"
                )
                return
            except (TargetNotFound, StrictAmbiguity) as exc:
                _resolve_debug_log(
                    f"шаг {number}: кандидат {target.kind.value}={target.value!r} "
                    f"отклонён ({type(exc).__name__})"
                )
                tried.append(f"{target.kind.value}={target.value!r}")
        if tried:
            raise RunAborted(
                f"шаг {number} ({step.type.value}): цель не найдена; "
                f"проверены кандидаты: {', '.join(tried)}"
                f"{_exhaustion_diagnostics(self._navigation, step.targets)}"
            )
        raise RunAborted(f"шаг {number} ({step.type.value}): цель не найдена (кандидаты не заданы)")

    def _materialize_probe(self, step: Step, number: int) -> None:
        """Пред-проверка и зонд материализации перед перебором (follow-up V-1).

        Запускается только для click/hover/select_option и только когда ВСЕ
        text/css цели шага отсутствуют в DOM (мгновенная пред-проверка count()
        гейта, без ожидания): цель есть — зонд не запускается вовсе, шаг, stdout
        и wall дословно прежние (пред-проверка стоит миллисекунды); цели
        отсутствуют — гейт исполняет ограниченный зонд в пределах капа
        materialize_probe_max_ms (0 — зонд выключен полностью, пред-проверка не
        вызывается). Активация фиксируется номером шага независимо от исхода
        зонда; после зонда штатный цикл перебора идёт дословно прежним.
        Navigate/scroll/type и шаги без text/css целей зондом не затрагиваются;
        время зонда попадает в action_dispatch_ms шага (вызов внутри замера
        перебора — принцип честности затрат 2.13/2.14).
        """

        if self._materialize_probe_max_ms <= 0:
            return
        if step.type not in _PROBE_STEP_TYPES:
            return
        probe_targets = [t for t in step.targets if t.kind in _PROBE_TARGET_KINDS]
        if not probe_targets:
            return
        if self._navigation.targets_present(probe_targets):
            return  # цели уже в DOM — прокрутка не запускается вовсе
        # Выход зонда — по ЛЮБОЙ цели шага (frozen V-1): семантический кандидат
        # (test-id/label), присутствовавший с самого начала или появившийся при
        # прокрутке, завершает зонд немедленно; штатный перебор исполнит его первым.
        self._navigation.probe_materialize(step.targets, self._materialize_probe_max_ms)
        self._materialize_probe_steps.append(number)


def _dispatch_candidate(
    call: Callable[..., None], target: Target, *args: object, hint: str | None
) -> None:
    """Вызов элементной операции гейта для одного кандидата перебора (follow-up
    V-3): вычисленный структурный якорь передаётся ключевым словом hint; без
    якоря вызов дословно прежнего вида — подмены гейта с прежней сигнатурой
    (пины перебора 2.8–2.17 без правок) принимают вызовы как прежде."""

    if hint is None:
        call(target, *args)
    else:
        call(target, *args, hint=hint)


def _chain_hint(step: Step) -> str | None:
    """Структурный якорь шага (follow-up V-3): последний кандидат kind=css,
    чьё value является цепочкой (« > ») — замыкающий позиционный css-путь
    записи, самый глубокий структурный след. Классовые css без цепочки якорем
    не служат; цепочных css-кандидатов нет — None (диспатч дословно прежний)."""

    for target in reversed(step.targets):
        if target.kind is TargetKind.CSS and " > " in target.value:
            return target.value
    return None


def _targets_note(step: Step) -> str:
    """Перечень кандидатов шага в сообщении о срыве исполнения (диагностика).

    ActionFailed называет только отказавшую цель; для анализа неоднозначных
    локаторов живых порталов (strict mode violation — дубликаты текста и общие
    классы) в причине виден полный упорядоченный targets[] шага — те же пары
    kind=value, что печатает перебор при исчерпании. Шаги без целей (keypress,
    scroll, drag, navigate) дополнения не получают.
    """

    if not step.targets:
        return ""
    listed = ", ".join(f"{target.kind.value}={target.value!r}" for target in step.targets)
    return f"; кандидаты шага: {listed}"


def _document_note(gateway: NavigationGateway) -> str:
    """Полный URL текущего документа живой сессии — утино (AD-3): метод
    current_url есть только у BrowserSession, подмены гейта его не несут и
    прежних дополнений не видят. Отказ чтения или порченый тип — пустая строка:
    добавка диагностическая, реальную поломку вскроют сами вердикты и перебор
    (регрессия HITL ИФТ 2026-11-25: после полного перехода шага 22 отчёт
    показывал лишь «нет в DOM» — документ, в котором исчерпание произошло,
    оставался неизвестным)."""

    reader = getattr(gateway, "current_url", None)
    if not callable(reader):
        return ""
    try:
        url: object = reader()
    except Exception:
        return ""
    return url if isinstance(url, str) and url else ""


def _exhaustion_diagnostics(gateway: NavigationGateway, targets: Sequence[Target]) -> str:
    """Хвост-аудит исчерпания кандидатов (follow-up V-2): мгновенная диагностика
    каждой цели гейта — счётчик совпадений и видимость без единого ожидания,
    добавленная к reason ПОСЛЕ перечня кандидатов (прецедент суффикса
    _targets_note 2.8). Класс отказа становится видимым из отчёта: «нет в DOM» /
    «есть, но невидим» / «неоднозначен»; следом — документ, в котором аудит
    исполнен (_document_note, утино: у живой сессии URL есть, у подмен нет —
    прежние пины дословны). Отказ диагностики целиком (гейт
    недоступен) или расхождение числа вердиктов — хвост опускается: прежний
    префикс reason сохраняется дословно, abort не маскируется; шаги без целей
    дополнения не получают.
    """

    if not targets:
        return ""
    try:
        verdicts = gateway.diagnose_targets(targets)
    except Exception:
        return ""  # аудит добавочный: прежний текст abort важнее вердиктов
    if len(verdicts) != len(targets):
        return ""
    listed = "; ".join(
        f"{target.kind.value}={target.value!r}: {verdict}"
        for target, verdict in zip(targets, verdicts, strict=True)
    )
    document = _document_note(gateway)
    return f"; диагностика: {listed}" + (f"; документ: {document}" if document else "")


def _measure_s(call: Callable[[], None]) -> float:
    """Секунды работы вызова — подзамер внутри окна шага (AD-7)."""

    started = time.perf_counter()
    call()
    return time.perf_counter() - started


def _require_value(step: Step, number: int) -> str:
    if step.value is None:  # не встречается после строгой валидации; защита типов
        raise RunAborted(f"шаг {number}: тип '{step.type.value}' без value")
    return step.value


def _require_key(step: Step, number: int) -> str:
    if step.key is None:  # не встречается после строгой валидации; защита типов
        raise RunAborted(f"шаг {number}: keypress без key")
    return step.key


def _require_point(step: Step, number: int) -> Coords:
    if not isinstance(step.coords, Coords):  # защита типов после строгой валидации
        raise RunAborted(f"шаг {number}: scroll без coords {{x, y}}")
    return step.coords


def _require_drag_coords(step: Step, number: int) -> DragCoords:
    if not isinstance(step.coords, DragCoords):  # защита типов после строгой валидации
        raise RunAborted(f"шаг {number}: drag_and_drop без coords {{from_x, from_y, to_x, to_y}}")
    return step.coords
