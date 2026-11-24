---
title: 'Отчёт: JSON и рендер stdout'
type: feature
ticket: '7'
created: '2026-11-20'
status: done
baseline_revision: 'NO_VCS'
route: full
route_source: auto
risk: medium
review: quick
review_source: pinned
lenses_ran: [quick]
context:
  - _bmad-output/initiative-frontend-benchmark-generator/architecture-frontend-benchmark-generator/architecture-frontend-benchmark-generator.md
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Контракт отчёта версии 1 несёт только исход и настенное время — reporting (AD-9, R9/R14) не собирает метку времени, причину, число сорванных итераций, per-iteration/per-step тайминги с интервалами AD-7, агрегаты min/медиана/p95 с числом наблюдений и профиль окружения; `parse_report` держит ровно три ключа и отвергнет любое расширение; stdout-рендер двухстрочный. Verify тикета требует: json.load отчёта даёт все поля контракта, cookies/токенов нет, stdout читаем человеком, шаги сорванной итерации входят в агрегаты с числом наблюдений.

**Approach:** Расширить контракт ReportV1 (report_version остаётся 1 — единственное расширение версии, предусмотренное AD-9). Раннер принимает от cli неизменяемый снапшот профиля окружения (AD-9: cli собирает один раз после подтверждения входа, версия браузера — через интерфейс сессии) и для всех исходов собирает полный отчёт из уже публикуемых данных; сериализация/парс строго симметричны; stdout-рендер — отдельный человекочитаемый слой поверх тех же данных.

## Boundaries & Constraints

**Always:** report_version=1 сохраняется, форма едина для completed/failed/cancelled; serialize→parse→serialize идентичен, набор ключей строгий (AD-11); причина: failed — дословное сообщение RunAborted, cancelled — константа CANCELLED_REASON из core.benchmark (её значение «interrupted» фиксируется в схеме отчёта этой историей), completed — null; per-step агрегаты включают шаги всех замеряемых итераций и завершённые шаги сорванной замеряемой итерации — с явным числом наблюдений на шаг; шаги прогрева в отчёт не входят (warmup вне метрик, AD-7); env_profile собирается cli один раз после confirm_login и передаётся вниз неизменяемым снапшотом; состав env_profile зафиксирован решениями по R-10/D-3: `portal_profile` — из нового опционального TOML-ключа `portal_profile` (свободная строка, дефолт "unspecified", пишется в отчёт дословно), адрес портала, версия браузера (через интерфейс сессии), режим окна, ОС/платформа (platform.platform()), версия Python — сетевых полей нет; форма сериализации — models.report, запись файла и stdout-рендер — core.reporting (AD-9); JSON не содержит cookies/токенов/содержимого сценария (R14, NFR-6); поведение здорового прогона и накопленные данные раннера не меняются (только новое поле-счётчик и сборка отчёта); mypy --strict и ruff чисты.

**Never:** report_version=2 и миграции форм; секреты, cookies, токены, values/coords/key сценария и MASKED_VALUE в отчёте; правки wait-семантики, таксономии отказов, анатомии замера как типов и цикла warmup+repeat (чтение накопленного — да, новая семантика — нет); новые флаги CLI; сетевые измерения/пробы; правка render_write_report-механики записи файла (путь/mkdir) — меняется только человекочитаемый рендер.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Полный прогон | completed, repeat=N | json.load даёт все поля: report_version, started_at (ISO-8601 UTC), outcome, reason=null, aborted_iterations=0, wall_time_ms, iterations (по одной на замеряемую, wall_ms + return_start_ms + steps[]), step_aggregates, inter_iteration_overhead_ms, harness_overhead_ms, env_profile | No error |
| Failed по целям | исчерпание targets[] | reason содержит «шаг N», aborted_iterations=1, steps сорванной итерации входят в агрегаты (observations учтены) | Частичный отчёт |
| Ctrl+C | KeyboardInterrupt | reason == "interrupted" (CANCELLED_REASON), aborted_iterations=1 | Частичный отчёт |
| Срыв в warmup | RunAborted/KI на прогреве | wall 0.0, iterations пусто, агрегаты без прогревочных шагов, aborted_iterations=1 | Частичный отчёт |
| Round-trip | serialize→parse→serialize | байт-в-байт идентично; лишний/недостающий ключ — ReportValidationError | Validation error |
| Одно наблюдение | шаг исполнен 1 раз | min=median=p95=значение, observations=1 | No error |
| Несколько итераций | шаг по всем замеряемым | min ≤ median ≤ p95; observations = число исполнений шага | No error |
| Секреты | сценарий с MASKED_VALUE и тайными values | сериализованный отчёт не содержит маски/values/cookie/token | No error |
| env_profile | после confirm_login | версия браузера через интерфейс сессии, адрес портала, режим окна, характеристики машины; снапшот один на прогон | No error |
| stdout-рендер | любой исход | человекочитаемые строки: исход, причина (когда есть), настенное время, счёт итераций, медленные шаги (медиана/p95) | No error |

</frozen-after-approval>

## Code Map

- `src/fbg/models/report.py` -- расширение контракта (формы DTO отчёта): frozen-датаклассы `StepReport` (step_number, step_type: str, готовые значения трёх интервалов + duration_ms), `IterationReport` (wall_ms, return_start_ms, steps: tuple[StepReport, ...]), `StepAggregate` (step_number, step_type, observations: int, min_ms, median_ms, p95_ms), `EnvProfile` (portal_profile, portal_url, browser_version, mode, machine, python_version); `ReportV1` + поля: started_at: str, reason: str | None, aborted_iterations: int, iterations: tuple[IterationReport, ...], step_aggregates: tuple[StepAggregate, ...], inter_iteration_overhead_ms: float, harness_overhead_ms: float, env_profile: EnvProfile; `_REPORT_KEYS` расширяется, serialize_report пишет новый канон (json.dumps indent=2, ensure_ascii=False), parse_report валидирует каждый тип (timestamp — datetime.fromisoformat, enum-строки, неотрицательные числа, observations ≥ 1). models остаётся листовым: DTO зеркалят поля JSON, импортов из core нет
- `src/fbg/core/benchmark/runner.py` -- keyword-only `env_profile: EnvProfile` (обязательный, стиль repeat/warmup); `started_at` — штамп datetime.now(UTC).isoformat() в начале run(); счётчик `_aborted_iterations` (сброс в блоке сброса снапшота, инкремент в обеих except-ветках); сборка отчёта: маппинг анатомии (StepTiming→StepReport, IterationTiming→IterationReport) из `self._iterations` + частичные шаги из `self._partial_steps` ТОЛЬКО при срыве замеряемой фазы (started не None — то же условие, что у overhead); агрегаты группировкой по (step_number, step_type) в порядке появления: min, statistics.median, p95 ближайшего ранга (idx = ceil(0.95·n)−1 на отсортированном); helper `_build_report(outcome, started)` для трёх путей возврата
- `src/fbg/platform/session.py` -- аксессоры без расширения NavigationGateway: `browser_version()` (self._browser.version после запуска Playwright; "unknown" при подменной странице/до запуска), `runtime_mode()` ("headless"/"headed" из self._headless)
- `src/fbg/cli/main.py` -- после confirm_login сборка EnvProfile (portal_profile=config.portal_profile; portal_url=config.portal_url; browser_version=session.browser_version(); mode=session.runtime_mode(); machine=platform.platform(); python_version=platform.python_version()) и передача в BenchmarkRunner(..., env_profile=...); остальной поток cli не меняется
- `src/fbg/cli/config.py` -- новый опциональный ключ `portal_profile`: свободная строка, дефолт-константа `DEFAULT_PORTAL_PROFILE = "unspecified"` (одна точка дефолта, AD-10), `_KNOWN_KEYS` +1, читатель с strip-проверкой непустоты
- `src/fbg/core/reporting/render.py` -- render_stdout: многострочный рендер (Исход; Причина — если есть; Настенное время; Итерации: N, сорвано M; Топ медленных шагов по медиане: «шаг N (тип): медиана X мс, p95 Y мс, наблюдений Z»; Профиль: адрес, браузер, режим); write_report и механика записи не меняются
- `tests/test_report_contract.py` (новый) -- матрица контракта: round-trip идентичность, строгие ключи (лишний/недостающий), типы полей, одно наблюдение (min=median=p95), несколько итераций (min ≤ median ≤ p95, observations), отсутствие MASKED_VALUE/cookie/token в serialize, ISO-timestamp, env_profile в JSON
- `tests/test_runner_iterations.py` -- дополнения: aborted_iterations в сценариях warmup-abort/измеряемый срыв/Ctrl+C; failed-отчёт несёт iterations и агрегат с шагами сорванной замеряемой итерации; шаги прогрева вне агрегатов; env_profile доезжает до отчёта; ВСЕ места конструкции BenchmarkRunner получают env_profile=... (модульная константа)
- `tests/test_cli_config.py` -- FakeSession получает browser_version/runtime_mode; SpyRunner ловит env_profile (адрес/браузер/режим); сборка после confirm_login
- `tests/test_session_gate.py` -- аксессоры: browser_version "unknown" на fake-странице, runtime_mode по умолчанию headed
- `tests/test_replay_navigate.py`, `tests/test_step_intervals.py`, `tests/test_replay_steps.py` -- только механическая правка конструкций BenchmarkRunner/Replayer-хелперов (env_profile=...)

## Tasks & Acceptance

**Execution:**
- [ ] `models/report.py` -- DTO-формы, расширение ReportV1/serialize/parse, строгая валидация всех полей -- AD-9, AD-11
- [ ] `core/benchmark/runner.py` -- env_profile, started_at, счётчик сорванных, сборка полного отчёта и агрегатов из накопленных данных -- AD-9, FR-18
- [ ] `platform/session.py` + `cli/main.py` (+ `cli/config.py` по OQ1) + `core/reporting/render.py` -- снапшот окружения от cli вниз, аксессоры сессии, человекочитаемый рендер -- AD-9, AD-10
- [ ] тесты (`test_report_contract` новый, дополнения runner/cli/gate/механические правки конструкций) -- вся матрица исполняется юнит-тестами -- verify тикета

**Acceptance Criteria:**
- Given completed-прогон, when `json.load(serialize_report(report))`, then все поля контракта присутствуют и типизированы; given повторная сериализация parsed-объекта, then байт-в-байт идентична исходной.
- Given failed-прогон с завершёнными шагами сорванной замеряемой итерации, when читать `step_aggregates`, then шаги сорванной итерации учтены с корректным observations; шаги прогрева отсутствуют.
- Given Ctrl+C, when отчёт, then reason == "interrupted"; given failed, then reason — дословное сообщение RunAborted с «шаг N»; given completed, then reason null.
- Given сцена с MASKED_VALUE, when сериализовать отчёт этого прогона, then маска и значения сценария в тексте отсутствуют; «cookie»/«token» как поля не появляются.
- Given сессия после confirm_login, when cli собирает снапшот, then EnvProfile один на прогон и доезжает до JSON неизменным.
- Given stdout, when рендер любого исхода, then человекочитаемый текст с исходом, причиной (когда есть), временем и медленными шагами; даны ruff, mypy --strict и pytest, then зелёные.

## Implementation Notes

### Патч оркестратора после quick-линзы (2026-11-20)

Реализатор не адресуем (его сессия завершена) — патч применён оркестратором по находке 2 (low/patch): комментарий `fbg.toml` дополнен опциональным ключом `portal_profile` (7 из 7 распознаваемых ключей). Код и тесты не менялись. Находка 1 — defer (запись в deferred-work.md). Пост-патч верификация тройкой: pytest / mypy --strict / ruff — см. «Результат» в Verification.

## Plan Change Log

## Review Triage Log

Quick-линза 2026-11-20: находок 2 + 1 примечание; вердикты — high 0, medium 0, low 2, false 1, maybe-false 0.

| # | Находка | Вердикт | Маршрут | Доказательство |
|---|---------|---------|---------|----------------|
| 1 | Корневой `fbg-report.json` — артефакт 3-ключевой формы до расширения контракта; строгий `parse_report` его отвергнет | low | defer (pre-existing) | Проверено по диску: файл несёт ровно {report_version, outcome, wall_time_ms}; создан смоук-прогоном до этой истории, ни код, ни тесты его не читают; первый реальный прогон перезапишет write_report'ом новой формы. Удаление без VCS нереверсибельно — решение за владельцем; запись в deferred-work.md |
| 2 | Комментарий `fbg.toml` называет 5 опциональных ключей, не упоминая новый `portal_profile` | low | patch | Проверено: config.py распознаёт 7 ключей, комментарий называл 6 из 7; рассинхрон создан этим изменением; комментарий дополнен (одна строка), код не менялся |
| 3 | Примечание линзы: `_build_report(outcome, started_at, started)` — три параметра против двух в аннотации Code Map | false | rejected | Нет плохого исхода: сигнатура соответствует матрице (метка времени нужна частичным отчётам); расхождение — с формулировкой плана, исправлялось бы правкой плана — такой маршрут step-04 запрещает |

## Design Notes

Формы отчёта — новые DTO в models вместо переезда типов анатомии: models обязан оставаться листовым (AD-11), а обещание истории 5 «типы сериализуются без переезда» выполняется маппингом полей в раннере (StepTiming→StepReport — четыре поля копией, IterationTiming→IterationReport; wall_ms итерации берётся из iteration_ms[i] по индексу — длины совпадают: обе коллекции наполняются в `_run_measured` попарно). Агрегат шага идентифицируется парой (step_number, step_type): сценарий один на прогон, нумерация стабильна. p95 — ближайший ранг на отсортированном массиве (ceil(0.95·n)−1): детерминирован без интерполяций и внешних зависимостей, при n=1 совпадает со значением; медиана — statistics.median. Причина completed — None (null в JSON), не пустая строка: трёхзначность исходов читается отчётливо. Метка времени — момент начала run() (до warmup): частичный отчёт при срыве в прогреве тоже датирован. env_profile — снапшот значений, а не живых ссылок; состав зафиксирован решениями: профиль портала — из нового опционального TOML-ключа `portal_profile` (свободная строка, дефолт "unspecified", пишется дословно — R-10), машина — platform.platform() и версия Python без сетевых полей (сетевые пробы — новый объём и шум; сопоставимость прогонов обеспечивается одинаковым окружением запуска, D-3; PRD A2 помечает состав отчётности как допущение к ревью приёмки v1). Число сорванных итераций при fail-fast равно 0 или 1 (счётчик готов к будущему, но инвариант честен: больше одного срыва за прогон не бывает).

## Verification

**Commands:**
- `.venv/bin/python -m pytest -q` -- ожидание: все тесты зелёные (Chrome-интеграции PASSED, не skip)
- `.venv/bin/python -m mypy --strict src tests` -- ожидание: 0 ошибок
- `.venv/bin/python -m ruff check .` -- ожидание: 0 нарушений

**Результат:** реализация завершена 2026-11-20. Контракт расширен ровно по Code Map: models/report.py — DTO StepReport/IterationReport/StepAggregate/EnvProfile и полная форма ReportV1 (report_version=1 сохранён, строгие ключи всех уровней, serialize/parse симметричны, timestamp — ISO-8601 с нулевым UTC-смещением, тип шага — из таксономии, observations ≥ 1); runner — keyword-only env_profile, метка времени в начале run(), счётчик _aborted_iterations (сброс в блоке сброса, инкремент в обеих except-ветках), сборка отчёта `_build_report` для трёх исходов из накопленных данных, агрегаты группировкой по (номер, тип) в порядке появления, p95 ближайшего ранга, частичные шаги — только при срыве замеряемой фазы; session — аксессоры browser_version()/runtime_mode() без расширения NavigationGateway; cli/config — опциональный `portal_profile` (дефолт-константа "unspecified", дословное хранение); cli/main — снапшот один раз после confirm_login; render — многострочный человекочитаемый рендер (исход/причина/время/счёт итераций/топ медленных шагов top-3 по медиане/профиль), механика write_report не тронута. Тесты: новый test_report_contract.py (круглый путь байт-в-байт, строгие ключи, матрица типов, одно/несколько наблюдений, отсутствие секретов, ISO-метка, профиль в JSON, рендеры трёх исходов), дополнения runner/cli/gate, механические env_profile во всех конструкциях BenchmarkRunner (включая не упомянутый в Code Map test_injection_observe.py — единственная там конструкция, без правки ломается TypeError'ом; test_step_intervals.py конструкций раннера не содержит — правки не нужны). Verify: pytest 259 passed (Chrome-интеграции — 8 PASSED, без skip), mypy --strict — 0 ошибок, ruff — 0 нарушений; смоук write_report→json.load→parse→повторная сериализация идентичен, stdout читаем.
