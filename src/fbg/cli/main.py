"""Команды fbg: разбор ключей, композиция слоёв, вывод прогресса (AD-10).

Конфигурация распознаётся здесь однократно и передаётся вниз типизированными
параметрами; флаги --repeat/--report перекрывают одноимённые ключи TOML, сам
TOML сильнее дефолтов — единый мердж в _run. cli не устанавливает обработчики
прерываний ни на время прогона, ни на время записи — единственный обработчик
в core.benchmark (AD-8); Ctrl+C в цикле записи ловится как исключение
KeyboardInterrupt, SIGINT-обработчики не ставятся. Команды run и record
исполняются в собственном «голом» цикле событий (_run_cli_command):
asyncio.run не используется, так как он ставит собственный обработчик SIGINT;
Ctrl+C, пришедший во время await-ожидания корутины, доставляется обратно
в корутину — ловцы прерываний в core работают как прежде (частичный отчёт /
сообщение записи). Предстартовые проверки
(конфиг, сценарий, проба доступности портала) завершаются до открытия браузера;
--verbose включает журнал диагностики итераций и шагов в stderr — один
экземпляр VerboseJournal получают и реплейер, и раннер; без --verbose
наблюдателем FR-19 служит живая строка прогресса (RunProgress): какая итерация
из скольких и какой шаг из скольких — stderr, только терминал (stdout остаётся
каналом результата). Команда record —
сквозной цикл записи пули (epic-recorder): сессия в режиме record, гейт входа,
строчные команды консоли start/stop/save/quit; сборка шагов — только
core.recorder, сериализация — только models.serialize_scenario; диагностические
события записи при stop печатаются строками журнала записи, а сегмент,
закрытый без единого факта, дополнительно получает строку-зонд состояния
записываемого документа — иначе «фактов 0» не объясняет причину. Команда report —
offline-рендер сохранённого JSON в HTML: конфигурация, портал и браузер не вызываются.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import platform
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from fbg.cli.config import ConfigError, load_config
from fbg.cli.journal import VerboseJournal
from fbg.cli.progress import RunProgress
from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.recorder import (
    FACT_DIAGNOSTIC_DIALOG,
    FACT_DIAGNOSTIC_DOWNLOAD,
    FACT_DIAGNOSTIC_TAB,
    FACT_READY,
    FACT_SAVE_RESPONSE,
    build_scenario,
    collect_result,
)
from fbg.core.replayer.replayer import Replayer
from fbg.core.reporting.pretty import write_pretty_report
from fbg.core.reporting.render import (
    render_materialize_probes,
    render_skipped_hovers,
    render_stdout,
    write_report,
)
from fbg.diaglog import close_diag_log, diag_log, open_diag_log
from fbg.models.errors import ContractValidationError, ReportValidationError
from fbg.models.report import EnvProfile, Outcome, parse_report
from fbg.models.scenario import (
    SaveEvent,
    Step,
    Target,
    TargetKind,
    Viewport,
    parse_scenario,
    serialize_scenario,
)
from fbg.platform.injection import InjectionMode
from fbg.platform.session import DEFAULT_IGNORE_HTTPS_ERRORS, BrowserSession, SessionError

_LOGIN_PROMPT = "Войдите в портал в открывшемся окне, затем нажмите Enter здесь: "

#: Таймаут предстартовой пробы доступности портала, секунды. Внутренняя
#: константа cli: проба — проверка, а не измерение, ключа конфигурации нет
#: (AD-10: значение по умолчанию в одной точке).
PORTAL_PROBE_TIMEOUT_S: Final[float] = 5.0

#: Список команд цикла записи для подсказок консоли.
_RECORD_COMMANDS: Final[str] = "start | stop | save | quit"
_RECORD_POLL_INTERVAL_S: Final[float] = 0.02
#: Типы фактов, приходящие из транспорта вне записываемого документа:
#: ready-барьер CLI и сетевые ответы save_response. Сегмент, где пришли
#: только такие факты (без единого события из документа), считается пустым
#: для зонда диагностики (тикет 2.25) — иначе фоновый POST скрывает обрыв
#: потока записи.
_NON_DOCUMENT_FACTS: Final[frozenset[str]] = frozenset(
    {FACT_READY, FACT_SAVE_RESPONSE}
)
_READY_TRIGGER_FACTS: Final[frozenset[str]] = frozenset(
    {
        "click",
        "dblclick",
        "dialog_result",
        "field_focus",
        "field_input",
        "field_end",
        "key",
        "select",
        "hover",
        "scroll",
        "wheel",
        "drag",
        "spa",
        "doc_start",
        "epoch_end",
    }
)

#: Диагностические типы фактов потока записи (OQ-3, R8): события вне шагов
#: схемы v1; cli печатает их сводку при stop — строки журнала записи. Число
#: SPA-переходов без действия-владельца даёт сборщик (orphan_spa из
#: collect_result) — оно попадает в сводку отдельной строкой. Имена типов
#: живут в core.recorder (FACT_DIAGNOSTIC_*) — единственном владельце форм
#: фактов; здесь они только потребляются.


def _record_journal_lines(
    facts: Sequence[Mapping[str, object]], orphan_spa: int
) -> list[str]:
    """Строки журнала записи по диагностическим фактам потреблённого потока.

    Нативный диалог (с методом alert/confirm/prompt из факта), скачивание и
    вторая вкладка наблюдаются при записи как факты без URL и значений (NFR-6);
    SPA-переходы без записанного действия-владельца счётчиком даёт сборщик
    (orphan_spa из collect_result). Открытие диалога журналируется, а его исход
    уже представлен шагом dialog; скачивание и вкладка шагов не создают.
    """

    dialogs: list[str] = []
    downloads = 0
    tabs = 0
    for fact in facts:
        fact_type = fact.get("type")
        if fact_type == FACT_DIAGNOSTIC_DIALOG:
            raw_method = fact.get("method")
            method = (
                raw_method if isinstance(raw_method, str) and raw_method else "unknown"
            )
            dialogs.append(method)
        elif fact_type == FACT_DIAGNOSTIC_DOWNLOAD:
            downloads += 1
        elif fact_type == FACT_DIAGNOSTIC_TAB:
            tabs += 1
    lines: list[str] = []
    if dialogs:
        lines.append(
            f"Журнал записи: нативных диалогов {len(dialogs)} "
            f"({', '.join(dialogs)}) — ответы пользователя записаны шагами dialog."
        )
    if downloads:
        lines.append(f"Журнал записи: скачиваний файлов {downloads} — шагов не создают.")
    if tabs:
        lines.append(f"Журнал записи: новых вкладок {tabs} — закрыты, шагов не создают.")
    if orphan_spa:
        lines.append(
            f"Журнал записи: SPA-переходов без записанного действия {orphan_spa} — "
            "схемой v1 не выражаются, шагов не создают."
        )
    return lines


def _single_text_targets_note(steps: Sequence[Step]) -> str | None:
    """Строка журнала записи о шагах без резервного кандидата (follow-up D-2(iv)).

    Шаг, чей targets[] свёлся к единственному text-кандидату, не имеет запасной
    цели при реплее: иная запись текста на странице (мгновенный строгий отказ)
    или её отсутствие сжигают шаг — HITL-сессия №7, «Оценки Архитектуры».
    Счёт ведётся по шагам сегмента; строка печатается при stop, когда такие
    шаги есть.
    """

    singles = sum(
        1
        for step in steps
        if len(step.targets) == 1 and step.targets[0].kind is TargetKind.TEXT
    )
    if not singles:
        return None
    return (
        f"Журнал записи: шагов с единственным text-кандидатом {singles} — "
        "запасной цели нет."
    )


def _package_version() -> str:
    try:
        return importlib.metadata.version("fbg")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover — запуск без установки
        return "0+unknown"


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("значение должно быть целым числом >= 1")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fbg",
        description="Прогон JSON-сценария по порталу с замером настенного времени.",
    )
    parser.add_argument("--version", action="version", version=f"fbg {_package_version()}")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run",
        help="открыть портал, дождаться подтверждения входа, прогнать сценарий",
    )
    run.add_argument("scenario", type=Path, help="JSON-файл сценария схемы v1–v6")
    run.add_argument(
        "--repeat",
        type=_positive_int,
        default=None,
        help="число замеряемых итераций; перекрывает ключ repeat конфигурации",
    )
    run.add_argument(
        "--config",
        type=Path,
        default=Path("fbg.toml"),
        help="TOML-конфигурация с ключом portal_url (по умолчанию fbg.toml)",
    )
    run.add_argument(
        "--report",
        type=Path,
        default=None,
        help="путь JSON-отчёта; перекрывает ключ report_path конфигурации",
    )
    run.add_argument(
        "--verbose",
        action="store_true",
        help="журнал диагностики итераций и шагов в stderr (метрики не искажает)",
    )
    record = commands.add_parser(
        "record",
        help="записать сценарий живыми действиями в открытом окне портала",
    )
    record.add_argument("output", type=Path, help="путь сохранения JSON-сценария схемы v6")
    record.add_argument(
        "--config",
        type=Path,
        default=Path("fbg.toml"),
        help="TOML-конфигурация с ключом portal_url (по умолчанию fbg.toml)",
    )
    report = commands.add_parser(
        "report",
        help="создать самодостаточный HTML из сохранённого JSON-отчёта без браузера",
    )
    report.add_argument("report", type=Path, help="JSON-отчёт версии 1 или 2")
    report.add_argument(
        "--scenario",
        type=Path,
        default=None,
        help="необязательный JSON-сценарий для подписей шагов",
    )
    report.add_argument(
        "--output",
        type=Path,
        default=None,
        help="путь HTML (по умолчанию <имя-отчёта>.html)",
    )
    return parser


def _probe_portal(
    portal_url: str, *, ignore_https_errors: bool = DEFAULT_IGNORE_HTTPS_ERRORS
) -> None:
    """Предстартовая проба доступности портала до запуска браузера.

    Любой полученный HTTP-ответ — портал жив: 401/403/302 — стена аутентификации
    или метод, не недоступность. Отказ соединения/DNS/таймаут (ответ получить не
    удалось) — ConfigError с адресом и причиной: код 2 до создания сессии.
    Метод GET, не HEAD: часть серверов отвергает HEAD соединением без ответа —
    была бы ложная «недоступность». Тело ответа не читается. Явный opt-out
    отключает только проверку HTTPS-сертификата, не остальные проверки связи.
    """

    request = urllib.request.Request(
        portal_url,
        headers={"User-Agent": f"fbg/{_package_version()}"},
        method="GET",
    )
    context = ssl._create_unverified_context() if ignore_https_errors else None
    try:
        with urllib.request.urlopen(
            request, timeout=PORTAL_PROBE_TIMEOUT_S, context=context
        ):
            pass  # ответ получен; тело не читается
    except urllib.error.HTTPError:
        return  # любой HTTP-ответ, включая 4xx/5xx и редиректы, — портал отвечает
    except urllib.error.URLError as exc:  # подкласс OSError: ловится раньше него
        raise ConfigError(f"портал недоступен: {portal_url}: {exc.reason}") from exc
    except OSError as exc:  # stray TimeoutError и прочие ошибки сокета
        raise ConfigError(f"портал недоступен: {portal_url}: {exc}") from exc


def _paired_log_path(artifact: Path) -> Path:
    """Имя диагножурнала рядом с артефактом прогона/записи (follow-up V-4).

    Пара по стеблю: x.json → x.log. Путь, уже оканчивающийся .log, получил бы
    через with_suffix(".log") самого себя — журнал и артефакт совпали бы
    (JSON затёр tee/журнал, следующая строка испортила бы JSON); такой путь
    получает дополнительный суффикс: x.log → x.diag.log.
    """

    if artifact.suffix == ".log":
        return artifact.with_suffix(".diag.log")
    return artifact.with_suffix(".log")


def _pretty_report(args: argparse.Namespace) -> int:
    report_path: Path = args.report
    scenario_path: Path | None = args.scenario
    try:
        report = parse_report(report_path.read_bytes())
    except UnicodeDecodeError as exc:
        raise ReportValidationError(f"отчёт не в UTF-8: {exc}") from exc
    scenario = parse_scenario(scenario_path.read_bytes()) if scenario_path is not None else None
    output: Path = args.output if args.output is not None else report_path.with_suffix(".html")
    sources = (report_path,) if scenario_path is None else (report_path, scenario_path)
    same_path = any(output.resolve() == source.resolve() for source in sources)
    same_file = output.exists() and any(output.samefile(source) for source in sources)
    if same_path or same_file:
        raise OSError("путь HTML-отчёта не должен совпадать с входным JSON")
    write_pretty_report(report, output, scenario)
    print(f"HTML-отчёт: {output}")
    return 0


async def _run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    scenario = parse_scenario(args.scenario.read_bytes())
    # Предстартовая проверка портала: недоступность видна до окна с кодом 2.
    _probe_portal(config.portal_url, ignore_https_errors=config.ignore_https_errors)
    # Семантика флага: argv сильнее TOML, TOML сильнее дефолта — единый мердж здесь.
    repeat = config.repeat if args.repeat is None else args.repeat
    report_path = config.report_path if args.report is None else args.report
    # Автолог прогона (follow-up V-4): диагножурнал разрешения целей рядом с
    # отчётом (<отчёт>.json → <отчёт>.log) на каждый run — без env-переключателя;
    # шапка (команда/сценарий/отчёт), строки [resolve] допишет session. Отказ
    # открытия журнала прогон не срывает (best-effort внутри diaglog). Имя
    # журнала обязано расходиться с артефактом: путь, уже оканчивающийся
    # .log, получил бы with_suffix(".log") самого себя — JSON-отчёт затёр бы
    # собственный журнал.
    open_diag_log(_paired_log_path(report_path))
    diag_log(f"[diag] команда run: сценарий {args.scenario}, отчёт {report_path}")
    print(f"Открываю портал {config.portal_url} ...")
    session = BrowserSession(
        config.portal_url, ignore_https_errors=config.ignore_https_errors
    )
    try:
        await session.open(viewport=scenario.viewport)
        _await_login_confirmation()
        session.confirm_login()
        # Снапшот окружения — один на прогон, сразу после подтверждения входа;
        # версия браузера и режим окна — через интерфейс сессии (AD-9). Передаётся
        # вниз неизменяемым, до отчёта доезжает тем же объектом.
        env_profile = EnvProfile(
            portal_profile=config.portal_profile,
            portal_url=config.portal_url,
            browser_version=session.browser_version(),
            mode=session.runtime_mode(),
            machine=platform.platform(),
            python_version=platform.python_version(),
        )
        # Наблюдатель прогресса (FR-19) — один экземпляр обоим потребителям
        # событий: под --verbose это verbose-журнал (история 8), без него —
        # живая строка прогресса (какая итерация из скольких и какой шаг из
        # скольких; stderr, печатается только терминалом).
        journal = VerboseJournal() if args.verbose else None
        observer = (
            journal
            if journal is not None
            else RunProgress(len(scenario.steps), repeat, config.warmup)
        )
        replayer = Replayer(
            session,
            config.portal_url,
            step_delay_ms=config.step_delay_budget_ms,
            step_timeout_ms=config.step_timeout_ms,
            materialize_probe_max_ms=config.materialize_probe_max_ms,
            observer=observer,
        )
        runner = BenchmarkRunner(
            replayer,
            repeat=repeat,
            warmup=config.warmup,
            env_profile=env_profile,
            observer=observer,
        )
        report = await runner.run(scenario)
        write_report(report, report_path)
        print(render_stdout(report))
        # Наблюдаемость best-effort пропусков наведений (follow-up D-2(vii)):
        # добавочная строка stdout только при непустом списке пропусков.
        skipped_note = render_skipped_hovers(replayer.skipped_hover_steps)
        if skipped_note is not None:
            print(skipped_note)
        # Наблюдаемость зонда материализации (follow-up V-1): добавочная строка
        # stdout только при непустом списке активаций; JSON-отчёт v1 не меняется.
        probe_note = render_materialize_probes(replayer.materialize_probe_steps)
        if probe_note is not None:
            print(probe_note)
        print(f"Отчёт: {report_path}")
        return 0 if report.outcome is Outcome.COMPLETED else 1
    finally:
        await session.close()
        close_diag_log()


def _await_login_confirmation() -> None:
    """Ждёт ручного входа; закрытый stdin или Ctrl+C до старта прогона — отказ сессии (AD-3).

    Вызывается из корутины команды на потоке цикла событий: блокирующий input()
    замораживает цикл на время ожидания входа — так же, как синхронная версия
    блокировала весь процесс; Ctrl+C приходит сюда же и ловится ниже.
    """

    try:
        input(_LOGIN_PROMPT)
    except EOFError as exc:
        raise SessionError("вход не подтверждён: стандартный ввод закрыт") from exc
    except KeyboardInterrupt as exc:
        raise SessionError("прервано до начала прогона") from exc


async def _record(args: argparse.Namespace) -> int:
    """Команда record: сквозной цикл записи пули (epic-recorder).

    load_config → проба портала (недоступность — код 2 до открытия окна, как в
    run) → сессия в режиме record (скрипт до первого документа, доставка ровно
    одним биндингом, AD-4) → гейт входа → командный цикл консоли. Окно закрывается
    в finally при любом исходе.
    """

    config = load_config(args.config)
    _probe_portal(config.portal_url, ignore_https_errors=config.ignore_https_errors)
    # Окно записи и viewport сохраняемого сценария — одно значение из config
    # (ключи window_width/window_height, дефолты в config.py, AD-10); применяется
    # при создании контекста сессии один раз (R-8). Прогон всегда открывает окно
    # по viewport самого сценария — ключи записи на него не влияют (тикет 23).
    viewport = Viewport(width=config.window_width, height=config.window_height)
    print(f"Открываю портал {config.portal_url} ...")
    session = BrowserSession(
        config.portal_url, ignore_https_errors=config.ignore_https_errors
    )
    try:
        await session.open(
            viewport=viewport,
            injection_mode=InjectionMode.RECORD,
            css_path_max_depth=config.css_path_max_depth,
            css_path_max_chars=config.css_path_max_chars,
        )
        _await_login_confirmation()
        session.confirm_login()
        return await _record_loop(session, args.output, viewport)
    finally:
        await session.close()


def _fact_histogram(facts: Sequence[Mapping[str, object]]) -> str:
    """Гистограмма типов фактов сегмента для строки статистики записи.

    Детерминированная строка (алфавитный порядок имен типов): сколько фактов
    каждого типа дошло до сборщика до свёртки в шаги — по ней видно фактическое
    поведение сессии и потери доставки; факты без строкового type игнорируются.
    """

    counts: dict[str, int] = {}
    for fact in facts:
        kind = fact.get("type")
        if kind == FACT_READY:
            continue
        if isinstance(kind, str):
            counts[kind] = counts.get(kind, 0) + 1
    return ", ".join(f"{name} {counts[name]}" for name in sorted(counts))


def _read_record_commands(
    commands: asyncio.Queue[str | KeyboardInterrupt | None],
    loop: asyncio.AbstractEventLoop,
) -> None:
    """Чтение stdin команд записи потоком-демоном: строки доставляются в очередь
    цикла событий через call_soon_threadsafe; Ctrl+C, пришедший в input() этого
    потока, передаётся в цикл как команда-исключение (прежняя механика)."""

    def _enqueue(item: str | KeyboardInterrupt | None) -> None:
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(commands.put_nowait, item)
        except RuntimeError:  # цикл закрыт на завершении — поток отработает вхолостую
            pass

    try:
        while True:
            try:
                _enqueue(input())
            except EOFError:
                break
            except KeyboardInterrupt as exc:
                _enqueue(exc)
                break
    finally:
        _enqueue(None)


async def _empty_segment_diagnostics(session: BrowserSession) -> str:
    """Строка журнала для сегмента, закрывшегося без единого факта.

    Пустой сегмент — единственный случай, когда «фактов 0: нет» не объясняет
    причину: гистограмма пуста, а прогон живой. Зонд записываемого документа
    отвечает, дошёл ли поток фактов до Python и наблюдает ли record-скрипт тот
    документ, где происходили действия (иначе повторный живой прогон вслепую).
    Отказ зонда глушится: диагностика не имеет права рвать сессию записи —
    best-effort, как и сам diaglog.
    """

    try:
        return f"Диагностика записываемого документа: {await session.record_diagnostics()}"
    except SessionError as exc:
        return f"Диагностика записываемого документа недоступна: {exc}"


async def _capture_ready_facts(
    session: BrowserSession, facts: list[dict[str, object]]
) -> None:
    captured = await session.consume_record_facts()
    if not captured:
        return
    facts.extend(captured)
    if any(fact.get("type") in _READY_TRIGGER_FACTS for fact in captured):
        await session.wait_ready()
        facts.append({"type": FACT_READY, "t": await session.record_timestamp()})


async def _record_loop(session: BrowserSession, output: Path, viewport: Viewport) -> int:
    """Строчный цикл start/stop/save/quit (матрица I/O истории).

    Шаги собирает только core.recorder; файл пишется через serialize_scenario —
    строгий parse_scenario принимает его без правок. Viewport записи приходит
    из config тем же значением, что открыло окно сессии, и попадает в
    сохраняемый сценарий (тикет 23). EOF и Ctrl+C завершают без сохранения с
    кодом 1; quit — штатный выход с кодом 0; save продолжает цикл (можно
    записать ещё и перезаписать файл). Автолог записи (follow-up V-4): на
    входе открывается журнал рядом со сценарием (<сценарий>.json →
    <сценарий>.log), каждая строка цикла печати идёт tee — stdout дословно
    прежний, та же строка дописывается в журнал; журнал закрывается на всех
    выходах. Команды читает поток-демон и доставляет их в очередь цикла
    событий; опрос очереди — с прежним интервалом _RECORD_POLL_INTERVAL_S,
    но между опросами цикл событий свободен: playwright-события записи
    (биндинги, диалоги, скачивания) доставляются без прерывания цикла.
    """

    def _echo(line: str) -> None:
        """Tee строки цикла записи (follow-up V-4): print дословно прежнему
        плюс допись той же строки в диагножурнал (отказ записи глушится
        best-effort внутри diaglog)."""

        print(line)
        diag_log(line)

    # Имя журнала обязано расходиться с выходным сценарием: путь, уже
    # оканчивающийся .log, получил бы with_suffix(".log") самого себя — save
    # записал бы JSON поверх tee-журнала и следующий _echo испортил бы файл.
    open_diag_log(_paired_log_path(output))
    _echo(f"Команды записи: {_RECORD_COMMANDS}.")
    start_path: str | None = None
    steps: list[Step] = []
    editor_targets: dict[str, tuple[Target, ...]] = {}
    editor_final_states: dict[str, str | tuple[str, ...]] = {}
    saves: list[SaveEvent] = []
    recording = False
    unsaved = False  # есть шаги, не попавшие в файл после последнего save
    segment_index = 0
    segment_started: float | None = None
    pending_facts: list[dict[str, object]] = []
    commands: asyncio.Queue[str | KeyboardInterrupt | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    threading.Thread(
        target=_read_record_commands,
        args=(commands, loop),
        daemon=True,
    ).start()
    try:
        while True:
            if recording:
                await _capture_ready_facts(session, pending_facts)
            try:
                raw_command = commands.get_nowait()
            except asyncio.QueueEmpty:
                await asyncio.sleep(_RECORD_POLL_INTERVAL_S)
                continue
            if isinstance(raw_command, KeyboardInterrupt):
                raise raw_command
            if raw_command is None:
                if recording:
                    _echo("Запись ещё идёт: открытый сегмент будет потерян.")
                _echo("Стандартный ввод закрыт: завершение без сохранения.")
                _echo(
                    f"[{datetime.now():%H:%M:%S}] Запись прервана: сегментов "
                    f"{segment_index}, шагов всего {len(steps)}."
                )
                return 1
            command = raw_command.strip()
            if command == "start":
                if recording:
                    _echo("Запись уже идёт: повторный start проигнорирован.")
                    continue
                await session.wait_ready()
                await session.consume_record_facts()  # факты до старта в шаги не попадают
                pending_facts.clear()
                if start_path is None:
                    start_path = await session.current_path()
                recording = True
                segment_index += 1
                segment_started = time.monotonic()
                _echo("Запись начата: выполняйте действия в окне портала.")
                _echo(f"[{datetime.now():%H:%M:%S}] Сегмент {segment_index} открыт.")
            elif command == "stop":
                if not recording:
                    _echo("Запись не активна: команда stop проигнорирована.")
                    continue
                recording = False
                await session.wait_ready()
                facts = tuple(pending_facts)
                pending_facts.clear()
                result = collect_result(facts, stream_from_open=False)
                # События сохранения сегмента несут индекс шага-триггера внутри
                # сегмента; в сценарии индекс глобальный — сдвигаем на длину
                # уже накопленных шагов.
                segment_offset = len(steps)
                steps.extend(result.steps)
                editor_targets.update(result.editor_targets)
                editor_final_states.update(result.editor_final_states)
                saves.extend(
                    replace(save, step=save.step + segment_offset)
                    for save in result.saves
                )
                if result.steps:
                    unsaved = True
                _echo(
                    f"Запись остановлена: добавлено шагов {len(result.steps)}, "
                    f"всего {len(steps)}."
                )
                # Журнал записи: открытие диалога, скачивание/вкладка и SPA без
                # действия-владельца; исход диалога уже записан шагом dialog.
                for line in _record_journal_lines(facts, result.orphan_spa):
                    _echo(line)
                single_text = _single_text_targets_note(result.steps)
                if single_text is not None:
                    _echo(single_text)
                segment_duration = (
                    0.0 if segment_started is None else time.monotonic() - segment_started
                )  # недостижимо: stop только при активной записи, где segment_started ставится
                histogram = _fact_histogram(facts)
                _echo(
                    f"[{datetime.now():%H:%M:%S}] Сегмент {segment_index}: "
                    f"{segment_duration:.1f} с, фактов "
                    f"{sum(fact.get('type') != FACT_READY for fact in facts)}: "
                    f"{histogram or 'нет'}."
                )
                if not any(
                    fact.get("type") not in _NON_DOCUMENT_FACTS for fact in facts
                ):
                    _echo(await _empty_segment_diagnostics(session))
                segment_started = None
            elif command == "save":
                if recording:
                    _echo("Запись ещё идёт: сначала остановите её командой stop.")
                    continue
                if not steps:
                    _echo("Нет записанных шагов: файл не создан.")
                    continue
                if start_path is None:  # недостижимо: шаги появляются только после start
                    _echo("Нет пути начала записи: файл не создан.")
                    continue
                scenario = build_scenario(
                    start_path,
                    viewport,
                    steps,
                    editor_targets=editor_targets,
                    editor_final_states=editor_final_states,
                    saves=saves,
                )
                output.write_text(serialize_scenario(scenario), encoding="utf-8")
                unsaved = False
                _echo(f"Сценарий сохранён: {output} (шагов: {len(steps)}).")
            elif command == "quit":
                if recording:
                    _echo("Запись ещё идёт: открытый сегмент будет потерян.")
                if steps and unsaved:
                    _echo("Выход: несохранённые шаги потеряны.")
                else:
                    _echo("Выход.")
                _echo(
                    f"[{datetime.now():%H:%M:%S}] Запись завершена: сегментов "
                    f"{segment_index}, шагов всего {len(steps)}."
                )
                return 0
            else:
                _echo(f"Неизвестная команда {command!r}. Доступны: {_RECORD_COMMANDS}.")
    except KeyboardInterrupt:
        if recording:
            _echo("Запись ещё идёт: открытый сегмент будет потерян.")
        _echo("Прервано (Ctrl+C): завершение без сохранения; сохранить можно было командой save.")
        _echo(
            f"[{datetime.now():%H:%M:%S}] Запись прервана: сегментов "
            f"{segment_index}, шагов всего {len(steps)}."
        )
        return 1
    finally:
        close_diag_log()


def _run_cli_command(coro: Coroutine[Any, Any, int]) -> int:
    """Исполняет корутину команды в собственном «голом» цикле событий (AD-8).

    Цикл намеренно голый: asyncio.run не используется, потому что его Runner
    ставит собственный обработчик SIGINT через signal.signal (пины «cli не
    устанавливает обработчиков сигналов» остаются зелёными); обработчики не
    ставятся и здесь. Ctrl+C, пришедший во время await-ожидания корутины,
    выходит из run_until_complete как KeyboardInterrupt — он доставляется
    обратно в корутину исключением её ожидающего futures, и ловцы прерываний
    внутри core (частичный отчёт прогона, сообщение цикла записи) срабатывают
    как в синхронной версии; результат команды возвращается обычным путём.
    Вызов из работающего цикла событий не допускается: команда заводится
    только из синхронной точки входа main().
    """

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        task = loop.create_task(coro)
        try:
            return loop.run_until_complete(task)
        except KeyboardInterrupt:
            if task.done():
                raise  # корутина сама возбудила прерывание — прежнее поведение
            waiter = getattr(task, "_fut_waiter", None)
            if waiter is None or waiter.done():
                raise  # доставить некуда — прерывание уходит наверх
            waiter.set_exception(KeyboardInterrupt())
            return loop.run_until_complete(task)
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа консольной команды ``fbg``; код возврата отражает исход.

    Команды run и record исполняются в собственном цикле событий
    (_run_cli_command); report — чистый рендер файлов, цикл не заводится.
    """

    args = _build_parser().parse_args(argv)
    try:
        if args.command == "record":
            return _run_cli_command(_record(args))
        if args.command == "report":
            return _pretty_report(args)
        return _run_cli_command(_run(args))
    except ContractValidationError as exc:
        print(f"Контракт отклонён: {exc}", file=sys.stderr)
        return 2
    except ConfigError as exc:
        print(f"Конфигурация: {exc}", file=sys.stderr)
        return 2
    except SessionError as exc:
        print(f"Сессия: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError) as exc:
        print(f"Файлы: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
