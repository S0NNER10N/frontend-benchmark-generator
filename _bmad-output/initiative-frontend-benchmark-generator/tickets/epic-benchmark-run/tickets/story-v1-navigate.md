---
id: 1
type: story
title: "Трассировочная пуля: каркас, схема v1, портал, navigate, время и отчёт"
parent: epic-benchmark-run
covers: [R3, R5, R7, R11]
after: []
hitl: true
risk: medium
---

# Трассировочная пуля: каркас, схема v1, портал, navigate, время и отчёт

## Description

Тонкий путь через все слои эпика: pyproject (fbg, Python >=3.11, playwright 1.65.2, pytest/mypy/ruff с нижними границами), дерево src/fbg по spine; схема v1 целиком в models (корень schema_version/start_path/viewport, 8 типов шагов, поля id/type/targets[]/value/key/coords/transition; единственные строгие parse/validate/serialize по AD-11, ошибка с номером шага; сценарий после валидации иммутабелен — frozen-типы; внутренние формы id=UUIDv4 и элементов targets[] фиксируются schema-v1.md рядом с эпиком до критериев реплея); BrowserSession в platform со стейт-машиной и гейтом login_confirmed (AD-3); инъекция смонтирована в режиме off (без буфера и биндинга, AD-4); cli читает минимальный TOML (portal_url) с ключом запуска --repeat, ждёт подтверждения входа, replayer исполняет сценарий navigate+navigate с ожиданием load; benchmark печатает настенное время, минимальный отчёт пишется через core.reporting (report_version=1, исход, настенное время). Демонстрируемая история; setup с ручным логином — hitl.

## Requirements

Verify: pip install -e . ставит пакет; fbg --version печатает версию; pytest: валидный сценарий разбирается, битый JSON даёт ошибку с номером шага, неизвестное поле/тип отвергается, round-trip сериализации сохраняет файл, попытка мутировать загруженный сценарий отвергается типами; на работающем портале fbg run demo.json --repeat 1 открывает окно, после подтверждения входа исполняет шаги, печатает время и оставляет отчёт-файл; без подтверждения операции отклоняются сессией; ruff check . и mypy зелёные.

## References

- parent — _bmad-output/initiative-frontend-benchmark-generator/tickets/epic-benchmark-run/epic-benchmark-run.md
