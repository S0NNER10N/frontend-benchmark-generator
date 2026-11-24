"""Ошибки строгой валидации контрактов (AD-11, FR-8)."""

from __future__ import annotations


class ContractValidationError(ValueError):
    """Ошибка строгой валидации контракта; знает позицию проблемы.

    ``step_index`` — номер шага, нумерация с единицы (для ошибок в шагах);
    ``json_position`` — позиция в документе для синтаксических ошибок JSON.
    """

    def __init__(
        self,
        message: str,
        *,
        step_index: int | None = None,
        json_position: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.step_index = step_index
        self.json_position = json_position

    def __str__(self) -> str:
        if self.step_index is not None:
            return f"шаг {self.step_index}: {self.message}"
        if self.json_position is not None:
            return f"{self.message} ({self.json_position})"
        return self.message


class ScenarioValidationError(ContractValidationError):
    """Сценарий схемы v1 отклонён строгой валидацией (FR-8)."""


class ReportValidationError(ContractValidationError):
    """JSON-отчёт отклонён строгой валидацией (AD-9)."""


def step_error(index: int, message: str) -> ScenarioValidationError:
    """Ошибка валидации шага; внутренний индекс с нуля, пользователю — с единицы."""
    return ScenarioValidationError(message, step_index=index + 1)
