"""Автомат записи: классификация потока фактов в шаги (коалесинг, исходы, navigate)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Final

from fbg.models.scenario import (
    Coords,
    SaveEvent,
    Step,
    StepType,
    Target,
    TargetKind,
    Transition,
    WheelCoords,
    WheelEvent,
)

from .facts import (
    _CONTROL_KEYS,
    _FACT_ACTION_TYPES,
    _FACT_CLICK,
    _FACT_DIAGNOSTIC_TYPES,
    _FACT_DIALOG_RESULT,
    _FACT_DOC_START,
    _FACT_DOCUMENT_BOUNDARY,
    _FACT_DOUBLE_CLICK,
    _FACT_DRAG,
    _FACT_EDITOR_STATE,
    _FACT_FIELD_END,
    _FACT_FIELD_FOCUS,
    _FACT_FIELD_INPUT,
    _FACT_HOVER,
    _FACT_KEY,
    _FACT_READY,
    _FACT_SAVE_RESPONSE,
    _FACT_SCROLL,
    _FACT_SELECT,
    _FACT_SPA,
    _FACT_WHEEL,
    _drag_coords_of,
    _epoch_of,
    _fact_int_field,
    _fact_str,
    _fact_time_of,
    _utf8_clean,
    _wheel_event_of,
)
from .state import CollectionResult, _FocusPeriod, _fresh_step, _PendingStep
from .targets import (
    _FIELD_TARGET_PRIORITY,
    _SELECT_TARGET_PRIORITY,
    _interaction_targets,
    _targets_of,
)

#: Порог выраженной остановки наведения (follow-up D-2(iii), решение владельца
#: 2026-11-21): серия наведений, закрытая чужим действием, материализуется,
#: только если пауза от метки t последнего её факта до этого действия не меньше
#: порога (метки t событий ставит страница, event.timeStamp, мс); меньшая дельта
#: — транзитный пролет над контентом, серия отбрасывается молча. Факты без метки
#: (старые сегменты) материализуются как прежде; граница документов и конец
#: потока серию материализуют всегда. Значение стартовое — калибруется по живым
#: сессиям позже и конфигурационной ручкой сознательно не делается (AD-10:
#: одна точка чтения, изменений без пересмотра решения нет).
_HOVER_STOP_MS: Final[int] = 700

#: Окно жеста двойного клика (мс) — общее для сворачивания пары быстрых
#: вложенных кликов и составляющих dblclick (порог браузера для detail=2).
_FAST_CLICK_WINDOW_MS: Final[int] = 500

#: Реестр триггеров сохранения (слой сохранений v8): клик с такой целью —
#: попытка сохранить состояние таблицы; исход запроса выводится первым
#: xhr/fetch-ответом после клика (успех 2xx/3xx, иначе неуспех; на конце
#: потока без ответа — неизвестно). Реестр расширяем: другие триггеры
#: добавляются сюда без смены схемы (решение владельца 2026-12-23). Кнопка
#: «Сохранить» портала не несёт ни aria-label, ни <label> — подпись приходит
#: TEXT-целью, поэтому в реестре оба вида (прогон #4, 2026-12-24: клик не
#: попадал в реестр и слой сохранений оставался инертным).
_SAVE_TRIGGER_TARGETS: Final[frozenset[tuple[TargetKind, str]]] = frozenset(
    {(TargetKind.LABEL, "Сохранить"), (TargetKind.TEXT, "Сохранить")},
)
#: HTTP-методы мутирующих запросов сохранения: чтения (GET/HEAD/OPTIONS) не
#: сопоставляются с триггером сохранения.
_SAVE_HTTP_METHODS: Final[frozenset[str]] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: Допуск расхождения часов/округления между меткой клика и сетевого запроса, мс.
_SAVE_CLOCK_SKEW_MS: Final[int] = 50
#: Окно сопоставления клика сохранения с началом сетевого запроса (или ответом,
#: когда request_t не передан), мс: просроченный немой клик не перехватывает
#: более поздний запрос.
_SAVE_RESPONSE_WINDOW_MS: Final[int] = 30_000


def _match_save_response(
    pending_saves: list[tuple[int, int | None, tuple[Target, ...]]],
    request_t: int | None,
    response_t: int | None,
) -> int | None:
    """Индекс подходящего ожидания клика-триггера для сетевого ответа (v8).

    Отбрасывает ответы запросов, начавшихся до клика, и просроченные ожидания
    старше ``_SAVE_RESPONSE_WINDOW_MS``. При известном ``request_t`` выбирает
    позднейшее допустимое ожидание (чтобы немой ранний клик не перехватывал
    ответ следующего нажатия); без ``request_t`` — старейшее допустимое (FIFO).
    """

    eligible: list[int] = []
    for pos, (_anchor, trigger_t, _targets) in enumerate(pending_saves):
        if trigger_t is not None:
            if request_t is not None:
                if request_t + _SAVE_CLOCK_SKEW_MS < trigger_t:
                    continue
                if request_t - trigger_t > _SAVE_RESPONSE_WINDOW_MS:
                    continue
            if response_t is not None:
                if response_t + _SAVE_CLOCK_SKEW_MS < trigger_t:
                    continue
                if (
                    request_t is None
                    and response_t - trigger_t > _SAVE_RESPONSE_WINDOW_MS
                ):
                    continue
        eligible.append(pos)
    if not eligible:
        return None
    return eligible[-1] if request_t is not None else eligible[0]

#: Булево choice_value — контрол-чекбокс отдаёт собственное checked-состояние
#: (choiceValue инъекции: String(before !== 'true')). Это состояние самого
#: контрола, а не значение колонки последнего открытого редактора: булев клик
#: без css-пути ячейки (чекбокс в поповере) не должен писаться в историю
#: набора чипов — цепочка запрашивала у мульти-ячейки состояние 'true' и
#: реплей срывал итерацию (прогон #4, 2026-12-24, шаг 46).
_BOOLEAN_CHOICE_VALUES: Final[frozenset[str]] = frozenset({"true", "false"})


def _option_removed(
    previous: str | tuple[str, ...], option: str
) -> str | tuple[str, ...]:
    """Состояние ячейки после снятия выбранной опции поповера (toggle-off):
    из набора чипов опция вычитается, одиночное значение обнуляется. Если
    опции в известном состоянии нет — состояние не меняется."""

    if isinstance(previous, tuple):
        remaining = tuple(item for item in previous if item != option)
    elif previous == option:
        remaining = ()
    else:
        return previous
    if not remaining:
        return ""
    if len(remaining) == 1:
        return remaining[0]
    return remaining


def _css_chain_of(targets: tuple[Target, ...]) -> str | None:
    """Извлекает структурный CSS-путь (с « > ») из списка целей шага."""

    return next(
        (
            target.value
            for target in reversed(targets)
            if target.kind is TargetKind.CSS and " > " in target.value
        ),
        None,
    )


def _same_css_element(left: tuple[Target, ...], right: tuple[Target, ...]) -> bool:
    """Указывают ли две цели на один и тот же DOM-узел по структурному
    CSS-пути (даже если динамические классы элемента, например
    ``.cell_freeze_left``, изменились между mouseover/click и dblclick)."""

    left_chain = _css_chain_of(left)
    return left_chain is not None and left_chain == _css_chain_of(right)


def _hover_matches_field(
    hover_targets: tuple[Target, ...],
    field_targets: tuple[Target, ...],
    *,
    field_css_path: str | None = None,
    editor_css_path: str | None = None,
) -> bool:
    """Наведение на само поле ввода или элемент внутри той же редактируемой
    ячейки (например, label.wrapper вокруг textarea): при активном вводе
    такое наведение не является самостоятельным шагом."""

    if field_targets:
        if hover_targets == field_targets:
            return True
        # mouseover-факт не несёт placeholder (в отличие от field_focus/
        # field_input): совпадающие цели поля без placeholder — то же поле.
        comparable_field = tuple(
            target
            for target in field_targets
            if target.kind is not TargetKind.PLACEHOLDER
        )
        if comparable_field and hover_targets == comparable_field:
            return True
    hover_chain = _css_chain_of(hover_targets)
    if hover_chain is None:
        return False
    if editor_css_path is not None and (
        hover_chain == editor_css_path
        or hover_chain.startswith(f"{editor_css_path} ")
    ):
        return True
    if field_css_path is not None and (
        hover_chain == field_css_path
        or field_css_path.startswith(f"{hover_chain} ")
        or hover_chain.startswith(f"{field_css_path} ")
    ):
        return True
    return False


def _is_fast_nested_click(pending: _PendingStep, fact: Mapping[str, object]) -> bool:
    """Условие сворачивания быстрого двойного клика с вложенными целями (2.20).

    Браузер не дал dblclick-факт (нажатия по разным узлам, оба detail=1): пара
    быстрых кликов — один жест, только если новый клик несёт тот же непустой
    текст (сравнение с любой TEXT-целью открытого клика, включая части
    конкатената и стабилизированный префикс), его css_path — собственное
    продолжение цепного CSS-кандидата pending (с « > ») через « > » (td → td > a),
    и обе метки t присутствуют при 0 ≤ дельта ≤ _FAST_CLICK_WINDOW_MS (окно
    общее с составляющими dblclick). Равные css-пути и обратное вложение (a → td)
    условию не удовлетворяют — там прежний путь двух шагов.
    """

    if pending.step_type is not StepType.CLICK:
        return False
    text = _fact_str(fact, "text")
    if text is None or not any(
        target.kind is TargetKind.TEXT and target.value == text
        for target in pending.targets
    ):
        return False
    css_path = _fact_str(fact, "css_path")
    if css_path is None or not any(
        target.kind is TargetKind.CSS
        and " > " in target.value
        and css_path.startswith(target.value + " > ")
        for target in pending.targets
    ):
        return False
    fact_t = _fact_time_of(fact)
    if fact_t is None or pending.started_t is None:
        return False
    return 0 <= fact_t - pending.started_t <= _FAST_CLICK_WINDOW_MS


def collect_steps(
    facts: Sequence[Mapping[str, object]], *, stream_from_open: bool = True
) -> tuple[Step, ...]:
    """Собирает шаги из упорядоченного потока фактов записи; чистая функция.

    Правила классификации исходов, коалесинга ввода, синтеза navigate и окно
    потока (stream_from_open) — в _classify; эта обёртка возвращает только
    шаги.
    """

    return _classify(facts, stream_from_open=stream_from_open).steps


def collect_result(
    facts: Sequence[Mapping[str, object]], *, stream_from_open: bool = True
) -> CollectionResult:
    """Как collect_steps, плюс диагностика для журнала записи: число SPA-фактов
    без открытого шага-владельца."""

    return _classify(facts, stream_from_open=stream_from_open)


def _classify(
    facts: Sequence[Mapping[str, object]], *, stream_from_open: bool
) -> CollectionResult:
    """Единый классификатор потока записи — единственный источник правил.

    Каждый неклассифицированный клик, keypress, select или drag ждёт первый
    наблюдаемый исход после себя: SPA-факт — spa, граница документов — full;
    исхода не было — none. Исход относится к последнему открытому шагу; более
    ранний открытый шаг (клик, предшествовавший вводу в поле) закрывается тем
    же исходом. Период фокуса открывается field_focus и коалесцирует снимки
    значения в один шаг type; закрывается field_end, управляющей клавишей,
    границей документов или концом потока. Серии hover и нативной прокрутки
    сворачиваются к последнему факту, wheel-серия хранит каждое событие; своё событие
    закрытия — чужое действие с исходом none: клик/select/drag/field_input/
    keypress с меткой t материализуют серию лишь при выраженной остановке —
    дельта от метки t последнего её факта до чужого действия ≥ _HOVER_STOP_MS,
    иначе транзит отбрасывается молча (follow-up D-2(iii)); факт без метки t с
    любой стороны (старые сегменты, страница не дала) — прежнее поведение.
    Наведение на само активное поле ввода или элемент его редактируемой ячейки
    при вводе/закрытии периода отбрасывается независимо от паузы. Граница документов (full, без поглощения — серии не действия)
    и конец потока (none) материализуют серию всегда, без порога; SPA и
    диагностические факты, факты другой серии и field_focus серии не рвут —
    в живом Chrome focusin всегда предшествует клику по фокусируемому
    элементу, поэтому закрытие серий на нём сломало бы правило значимости.
    Хронология шагов восстанавливается якорями фактов, открывших/обновивших
    состояние: материализации собираются с якорем и сортируются перед
    возвратом, поэтому порядок шагов повторяет порядок действий даже когда
    несколько состояний закрываются одним событием.

    Navigate-синтез соотнесён со сменой документа: поглощение границы открытым
    действием (любой граничный факт или скачок эпохи) ставит absorb_pending —
    «переход outbound уже представлен действиями»; парный doc_start той же
    смены дубля не даёт и гасит pending ОДНОКРАТНО, так что следующая
    ownerless-смена документа синтезирует navigate на общих основаниях; любой
    факт действия сбрасывает pending. Анонс стартового документа подавляется
    только в окне «поток с открытия сессии» (stream_from_open=True): первый
    doc_start такого потока — начало записи, navigate не даёт; в окне «сегмент
    после CLI-слива на start» (stream_from_open=False) позиционного правила
    нет — ведущий doc_start сегмента всегда настоящая навигация. Navigate
    даёт только doc_start (не epoch_end и не скачок эпохи) с путём формы схемы
    v1. Диагностические факты (диалог/скачивание/вкладка) и SPA без открытого
    шага шагов не создают; последний считается в orphan_spa для журнала
    записи. Идентификаторы шагов — свежие UUIDv4, уникальные в пределах
    сценария.
    """

    #: Материализации с якорями (позиция факта, открывшего/обновившего
    #: состояние): сортировка по якорю перед возвратом восстанавливает
    #: хронологию действий при общем событии закрытия.
    finished: list[tuple[int, Step, int | None, int | None]] = []
    pending: _PendingStep | None = None
    period: _FocusPeriod | None = None
    hover_targets: tuple[Target, ...] | None = None
    scroll_coords: Coords | WheelCoords | None = None
    scroll_targets: tuple[Target, ...] = ()
    hover_anchor = 0
    scroll_anchor = 0
    #: Метка t последнего факта открытой серии наведений (D-2(iii)): точка
    #: отсчёта паузы до закрывающего действия; None — метки нет (старые сегменты).
    hover_stopped_t: int | None = None
    hover_started_t: int | None = None
    scroll_started_t: int | None = None
    scroll_stopped_t: int | None = None
    last_epoch: int | None = None
    orphan_spa = 0
    #: Был ли уже хоть один факт потока (позиция внутри потока).
    seen_fact = False
    #: «Переход представлен действием»: последняя граница поглотила открытые
    #: шаги; парный doc_start той же смены дубля не даёт и гасит признак.
    absorb_pending = False
    editor_ids: dict[tuple[str, str], str] = {}
    editor_targets: dict[str, tuple[Target, ...]] = {}
    #: Последнее известное состояние ячейки-редактора: одиночная строка (v6) либо
    #: набор чипов (модель наборов 2.26) — «до» следующего действия на этом
    #: редакторе. Набор читается из факта editor_values (мульти-ячейка), строка —
    #: из editor_value (одиночная ячейка).
    editor_values: dict[str, str | tuple[str, ...]] = {}
    #: Конечное состояние чиповой ячейки (модель наборов 2.26): последний срез
    #: после мутации (факт editor_state) по идентификатору редактора — набор
    #: чипов, одиночный чип или пустота. Это after последнего действия истории
    #: — состояние, в котором ячейка остаётся после всех записанных кликов;
    #: без него цепочка не сопоставляет текущее (конечное) состояние при повторе.
    editor_final_states: dict[str, str | tuple[str, ...]] = {}
    #: Ожидания кликов-триггеров сохранения (слой сохранений v8): якорь факта,
    #: метка клика и цели. Исход выводит первый xhr/fetch-ответ после клика и
    #: переносит ожидание в resolved_saves; на конце потока без ответа —
    #: неизвестный исход.
    pending_saves: list[tuple[int, int | None, tuple[Target, ...]]] = []
    resolved_saves: list[
        tuple[int, int | None, int | None, str, tuple[Target, ...]]
    ] = []
    active_editor: str | None = None
    #: Позиция последнего клик-факта (аманд 2.20 итерации 1): составляющая,
    #: соседняя с dblclick, читается из неё, а не из pending.anchor — свёрнутый
    #: pending несёт якорь ПЕРВОГО клика пары, а сосед dblclick — второй клик.
    #: На несвёрнутых потоках совпадает с pending.anchor открытого клика и его
    #: меткой — семантика dblclick-сворачивания дословно прежняя.
    last_click_index: int | None = None

    def assign_editor(
        targets: tuple[Target, ...], fact: Mapping[str, object]
    ) -> str | None:
        editor_path = fact.get("editor_css_path")
        stable = (
            Target(TargetKind.CSS, editor_path)
            if isinstance(editor_path, str) and editor_path
            else next(
                (
                    target
                    for target in reversed(targets)
                    if target.kind is TargetKind.CSS and " > " in target.value
                ),
                None,
            )
        )
        if stable is None:
            stable = next(
                (
                    target
                    for target in targets
                    if target.kind
                    in {TargetKind.TEST_ID, TargetKind.LABEL, TargetKind.PLACEHOLDER, TargetKind.CSS}
                ),
                None,
            )
        if stable is None:
            return None
        key = (stable.kind.value, stable.value)
        if key not in editor_ids:
            digest = hashlib.sha256(f"{key[0]}\0{key[1]}".encode()).hexdigest()[:16]
            editor_ids[key] = f"editor-{digest}"
            editor_targets[editor_ids[key]] = (stable,)
        return editor_ids[key]

    def close_pending(transition: Transition | None = None) -> None:
        """Закрывает открытый клик/keypress/select/drag: с наблюдённым исходом
        (full/spa), а без исхода — остаётся none (разрешение конфликта открытых
        шагов: исход достанется последнему открытому)."""

        nonlocal pending
        if pending is None:
            return
        if transition is not None and pending.transition is Transition.NONE:
            pending.transition = transition
        finished.append(
            (pending.anchor, pending.materialize(), pending.started_t, pending.ended_t)
        )
        pending = None

    def hover_matches_active_field(
        field_targets: tuple[Target, ...],
        *,
        editor_id: str | None,
        fact: Mapping[str, object] | None = None,
    ) -> bool:
        """Проверяет, что открытая серия hover указывает на само поле или его
        редактируемую ячейку."""

        if hover_targets is None:
            return False
        cell_path = _fact_str(fact, "editor_css_path") if fact is not None else None
        if cell_path is None and editor_id is not None:
            cell_targets = editor_targets.get(editor_id, ())
            if cell_targets and cell_targets[0].kind is TargetKind.CSS:
                cell_path = cell_targets[0].value
        field_path = (
            _fact_str(fact, "css_path") if fact is not None else None
        ) or _css_chain_of(field_targets)
        return _hover_matches_field(
            hover_targets,
            field_targets,
            field_css_path=field_path,
            editor_css_path=cell_path,
        )

    def close_period(transition: Transition) -> None:
        """Закрывает период фокуса: клик до ввода — раньше шага type.

        Поле без единого кандидата цели или без значения шага type не даёт.
        """

        nonlocal period, hover_targets, hover_stopped_t
        if period is None:
            return
        close_pending()
        if period.value is not None and hover_matches_active_field(
            period.targets,
            editor_id=period.editor,
        ):
            hover_targets = None
            hover_stopped_t = None
        if period.editor is not None and period.value is not None:
            before = period.before_value
            if before is None:
                # Период type — текстовое поле, чипов не знает; набор в
                # editor_values сюда не попадает, но тип словарь общий — берём
                # только строковое состояние (иначе type-шаг получил бы набор).
                remembered = editor_values.get(period.editor, period.value)
                before = remembered if isinstance(remembered, str) else period.value
            editor_values[period.editor] = period.value
            if period.before_value is not None:
                period.before_value = before
        if period.targets and period.value is not None:
            finished.append(
                (
                    period.anchor,
                    _fresh_step(
                        StepType.TYPE,
                        targets=period.targets,
                        value=_utf8_clean(period.value),
                        before_value=(
                            _utf8_clean(period.before_value)
                            if isinstance(period.before_value, str)
                            else None
                        ),
                        editor=period.editor,
                        transition=transition,
                    ),
                    period.started_t,
                    period.ended_t,
                )
            )
        period = None

    def close_hover_series(transition: Transition, closing_t: int | None = None) -> None:
        """Материализует серию наведений последними целями её последнего факта
        и закрывает её.

        closing_t — метка t чужого действия, закрывающего серию (клик/select/
        drag/field_input/keypress); с ней серия материализуется лишь при
        выраженной остановке — дельта до метки последнего факта серии ≥
        _HOVER_STOP_MS (D-2(iii)), иначе транзит отбрасывается молча. Без меток
        с обеих сторон (закрытие границей документов или концом потока —
        closing_t не передаётся; факт без t с любой стороны: старые сегменты,
        страница не дала) — прежнее поведение: материализация.
        """

        nonlocal hover_targets, hover_stopped_t
        if hover_targets is None:
            return
        stopped_t = hover_stopped_t
        if (
            closing_t is not None
            and stopped_t is not None
            and closing_t - stopped_t < _HOVER_STOP_MS
        ):
            hover_targets = None
            hover_stopped_t = None
            return
        finished.append(
            (
                hover_anchor,
                _fresh_step(StepType.HOVER, targets=hover_targets, transition=transition),
                hover_started_t,
                stopped_t,
            )
        )
        hover_targets = None
        hover_stopped_t = None

    def close_scroll_series(transition: Transition) -> None:
        """Материализует нативную прокрутку или серию wheel-событий."""

        nonlocal scroll_coords, scroll_targets
        if scroll_coords is None:
            return
        finished.append(
            (
                scroll_anchor,
                _fresh_step(
                    StepType.SCROLL,
                    targets=scroll_targets,
                    coords=scroll_coords,
                    transition=transition,
                ),
                scroll_started_t,
                scroll_stopped_t,
            )
        )
        scroll_coords = None
        scroll_targets = ()

    def register_save_trigger(
        anchor: int, trigger_t: int | None, targets: tuple[Target, ...]
    ) -> None:
        """Регистрирует ожидание ответа на клик-триггер сохранения.

        При сворачивании быстрого двойного клика на один якорь обновляет уже
        открытое ожидание того же шага вместо создания дубля (иначе один ответ
        оставит второе ожидание со статусом unknown поверх resolved-исхода).
        """

        for pos, (existing_anchor, _existing_t, _existing_targets) in enumerate(
            pending_saves
        ):
            if existing_anchor == anchor:
                pending_saves[pos] = (anchor, trigger_t, targets)
                return
        pending_saves.append((anchor, trigger_t, targets))

    def rebind_save_anchor(old_anchor: int, new_anchor: int) -> None:
        """Переносит привязку событий сохранения при поглощении клика в dblclick."""

        if old_anchor == new_anchor:
            return
        rebound_pending: list[tuple[int, int | None, tuple[Target, ...]]] = []
        seen_new = False
        for anchor, trigger_t, targets in pending_saves:
            mapped = new_anchor if anchor == old_anchor else anchor
            if mapped == new_anchor:
                if seen_new:
                    continue
                seen_new = True
            rebound_pending.append((mapped, trigger_t, targets))
        pending_saves[:] = rebound_pending
        for pos, (anchor, trigger_t, response_t, outcome, targets) in enumerate(
            resolved_saves
        ):
            if anchor == old_anchor:
                resolved_saves[pos] = (
                    new_anchor,
                    trigger_t,
                    response_t,
                    outcome,
                    targets,
                )

    def discard_constituent_clicks(
        targets: tuple[Target, ...],
        dblclick_anchor: int,
    ) -> tuple[int | None, Transition, str | None]:
        """Сворачивает составляющие и возвращает начало жеста, исход и
        исходное булево состояние, если dblclick поглотил клик чекбокса."""

        nonlocal pending
        started_t: int | None = None
        transition = Transition.NONE
        absorbed_boolean_before: str | None = None
        remove_previous = False
        absorbed_anchors: list[int] = []
        dblclick_t = _fact_time_of(fact)
        if pending is not None:
            same_pending_node = (
                pending.targets == targets
                or (
                    _same_css_element(pending.targets, targets)
                    and (
                        dblclick_t is None
                        or pending.ended_t is None
                        or 0 <= dblclick_t - pending.ended_t <= _FAST_CLICK_WINDOW_MS
                    )
                )
            )
            if pending.step_type is StepType.CLICK and same_pending_node:
                started_t = pending.started_t
                absorbed_anchors.append(pending.anchor)
                if (
                    pending.editor is not None
                    and isinstance(pending.before_value, str)
                    and pending.before_value in _BOOLEAN_CHOICE_VALUES
                    and pending.value in _BOOLEAN_CHOICE_VALUES
                ):
                    absorbed_boolean_before = pending.before_value
                if finished and last_click_index is not None:
                    previous_anchor, previous_step, previous_started_t, previous_t = finished[-1]
                    # Составляющая, соседняя с dblclick, — ПОСЛЕДНИЙ клик-факт
                    # (аманд 2.20): на свёрнутой паре pending.anchor адресует
                    # первый клик пары, а не соседа dblclick; посторонний ранний
                    # клик не должен удовлетворять смежности и удаляться.
                    constituent = facts[last_click_index]
                    detail = constituent.get("detail")
                    constituent_t = _fact_time_of(constituent)
                    same_previous_node = (
                        previous_step.targets == targets
                        or _same_css_element(previous_step.targets, targets)
                    )
                    if (
                        previous_step.type is StepType.CLICK
                        and same_previous_node
                        and previous_step.transition is not Transition.FULL
                    ):
                        remove_previous = (
                            type(detail) is int and detail > 1
                        ) or (
                            detail is None
                            and previous_anchor + 1 == last_click_index
                            and constituent_t is not None
                            and previous_t is not None
                            and 0 <= constituent_t - previous_t <= _FAST_CLICK_WINDOW_MS
                        )
                        if remove_previous:
                            absorbed_anchors.append(previous_anchor)
                            if (
                                previous_step.editor is not None
                                and isinstance(previous_step.before_value, str)
                                and previous_step.before_value in _BOOLEAN_CHOICE_VALUES
                                and previous_step.value in _BOOLEAN_CHOICE_VALUES
                            ):
                                absorbed_boolean_before = previous_step.before_value
                            if previous_started_t is not None and (
                                started_t is None or previous_started_t < started_t
                            ):
                                started_t = previous_started_t
                            transition = previous_step.transition
                pending = None
            else:
                close_pending()
        elif finished:
            previous_anchor, previous_step, previous_started_t, previous_t = finished[-1]
            same_previous_node = (
                previous_step.targets == targets
                or _same_css_element(previous_step.targets, targets)
            )
            if (
                previous_step.type is StepType.CLICK
                and same_previous_node
                and previous_step.transition is Transition.SPA
                and (
                    dblclick_t is None
                    or previous_t is None
                    or 0 <= dblclick_t - previous_t <= _FAST_CLICK_WINDOW_MS
                )
            ):
                remove_previous = True
                absorbed_anchors.append(previous_anchor)
                if (
                    previous_step.editor is not None
                    and isinstance(previous_step.before_value, str)
                    and previous_step.before_value in _BOOLEAN_CHOICE_VALUES
                    and previous_step.value in _BOOLEAN_CHOICE_VALUES
                ):
                    absorbed_boolean_before = previous_step.before_value
                started_t = previous_started_t
                transition = Transition.SPA
        if remove_previous:
            finished.pop()
        for absorbed in absorbed_anchors:
            rebind_save_anchor(absorbed, dblclick_anchor)
        return started_t, transition, absorbed_boolean_before

    def absorb_open_steps_full() -> bool:
        """Закрывает открытые шаги, период фокуса и серии полным переходом;
        возвращает, было ли открыто ДЕЙСТВИЕ (селект/драг/клик/клавиша) —
        только оно поглощает границу как владелец перехода. Период фокуса и
        серии hover/scroll — состояния ввода и курсора, а не действия: они
        закрываются full (AD-5), но за поглощение не отвечают — смена документа
        без действия-владельца вправе дать navigate (урок 2.3 раунда 2:
        «навёл/прокрутил и ушёл в адресную строку» — обиходный поток)."""

        had_action = pending is not None
        close_pending(Transition.FULL)
        close_period(Transition.FULL)
        close_scroll_series(Transition.FULL)
        close_hover_series(Transition.FULL)
        return had_action

    for index, fact in enumerate(facts):
        fact_type = fact.get("type")
        epoch = _epoch_of(fact)
        epoch_jump = epoch is not None and last_epoch is not None and epoch != last_epoch
        if epoch is not None:
            last_epoch = epoch
        is_boundary = fact_type in _FACT_DOCUMENT_BOUNDARY
        if is_boundary or epoch_jump:
            # Граница документов закрывает все открытые шаги full: они относятся
            # к документу до границы; период фокуса — последний открытый
            # (страховка без маркеров — скачок эпохи между фактами — тот же путь).
            if absorb_open_steps_full():
                absorb_pending = True
            active_editor = None
        if is_boundary:
            if fact_type == _FACT_DOC_START:
                if stream_from_open and not seen_fact:
                    # Первый doc_start окна «поток с открытия сессии» — анонс
                    # стартового документа (начало записи): navigate не даёт.
                    pass
                elif not absorb_pending:
                    # Неучтённая смена документа без действия-владельца:
                    # адресная строка, назад/вперёд, ссылка до первого действия
                    # — синтез navigate (переход=full, целей нет). Сколько бы
                    # ownerless-смен подряд ни было — каждая даёт свой navigate;
                    # путь не формы схемы v1 шаг не даёт.
                    path = fact.get("path")
                    if isinstance(path, str) and path.startswith("/"):
                        finished.append(
                            (
                                index,
                                _fresh_step(
                                    StepType.NAVIGATE,
                                    value=_utf8_clean(path),
                                    transition=Transition.FULL,
                                ),
                                _fact_time_of(fact),
                                _fact_time_of(fact),
                            )
                        )
                # Парный приход той же смены: поглощение гасится однократно
                # (дубль «epoch_end поглотил клик + doc_start» не возникает).
                absorb_pending = False
            seen_fact = True
            continue
        if fact_type == _FACT_READY:
            seen_fact = True
            continue
        if fact_type in _FACT_DIAGNOSTIC_TYPES:
            # Диагностический факт (диалог/скачивание/вкладка): шага не даёт,
            # открытые шаги и атрибуцию переходов не трогает; сводку таких
            # событий печатает cli по потреблённому потоку.
            seen_fact = True
            continue
        if fact_type == _FACT_EDITOR_STATE:
            # Модель наборов (2.26): срез состояния чиповой ячейки после мутации.
            # Шага не даёт и открытые серии/шаги не закрывает — это состояние-
            # наблюдение. Срез обновляет и текущее известное состояние ячейки
            # (editor_values — чтобы последующие клики по опциям поповера
            # видели растущий набор чипов, а не одиночную строку), и конечное
            # after истории (editor_final_states). Идентификатор редактора тот же,
            # что у кликов: assign_editor по editor_css_path ячейки.
            seen_fact = True
            editor_state_values = fact.get("editor_values")
            if isinstance(editor_state_values, str):
                state_editor = assign_editor((), fact)
                if state_editor is not None:
                    editor_final_states[state_editor] = editor_state_values
                    editor_values[state_editor] = editor_state_values
            elif (
                isinstance(editor_state_values, list)
                and all(isinstance(item, str) for item in editor_state_values)
            ):
                state_editor = assign_editor((), fact)
                if state_editor is not None:
                    chip_tuple = tuple(editor_state_values)
                    editor_final_states[state_editor] = chip_tuple
                    editor_values[state_editor] = chip_tuple
            continue
        if fact_type == _FACT_SAVE_RESPONSE:
            # Слой сохранений v8: сопоставление мутирующего xhr/fetch-ответа с
            # открытым ожиданием клика-триггера с учётом HTTP-метода и окна
            # времени. Транспортный факт не меняет seen_fact (чтобы сетевой
            # шум до doc_start не синтезировал ложный navigate).
            status = fact.get("status")
            if "method" in fact:
                method = fact.get("method")
                if not isinstance(method, str) or method.upper() not in _SAVE_HTTP_METHODS:
                    continue
            if pending_saves and type(status) is int:
                response_t = _fact_time_of(fact)
                request_t = _fact_int_field(fact, "request_t")
                match_pos = _match_save_response(pending_saves, request_t, response_t)
                if match_pos is not None:
                    anchor, trigger_t, targets = pending_saves.pop(match_pos)
                    outcome = "success" if 200 <= status < 400 else "failure"
                    resolved_saves.append(
                        (anchor, trigger_t, response_t, outcome, targets)
                    )
            continue
        if fact_type == _FACT_SPA:
            if pending is None:
                orphan_spa += 1  # SPA без действия-владельца — для журнала записи
            close_pending(Transition.SPA)
            # SPA не рвёт период фокуса: границы — только конец фокуса,
            # управляющая клавиша и документ. SPA без открытого шага шага не
            # даёт (схема v1 не имеет представления); атрибуцию переходов
            # (pending поглощения) он не меняет.
        elif fact_type == _FACT_CLICK:
            targets = _interaction_targets(fact)
            if targets:
                # Правило значимости наведения перед кликом (решение
                # CHECKPOINT-опроса 2026-11-20, вариант «в»): серия к тем же
                # целям отбрасывается — клик сам достигает hover-состояния при
                # реплее; другие цели — серия материализуется своим событием
                # закрытия (исхода между наведением и кликом не было — none),
                # а не чужой границей после клика. Сравнение — по виду целей
                # без учёта счётчика совпадений текста и текстовых частей:
                # hover-факт ни того, ни другого не несёт (подсчёт на
                # mouseover-потоке недопустим), и равенство кортежей при
                # демотации клика должно сохраняться (follow-up D-1/D-2,
                # ревью; части — D-1(4)). Правило применено
                # до порога остановки и независимо от меток t (D-2(iii)):
                # равные цели отбрасываются при любой дельте. Для иных целей
                # серия закрывается порогом транзита (метка клика против
                # метки последнего наведения серии).
                hover_view = _interaction_targets(
                    {**fact, "text_matches": None, "text_parts": None}
                )
                if hover_targets is not None and (
                    hover_targets == hover_view
                    or _same_css_element(hover_targets, hover_view)
                ):
                    hover_targets = None
                    hover_stopped_t = None
                else:
                    close_hover_series(Transition.NONE, closing_t=_fact_time_of(fact))
                # Серия прокрутки закрывается кликом всегда: scroll ложится
                # перед кликом и чужой исход границы после клика не получает.
                close_scroll_series(Transition.NONE)
                choice_value = _fact_str(fact, "choice_value")
                choice_before = _fact_str(fact, "choice_before")
                own_editor = (
                    assign_editor(targets, fact)
                    if isinstance(fact.get("editor_css_path"), str)
                    else None
                )
                boolean_choice = choice_value in _BOOLEAN_CHOICE_VALUES
                # Булев клик, не изменивший состояние чекбокса (before == after,
                # например клик по обёртке label без переключения input), — не
                # переход редактора: иначе в историю ложится ложная пара
                # false→false и реплей повторно переключает чекбокс. Внутри
                # редактируемой ячейки (.cell_editable) сам сырой клик по
                # обёртке также не материализуется: при повторе клик в центр
                # label переключает input до шага цепочки и сдвигает состояние
                # чекбокса на всех итерациях.
                boolean_noop = (
                    boolean_choice
                    and choice_before is not None
                    and choice_before == choice_value
                )
                drop_boolean_noop = boolean_noop and own_editor is not None
                # Сворачивание быстрого двойного клика с вложенными целями
                # (2.20): пара жестовых кликов без dblclick-факта — один шаг.
                # Открытый CLICK отбрасывается без материализации; переживший
                # шаг несёт цели второго клика, якорь и начало жеста — первого,
                # конец — второго. Исход между нажатиями уже закрыл бы pending,
                # поэтому атрибуция AD-5 ниже не меняется. Отбрасываемый булев
                # noop в ячейке не поглощает чужой открытый pending.
                click_anchor = index
                click_started_t = _fact_time_of(fact)
                if (
                    not drop_boolean_noop
                    and pending is not None
                    and _is_fast_nested_click(pending, fact)
                ):
                    click_anchor = pending.anchor
                    click_started_t = pending.started_t
                    pending = None
                close_pending()  # исходов не наблюдалось — остаётся none
                if not drop_boolean_noop and any(
                    (target.kind, target.value) in _SAVE_TRIGGER_TARGETS
                    for target in targets
                ):
                    register_save_trigger(
                        click_anchor, _fact_time_of(fact), tuple(targets)
                    )
                if own_editor is not None:
                    active_editor = own_editor
                elif choice_value is None and fact.get("choice_list") is not True:
                    active_editor = None
                # Шаг привязывается к редактору отдельно от продолжения: свой
                # css-путь ячейки главнее; именованная опция (или открытие
                # choice_list) продолжает последнего открытого редактора; обычный
                # клик и булев чекбокс без пути ячейки редактору не привязываются,
                # при этом булев клик active_editor не гасит — поповер по-прежнему
                # принадлежит последнему открытому редактору (прогон #4, 2026-12-24).
                if own_editor is not None:
                    step_editor = own_editor
                elif boolean_choice or (
                    choice_value is None and fact.get("choice_list") is not True
                ):
                    step_editor = None
                else:
                    step_editor = active_editor
                editor_value = fact.get("editor_value")
                # Модель наборов (2.26): набор чипов мульти-ячейки (факт
                # editor_values) важнее editor_value-склейки — он и есть
                # состояние ячейки как множества. Одиночная ячейка набора не
                # даёт (null), и состояния по-прежнему ведёт editor_value.
                editor_values_fact = fact.get("editor_values")
                chip_set = (
                    tuple(editor_values_fact)
                    if step_editor is not None
                    and isinstance(editor_values_fact, list)
                    and all(isinstance(item, str) for item in editor_values_fact)
                    else None
                )
                if step_editor is not None:
                    if chip_set is not None:
                        editor_values[step_editor] = chip_set
                    elif isinstance(editor_value, str):
                        editor_values[step_editor] = editor_value
                # Стирание — член цепочки значений (2.26/AC5): клик по крестику
                # очистки внутри ячейки обнуляет редактор, хотя контролом выбора
                # не является и choice_value не несёт. Без этой ветки пустое
                # состояние в историю не попадает и повтор не умеет его вернуть.
                clears_editor = (
                    step_editor is not None
                    and choice_value is None
                    and fact.get("editor_clear") is True
                )
                step_value: str | None = choice_value
                if step_value is None and clears_editor:
                    step_value = ""
                if boolean_noop:
                    step_value = None
                if not drop_boolean_noop:
                    previous_state: str | tuple[str, ...] | None = None
                    removed_state: str | tuple[str, ...] | None = None
                    if (
                        fact.get("choice_checked") is True
                        and not boolean_choice
                        and step_editor is not None
                        and choice_value is not None
                    ):
                        known = editor_values.get(step_editor)
                        previous_state = known if known is not None else choice_value
                        removed_state = _option_removed(previous_state, choice_value)
                        if isinstance(removed_state, str):
                            step_value = removed_state
                    changes_value = step_value is not None
                    before_value: str | tuple[str, ...] | None = None
                    if changes_value and step_editor is not None:
                        if previous_state is not None:
                            before_value = previous_state
                        elif choice_before is not None:
                            before_value = choice_before
                        elif chip_set is not None:
                            # Мульти-ячейка: «до» — набор чипов до мутации, а не
                            # склейка их текста; повтор сопоставляет его с состоянием
                            # ячейки как множеством (select_history_value).
                            before_value = chip_set
                        else:
                            before_value = editor_values.get(step_editor, step_value)
                        if removed_state is not None:
                            editor_values[step_editor] = removed_state
                        elif (
                            not boolean_choice
                            and step_value
                            and isinstance(before_value, tuple)
                        ):
                            # Добавление опции в известную мульти-ячейку до прихода
                            # очередного editor_state: удерживаем растущий набор, а
                            # не затираем его одиночной строкой.
                            editor_values[step_editor] = (
                                before_value
                                if step_value in before_value
                                else (*before_value, step_value)
                            )
                        else:
                            editor_values[step_editor] = (
                                step_value if step_value is not None else ""
                            )
                    pending = _PendingStep(
                        step_type=StepType.CLICK,
                        targets=targets,
                        key=None,
                        value=step_value if step_editor is not None else None,
                        before_value=before_value,
                        editor=step_editor if changes_value else None,
                        anchor=click_anchor,
                        started_t=click_started_t,
                        ended_t=_fact_time_of(fact),
                    )
                    last_click_index = index
            # клик без единого кандидата цели пропускается: шага из него не
            # собрать, открытые серии и шаги им не тронуты
        elif fact_type == _FACT_DOUBLE_CLICK:
            targets = _interaction_targets(fact)
            if targets:
                hover_view = _interaction_targets(
                    {**fact, "text_matches": None, "text_parts": None}
                )
                if hover_targets is not None and (
                    hover_targets == hover_view
                    or _same_css_element(hover_targets, hover_view)
                ):
                    hover_targets = None
                    hover_stopped_t = None
                else:
                    close_hover_series(Transition.NONE, closing_t=_fact_time_of(fact))
                close_scroll_series(Transition.NONE)
                constituent_t, constituent_transition, absorbed_boolean_before = (
                    discard_constituent_clicks(targets, index)
                )
                active_editor = (
                    assign_editor(targets, fact)
                    if isinstance(fact.get("editor_css_path"), str)
                    else None
                )
                if absorbed_boolean_before is not None and active_editor is not None:
                    # Двойной клик по инлайновому чекбоксу ячейки дважды
                    # переключает input (false→true→false) без итоговой смены
                    # состояния: составляющий клик уже поглощён, сам
                    # double_click не материализуется, память редактора
                    # возвращается к исходному состоянию.
                    editor_values[active_editor] = absorbed_boolean_before
                else:
                    editor_value = fact.get("editor_value")
                    editor_values_fact = fact.get("editor_values")
                    if active_editor is not None:
                        if isinstance(editor_values_fact, list) and all(
                            isinstance(item, str) for item in editor_values_fact
                        ):
                            editor_values[active_editor] = tuple(editor_values_fact)
                        elif isinstance(editor_value, str):
                            editor_values[active_editor] = editor_value
                    pending = _PendingStep(
                        step_type=StepType.DOUBLE_CLICK,
                        targets=targets,
                        key=None,
                        anchor=index,
                        started_t=(
                            constituent_t
                            if constituent_t is not None
                            else _fact_time_of(fact)
                        ),
                        ended_t=_fact_time_of(fact),
                        transition=constituent_transition,
                    )
        elif fact_type == _FACT_DIALOG_RESULT:
            accepted = fact.get("accepted")
            raw_value = fact.get("value")
            if type(accepted) is bool:
                close_period(Transition.NONE)
                close_hover_series(Transition.NONE)
                close_scroll_series(Transition.NONE)
                close_pending()
                pending = _PendingStep(
                    step_type=StepType.DIALOG,
                    targets=(),
                    key="Enter" if accepted else "Escape",
                    value=_utf8_clean(raw_value) if isinstance(raw_value, str) else None,
                    anchor=index,
                    started_t=_fact_time_of(fact),
                    ended_t=_fact_time_of(fact),
                )
        elif fact_type == _FACT_SELECT:
            select_targets = _targets_of(fact, _SELECT_TARGET_PRIORITY)
            raw_value = fact.get("value")
            if select_targets and isinstance(raw_value, str) and raw_value:
                # Открытый select ждёт исхода как клик/клавиша (AD-5); value —
                # element.value дословно (значение опции, контракт схемы v1).
                # Select без единого кандидата цели или с пустым значением
                # форму схемы v1 не проходит — факт пропускается, остальные
                # факты не затронуты. Серия наведений закрывается порогом
                # транзита (D-2(iii): метка select против метки последнего
                # наведения серии).
                close_hover_series(Transition.NONE, closing_t=_fact_time_of(fact))
                close_scroll_series(Transition.NONE)
                close_pending()
                editor = assign_editor(select_targets, fact)
                raw_before = fact.get("before_value")
                before_value = (
                    raw_before
                    if isinstance(raw_before, str)
                    else editor_values.get(editor, raw_value) if editor is not None else None
                )
                if editor is not None:
                    editor_values[editor] = raw_value
                pending = _PendingStep(
                    step_type=StepType.SELECT_OPTION,
                    targets=select_targets,
                    key=None,
                    value=_utf8_clean(raw_value),
                    before_value=before_value,
                    editor=editor,
                    anchor=index,
                    started_t=_fact_time_of(fact),
                    ended_t=_fact_time_of(fact),
                )
        elif fact_type == _FACT_DRAG:
            drag_coords = _drag_coords_of(fact)
            if drag_coords is not None:
                # Пара dragstart/dragend уже свернута страницей в один факт;
                # открытый drag ждёт исхода как действие (AD-5). Битый факт
                # (координаты — не четверка целых) пропускается молча. Серия
                # наведений закрывается порогом транзита (D-2(iii)).
                close_hover_series(Transition.NONE, closing_t=_fact_time_of(fact))
                close_scroll_series(Transition.NONE)
                close_pending()
                pending = _PendingStep(
                    step_type=StepType.DRAG_AND_DROP,
                    targets=(),
                    key=None,
                    coords=drag_coords,
                    anchor=index,
                    started_t=_fact_time_of(fact),
                    ended_t=_fact_time_of(fact),
                )
        elif fact_type == _FACT_HOVER:
            hover_candidates = _interaction_targets(fact)
            if hover_candidates:
                # Серия наведений сворачивается к последним целям: якорь
                # освежается каждым фактом серии; факт без единого кандидата
                # пропускается молча, сери не мешая. Метка t серии — метка
                # ПОСЛЕДНЕГО её факта (D-2(iii)): порог меряет паузу после
                # последнего наведения до чужого действия.
                if hover_targets is None:
                    hover_started_t = _fact_time_of(fact)
                hover_targets = hover_candidates
                hover_anchor = index
                hover_stopped_t = _fact_time_of(fact)
        elif fact_type == _FACT_WHEEL:
            wheel_event = _wheel_event_of(fact)
            if wheel_event is not None:
                targets = _interaction_targets(fact)
                events: tuple[WheelEvent, ...] = ()
                if isinstance(scroll_coords, WheelCoords):
                    events = scroll_coords.events
                else:
                    close_scroll_series(Transition.NONE)
                if scroll_coords is None:
                    scroll_started_t = _fact_time_of(fact)
                scroll_coords = WheelCoords(events=events + (wheel_event,))
                scroll_targets = targets
                scroll_anchor = index
                scroll_stopped_t = _fact_time_of(fact)
        elif fact_type == _FACT_SCROLL:
            point_x = fact.get("x")
            point_y = fact.get("y")
            if type(point_x) is int and type(point_y) is int:
                targets = _interaction_targets(fact)
                if scroll_coords is not None and (
                    not isinstance(scroll_coords, Coords) or targets != scroll_targets
                ):
                    close_scroll_series(Transition.NONE)
                if scroll_coords is None:
                    scroll_started_t = _fact_time_of(fact)
                scroll_coords = Coords(x=point_x, y=point_y)
                scroll_targets = targets
                scroll_anchor = index
                scroll_stopped_t = _fact_time_of(fact)
        elif fact_type == _FACT_FIELD_FOCUS:
            # Повторное открытие поверх открытого периода отбрасывает старый:
            # штатно focusout всегда предшествует следующему focusin. Серии
            # hover/scroll focusin НЕ закрывает: в живом Chrome focusin всегда
            # предшествует клику по фокусируемому элементу, и закрытие здесь
            # лишило бы правило значимости наведения перед кликом шанса
            # сравнить цели (поток hover(X), field_focus, click(X) обиходен).
            initial_value = fact.get("value")
            targets = _targets_of(fact, _FIELD_TARGET_PRIORITY)
            period = _FocusPeriod(
                targets=targets,
                anchor=index,
                started_t=_fact_time_of(fact),
                ended_t=_fact_time_of(fact),
                before_value=initial_value if isinstance(initial_value, str) else None,
                editor=assign_editor(targets, fact),
            )
            if isinstance(fact.get("editor_css_path"), str):
                active_editor = period.editor
        elif fact_type == _FACT_FIELD_INPUT:
            value = fact.get("value")
            if isinstance(value, str):
                input_targets = (
                    period.targets
                    if period is not None
                    else _targets_of(fact, _FIELD_TARGET_PRIORITY)
                )
                if hover_targets is not None:
                    if hover_matches_active_field(
                        input_targets,
                        editor_id=period.editor if period is not None else None,
                        fact=fact,
                    ):
                        hover_targets = None
                        hover_stopped_t = None
                    else:
                        close_hover_series(
                            Transition.NONE, closing_t=_fact_time_of(fact)
                        )
                if period is None:
                    # Неявный период: фокус старше потока (автофокус до старта
                    # записи, возобновление stop→start, продолжение после
                    # управляющей клавиши) — факты field_focus могли не дожить;
                    # снимок самодостаточен и открывает период своим дескриптором.
                    period = _FocusPeriod(
                        targets=input_targets,
                        anchor=index,
                        started_t=_fact_time_of(fact),
                        ended_t=_fact_time_of(fact),
                        editor=assign_editor(input_targets, fact),
                    )
                    if isinstance(fact.get("editor_css_path"), str):
                        active_editor = period.editor
                else:
                    period.anchor = index  # снимок несёт позицию периода
                period.value = value  # последний снимок до границы
                fact_t = _fact_time_of(fact)
                if fact_t is not None:
                    period.ended_t = fact_t
        elif fact_type == _FACT_FIELD_END:
            fact_t = _fact_time_of(fact)
            if period is not None and fact_t is not None:
                period.ended_t = fact_t
            close_period(Transition.NONE)
        elif fact_type == _FACT_KEY:
            key_value = fact.get("key")
            if isinstance(key_value, str) and key_value and key_value in _CONTROL_KEYS:
                # Управляющая клавиша рвёт период фокуса и даёт отдельный
                # keypress, ожидающий своего исхода; открытые серии — её
                # событие закрытия (исходов между ними не было). Наведение на
                # само закрываемое поле/ячейку отбрасывается; прочие серии
                # проверяются общим порогом транзита по метке клавиши (без t —
                # прежнее поведение).
                if period is not None and hover_matches_active_field(
                    period.targets,
                    editor_id=period.editor,
                ):
                    hover_targets = None
                    hover_stopped_t = None
                close_period(Transition.NONE)
                close_hover_series(Transition.NONE, closing_t=_fact_time_of(fact))
                close_scroll_series(Transition.NONE)
                close_pending()
                active_editor = None
                pending = _PendingStep(
                    step_type=StepType.KEYPRESS,
                    targets=(),
                    key=_utf8_clean(key_value),
                    anchor=index,
                    started_t=_fact_time_of(fact),
                    ended_t=_fact_time_of(fact),
                )
            # прочие клавиши (буквы, стрелки) коалесинг не рвут и шагов не дают
        # Диагностические факты (диалог/скачивание/вкладка) сюда не доходят ни
        # по одной ветке — шагов не создают; факт действия показывает, что
        # поглощённый переход относится к прошлой смене документа: следующий
        # doc_start вправе синтезировать navigate на общих основаниях.
        if fact_type in _FACT_ACTION_TYPES:
            absorb_pending = False
        seen_fact = True
    close_pending()
    close_period(Transition.NONE)
    close_scroll_series(Transition.NONE)
    close_hover_series(Transition.NONE)
    ready_times = [
        value
        for fact in facts
        if fact.get("type") == _FACT_READY
        if (value := _fact_time_of(fact)) is not None
    ]
    sorted_finished = sorted(finished, key=lambda item: item[0])
    anchor_positions = {
        anchor: position for position, (anchor, *_rest) in enumerate(sorted_finished)
    }
    steps: list[Step] = []
    for position, (anchor, step, started_t, ended_t) in enumerate(sorted_finished):
        if step.type is not StepType.NAVIGATE and step.transition is Transition.FULL:
            boundary_t = next(
                (
                    value
                    for fact in facts[anchor + 1 :]
                    if fact.get("type") == _FACT_DOC_START
                    if (value := _fact_time_of(fact)) is not None
                ),
                None,
            )
            if boundary_t is not None:
                ended_t = max(ended_t or boundary_t, boundary_t)
        ready_t = next(
            (value for value in ready_times if ended_t is not None and value >= ended_t),
            None,
        )
        # Если несколько быстрых шагов делят одну общую метку FACT_READY,
        # шаг заканчивается не позже начала следующего шага (и не раньше
        # собственного ended_t): иначе перекрывающиеся интервалы считаются
        # многократно и суммарный scenario.duration_ms завышается в разы.
        effective_end_t = ready_t
        if effective_end_t is not None and ended_t is not None:
            next_started_t = next(
                (
                    cand_started_t
                    for _a, _s, cand_started_t, _e in sorted_finished[position + 1 :]
                    if cand_started_t is not None
                ),
                None,
            )
            if next_started_t is not None and next_started_t < effective_end_t:
                effective_end_t = max(ended_t, next_started_t)
        duration_ms = (
            float(max(0, effective_end_t - started_t))
            if started_t is not None and effective_end_t is not None
            else None
        )
        steps.append(replace(step, duration_ms=duration_ms))
    #: События сохранения по якорю триггера: разрешённые ответом и оставшиеся
    #: ожидания с неизвестным исходом; порядок — хронологический по якорю.
    #: Якоря без материализованного шага не попадают в saves — шаг обязан быть
    #: валидным индексом 0..len(steps)-1 (инвариант _parse_saves).
    save_rows: dict[int, tuple[int | None, int | None, str, tuple[Target, ...]]] = {
        anchor: (trigger_t, response_t, outcome, targets)
        for anchor, trigger_t, response_t, outcome, targets in resolved_saves
    }
    for anchor, trigger_t, targets in pending_saves:
        save_rows.setdefault(anchor, (trigger_t, None, "unknown", targets))
    saves = tuple(
        SaveEvent(
            step=anchor_positions[anchor],
            targets=targets,
            timestamp=float(response_t if response_t is not None else (trigger_t or 0.0)),
            outcome=outcome,
        )
        for anchor, (trigger_t, response_t, outcome, targets) in sorted(save_rows.items())
        if anchor in anchor_positions
    )
    return CollectionResult(
        tuple(steps),
        orphan_spa,
        tuple(editor_targets.items()),
        tuple(editor_final_states.items()),
        saves,
    )
