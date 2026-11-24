"""Конфигурация распознаётся однократно в cli и передаётся вниз типизированно (AD-10).

Имена ключей зафиксированы историей «Полный TOML-конфиг» и follow-up D-1/D-2:
``portal_url`` (обязателен), ``ignore_https_errors``, ``wait_strategy``, ``repeat``,
``warmup``, ``report_path``, ``step_delay_budget_ms``, ``step_timeout_ms``,
``portal_profile``, ``css_path_max_depth``, ``css_path_max_chars``,
``step_idle_wait_ms`` (follow-up Q-1), ``materialize_probe_max_ms``
(follow-up V-1) — все
на верхнем уровне TOML, snake_case. Каждая семантическая ручка имеет ровно
одну точку чтения и один дефолт (AD-10): точки чтения — здесь; дефолты —
здесь, кроме реэкспортируемых ниже без дублирования значений. HTTPS-политика
принадлежит platform.session; ``step_timeout_ms``, ``step_idle_wait_ms`` и
``materialize_probe_max_ms`` — replayer (``DEFAULT_STEP_TIMEOUT_MS`` /
``DEFAULT_STEP_IDLE_WAIT_MS`` / ``DEFAULT_MATERIALIZE_PROBE_MAX_MS``); пределы
css-пути follow-up D-2(v) — platform.injection (``DEFAULT_CSS_PATH_MAX_DEPTH`` /
``DEFAULT_CSS_PATH_MAX_CHARS``). Перечислимые значения живут в ``models`` (готовый
``WaitStrategy``). Неизвестный ключ или невалидное значение дают
``ConfigError`` до старта браузера. Чтение — stdlib ``tomllib``, сторонних
TOML-парсеров нет.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

# Реэкспорты дефолтов-владельцев (одна точка значения, AD-10), явная форма «as»
# — требование mypy --strict: таймаут шага принадлежит replayer (follow-up
# D-1/D-2 — ключ step_timeout_ms); кап сетевого покоя принадлежит replayer
# (follow-up Q-1 — ключ step_idle_wait_ms); кап зонда материализации
# принадлежит replayer (follow-up V-1 — ключ materialize_probe_max_ms);
# HTTPS-политика принадлежит platform.session — владельцу браузерного контекста;
# пределы структурного css-пути записи (follow-up D-2(v)) принадлежат
# platform.injection — владельцу механики пути.
from fbg.core.replayer.replayer import (
    DEFAULT_MATERIALIZE_PROBE_MAX_MS as DEFAULT_MATERIALIZE_PROBE_MAX_MS,
)
from fbg.core.replayer.replayer import DEFAULT_STEP_IDLE_WAIT_MS as DEFAULT_STEP_IDLE_WAIT_MS
from fbg.core.replayer.replayer import DEFAULT_STEP_TIMEOUT_MS as DEFAULT_STEP_TIMEOUT_MS
from fbg.models.enums import WaitStrategy
from fbg.platform.injection import DEFAULT_CSS_PATH_MAX_CHARS as DEFAULT_CSS_PATH_MAX_CHARS
from fbg.platform.injection import DEFAULT_CSS_PATH_MAX_DEPTH as DEFAULT_CSS_PATH_MAX_DEPTH
from fbg.platform.session import DEFAULT_IGNORE_HTTPS_ERRORS as DEFAULT_IGNORE_HTTPS_ERRORS

#: Дефолт wait-стратегии до эксперимента OQ-1; единственная точка дефолта (AD-10).
DEFAULT_WAIT_STRATEGY: Final[WaitStrategy] = WaitStrategy.LOAD
#: Число замеряемых итераций по умолчанию.
DEFAULT_REPEAT: Final[int] = 1
#: Прогревочные итерации по умолчанию выключены (FR-16).
DEFAULT_WARMUP: Final[int] = 0
#: Путь JSON-отчёта по умолчанию.
DEFAULT_REPORT_PATH: Final[str] = "fbg-report.json"
#: Бюджет добавленной задержки между шагами, мс (допущение A11 «десятки мс»;
#: калибруется по первым реальным прогонам).
DEFAULT_STEP_DELAY_BUDGET_MS: Final[int] = 30
#: Свободная метка профиля портала для отчёта (R-10): без ключа — «unspecified»;
#: пишется в отчёт дословно, интерпретации значения нет.
DEFAULT_PORTAL_PROFILE: Final[str] = "unspecified"

#: Распознаваемые ключи верхнего уровня; имена фиксированы, лишние отвергаются.
_KNOWN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "portal_url",
        "ignore_https_errors",
        "wait_strategy",
        "repeat",
        "warmup",
        "report_path",
        "step_delay_budget_ms",
        "step_timeout_ms",
        "portal_profile",
        "css_path_max_depth",
        "css_path_max_chars",
        "step_idle_wait_ms",
        "materialize_probe_max_ms",
    }
)


class ConfigError(Exception):
    """Конфигурация отсутствует, не читается или содержит неизвестный/невалидный ключ."""


@dataclass(frozen=True)
class Config:
    """Типизированный снапшот конфигурации, распознанный один раз (AD-10).

    ``warmup``, ``step_delay_budget_ms``, ``step_timeout_ms``,
    ``step_idle_wait_ms`` и ``materialize_probe_max_ms`` резолвятся и
    хранятся уже сейчас; исполнение — у потребителей вниз: прогрев и задержка
    между шагами — раннер и реплейер эпика benchmark-run, таймаут ожиданий, кап
    сетевого покоя (follow-up Q-1) и кап зонда материализации (follow-up V-1) —
    реплейер, пределы css-пути — инъекция записи (follow-up D-2(v); потребляет
    только record).
    """

    portal_url: str
    ignore_https_errors: bool
    wait_strategy: WaitStrategy
    repeat: int
    warmup: int
    report_path: Path
    step_delay_budget_ms: int
    step_timeout_ms: int
    portal_profile: str
    css_path_max_depth: int
    css_path_max_chars: int
    step_idle_wait_ms: int
    materialize_probe_max_ms: int


def load_config(path: Path) -> Config:
    """Читает TOML-конфиг целиком: обязательный ``portal_url`` плюс ключи эпика.

    Строка стратегии резолвится в член ``WaitStrategy`` единожды — здесь; вниз
    уходит enum, а не dict (AD-10).
    """

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"файл конфигурации не найден: {path}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"файл конфигурации {path} не в UTF-8: {exc}"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"некорректный TOML в {path}: {exc}") from exc
    _reject_unknown_keys(raw)
    return Config(
        portal_url=_read_portal_url(raw),
        ignore_https_errors=_read_bool(
            raw, "ignore_https_errors", DEFAULT_IGNORE_HTTPS_ERRORS
        ),
        wait_strategy=_read_wait_strategy(raw),
        repeat=_read_int(raw, "repeat", DEFAULT_REPEAT, minimum=1),
        warmup=_read_int(raw, "warmup", DEFAULT_WARMUP, minimum=0),
        report_path=_read_report_path(raw),
        step_delay_budget_ms=_read_int(
            raw, "step_delay_budget_ms", DEFAULT_STEP_DELAY_BUDGET_MS, minimum=0
        ),
        step_timeout_ms=_read_int(
            raw, "step_timeout_ms", DEFAULT_STEP_TIMEOUT_MS, minimum=1
        ),
        portal_profile=_read_portal_profile(raw),
        css_path_max_depth=_read_int(
            raw, "css_path_max_depth", DEFAULT_CSS_PATH_MAX_DEPTH, minimum=1
        ),
        css_path_max_chars=_read_int(
            raw, "css_path_max_chars", DEFAULT_CSS_PATH_MAX_CHARS, minimum=1
        ),
        # Кап сетевого покоя (follow-up Q-1): 0 — ожидание выключено.
        step_idle_wait_ms=_read_int(
            raw, "step_idle_wait_ms", DEFAULT_STEP_IDLE_WAIT_MS, minimum=0
        ),
        # Кап зонда материализации (follow-up V-1): 0 — зонд выключен.
        materialize_probe_max_ms=_read_int(
            raw, "materialize_probe_max_ms", DEFAULT_MATERIALIZE_PROBE_MAX_MS, minimum=0
        ),
    )


def _reject_unknown_keys(raw: Mapping[str, object]) -> None:
    """Отвергает лишние ключи верхнего уровня с их именами — отказ до браузера."""

    unknown = sorted(set(raw) - _KNOWN_KEYS)
    if unknown:
        named = ", ".join(f"'{name}'" for name in unknown)
        raise ConfigError(f"неизвестные ключи конфигурации: {named}")


def _read_portal_url(raw: Mapping[str, object]) -> str:
    value = raw.get("portal_url")
    if not isinstance(value, str):
        raise ConfigError(
            f"ключ 'portal_url' обязателен и должен быть строкой, получено: {value!r}"
        )
    cleaned = value.strip()
    if not cleaned:
        raise ConfigError("ключ 'portal_url' обязателен и не может быть пустой строкой")
    if not cleaned.startswith(("http://", "https://")):
        raise ConfigError("'portal_url' должен быть абсолютным http(s)-адресом портала")
    host = cleaned.split("://", 1)[1].lstrip("/")
    if not host:  # 'https://' без хоста — невалидный адрес, а не пустой путь
        raise ConfigError("'portal_url' должен содержать адрес хоста после схемы")
    return cleaned.rstrip("/")


def _read_wait_strategy(raw: Mapping[str, object]) -> WaitStrategy:
    if "wait_strategy" not in raw:
        return DEFAULT_WAIT_STRATEGY
    value = raw["wait_strategy"]
    if not isinstance(value, str):
        raise ConfigError(
            f"ключ 'wait_strategy' должен быть строкой, получено: {value!r}"
        )
    try:
        return WaitStrategy(value)
    except ValueError:
        allowed = ", ".join(strategy.value for strategy in WaitStrategy)
        raise ConfigError(
            f"ключ 'wait_strategy': неизвестная стратегия {value!r}; допустимо: {allowed}"
        ) from None


def _read_bool(raw: Mapping[str, object], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if type(value) is not bool:
        raise ConfigError(f"ключ '{key}' должен быть boolean, получено: {value!r}")
    return value


def _read_int(raw: Mapping[str, object], key: str, default: int, *, minimum: int) -> int:
    value = raw.get(key, default)
    if type(value) is not int:  # строгая проверка: bool и float не проходят
        raise ConfigError(f"ключ '{key}' должен быть целым числом, получено: {value!r}")
    if value < minimum:
        raise ConfigError(f"ключ '{key}' должен быть целым числом >= {minimum}, получено: {value}")
    return value


def _read_report_path(raw: Mapping[str, object]) -> Path:
    value = raw.get("report_path", DEFAULT_REPORT_PATH)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"ключ 'report_path' должен быть непустой строкой, получено: {value!r}"
        )
    return Path(value)


def _read_portal_profile(raw: Mapping[str, object]) -> str:
    """Свободная метка профиля портала для отчёта (R-10): проверяется только
    непустота; значение пишется в отчёт дословно, без нормализации."""

    value = raw.get("portal_profile", DEFAULT_PORTAL_PROFILE)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"ключ 'portal_profile' должен быть непустой строкой, получено: {value!r}"
        )
    return value
