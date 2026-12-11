"""Матрица I/O истории «Полный TOML-конфиг»: загрузка, дефолты, отказы, слитие флагов.

Чистые юниты без браузера: BrowserSession подменяется фейком, службы
оборачиваются шпионами — проверяется поток конфигурации до их границ (AD-10):
Replayer получает типизированные параметры, BenchmarkRunner — int, write_report — Path.
"""

from __future__ import annotations

import io
import json
import signal
import ssl
import sys
import urllib.error
import urllib.request
import uuid
from contextlib import nullcontext
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from fbg import diaglog
from fbg.cli import config as cli_config
from fbg.cli import main as cli_main
from fbg.cli.config import (
    DEFAULT_CSS_PATH_MAX_CHARS,
    DEFAULT_CSS_PATH_MAX_DEPTH,
    DEFAULT_IGNORE_HTTPS_ERRORS,
    DEFAULT_MATERIALIZE_PROBE_MAX_MS,
    DEFAULT_PORTAL_PROFILE,
    DEFAULT_REPEAT,
    DEFAULT_REPORT_PATH,
    DEFAULT_STEP_DELAY_BUDGET_MS,
    DEFAULT_STEP_TIMEOUT_MS,
    DEFAULT_WARMUP,
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    Config,
    ConfigError,
    load_config,
)
from fbg.cli.journal import VerboseJournal
from fbg.cli.progress import RunProgress
from fbg.core.benchmark.anatomy import ProgressObserver, StepTiming
from fbg.core.benchmark.errors import CANCELLED_REASON
from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.replayer.replayer import Replayer
from fbg.core.reporting.render import write_report as render_write_report
from fbg.models.report import EnvProfile, ReportV1
from fbg.models.scenario import StepType, Viewport
from fbg.platform import injection as platform_injection
from fbg.platform.session import BrowserSession, NavigationFailed, NavigationGateway

from .conftest import FakePortalPage

#: Минимальный валидный конфиг: ровно один обязательный ключ.
MINIMAL = 'portal_url = "https://portal.example"\n'


def _write_config(tmp_path: Path, body: str) -> Path:
    config = tmp_path / "fbg.toml"
    config.write_text(body, encoding="utf-8")
    return config


def _scenario_file(tmp_path: Path) -> Path:
    """Валидный сценарий схемы v1 из одного navigate-шага (реплей не касается DOM)."""

    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "start_path": "/index.html",
                "viewport": {"width": 800, "height": 600},
                "steps": [
                    {"id": str(uuid.uuid4()), "type": "navigate", "value": "/a.html"}
                ],
            }
        ),
        encoding="utf-8",
    )
    return scenario


# --- Единицы конфигурации: дефолты и резолвинг -------------------------------


def test_default_constants_are_pinned() -> None:
    """Дефолты — константы config.py; значения закреплены критериями истории."""

    assert DEFAULT_IGNORE_HTTPS_ERRORS is False
    assert DEFAULT_REPEAT == 1
    assert DEFAULT_WARMUP == 0
    assert DEFAULT_REPORT_PATH == "fbg-report.json"
    assert DEFAULT_STEP_DELAY_BUDGET_MS == 30
    assert DEFAULT_STEP_TIMEOUT_MS == 5000
    assert DEFAULT_MATERIALIZE_PROBE_MAX_MS == 2000  # follow-up V-1, решение владельца
    assert DEFAULT_PORTAL_PROFILE == "unspecified"
    assert DEFAULT_CSS_PATH_MAX_DEPTH == 100
    assert DEFAULT_CSS_PATH_MAX_CHARS == 2000
    assert DEFAULT_WINDOW_WIDTH == 1920  # тикет 23: дефолт окна записи
    assert DEFAULT_WINDOW_HEIGHT == 900


def test_css_path_defaults_reexported_without_duplication() -> None:
    """Пределы css-пути (follow-up D-2(v)): дефолт принадлежит platform.injection
    — владельцу механики пути; конфиг реэкспортирует значение без дублирования
    (AD-10, прецедент step_timeout_ms)."""

    assert (
        cli_config.DEFAULT_CSS_PATH_MAX_DEPTH
        is platform_injection.DEFAULT_CSS_PATH_MAX_DEPTH
    )
    assert (
        cli_config.DEFAULT_CSS_PATH_MAX_CHARS
        is platform_injection.DEFAULT_CSS_PATH_MAX_CHARS
    )


def test_minimal_config_applies_all_defaults(tmp_path: Path) -> None:
    """Только portal_url — остальные двенадцать ключей применяются из констант
    config.py (таймаут шага, кап покоя и кап зонда материализации — через
    реэкспорт из replayer, пределы css-пути — через её реэкспорт из injection)."""

    config = load_config(_write_config(tmp_path, MINIMAL))
    assert config == Config(
        portal_url="https://portal.example",
        ignore_https_errors=DEFAULT_IGNORE_HTTPS_ERRORS,
        repeat=DEFAULT_REPEAT,
        warmup=DEFAULT_WARMUP,
        report_path=Path(DEFAULT_REPORT_PATH),
        step_delay_budget_ms=DEFAULT_STEP_DELAY_BUDGET_MS,
        step_timeout_ms=DEFAULT_STEP_TIMEOUT_MS,
        portal_profile=DEFAULT_PORTAL_PROFILE,
        css_path_max_depth=DEFAULT_CSS_PATH_MAX_DEPTH,
        css_path_max_chars=DEFAULT_CSS_PATH_MAX_CHARS,
        materialize_probe_max_ms=DEFAULT_MATERIALIZE_PROBE_MAX_MS,
        window_width=DEFAULT_WINDOW_WIDTH,
        window_height=DEFAULT_WINDOW_HEIGHT,
    )


FULL_CONFIG = """\
portal_url = "https://portal.example/"
ignore_https_errors = true
repeat = 3
warmup = 2
report_path = "out/report.json"
step_delay_budget_ms = 45
step_timeout_ms = 8000
portal_profile = "prod"
css_path_max_depth = 25
css_path_max_chars = 600
materialize_probe_max_ms = 900
window_width = 1600
window_height = 900
"""


def test_full_config_resolves_all_keys(tmp_path: Path) -> None:
    """Все тринадцать ключей: enum резолвнут, целые нормализованы, путь отчёта —
    Path, профиль портала — дословная строка."""

    config = load_config(_write_config(tmp_path, FULL_CONFIG))
    assert config.portal_url == "https://portal.example"  # завершающий слэш снят
    assert config.ignore_https_errors is True
    assert config.repeat == 3
    assert config.warmup == 2
    assert config.report_path == Path("out/report.json")
    assert config.step_delay_budget_ms == 45
    assert config.step_timeout_ms == 8000
    assert config.portal_profile == "prod"
    assert config.css_path_max_depth == 25
    assert config.css_path_max_chars == 600
    assert config.materialize_probe_max_ms == 900
    assert config.window_width == 1600
    assert config.window_height == 900


# --- Отказы до старта браузера ------------------------------------------------


def test_unknown_top_level_key_rejected_with_name(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown_extra"):
        load_config(_write_config(tmp_path, MINIMAL + "unknown_extra = 1\n"))


@pytest.mark.parametrize("key", ["wait_strategy", "step_idle_wait_ms"])
def test_removed_wait_keys_are_rejected(tmp_path: Path, key: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_config(_write_config(tmp_path, MINIMAL + f'{key} = "load"\n'))


@pytest.mark.parametrize(
    ("body", "key"),
    [
        (MINIMAL + "repeat = 0\n", "repeat"),
        (MINIMAL + "warmup = -1\n", "warmup"),
        (MINIMAL + "step_delay_budget_ms = -5\n", "step_delay_budget_ms"),
        (MINIMAL + "step_timeout_ms = 0\n", "step_timeout_ms"),
        (MINIMAL + "step_timeout_ms = true\n", "step_timeout_ms"),  # bool не int
        (MINIMAL + "materialize_probe_max_ms = -1\n", "materialize_probe_max_ms"),  # минимум 0
        (MINIMAL + "materialize_probe_max_ms = true\n", "materialize_probe_max_ms"),
        (MINIMAL + "materialize_probe_max_ms = 1.5\n", "materialize_probe_max_ms"),
        (MINIMAL + 'materialize_probe_max_ms = "x"\n', "materialize_probe_max_ms"),
        (MINIMAL + 'ignore_https_errors = "true"\n', "ignore_https_errors"),
        (MINIMAL + "ignore_https_errors = 1\n", "ignore_https_errors"),
        ("portal_url = 123\n", "portal_url"),
        ('portal_url = ""\n', "portal_url"),
        ('portal_url = "https://"\n', "portal_url"),  # схема без хоста
        (MINIMAL + "repeat = 1.5\n", "repeat"),
        (MINIMAL + "repeat = true\n", "repeat"),  # bool не проходит type(...) is int
        (MINIMAL + 'portal_profile = ""\n', "portal_profile"),
        (MINIMAL + 'portal_profile = "   "\n', "portal_profile"),  # пустая после strip
        (MINIMAL + "portal_profile = 7\n", "portal_profile"),  # нестроковое значение
        (MINIMAL + "css_path_max_depth = 0\n", "css_path_max_depth"),
        (MINIMAL + "css_path_max_depth = -1\n", "css_path_max_depth"),
        (MINIMAL + "css_path_max_depth = 1.5\n", "css_path_max_depth"),
        (MINIMAL + "css_path_max_depth = true\n", "css_path_max_depth"),  # bool не int
        (MINIMAL + 'css_path_max_depth = "x"\n', "css_path_max_depth"),
        (MINIMAL + "css_path_max_chars = 0\n", "css_path_max_chars"),
        (MINIMAL + "css_path_max_chars = -1\n", "css_path_max_chars"),
        (MINIMAL + "css_path_max_chars = 1.5\n", "css_path_max_chars"),
        (MINIMAL + "css_path_max_chars = true\n", "css_path_max_chars"),  # bool не int
        (MINIMAL + 'css_path_max_chars = "x"\n', "css_path_max_chars"),
        # Окно записи (тикет 23): пара задана целиком, невалидно одно значение.
        (MINIMAL + "window_width = 1.5\nwindow_height = 900\n", "window_width"),
        (MINIMAL + "window_width = 0\nwindow_height = 900\n", "window_width"),
        (MINIMAL + "window_width = -1\nwindow_height = 900\n", "window_width"),
        (MINIMAL + "window_width = true\nwindow_height = 900\n", "window_width"),
        (MINIMAL + "window_width = 1600\nwindow_height = 1.5\n", "window_height"),
        (MINIMAL + "window_width = 1600\nwindow_height = 0\n", "window_height"),
        (MINIMAL + "window_width = 1600\nwindow_height = -1\n", "window_height"),
        (MINIMAL + "window_width = 1600\nwindow_height = true\n", "window_height"),
    ],
)
def test_invalid_values_rejected(tmp_path: Path, body: str, key: str) -> None:
    """Каждая невалидная форма из матрицы — ConfigError с именем ключа и причиной."""

    with pytest.raises(ConfigError, match=key):
        load_config(_write_config(tmp_path, body))


def test_window_size_pair_resolves_from_toml(tmp_path: Path) -> None:
    """Валидная пара window_width/window_height (тикет 23): целые >= 1 доходят
    до Config как есть — окно записи и viewport сохраняемого сценария записи."""

    config = load_config(
        _write_config(tmp_path, MINIMAL + "window_width = 1600\nwindow_height = 900\n")
    )
    assert config.window_width == 1600
    assert config.window_height == 900


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        (MINIMAL + "window_width = 1600\n", "window_height"),
        (MINIMAL + "window_height = 900\n", "window_width"),
        # Presence-проверка раньше чтения значений: даже невалидное значение
        # одиночного ключа даёт отказ пары, а не молчаливый дефолт второго.
        (MINIMAL + "window_width = 0\n", "window_height"),
    ],
)
def test_lone_window_key_rejected_with_pair_demand(tmp_path: Path, body: str, missing: str) -> None:
    """Ровно один из пары — отдельный класс отказа (тикет 23): ConfigError
    называет отсутствующий ключ и требует оба; дефолт второго не подставляется."""

    with pytest.raises(ConfigError, match="задавайте оба ключа пары") as excinfo:
        load_config(_write_config(tmp_path, body))
    assert missing in str(excinfo.value)


def test_portal_profile_kept_verbatim(tmp_path: Path) -> None:
    """Свободная метка профиля портала хранится дословно; проверяется только
    непустота после strip (значение пишется в отчёт как есть, R-10)."""

    config = load_config(
        _write_config(tmp_path, MINIMAL + 'portal_profile = " Контур прод "\n')
    )
    assert config.portal_profile == " Контур прод "


def test_missing_config_file_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="не найден"):
        load_config(tmp_path / "absent.toml")


def test_config_not_utf8_rejected(tmp_path: Path) -> None:
    """Конфиг в другой кодировке — ConfigError, а не сырой UnicodeDecodeError."""

    config = tmp_path / "fbg.toml"
    config.write_bytes("portal_url = \"https://портал.пример\"".encode("cp1251"))
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config(config)


def test_portal_url_is_stripped_and_host_required(tmp_path: Path) -> None:
    """Пробелы по краям снимаются; после схемы обязан быть адрес хоста."""

    config = load_config(_write_config(tmp_path, 'portal_url = " https://portal.example "\n'))
    assert config.portal_url == "https://portal.example"


# --- Поток конфигурации через cli: флаги, типизированные границы служб ---------


def _install_fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Подменяет браузерную грань cli и ловит значения у границ служб.

    Шпионы перехватывают конструкторы Replayer/BenchmarkRunner и write_report;
    FakeSession имитирует сессию без Playwright (run_iteration гоняет navigate)
    с аксессорами профиля окружения: версия браузера и режим окна (AD-9).
    ``events`` фиксирует порядок: подтверждение входа строго раньше чтения
    версии браузера и создания раннера. Предстартовая проба портала глушится:
    счастливый путь тестов ходит в сеть не должен; сами пробы проверяются
    юнит-тестами ниже.
    """

    captured: dict[str, Any] = {}
    sessions: list[str] = []
    captured["events"] = []
    captured["fail_urls"] = frozenset()  # URL, чей goto срывается (тест verbose-срыва)

    class FakeSession:
        def __init__(self, portal_url: str, *, ignore_https_errors: bool = False) -> None:
            sessions.append(portal_url)
            captured["session_ignore_https_errors"] = ignore_https_errors

        async def open(self, *, viewport: object, injection_mode: object = None) -> None:
            captured["opened"] = True
            captured["opened_viewport"] = viewport

        def confirm_login(self) -> None:
            captured["login_confirmed"] = True
            captured["events"].append("confirm_login")

        def browser_version(self) -> str:
            captured["events"].append("browser_version")
            return "fake-chrome 1.2.3"

        def runtime_mode(self) -> str:
            captured["events"].append("runtime_mode")
            return "headed"

        async def goto(self, url: str) -> None:
            if url in captured["fail_urls"]:
                raise NavigationFailed(f"симуляция недоступности страницы: {url}")
            captured.setdefault("visited", []).append(url)

        async def wait_ready(self) -> None:
            pass

        async def close(self) -> None:
            captured["closed"] = True

    class SpyReplayer(Replayer):
        def __init__(
            self,
            navigation: NavigationGateway,
            origin: str,
            *,
            step_delay_ms: int,
            step_timeout_ms: int = DEFAULT_STEP_TIMEOUT_MS,
            materialize_probe_max_ms: int = DEFAULT_MATERIALIZE_PROBE_MAX_MS,
            observer: ProgressObserver | None = None,
        ) -> None:
            captured["step_delay_ms"] = step_delay_ms
            captured["step_timeout_ms"] = step_timeout_ms
            captured["materialize_probe_max_ms"] = materialize_probe_max_ms
            captured["observer_replayer"] = observer
            super().__init__(
                navigation,
                origin,
                step_delay_ms=step_delay_ms,
                step_timeout_ms=step_timeout_ms,
                materialize_probe_max_ms=materialize_probe_max_ms,
                observer=observer,
            )

    class SpyRunner(BenchmarkRunner):
        def __init__(
            self,
            replayer: Replayer,
            *,
            repeat: int,
            warmup: int,
            env_profile: EnvProfile,
            observer: ProgressObserver | None = None,
        ) -> None:
            captured["repeat"] = repeat
            captured["warmup"] = warmup
            captured["env_profile"] = env_profile
            captured["observer_runner"] = observer
            captured["events"].append("runner_created")
            super().__init__(
                replayer, repeat=repeat, warmup=warmup, env_profile=env_profile, observer=observer
            )

    real_write_report = render_write_report

    def spy_write_report(report: ReportV1, path: Path) -> Path:
        captured["report_path"] = path
        return real_write_report(report, path)

    def fake_probe(_portal_url: str, *, ignore_https_errors: bool = False) -> None:
        captured["probe_ignore_https_errors"] = ignore_https_errors

    monkeypatch.setattr(cli_main, "_probe_portal", fake_probe)
    monkeypatch.setattr(cli_main, "BrowserSession", FakeSession)
    monkeypatch.setattr(cli_main, "Replayer", SpyReplayer)
    monkeypatch.setattr(cli_main, "BenchmarkRunner", SpyRunner)
    monkeypatch.setattr(cli_main, "write_report", spy_write_report)
    monkeypatch.setattr("builtins.input", lambda *_args: "")
    captured["sessions"] = sessions
    return captured


def _run_cli(*argv: str) -> int:
    """Команда run; конфиг читается из fbg.toml cwd (tmp_path через chdir)."""

    return cli_main.main(["run", *argv])


class _TtyStderr(io.StringIO):
    """stderr-терминал: живая строка прогресса печатается только терминалом,
    поэтому интеграционные пины подменяют sys.stderr этим потоком до _run_cli."""

    def isatty(self) -> bool:
        return True


def test_repeat_flag_overrides_toml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--repeat 5 при repeat=3 в TOML: раннер получает 5 и исполняет 5 итераций;
    живая строка прогресса показывает фактическое значение (5 замеряемых)."""

    _write_config(tmp_path, MINIMAL + "repeat = 3\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    progress_stream = _TtyStderr()
    monkeypatch.setattr(sys, "stderr", progress_stream)
    code = _run_cli(str(_scenario_file(tmp_path)), "--repeat", "5")
    assert code == 0
    assert captured["repeat"] == 5
    assert len(captured["visited"]) == 10  # 5 итераций × [start_path, /a.html]
    value = progress_stream.getvalue()
    assert "Итерация 1/5 · шаг 1/1" in value
    assert "Итерация 5/5: завершена за" in value


def test_repeat_without_flag_comes_from_toml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_config(tmp_path, MINIMAL + "repeat = 3\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["repeat"] == 3
    assert len(captured["visited"]) == 6


def test_repeat_without_flag_and_key_uses_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["repeat"] == DEFAULT_REPEAT
    assert len(captured["visited"]) == 2


def test_report_flag_overrides_toml_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_config(tmp_path, MINIMAL + 'report_path = "cfg-report.json"\n')
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)), "--report", "cli-report.json")
    assert code == 0
    assert captured["report_path"] == Path("cli-report.json")
    assert (tmp_path / "cli-report.json").is_file()


def test_report_path_without_flag_comes_from_toml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_config(tmp_path, MINIMAL + 'report_path = "cfg-report.json"\n')
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["report_path"] == Path("cfg-report.json")
    assert (tmp_path / "cfg-report.json").is_file()


def _click_scenario_file(tmp_path: Path) -> Path:
    """Валидный сценарий схемы v1 из одного click-шага с text-кандидатом:
    реплей проходит элементную операцию — лестница разрешения целей
    журналируется ([resolve], follow-up V-4)."""

    scenario = tmp_path / "scenario-click.json"
    scenario.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "start_path": "/index.html",
                "viewport": {"width": 800, "height": 600},
                "steps": [
                    {
                        "id": str(uuid.uuid4()),
                        "type": "click",
                        "targets": [{"kind": "text", "value": "Кнопка"}],
                        "transition": "none",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return scenario


def test_run_writes_diag_log_with_resolve_journal_next_to_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Автолог прогона (follow-up V-4): каждый `fbg run` создаёт лог рядом с
    отчётом (<отчёт>.json → <стем>.log) без env-переключателя; в файле шапка
    (команда/сценарий/отчёт) и [resolve]-журнал лестницы — фейковая страница
    под реальной платформенной сессией проходит _element_action; терминальное
    эхо [resolve] по-прежнему env-гейтованное (молчит без FBG_RESOLVE_LOG=1)."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_main, "_probe_portal", lambda _portal_url, **_kwargs: None)
    page = FakePortalPage()

    def fake_session(
        portal_url: str, *, ignore_https_errors: bool = False
    ) -> BrowserSession:
        return BrowserSession(
            portal_url, page=page, ignore_https_errors=ignore_https_errors
        )

    monkeypatch.setattr(cli_main, "BrowserSession", fake_session)
    monkeypatch.setattr("builtins.input", lambda *_args: "")

    code = cli_main.main(
        ["run", str(_click_scenario_file(tmp_path)), "--report", "run-report.json"]
    )

    assert code == 0
    log = tmp_path / "run-report.log"
    assert log.is_file()
    log_text = log.read_text(encoding="utf-8")
    assert "[diag] команда run: сценарий" in log_text  # шапка в файле
    assert "[resolve]" in log_text
    assert "лестница: count=1 → ветка count<=1 (грань дословно)" in log_text
    assert "[resolve]" not in capsys.readouterr().err  # stderr молчит без env
    assert diaglog._log_path is None  # журнал закрыт в finally при любом исходе


def test_run_diag_log_name_never_collides_with_log_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Отчёт с расширением .log не затирает собственный журнал (follow-up
    V-4): with_suffix('.log') на пути с суффиксом .log дал бы тот же файл —
    write_report перезаписал бы диагножурнал; коллизия уходит в x.diag.log."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_main, "_probe_portal", lambda _portal_url, **_kwargs: None)
    page = FakePortalPage()

    def fake_session(
        portal_url: str, *, ignore_https_errors: bool = False
    ) -> BrowserSession:
        return BrowserSession(
            portal_url, page=page, ignore_https_errors=ignore_https_errors
        )

    monkeypatch.setattr(cli_main, "BrowserSession", fake_session)
    monkeypatch.setattr("builtins.input", lambda *_args: "")

    code = cli_main.main(
        ["run", str(_click_scenario_file(tmp_path)), "--report", "out.log"]
    )

    assert code == 0
    assert (tmp_path / "out.log").is_file()  # отчёт JSON записан своим путём
    log = tmp_path / "out.diag.log"
    assert log.is_file()  # журнал ушёл в пару без коллизии
    log_text = log.read_text(encoding="utf-8")
    assert "[diag] команда run" in log_text
    assert "[resolve]" in log_text
    report_text = (tmp_path / "out.log").read_text(encoding="utf-8")
    assert '"report_version"' in report_text  # в отчёте нет строк журнала


def test_values_reach_services_as_typed_parameters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Границы служб получают int/Path, не dict (AD-10)."""

    _write_config(
        tmp_path,
        MINIMAL
        + "repeat = 2\n"
        + 'report_path = "rep.json"\n',
    )
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert type(captured["repeat"]) is int
    assert isinstance(captured["report_path"], Path)
    assert captured["closed"] is True  # сессия закрыта в finally
    assert captured["probe_ignore_https_errors"] is False
    assert captured["session_ignore_https_errors"] is False


def test_ignore_https_errors_flows_to_run_probe_and_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_config(tmp_path, MINIMAL + "ignore_https_errors = true\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)

    assert _run_cli(str(_scenario_file(tmp_path))) == 0
    assert captured["probe_ignore_https_errors"] is True
    assert captured["session_ignore_https_errors"] is True


def test_run_window_comes_from_scenario_viewport_not_window_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ключи window_width/window_height действуют только на запись (тикет 23):
    прогон открывает окно по viewport самого сценария при любых ключах TOML."""

    _write_config(tmp_path, MINIMAL + "window_width = 1600\nwindow_height = 900\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["opened_viewport"] == Viewport(width=800, height=600)


def test_warmup_and_step_delay_flow_from_toml_to_services(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TOML warmup=2 и бюджет=45 доходят до Runner/Replayer типизированными int;
    живая строка прогресса помечает фазу прогрева (матрица I/O истории
    «Раннер итераций»)."""

    _write_config(tmp_path, MINIMAL + "warmup = 2\n" + "step_delay_budget_ms = 45\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    progress_stream = _TtyStderr()
    monkeypatch.setattr(sys, "stderr", progress_stream)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["warmup"] == 2
    assert type(captured["warmup"]) is int
    assert captured["step_delay_ms"] == 45
    assert type(captured["step_delay_ms"]) is int
    value = progress_stream.getvalue()
    assert "Прогрев 1/2 · шаг 1/1" in value
    assert "Прогрев 2/2: завершена за" in value
    assert "Итерация 1/1 · шаг 1/1" in value


def test_warmup_and_step_delay_defaults_reach_services(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Без ключей TOML службы получают дефолты config.py — единственная точка дефолта."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["warmup"] == DEFAULT_WARMUP
    assert captured["step_delay_ms"] == DEFAULT_STEP_DELAY_BUDGET_MS
    assert captured["step_timeout_ms"] == DEFAULT_STEP_TIMEOUT_MS


def test_step_timeout_flows_from_toml_to_replayer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TOML step_timeout_ms=8000 доходит до Replayer типизированным int (AD-10):
    таймаут готовности кандидатов цели действия."""

    _write_config(tmp_path, MINIMAL + "step_timeout_ms = 8000\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["step_timeout_ms"] == 8000
    assert type(captured["step_timeout_ms"]) is int


def test_materialize_probe_flows_from_toml_to_replayer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TOML materialize_probe_max_ms=900 доходит до Replayer типизированным int
    (AD-10): кап зонда материализации follow-up V-1 — одна ручка из одного
    ключа TOML, калибровка без правки кода."""

    _write_config(tmp_path, MINIMAL + "materialize_probe_max_ms = 900\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["materialize_probe_max_ms"] == 900
    assert type(captured["materialize_probe_max_ms"]) is int


def test_materialize_probe_default_reaches_replayer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Без ключа TOML реплейер получает дефолт config.py (реэкспорт из replayer)
    — единственная точка дефолта (AD-10)."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["materialize_probe_max_ms"] == DEFAULT_MATERIALIZE_PROBE_MAX_MS


def test_materialize_probe_zero_is_valid_switch_off(tmp_path: Path) -> None:
    """materialize_probe_max_ms = 0 валиден (минимум 0): зонд выключен,
    поведение дословно прежнее; Config хранит ноль как есть."""

    config = load_config(
        _write_config(tmp_path, MINIMAL + "materialize_probe_max_ms = 0\n")
    )
    assert config.materialize_probe_max_ms == 0


def test_env_profile_snapshot_built_after_confirm_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """cli собирает снапшот окружения один раз после подтверждения входа и
    передаёт его раннеру: профиль из TOML, адрес из конфига, версия браузера
    и режим окна — через интерфейс сессии (AD-9)."""

    _write_config(tmp_path, MINIMAL + 'portal_profile = "dev"\n')
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))

    assert code == 0
    profile = captured["env_profile"]
    assert isinstance(profile, EnvProfile)
    assert profile.portal_profile == "dev"
    assert profile.portal_url == "https://portal.example"
    assert profile.browser_version == "fake-chrome 1.2.3"
    assert profile.mode == "headed"
    # Порядок: подтверждение входа строго раньше чтения версии браузера/режима
    # и создания раннера — снапшот собран один раз, после логина.
    assert captured["events"] == [
        "confirm_login",
        "browser_version",
        "runtime_mode",
        "runner_created",
    ]


def test_bad_config_fails_before_any_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Неизвестный ключ: код возврата 2, имя ключа в stderr, браузер не создавался."""

    _write_config(tmp_path, MINIMAL + "oops = 1\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    err = capsys.readouterr().err
    assert code == 2
    assert "oops" in err
    assert captured["sessions"] == []
    assert "opened" not in captured


# --- Инвариант прерываний (AD-8): единственный обработчик — в core.benchmark ----


def test_run_installs_no_signal_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Структурный тест: команда run во время _run не ставит ни одного
    обработчика сигналов (особенно SIGINT) — ловец прерываний один, в раннере;
    cli-диалог входа до старта прогона остаётся без своих обработчиков."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    _install_fakes(monkeypatch)

    installed: list[int] = []

    def spy_signal(signum: int, handler: object) -> None:
        installed.append(signum)

    monkeypatch.setattr(signal, "signal", spy_signal)
    code = _run_cli(str(_scenario_file(tmp_path)))

    assert code == 0
    assert installed == []  # ни одной установки signal.signal за весь прогон


# --- Проба доступности портала (история 8): любой ответ — портал жив ------------


def test_probe_portal_accepts_successful_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Получен ответ — проба прошла; таймаут-константа cli реально используется."""

    def responds(_request: object, timeout: float, context: object) -> object:
        assert timeout == cli_main.PORTAL_PROBE_TIMEOUT_S
        assert context is None  # urllib применяет обычную проверку сертификата
        return nullcontext(object())

    monkeypatch.setattr(urllib.request, "urlopen", responds)
    cli_main._probe_portal("https://portal.example")  # не бросил — проба прошла


def test_probe_portal_can_disable_certificate_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def responds(_request: object, timeout: float, context: object) -> object:
        assert timeout == cli_main.PORTAL_PROBE_TIMEOUT_S
        assert isinstance(context, ssl.SSLContext)
        assert context.verify_mode is ssl.CERT_NONE
        assert context.check_hostname is False
        return nullcontext(object())

    monkeypatch.setattr(urllib.request, "urlopen", responds)
    cli_main._probe_portal("https://portal.example", ignore_https_errors=True)


def test_probe_portal_treats_http_error_as_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """401/403/302 — полученный ответ: стена аутентификации или метод, а не
    недоступность; проба проходит и прогон продолжается прежним путём."""

    def unauthorized(_request: object, timeout: float, context: object) -> object:
        raise urllib.error.HTTPError(
            "https://portal.example", 401, "Unauthorized", Message(), None
        )

    monkeypatch.setattr(urllib.request, "urlopen", unauthorized)
    cli_main._probe_portal("https://portal.example")  # не бросил — портал отвечает


@pytest.mark.parametrize(
    ("raised", "fragment"),
    [
        pytest.param(
            urllib.error.URLError(ConnectionRefusedError("[Errno 111] Connection refused")),
            "Connection refused",
            id="connection-refused",
        ),
        pytest.param(
            urllib.error.URLError(OSError("[Errno -2] Name or service not known")),
            "Name or service not known",
            id="dns-failure",
        ),
        pytest.param(
            TimeoutError("timed out"),
            "timed out",
            id="timeout",
        ),
    ],
)
def test_probe_portal_rejects_when_no_response(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, fragment: str
) -> None:
    """Отказ соединения/DNS/таймаут — ConfigError с адресом и причиной из исключения."""

    def refuses(_request: object, timeout: float, context: object) -> object:
        raise raised

    monkeypatch.setattr(urllib.request, "urlopen", refuses)
    with pytest.raises(ConfigError) as excinfo:
        cli_main._probe_portal("https://portal.example")
    message = str(excinfo.value)
    assert "портал недоступен: https://portal.example" in message
    assert fragment in message


def test_probe_portal_real_unreachable_port_is_config_error() -> None:
    """Реальный отказ соединения без сети: закрытый локальный порт 127.0.0.1:1
    отвечает мгновенно ECONNREFUSED — сообщение называет адрес и причину."""

    with pytest.raises(ConfigError, match="портал недоступен: http://127.0.0.1:1"):
        cli_main._probe_portal("http://127.0.0.1:1/")


# --- Матрица предстартовых отказов (история 8): код 2 до браузера ---------------


def test_repeat_zero_from_toml_fails_before_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """repeat = 0 в TOML: код 2 до браузера, сообщение «>= 1»."""

    _write_config(tmp_path, MINIMAL + "repeat = 0\n")
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    err = capsys.readouterr().err
    assert code == 2
    assert "repeat" in err
    assert ">= 1" in err
    assert captured["sessions"] == []


def test_repeat_zero_flag_fails_before_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--repeat 0 отвергается argparse'ом: код 2, сообщение «>= 1», браузер не строился."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    with pytest.raises(SystemExit) as excinfo:
        _run_cli(str(_scenario_file(tmp_path)), "--repeat", "0")
    err = capsys.readouterr().err
    assert excinfo.value.code == 2
    assert ">= 1" in err
    assert captured["sessions"] == []


def test_unreadable_scenario_fails_before_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Путь к несуществующему файлу: код 2, «Файлы: …» до браузера."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(tmp_path / "absent.json"))
    err = capsys.readouterr().err
    assert code == 2
    assert "Файлы" in err
    assert captured["sessions"] == []


def test_invalid_scenario_schema_fails_before_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Шаг без обязательного поля: код 2 с номером шага, браузер не строился."""

    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "start_path": "/index.html",
                "viewport": {"width": 800, "height": 600},
                "steps": [{"id": str(uuid.uuid4()), "type": "click"}],  # click без targets[]
            }
        ),
        encoding="utf-8",
    )
    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(bad))
    err = capsys.readouterr().err
    assert code == 2
    assert "шаг 1" in err
    assert captured["sessions"] == []


def test_empty_scenario_fails_before_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """steps: [] — код 2, «сценарий без шагов отвергается (FR-21)», до браузера."""

    empty = tmp_path / "empty.json"
    empty.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "start_path": "/index.html",
                "viewport": {"width": 800, "height": 600},
                "steps": [],
            }
        ),
        encoding="utf-8",
    )
    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(empty))
    err = capsys.readouterr().err
    assert code == 2
    assert "сценарий без шагов отвергается (FR-21)" in err
    assert captured["sessions"] == []


def test_unreachable_portal_fails_before_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Недоступный портал: код 2 с адресом и причиной; браузер не запускался."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)

    def refuse(_portal_url: str, *, ignore_https_errors: bool = False) -> None:
        raise ConfigError(
            "портал недоступен: https://portal.example: [Errno 111] Connection refused"
        )

    monkeypatch.setattr(cli_main, "_probe_portal", refuse)
    code = _run_cli(str(_scenario_file(tmp_path)))
    err = capsys.readouterr().err
    assert code == 2
    assert "портал недоступен: https://portal.example" in err
    assert "Connection refused" in err
    assert captured["sessions"] == []
    assert "opened" not in captured


def test_portal_behind_auth_wall_continues_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Проба получила 401 — портал жив: прогон продолжается прежним путём."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)

    def unauthorized(_request: object, timeout: float, context: object) -> object:
        raise urllib.error.HTTPError(
            "https://portal.example", 401, "Unauthorized", Message(), None
        )

    monkeypatch.setattr(urllib.request, "urlopen", unauthorized)
    code = _run_cli(str(_scenario_file(tmp_path)))
    assert code == 0
    assert captured["closed"] is True


# --- Verbose-журнал (NFR-5, R13): диагностика под флагом, stderr ----------------


def test_journal_prints_canonical_lines(capsys: pytest.CaptureFixture[str]) -> None:
    """Формат строк: префикс [fbg], метки фаз, разложение шага с точностью .1f;
    сорван — дословная причина, прерван — константа CANCELLED_REASON."""

    journal = VerboseJournal()
    journal.on_iteration_start(0, warmup=True)
    journal.on_step(
        StepTiming(
            step_number=3,
            step_type=StepType.TYPE,
            ready_wait_ms=10.0,
            action_dispatch_ms=20.0,
            harness_overhead_ms=1.5,
        )
    )
    journal.on_iteration_end(0, 12.34, warmup=True)
    journal.on_abort("шаг 3 (type): цель не найдена")
    journal.on_abort(CANCELLED_REASON)
    lines = capsys.readouterr().err.splitlines()
    assert lines == [
        "[fbg] итерация 0 (прогрев): старт",
        "[fbg]   шаг 3 (type): 31.5 мс (готовность 10.0, действие 20.0, накладные 1.5)",
        "[fbg] итерация 0 (прогрев): завершена за 12.3 мс",
        "[fbg] прогон сорван: шаг 3 (type): цель не найдена",
        "[fbg] прогон прерван: interrupted",
    ]


def test_verbose_flag_journals_iterations_and_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--verbose: в stderr старт/завершение итерации (фаза помечена) и тик шага;
    stdout остаётся каналом результата — строки прогресса не переносились."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)), "--verbose")
    captured_out = capsys.readouterr()
    assert code == 0
    assert "[fbg] итерация 0 (замеряемая): старт" in captured_out.err
    assert "[fbg]   шаг 1 (navigate):" in captured_out.err
    assert "[fbg] итерация 0 (замеряемая): завершена за" in captured_out.err
    assert "Открываю портал" in captured_out.out


def test_verbose_observer_is_single_instance_shared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Один экземпляр VerboseJournal передан одним объектом и реплееру, и раннеру."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)), "--verbose")
    assert code == 0
    observer = captured["observer_replayer"]
    assert isinstance(observer, VerboseJournal)
    assert captured["observer_runner"] is observer


def test_without_verbose_observer_is_live_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Без --verbose наблюдатель у обеих служб один — живая строка прогресса
    (RunProgress); в не-терминальном stderr (перехват capsys) она молчит,
    журнала [fbg] нет."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    code = _run_cli(str(_scenario_file(tmp_path)))
    err = capsys.readouterr().err
    assert code == 0
    observer = captured["observer_replayer"]
    assert isinstance(observer, RunProgress)
    assert captured["observer_runner"] is observer
    assert err == ""


def test_verbose_journal_reports_abort_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--verbose при срыве: строка причины («прогон сорван: …») в stderr."""

    _write_config(tmp_path, MINIMAL)
    monkeypatch.chdir(tmp_path)
    captured = _install_fakes(monkeypatch)
    captured["fail_urls"] = frozenset({"https://portal.example/index.html"})
    code = _run_cli(str(_scenario_file(tmp_path)), "--verbose")
    err = capsys.readouterr().err
    assert code == 1  # исход failed: прогон начался, частичный отчёт записан
    assert "[fbg] итерация 0 (замеряемая): старт" in err
    assert "[fbg] прогон сорван: возврат на start_path" in err


# --- Живая строка прогресса прогона (FR-19, второй потребитель): формат и тишина -----


def _progress_timing(step_number: int) -> StepTiming:
    return StepTiming(
        step_number=step_number,
        step_type=StepType.NAVIGATE,
        ready_wait_ms=1.0,
        action_dispatch_ms=2.0,
        harness_overhead_ms=0.5,
    )


def test_progress_live_line_reports_iteration_and_step() -> None:
    """Формат живой строки: фаза с позицией и шаг из общего числа; завершение
    итерации фиксирует строку настенным временем в секундах."""

    stream = io.StringIO()
    progress = RunProgress(99, 2, 0, stream=stream, live=True)
    progress.on_iteration_start(0, warmup=False)
    progress.on_step(_progress_timing(12))
    progress.on_iteration_end(0, 190_400.0, warmup=False)
    progress.on_iteration_start(1, warmup=False)
    progress.on_step(_progress_timing(99))
    progress.on_iteration_end(1, 189_900.0, warmup=False)
    assert stream.getvalue() == (
        "\rИтерация 1/2 · шаг 0/99"
        "\rИтерация 1/2 · шаг 12/99"
        "\rИтерация 1/2: завершена за 190.4 с\n"
        "\rИтерация 2/2 · шаг 0/99"
        "\rИтерация 2/2 · шаг 99/99"
        "\rИтерация 2/2: завершена за 189.9 с\n"
    )


def test_progress_warmup_phase_has_own_label_and_counters() -> None:
    """Прогрев — отдельная метка фазы и свой счётчик; замеряемые итерации
    нумеруются с 1 (сквозной индекс раннера в строку не уходит)."""

    stream = io.StringIO()
    progress = RunProgress(3, 1, 2, stream=stream, live=True)
    progress.on_iteration_start(0, warmup=True)
    progress.on_step(_progress_timing(1))
    progress.on_iteration_end(0, 5_000.0, warmup=True)
    progress.on_iteration_start(1, warmup=True)
    progress.on_step(_progress_timing(3))
    progress.on_iteration_end(1, 6_000.0, warmup=True)
    progress.on_iteration_start(2, warmup=False)
    progress.on_step(_progress_timing(2))
    assert stream.getvalue() == (
        "\rПрогрев 1/2 · шаг 0/3"
        "\rПрогрев 1/2 · шаг 1/3"
        "\rПрогрев 1/2: завершена за 5.0 с\n"
        "\rПрогрев 2/2 · шаг 0/3"
        "\rПрогрев 2/2 · шаг 3/3"
        "\rПрогрев 2/2: завершена за 6.0 с\n"
        "\rИтерация 1/1 · шаг 0/3"
        "\rИтерация 1/1 · шаг 2/3"
    )


def test_progress_abort_settles_open_line_without_reason() -> None:
    """Срыв гасит открытую строку переводом; причина не дублируется — её
    печатает сводка stdout («Причина: …»)."""

    stream = io.StringIO()
    progress = RunProgress(9, 1, 0, stream=stream, live=True)
    progress.on_iteration_start(0, warmup=False)
    progress.on_step(_progress_timing(4))
    progress.on_abort("шаг 5 (click): цель не найдена")
    assert stream.getvalue() == (
        "\rИтерация 1/1 · шаг 0/9"
        "\rИтерация 1/1 · шаг 4/9"
        "\n"
    )


def test_progress_is_silent_when_stream_is_not_a_terminal() -> None:
    """Не-терминальный поток (перехват, труба): строка не печатается вовсе —
    вывод прежних прогонов дословен."""

    stream = io.StringIO()  # isatty() False — live выводится из терминальности потока
    progress = RunProgress(9, 2, 0, stream=stream)
    progress.on_iteration_start(0, warmup=False)
    progress.on_step(_progress_timing(4))
    progress.on_iteration_end(0, 1_000.0, warmup=False)
    progress.on_abort("шаг 5 (click): цель не найдена")
    assert stream.getvalue() == ""
