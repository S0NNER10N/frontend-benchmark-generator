"""Реплей navigate-шагов против локального HTML в tmp; раннер: fail-fast, Ctrl+C (R7, AD-8)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from fbg.core.benchmark.errors import RunAborted
from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.replayer.replayer import Replayer
from fbg.models.report import EnvProfile, Outcome
from fbg.models.scenario import parse_scenario
from fbg.platform.session import ActionFailed, SessionError

from .conftest import FakeGateway

#: Механическая подмена профиля окружения: раннер обязан его получить (AD-9).
_ENV_PROFILE = EnvProfile(
    portal_profile="unspecified",
    portal_url="https://portal.example",
    browser_version="unknown",
    mode="headed",
    machine="test-machine",
    python_version="3.11.0",
)


def _write_site(root: Path) -> None:
    (root / "index.html").write_text("<html><body>start</body></html>", encoding="utf-8")
    (root / "a.html").write_text("<html><body>a</body></html>", encoding="utf-8")
    (root / "b.html").write_text("<html><body>b</body></html>", encoding="utf-8")


def _scenario_raw(
    start: str = "/index.html",
    pages: tuple[str, ...] = ("/a.html", "/b.html"),
) -> str:
    steps = [{"id": str(uuid.uuid4()), "type": "navigate", "value": page} for page in pages]
    return json.dumps(
        {
            "schema_version": 1,
            "start_path": start,
            "viewport": {"width": 800, "height": 600},
            "steps": steps,
        }
    )


def _make(
    tmp_path: Path,
    raw: str,
    fail_urls: frozenset[str] = frozenset(),
) -> tuple[BenchmarkRunner, FakeGateway]:
    gateway = FakeGateway(tmp_path)
    gateway.fail_urls = fail_urls
    replayer = Replayer(gateway, f"file://{tmp_path}", step_delay_ms=0)
    return BenchmarkRunner(replayer, repeat=1, warmup=0, env_profile=_ENV_PROFILE), gateway


async def test_iteration_visits_start_then_steps_in_order(tmp_path: Path) -> None:
    _write_site(tmp_path)
    raw = _scenario_raw()
    runner, gateway = _make(tmp_path, raw)
    report = await runner.run(parse_scenario(raw))
    assert report.outcome is Outcome.COMPLETED
    assert [url for url, _ in gateway.visited] == [
        f"file://{tmp_path}/index.html",
        f"file://{tmp_path}/a.html",
        f"file://{tmp_path}/b.html",
    ]
    assert all(strategy == "commit" for _, strategy in gateway.visited)
    assert report.wall_time_ms > 0


async def test_each_iteration_returns_to_start(tmp_path: Path) -> None:
    _write_site(tmp_path)
    gateway = FakeGateway(tmp_path)
    replayer = Replayer(gateway, f"file://{tmp_path}", step_delay_ms=0)
    runner = BenchmarkRunner(replayer, repeat=2, warmup=0, env_profile=_ENV_PROFILE)
    raw = _scenario_raw()
    report = await runner.run(parse_scenario(raw))
    assert report.outcome is Outcome.COMPLETED
    urls = [url for url, _ in gateway.visited]
    start = f"file://{tmp_path}/index.html"
    assert urls.count(start) == 2  # возврат на start_path перед каждой итерацией
    assert urls[0] == start
    assert urls[-1] == f"file://{tmp_path}/b.html"


class CurrentUrlGateway(FakeGateway):
    def __init__(self, root: Path, initial_url: str) -> None:
        super().__init__(root)
        self._current_url = initial_url

    def current_url(self) -> str:
        return self._current_url

    async def goto(self, url: str) -> None:
        await super().goto(url)
        self._current_url = url


async def test_first_iteration_reuses_exact_current_start_url(tmp_path: Path) -> None:
    start_url = "https://portal.example/main?_sfa-orgctx=Apexmed"
    raw = _scenario_raw(start="/main?_sfa-orgctx=Apexmed", pages=("/a", "/b"))
    gateway = CurrentUrlGateway(tmp_path, start_url)
    replayer = Replayer(
        gateway, "https://portal.example", step_delay_ms=0
    )
    runner = BenchmarkRunner(replayer, repeat=2, warmup=1, env_profile=_ENV_PROFILE)

    report = await runner.run(parse_scenario(raw))

    assert report.outcome is Outcome.COMPLETED
    assert [url for url, _ in gateway.visited] == [
        "https://portal.example/a",
        "https://portal.example/b",
        start_url,
        "https://portal.example/a",
        "https://portal.example/b",
        start_url,
        "https://portal.example/a",
        "https://portal.example/b",
    ]


async def test_reused_start_waits_for_current_page_readiness(tmp_path: Path) -> None:
    start_url = "https://portal.example/main?_sfa-orgctx=Apexmed"
    raw = json.dumps(
        {
            "schema_version": 1,
            "start_path": "/main?_sfa-orgctx=Apexmed",
            "viewport": {"width": 800, "height": 600},
            "steps": [{"id": str(uuid.uuid4()), "type": "keypress", "key": "Tab"}],
        }
    )
    gateway = CurrentUrlGateway(tmp_path, start_url)
    replayer = Replayer(
        gateway, "https://portal.example", step_delay_ms=0
    )

    await replayer.run_iteration(parse_scenario(raw), reuse_current_start=True)

    assert gateway.ready_waits == 2


async def test_first_iteration_reloads_when_current_url_differs(tmp_path: Path) -> None:
    start_url = "https://portal.example/main?_sfa-orgctx=Apexmed"
    raw = _scenario_raw(start="/main?_sfa-orgctx=Apexmed", pages=("/a",))
    gateway = CurrentUrlGateway(tmp_path, "https://portal.example/other")
    replayer = Replayer(
        gateway, "https://portal.example", step_delay_ms=0
    )

    await replayer.run_iteration(parse_scenario(raw), reuse_current_start=True)

    assert [url for url, _ in gateway.visited] == [
        start_url,
        "https://portal.example/a",
    ]


async def test_absolute_navigate_passes_through(tmp_path: Path) -> None:
    _write_site(tmp_path)
    raw = _scenario_raw(pages=("http://example.com/elsewhere",))
    runner, gateway = _make(tmp_path, raw)
    report = await runner.run(parse_scenario(raw))
    assert report.outcome is Outcome.COMPLETED
    assert ("http://example.com/elsewhere", "commit") in gateway.visited


async def test_step_failure_aborts_run_with_failed_report(tmp_path: Path) -> None:
    _write_site(tmp_path)
    fail = frozenset({f"file://{tmp_path}/a.html"})
    raw = _scenario_raw()
    runner, gateway = _make(tmp_path, raw, fail_urls=fail)
    report = await runner.run(parse_scenario(raw))
    assert report.outcome is Outcome.FAILED
    # Срыв на первом шаге: выполнен только возврат на start_path.
    assert [url for url, _ in gateway.visited] == [f"file://{tmp_path}/index.html"]


async def test_run_aborted_message_carries_step_number(tmp_path: Path) -> None:
    _write_site(tmp_path)
    gateway = FakeGateway(tmp_path)
    gateway.fail_urls = frozenset({f"file://{tmp_path}/b.html"})
    replayer = Replayer(gateway, f"file://{tmp_path}", step_delay_ms=0)
    with pytest.raises(RunAborted) as err:
        await replayer.run_iteration(parse_scenario(_scenario_raw()))
    assert "шаг 2" in str(err.value)


async def test_keyboard_interrupt_gives_cancelled_partial_report(tmp_path: Path) -> None:
    _write_site(tmp_path)
    calls = {"count": 0}

    class InterruptingGateway(FakeGateway):
        async def goto(self, url: str) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise KeyboardInterrupt
            await super().goto(url)

    replayer = Replayer(
        InterruptingGateway(tmp_path), f"file://{tmp_path}", step_delay_ms=0
    )
    runner = BenchmarkRunner(replayer, repeat=1, warmup=0, env_profile=_ENV_PROFILE)
    report = await runner.run(parse_scenario(_scenario_raw()))
    assert report.outcome is Outcome.CANCELLED


async def test_session_gate_error_propagates_out_of_runner(tmp_path: Path) -> None:
    """SessionError (гейт входа) — инфраструктурный отказ, не превращается в отчёт (AD-3)."""

    _write_site(tmp_path)

    class LockedGateway(FakeGateway):
        async def goto(self, url: str) -> None:
            raise SessionError("вход не подтверждён")

    replayer = Replayer(LockedGateway(tmp_path), f"file://{tmp_path}", step_delay_ms=0)
    runner = BenchmarkRunner(replayer, repeat=1, warmup=0, env_profile=_ENV_PROFILE)
    with pytest.raises(SessionError):
        await runner.run(parse_scenario(_scenario_raw()))


async def test_action_failed_mid_run_gives_failed_report_with_reason(tmp_path: Path) -> None:
    """Отказ page-операции посреди прогона → RunAborted «шаг N» → failed-отчёт
    с причиной в abort_reason: путь «cli печатает ошибку и уходит без отчёта»
    закрыт (R8, закрытие deferred истории 3)."""

    _write_site(tmp_path)

    class FailingScrollGateway(FakeGateway):
        async def scroll_to(self, x: int, y: int) -> None:
            raise ActionFailed(f"прокрутка к ({x}, {y}) не удалась: имитация отказа страницы")

    raw = json.dumps(
        {
            "schema_version": 1,
            "start_path": "/index.html",
            "viewport": {"width": 800, "height": 600},
            "steps": [
                {"id": str(uuid.uuid4()), "type": "navigate", "value": "/a.html"},
                {"id": str(uuid.uuid4()), "type": "scroll", "coords": {"x": 0, "y": 600}},
                {"id": str(uuid.uuid4()), "type": "keypress", "key": "Enter"},
            ],
        }
    )
    scenario = parse_scenario(raw)
    replayer = Replayer(
        FailingScrollGateway(tmp_path), f"file://{tmp_path}", step_delay_ms=0
    )
    runner = BenchmarkRunner(replayer, repeat=1, warmup=0, env_profile=_ENV_PROFILE)

    report = await runner.run(scenario)

    assert report.outcome is Outcome.FAILED
    assert runner.abort_reason is not None
    assert "шаг 2" in runner.abort_reason
    assert "(scroll)" in runner.abort_reason


def test_repeat_below_one_rejected(tmp_path: Path) -> None:
    gateway = FakeGateway(tmp_path)
    replayer = Replayer(gateway, f"file://{tmp_path}", step_delay_ms=0)
    with pytest.raises(ValueError):
        BenchmarkRunner(replayer, repeat=0, warmup=0, env_profile=_ENV_PROFILE)
