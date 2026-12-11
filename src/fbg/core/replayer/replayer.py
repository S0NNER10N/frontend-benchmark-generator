"""Интерпретатор схем v1–v6: реплей шагов и анатомия замера.

Работает только через узкий интерфейс сессии platform.session.NavigationGateway
(AD-3); Playwright-типов здесь нет (AD-2). navigate исполняет переход с единым
ожиданием полной загрузки и отрисовки страницы. После каждого другого шага то же
ожидание выполняется явно; у подряд идущих scroll-шагов оно общее после серии.
Готовность цели
действия ограничена step_timeout_ms; полная готовность страницы — отдельными 60 с.
Цели перебираются строго в порядке targets[]: первый доступный кандидат
побеждает, «семантические раньше структурных» обеспечивается порядком при записи
(Design Notes истории). Полный срыв таксономии отказов исполнения переводится в
RunAborted с «шаг N (тип)» (AD-8, R8): исчерпание целей (TargetNotFound), срыв
навигации и готовности (NavigationFailed) и отказ страницы исполнить операцию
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
остаются fail-fast, кроме исчерпания целей ephemeral Vue-Toastification: такой
клик пропускается, поскольку уведомление могло уже исчезнуть или быть закрытым
предыдущим шагом. SessionError гейта
(инфраструктурный отказ) проходит насквозь,
не маскируясь под срыв шага. Замаскированное значение (MASKED_VALUE) вводится в
поле дословно — это значение-подстановка схемы v1, секретов в сценарии нет по
построению (NFR-6).

Первая итерация runner может использовать уже открытый точный start_url без
повторной загрузки (reuse_current_start); последующие итерации всегда выполняют
возврат на start_path.

Тайминги — обвязка, поведение реплея (обращения к гейту, порядок, отказы) не
меняют. Окно каждого шага раскладывается на интервалы AD-7 правилом среза:
goto и ожидание отрисовки — ready_wait, вызовы гейта действия (включая перебор кандидатов)
— action_dispatch, остаток окна — harness_overhead; инвариант суммы структурный.
Между шагами вставляется задержка в пределах бюджета step_delay_ms: сон перед
каждым шагом кроме первого, ни до первого (start_path только что загрузился),
ни после последнего, ни между итерациями. Каждый завершённый шаг тикает
наблюдателя прогресса (FR-19), включая прогревочные итерации; run_iteration
возвращает анатомию итерации значением.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Final

# RunAborted объявлен в core.benchmark (AD-8); импорт «вбок» внутри core сознателен:
# вынос в errors.py исключает цикл импортов между replayer и runner. Контракты
# замера (анатомия AD-7 и наблюдатель FR-19) объявляет тот же пакет — anatomy.
from fbg.core.benchmark.anatomy import IterationTiming, ProgressObserver, StepTiming
from fbg.core.benchmark.errors import RunAborted
from fbg.models.scenario import (
    Coords,
    DragCoords,
    Editor,
    Scenario,
    Step,
    StepType,
    Target,
    TargetKind,
    ValueChange,
    WheelCoords,
    resolve_url,
    select_history_value,
)
from fbg.platform.session import (
    ActionFailed,
    NavigationFailed,
    NavigationGateway,
    StrictAmbiguity,
    TargetNotFound,
    _resolve_debug_log,
)

#: Таймаут готовности одного кандидата цели действия, мс
#: (FR-22); дефолт параметра step_timeout_ms конструктора — единый рычаг
#: ожиданий шага (AD-10). Конфигурируется ключом TOML step_timeout_ms
#: (follow-up D-1/D-2 — достаточность для тяжёлых страниц портала);
#: калибровка на реальном портале — позже (Design Notes).
DEFAULT_STEP_TIMEOUT_MS: Final = 5000
_EDITOR_READ_TIMEOUT_MS: Final = 250

#: Кап длительности зонда материализации, мс (follow-up V-1, тикет 16): когда у
#: целевого шага (click/hover/select_option) все не-позиционные text/css цели
#: отсутствуют в DOM на старте (цепочный css-кандидат — чистая позиция в
#: таблице/списке — блокировку зонда не даёт, правка 2026-12-11), реплей перед
#: перебором исполняет ограниченный зонд гейта —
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
    {StepType.CLICK, StepType.DOUBLE_CLICK, StepType.HOVER, StepType.SELECT_OPTION}
)

#: Виды целей, отсутствие которых активирует зонд (follow-up V-1): killer-цели
#: серии HITL — text и css (включая структурный css-путь). Цепочный css-кандидат
#: (чистая позиция) в гварде запуска не участвует (правка 2026-12-11): его
#: присутствие не глушит зонд. Шаги без text/css целей зондом не охватываются —
#: пред-проверке не по чему судить об отсутствии.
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
    в skipped_hover_steps. Перед следующим шагом реплей ждёт полной готовности;
    подряд идущие scroll-шаги разделяют одно ожидание после всей серии.
    Когда у целевого шага click/hover/select_option все не-позиционные text/css
    цели отсутствуют в DOM на старте (цепочный css-кандидат блокировку зонда
    не даёт — правка 2026-12-11), перед перебором исполняется ограниченный
    зонд материализации гейта (follow-up V-1): прокрутка внутренних прокручиваемых
    контейнеров страницы с проверкой появления целей; активации копятся в
    materialize_probe_steps — одну добавочную строку stdout печатает cli.
    """

    def __init__(
        self,
        navigation: NavigationGateway,
        origin: str,
        *,
        step_delay_ms: int,
        step_timeout_ms: int = DEFAULT_STEP_TIMEOUT_MS,
        materialize_probe_max_ms: int = DEFAULT_MATERIALIZE_PROBE_MAX_MS,
        observer: ProgressObserver | None = None,
    ) -> None:
        self._navigation = navigation
        self._origin = origin.rstrip("/")
        self._step_delay_ms = step_delay_ms
        #: Таймаут готовности одного кандидата цели действия
        #: (R7, FR-22): значение приходит из
        #: конфигурации cli (ключ step_timeout_ms, follow-up D-1/D-2).
        self._step_timeout_ms = step_timeout_ms
        #: Кап длительности зонда материализации (follow-up V-1): 0 — зонд
        #: выключен, поведение дословно прежнее; значение приходит из
        #: конфигурации cli (ключ materialize_probe_max_ms).
        self._materialize_probe_max_ms = materialize_probe_max_ms
        self._observer = observer
        #: Завершённые шаги текущей итерации; переживает срыв итерации (AD-9).
        self._completed_steps: list[StepTiming] = []
        self._return_start_ms = 0.0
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
        self._text_aliases: dict[str, tuple[str, ...]] = {}
        self._editors: dict[str, Editor] = {}
        self._editor_cursors: dict[str, int] = {}

    @property
    def completed_steps(self) -> tuple[StepTiming, ...]:
        """Завершённые шаги последней начатой итерации; после срыва — частичные
        шаги сорванной итерации, после успешной — пусто (накопитель очищается).
        """

        return tuple(self._completed_steps)

    @property
    def return_start_ms(self) -> float:
        """Завершённый возврат на start_path последней начатой итерации, мс."""

        return self._return_start_ms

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

    async def run_iteration(
        self, scenario: Scenario, *, reuse_current_start: bool = False
    ) -> IterationTiming:
        """Одна итерация реплея: возврат на start_path и исполнение всех шагов подряд.

        Возвращает анатомию итерации (AD-7). Возврат на start_path открывает
        итерацию, его загрузка и готовность входят во время
        итерации (FR-13, R7). В первой итерации прогона runner разрешает
        reuse_current_start: если ручной вход уже оставил браузер на точном
        start_url, повторная загрузка пропускается; последующие итерации всегда
        возвращаются на start_path. Уже открытая стартовая страница и результат
        каждого действия проходят единое ожидание загрузки и стабильной отрисовки.
        Задержка между
        шагами потребляет бюджет step_delay_ms: сон перед каждым шагом кроме
        первого (при бюджете > 0); наблюдатель получает тик после каждого
        завершённого шага (FR-19).
        """

        self._completed_steps = []  # сброс на старте итерации
        self._return_start_ms = 0.0
        self._text_aliases = _text_aliases(scenario.steps)
        self._editors = {editor.id: editor for editor in scenario.editors}
        start_url = resolve_url(scenario.start_path, self._origin)
        started = time.perf_counter()
        current_url = _document_note(self._navigation) if reuse_current_start else ""
        try:
            if current_url != start_url:
                await self._navigation.goto(start_url)
            else:
                await self._navigation.wait_ready()
        except (NavigationFailed, ActionFailed) as exc:
            raise RunAborted(f"возврат на start_path {start_url} не удался: {exc}") from exc
        return_start_ms = (time.perf_counter() - started) * 1000.0
        self._return_start_ms = return_start_ms
        for number, step in enumerate(scenario.steps, start=1):
            previous = scenario.steps[number - 2] if number > 1 else None
            continuous_scroll = (
                previous is not None
                and previous.type is StepType.SCROLL
                and step.type is StepType.SCROLL
            )
            if number > 1 and self._step_delay_ms > 0 and not continuous_scroll:
                await asyncio.sleep(self._step_delay_ms / 1000.0)
            next_step = scenario.steps[number] if number < len(scenario.steps) else None
            if step.type is StepType.DIALOG and (
                previous is None or previous.type is StepType.DIALOG
            ):
                raise RunAborted(f"шаг {number} (dialog): нет действия-триггера")
            dialog_response = (
                _dialog_response(next_step, number + 1)
                if next_step is not None and next_step.type is StepType.DIALOG
                else None
            )
            wait_after = not (
                next_step is not None
                and step.type is StepType.SCROLL
                and next_step.type is StepType.SCROLL
            )
            wait_after = wait_after and dialog_response is None
            readiness_baseline = (
                _scroll_group_duration_ms(scenario.steps, number)
                if wait_after and step.type is StepType.SCROLL
                else step.duration_ms if wait_after else None
            )
            timing = await self._execute(
                step,
                number,
                wait_after=wait_after,
                readiness_baseline_ms=readiness_baseline,
                dialog_response=dialog_response,
            )
            self._completed_steps.append(timing)
            if self._observer is not None:
                self._observer.on_step(timing)
        iteration = IterationTiming(
            return_start_ms=return_start_ms,
            steps=tuple(self._completed_steps),
        )
        self._completed_steps = []  # успешная итерация частичных шагов не оставляет
        return iteration

    async def _execute(
        self,
        step: Step,
        number: int,
        *,
        wait_after: bool = True,
        readiness_baseline_ms: float | None = None,
        dialog_response: tuple[bool, str | None] | None = None,
    ) -> StepTiming:
        """Диспетчер по типу шага (таксономия AD-6) с разложением окна шага (AD-7).

        Окно — perf_counter вокруг исполнения; внутри окна подзамеры: вызовы
        гейта (включая перебор кандидатов) — action_dispatch, ожидание полной
        готовности страницы — ready_wait, остаток окна — harness_overhead;
        остаток неотрицателен, инвариант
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
            if dialog_response is not None:
                accept, prompt_value = dialog_response
                action_s += await _measure_s(
                    lambda: gateway.arm_dialog(accept, prompt_value)
                )
            if step.type is StepType.NAVIGATE:
                ready_s += await self._execute_navigate(step, number)
            elif step.type is StepType.CLICK:
                editor = self._editors.get(step.editor) if step.editor is not None else None
                choice = None
                if editor is not None and step.value is not None:
                    choice_started = time.perf_counter()
                    choice = await self._next_choice(step, editor)
                    action_s += time.perf_counter() - choice_started
                choice_step = choice[0] if choice is not None else step
                # Ожидания семантической сверки структурного победителя
                # (регрессия меню ДЗО 2026-12-03): записанные text-значения
                # шага, какими видели элемент при записи.
                expected_texts = tuple(
                    target.value
                    for target in choice_step.targets
                    if target.kind is TargetKind.TEXT
                )
                click_started = time.perf_counter()
                try:
                    await self._execute_targeted(
                        choice_step,
                        number,
                        lambda t, hint: _dispatch_choice(
                            gateway.click,
                            t,
                            timeout,
                            choice=choice is not None,
                            hint=hint,
                            expect_texts=expected_texts or None,
                        ),
                        hint_override=_chain_hint(step),
                    )
                except RunAborted:
                    if not _is_toast_click(step):
                        raise
                    _resolve_debug_log(f"шаг {number}: ephemeral toast отсутствует — пропуск")
                finally:
                    action_s += time.perf_counter() - click_started
                if choice is not None and choice_step.editor is not None:
                    self._editor_cursors[choice_step.editor] = choice[1]
            elif step.type is StepType.DOUBLE_CLICK:
                action_s += await _measure_s(
                    lambda: self._execute_targeted(
                        step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.double_click, t, timeout, hint=hint
                        ),
                    )
                )
            elif step.type is StepType.DIALOG:
                _dialog_response(step, number)
            elif step.type is StepType.TYPE:
                value = _require_value(step, number)
                action_s += await _measure_s(
                    lambda: self._execute_targeted(
                        step,
                        number,
                        lambda t, hint: self._execute_type(
                            step, t, hint, value, timeout
                        ),
                    )
                )
            elif step.type is StepType.SELECT_OPTION:
                value = _require_value(step, number)
                editor = self._editors.get(step.editor) if step.editor is not None else None
                selected = (
                    await self._next_select_value(step, editor)
                    if editor is not None
                    else (value, None)
                )
                select_step = replace(step, value=selected[0])
                action_s += await _measure_s(
                    lambda: self._execute_targeted(
                        select_step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.select_option, t, selected[0], timeout, hint=hint
                        ),
                    )
                )
                if editor is not None and selected[1] is not None:
                    self._editor_cursors[editor.id] = selected[1]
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
                    await self._execute_targeted(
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
                action_s += await _measure_s(lambda: gateway.press_key(key))
            elif step.type is StepType.SCROLL:
                coords = _require_scroll_coords(step, number)
                if isinstance(coords, WheelCoords):
                    action_s += await _measure_s(lambda: gateway.wheel(coords.events))
                elif step.targets:
                    action_s += await _measure_s(
                        lambda: self._execute_targeted(
                            step,
                            number,
                            lambda t, hint: _dispatch_candidate(
                                gateway.scroll_target_to,
                                t,
                                coords.x,
                                coords.y,
                                timeout,
                                hint=hint,
                            ),
                        )
                    )
                else:
                    action_s += await _measure_s(
                        lambda: gateway.scroll_to(coords.x, coords.y)
                    )
            elif step.type is StepType.DRAG_AND_DROP:
                drag = _require_drag_coords(step, number)
                action_s += await _measure_s(
                    lambda: gateway.drag(drag.from_x, drag.from_y, drag.to_x, drag.to_y)
                )
            else:  # не встречается: типы закрыты перечислением; защита от тихого пропуска
                raise RunAborted(f"шаг {number}: тип '{step.type.value}' пока не исполним")
            if dialog_response is not None:
                action_s += await _measure_s(
                    lambda: gateway.consume_dialog_response(timeout)
                )
            if step.type is not StepType.NAVIGATE and wait_after:
                ready_s += await self._wait_after_action(number)
        except ActionFailed as exc:
            raise RunAborted(
                f"шаг {number} ({step.type.value}): {exc}{_targets_note(step)}"
            ) from exc
        window_s = time.perf_counter() - window_started
        duration_ms = window_s * 1000.0
        ready_ms = ready_s * 1000.0
        return StepTiming(
            step_number=number,
            step_type=step.type,
            ready_wait_ms=ready_ms,
            action_dispatch_ms=action_s * 1000.0,
            harness_overhead_ms=(window_s - ready_s - action_s) * 1000.0,
            recorded_duration_ms=step.duration_ms,
            duration_delta_ms=(
                duration_ms - step.duration_ms if step.duration_ms is not None else None
            ),
            page_overrun_ms=(
                max(0.0, ready_ms - readiness_baseline_ms)
                if readiness_baseline_ms is not None
                else 0.0
            ),
        )

    async def _execute_navigate(self, step: Step, number: int) -> float:
        """navigate-шаг: переход и полная готовность страницы целиком —
        ready_wait (правило среза AD-7). Возвращает длительность goto
        в секундах.
        """

        if step.value is None:  # не встречается после строгой валидации; защита типов
            raise RunAborted(f"шаг {number}: navigate без адреса")
        url = resolve_url(step.value, self._origin)
        started = time.perf_counter()
        try:
            await self._navigation.goto(url)
        except NavigationFailed as exc:
            raise RunAborted(f"шаг {number} (navigate {url}): {exc}") from exc
        return time.perf_counter() - started

    async def _wait_after_action(self, number: int) -> float:
        """Ждёт полной отрисовки после любого действия, включая работу без history."""

        started = time.perf_counter()
        try:
            await self._navigation.wait_ready()
        except NavigationFailed as exc:
            raise RunAborted(
                f"шаг {number}: страница не загрузилась и не отрисовалась: {exc}"
            ) from exc
        return time.perf_counter() - started

    async def _read_editor_value(
        self, editor: Editor, hint: str | None
    ) -> str | None:
        if not editor.targets:
            return None
        try:
            raw = await _dispatch_read(
                self._navigation.read_value,
                editor.targets[0],
                _EDITOR_READ_TIMEOUT_MS,
                hint=hint,
            )
        except (TargetNotFound, StrictAmbiguity):
            return None
        return raw if isinstance(raw, str) else None

    async def _next_select_value(
        self, step: Step, editor: Editor
    ) -> tuple[str, int]:
        current = await self._read_editor_value(
            replace(editor, targets=step.targets), _chain_hint(step)
        )
        selected, cursor = select_history_value(
            editor.history, current, self._editor_cursors.get(editor.id)
        )
        _resolve_debug_log(
            f"select editor={editor.id}: текущее={current!r}, выбрано={selected!r}"
        )
        return selected, cursor

    async def _next_choice(self, step: Step, editor: Editor) -> tuple[Step, int]:
        boolean = step.before_value in {"true", "false"} and step.value in {"true", "false"}
        state_targets = step.targets if boolean else editor.targets
        current = await self._read_editor_value(
            replace(editor, targets=state_targets), _chain_hint(step)
        )
        selected, cursor = select_history_value(
            editor.history, current, self._editor_cursors.get(editor.id)
        )
        legacy_single = (
            step.before_value is None
            and len(editor.history) == 1
            and editor.history[0].before == editor.history[0].after
        )
        if boolean or legacy_single:
            return replace(step, value=selected), cursor
        preferred = [Target(TargetKind.TEXT, selected), Target(TargetKind.LABEL, selected)]
        original = (
            step.targets
            if step.value == selected
            or any(
                target.kind in {TargetKind.TEXT, TargetKind.LABEL}
                and target.value == selected
                for target in step.targets
            )
            else ()
        )
        targets = tuple(preferred + [target for target in original if target not in preferred])
        return replace(step, targets=targets, value=selected), cursor

    async def _execute_type(
        self,
        step: Step,
        target: Target,
        hint: str | None,
        value: str,
        timeout_ms: int,
    ) -> None:
        editor = self._editors.get(step.editor) if step.editor is not None else None
        if editor is None:
            await _dispatch_type(
                self._navigation.enter_text,
                target,
                value,
                timeout_ms,
                step.before_value,
                None,
                None,
                hint,
            )
            return
        cursor = await _dispatch_type(
            self._navigation.enter_text,
            target,
            value,
            timeout_ms,
            None,
            editor.history,
            self._editor_cursors.get(editor.id),
            hint,
        )
        if cursor is not None:
            self._editor_cursors[editor.id] = cursor

    async def _execute_targeted(
        self,
        step: Step,
        number: int,
        perform: Callable[[Target, str | None], Awaitable[None]],
        *,
        hint_override: str | None = None,
    ) -> None:
        """Перебор целей строго в порядке массива (порядок записи = приоритет).

        Перед циклом — зонд материализации (follow-up V-1): когда у целевого
        шага click/hover/select_option все не-позиционные text/css цели
        отсутствуют в DOM на старте (цепочный css-кандидат — чистая позиция —
        блокировку не даёт, правка 2026-12-11), гейт исполняет ограниченный
        зонд (пошаговая прокрутка внутренних прокручиваемых контейнеров с
        проверкой появления целей, дедлайн materialize_probe_max_ms);
        появившаяся цель исполняется штатным перебором дословно прежнего
        порядка. Цели есть, кап 0, шаг иного типа или text/css целей нет —
        зонд не запускается вовсе, поведение дословно прежнее.

        Каждому кандидату в диспатч передаётся структурный якорь шага (follow-up
        V-3) — последний kind=css кандидат, чьё value является цепочкой (« > »):
        гейт использует его как подсказку разрешения при кратных видимых клонах;
        у шага без цепочного css-кандидата кандидаты диспетчируются дословно
        прежним вызовом (совместимость с подменами прежней сигнатуры). Якорь не
        исполняется сам и в перебор нового кандидата не добавляет. При выборе
        другого значения hint_override сохраняет popup-якорь исходного choice-шага,
        даже если его структурный target больше не участвует в переборе.

        Не найденный за таймаут кандидат уступает следующему; StrictAmbiguity
        («strict mode violation» — типизированный подкласс ActionFailed,
        авторизованное отступление от R8 follow-up тикета D-1/D-2) перебор тоже
        продолжает: неоднозначный локатор не срывает шаг, если жив более
        поздний кандидат. Исполнение css-кандидата после TargetNotFound
        семантической цели того же шага помечается в диагножурнале строкой
        «возможна подмена сущности» (правка 2026-12-11): позиция вместо имени
        может вести к чужой сущности; отчёт (report_version 2) не меняется.
        Исчерпание списка — срыв шага с перечнем проверенных
        кандидатов (AD-8, FR-22), к которому добавляется мгновенный хвост-аудит
        целей (follow-up V-2): счётчик совпадений и видимость каждого кандидата
        делают класс отказа диагностируемым из отчёта; следом — состояние страницы и документ, в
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

        targets = (
            step.targets
            if step.type is StepType.CLICK and step.editor is not None
            else _with_text_aliases(
                step.targets, self._text_aliases, tuple(self._editors.values())
            )
        )
        if step.type is StepType.DOUBLE_CLICK and any(
            ".cell_editable" in target.value for target in targets
        ):
            exact = next(
                (
                    target
                    for target in reversed(targets)
                    if target.kind is TargetKind.CSS and " > " in target.value
                ),
                None,
            )
            if exact is not None:
                targets = (exact, *(target for target in targets if target != exact))
        if _is_toast_click(step) and not await self._navigation.targets_present(targets):
            _resolve_debug_log(f"шаг {number}: ephemeral toast отсутствует — пропуск без зонда")
            return
        await self._materialize_probe(step, number, targets)
        hint = _chain_hint(step) if hint_override is None else hint_override
        document = _document_note(self._navigation)
        _resolve_debug_log(
            f"шаг {number} ({step.type.value}): якорь шага="
            + (repr(hint) if hint is not None else "нет")
            + (f"; документ={document!r}" if document else "")
        )
        tried: list[str] = []
        failure_states: list[str] = []
        semantic_missed = False
        for target in targets:
            try:
                await perform(target, hint)
                if semantic_missed and target.kind is TargetKind.CSS:
                    # Правка 2026-12-11: css-кандидат (позиция) исполняется
                    # вместо провалившейся семантической цели (имя) — метка
                    # возможной подмены сущности в диагножурнал, отчёт не трогаем.
                    _resolve_debug_log(
                        f"шаг {number}: возможна подмена сущности — семантическая "
                        f"цель шага не найдена, вместо неё исполнен кандидат "
                        f"{target.kind.value}={target.value!r}"
                    )
                _resolve_debug_log(
                    f"шаг {number}: кандидат {target.kind.value}={target.value!r} ИСПОЛНЕН"
                )
                return
            except (TargetNotFound, StrictAmbiguity) as exc:
                if isinstance(exc, TargetNotFound) and target.kind is not TargetKind.CSS:
                    semantic_missed = True
                _resolve_debug_log(
                    f"шаг {number}: кандидат {target.kind.value}={target.value!r} "
                    f"отклонён ({type(exc).__name__})"
                )
                tried.append(f"{target.kind.value}={target.value!r}")
                state = str(exc).partition("; состояние:")[2].strip()
                if state:
                    failure_states.append(f"{target.kind.value}={target.value!r}: {state}")
        if tried:
            diagnostics = await _exhaustion_diagnostics(self._navigation, targets)
            if failure_states:
                diagnostics += "; состояния целей: " + "; ".join(failure_states)
            _resolve_debug_log(f"шаг {number}: цели исчерпаны{diagnostics}")
            raise RunAborted(
                f"шаг {number} ({step.type.value}): цель не найдена; "
                f"проверены кандидаты: {', '.join(tried)}"
                f"{diagnostics}"
            )
        raise RunAborted(f"шаг {number} ({step.type.value}): цель не найдена (кандидаты не заданы)")

    async def _materialize_probe(
        self, step: Step, number: int, targets: Sequence[Target] | None = None
    ) -> None:
        """Пред-проверка и зонд материализации перед перебором (follow-up V-1).

        Запускается только для click/hover/select_option и только когда все
        не-позиционные text/css цели шага отсутствуют в DOM (мгновенная
        пред-проверка count() гейта, без ожидания): цепочный css-кандидат —
        чистая позиция в таблице/списке — блокировку зонда не даёт (правка
        2026-12-11, регрессия ИФТ: позиционный кандидат-present глушил зонд,
        пока целевая строка не материализовалась); если у шага нет иных text/css
        целей, гвард судит по всем text/css — механика прежняя. Цель есть —
        зонд не запускается вовсе, шаг, stdout и wall дословно прежние
        (пред-проверка стоит миллисекунды); цели отсутствуют — гейт исполняет
        ограниченный зонд в пределах капа materialize_probe_max_ms (0 — зонд
        выключен полностью, пред-проверка не вызывается). Активация фиксируется
        номером шага независимо от исхода зонда; после зонда штатный цикл
        перебора идёт дословно прежним.
        Navigate/scroll/type и шаги без text/css целей зондом не затрагиваются;
        время зонда попадает в action_dispatch_ms шага (вызов внутри замера
        перебора — принцип честности затрат 2.13/2.14).
        """

        if self._materialize_probe_max_ms <= 0:
            return
        if step.type not in _PROBE_STEP_TYPES:
            return
        targets = step.targets if targets is None else targets
        probe_targets = [t for t in targets if t.kind in _PROBE_TARGET_KINDS]
        if not probe_targets:
            return
        gate_targets = [
            t
            for t in probe_targets
            if not (t.kind is TargetKind.CSS and " > " in t.value)
        ]
        if not gate_targets:
            gate_targets = probe_targets  # только позиционные цели — гвард прежний
        if await self._navigation.targets_present(gate_targets):
            return  # цели уже в DOM — прокрутка не запускается вовсе
        # Выход зонда — по ЛЮБОЙ цели шага (frozen V-1): семантический кандидат
        # (test-id/label), присутствовавший с самого начала или появившийся при
        # прокрутке, завершает зонд немедленно; штатный перебор исполнит его первым.
        await self._navigation.probe_materialize(targets, self._materialize_probe_max_ms)
        self._materialize_probe_steps.append(number)


async def _dispatch_candidate(
    call: Callable[..., Awaitable[object]],
    target: Target,
    *args: object,
    hint: str | None,
) -> None:
    """Вызов элементной операции гейта для одного кандидата перебора (follow-up
    V-3): вычисленный структурный якорь передаётся ключевым словом hint; без
    якоря вызов дословно прежнего вида — подмены гейта с прежней сигнатурой
    (пины перебора 2.8–2.17 без правок) принимают вызовы как прежде."""

    if hint is None:
        await call(target, *args)
    else:
        await call(target, *args, hint=hint)


async def _dispatch_choice(
    call: Callable[..., Awaitable[object]],
    target: Target,
    timeout_ms: int,
    *,
    choice: bool,
    hint: str | None,
    expect_texts: Sequence[str] | None = None,
) -> None:
    if not choice:
        # Обычный клик с записанным текстом шага (шаг 9 сценария — не choice):
        # гейт получает те же ожидания, что и на choice-пути. Форма вызова
        # повторяет _dispatch_candidate: без якоря вызов минимальный — подмены
        # гейта старых пинов (клик из двух аргументов) живы; ожидания передаются
        # только непустые.
        if expect_texts and hint is None:
            await call(target, timeout_ms, expect_texts=expect_texts)
            return
        if expect_texts:
            await call(target, timeout_ms, hint=hint, expect_texts=expect_texts)
            return
        await _dispatch_candidate(call, target, timeout_ms, hint=hint)
        return
    if expect_texts:
        # Семантическая сверка структурного победителя (регрессия меню ДЗО
        # 2026-12-03): text-значения шага передаются гейту только когда есть;
        # подмены гейта прежней сигнатуры без текстов не затронуты.
        await call(target, timeout_ms, hint=hint, choice=True, expect_texts=expect_texts)
        return
    await call(target, timeout_ms, hint=hint, choice=True)


async def _dispatch_read(
    call: Callable[..., Awaitable[object]],
    target: Target,
    timeout_ms: int,
    hint: str | None,
) -> object:
    if hint is None:
        return await call(target, timeout_ms)
    return await call(target, timeout_ms, hint=hint)


async def _dispatch_type(
    call: Callable[..., Awaitable[int | None]],
    target: Target,
    value: str,
    timeout_ms: int,
    before_value: str | None,
    editor_history: Sequence[ValueChange] | None,
    editor_cursor: int | None,
    hint: str | None,
) -> int | None:
    if editor_history is not None:
        return await call(
            target,
            value,
            timeout_ms,
            editor_history=editor_history,
            editor_cursor=editor_cursor,
            hint=hint,
        )
    if before_value is None:
        await _dispatch_candidate(call, target, value, timeout_ms, hint=hint)
        return None
    return await call(target, value, timeout_ms, before_value=before_value, hint=hint)


def _text_aliases(steps: Sequence[Step]) -> dict[str, tuple[str, ...]]:
    aliases: dict[str, list[str]] = {}
    for step in steps:
        if step.type is not StepType.TYPE or step.before_value is None or step.value is None:
            continue
        before = step.before_value
        after = step.value
        if before and after and before != after:
            for current, other in ((before, after), (after, before)):
                values = aliases.setdefault(current, [])
                if other not in values:
                    values.append(other)
    return {value: tuple(others) for value, others in aliases.items()}


def _with_text_aliases(
    targets: Sequence[Target],
    aliases: dict[str, tuple[str, ...]],
    editors: Sequence[Editor] = (),
) -> tuple[Target, ...]:
    expanded: list[Target] = []
    for target in targets:
        expanded.append(target)
        if target.kind is not TargetKind.TEXT:
            continue
        matching = [
            editor
            for editor in editors
            if any(
                target.value in {change.before, change.after}
                for change in editor.history
            )
        ]
        if len(matching) > 1:
            continue
        values = (
            tuple(
                value
                for change in matching[0].history
                for value in (change.before, change.after)
            )
            if matching
            else aliases.get(target.value, ())
        )
        for value in values:
            if value and value != target.value:
                expanded.append(Target(kind=TargetKind.TEXT, value=value))
    return tuple(expanded)


def _chain_hint(step: Step) -> str | None:
    """Структурный якорь шага (follow-up V-3): последний кандидат kind=css,
    чьё value является цепочкой (« > ») — замыкающий позиционный css-путь
    записи, самый глубокий структурный след. Классовые css без цепочки якорем
    не служат; цепочных css-кандидатов нет — None (диспатч дословно прежний)."""

    for target in reversed(step.targets):
        if target.kind is TargetKind.CSS and " > " in target.value:
            return target.value
    return None


def _is_toast_click(step: Step) -> bool:
    return step.type is StepType.CLICK and any(
        "Vue-Toastification__" in target.value for target in step.targets
    )


def _targets_note(step: Step) -> str:
    """Перечень кандидатов шага в сообщении о срыве исполнения (диагностика).

    ActionFailed называет только отказавшую цель; для анализа неоднозначных
    локаторов живых порталов (strict mode violation — дубликаты текста и общие
    классы) в причине виден полный упорядоченный targets[] шага — те же пары
    kind=value, что печатает перебор при исчерпании. Шаги без целей (keypress,
    оконный scroll, drag, navigate) дополнения не получают.
    """

    if not step.targets or isinstance(step.coords, WheelCoords):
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


async def _page_state_note(gateway: NavigationGateway) -> str:
    reader = getattr(gateway, "diagnose_page", None)
    if not callable(reader):
        return ""
    try:
        state: object = await reader()
    except Exception:
        return ""
    return state if isinstance(state, str) and state else ""


async def _exhaustion_diagnostics(
    gateway: NavigationGateway, targets: Sequence[Target]
) -> str:
    """Хвост-аудит исчерпания кандидатов (follow-up V-2): мгновенная диагностика
    каждой цели гейта — счётчик совпадений и видимость без единого ожидания,
    добавленная к reason ПОСЛЕ перечня кандидатов (прецедент суффикса
    _targets_note 2.8). Класс отказа становится видимым из отчёта: «нет в DOM» /
    «есть, но невидим» / «неоднозначен»; следом — состояние страницы и документ, в котором аудит
    исполнен (_document_note, утино: у живой сессии URL есть, у подмен нет —
    прежние пины дословны). Отказ диагностики целиком (гейт
    недоступен) или расхождение числа вердиктов — хвост опускается: прежний
    префикс reason сохраняется дословно, abort не маскируется; шаги без целей
    дополнения не получают.
    """

    if not targets:
        return ""
    try:
        verdicts = await gateway.diagnose_targets(targets)
    except Exception:
        return ""  # аудит добавочный: прежний текст abort важнее вердиктов
    if len(verdicts) != len(targets):
        return ""
    listed = "; ".join(
        f"{target.kind.value}={target.value!r}: {verdict}"
        for target, verdict in zip(targets, verdicts, strict=True)
    )
    page_state = await _page_state_note(gateway)
    document = _document_note(gateway)
    return (
        f"; диагностика: {listed}"
        + (f"; состояние страницы: {page_state}" if page_state else "")
        + (f"; документ: {document}" if document else "")
    )


async def _measure_s(call: Callable[[], Awaitable[object]]) -> float:
    """Секунды работы корутины вызова — подзамер внутри окна шага (AD-7)."""

    started = time.perf_counter()
    await call()
    return time.perf_counter() - started


def _require_value(step: Step, number: int) -> str:
    if step.value is None:  # не встречается после строгой валидации; защита типов
        raise RunAborted(f"шаг {number}: тип '{step.type.value}' без value")
    return step.value


def _dialog_response(step: Step, number: int) -> tuple[bool, str | None]:
    key = _require_key(step, number)
    if key not in {"Enter", "Escape"}:
        raise RunAborted(f"шаг {number} (dialog): key должен быть Enter или Escape")
    return key == "Enter", step.value


def _require_key(step: Step, number: int) -> str:
    if step.key is None:  # не встречается после строгой валидации; защита типов
        raise RunAborted(f"шаг {number}: {step.type.value} без key")
    return step.key


def _scroll_group_duration_ms(steps: Sequence[Step], count: int) -> float | None:
    duration_ms = 0.0
    for step in reversed(steps[:count]):
        if step.type is not StepType.SCROLL:
            break
        if step.duration_ms is None:
            return None
        duration_ms += step.duration_ms
    return duration_ms


def _require_scroll_coords(step: Step, number: int) -> Coords | WheelCoords:
    if not isinstance(step.coords, (Coords, WheelCoords)):
        raise RunAborted(f"шаг {number}: scroll без coords {{x, y}} или {{events}}")
    return step.coords


def _require_drag_coords(step: Step, number: int) -> DragCoords:
    if not isinstance(step.coords, DragCoords):  # защита типов после строгой валидации
        raise RunAborted(f"шаг {number}: drag_and_drop без coords {{from_x, from_y, to_x, to_y}}")
    return step.coords
