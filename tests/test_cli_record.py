"""Матрица I/O подкоманды record: командный цикл, границы ошибок, канон файла.

Сквозной cli-тест без браузера: BrowserSession подменяется fake-сессией записи
(open в режиме RECORD, consume_record_facts отдаёт заготовленный поток фактов,
current_path — фиксированный путь), проба портала глушится; проверяются команды
start/stop/save/quit, коды возврата и файл сценария строгим разбором.
Потоки фактов ввода (периоды фокуса, снимки значения, управляющие клавиши)
коалесцируются в type/keypress тем же командным циклом; pointer-линия
(select/hover/scroll/drag) собирается там же.
"""

from __future__ import annotations

import json
import signal
from pathlib import Path
from typing import Any

import pytest

from fbg import diaglog
from fbg.cli import main as cli_main
from fbg.cli.config import DEFAULT_WINDOW_HEIGHT, DEFAULT_WINDOW_WIDTH, ConfigError
from fbg.models.scenario import (
    MASKED_VALUE,
    Coords,
    DragCoords,
    Target,
    TargetKind,
    Transition,
    Viewport,
    parse_scenario,
    serialize_scenario,
)
from fbg.platform.injection import (
    DEFAULT_CSS_PATH_MAX_CHARS,
    DEFAULT_CSS_PATH_MAX_DEPTH,
    InjectionMode,
)
from fbg.platform.session import SessionError

# Фабрики форм фактов записи — общие с test_recorder (tests/recorder_facts).
from .recorder_facts import (
    _click_fact,
    _dialog_fact,
    _doc_start_fact,
    _download_fact,
    _drag_fact,
    _epoch_end_fact,
    _field_end_fact,
    _field_focus_fact,
    _field_input_fact,
    _hover_fact,
    _key_fact,
    _scroll_fact,
    _select_fact,
    _spa_fact,
    _tab_fact,
)

#: Минимальный валидный конфиг (как для run).
MINIMAL = 'portal_url = "https://portal.example"\n'

#: Поток фактов счастливого пути: клик перед полной навигацией (доходит
#: немедленной capture-доставкой, границу документов даёт doc_start нового
#: документа; флуш с epoch_end — best-effort механика буфера) — AC пули R-9.
#: Дескриптор несёт текст и css-хвост (классы ссылки).
NAVIGATION_FACTS: tuple[dict[str, object], ...] = (
    _click_fact(text="Перейти далее", css="a.dh-next"),
    _epoch_end_fact(),
)

#: Поток ввода в два поля с паролем: периоды фокуса, снимки значения на каждый
#: input, Enter границей; значение пароля страница отдаёт уже замаскированным
#: (NFR-6) — секрета в потоке нет по построению.
TYPING_TWO_FIELDS: tuple[dict[str, object], ...] = (
    _field_focus_fact(test_id="login-field"),
    _click_fact(test_id="login-field", text=None, css=None),
    _field_input_fact("админ"),
    _field_end_fact(),
    _field_focus_fact(placeholder="пароль", css="input.dh-password"),
    _field_input_fact(MASKED_VALUE),
    _key_fact("Enter"),
)

#: Ввод, завершённый Enter и полной навигацией: исход достаётся последнему
#: открытому шагу — keypress (тип закрылся до границы).
ENTER_NAVIGATION_FACTS: tuple[dict[str, object], ...] = (
    TYPING_TWO_FIELDS[0],
    TYPING_TWO_FIELDS[1],
    _field_input_fact("логин"),
    _key_fact("Enter"),
    _doc_start_fact(),
)

#: Диагностические события при записи (OQ-3, R8): нативный диалог, скачивание
#: и вторая вкладка — шагов не создают; doc_start поглощает открытый клик.
DIAG_FACTS: tuple[dict[str, object], ...] = (
    _click_fact(test_id="go", text=None, css=None),
    _dialog_fact(),
    _download_fact(),
    _tab_fact(),
    _doc_start_fact(path="/after-dialog.html"),
)

#: Смена документа без действия-владельца посреди диагностического шума:
#: поле закрыто field_end (действие), граница неучтённая — navigate синтезируется.
OWNERLESS_NAVIGATION_WITH_NOISE: tuple[dict[str, object], ...] = (
    _field_focus_fact(test_id="query"),
    _field_input_fact("запрос"),
    _dialog_fact(method="confirm"),
    _download_fact(),
    _tab_fact(),
    _field_end_fact(),
    _doc_start_fact(path="/results?q=1"),
)

#: Сегмент pointer-линии (4 действия): change нативного select закрывается своим
#: SPA-исходом; серия из двух оконных прокруток сворачивается к последней точке;
#: перенос — одним фактом пары dragstart/dragend. Конец потока закрывает открытые
#: серии и drag без исхода (none). Select несёт css-хвост самого селекта.
POINTER_ACTIONS_FACTS: tuple[dict[str, object], ...] = (
    _select_fact(value="msk", test_id="city-select", css="select.dh-city"),
    _spa_fact(),
    _hover_fact(test_id="hover-zone", text=None),
    _scroll_fact(x=0, y=100),
    _scroll_fact(x=0, y=600),
    _drag_fact(from_x=40, from_y=60, to_x=140, to_y=260),
)

#: Наведение на цель клика непосредственно перед кликом: серия отброшена правилом
#: значимости (клик сам достигает hover-состояния при реплее) — шаг один.
HOVER_BEFORE_CLICK_FACTS: tuple[dict[str, object], ...] = (
    _hover_fact(test_id="btn", text=None),
    _click_fact(test_id="btn", text=None, css=None),
)

#: Сегмент «только классы»: элемент без семантики (span.dh-nav__toggle с
#: click.stop на портале) впервые записывается css-целью.
CSS_ONLY_FACTS: tuple[dict[str, object], ...] = (
    _click_fact(text=None, css="span.dh-nav__toggle"),
)


class FakeRecordSession:
    """Подмена браузерной грани команды record; очереди фактов сливаются FIFO."""

    def __init__(self, portal_url: str, *, ignore_https_errors: bool = False) -> None:
        self.portal_url = portal_url
        self.ignore_https_errors = ignore_https_errors
        self.opened_with: dict[str, object] | None = None
        self.facts_queue: list[tuple[dict[str, object], ...]] = []
        self.current_path_value = "/index.html"
        self.consumed_calls = 0
        self.ready_calls = 0
        self.timestamp_ms = 0
        self.closed = False
        #: Строка-зонд записываемого документа (session.record_diagnostics).
        self.diagnostics_value = "адрес https://portal.example/index.html"
        #: Не None — чтение зонда падает SessionError с этим текстом.
        self.diagnostics_error: str | None = None
        self.diagnostics_calls = 0

    async def open(
        self,
        viewport: object = None,
        injection_mode: object = None,
        *,
        css_path_max_depth: int = DEFAULT_CSS_PATH_MAX_DEPTH,
        css_path_max_chars: int = DEFAULT_CSS_PATH_MAX_CHARS,
    ) -> None:
        self.opened_with = {
            "viewport": viewport,
            "injection_mode": injection_mode,
            "css_path_max_depth": css_path_max_depth,
            "css_path_max_chars": css_path_max_chars,
        }

    def confirm_login(self) -> None:
        return None

    async def wait_ready(self) -> None:
        self.ready_calls += 1

    async def record_timestamp(self) -> int:
        self.timestamp_ms += 1000
        return self.timestamp_ms

    async def consume_record_facts(self) -> tuple[dict[str, object], ...]:
        self.consumed_calls += 1
        if self.facts_queue:
            return self.facts_queue.pop(0)
        return ()

    async def current_path(self) -> str:
        return self.current_path_value

    async def record_diagnostics(self) -> str:
        self.diagnostics_calls += 1
        if self.diagnostics_error is not None:
            raise SessionError(self.diagnostics_error)
        return self.diagnostics_value

    async def close(self) -> None:
        self.closed = True


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    facts_queue: list[tuple[dict[str, object], ...]],
    *,
    diagnostics_error: str | None = None,
) -> dict[str, Any]:
    captured: dict[str, Any] = {"sessions": []}

    def fake_session(
        portal_url: str, *, ignore_https_errors: bool = False
    ) -> FakeRecordSession:
        session = FakeRecordSession(portal_url, ignore_https_errors=ignore_https_errors)
        session.facts_queue = facts_queue
        session.diagnostics_error = diagnostics_error
        captured["sessions"].append(session)
        captured["session"] = session
        return session

    def fake_probe(_portal_url: str, *, ignore_https_errors: bool = False) -> None:
        captured["probe_ignore_https_errors"] = ignore_https_errors

    monkeypatch.setattr(cli_main, "_probe_portal", fake_probe)
    monkeypatch.setattr(cli_main, "BrowserSession", fake_session)
    return captured


def _feed_stdin(monkeypatch: pytest.MonkeyPatch, lines: list[str]) -> None:
    """Построчный stdin: первая строка — Enter подтверждения входа; исчерпание —
    EOFError (поток закрыт)."""

    iterator = iter(lines)

    def fake_input(_prompt: str = "") -> str:
        try:
            return next(iterator)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", fake_input)


def _run_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, output: str) -> int:
    (tmp_path / "fbg.toml").write_text(MINIMAL, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return cli_main.main(["record", output])


def test_happy_path_saves_click_before_navigation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Счастливый путь матрицы: start → (клик, полная навигация) → stop → save;
    клик перед навигацией в файле, строгий разбор проходит, quit завершает цикл."""

    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    session: FakeRecordSession = captured["session"]
    # Сессия открыта в режиме record с дефолтным окном записи 1920×900
    # (тикет 23: осознанная смена дефолта; AD-4, R-8).
    assert session.opened_with is not None
    mode = session.opened_with["injection_mode"]
    assert isinstance(mode, InjectionMode) and mode is InjectionMode.RECORD
    assert session.opened_with["viewport"] == Viewport(width=1920, height=900)
    assert session.closed is True  # окно закрыто в finally
    # Двойной слив: очистка до старта и слив при stop; каждому предшествует readiness.
    assert session.consumed_calls == 2
    assert session.ready_calls == 3  # start, action-to-ready замер, stop
    saved = tmp_path / "recorded.json"
    assert saved.is_file()
    scenario = parse_scenario(saved.read_bytes())
    assert len(scenario.steps) == 1
    step = scenario.steps[0]
    assert step.type.value == "click"
    assert step.transition is Transition.FULL  # клик перед полной навигацией
    # Упорядоченный targets[]: текст семантикой первым, css замыкает.
    assert [(target.kind.value, target.value) for target in step.targets] == [
        ("text", "Перейти далее"),
        ("css", "a.dh-next"),
    ]
    assert scenario.start_path == "/index.html"  # pathname момента start
    assert "Сценарий сохранён" in out


def test_record_saves_action_to_ready_duration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    facts = (_click_fact(t=100), {**_epoch_end_fact(), "t": 150})
    _install_fakes(monkeypatch, [(), facts])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])

    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())

    assert scenario.steps[0].duration_ms == 900.0
    assert scenario.duration_ms == 900.0


def test_saved_file_is_pure_schema_canon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Файл не содержит ничего кроме канона схемы v1 (AC): ровно поля корня и
    шага; сериализация идемпотентна."""

    _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    raw = (tmp_path / "recorded.json").read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert set(payload) == {"schema_version", "start_path", "viewport", "steps"}
    assert set(payload["steps"][0]) == {"id", "type", "targets", "transition"}
    scenario = parse_scenario(raw.encode("utf-8"))
    assert serialize_scenario(parse_scenario(serialize_scenario(scenario))) == (
        serialize_scenario(scenario)
    )
    assert scenario.viewport == Viewport(width=1920, height=900)  # дефолт тикета 23


def test_typing_two_fields_saves_type_steps_and_masked_password(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI-поток ввода (матрица I/O): два периода фокуса и Enter собираются в
    click/type/type/keypress; пароль в файле — только MASKED_VALUE; strict-разбор
    проходит."""

    _install_fakes(monkeypatch, [(), TYPING_TWO_FIELDS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "Сценарий сохранён" in out
    raw = (tmp_path / "recorded.json").read_text(encoding="utf-8")
    assert "супер-секрет" not in raw  # секрета нет ни в одном факте потока
    scenario = parse_scenario(raw.encode("utf-8"))
    assert [step.type.value for step in scenario.steps] == [
        "click",
        "type",
        "type",
        "keypress",
    ]
    login_click, login_type, password_type, enter_press = scenario.steps
    assert login_click.targets[0].value == "login-field"
    assert login_click.transition is Transition.NONE
    assert login_type.value == "админ"
    assert password_type.value == MASKED_VALUE  # value ровно маркер схемы
    # Css-хвост поля: placeholder семантикой первым, css самого input замыкает.
    assert [(target.kind.value, target.value) for target in password_type.targets] == [
        ("placeholder", "пароль"),
        ("css", "input.dh-password"),
    ]
    assert enter_press.key == "Enter"
    assert enter_press.targets == () and enter_press.value is None


def test_enter_boundary_after_typing_classifies_keypress_full(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Навигация сразу после Enter: type закрыт клавишей (none), исход навигации
    достаётся keypress — «исход достаётся последнему открытому шагу»."""

    _install_fakes(monkeypatch, [(), ENTER_NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert [step.type.value for step in scenario.steps] == ["click", "type", "keypress"]
    assert [step.transition for step in scenario.steps] == [
        Transition.NONE,
        Transition.NONE,
        Transition.FULL,
    ]
    assert scenario.steps[1].value == "логин"
    assert scenario.steps[2].key == "Enter"


def test_save_without_steps_creates_no_file_and_continues(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """save без шагов: файл НЕ создаётся, сообщение «нет записанных шагов»,
    цикл продолжается (quit после save)."""

    _install_fakes(monkeypatch, [(), ()])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert not (tmp_path / "recorded.json").exists()
    assert "записанных шагов: файл не создан" in out
    assert "Сценарий сохранён" not in out


def test_unknown_command_prints_hint_and_continues(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_fakes(monkeypatch, [])
    _feed_stdin(monkeypatch, ["", "begin", "СТАРТ", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert out.count("Неизвестная команда") == 2
    assert "start | stop | save | quit" in out


def test_eof_finishes_without_saving_with_code_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """EOF stdin: завершение как quit с предупреждением, без сохранения, код 1."""

    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start"])  # stop не введён — поток закрылся
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 1
    assert not (tmp_path / "recorded.json").exists()
    assert "без сохранения" in out
    assert captured["session"].closed is True


def test_keyboard_interrupt_in_loop_finishes_with_code_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl+C в цикле: завершение без сохранения, код 1, подсказка про save,
    окно закрывается в finally."""

    captured = _install_fakes(monkeypatch, [])

    calls: dict[str, int] = {"n": 0}

    def interrupting_input(_prompt: str = "") -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return ""  # Enter подтверждения входа
        raise KeyboardInterrupt  # Ctrl+C после старта цикла

    monkeypatch.setattr("builtins.input", interrupting_input)
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 1
    assert not (tmp_path / "recorded.json").exists()
    assert "save" in out
    assert captured["session"].closed is True


def test_double_start_is_ignored_without_duplicate_drains(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Повторный start игнорируется: подсказка, лишних сливов и дублей шагов нет."""

    captured = _install_fakes(monkeypatch, [(), (), ()])
    _feed_stdin(monkeypatch, ["", "start", "start", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "повторный start проигнорирован" in out
    # Повторный start не делает дополнительной очистки; третий вызов — опрос monitor.
    assert captured["session"].consumed_calls == 3


def test_stop_without_start_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured = _install_fakes(monkeypatch, [])
    _feed_stdin(monkeypatch, ["", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    assert code == 0
    assert captured["session"].consumed_calls == 0  # stop до start никуда не ходил


def test_save_while_recording_waits_for_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """save при активной записи: подсказка, файл не пишется; после stop и save —
    пишется (цикл продолжается)."""

    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "save", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "сначала остановите её командой stop" in out
    assert (tmp_path / "recorded.json").is_file()
    assert captured["session"].consumed_calls == 3  # save не сливает; третий — опрос monitor


def test_ignore_https_errors_flows_to_record_probe_and_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured = _install_fakes(monkeypatch, [])
    _feed_stdin(monkeypatch, ["", "quit"])
    (tmp_path / "fbg.toml").write_text(
        MINIMAL + "ignore_https_errors = true\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    assert cli_main.main(["record", "recorded.json"]) == 0
    assert captured["probe_ignore_https_errors"] is True
    session: FakeRecordSession = captured["session"]
    assert session.ignore_https_errors is True


def test_unreachable_portal_fails_with_code_2_before_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Проба не прошла: окно не открывается — ConfigError, код 2 (как в run)."""

    captured = _install_fakes(monkeypatch, [])

    def refusing(_portal_url: str, *, ignore_https_errors: bool = False) -> None:
        raise ConfigError("портал недоступен: https://portal.example: отказ соединения")

    monkeypatch.setattr(cli_main, "_probe_portal", refusing)
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    assert code == 2
    assert captured["sessions"] == []  # сессия не создавалась


def test_record_installs_no_signal_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Структурный тест AD-8: команда record не ставит обработчиков сигналов;
    Ctrl+C ловится как исключение KeyboardInterrupt, SIGINT-ловушка одна —
    в core.benchmark."""

    _install_fakes(monkeypatch, [])
    _feed_stdin(monkeypatch, ["", "start", "stop", "quit"])

    installed: list[int] = []

    def spy_signal(signum: int, handler: object) -> None:
        installed.append(signum)

    monkeypatch.setattr(signal, "signal", spy_signal)
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    assert code == 0
    assert installed == []


def test_recording_resumes_across_stop_start_cycles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Несколько циклов start/stop накапливают шаги; start_path берётся один раз —
    на первом start; факты между циклами в шаги не попадают."""

    second_cycle: tuple[dict[str, object], ...] = (
        _click_fact(epoch=5, test_id="again", text=None, css=None),
    )
    _install_fakes(monkeypatch, [(), NAVIGATION_FACTS, (), second_cycle])
    _feed_stdin(monkeypatch, ["", "start", "stop", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    assert code == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert len(scenario.steps) == 2
    assert scenario.start_path == "/index.html"
    assert [step.transition for step in scenario.steps] == [Transition.FULL, Transition.NONE]
    assert [step.targets[0].kind.value for step in scenario.steps] == ["text", "test-id"]


# ------------------------------------- журнал записи при stop (диагностика OQ-3, R8)


def test_stop_prints_record_journal_for_diag_events(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Журнал записи при stop: нативный диалог, скачивание и вторая вкладка
    печатаются строками журнала и шагов не создают; doc_start поглощает открытый
    клик (исход достаётся действию, navigate не дублируется)."""

    _install_fakes(monkeypatch, [(), DIAG_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "нативных диалогов 1 (alert)" in out
    assert "скачиваний файлов 1" in out
    assert "новых вкладок 1" in out
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert [step.type.value for step in scenario.steps] == ["click"]
    assert scenario.steps[0].transition is Transition.FULL


def test_stop_prints_journal_line_for_orphan_spa(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Матрица «SPA без владельца»: SPA-переходы без записанного действия
    печатаются счётчиком в журнале записи и шагов не создают; SPA после действия
    (владелец есть) строку журнала не даёт."""

    facts: tuple[dict[str, object], ...] = (
        {"type": "click", "epoch": 1, "test_id": "link", "label": None, "text": None},
        {"type": "spa"},  # владелец есть: поглощён, не считается
        {"type": "spa"},  # сирота
        {"type": "spa"},  # вторая сирота
    )
    _install_fakes(monkeypatch, [(), facts])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "SPA-переходов без записанного действия 2" in out
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert [step.type.value for step in scenario.steps] == ["click"]
    assert scenario.steps[0].transition is Transition.SPA


def test_stop_saves_navigate_step_and_journal_amid_diag_noise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Смена документа без действия-владельца (адресная строка/назад-вперёд)
    сохраняется navigate-шагом с путём нового документа; диагностический шум
    строки журнала даёт, а шаги не портит."""

    _install_fakes(monkeypatch, [(), OWNERLESS_NAVIGATION_WITH_NOISE])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert [step.type.value for step in scenario.steps] == ["type", "navigate"]
    navigate = scenario.steps[1]
    assert navigate.value == "/results?q=1"
    assert navigate.transition is Transition.FULL
    assert navigate.targets == ()
    assert "нативных диалогов 1 (confirm)" in out
    assert "скачиваний файлов 1" in out
    assert "новых вкладок 1" in out


def test_leading_doc_start_of_cli_segment_is_navigation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Окно CLI-сегмента: стартовый анонс слит на start («факты до старта в шаги
    не попадают»), поэтому ведущий doc_start собранного сегмента — настоящая
    навигация без действия-владельца и обязан попасть в сценарий navigate-шагом
    (регресс позиционного правила первой реализации)."""

    segment: tuple[dict[str, object], ...] = (
        {"type": "doc_start", "epoch": 2, "path": "/address-bar.html"},
        {"type": "click", "epoch": 2, "test_id": "act", "label": None, "text": None},
    )
    _install_fakes(monkeypatch, [(), segment])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    assert code == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert [(step.type.value, step.transition.value) for step in scenario.steps] == [
        ("navigate", "full"),
        ("click", "none"),
    ]
    assert scenario.steps[0].value == "/address-bar.html"
    assert scenario.steps[0].targets == ()


def test_happy_path_prints_no_journal_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Без диагностических событий строки журнала записи не печатаются вовсе;
    строка об однокандидатных шагах (follow-up D-2(iv)) тоже — шаг фикстуры
    несёт text+css (две цели)."""

    _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "Журнал записи" not in out
    assert "единственным text-кандидатом" not in out


# ------------------- журнал записи: шаги без резервного кандидата (D-2(iv))


def test_stop_prints_journal_line_for_single_text_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Шаг, свёдшийся к единственному text-кандидату (classless-цель без
    css_path), называется в журнале записи при stop со счётчиком: запасной
    цели у такого шага при реплее нет (HITL-сессия №7, «Оценки Архитектуры»);
    шаги с иными кандидатами в счёт не попадают."""

    segment: tuple[dict[str, object], ...] = (
        _click_fact(text="Одиночка", css=None),
        _click_fact(test_id="btn", text=None, css=None),
    )
    _install_fakes(monkeypatch, [(), segment])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    out = capsys.readouterr().out
    assert (
        "Журнал записи: шагов с единственным text-кандидатом 1 — "
        "запасной цели нет." in out
    )


# --------------------------------------------- pointer-линия в командном цикле cli


def test_pointer_actions_segment_saves_four_pointer_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Сегмент pointer-линии: select/hover/прокрутка/перенос собираются тем же
    командным циклом в шаги SELECT_OPTION/HOVER/SCROLL/DRAG_AND_DROP; серия из
    двух scroll сворачивается к последней точке; строгий разбор файла проходит."""

    _install_fakes(monkeypatch, [(), POINTER_ACTIONS_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert [step.type.value for step in scenario.steps] == [
        "select_option",
        "hover",
        "scroll",
        "drag_and_drop",
    ]
    select_step, hover_step, scroll_step, drag_step = scenario.steps
    # Select: цели по собственным атрибутам и css самого селекта
    # (test-id → css), value дословно; исход — наблюдённый spa.
    assert select_step.targets == (
        Target(TargetKind.TEST_ID, "city-select"),
        Target(TargetKind.CSS, "select.dh-city"),
    )
    assert select_step.value == "msk"
    assert select_step.transition is Transition.SPA
    # Hover и scroll закрыты концом потока — исхода не было.
    assert hover_step.targets == (Target(TargetKind.TEST_ID, "hover-zone"),)
    assert hover_step.transition is Transition.NONE
    assert scroll_step.coords == Coords(x=0, y=600)  # последняя точка серии
    assert scroll_step.targets == () and scroll_step.value is None
    assert scroll_step.transition is Transition.NONE
    assert drag_step.coords == DragCoords(from_x=40, from_y=60, to_x=140, to_y=260)
    assert drag_step.targets == () and drag_step.value is None
    assert drag_step.transition is Transition.NONE


def test_hover_before_click_is_dropped_in_cli_flow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Наведение на ту же цель непосредственно перед кликом шага не даёт:
    сохраняется только клик — лишний hover при реплее ничего бы не добавил."""

    _install_fakes(monkeypatch, [(), HOVER_BEFORE_CLICK_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert len(scenario.steps) == 1
    step = scenario.steps[0]
    assert step.type.value == "click"
    assert step.targets == (Target(TargetKind.TEST_ID, "btn"),)
    assert step.transition is Transition.NONE


def test_css_only_element_saves_css_targeted_click_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Матрица «Только классы» сквозным циклом cli: клик по элементу без
    семантики, но со стабильным классом, впервые записывается шагом с css-целью;
    файл строгим разбором валиден."""

    _install_fakes(monkeypatch, [(), CSS_ONLY_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    (step,) = scenario.steps
    assert step.type.value == "click"
    assert step.targets == (Target(TargetKind.CSS, "span.dh-nav__toggle"),)
    assert step.transition is Transition.NONE


def test_stop_prints_segment_duration_and_fact_histogram(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Статистика сегмента при stop: длительность, число фактов и алфавитная
    гистограмма типов — хронометраж S-1 и фактические действия сессии читаемы
    из консоли без вопросов к человеку; существующие строки цикла сохранены."""

    _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])  # click + epoch_end
    _feed_stdin(monkeypatch, ["", "start", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "Сегмент 1 открыт." in out
    assert "Запись остановлена: добавлено шагов 1, всего 1." in out
    assert "Сегмент 1: " in out and " с, фактов 2: click 1, epoch_end 1." in out
    assert "Запись завершена: сегментов 1, шагов всего 1." in out


def test_second_segment_numbering_and_empty_histogram_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Повторный start открывает сегмент 2; сегмент без фактов печатает «нет»
    вместо пустой гистограммы; итоговая строка суммирует оба сегмента."""

    _install_fakes(monkeypatch, [(), (), (), ()])
    _feed_stdin(monkeypatch, ["", "start", "stop", "start", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "Сегмент 1 открыт." in out and "Сегмент 2 открыт." in out
    assert "Сегмент 2: " in out and "фактов 0: нет." in out
    # Шагов нет: save не вызывался, quit завершает с пустым итогом шагов.
    assert "Запись завершена: сегментов 2, шагов всего 0." in out


def test_empty_segment_prints_document_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сегмент, закрытый без единого факта, получает строку-зонд записываемого
    документа: «фактов 0: нет» без причины — тупик живого прогона (журнал
    2026-12-21: 339 с записи, ноль фактов, причина не установлена). Зонд
    читается один раз и только на stop пустого сегмента."""

    captured = _install_fakes(monkeypatch, [(), ()])
    _feed_stdin(monkeypatch, ["", "start", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    session: FakeRecordSession = captured["session"]
    assert code == 0
    assert "фактов 0: нет." in out
    assert (
        "Диагностика записываемого документа: "
        "адрес https://portal.example/index.html"
    ) in out
    assert session.diagnostics_calls == 1


def test_nonempty_segment_does_not_probe_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сегмент с фактами зонд не читает: строка диагностики — ответ на пустой
    сегмент, лишнее чтение документа у здоровой сессии только шумит в журнале."""

    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    session: FakeRecordSession = captured["session"]
    assert code == 0
    assert "Диагностика записываемого документа" not in out
    assert session.diagnostics_calls == 0


def test_segment_with_only_save_responses_still_prints_document_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Тикет 2.25 + слой сохранений v8: фоновые сетевые save_response приходят
    из Playwright, а не из инжектированного скрипта документа. Если в сегменте
    нет ни одного факта из документа, зонд диагностики всё равно вызывается."""

    background = (
        {"type": "save_response", "status": 200, "method": "POST", "t": 100},
    )
    captured = _install_fakes(monkeypatch, [(), background])
    _feed_stdin(monkeypatch, ["", "start", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    session: FakeRecordSession = captured["session"]
    assert code == 0
    assert "save_response 1" in out
    assert (
        "Диагностика записываемого документа: "
        "адрес https://portal.example/index.html"
    ) in out
    assert session.diagnostics_calls == 1


def test_document_diagnostics_failure_keeps_record_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Отказ зонда не рвёт сессию записи: вместо снимка — строка «недоступна»,
    цикл продолжает работать (следующий сегмент пишется, save сохраняет файл,
    код 0). Диагностика не имеет права стоить сессии записи."""

    captured = _install_fakes(
        monkeypatch,
        [(), (), (), NAVIGATION_FACTS],
        diagnostics_error="execution context was destroyed",
    )
    _feed_stdin(monkeypatch, ["", "start", "stop", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    session: FakeRecordSession = captured["session"]
    assert code == 0
    assert (
        "Диагностика записываемого документа недоступна: "
        "execution context was destroyed"
    ) in out
    assert "Сценарий сохранён:" in out
    assert session.diagnostics_calls == 1


# ------------------------------------ честность сообщений выхода (свип эпика 2.7)


def test_quit_after_save_prints_clean_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """quit после успешного save без новых шагов: файл содержит всё сохранённое,
    сообщение о потере НЕ печатается — шаги уже в файле."""

    _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert (tmp_path / "recorded.json").is_file()
    assert "Выход." in out
    assert "потеряны" not in out


def test_quit_warns_while_recording_and_keeps_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """quit при активной записи: предупреждение об открытом сегменте, прежний
    код 0 и итоговая строка; несохранённых шагов ещё нет — сообщения о потере
    шагов нет."""

    _install_fakes(monkeypatch, [])
    _feed_stdin(monkeypatch, ["", "start", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "Запись ещё идёт: открытый сегмент будет потерян." in out
    assert "Выход." in out
    assert "Запись завершена: сегментов 1, шагов всего 0." in out


def test_eof_warns_while_recording_with_code_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """EOF при активной записи: предупреждение об открытом сегменте перед
    штатным завершением без сохранения, код 1 сохранён."""

    _install_fakes(monkeypatch, [()])
    _feed_stdin(monkeypatch, ["", "start"])  # stop не введён — поток закрылся
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 1
    assert "Запись ещё идёт: открытый сегмент будет потерян." in out
    assert "Стандартный ввод закрыт: завершение без сохранения." in out


def test_keyboard_interrupt_while_recording_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl+C при активной записи: предупреждение об открытом сегменте, прежние
    подсказка про save и код 1, окно закрывается в finally."""

    captured = _install_fakes(monkeypatch, [()])

    calls: dict[str, int] = {"n": 0}

    def interrupting_input(_prompt: str = "") -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return ""  # Enter подтверждения входа
        if calls["n"] == 2:
            return "start"  # запись активна на момент Ctrl+C
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupting_input)
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 1
    assert "Запись ещё идёт: открытый сегмент будет потерян." in out
    assert "Прервано (Ctrl+C)" in out
    assert captured["session"].closed is True


def test_stop_after_save_renews_unsaved_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """После save состояние несохранённости снимается, но новые шаги следующего
    stop возвращают его: quit вновь предупреждает о потере."""

    _install_fakes(monkeypatch, [(), NAVIGATION_FACTS, (), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "start", "stop", "quit"])
    code = _run_record(monkeypatch, tmp_path, "recorded.json")
    out = capsys.readouterr().out
    assert code == 0
    assert "Сценарий сохранён" in out
    assert "Выход: несохранённые шаги потеряны." in out


# --------------- проброс пределов css-пути из конфига (follow-up D-2(v), AD-10)


def test_css_path_limits_flow_from_toml_to_session_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TOML-ключи css_path_max_depth/css_path_max_chars доходят до открытия
    record-сессии типизированными int; прецедент потока step_timeout_ms."""

    (tmp_path / "fbg.toml").write_text(
        MINIMAL + "css_path_max_depth = 25\ncss_path_max_chars = 600\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "quit"])
    assert cli_main.main(["record", "recorded.json"]) == 0
    session: FakeRecordSession = captured["session"]
    assert session.opened_with is not None
    assert type(session.opened_with["css_path_max_depth"]) is int
    assert session.opened_with["css_path_max_depth"] == 25
    assert type(session.opened_with["css_path_max_chars"]) is int
    assert session.opened_with["css_path_max_chars"] == 600


def test_css_path_limits_default_reaches_session_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Без ключей TOML record-открытие получает дефолты platform.injection
    через реэкспорт cli/config — единственная точка дефолта (AD-10)."""

    (tmp_path / "fbg.toml").write_text(MINIMAL, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "quit"])
    assert cli_main.main(["record", "recorded.json"]) == 0
    session: FakeRecordSession = captured["session"]
    assert session.opened_with is not None
    assert session.opened_with["css_path_max_depth"] == DEFAULT_CSS_PATH_MAX_DEPTH
    assert session.opened_with["css_path_max_chars"] == DEFAULT_CSS_PATH_MAX_CHARS


# ------------------- проброс размера окна записи из конфига (тикет 23, AD-10)


def test_window_size_flows_from_toml_to_record_window_and_scenario(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TOML-пара window_width/window_height задаёт окно записи и viewport
    сохраняемого сценария одним значением (тикет 23); поток по образцу
    css_path_max_depth/css_path_max_chars."""

    (tmp_path / "fbg.toml").write_text(
        MINIMAL + "window_width = 1600\nwindow_height = 900\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert cli_main.main(["record", "recorded.json"]) == 0
    session: FakeRecordSession = captured["session"]
    assert session.opened_with is not None
    assert session.opened_with["viewport"] == Viewport(width=1600, height=900)
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert scenario.viewport == Viewport(width=1600, height=900)


def test_window_size_default_reaches_record_window_and_scenario(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Без ключей TOML окно записи и viewport сценария — дефолты config.py
    1920×900: единственная точка дефолта (AD-10), окно и файл не расходятся."""

    (tmp_path / "fbg.toml").write_text(MINIMAL, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert cli_main.main(["record", "recorded.json"]) == 0
    session: FakeRecordSession = captured["session"]
    assert session.opened_with is not None
    assert session.opened_with["viewport"] == Viewport(
        width=DEFAULT_WINDOW_WIDTH, height=DEFAULT_WINDOW_HEIGHT
    )
    scenario = parse_scenario((tmp_path / "recorded.json").read_bytes())
    assert scenario.viewport == Viewport(
        width=DEFAULT_WINDOW_WIDTH, height=DEFAULT_WINDOW_HEIGHT
    )


@pytest.mark.parametrize(
    "body",
    [
        MINIMAL + "window_width = 1600\n",  # одна из пары
        MINIMAL + "window_height = 900\n",  # одна из пары
        MINIMAL + "window_width = 0\nwindow_height = 900\n",
        MINIMAL + "window_width = 1600\nwindow_height = 1.5\n",
        MINIMAL + "window_width = true\nwindow_height = 900\n",  # bool не int
    ],
)
def test_invalid_window_size_fails_before_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str
) -> None:
    """Невалидные ключи размера окна: код 2 до создания сессии — load_config
    отвергает конфигурацию раньше браузера (тикет 23)."""

    (tmp_path / "fbg.toml").write_text(body, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch, [])
    _feed_stdin(monkeypatch, [""])
    assert cli_main.main(["record", "recorded.json"]) == 2
    assert captured["sessions"] == []  # сессия не создавалась


# ------------------------------------------ автолог записи (follow-up V-4)


def test_record_writes_diag_log_next_to_scenario(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Автолог записи (follow-up V-4): каждая record-сессия создаёт лог рядом
    со сценарием (<стем>.json → <стем>.log) и дописывает туда tee строк
    командного цикла — тексты stdout дословны (tee добавляет запись в файл,
    не трогая печать), открытие без env-переключателя."""

    _install_fakes(monkeypatch, [(), NAVIGATION_FACTS])
    _feed_stdin(monkeypatch, ["", "start", "stop", "save", "quit"])
    assert _run_record(monkeypatch, tmp_path, "recorded.json") == 0
    out = capsys.readouterr().out
    log = tmp_path / "recorded.log"
    assert log.is_file()
    log_text = log.read_text(encoding="utf-8")
    # Tee-строки цикла записи в журнале дословно напечатанным в stdout.
    assert "Команды записи: start | stop | save | quit." in log_text
    assert "Запись начата: выполняйте действия в окне портала." in log_text
    assert "Сценарий сохранён: recorded.json (шагов: 1)." in log_text
    assert "Команды записи" in out  # сама печать не изменилась
    # Журнал закрыт на выходе цикла: состояния-пути нет — записи вне точки
    # открытия CLI невозможны (тестовая среда остаётся чистой).
    assert diaglog._log_path is None