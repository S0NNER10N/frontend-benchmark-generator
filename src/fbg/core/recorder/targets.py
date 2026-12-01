"""Планы приоритетов и построение целей шагов записи."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from typing import Final

from fbg.models.scenario import Target, TargetKind

from .facts import _fact_str, _utf8_clean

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
