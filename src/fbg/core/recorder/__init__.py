"""Чистый сборщик записи: сырые факты биндинга → шаги схемы v6.

Единственный автор шагов записи (spine): доступ к Playwright отсутствует —
вход и выход только данные. Вход — упорядоченный поток фактов транспортного
слоя platform.session (dict из JSON пачек record-биндинга и SPA-маркеров,
порядок прибытия CDP сохранён); выход — иммутабельные Step/Scenario models.
Классификация transition — по наблюдаемому исходу (AD-5): SPA-факт после клика
или keypress → spa; граница документов (маркер epoch_end от флуша перед
выгрузкой, маркер doc_start нового документа или скачок эпохи между фактами)
→ full; исход не наблюдался → none. Страница отдаёт сырые факты, решения —
здесь (spine): коалесинг периодов фокуса в шаги type и управляющие клавиши в
keypress живут только в этом модуле.

Перехват пули: клик и ввод текста. Цели шага — упорядоченный targets[] (AD-6):
сборщик перебирает вид-ключи дескриптора по фиксированному плану приоритетов,
каждый валидный кандидат пишет своей целью (dedup пар (kind, value)), пустой
итог факт шага не даёт. Планы зафиксированы осмотром SUT (2026-11-21; Decision
эпика «приоритеты атрибутов фиксируются внутри высокорисковой истории»):
data-testid на портале не встречается, предковые aria-label висят на крупных
контейнерах, элементы без семантики терялись молча. Клик/наведение —
test-id → текстовые части конкатената при единственном совпадении (D-1(4)) →
text при единственном совпадении текста на странице → сразу за ним
стабилизированный префикс (D-2(vi)) → label → css →
полный text при неоднозначности → стабилизированный префикс рядом с ним →
css-путь (label страница ставит только при пустом тексте — overscope-защита
меток nav/диалогов; счётчик совпадений, css-путь и текстовые части ставит
страница, follow-up D-1/D-2 и D-1(4)); поле —
test-id → label → placeholder → css самого input (текст поля не собирается
принципиально); select — test-id → label → css. Период фокуса
(field_focus … граница) коалесцирует
последний снимок значения в один шаг type; границы периода — field_end,
управляющая клавиша Enter/Escape/Tab, doc_start/epoch_end/скачок эпохи. Value
шага type — последний снимок значения до границы; немедленная доставка каждого
input гарантирует, что навигация посреди ввода ничего не теряет. Управляющие
клавиши дают отдельный keypress с key дословно; прочие клавиши (буквы, стрелки)
коалесинг не рвут и шагов не дают. Клики и типы без единого кандидата цели шаг
не дают — факт пропускается, остальные факты потока не затрагиваются.

Эпоха документа: скрипт record нумерует документы (sessionStorage); каждый новый
документ анонсирует себя маркером doc_start — надёжный сигнал границы (вызовы
биндинга из pagehide конвейером CDP не доставляются, проверено на живом Chrome);
флуш перед выгрузкой с маркером epoch_end остаётся механикой буфера (AD-4) и
классифицируется как та же граница, если конвейер его донёс. Страховка без
маркеров — скачок эпохи между фактами страницы (SPA-маркер транспорта приходит
без эпохи и границей не считается); исходом
предшествующих открытых шагов считается первый из наблюдённых фактов границы —
«исход достаётся последнему открытому шагу»: последний открытый шаг (период
фокуса либо свежий клик/keypress) получает исход напрямую, более ранние
открытые шаги закрываются тем же исходом, поскольку относятся к документу до
границы.

Navigate-синтез на границах: doc_start нового документа несёт путь (pathname +
search); если у смены документа нет записанного действия-владельца, сборщик
синтезирует Step(NAVIGATE, targets=(), value=путь, transition=full) — это
адресная строка, назад/вперёд браузера и переход по ссылке до первого действия.
Атрибуция соотнесена со сменой документа, а не с позицией в потоке: поглощение
границы открытым действием ставит признак «переход представлен действием»
(absorb_pending), который гасится однократно парным doc_start той же смены —
двойного представления «epoch_end поглотил клик + doc_start дал бы navigate»
не возникает; doc_start без поглощения — владелец не нужен, navigate
синтезируется, сколько бы ownerless-смен документа подряд ни было. Анонс
стартового документа (первый doc_start окна «поток с открытия сессии»,
stream_from_open=True) navigate не создаёт — начало записи; в окне «сегмент
после CLI-слива на start» (stream_from_open=False) ведущий doc_start всегда
настоящая навигация и синтезирует navigate на общих основаниях. Navigate даёт
только doc_start нового документа: epoch_end и скачок эпохи шагов navigate не
создают; путь без формы схемы v1 (не начинается с '/') шаг не даёт.
SPA-переход без действия-владельца шагом не выражается (схема v1 не имеет
представления) — считается в orphan_spa результата для журнала записи cli;
диагностические факты (открытие диалога/скачивание/вкладка) шагов не создают;
факт dialog_result становится шагом dialog с фактическим ответом пользователя.
"""

from __future__ import annotations

import hashlib
import math
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final, TypeGuard

from fbg.models.scenario import (
    Coords,
    DragCoords,
    Editor,
    Scenario,
    Step,
    StepType,
    Target,
    TargetKind,
    Transition,
    ValueChange,
    Viewport,
    WheelCoords,
    WheelEvent,
)

#: Типы фактов потока записи (формат пачек биндинга — интерфейсная деталь
#: platform; контрактами spine AD-11 эти формы не делает).
_FACT_CLICK: Final[str] = "click"
_FACT_DOUBLE_CLICK: Final[str] = "dblclick"
_FACT_FIELD_FOCUS: Final[str] = "field_focus"
_FACT_FIELD_INPUT: Final[str] = "field_input"
_FACT_FIELD_END: Final[str] = "field_end"
_FACT_KEY: Final[str] = "key"
_FACT_SELECT: Final[str] = "select"
_FACT_HOVER: Final[str] = "hover"
_FACT_SCROLL: Final[str] = "scroll"
_FACT_WHEEL: Final[str] = "wheel"
_FACT_DRAG: Final[str] = "drag"
_FACT_SPA: Final[str] = "spa"
_FACT_EPOCH_END: Final[str] = "epoch_end"
_FACT_DOC_START: Final[str] = "doc_start"

#: Диагностические факты записи: открытие нативного диалога ({method}), скачивание
#: и вторая вкладка шагов не создают; исход dialog_result становится шагом dialog.
#: URL скачивания/вкладки и сообщение диалога не пишутся. SPA без владельца шагом не
#: выражается (схема v1 не имеет представления) — он считается в orphan_spa.
_FACT_DIALOG: Final[str] = "dialog"
_FACT_DIALOG_RESULT: Final[str] = "dialog_result"
_FACT_DOWNLOAD: Final[str] = "download"
_FACT_TAB: Final[str] = "tab"

#: Публичные имена диагностических типов для потребителей журнала записи (cli):
#: строки значений поля type в потоке фактов; внутренние _FACT_* не экспортируются.
FACT_DIAGNOSTIC_DIALOG: Final[str] = _FACT_DIALOG
FACT_DIAGNOSTIC_DOWNLOAD: Final[str] = _FACT_DOWNLOAD
FACT_DIAGNOSTIC_TAB: Final[str] = _FACT_TAB
FACT_READY: Final[str] = "ready"
_FACT_READY: Final[str] = FACT_READY

#: Факты действий пользователя — владельцев поглощения границы перехода
#: (hover/scroll — состояния курсора и прокрутки, а не действия): любой из них
#: показывает, что поглощённый переход уже принадлежит прошлой смене документа —
#: следующий doc_start вправе синтезировать navigate на общих основаниях.
_FACT_ACTION_TYPES: Final[frozenset[str]] = frozenset(
    {
        _FACT_CLICK,
        _FACT_DOUBLE_CLICK,
        _FACT_DIALOG_RESULT,
        _FACT_FIELD_FOCUS,
        _FACT_FIELD_INPUT,
        _FACT_FIELD_END,
        _FACT_KEY,
        _FACT_SELECT,
        _FACT_DRAG,
    }
)

#: Факты границы документов: новый документ анонсирует себя (надёжно), флуш
#: перед выгрузкой помечает смерть документа (best-effort, R-9).
_FACT_DOCUMENT_BOUNDARY: Final[frozenset[str]] = frozenset(
    {_FACT_DOC_START, _FACT_EPOCH_END}
)

#: Диагностические факты потока записи: сборщик молча пропускает их (шагов
#: нет, открытые шаги и атрибуция переходов не затронуты); сводку печатает cli.
_FACT_DIAGNOSTIC_TYPES: Final[frozenset[str]] = frozenset(
    {_FACT_DIALOG, _FACT_DOWNLOAD, _FACT_TAB}
)

#: Управляющие клавиши (AD-6): завершают шаг type и дают отдельный keypress.
#: Значения — KeyboardEvent.key дословно (канон клавиши Escape — «Escape»).
_CONTROL_KEYS: Final[frozenset[str]] = frozenset({"Enter", "Escape", "Tab"})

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

#: Кап текстовых частей конкатената в факте клика (follow-up D-1(4)): страницу
#: пишет не более четырёх первых в порядке DOM непустых текстов прямых детей;
#: разбор повторяет кап (лишние части кандидатов не дают) для единообразия
#: с источником. Длина каждой части ограничена 200 символами на странице,
#: как полный text.
_TEXT_PARTS_MAX: Final[int] = 4

#: Приоритет сборки целей клика/наведения решён follow-up D-1/D-2 (решение
#: владельца 2026-11-21), D-2(vi) и D-1(4), собран в _interaction_targets: порядок
#: test-id → уникальные текстовые части конкатената → text при ≤ 1 совпадении
#: → его стабилизированный префикс → label
#: → css → демотированный text → тот же префикс рядом с ним → css-путь.
#: Часть-дизамбигуатор строки switcher завершает перебор раньше полного
#: text-конкатената, жгущего полный таймаут готовности (D-1(4)).
#: Семантические кандидаты идут раньше структурных (AD-6), неоднозначный text
#: уступает им место (strict mode violation Playwright при реплее), а
#: classless-элемент закрывается css-путём.

#: План приоритетов: последовательность пар «ключ факта → вид цели».
_TargetPriority = tuple[tuple[str, TargetKind], ...]

#: Приоритет целей поля ввода для шага type (AD-6): текст поля не собирается
#: принципиально, опознаваемые опоры — атрибуты, подпись и css самого input
#: (fill по обёртке невозможен — урок 2.2).
_FIELD_TARGET_PRIORITY: Final[_TargetPriority] = (
    ("test_id", TargetKind.TEST_ID),
    ("label", TargetKind.LABEL),
    ("placeholder", TargetKind.PLACEHOLDER),
    ("css", TargetKind.CSS),
    ("css_path", TargetKind.CSS),
)

#: Приоритет целей select для шага select_option (AD-6): реплей вызывает
#: locator.select_option на самом <select>, поэтому цели — собственные
#: атрибуты селекта и css самого элемента; placeholder и текст опций целями
#: не собираются.
_SELECT_TARGET_PRIORITY: Final[_TargetPriority] = (
    ("test_id", TargetKind.TEST_ID),
    ("label", TargetKind.LABEL),
    ("css", TargetKind.CSS),
    ("css_path", TargetKind.CSS),
)


class RecorderError(RuntimeError):
    """Отказ сборщика записи: пустой набор шагов или неверный start_path."""


def _fresh_step(
    step_type: StepType,
    *,
    targets: tuple[Target, ...] = (),
    value: str | None = None,
    key: str | None = None,
    coords: Coords | WheelCoords | DragCoords | None = None,
    before_value: str | None = None,
    editor: str | None = None,
    transition: Transition = Transition.NONE,
) -> Step:
    """Шаг модели со свежим UUIDv4 — единая точка порождения идентификаторов
    шага (идентификаторы уникальны в пределах сценария)."""

    return Step(
        id=str(uuid.uuid4()),
        type=step_type,
        targets=targets,
        value=value,
        key=key,
        coords=coords,
        before_value=before_value,
        editor=editor,
        transition=transition,
    )


@dataclass
class _PendingStep:
    """Открытый шаг, ожидающий классификации первым наблюдаемым исходом (AD-5).

    Хранит ещё не закрытый click (с упорядоченными целями), keypress (с
    дословной клавишей, без целей), select (цели + значение опции) либо drag
    (координаты переноса, без целей); при появлении исхода превращается в Step.
    Якорь — позиция факта, открывшего шаг: хронология материализации (шаги
    идут в порядке действий даже при общем событии закрытия).
    """

    step_type: StepType
    targets: tuple[Target, ...]
    key: str | None
    value: str | None = None
    coords: Coords | WheelCoords | DragCoords | None = None
    before_value: str | None = None
    editor: str | None = None
    transition: Transition = Transition.NONE
    anchor: int = 0
    started_t: int | None = None
    ended_t: int | None = None

    def materialize(self) -> Step:
        """Собирает иммутабельный шаг модели со свежим UUIDv4."""

        return _fresh_step(
            self.step_type,
            targets=self.targets,
            value=self.value,
            key=self.key,
            coords=self.coords,
            before_value=self.before_value,
            editor=self.editor,
            transition=self.transition,
        )


@dataclass
class _FocusPeriod:
    """Открытый период фокуса поля: копит последний снимок значения до границы.

    Цели фиксируются дескриптором открытия периода (field_focus или
    самодостаточный field_input); поле без единого кандидата цели шага type не
    даёт — значение такого периода нигде не сохраняется. Якорь освежается
    каждым снимком значения: шаг type представляет состояние поля на последний
    input.
    """

    targets: tuple[Target, ...]
    value: str | None = None
    anchor: int = 0
    started_t: int | None = None
    ended_t: int | None = None
    before_value: str | None = None
    editor: str | None = None


@dataclass(frozen=True)
class CollectionResult:
    """Результат разбора потока записи: шаги сценария и диагностика журнала.

    orphan_spa — счётчик SPA-фактов без открытого шага-владельца: схема v1 не
    выражает их шагом (navigate — только смена документа), журнал записи cli
    печатает их число при stop (Матрица «SPA без владельца»).
    """

    steps: tuple[Step, ...]
    orphan_spa: int = 0
    editor_targets: tuple[tuple[str, tuple[Target, ...]], ...] = ()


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
    закрытия — чужое действие с исходом none: клик/select/drag несут метку t и
    материализуют серию лишь при выраженной остановке — дельта от метки t
    последнего её факта до чужого действия ≥ _HOVER_STOP_MS, иначе транзит
    отбрасывается молча; keypress метки не несёт и закрывает серию как
    прежде всегда (follow-up D-2(iii)); факт без метки t с любой стороны
    (старые сегменты, страница не дала) — прежнее поведение. Граница документов (full, без поглощения — серии не действия)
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
    editor_values: dict[str, str] = {}
    active_editor: str | None = None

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

    def close_period(transition: Transition) -> None:
        """Закрывает период фокуса: клик до ввода — раньше шага type.

        Поле без единого кандидата цели или без значения шага type не даёт.
        """

        nonlocal period
        if period is None:
            return
        close_pending()
        if period.editor is not None and period.value is not None:
            before = period.before_value
            if before is None:
                before = editor_values.get(period.editor, period.value)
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
                            if period.before_value is not None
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
        drag); с ней серия материализуется лишь при выраженной остановке —
        дельта до метки последнего факта серии ≥ _HOVER_STOP_MS (D-2(iii)),
        иначе транзит отбрасывается молча. Keypress метки не несёт и закрывает
        серию без closing_t как прежде всегда. Без меток с обеих сторон
        (закрытие границей документов или концом потока — closing_t не
        передаётся; факт без t с любой стороны: старые сегменты, страница
        не дала) — прежнее поведение: материализация.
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

    def discard_constituent_clicks(
        targets: tuple[Target, ...],
    ) -> tuple[int | None, Transition]:
        """Сворачивает составляющие и возвращает начало жеста и его исход."""

        nonlocal pending
        started_t: int | None = None
        transition = Transition.NONE
        remove_previous = False
        if pending is not None:
            if pending.step_type is StepType.CLICK and pending.targets == targets:
                started_t = pending.started_t
                if finished:
                    previous_anchor, previous_step, previous_started_t, previous_t = finished[-1]
                    detail = facts[pending.anchor].get("detail")
                    if (
                        previous_step.type is StepType.CLICK
                        and previous_step.targets == targets
                        and previous_step.transition is not Transition.FULL
                    ):
                        remove_previous = (
                            type(detail) is int and detail > 1
                        ) or (
                            detail is None
                            and previous_anchor + 1 == pending.anchor
                            and pending.started_t is not None
                            and previous_t is not None
                            and 0 <= pending.started_t - previous_t <= 500
                        )
                        if remove_previous:
                            if previous_started_t is not None and (
                                started_t is None or previous_started_t < started_t
                            ):
                                started_t = previous_started_t
                            transition = previous_step.transition
                pending = None
            else:
                close_pending()
        elif finished:
            _previous_anchor, previous_step, previous_started_t, previous_t = finished[-1]
            current_t = _fact_time_of(fact)
            if (
                previous_step.type is StepType.CLICK
                and previous_step.targets == targets
                and previous_step.transition is Transition.SPA
                and (
                    current_t is None
                    or previous_t is None
                    or 0 <= current_t - previous_t <= 500
                )
            ):
                remove_previous = True
                started_t = previous_started_t
                transition = Transition.SPA
        if remove_previous:
            finished.pop()
        return started_t, transition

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
                if hover_targets is not None and hover_targets == hover_view:
                    hover_targets = None
                    hover_stopped_t = None
                else:
                    close_hover_series(Transition.NONE, closing_t=_fact_time_of(fact))
                # Серия прокрутки закрывается кликом всегда: scroll ложится
                # перед кликом и чужой исход границы после клика не получает.
                close_scroll_series(Transition.NONE)
                close_pending()  # исходов не наблюдалось — остаётся none
                choice_value = _fact_str(fact, "choice_value")
                choice_before = _fact_str(fact, "choice_before")
                own_editor = (
                    assign_editor(targets, fact)
                    if isinstance(fact.get("editor_css_path"), str)
                    else None
                )
                if own_editor is not None:
                    active_editor = own_editor
                elif choice_value is None and fact.get("choice_list") is not True:
                    active_editor = None
                editor_value = fact.get("editor_value")
                if active_editor is not None and isinstance(editor_value, str):
                    editor_values[active_editor] = editor_value
                before_value: str | None = None
                if choice_value is not None and active_editor is not None:
                    before_value = (
                        choice_before
                        if choice_before is not None
                        else editor_values.get(active_editor, choice_value)
                    )
                    editor_values[active_editor] = choice_value
                pending = _PendingStep(
                    step_type=StepType.CLICK,
                    targets=targets,
                    key=None,
                    value=choice_value if active_editor is not None else None,
                    before_value=before_value,
                    editor=active_editor if choice_value is not None else None,
                    anchor=index,
                    started_t=_fact_time_of(fact),
                    ended_t=_fact_time_of(fact),
                )
            # клик без единого кандидата цели пропускается: шага из него не
            # собрать, открытые серии и шаги им не тронуты
        elif fact_type == _FACT_DOUBLE_CLICK:
            targets = _interaction_targets(fact)
            if targets:
                hover_view = _interaction_targets(
                    {**fact, "text_matches": None, "text_parts": None}
                )
                if hover_targets is not None and hover_targets == hover_view:
                    hover_targets = None
                    hover_stopped_t = None
                else:
                    close_hover_series(Transition.NONE, closing_t=_fact_time_of(fact))
                close_scroll_series(Transition.NONE)
                constituent_t, constituent_transition = discard_constituent_clicks(targets)
                active_editor = (
                    assign_editor(targets, fact)
                    if isinstance(fact.get("editor_css_path"), str)
                    else None
                )
                editor_value = fact.get("editor_value")
                if active_editor is not None and isinstance(editor_value, str):
                    editor_values[active_editor] = editor_value
                pending = _PendingStep(
                    step_type=StepType.DOUBLE_CLICK,
                    targets=targets,
                    key=None,
                    anchor=index,
                    started_t=(
                        constituent_t if constituent_t is not None else _fact_time_of(fact)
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
                if period is None:
                    # Неявный период: фокус старше потока (автофокус до старта
                    # записи, возобновление stop→start, продолжение после
                    # управляющей клавиши) — факты field_focus могли не дожить;
                    # снимок самодостаточен и открывает период своим дескриптором.
                    targets = _targets_of(fact, _FIELD_TARGET_PRIORITY)
                    period = _FocusPeriod(
                        targets=targets,
                        anchor=index,
                        started_t=_fact_time_of(fact),
                        ended_t=_fact_time_of(fact),
                        editor=assign_editor(targets, fact),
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
                # событие закрытия (исходов между ними не было).
                close_period(Transition.NONE)
                close_hover_series(Transition.NONE)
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
    steps: list[Step] = []
    for anchor, step, started_t, ended_t in sorted(finished, key=lambda item: item[0]):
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
        duration_ms = (
            float(max(0, ready_t - started_t))
            if started_t is not None and ready_t is not None
            else None
        )
        steps.append(replace(step, duration_ms=duration_ms))
    return CollectionResult(tuple(steps), orphan_spa, tuple(editor_targets.items()))


def build_scenario(
    start_path: str,
    viewport: Viewport,
    steps: Sequence[Step],
    *,
    editor_targets: Mapping[str, tuple[Target, ...]] | None = None,
) -> Scenario:
    """Собирает новый сценарий v6; пустой набор шагов — явная ошибка."""

    if not steps:
        raise RecorderError("нет записанных шагов: сохранение сценария без шагов невозможно")
    if not start_path.startswith("/"):
        raise RecorderError(
            "start_path должен быть маршрутом без хоста начиная с '/', "
            f"получено: {start_path!r}"
        )
    collected = tuple(steps)
    duration_ms = (
        sum(step.duration_ms for step in collected if step.duration_ms is not None)
        if all(step.duration_ms is not None for step in collected)
        else None
    )
    editor_states: dict[str, tuple[tuple[Target, ...], list[ValueChange]]] = {}
    exact_targets = editor_targets or {}
    for step in collected:
        if (
            step.type not in {StepType.TYPE, StepType.CLICK, StepType.SELECT_OPTION}
            or step.editor is None
            or step.value is None
        ):
            continue
        if step.editor not in editor_states:
            editor_states[step.editor] = (
                exact_targets.get(step.editor, step.targets),
                [],
            )
        _targets, history = editor_states[step.editor]
        before = step.before_value
        if before is None:
            before = history[-1].after if history else step.value
        history.append(ValueChange(before=before, after=step.value))
    editors = tuple(
        Editor(id=editor_id, targets=targets, history=tuple(history))
        for editor_id, (targets, history) in editor_states.items()
    )
    return Scenario(
        start_path=start_path,
        viewport=viewport,
        steps=collected,
        duration_ms=duration_ms,
        editors=editors,
    )


def _epoch_of(fact: Mapping[str, object]) -> int | None:
    """Эпоха документа из факта или None; bool подклассом int не считается."""

    epoch = fact.get("epoch")
    return epoch if type(epoch) is int else None


def _fact_time_of(fact: Mapping[str, object]) -> int | None:
    """Абсолютная метка времени: timeOrigin + event.timeStamp, округлённая
    страницей до миллисекунд; None — «страница не дала» (старые
    сегменты без t и битые значения) — трактуется прежним поведением
    материализации. bool подклассом int не считается (та же строгость, что у
    эпохи). Метка — транспортное поле факта: в targets[] не попадает,
    гистограммы и журнал сборки не меняет."""

    value = fact.get("t")
    return value if type(value) is int else None


def _wheel_event_of(fact: Mapping[str, object]) -> WheelEvent | None:
    x = fact.get("x")
    y = fact.get("y")
    delta_x = fact.get("delta_x")
    delta_y = fact.get("delta_y")
    shift = fact.get("shift", False)
    if type(x) is not int or type(y) is not int or type(shift) is not bool:
        return None
    if not _valid_wheel_delta(delta_x) or not _valid_wheel_delta(delta_y):
        return None
    return WheelEvent(x=x, y=y, delta_x=delta_x, delta_y=delta_y, shift=shift)


def _valid_wheel_delta(value: object) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _drag_coords_of(fact: Mapping[str, object]) -> DragCoords | None:
    """Координаты переноса из факта drag или None; битый факт (не четверка
    целых — страница округляет page-координаты до целых сама) шага не даёт,
    остальные факты потока не затронуты."""

    from_x = fact.get("from_x")
    from_y = fact.get("from_y")
    to_x = fact.get("to_x")
    to_y = fact.get("to_y")
    if (
        type(from_x) is not int
        or type(from_y) is not int
        or type(to_x) is not int
        or type(to_y) is not int
    ):
        return None
    return DragCoords(from_x=from_x, from_y=from_y, to_x=to_x, to_y=to_y)


def _utf8_clean(text: str) -> str:
    """Нормализует строку к кодируемой в UTF-8: одинокая половина суррогатной
    пары (эмодзи на границе усечения или вставки) заменяется, чтобы запись
    файла не падала UnicodeEncodeError'ом."""

    return text.encode("utf-8", "replace").decode("utf-8")


def _targets_of(fact: Mapping[str, object], plan: _TargetPriority) -> tuple[Target, ...]:
    """Строит упорядоченный targets[] по плану приоритетов (AD-6): каждый
    валидный кандидат вида-ключа — своя цель в порядке плана; одинаковые пары
    (kind, value) дедуплицируются (первая по плану); факт без единого
    кандидата целей не даёт (пустой кортеж)."""

    targets: list[Target] = []
    seen: set[tuple[TargetKind, str]] = set()
    for key, kind in plan:
        value = fact.get(key)
        if isinstance(value, str) and value:
            cleaned = _utf8_clean(value)
            if (kind, cleaned) not in seen:
                seen.add((kind, cleaned))
                targets.append(Target(kind=kind, value=cleaned))
    return tuple(targets)


#: Служебные кодпоинты склейки эмодзи: селектор варианта (VS16), ZWJ и
#: keycap-объединение — хвост составного эмодзи после среза его основания.
_DECORATIVE_EXTRA_CODEPOINTS: Final[frozenset[int]] = frozenset({0xFE0F, 0x200D, 0x20E3})


def _is_decorative_char(char: str) -> bool:
    """Декоративный символ для среза хвоста текста (D-2): знаки Unicode-категорий
    S* (эмодзи-основания и прочие символы — So/Sk/Sm/Sc), кодпоинты
    supplementary-плоскости пиктографий (U+1F000+, куда попадают статусы и
    флаги) и служебные склейки эмодзи. Буквы, цифры и пунктуация (включая
    закрывающие скобки и точки) декоративными не считаются."""

    code = ord(char)
    if code >= 0x1F000 or code in _DECORATIVE_EXTRA_CODEPOINTS:
        return True
    return unicodedata.category(char).startswith("S")


def _stable_text_prefix(text: str | None) -> str | None:
    """Стабилизированный префикс летучего текста против D-2: детерминированный
    срез хвостовых символов декоративных категорий (статусные эмодзи, значки).
    Возвращает None, если резать нечего (хвост не декоративен) или после среза
    текст пуст (текст целиком декоративный). Префикс — запасная text-цель:
    get_by_text на реплее матчится по подстроке без exact, поэтому строка с
    изменившимся хвостом продолжает находиться полным префиксом."""

    if not text:
        return None
    end = len(text)
    while end > 0 and _is_decorative_char(text[end - 1]):
        end -= 1
    trimmed = text[:end]
    if not trimmed or trimmed == text:
        return None
    return trimmed


def _fact_str(fact: Mapping[str, object], key: str) -> str | None:
    """Строковое значение факта, нормализованное к UTF-8; пустое и нестроковое —
    None (та же нормализация, что в _targets_of)."""

    value = fact.get(key)
    if isinstance(value, str) and value:
        return _utf8_clean(value)
    return None


def _text_parts_of(fact: Mapping[str, object]) -> tuple[str, ...]:
    """Уникальные текстовые части конкатената из факта клика (follow-up
    D-1(4)).

    Форма поля строго типизирована (по образцу _drag_coords_of): text_parts —
    список словарей вида {value: str, matches: int | None}. Битые значения —
    поле не список, запись не словарь, value пустое или не строка, matches ни
    целое (bool не считается), ни None — молча пропадают вместе со своей
    записью: прежний состав кандидатов, остальные факты потока не затронуты
    (старые сегменты без ключа дают пустой кортеж). Неуникальная часть
    (matches ≥ 2 — порог решающей демотации тот же, что у полного text)
    кандидатом не пишется вовсе (решение владельца 2026-11-23); счётчик None
    трактуется как единственное совпадение — та же семантика, что у
    text_matches старых сегментов. Кап _TEXT_PARTS_MAX частей повторяет кап
    страницы: первые в порядке DOM (порядок списка), лишние кандидатов не
    дают. Возвращаются значения в порядке следования, нормализованные к UTF-8.
    """

    raw_parts = fact.get("text_parts")
    if not isinstance(raw_parts, list):
        return ()
    parts: list[str] = []
    for raw in raw_parts:
        if len(parts) >= _TEXT_PARTS_MAX:
            break
        if not isinstance(raw, dict):
            continue
        value = raw.get("value")
        if not isinstance(value, str) or not value:
            continue
        matches = raw.get("matches")
        if matches is not None and type(matches) is not int:
            continue
        if matches is not None and matches >= 2:
            continue
        parts.append(_utf8_clean(value))
    return tuple(parts)


def _interaction_targets(fact: Mapping[str, object]) -> tuple[Target, ...]:
    """Кандидаты клика/наведения по решённому порядку follow-up D-1/D-2,
    D-2(vi) и D-1(4).

    Порядок: test_id → текстовые части конкатената при единственном
    совпадении (D-1(4): нормализованные тексты прямых детей строки меню,
    записанные страницей в факте клика со счётчиками каждой; позиция перед
    полным text принципиальна — сматчившаяся часть завершает перебор первым
    доступным кандидатом, тогда как полный text-конкатенат «имя+алиас» жёг бы
    полный таймаут готовности перед деградацией к css-фолбэку; неуникальная
    часть кандидатом не пишется вовсе — решение владельца 2026-11-23) → text
    при ≤ 1 совпадении текста на странице → сразу за
    ним его стабилизированный префикс (первичный запасной текстовый рубеж:
    substring-матч get_by_text продолжает находить элемент при сменившемся
    статусном хвосте — срез по D-2; перестановка из хвостовой позиции
    follow-up D-2(vi) — перебор деградирует к содержательному тексту раньше
    структурных кандидатов. Хвостовой пробел среза Notrim по плану, но lax-
    матч Playwright нормализует пробелы иглы, так что границы слова он не
    даёт: при нескольких совпадениях защиту даёт мгновенный StrictAmbiguity
    и перебор, а единственный частичный матч соседнего идентификатора —
    принятый риск, эквивалентный прежнему порядку, где префикс тоже
    исполнялся раньше css-пути) → label → css → полный text при
    неоднозначности (демотация ниже семантических кандидатов; рядом с ним
    тот же префикс — мгновенные строгие отказы, взаимный порядок некритичен)
    → структурный css-путь (последний рубеж: переживает смену классов и
    закрывает элементы вовсе без классов). Счётчик text_matches ставит
    страница в момент клика (ранний выход на втором совпадении); отсутствие
    счётчика — факты прошлых историй и старая форма потока — трактуется как
    единственное совпадение: прежний состав целей сохраняется. Поле
    text_parts — необязательное дополнение того же рода: старые сегменты без
    него и с битым значением дают прежний состав целей молча (hover-факт
    частей не несёт — подсчёт на mouseover-потоке недопустим). Дедуп пар
    (kind, value) общий со _targets_of: часть, повторившая пару полного
    text/префикса, второй цели не даёт. Полный text сохраняется в перечне
    всегда (совместимость и запасной рубеж); вставка частей только добавляет —
    прежние взаимные позиции прочих кандидатов не сдвигаются.
    """

    test_id = _fact_str(fact, "test_id")
    label = _fact_str(fact, "label")
    text = _fact_str(fact, "text")
    css = _fact_str(fact, "css")
    css_path = _fact_str(fact, "css_path")
    raw_matches = fact.get("text_matches")
    matches = raw_matches if type(raw_matches) is int else None
    text_unique = matches is None or matches <= 1
    prefix = _stable_text_prefix(text)

    ordered: list[tuple[TargetKind, str]] = []
    if test_id is not None:
        ordered.append((TargetKind.TEST_ID, test_id))
    # Части конкатената (D-1(4)) встают перед полным text в обеих ветвях:
    # в уникальной — раньше горящего таймаутом конкатената, в демотированной —
    # раньше семантических и структурных кандидатов (часть — фактический
    # текст собственного узла кликнутой строки).
    for part in _text_parts_of(fact):
        ordered.append((TargetKind.TEXT, part))
    if text is not None and text_unique:
        ordered.append((TargetKind.TEXT, text))
        if prefix is not None:
            ordered.append((TargetKind.TEXT, prefix))
    if label is not None:
        ordered.append((TargetKind.LABEL, label))
    if css is not None:
        ordered.append((TargetKind.CSS, css))
    if text is not None and not text_unique:
        ordered.append((TargetKind.TEXT, text))
        if prefix is not None:
            ordered.append((TargetKind.TEXT, prefix))
    if css_path is not None:
        ordered.append((TargetKind.CSS, css_path))

    targets: list[Target] = []
    seen: set[tuple[TargetKind, str]] = set()
    for kind, value in ordered:
        if (kind, value) not in seen:
            seen.add((kind, value))
            targets.append(Target(kind=kind, value=value))
    return tuple(targets)
