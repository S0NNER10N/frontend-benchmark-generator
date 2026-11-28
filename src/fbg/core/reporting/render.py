"""Единый эмиттер отчёта (AD-9): запись JSON-файла и человекочитаемый stdout-рендер.

Сериализация данных — models.serialize_report (единственный автор формы);
здесь — единственный автор файла отчёта. Рендер поверх тех же данных отделён
от сериализации: это не часть JSON-контракта.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Final

from fbg.models.report import ReportV1, StepAggregate, serialize_report

#: Сколько самых медленных шагов (по медиане) показывает stdout-рендер;
#: исчерпывающие данные — в JSON-отчёте.
_SLOWEST_STEPS_SHOWN: Final[int] = 3


def write_report(report: ReportV1, path: Path) -> Path:
    """Записывает JSON-отчёт по всем исходам прогона, включая частичные (AD-8, AD-9)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialize_report(report) + "\n", encoding="utf-8")
    return path


def render_stdout(report: ReportV1) -> str:
    """Человекочитаемый вывод прогона; отдельный рендер, не часть сериализации (AD-9).

    Строки: исход; причина (когда есть); настенное время; сравнение с исходной
    записью (если оно есть); счёт итераций с числом
    сорванных; топ медленных шагов по медиане (медиана/p95/наблюдения) — когда
    наблюдения есть; профиль окружения (адрес портала, браузер, режим).
    """

    lines: list[str] = [f"Исход: {report.outcome.value}"]
    if report.reason is not None:
        lines.append(f"Причина: {report.reason}")
    lines.append(f"Настенное время: {report.wall_time_ms:.1f} мс")
    if report.recorded_duration_ms is not None:
        lines.append(f"Исходная запись (action-to-ready): {report.recorded_duration_ms:.1f} мс")
        if report.duration_ms is not None:
            lines.append(f"Длительность действий replay: {report.duration_ms:.1f} мс")
        if report.duration_delta_ms is not None:
            lines.append(f"Разница с исходной записью: {report.duration_delta_ms:+.1f} мс")
        if report.page_overrun_ms > 0:
            lines.append(f"Превышение готовности страницы: {report.page_overrun_ms:.1f} мс")
    lines.append(f"Итерации: {len(report.iterations)}, сорвано {report.aborted_iterations}")
    if report.step_aggregates:
        lines.append("Топ медленных шагов по медиане:")
        slowest = sorted(
            report.step_aggregates, key=lambda aggregate: aggregate.median_ms, reverse=True
        )[:_SLOWEST_STEPS_SHOWN]
        lines.extend(_slow_step_line(aggregate) for aggregate in slowest)
    profile = report.env_profile
    lines.append(f"Профиль: {profile.portal_url}, {profile.browser_version}, {profile.mode}")
    return "\n".join(lines)


def render_skipped_hovers(skipped: Sequence[int]) -> str | None:
    """Строка stdout о пропущенных наведениях реплея (follow-up D-2(vii)).

    ``skipped`` — номера hover-шагов, чьи кандидаты исчерпаны либо операция
    наведения отказала: best-effort семантика оставляет прогон завершённым,
    а факт пропуска наблюдаем здесь (JSON-контракт отчёта v1 не расширяется).
    Пустой список — None: строка не печатается вовсе.
    """

    if not skipped:
        return None
    listing = ", ".join(str(number) for number in skipped)
    return f"Пропущены наведения: {len(skipped)} (шаги: {listing})."


def render_materialize_probes(steps: Sequence[int]) -> str | None:
    """Строка stdout об активациях зонда материализации (follow-up V-1).

    ``steps`` — номера шагов, перед перебором которых гейт исполнял ограниченный
    зонд (все text/css цели отсутствовали в DOM на старте): прокрутка внутренних
    контейнеров с проверкой появления целей; активацией считается сам запуск
    независимо от исхода — γ-диагностика владельца. JSON-контракт отчёта v1
    не расширяется (наблюдаемость только stdout). Пустой список — None: строка
    не печатается вовсе, stdout прежних прогонов дословен.
    """

    if not steps:
        return None
    listing = ", ".join(str(number) for number in steps)
    return f"Активирован зонд материализации: {len(steps)} (шаги: {listing})."


def _slow_step_line(aggregate: StepAggregate) -> str:
    return (
        f"  шаг {aggregate.step_number} ({aggregate.step_type}): "
        f"медиана {aggregate.median_ms:.1f} мс, p95 {aggregate.p95_ms:.1f} мс, "
        f"наблюдений {aggregate.observations}"
    )
