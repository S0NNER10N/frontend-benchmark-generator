"""Чтение и строгая валидация TOML-конфигурации (AD-10).

Каждый поддерживаемый ключ читается и валидируется здесь один раз; неизвестные
ключи отклоняются до запуска браузера. Режим ожидания страницы не настраивается:
везде используется единая готовность загрузки и отрисовки.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

# Явные реэкспорты дефолтов владельцев требуются mypy --strict.
from fbg.core.replayer.replayer import (
    DEFAULT_MATERIALIZE_PROBE_MAX_MS as DEFAULT_MATERIALIZE_PROBE_MAX_MS,
)
from fbg.core.replayer.replayer import DEFAULT_STEP_TIMEOUT_MS as DEFAULT_STEP_TIMEOUT_MS
from fbg.platform.injection import DEFAULT_CSS_PATH_MAX_CHARS as DEFAULT_CSS_PATH_MAX_CHARS
from fbg.platform.injection import DEFAULT_CSS_PATH_MAX_DEPTH as DEFAULT_CSS_PATH_MAX_DEPTH
from fbg.platform.session import DEFAULT_IGNORE_HTTPS_ERRORS as DEFAULT_IGNORE_HTTPS_ERRORS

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
#: Ширина окна записи по умолчанию, px (тикет 23): окно записи и viewport
#: сохраняемого сценария — одно значение; прогон берёт viewport самого сценария.
DEFAULT_WINDOW_WIDTH: Final[int] = 1920
#: Высота окна записи по умолчанию, px (тикет 23); пара с window_width.
#: 900 — область содержимого помещается на монитор 1920×1080 с учётом
#: панелей браузера (~100 px) и панели задач ОС (~48 px).
DEFAULT_WINDOW_HEIGHT: Final[int] = 900

#: Распознаваемые ключи верхнего уровня; имена фиксированы, лишние отвергаются.
_KNOWN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "portal_url",
        "ignore_https_errors",
        "repeat",
        "warmup",
        "report_path",
        "step_delay_budget_ms",
        "step_timeout_ms",
        "portal_profile",
        "css_path_max_depth",
        "css_path_max_chars",
        "materialize_probe_max_ms",
        "window_width",
        "window_height",
    }
)


class ConfigError(Exception):
    """Конфигурация отсутствует, не читается или содержит неизвестный/невалидный ключ."""


@dataclass(frozen=True)
class Config:
    """Типизированный снапшот конфигурации, распознанный один раз (AD-10).

    Все значения нормализованы и типизированы до передачи службам.
    """

    portal_url: str
    ignore_https_errors: bool
    repeat: int
    warmup: int
    report_path: Path
    step_delay_budget_ms: int
    step_timeout_ms: int
    portal_profile: str
    css_path_max_depth: int
    css_path_max_chars: int
    materialize_probe_max_ms: int
    window_width: int
    window_height: int


def load_config(path: Path) -> Config:
    """Читает TOML целиком и возвращает типизированный снимок конфигурации."""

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
    _reject_lone_window_key(raw)
    return Config(
        portal_url=_read_portal_url(raw),
        ignore_https_errors=_read_bool(
            raw, "ignore_https_errors", DEFAULT_IGNORE_HTTPS_ERRORS
        ),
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
        # Кап зонда материализации (follow-up V-1): 0 — зонд выключен.
        materialize_probe_max_ms=_read_int(
            raw, "materialize_probe_max_ms", DEFAULT_MATERIALIZE_PROBE_MAX_MS, minimum=0
        ),
        window_width=_read_int(raw, "window_width", DEFAULT_WINDOW_WIDTH, minimum=1),
        window_height=_read_int(raw, "window_height", DEFAULT_WINDOW_HEIGHT, minimum=1),
    )


def _reject_unknown_keys(raw: Mapping[str, object]) -> None:
    """Отвергает лишние ключи верхнего уровня с их именами — отказ до браузера."""

    unknown = sorted(set(raw) - _KNOWN_KEYS)
    if unknown:
        named = ", ".join(f"'{name}'" for name in unknown)
        raise ConfigError(f"неизвестные ключи конфигурации: {named}")


def _reject_lone_window_key(raw: Mapping[str, object]) -> None:
    """Пара window_width/window_height задаётся вместе или не задаётся вовсе.

    Presence-проверка до чтения значений (тикет 23): «ровно один из пары» —
    отдельный класс отказа, который _read_int с дефолтом не различает — молча
    подставил бы дефолт отсутствующего второго ключа. Отказ до браузера.
    """

    has_width = "window_width" in raw
    has_height = "window_height" in raw
    if has_width != has_height:
        missing = "window_height" if has_width else "window_width"
        raise ConfigError(
            f"ключ '{missing}' отсутствует: window_width/window_height "
            "задавайте оба ключа пары или ни одного (целые >= 1)"
        )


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
