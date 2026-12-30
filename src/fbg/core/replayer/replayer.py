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
from dataclasses import dataclass, replace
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
    _states_match,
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
    chain_passes_data_context,
)

#: Таймаут готовности одного кандидата цели действия, мс
#: (FR-22); дефолт параметра step_timeout_ms конструктора — единый рычаг
#: ожиданий шага (AD-10). Конфигурируется ключом TOML step_timeout_ms
#: (follow-up D-1/D-2 — достаточность для тяжёлых страниц портала);
#: калибровка на реальном портале — позже (Design Notes).
DEFAULT_STEP_TIMEOUT_MS: Final = 5000
_EDITOR_READ_TIMEOUT_MS: Final = 250


@dataclass(frozen=True)
class _ChoicePlan:
    """План исполнения CLICK-шага редактора, вычисленный ``_next_choice``."""

    step: Step
    selected: str | tuple[str, ...]
    cursor: int
    current: str | tuple[str, ...] | None
    use_chip_set: bool = False
    boolean: bool = False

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
        #: идентификаторы мульти-ячеек текущего сценария (модель наборов, 2.26):
        #: их состояние цепочка просит набором чипов, строкой или пустотой, и
        #: любое состояние исполняется точечно. Ставится в начале run_iteration.
        self._chip_editors: set[str] = set()
        #: идентификаторы редакторов со списком выбора (не-boolean CLICK и
        #: чиповые): только для них распознаются жесты открытия/закрытия списка,
        #: чтобы текстовые ячейки и булевы чекбоксы не делали лишних чтений DOM.
        self._popup_editors: set[str] = set()
        #: направление обхода цепочки значений текущей итерации (2.26/AC4):
        #: False — чётная итерация откатывает к записанному «до», True — нечётная
        #: ставит записанное «после». Ставится в начале run_iteration.
        self._chain_forward: bool = False
        #: модель цепочки текст-поля по реплееру (колонка «Имя»): записанный
        #: жест между вводами (двойной клик по телу ячейки) переоткрывает
        #: редактор с закоммиченным значением и отбрасывает незакоммиченный
        #: ввод — промежуточные чтения поля врут. Редактор в словаре — его
        #: первый ввод этой итерации прошёл через живое чтение и вернул
        #: курсор, следующие вводы шагают позиционно от курсора без чтения;
        #: значение — последнее модельное, для строки диагностики. Сбрасывается
        #: в начале run_iteration; CLICK-шаг редактора модель инвалидирует.
        self._text_chain_state: dict[str, str] = {}
        #: состояние ячейки, прочитанное до записанного жеста открытия списка
        #: (прогон #9): при открытом списке дисплей ячейки скрыт и чтение
        #: отдаёт '', поэтому первое чтение редактора в итерации берётся из
        #: кэша, а не из живого чтения при открытом списке.
        self._cached_current: dict[str, str | tuple[str, ...] | None] = {}
        #: Словарь чипов чиповых редакторов (все before/after их истории):
        #: чип чтения вне словаря своего редактора — мусор от чужого клика или
        #: подмена ячейки. Ставится в начале run_iteration.
        self._chip_vocabulary: dict[str, frozenset[str]] = {}
        #: Владельцы наборов чипов (≥2), прочитанных за итерацию: один набор у
        #: двух редакторов — обе цепочки, вероятно, читают одну физическую
        #: ячейку (позиционный дрейф). Сбрасывается в начале run_iteration.
        self._multi_state_owner: dict[frozenset[str], str] = {}
        #: Номера шагов с пропущенным тостом Vue-Toastification; копится между
        #: итерациями до сводного предупреждения в конце успешной итерации —
        #: номера шагов сами указывают итерацию.
        self._skipped_toast_steps: list[int] = []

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
        self,
        scenario: Scenario,
        *,
        reuse_current_start: bool = False,
        iteration: int = 0,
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
        self._chain_forward = iteration % 2 == 1
        self._text_aliases = _text_aliases(scenario.steps)
        self._editors = _editors_for_replay(scenario)
        self._chip_editors = _chip_editor_ids(scenario)
        self._popup_editors = _choice_popup_editor_ids(scenario, self._chip_editors)
        popup_editors = {
            editor_id: editor
            for editor_id, editor in self._editors.items()
            if editor_id in self._popup_editors
        }
        boolean_editor_ids = _boolean_editor_ids(scenario, self._chip_editors)
        boolean_editors = {
            editor_id: editor
            for editor_id, editor in self._editors.items()
            if editor_id in boolean_editor_ids
        }
        self._cached_current.clear()
        # Курсор цепочки — состояние одной итерации: следующая итерация начинается
        # с края истории, иначе откат и разрешения ничьих читают курсор предыдущей.
        self._editor_cursors.clear()
        # Модель текст-поля — тоже состояние одной итерации: первый ввод
        # следующей итерации снова доверяет чтению поля (2026-12-30).
        self._text_chain_state.clear()
        self._multi_state_owner.clear()
        self._chip_vocabulary = {
            editor.id: frozenset().union(
                *(
                    _chip_set(state)
                    for change in editor.history
                    for state in (change.before, change.after)
                )
            )
            for editor in self._editors.values()
        }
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
            boolean_control_editor = _boolean_cell_control_editor(
                step, boolean_editors
            )
            if boolean_control_editor is not None:
                _resolve_debug_log(
                    f"шаг {number}: editor={boolean_control_editor} — непривязанный "
                    f"{step.type.value} по контролу чекбокса ячейки, состояние "
                    "задаёт цепочка, пропускаю"
                )
                continue
            gesture_editor = _popup_gesture_editor(step, popup_editors)
            if gesture_editor is not None and gesture_editor in self._chip_editors:
                _resolve_debug_log(
                    f"шаг {number}: editor={gesture_editor} — жест списка чиповой "
                    "ячейки, состояние задаёт цепочка, пропускаю"
                )
                continue
            if (
                not self._chain_forward
                and step.editor is None
                and step.type is StepType.CLICK
                and not step.value
                and any(
                    target.kind is TargetKind.CSS
                    and _MULTI_CELL_BODY_MARKER in target.value
                    for target in step.targets
                )
            ):
                # Прогон #8: в обратной итерации центр этого клика попадал в
                # чип и снимал его, а цепочка, прочитав опустевшую ячейку,
                # возвращала чип обратно — набор расходился с записанным.
                # Жест записи значения не несёт: состояние даёт цепочка.
                _resolve_debug_log(
                    f"шаг {number}: обратная итерация — клик по телу "
                    f"мульти-ячейки без редактора пропускаю"
                )
                continue
            stale_cache_keys = set(self._cached_current)
            fresh_cached: str | None = None
            if gesture_editor is not None and not _popup_close_click(step):
                gesture_editor_obj = self._editors[gesture_editor]
                gesture_current = await self._read_editor_value(
                    gesture_editor_obj, None
                )
                self._cached_current[gesture_editor] = gesture_current
                fresh_cached = gesture_editor
                _resolve_debug_log(
                    f"шаг {number}: жест открытия списка — состояние ячейки "
                    f"прочитано до открытия"
                )
                if _chain_needs_closed_popup(
                    gesture_editor_obj,
                    gesture_current,
                    self._editor_cursors.get(gesture_editor),
                    self._chain_forward,
                    gesture_editor in self._chip_editors,
                ):
                    # Стирание и снятие чипов кликают по крестику, а при
                    # открытом списке чипы ячейки из DOM исчезают (прогон 11):
                    # список открывать нельзя, состояние даёт цепочка.
                    _resolve_debug_log(
                        f"шаг {number}: editor={gesture_editor} — цепочке нужен "
                        "закрытый список, жест открытия пропускаю"
                    )
                    for key in stale_cache_keys:
                        if key != fresh_cached:
                            self._cached_current.pop(key, None)
                    continue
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
                next_step=next_step,
            )
            # Кэш предчтения живёт ровно один шаг: если следующий шаг после
            # жеста открытия его не потребил, сбрасываем, чтобы более поздний
            # шаг не получил устаревшее значение.
            for key in stale_cache_keys:
                if key != fresh_cached:
                    self._cached_current.pop(key, None)
            self._completed_steps.append(timing)
            if self._observer is not None:
                self._observer.on_step(timing)
        if self._skipped_toast_steps:
            _resolve_debug_log(
                f"ВНИМАНИЕ: итерация {iteration}: тостов Vue-Toastification "
                f"не появилось: {len(self._skipped_toast_steps)} "
                f"(шаги {self._skipped_toast_steps}) — если среди них "
                "сохранение, изменения могли не примениться на сервере"
            )
            self._skipped_toast_steps = []
        result = IterationTiming(
            return_start_ms=return_start_ms,
            steps=tuple(self._completed_steps),
        )
        self._completed_steps = []  # успешная итерация частичных шагов не оставляет
        return result

    async def _execute(
        self,
        step: Step,
        number: int,
        *,
        wait_after: bool = True,
        readiness_baseline_ms: float | None = None,
        dialog_response: tuple[bool, str | None] | None = None,
        next_step: Step | None = None,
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
                choice: _ChoicePlan | None = None
                settled = True
                if editor is not None and step.value is not None:
                    choice_started = time.perf_counter()
                    choice = await self._next_choice(step, editor, number)
                    action_s += time.perf_counter() - choice_started
                    settled = choice is not None
                if not settled:
                    _resolve_debug_log(f"шаг {number}: исполнение не требуется — пропуск")
                    wait_after = False
                elif choice is not None and editor is not None and choice.use_chip_set:
                    # Модель наборов (2.26): цепочка запросила состояние
                    # мульти-ячейки (набор чипов, одиночное значение или
                    # пустоту) либо точечное стирание. Клик по одной опции
                    # состояние набора не задаёт, поэтому шаг исполняется
                    # точечно: снять лишние чипы, добавить недостающие.
                    # Готовность страницы ждётся один раз внутри _execute_chip_set
                    # (до перечитывания) и честно относится в ready_s.
                    chip_editor = editor
                    target_set = choice.selected
                    _resolve_debug_log(
                        f"шаг {number}: editor={chip_editor.id} запрошено состояние "
                        f"{target_set!r} — точечное движение по чипам"
                    )
                    chip_action_s, chip_ready_s = await self._execute_chip_set(
                        chip_editor,
                        target_set,
                        number,
                        current=choice.current,
                        wait_after=wait_after,
                    )
                    action_s += chip_action_s
                    ready_s += chip_ready_s
                    wait_after = False
                    self._editor_cursors[chip_editor.id] = choice.cursor
                else:
                    choice_step = choice.step if choice is not None else step
                    boolean = choice.boolean if choice is not None else (
                        step.before_value in {"true", "false"}
                        and step.value in {"true", "false"}
                    )
                    if (
                        choice is not None
                        and editor is not None
                        and choice.selected
                        and not boolean
                    ):
                        # Список закрыт перед чтением состояния (_read_editor_value),
                        # поэтому реплей открывает его сам в обе стороны.
                        # У чек-бокса списка нет: двойной клик по телу — два
                        # переключения подряд, а не открытие.
                        choice_editor = editor
                        action_s += await _measure_s(
                            lambda: self._ensure_choice_list_open(
                                choice_editor, number
                            )
                        )
                    # Ожидания семантической сверки структурного победителя
                    # (регрессия меню ДЗО 2026-12-03): записанные text-значения
                    # шага, какими видели элемент при записи.
                    expected_texts = tuple(
                        target.value
                        for target in choice_step.targets
                        if target.kind is TargetKind.TEXT
                    )
                    click_started = time.perf_counter()
                    toast_skipped = False
                    try:
                        executed = await self._execute_targeted(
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
                        if not executed:
                            toast_skipped = True
                            wait_after = False
                    except RunAborted:
                        if not _is_toast_click(step):
                            raise
                        _resolve_debug_log(
                            f"шаг {number}: ephemeral toast отсутствует — пропуск"
                        )
                        self._skipped_toast_steps.append(number)
                        toast_skipped = True
                        wait_after = False
                    finally:
                        action_s += time.perf_counter() - click_started
                    if (
                        not toast_skipped
                        and choice is not None
                        and choice_step.editor is not None
                    ):
                        if (
                            boolean
                            and editor is not None
                            and dialog_response is None
                        ):
                            if wait_after:
                                ready_s += await self._wait_after_action(number)
                                wait_after = False
                            verify_started = time.perf_counter()
                            applied = await self._read_editor_value(
                                replace(editor, targets=step.targets),
                                _chain_hint(step),
                            )
                            action_s += time.perf_counter() - verify_started
                            if applied is not None and not _states_match(
                                applied, choice.selected
                            ):
                                raise RunAborted(
                                    f"шаг {number}: editor={editor.id} состояние "
                                    f"чекбокса не применилось: цель "
                                    f"{choice.selected!r}, прочитано {applied!r}"
                                )
                        self._editor_cursors[choice_step.editor] = choice.cursor
                        # CLICK-выбор — фактическое состояние из живого выбора:
                        # модель текст-поля для редактора больше недостоверна.
                        self._text_chain_state.pop(choice_step.editor, None)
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
                # У нативного select набор чипов не выражается: tuple
                # канонизируется в склеенную строку (канон значения v6).
                selected_value, select_cursor = selected
                choice_text = (
                    selected_value
                    if isinstance(selected_value, str)
                    else " ".join(selected_value)
                )
                select_step = replace(step, value=choice_text)
                action_s += await _measure_s(
                    lambda: self._execute_targeted(
                        select_step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.select_option, t, choice_text, timeout, hint=hint
                        ),
                    )
                )
                if editor is not None and select_cursor is not None:
                    self._editor_cursors[editor.id] = select_cursor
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
            if (
                step.type is StepType.DOUBLE_CLICK
                and await self._needs_opening_click(step, next_step)
            ):
                _resolve_debug_log(
                    f"шаг {number}: после double_click цель следующего шага "
                    "отсутствует — одиночный клик по триггеру"
                )
                action_s += await _measure_s(
                    lambda: self._execute_targeted(
                        step,
                        number,
                        lambda t, hint: _dispatch_candidate(
                            gateway.click, t, timeout, hint=hint
                        ),
                    )
                )
                if wait_after:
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
    ) -> str | tuple[str, ...] | None:
        if not editor.targets:
            return None
        if editor.id in self._cached_current:
            return self._cached_current.pop(editor.id)
        try:
            raw = await _dispatch_read(
                self._navigation.read_value,
                editor.targets[0],
                _EDITOR_READ_TIMEOUT_MS,
                hint=hint,
            )
        except (TargetNotFound, StrictAmbiguity):
            return None
        # Модель наборов (2.26): мульти-ячейка отдаёт набор чипов (список),
        # одиночная — строку. Набор — состояние ячейки как множества; приведение
        # к tuple фиксирует форму для select_history_value.
        if isinstance(raw, str):
            return raw
        if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
            return tuple(raw)
        return None

    def _check_cross_cell_state(
        self,
        current: str | tuple[str, ...] | None,
        editor: Editor,
        number: int,
    ) -> None:
        """Диагностика подмены ячейки при чтении состояния цепочкой.

        Состояние читается записанным css-якорем ячейки; позиционный дрейф
        строк таблицы или чужой открытый попап дают чтение чужой ячейки, и
        цепочка молча правит не ту строку. Два сигнала: чипы вне словаря
        истории своего редактора и один набор из двух и более чипов,
        прочитанный за итерацию двумя разными редакторами. Только diaglog:
        срыв прогона по этим признакам — решение владельца.
        """

        if current is None or editor.id not in self._chip_editors:
            return
        current_set = _chip_set(current)
        vocabulary = self._chip_vocabulary.get(editor.id, frozenset())
        foreign = sorted(chip for chip in current_set if chip not in vocabulary)
        if foreign:
            _resolve_debug_log(
                f"ВНИМАНИЕ: шаг {number}: editor={editor.id} прочитаны чипы "
                f"{foreign!r}, которых нет в записанной истории редактора, — "
                "вероятный мусор от чужого клика либо подмена ячейки"
            )
        if len(current_set) < 2:
            return
        owner = self._multi_state_owner.get(current_set)
        if owner is not None and owner != editor.id:
            _resolve_debug_log(
                f"ВНИМАНИЕ: шаг {number}: editor={editor.id} прочитан набор "
                f"{sorted(current_set)!r} — тот же набор в этой итерации уже "
                f"читался как editor={owner}; возможна подмена ячейки "
                "(позиционный дрейф)"
            )
        elif owner is None:
            self._multi_state_owner[current_set] = editor.id

    async def _next_select_value(
        self, step: Step, editor: Editor
    ) -> tuple[str | tuple[str, ...], int]:
        current = await self._read_editor_value(
            replace(editor, targets=step.targets), _chain_hint(step)
        )
        selected, cursor = select_history_value(
            editor.history,
            current,
            self._editor_cursors.get(editor.id),
            forward=self._chain_forward,
        )
        _resolve_debug_log(
            f"select editor={editor.id}: текущее={current!r}, выбрано={selected!r}"
        )
        return selected, cursor

    async def _next_choice(
        self, step: Step, editor: Editor, number: int
    ) -> _ChoicePlan | None:
        boolean = step.before_value in {"true", "false"} and step.value in {"true", "false"}
        state_targets = step.targets if boolean else editor.targets
        current = await self._read_editor_value(
            replace(editor, targets=state_targets), _chain_hint(step)
        )
        self._check_cross_cell_state(current, editor, number)
        selected, cursor = select_history_value(
            editor.history,
            current,
            self._editor_cursors.get(editor.id),
            forward=self._chain_forward,
        )
        # Модель наборов (2.26): когда цепочка просит набор чипов мульти-ячейки,
        # одна именованная опция состояние не выражает — шаг исполняется точечно
        # (добавление/снятие чипов) на стороне вызывающего, поэтому набор
        # проходит дальше как есть, не приводясь к тексту опции.
        if isinstance(selected, tuple):
            _resolve_debug_log(
                f"выбор editor={editor.id}: шаг {number}, текущее={current!r}, "
                f"запрошен набор {selected!r}, прямо={self._chain_forward}"
            )
            return _ChoicePlan(
                step=step,
                selected=selected,
                cursor=cursor,
                current=current,
                use_chip_set=True,
            )
        # 2.26/AC3: у редактора, все записи истории которого есть стирания,
        # именованная опция не записана вовсе — цепочке нечем назвать
        # состояние, кроме пустого. Без этого ограничения она возвращает
        # `before` такой записи, а у мульти-ячейки `before` есть склейка чипов
        # — текст самой ячейки, а не опция; в DOM такого кандидата нет и
        # перебор кандидатов исчерпывается срывом. Одиночное значение-чип
        # («Синий», «шоколадное») склейкой не является и достижимо выбором
        # опции — его стирать нельзя, иначе обратная итерация не вернёт чип.
        if (
            isinstance(selected, str)
            and len(selected.split()) > 1
            and not any(change.after for change in editor.history)
        ):
            _resolve_debug_log(
                f"шаг {number}: editor={editor.id} записан только стираниями — "
                f"склейка {selected!r} не опция, исполняю пустое состояние"
            )
            selected = ""
        _resolve_debug_log(
            f"выбор editor={editor.id}: шаг {number}, текущее={current!r}, "
            f"выбрано={selected!r}, прямо={self._chain_forward}"
        )
        if boolean:
            # Чекбокс — переключатель (toggle): если он уже в целевом
            # состоянии (например, из-за записанной пары false→false), клик
            # инвертирует его в неверное состояние. Пропускаем без клика.
            if current is not None and _states_match(current, selected):
                _resolve_debug_log(
                    f"шаг {number}: editor={editor.id} уже в состоянии "
                    f"{current!r} — переключение пропускаю"
                )
                self._editor_cursors[editor.id] = cursor
                return None
            return _ChoicePlan(
                step=replace(step, value=selected),
                selected=selected,
                cursor=cursor,
                current=current,
                boolean=True,
            )
        legacy_single = (
            step.before_value is None
            and len(editor.history) == 1
            and editor.history[0].before == editor.history[0].after
        )
        if legacy_single:
            return _ChoicePlan(
                step=replace(step, value=selected),
                selected=selected,
                cursor=cursor,
                current=current,
                use_chip_set=editor.id in self._chip_editors,
            )
        # 2.26/AC5: пустое состояние исполняется стиранием поля, а не кликом по
        # пустому тексту. Именованное значение всегда достижимо выбором опции,
        # пустота — только стиранием, поэтому ветки расходятся именно по
        # достижимости значения, а не по тому, членом ли набора оно записано.
        if not selected:
            if current is not None and not current:
                # Ячейка уже пуста: записанное действие здесь и есть стирание,
                # а стирать нечего. Клик по чужому крестику или срыв перебора
                # хуже, чем пропуск: состояние и так то, которое просит цепочка.
                _resolve_debug_log(
                    f"шаг {number}: editor={editor.id} уже пуст — стирать нечего, "
                    "действие пропускаю"
                )
                self._editor_cursors[editor.id] = cursor
                return None
            # Шаг, записанный стиранием, уже несёт крестики, которые нажал
            # пользователь, — они точнее любого синтезированного пути.
            if not step.value:
                return _ChoicePlan(
                    step=step,
                    selected=selected,
                    cursor=cursor,
                    current=current,
                    use_chip_set=editor.id in self._chip_editors,
                )
            clear_target = _editor_clear_target(editor)
            if clear_target is None:
                _resolve_debug_log(
                    f"шаг {number}: цепочка просит пустое состояние, но цель "
                    f"ячейки editor={editor.id} не css-путь — стирание "
                    f"синтезировать нечем, исполняю записанное действие шага"
                )
                return _ChoicePlan(
                    step=step,
                    selected=selected,
                    cursor=cursor,
                    current=current,
                    use_chip_set=editor.id in self._chip_editors,
                )
            _resolve_debug_log(
                f"шаг {number}: цепочка просит пустое состояние — "
                f"стираю editor={editor.id} снятием чипов"
            )
            # Стирание — снятие чипов через единую ветку _execute_chip_set:
            # записанные цели шага в переборе не участвуют, ожидание готовности
            # выполняется один раз и относится в ready_s.
            return _ChoicePlan(
                step=step,
                selected="",
                cursor=cursor,
                current=current,
                use_chip_set=True,
            )
        preferred = [
            Target(TargetKind.TEXT, selected),
            Target(TargetKind.LABEL, selected),
        ]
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
        return _ChoicePlan(
            step=replace(step, targets=targets, value=selected),
            selected=selected,
            cursor=cursor,
            current=current,
            use_chip_set=editor.id in self._chip_editors,
        )

    async def _execute_chip_set(
        self,
        editor: Editor,
        target: str | tuple[str, ...],
        number: int,
        *,
        current: str | tuple[str, ...] | None = None,
        wait_after: bool = True,
    ) -> tuple[float, float]:
        """Точечное движение мульти-ячейки к целевому состоянию (2.26).

        Цепочка (``select_history_value``) возвращает состояние ячейки как
        набор чипов, одиночное значение или пустоту. Переход из одного
        состояния в другое одним кликом не выражается: реплей сверяет текущий
        набор с целевым и добавляет недостающие чипы кликом по опции, а лишние
        снимает кликом по крестику очистки чипа. Каждый переход — серия кликов
        по чипам внутри одной ячейки.

        ``current`` — состояние, уже прочитанное цепочкой: при открытом списке
        живое чтение отдаёт '' и повторное чтение здесь соврало бы о наборе.
        Возвращает ``(action_s, ready_s)`` — время действий и единственного
        ожидания готовности после них.
        """

        action_s = 0.0
        ready_s = 0.0
        if current is None:
            read_started = time.perf_counter()
            current = await self._read_editor_value(editor, None)
            action_s += time.perf_counter() - read_started
        current_set = _chip_set(current)
        target_set = _chip_set(target)
        if current_set == target_set:
            _resolve_debug_log(
                f"шаг {number}: editor={editor.id} уже в наборе "
                f"{sorted(target_set)!r} — пропускаю"
            )
            return action_s, ready_s
        to_remove = sorted(current_set - target_set)
        to_add = sorted(target_set - current_set)
        _resolve_debug_log(
            f"шаг {number}: editor={editor.id} текущее={sorted(current_set)!r}, "
            f"цель={sorted(target_set)!r}, снять={to_remove!r}, добавить={to_add!r}"
        )
        # Сначала снимаем лишние чипы (крестики), затем добавляем недостающие
        # (опции): снятие первым гарантирует, что добавления не упрутся в
        # предел ёмкости набора в ячейке.
        mutate_started = time.perf_counter()
        for chip in to_remove:
            await self._click_chip_cross(editor, chip, number)
        for chip in to_add:
            await self._click_chip_option(editor, chip, number)
        action_s += time.perf_counter() - mutate_started
        # Перечитывание набора после точечного движения (правка 2.26): клик по
        # ячейке и промах по опции проходят как «ИСПОЛНЕН», а состояние ячейки
        # не меняется — цепочка замирает и итерация молча повторяет одно и то
        # же состояние. Расхождение прочитанного набора с целевым — явный срыв
        # итерации, а не тихий no-op. Ожидание готовности одно — оно возвращается
        # в ready_s вызывающего, повторного барьера после шага нет.
        if wait_after:
            ready_s += await self._wait_after_action(number)
        verify_started = time.perf_counter()
        applied = _chip_set(await self._read_editor_value(editor, None))
        action_s += time.perf_counter() - verify_started
        if applied != target_set:
            raise RunAborted(
                f"шаг {number}: editor={editor.id} состояние не применилось: "
                f"цель {sorted(target_set)!r}, прочитано {sorted(applied)!r}"
            )
        return action_s, ready_s

    async def _click_chip_cross(self, editor: Editor, chip: str, number: int) -> None:
        """Снять чип: клик по крестику очистки внутри ячейки (2.26).

        Первый кандидат — JS-снятие: чип ищется точным текстом внутри ячейки,
        крестик — любой вложенности внутри чипа. Форма DOM чипа зависит от SUT
        (прогон 2.26: точный css-путь чипа в портале не совпал, descendant-путь
        ячеек неоднозначен), поэтому разметка чипа не предполагается вовсе.
        Запасные кандидаты — css-пути: точный контейнер чипа и крестики ячейки.
        Клик по самой ячейке в снятии не участвует: ячейка не снимает чип, а
        молча «исполняется» — цепочка замирает (прогон 2.26). Без единого
        кандидата снятие недостижимо — явный срыв шага, а не тихий no-op.
        """

        cell = (
            editor.targets[0].value
            if editor.targets and editor.targets[0].kind is TargetKind.CSS
            else None
        )
        if cell is not None and await self._navigation.click_chip_cross(cell, chip):
            _resolve_debug_log(
                f"шаг {number}: editor={editor.id} чип {chip!r} снят JS-кандидатом"
            )
            return
        clear_target = _editor_clear_target(editor)
        candidates = tuple(
            candidate
            for candidate in (_chip_cross_target(editor, chip), clear_target)
            if candidate is not None
        )
        if not candidates:
            raise RunAborted(
                f"шаг {number}: editor={editor.id} снять чип {chip!r} нечем: "
                "JS-кандидат чип не нашёл, css-целей ячейки нет"
            )
        step = Step(
            id=f"chip-cross-{editor.id}-{number}",
            type=StepType.CLICK,
            targets=candidates,
            value="",
            editor=editor.id,
        )
        await self._execute_targeted(
            step,
            number,
            lambda t, hint: _dispatch_choice(
                self._navigation.click,
                t,
                self._step_timeout_ms,
                choice=True,
                hint=hint,
            ),
            hint_override=None,
        )

    async def _click_chip_option(self, editor: Editor, chip: str, number: int) -> None:
        """Добавить чип: открыть список ячейки и клик по именованной опции (2.26).

        Список открывается кликом по иконке-стрелке в углу ячейки (владелец,
        2026-12-24: список открывают двойной клик по телу или иконка в углу):
        двойной клик по телу бьёт в центр ячейки и при чипе там попадает в
        крестик, снимая чужое значение. После выбора опции меню закрывается
        внешним событием указателя, чтобы слой popup-меню не перекрыл
        следующую ячейку. Запасные кандидаты — text-цель с именем чипа и
        записанные цели ячейки.
        """

        cell = (
            editor.targets[0].value
            if editor.targets and editor.targets[0].kind is TargetKind.CSS
            else None
        )
        popup_scope: str | None = None
        if cell is not None:
            layers_before = await self._navigation.overlay_layer_paths()
            await self._navigation.click(
                Target(TargetKind.CSS, f"{cell} i.mdi-chevron-down"),
                self._step_timeout_ms,
            )
            popup_scope = await self._fresh_popup_layer(
                layers_before, editor.id, number
            )
        option_target = Target(TargetKind.TEXT, chip)
        candidates = (option_target, *editor.targets)
        step = Step(
            id=f"chip-option-{editor.id}-{number}",
            type=StepType.CLICK,
            targets=candidates,
            value=chip,
            editor=editor.id,
        )
        scope = popup_scope
        await self._execute_targeted(
            step,
            number,
            lambda t, hint: _dispatch_choice(
                self._navigation.click,
                t,
                self._step_timeout_ms,
                choice=True,
                hint=hint,
                expect_texts=(chip,),
                popup_scope=scope,
            ),
            hint_override=None,
        )
        await self._navigation.dismiss_choice_popup()

    async def _fresh_popup_layer(
        self, before: Sequence[str], editor_id: str, number: int
    ) -> str | None:
        """Попап, открытый этим же кликом: ровно один новый путь среди видимых
        слоёв-оверлеев и их детей (уровень экземпляров меню).

        Оверлей монтируется асинхронно после клика по иконке списка, поэтому
        при непустой странице снимок повторяется в коротком окне (до 0.4 с);
        пустой снимок — гейта нет или он не читает пути, ожидать нечего.
        Портал держит все меню детьми одного постоянного оверлея, поэтому
        новый попап ищется и на уровне детей слоёв, а не только детей body.
        Ноль или несколько новых путей — точная привязка недоступна, опция
        ищется прежними путями разрешения."""

        deadline = time.monotonic() + 0.4
        fresh: list[str] = []
        after: tuple[str, ...] = ()
        while True:
            after = await self._navigation.overlay_layer_paths()
            if not after:
                break
            fresh = [path for path in after if path not in frozenset(before)]
            if fresh or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.04)
        if len(fresh) == 1:
            _resolve_debug_log(
                f"шаг {number}: editor={editor_id} слой попапа {fresh[0]} "
                "открыт — опция ищется в нём"
            )
            return fresh[0]
        _resolve_debug_log(
            f"шаг {number}: editor={editor_id} новых слоёв попапа {len(fresh)} "
            f"(слоёв до {len(before)}, после {len(after)}) — прежний путь "
            "разрешения опции"
        )
        return None

    async def _ensure_choice_list_open(self, editor: Editor, number: int) -> None:
        """Открыть список ячейки перед кликом по именованной опции (прогон #8).

        Список открывается тем же двойным кликом по телу ячейки, что и
        добавление чипа; повторный двойной клик по уже открытому списку его
        не закрывает. Состояние ячейки цепочка читает до открытия списка,
        поэтому открытие нужно в обе стороны итерации.
        """

        cell = (
            editor.targets[0].value
            if editor.targets and editor.targets[0].kind is TargetKind.CSS
            else None
        )
        if cell is None:
            return
        _resolve_debug_log(
            f"шаг {number}: editor={editor.id} — открываю "
            "список ячейки двойным кликом перед кликом опции"
        )
        try:
            await self._navigation.double_click(
                Target(TargetKind.CSS, cell), self._step_timeout_ms
            )
        except (TargetNotFound, ActionFailed):
            # Ячейка недоступна для открытия: клик опции исполняется как
            # записанный — перебор кандидатов шага сорвёт вслух, если опции
            # в DOM нет; тихий пропуск здесь недопустим.
            _resolve_debug_log(
                f"шаг {number}: editor={editor.id} список не открылся — "
                "клик опции исполняется без открытия"
            )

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
            # TYPE — текст-поле: before_value строка или None; набор чипов сюда
            # не приходит, tuple канонизируется в None (канон значения v6).
            before = step.before_value if isinstance(step.before_value, str) else None
            await _dispatch_type(
                self._navigation.enter_text,
                target,
                value,
                timeout_ms,
                before,
                None,
                None,
                hint,
            )
            return
        if editor.id not in self._text_chain_state:
            # Первый ввод редактора в итерации: состояние поля читает гейт из
            # самого документа (истина на старте). Вернулся курсор — цепочка
            # дальше идёт позиционно, без чтения поля; курсор не вернулся —
            # вводы остаются на чтении живого поля (прежнее поведение).
            cursor = await _dispatch_type(
                self._navigation.enter_text,
                target,
                value,
                timeout_ms,
                None,
                editor.history,
                self._editor_cursors.get(editor.id),
                hint,
                forward=self._chain_forward,
            )
            if cursor is not None:
                self._editor_cursors[editor.id] = cursor
                self._text_chain_state[editor.id] = ""
            return
        # Жест между вводами переоткрывает редактор с закоммиченным значением
        # и отбрасывает незакоммиченный ввод — промежуточные чтения поля врут
        # (колонка «Имя», прогон 2026-12-30): следующие вводы шагают по
        # цепочке позиционно от курсора. current=None даёт хвостовую ветку
        # select_history_value — ровно тот переход, что вернул бы гейт при
        # живом чтении поля; fill заменяет содержимое целиком, отставшее
        # значение поля на выбор пары не влияет.
        selected, next_cursor = select_history_value(
            editor.history,
            None,
            self._editor_cursors.get(editor.id),
            forward=self._chain_forward,
        )
        if not isinstance(selected, str):
            selected = " ".join(selected)
        _resolve_debug_log(
            f"ввод по модели: editor={editor.id}, выбрано={selected!r}, "
            f"прямо={self._chain_forward} — чтение поля могло отстать от ввода"
        )
        await _dispatch_type(
            self._navigation.enter_text,
            target,
            selected,
            timeout_ms,
            None,
            None,
            None,
            hint,
        )
        self._text_chain_state[editor.id] = selected
        self._editor_cursors[editor.id] = next_cursor

    async def _execute_targeted(
        self,
        step: Step,
        number: int,
        perform: Callable[[Target, str | None], Awaitable[None]],
        *,
        hint_override: str | None = None,
    ) -> bool:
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
        css-кандидат, чья цепочка проходит сквозь data-контекст (таблица/список),
        после провала семантической цели того же шага НЕ исполняется (тикет
        2026-12-18): шаг срывается RunAborted на месте дрейфа с причиной этого
        класса — позиция строки данных не гарантирует ту же сущность, и
        продолжение замера означало бы замер чужих данных. Для якорей вне
        data-контекста (формы, навигация) действует прежняя маркировка.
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
            self._skipped_toast_steps.append(number)
            return False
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
            if (
                semantic_missed
                and target.kind is TargetKind.CSS
                and chain_passes_data_context(target.value)
            ):
                # Тикет 2.24: позиционный кандидат строки/пункта данных — не та же
                # сущность, что при записи; исполнять его значит замерять чужие
                # данные. Шаг срывается здесь, на месте дрейфа, вместо тихого
                # продолжения на чужом контексте (правка 2.23 лишь маркировала
                # такую подмену в журнале).
                reason = (
                    f"шаг {number} ({step.type.value}): семантическая цель шага "
                    "отсутствует; позиционный кандидат в data-контексте "
                    "(таблица/список) отвергнут — возможна подмена сущности"
                )
                _resolve_debug_log(f"{reason}; проверены кандидаты: {', '.join(tried)}")
                raise RunAborted(reason)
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
                return True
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

    async def _needs_opening_click(
        self, step: Step, next_step: Step | None
    ) -> bool:
        """Нужен ли одиночный клик после double_click без редактора.

        Записанный double_click по нередактируемому элементу (кнопке-триггеру
        меню) мог потерять третий клик быстрой серии: двойной клик закрывает
        toggle-меню, а следующая цель меню отсутствует. Если следующий шаг —
        клик без редактора и значения, а его непозиционные цели отсутствуют в
        DOM, повторяем одиночный клик по записанной цели double_click.
        """

        if next_step is None or next_step.type is not StepType.CLICK:
            return False
        if next_step.editor is not None or next_step.value is not None:
            return False
        if _popup_gesture_editor(step, self._editors) is not None:
            return False
        if any(
            target.kind is TargetKind.CSS and ".cell_editable" in target.value
            for target in step.targets
        ):
            return False
        gate_targets = [
            target
            for target in next_step.targets
            if not (target.kind is TargetKind.CSS and " > " in target.value)
        ]
        if not gate_targets:
            gate_targets = list(next_step.targets)
        if not gate_targets:
            return False
        return not await self._navigation.targets_present(gate_targets)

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
    popup_scope: str | None = None,
) -> None:
    if popup_scope is not None and choice:
        # Слой попапа открыт этой же ячейкой (дифф детей body): вариант ищется
        # только в нём; вызов с popup_scope — новый гейт, старые подмены его
        # не получают (None — прежние формы вызова дословно).
        kwargs: dict[str, object] = {
            "hint": hint,
            "choice": True,
            "popup_scope": popup_scope,
        }
        if expect_texts:
            kwargs["expect_texts"] = expect_texts
        await call(target, timeout_ms, **kwargs)
        return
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
    *,
    forward: bool = False,
) -> int | None:
    if editor_history is not None:
        return await call(
            target,
            value,
            timeout_ms,
            editor_history=editor_history,
            editor_cursor=editor_cursor,
            forward=forward,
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
        if not isinstance(before, str) or not isinstance(after, str):
            # Текстовые псевдонимы строятся лишь из строковых значений: наборы
            # чипов (tuple) текстом не являются и в словарь псевдонимов не идут.
            continue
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
            if not isinstance(value, str):
                # Набор чипов (tuple) — не текстовая цель: псевдонимы
                # расширяют лишь текстовые цели (модель наборов 2.26).
                continue
            if value and value != target.value:
                expanded.append(Target(kind=TargetKind.TEXT, value=value))
    return tuple(expanded)


#: Признак контрола стирания внутри редактируемой ячейки (2.26/AC5). Селектор —
#: хук SUT того же рода, что уже закреплённый ``.cell_editable``: он проверен по
#: всем девяти записанным крестикам сценария hitl-scenario-et-benchmark — каждый
#: является потомком css-пути своей ячейки и несёт класс ``mdi-close-circle``
#: (хвост структурного пути — ``… > button > i``). Держим короткий класс, а не
#: полный набор записи: ``v-theme--light`` привязан к теме оформления и
#: между записью и прогоном меняется.
_CLEAR_CONTROL_SELECTOR = "i.mdi-close-circle"

#: Тело мульти-ячейки с чипами (класс портала): клики по нему в обратной
#: итерации пропускаются (прогон #8) — состояние набора задаёт цепочка.
_MULTI_CELL_BODY_MARKER = "selected-list"
_CLOSE_POPUP_MARKER = "select-content"

#: Маркеры чиповой страницы и опций её поповера (модель наборов 2.26):
#: страница с чипами (крестики, тело мульти-ячейки, контейнер списка) и
#: шаг выбора именованной опции поповера (css-маркер опции) выдают
#: чиповый редактор даже при истории из одиночных значений — значение
#: такого редактора задаётся точечно и проверяется перечитыванием.
_CHIP_PAGE_MARKERS = (
    _CLEAR_CONTROL_SELECTOR,
    _MULTI_CELL_BODY_MARKER,
    _CLOSE_POPUP_MARKER,
)
_OPTION_TARGET_MARKERS = ("option-text", "options-item")


def _popup_gesture_editor(step: Step, editors: dict[str, Editor]) -> str | None:
    """Записанный жест списка ячейки без редактора и без значения: клик или
    двойной клик, чья цель — сама ячейка редактора или её потомок (открытие
    бьёт по телу или иконке ячейки, закрытие — по контейнеру списка внутри
    ячейки). Предки ячейки (например, фон страницы ``div.space``) жестом не
    считаются."""

    if step.editor is not None or step.value is not None:
        return None
    if step.type not in {StepType.CLICK, StepType.DOUBLE_CLICK}:
        return None
    cells = [
        target.value
        for target in step.targets
        if target.kind is TargetKind.CSS and target.value.startswith("body >")
    ]
    if not cells:
        return None
    cell = cells[0]
    for editor_id, editor in editors.items():
        path = editor.targets[0].value if editor.targets else None
        if path and (cell == path or cell.startswith(f"{path} ")):
            return editor_id
    return None


def _boolean_editor_ids(
    scenario: Scenario, chip_editors: set[str]
) -> set[str]:
    """Идентификаторы булевых редакторов-чекбоксов: все их шаги — CLICK с
    парой ``before_value``/``value`` из ``{"true", "false"}``, вне чипов."""

    candidates: set[str] = set()
    non_boolean: set[str] = set(chip_editors)
    for step in scenario.steps:
        if step.editor is None:
            continue
        if (
            step.type is StepType.CLICK
            and step.before_value in {"true", "false"}
            and step.value in {"true", "false"}
        ):
            candidates.add(step.editor)
        else:
            non_boolean.add(step.editor)
    return candidates - non_boolean


def _boolean_cell_control_editor(
    step: Step, boolean_editors: dict[str, Editor]
) -> str | None:
    """Непривязанный click/double_click по контролу чекбокса (label/input)
    внутри ячейки булева редактора (уже записанные сценарии): сырой клик по
    label.wrapper переключает input до шага цепочки и сдвигает состояние
    чекбокса на всех итерациях, а double_click по input.checkbox дважды
    переключает уже смонтированный контрол без смены состояния. Двойной клик
    по самой ячейке (``cell == path``) сюда не попадает."""

    if step.editor is not None or step.value is not None:
        return None
    if step.type not in {StepType.CLICK, StepType.DOUBLE_CLICK}:
        return None
    cell = _chain_hint(step)
    if cell is None or not cell.startswith("body >"):
        return None
    leaf = cell.rsplit(" > ", 1)[-1].split(":", 1)[0].split(".", 1)[0]
    if leaf not in {"label", "input"}:
        return None
    for editor_id, editor in boolean_editors.items():
        path = editor.targets[0].value if editor.targets else None
        if path and cell.startswith(f"{path} "):
            return editor_id
    return None


def _choice_popup_editor_ids(
    scenario: Scenario, chip_editors: set[str]
) -> set[str]:
    """Редакторы, у которых есть выпадающий список выбора: не-булевы CLICK-
    редакторы и все чиповые редакторы. Текстовые ``type``-ячейки, булевы
    чекбоксы и нативные ``select`` сюда не входят."""

    ids = set(chip_editors)
    for step in scenario.steps:
        if (
            step.type is StepType.CLICK
            and step.editor is not None
            and step.value is not None
            and not (
                step.before_value in {"true", "false"}
                and step.value in {"true", "false"}
            )
        ):
            ids.add(step.editor)
    return ids


def _chain_needs_closed_popup(
    editor: Editor,
    current: str | tuple[str, ...] | None,
    cursor: int | None,
    forward: bool,
    chip_editor: bool,
) -> bool:
    """Нужен ли цепочке закрытый список ячейки. Стирание пустого состояния и
    точечное снятие чипов кликают по крестику чипа, а при открытом списке
    чипы ячейки из DOM исчезают (прогон 11) — открытие списка им вредит.
    Решение повторяет выбор ``_next_choice`` по тому же состоянию и курсору."""

    selected, _ = select_history_value(
        editor.history, current, cursor, forward=forward
    )
    if selected == "" and current:
        return True
    if isinstance(selected, tuple):
        return True
    return chip_editor and bool(selected)


def _popup_close_click(step: Step) -> bool:
    """Записанный клик без редактора и значения по контейнеру списка или телу
    мульти-ячейки: жест закрытия списка. Состояние ячейки перед ним не читается —
    список ещё может быть открыт и дисплей ячейки скрыт."""

    if (
        step.type is not StepType.CLICK
        or step.editor is not None
        or step.value is not None
    ):
        return False
    return any(
        target.kind is TargetKind.CSS
        and (
            _CLOSE_POPUP_MARKER in target.value
            or _MULTI_CELL_BODY_MARKER in target.value
        )
        for target in step.targets
    )


def _chip_set(value: str | tuple[str, ...] | None) -> frozenset[str]:
    """Нормализация состояния ячейки к множеству чипов (2.26).

    Кортеж — набор как есть; строка — одиночный чип (платформа отдаёт строку,
    когда в ячейке не больше одного чипа); ``None`` (состояние не прочитано) и
    пустая строка — пустое множество. Нормализация нужна, чтобы разность
    множеств считалась единообразно независимо от формы, в которой ячейка
    вернула состояние.
    """

    if value is None:
        return frozenset()
    if isinstance(value, str):
        return frozenset([value]) if value else frozenset()
    return frozenset(value)


def _editor_clear_target(editor: Editor) -> Target | None:
    """Цель стирания редактора: крестик очистки внутри его ячейки.

    Пустое состояние исполняется стиранием (2.26/AC5). Вызывается только для
    шага, записанного как выбор именованного значения: у шага, записанного
    стиранием, крестики уже есть в его целях и точнее этого синтезированного.
    Ячейка описана css-путём, и крестик ищется потомком этого пути — иначе
    пустое состояние недостижимо и шаг срывается.
    """

    if not editor.targets or editor.targets[0].kind is not TargetKind.CSS:
        return None
    cell = editor.targets[0].value
    return Target(TargetKind.CSS, f"{cell} {_CLEAR_CONTROL_SELECTOR}")


def _chip_cross_target(editor: Editor, chip: str) -> Target | None:
    """Точный css-крестик конкретного чипа мульти-ячейки (2.26).

    Контейнер чипа опознаётся как единственный потомок ячейки, который сам
    содержит крестик и текст чипа; крестик — его потомок. Descendant-путь
    ячейки без привязки к чипу снимает первый чип, а не нужный. None — если
    цель ячейки не css-путь и точный кандидат синтезировать нечем.
    """

    if not editor.targets or editor.targets[0].kind is not TargetKind.CSS:
        return None
    cell = editor.targets[0].value
    quoted = chip.replace('"', '\\"')
    return Target(
        TargetKind.CSS,
        f'{cell} *:has(> i.mdi-close-circle):has-text("{quoted}") > i.mdi-close-circle',
    )


def _click_final_after(
    before: str | tuple[str, ...],
    step: Step,
    stored: str | tuple[str, ...],
    multi: bool,
) -> str | tuple[str, ...]:
    """Конечное состояние последнего CLICK-перехода v8 по записанному шагу.

    Для чиповой мульти-ячейки value последнего клика может быть как новой
    опцией (добавление чипа), так и результатом снятия (строка-остаток).
    Исходное состояние сохраняется, если значение шага не противоречит ему;
    иначе после строится по множеству чипов, а устаревший срез отбрасывается.
    """

    value = step.value
    if not isinstance(value, str) or value in {"true", "false"}:
        return stored
    if not multi:
        if isinstance(before, str) and value == before:
            return stored
        return value
    before_set = _chip_set(before)
    value_set = _chip_set(value)
    if not value_set:
        return stored
    if before_set and value_set < before_set:
        return value
    combined = before_set | value_set
    stored_set = _chip_set(stored)
    # Записанный финальный срез (MutationObserver) сохраняем, если он содержит
    # и предыдущее состояние, и только что добавленную опцию (например, 4 чипа
    # при промежуточном before="Синий" и value="Белый"): отбрасываем только
    # действительно устаревший срез, в котором нет кликнутой опции.
    if stored_set and value_set <= stored_set and before_set <= stored_set:
        return stored
    if len(combined) == 1:
        return next(iter(combined))
    return tuple(sorted(combined))


def _editors_for_replay(scenario: Scenario) -> dict[str, Editor]:
    """Редакторы сценария с нормализованной историей переходов v8.

    Для TYPE-редактора история восстанавливается по step.value: before первой
    записи сохраняется, after каждой равен step.value, before следующей — after
    предыдущей, saved берётся из исходной записи. Для CLICK-редактора с тем же
    числом шагов и записей истории цепочка также делается непрерывной: after
    промежуточного шага — before следующего, после последнего берётся по
    записанному значению шага (а для чиповой ячейки — по объединению с
    текущим набором), чем отбрасывается устаревший конечный срез истории.
    """

    editors = {editor.id: editor for editor in scenario.editors}
    if scenario.schema_version < 8:
        return editors
    type_values: dict[str, list[str]] = {}
    click_steps: dict[str, list[Step]] = {}
    for step in scenario.steps:
        if step.editor is None:
            continue
        if step.type is StepType.TYPE and isinstance(step.value, str):
            type_values.setdefault(step.editor, []).append(step.value)
        elif step.type is StepType.CLICK and step.value is not None:
            click_steps.setdefault(step.editor, []).append(step)
    result: dict[str, Editor] = {}
    for editor_id, editor in editors.items():
        values = type_values.get(editor_id)
        if (
            values is not None
            and len(values) == len(editor.history)
            and editor.history
            and all(
                isinstance(change.before, str) and isinstance(change.after, str)
                for change in editor.history
            )
        ):
            chain: list[ValueChange] = []
            before = editor.history[0].before
            for value, change in zip(values, editor.history, strict=True):
                chain.append(ValueChange(before=before, after=value, saved=change.saved))
                before = value
            result[editor_id] = replace(editor, history=tuple(chain))
            continue
        clicks = click_steps.get(editor_id)
        if clicks is None or len(clicks) != len(editor.history) or not editor.history:
            result[editor_id] = editor
            continue
        multi = any(
            isinstance(state, tuple)
            for change in editor.history
            for state in (change.before, change.after)
        )
        chain = []
        before = editor.history[0].before
        for index, (step, change) in enumerate(zip(clicks, editor.history, strict=True)):
            if index < len(clicks) - 1:
                following = clicks[index + 1].before_value
                after = following if following is not None else change.after
            else:
                after = _click_final_after(before, step, change.after, multi)
            chain.append(ValueChange(before=before, after=after, saved=change.saved))
            before = after
        result[editor_id] = replace(editor, history=tuple(chain))
    return result


def _chip_editor_ids(scenario: Scenario) -> set[str]:
    """Идентификаторы мульти-ячеек сценария (модель наборов, 2.26).

    Мульти-ячейка узнаётся по истории с состоянием-набором чипов. Второй
    случай — история, записанная одними стираниями, с записанными крестиками
    в шагах: цепочке нечем назвать такое состояние, кроме пустого (``before``
    — склейка чипов, текст ячейки, а не опция), а стирание набора одним
    кликом не выражается, поэтому и оно исполняется точечно.

    Один крестик в шагах сам по себе сигнала не даёт: он есть и у ячейки с
    одиночным значением (выпадающий список мороженого), а без именованного
    выбора опции поповера её записанные действия достаточны — опция задаёт
    значение целиком.

    Третий случай — чиповая страница (в шагах есть маркеры чипов и их
    поповера): редактор с именованным выбором опции поповера (css-маркер
    опции в целях его шага) тоже чиповый, даже если история состоит из
    одиночных значений. Снятие и добавление опции в поповере без возврата
    состояния ячейки после действия (перечитывание) и без точечного движения
    по чипам тихо расходится с цепочкой: опция-переключатель снимает
    выбранный чип, а не ставит значение. Гейт чиповой страницы отличает
    такие редакторы от радио/чекбокс-полей форм.
    """

    ids: set[str] = set()
    clear_only: set[str] = set()
    for editor in scenario.editors:
        if any(
            isinstance(state, tuple)
            for change in editor.history
            for state in (change.before, change.after)
        ):
            ids.add(editor.id)
        elif editor.history and all(not change.after for change in editor.history):
            clear_only.add(editor.id)
    for step in scenario.steps:
        if step.editor in clear_only and any(
            target.kind is TargetKind.CSS and "mdi-close-circle" in target.value
            for target in step.targets
        ):
            ids.add(step.editor)
    chip_page = any(
        target.kind is TargetKind.CSS
        and any(marker in target.value for marker in _CHIP_PAGE_MARKERS)
        for step in scenario.steps
        for target in step.targets
    )
    if not chip_page:
        return ids
    for step in scenario.steps:
        if (
            step.editor is not None
            and step.editor not in ids
            and step.type is StepType.CLICK
            and step.value
            and step.value not in {"true", "false"}
            and any(
                target.kind is TargetKind.CSS
                and any(marker in target.value for marker in _OPTION_TARGET_MARKERS)
                for target in step.targets
            )
        ):
            ids.add(step.editor)
    return ids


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
