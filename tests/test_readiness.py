from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from fbg.platform.readiness import PageReadiness, ReadinessFailed


@dataclass
class _Request:
    url: str = "http://portal.example/data"
    method: str = "GET"
    resource_type: str = "fetch"
    post_data: str | None = None


class _Page:
    def __init__(self) -> None:
        self.handlers: dict[str, Callable[..., None]] = {}
        self.snapshots: list[dict[str, object]] = []
        self.evaluations = 0
        self.transient_failures = 0
        self.error: RuntimeError | None = None
        self.on_evaluate: Callable[[], None] | None = None

    def on(self, event: str, f: Callable[..., None]) -> None:
        self.handlers[event] = f

    def emit(self, event: str, request: _Request) -> None:
        self.handlers[event](request)

    async def evaluate(self, script: str, arg: object = None) -> object:
        self.evaluations += 1
        if self.on_evaluate is not None:
            self.on_evaluate()
        if self.error is not None:
            raise self.error
        if self.transient_failures:
            self.transient_failures -= 1
            raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
        if self.snapshots:
            return self.snapshots.pop(0)
        return {"ready": True, "signature": "stable", "reason": ""}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]
    monkeypatch.setattr("fbg.platform.readiness.time.monotonic", lambda: now[0])

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr("fbg.platform.readiness.asyncio.sleep", sleep)
    return now


async def test_ready_requires_stable_layout_and_quiet_window(clock: list[float]) -> None:
    page = _Page()
    page.snapshots = [
        {"ready": False, "signature": "", "reason": "document is not complete"},
        {"ready": True, "signature": "one", "reason": ""},
        {"ready": True, "signature": "two", "reason": ""},
    ]

    await PageReadiness(page).wait()

    assert page.evaluations > 10
    assert 0.5 <= clock[0] < 1.0


async def test_pending_request_delays_readiness(clock: list[float]) -> None:
    page = _Page()
    readiness = PageReadiness(page)
    request = _Request()
    page.emit("request", request)
    finished_at = 0.0

    def finish_request() -> None:
        nonlocal finished_at
        if page.evaluations == 3:
            page.emit("requestfinished", request)
            finished_at = clock[0]

    page.on_evaluate = finish_request
    await readiness.wait()

    assert finished_at > 0.0
    assert clock[0] - finished_at >= 0.5


async def test_repeated_polling_requests_do_not_block_stable_page(clock: list[float]) -> None:
    page = _Page()
    polls = 0

    def poll() -> None:
        nonlocal polls
        polls += 1
        request = _Request()
        page.emit("request", request)
        page.emit("requestfinished", request)

    page.on_evaluate = poll
    await PageReadiness(page).wait()

    assert polls > 2
    assert clock[0] < 5.0


async def test_slow_repeated_request_still_delays_readiness(clock: list[float]) -> None:
    page = _Page()
    repeated: _Request | None = None
    finished_at: float | None = None

    def poll() -> None:
        nonlocal repeated, finished_at
        if page.evaluations <= 2:
            request = _Request()
            page.emit("request", request)
            page.emit("requestfinished", request)
        elif page.evaluations == 3:
            repeated = _Request()
            page.emit("request", repeated)
        elif repeated is not None and finished_at is None and clock[0] >= 1.2:
            page.emit("requestfinished", repeated)
            finished_at = clock[0]

    page.on_evaluate = poll
    await PageReadiness(page).wait()

    assert finished_at is not None
    assert clock[0] >= finished_at


async def test_transient_document_replacement_is_retried(clock: list[float]) -> None:
    page = _Page()
    page.transient_failures = 2

    await PageReadiness(page).wait()

    assert page.evaluations > 2


async def test_timeout_reports_unfinished_reason(clock: list[float]) -> None:
    page = _Page()
    page.snapshots = [
        {"ready": False, "signature": "", "reason": "images are loading"},
    ] * 20

    with pytest.raises(ReadinessFailed, match="images are loading"):
        await PageReadiness(page).wait(timeout_ms=200)


async def test_timeout_identifies_changed_visible_element(clock: list[float]) -> None:
    page = _Page()
    page.snapshots = [
        {"ready": True, "signature": "stable", "reason": ""},
    ] * 3
    page.snapshots += [
        {
            "ready": True,
            "signature": "one",
            "trace": ["window scroll:0,0", "div#status[1]:1"],
        },
        {
            "ready": True,
            "signature": "two",
            "trace": ["window scroll:0,0", "div#status[1]:2"],
        },
    ] * 10

    with pytest.raises(ReadinessFailed, match="last visible change: div#status"):
        await PageReadiness(page).wait(timeout_ms=1000)


async def test_non_navigation_failure_is_not_retried(clock: list[float]) -> None:
    page = _Page()
    page.error = RuntimeError("browser crashed")

    with pytest.raises(ReadinessFailed, match="browser crashed"):
        await PageReadiness(page).wait()

    assert page.evaluations == 1
