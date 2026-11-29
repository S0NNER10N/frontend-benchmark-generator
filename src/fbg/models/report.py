"""Версионированный контракт отчёта: чтение v1/v2, новые отчёты — v2.

Форма таймингов общая. Версия 2 расширяет таксономию ``step_type`` значениями
``double_click`` и ``dialog``; v1 по-прежнему принимает только исходные типы.
Необязательные поля сравнения с записью обратносовместимы и при чтении старых
отчётов равны None/0. DTO не содержат значений, целей или сообщений диалогов.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Final, cast

from fbg.models.errors import ReportValidationError
from fbg.models.scenario import StepType

REPORT_VERSION: Final[int] = 2
_SUPPORTED_REPORT_VERSIONS: Final[frozenset[int]] = frozenset({1, 2})

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "report_version",
        "outcome",
        "wall_time_ms",
        "started_at",
        "reason",
        "aborted_iterations",
        "iterations",
        "step_aggregates",
        "inter_iteration_overhead_ms",
        "harness_overhead_ms",
        "env_profile",
        "duration_ms",
        "recorded_duration_ms",
        "duration_delta_ms",
        "page_overrun_ms",
    }
)
_REQUIRED_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "report_version",
        "outcome",
        "wall_time_ms",
        "started_at",
        "reason",
        "aborted_iterations",
        "iterations",
        "step_aggregates",
        "inter_iteration_overhead_ms",
        "harness_overhead_ms",
        "env_profile",
    }
)
_ITERATION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "wall_ms",
        "return_start_ms",
        "steps",
        "duration_ms",
        "recorded_duration_ms",
        "duration_delta_ms",
        "page_overrun_ms",
    }
)
_REQUIRED_ITERATION_KEYS: Final[frozenset[str]] = frozenset(
    {"wall_ms", "return_start_ms", "steps"}
)
_STEP_KEYS: Final[frozenset[str]] = frozenset(
    {
        "step_number",
        "step_type",
        "ready_wait_ms",
        "action_dispatch_ms",
        "harness_overhead_ms",
        "duration_ms",
        "recorded_duration_ms",
        "duration_delta_ms",
        "page_overrun_ms",
    }
)
_REQUIRED_STEP_KEYS: Final[frozenset[str]] = frozenset(
    {
        "step_number",
        "step_type",
        "ready_wait_ms",
        "action_dispatch_ms",
        "harness_overhead_ms",
        "duration_ms",
    }
)
_AGGREGATE_KEYS: Final[frozenset[str]] = frozenset(
    {"step_number", "step_type", "observations", "min_ms", "median_ms", "p95_ms"}
)
_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {
        "portal_profile",
        "portal_url",
        "browser_version",
        "mode",
        "machine",
        "python_version",
    }
)

_V1_STEP_TYPE_VALUES: Final[frozenset[str]] = frozenset(
    item.value for item in StepType if item not in {StepType.DOUBLE_CLICK, StepType.DIALOG}
)
_STEP_TYPE_VALUES: Final[frozenset[str]] = frozenset(item.value for item in StepType)


class Outcome(Enum):
    """Исход прогона; значения фиксированы контрактом отчёта (AD-8, AD-9)."""

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class StepReport:
    """Один завершённый шаг в отчёте (AD-7): три интервала окна шага, мс.

    ``step_type`` — значение таксономии строкой (DTO зеркалит JSON); значения
    всех интервалов и длительность готовые, без вычислений.
    """

    step_number: int
    step_type: str
    ready_wait_ms: float
    action_dispatch_ms: float
    harness_overhead_ms: float
    duration_ms: float
    recorded_duration_ms: float | None = None
    duration_delta_ms: float | None = None
    page_overrun_ms: float = 0.0


@dataclass(frozen=True)
class IterationReport:
    """Анатомия одной замеряемой итерации в отчёте (AD-7).

    ``wall_ms`` — настенное время итерации раннера (включая return_start и
    межшаговые задержки); ``return_start_ms`` — загрузка возврата на start_path
    либо ожидание готовности уже открытого точного URL в первой итерации.
    При failed/cancelled последняя итерация может быть незавершённой: её
    ``steps`` содержит только успешно завершённые шаги.
    """

    wall_ms: float
    return_start_ms: float
    steps: tuple[StepReport, ...]
    duration_ms: float | None = None
    recorded_duration_ms: float | None = None
    duration_delta_ms: float | None = None
    page_overrun_ms: float = 0.0


@dataclass(frozen=True)
class StepAggregate:
    """Агрегат одного шага по всем его наблюдениям (AD-9).

    Группировка по паре (номер, тип); количество наблюдений явно: в агрегаты
    входят шаги всех замеряемых итераций и завершённые шаги сорванной
    замеряемой итерации (шаги прогрева — вне метрик, AD-7). min/median/p95 —
    от длительности окна шага.
    """

    step_number: int
    step_type: str
    observations: int
    min_ms: float
    median_ms: float
    p95_ms: float


@dataclass(frozen=True)
class EnvProfile:
    """Профиль окружения прогона (AD-9, исполнение R-10/D-3).

    Снапшот значений, собираемый cli один раз после подтверждения входа;
    сетевых полей нет. ``portal_profile`` — свободная строка из TOML,
    пишется дословно.
    """

    portal_profile: str
    portal_url: str
    browser_version: str
    mode: str
    machine: str
    python_version: str


@dataclass(frozen=True)
class ReportV1:
    """DTO общей формы отчётов v1/v2; имя сохранено для совместимости API."""

    outcome: Outcome
    wall_time_ms: float
    started_at: str
    reason: str | None
    aborted_iterations: int
    iterations: tuple[IterationReport, ...]
    step_aggregates: tuple[StepAggregate, ...]
    inter_iteration_overhead_ms: float
    harness_overhead_ms: float
    env_profile: EnvProfile
    duration_ms: float | None = None
    recorded_duration_ms: float | None = None
    duration_delta_ms: float | None = None
    page_overrun_ms: float = 0.0


def serialize_report(report: ReportV1) -> str:
    """Сериализация нового отчёта в каноне report_version=2."""

    payload: dict[str, object] = {
        "report_version": REPORT_VERSION,
        "outcome": report.outcome.value,
        "wall_time_ms": report.wall_time_ms,
        "started_at": report.started_at,
        "reason": report.reason,
        "aborted_iterations": report.aborted_iterations,
        "iterations": [
            {
                "wall_ms": iteration.wall_ms,
                "return_start_ms": iteration.return_start_ms,
                "duration_ms": iteration.duration_ms,
                "recorded_duration_ms": iteration.recorded_duration_ms,
                "duration_delta_ms": iteration.duration_delta_ms,
                "page_overrun_ms": iteration.page_overrun_ms,
                "steps": [
                    {
                        "step_number": step.step_number,
                        "step_type": step.step_type,
                        "ready_wait_ms": step.ready_wait_ms,
                        "action_dispatch_ms": step.action_dispatch_ms,
                        "harness_overhead_ms": step.harness_overhead_ms,
                        "duration_ms": step.duration_ms,
                        "recorded_duration_ms": step.recorded_duration_ms,
                        "duration_delta_ms": step.duration_delta_ms,
                        "page_overrun_ms": step.page_overrun_ms,
                    }
                    for step in iteration.steps
                ],
            }
            for iteration in report.iterations
        ],
        "step_aggregates": [
            {
                "step_number": aggregate.step_number,
                "step_type": aggregate.step_type,
                "observations": aggregate.observations,
                "min_ms": aggregate.min_ms,
                "median_ms": aggregate.median_ms,
                "p95_ms": aggregate.p95_ms,
            }
            for aggregate in report.step_aggregates
        ],
        "inter_iteration_overhead_ms": report.inter_iteration_overhead_ms,
        "harness_overhead_ms": report.harness_overhead_ms,
        "duration_ms": report.duration_ms,
        "recorded_duration_ms": report.recorded_duration_ms,
        "duration_delta_ms": report.duration_delta_ms,
        "page_overrun_ms": report.page_overrun_ms,
        "env_profile": {
            "portal_profile": report.env_profile.portal_profile,
            "portal_url": report.env_profile.portal_url,
            "browser_version": report.env_profile.browser_version,
            "mode": report.env_profile.mode,
            "machine": report.env_profile.machine,
            "python_version": report.env_profile.python_version,
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def parse_report(data: str | bytes) -> ReportV1:
    """Единственная точка загрузки отчёта (AD-11): строгая валидация формы.

    Ровно ключи контракта, каждый со своим типом; лишний или недостающий ключ —
    ошибка валидации. Метка времени — ISO-8601 с нулевым (UTC) смещением.
    """

    try:
        raw: object = json.loads(data)
    except json.JSONDecodeError as exc:
        position = f"строка {exc.lineno}, столбец {exc.colno}"
        raise ReportValidationError(
            f"некорректный JSON: {exc.msg}", json_position=position
        ) from exc
    if not isinstance(raw, dict):
        raise ReportValidationError("корень отчёта должен быть JSON-объектом")
    root = cast(dict[str, object], raw)
    keys = frozenset(root)
    if keys - _REPORT_KEYS or _REQUIRED_REPORT_KEYS - keys:
        raise ReportValidationError(
            "отчёт допускает ровно поля: " + ", ".join(sorted(_REPORT_KEYS))
        )
    version = root["report_version"]
    if type(version) is not int or version not in _SUPPORTED_REPORT_VERSIONS:
        raise ReportValidationError("поддерживаются report_version=1, 2")
    outcome_raw = root["outcome"]
    if not isinstance(outcome_raw, str):
        raise ReportValidationError("outcome должен быть строкой")
    try:
        outcome = Outcome(outcome_raw)
    except ValueError:
        raise ReportValidationError(f"неизвестный исход '{outcome_raw}'") from None
    wall_ms = _read_nonnegative_ms("wall_time_ms", root["wall_time_ms"])
    started_at = _read_started_at(root["started_at"])
    reason = _read_reason(root["reason"])
    aborted_iterations = _read_int_at_least("aborted_iterations", root["aborted_iterations"], 0)
    iterations_raw = _read_list(root["iterations"], "iterations")
    aggregates_raw = _read_list(root["step_aggregates"], "step_aggregates")
    return ReportV1(
        outcome=outcome,
        wall_time_ms=wall_ms,
        started_at=started_at,
        reason=reason,
        aborted_iterations=aborted_iterations,
        iterations=tuple(
            _read_iteration(item, index, version) for index, item in enumerate(iterations_raw)
        ),
        step_aggregates=tuple(
            _read_aggregate(item, index, version) for index, item in enumerate(aggregates_raw)
        ),
        inter_iteration_overhead_ms=_read_nonnegative_ms(
            "inter_iteration_overhead_ms", root["inter_iteration_overhead_ms"]
        ),
        harness_overhead_ms=_read_nonnegative_ms(
            "harness_overhead_ms", root["harness_overhead_ms"]
        ),
        env_profile=_read_env_profile(root["env_profile"]),
        duration_ms=_read_nullable_nonnegative_ms("duration_ms", root.get("duration_ms")),
        recorded_duration_ms=_read_nullable_nonnegative_ms(
            "recorded_duration_ms", root.get("recorded_duration_ms")
        ),
        duration_delta_ms=_read_nullable_ms("duration_delta_ms", root.get("duration_delta_ms")),
        page_overrun_ms=_read_nonnegative_ms(
            "page_overrun_ms", root.get("page_overrun_ms", 0.0)
        ),
    )


def _read_started_at(value: object) -> str:
    """Метка времени прогона: ISO-8601 с UTC-смещением (нулевым); строка
    сохраняется дословно — канон формы держит сериализатор."""

    if not isinstance(value, str):
        raise ReportValidationError("started_at должен быть строкой")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise ReportValidationError("started_at должен быть меткой ISO-8601") from None
    offset = stamp.utcoffset()
    if offset is None or offset != timedelta(0):
        raise ReportValidationError("started_at должен быть UTC-меткой (смещение +00:00)")
    return value


def _read_reason(value: object) -> str | None:
    """Причина исхода: failed — дословное сообщение RunAborted, cancelled —
    константа CANCELLED_REASON («interrupted»), completed — null."""

    if value is None or isinstance(value, str):
        return value
    raise ReportValidationError("reason должен быть строкой или null")


def _read_int_at_least(path: str, value: object, minimum: int) -> int:
    if type(value) is not int:  # bool и float не проходят
        raise ReportValidationError(f"{path} должен быть целым числом")
    if value < minimum:
        raise ReportValidationError(f"{path} должен быть целым числом >= {minimum}")
    return value


def _read_nonnegative_ms(path: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReportValidationError(f"{path} должен быть числом")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ReportValidationError(f"{path} должен быть конечным неотрицательным числом")
    return number


def _read_nullable_nonnegative_ms(path: str, value: object) -> float | None:
    if value is None:
        return None
    return _read_nonnegative_ms(path, value)


def _read_nullable_ms(path: str, value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReportValidationError(f"{path} должен быть числом или null")
    number = float(value)
    if not math.isfinite(number):
        raise ReportValidationError(f"{path} должен быть конечным числом или null")
    return number


def _read_list(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise ReportValidationError(f"{path} должен быть массивом")
    return value


def _read_object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ReportValidationError(f"{path} должен быть JSON-объектом")
    return cast(dict[str, object], value)


def _require_keys(item: dict[str, object], keys: frozenset[str], path: str) -> None:
    if frozenset(item) != keys:
        raise ReportValidationError(f"{path} допускает ровно поля: " + ", ".join(sorted(keys)))


def _require_keys_with_optional(
    item: dict[str, object],
    keys: frozenset[str],
    required: frozenset[str],
    path: str,
) -> None:
    actual = frozenset(item)
    if actual - keys or required - actual:
        raise ReportValidationError(f"{path} допускает ровно поля: " + ", ".join(sorted(keys)))


def _read_step_type(path: str, value: object, report_version: int) -> str:
    allowed = _V1_STEP_TYPE_VALUES if report_version == 1 else _STEP_TYPE_VALUES
    if not isinstance(value, str) or value not in allowed:
        raise ReportValidationError(f"{path}: неизвестный тип шага {value!r}")
    return value


def _read_iteration(value: object, index: int, report_version: int) -> IterationReport:
    path = f"iterations[{index}]"
    item = _read_object(value, path)
    _require_keys_with_optional(item, _ITERATION_KEYS, _REQUIRED_ITERATION_KEYS, path)
    steps_raw = _read_list(item["steps"], f"{path}.steps")
    return IterationReport(
        wall_ms=_read_nonnegative_ms(f"{path}.wall_ms", item["wall_ms"]),
        return_start_ms=_read_nonnegative_ms(f"{path}.return_start_ms", item["return_start_ms"]),
        steps=tuple(
            _read_step(step, index, step_index, report_version)
            for step_index, step in enumerate(steps_raw)
        ),
        duration_ms=_read_nullable_nonnegative_ms(
            f"{path}.duration_ms", item.get("duration_ms")
        ),
        recorded_duration_ms=_read_nullable_nonnegative_ms(
            f"{path}.recorded_duration_ms", item.get("recorded_duration_ms")
        ),
        duration_delta_ms=_read_nullable_ms(
            f"{path}.duration_delta_ms", item.get("duration_delta_ms")
        ),
        page_overrun_ms=_read_nonnegative_ms(
            f"{path}.page_overrun_ms", item.get("page_overrun_ms", 0.0)
        ),
    )


def _read_step(
    value: object, iteration_index: int, step_index: int, report_version: int
) -> StepReport:
    path = f"iterations[{iteration_index}].steps[{step_index}]"
    item = _read_object(value, path)
    _require_keys_with_optional(item, _STEP_KEYS, _REQUIRED_STEP_KEYS, path)
    return StepReport(
        step_number=_read_int_at_least(f"{path}.step_number", item["step_number"], 1),
        step_type=_read_step_type(f"{path}.step_type", item["step_type"], report_version),
        ready_wait_ms=_read_nonnegative_ms(f"{path}.ready_wait_ms", item["ready_wait_ms"]),
        action_dispatch_ms=_read_nonnegative_ms(
            f"{path}.action_dispatch_ms", item["action_dispatch_ms"]
        ),
        harness_overhead_ms=_read_nonnegative_ms(
            f"{path}.harness_overhead_ms", item["harness_overhead_ms"]
        ),
        duration_ms=_read_nonnegative_ms(f"{path}.duration_ms", item["duration_ms"]),
        recorded_duration_ms=_read_nullable_nonnegative_ms(
            f"{path}.recorded_duration_ms", item.get("recorded_duration_ms")
        ),
        duration_delta_ms=_read_nullable_ms(
            f"{path}.duration_delta_ms", item.get("duration_delta_ms")
        ),
        page_overrun_ms=_read_nonnegative_ms(
            f"{path}.page_overrun_ms", item.get("page_overrun_ms", 0.0)
        ),
    )


def _read_aggregate(value: object, index: int, report_version: int) -> StepAggregate:
    path = f"step_aggregates[{index}]"
    item = _read_object(value, path)
    _require_keys(item, _AGGREGATE_KEYS, path)
    return StepAggregate(
        step_number=_read_int_at_least(f"{path}.step_number", item["step_number"], 1),
        step_type=_read_step_type(f"{path}.step_type", item["step_type"], report_version),
        observations=_read_int_at_least(f"{path}.observations", item["observations"], 1),
        min_ms=_read_nonnegative_ms(f"{path}.min_ms", item["min_ms"]),
        median_ms=_read_nonnegative_ms(f"{path}.median_ms", item["median_ms"]),
        p95_ms=_read_nonnegative_ms(f"{path}.p95_ms", item["p95_ms"]),
    )


def _read_env_profile(value: object) -> EnvProfile:
    path = "env_profile"
    item = _read_object(value, path)
    _require_keys(item, _ENV_KEYS, path)
    fields: dict[str, str] = {}
    for key in sorted(_ENV_KEYS):
        field = item[key]
        if not isinstance(field, str):
            raise ReportValidationError(f"env_profile.{key} должен быть строкой")
        fields[key] = field
    return EnvProfile(
        portal_profile=fields["portal_profile"],
        portal_url=fields["portal_url"],
        browser_version=fields["browser_version"],
        mode=fields["mode"],
        machine=fields["machine"],
        python_version=fields["python_version"],
    )
