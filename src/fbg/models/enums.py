"""Перечислимые значения, общие для всех слоёв (AD-10)."""

from __future__ import annotations

from enum import Enum


class WaitStrategy(Enum):
    """Стратегия ожидания готовности страницы (FR-2).

    Значения совпадают с аргументом ``wait_until`` перехода Playwright:
    platform.session передаёт их дословно, не переводя.
    """

    LOAD = "load"
    NETWORK_IDLE = "networkidle"
    DOM_CONTENT_LOADED = "domcontentloaded"
