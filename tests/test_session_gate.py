"""Гейт сессии и стейт-машина opened → login_confirmed (AD-3) на fake-странице."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Browser

from fbg import diaglog
from fbg.models.scenario import Target, TargetKind, Viewport, WheelEvent
from fbg.platform.injection import (
    RECORD_BINDING_NAME,
    RECORD_INSTALLED_FLAG,
    SPA_BINDING_NAME,
    ActionInjection,
    InjectionMode,
    record_diagnostics_script,
    source_for,
)
from fbg.platform.readiness import PAGE_READY_TIMEOUT_MS, ReadinessFailed
from fbg.platform.session import (
    _CHAIN_EVAL_TIMEOUT_MS,
    ActionFailed,
    BrowserSession,
    ElementFace,
    NavigationFailed,
    SessionError,
    SessionState,
    StrictAmbiguity,
    TargetNotFound,
    _new_context,
    _scroll_if_covered,
)

from .conftest import FakeDialog, FakeKeyboard, FakeLocator, FakeMouse, FakePortalPage

PORTAL_URL = "http://localhost:9090"

_BTN = Target(TargetKind.CSS, "#btn")


async def _confirmed_session(page: FakePortalPage) -> BrowserSession:
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open()
    session.confirm_login()
    return session


async def test_gate_blocks_navigation_before_login() -> None:
    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open()
    with pytest.raises(SessionError):
        await session.goto("http://localhost:9090/main")
    # Браузерных действий прогона нет: сессия совершила только открытие портала.
    assert page.visited == [("http://localhost:9090", "commit")]


def test_confirm_login_requires_opened_state() -> None:
    session = BrowserSession(PORTAL_URL, page=FakePortalPage())
    with pytest.raises(SessionError):
        session.confirm_login()


async def test_double_open_rejected() -> None:
    session = BrowserSession(PORTAL_URL, page=FakePortalPage())
    await session.open()
    with pytest.raises(SessionError):
        await session.open()


async def test_full_flow_allows_navigation_after_confirmation() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    assert session.state is SessionState.LOGIN_CONFIRMED
    await session.goto("http://localhost:9090/main")
    assert page.visited == [
        ("http://localhost:9090", "commit"),
        ("http://localhost:9090/main", "commit"),
    ]
    assert page.goto_timeouts == [60_000.0, 60_000.0]


async def test_portal_url_trailing_slash_normalized() -> None:
    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL + "/", page=page)
    await session.open()
    assert page.visited[-1][0] == PORTAL_URL


async def test_open_mounts_injection_in_off_mode() -> None:
    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open()
    assert page.init_scripts == [source_for(InjectionMode.OFF)]
    assert page.bindings == []  # off: биндинг не регистрируется (AD-4)


async def test_retry_after_failed_open_mounts_script_once() -> None:
    page = FakePortalPage()
    page.fail_urls = (PORTAL_URL,)
    session = BrowserSession(PORTAL_URL, page=page)
    with pytest.raises(SessionError):
        await session.open()
    page.fail_urls = ()
    await session.open()
    assert len(page.init_scripts) == 1
    assert page.bindings == []


def test_off_script_neither_buffers_nor_calls_binding() -> None:
    script = source_for(InjectionMode.OFF)
    assert "addEventListener" not in script
    assert "addBinding" not in script
    assert "buffer" not in script.lower()


async def test_set_mode_locked_after_mount() -> None:
    controller = ActionInjection()
    await controller.mount(FakePortalPage())
    with pytest.raises(RuntimeError):
        controller.set_mode(InjectionMode.RECORD)


# ------------------------------------------------------------- запись (AD-4, пуля)


async def _confirmed_record_session(page: FakePortalPage) -> BrowserSession:
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open(injection_mode=InjectionMode.RECORD)
    session.confirm_login()
    return session


async def test_open_in_record_mode_registers_both_bindings() -> None:
    """Монтаж record: биндинг событий записи и биндинг SPA-переходов, скрипт
    record — до первого документа (AD-4)."""

    page = FakePortalPage()
    await BrowserSession(PORTAL_URL, page=page).open(injection_mode=InjectionMode.RECORD)
    assert page.bindings == [RECORD_BINDING_NAME, SPA_BINDING_NAME]
    assert page.init_scripts == [source_for(InjectionMode.RECORD)]


async def test_record_facts_accumulate_and_drain_in_order() -> None:
    """Поток фактов записи: события пачек и SPA-маркеры вперемешку, порядок
    прибытия сохранён; чтение обнуляет накопитель (AD-4)."""

    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    page.simulate_record_batch(
        json.dumps([{"type": "click", "epoch": 1, "text": "Раз"}])
    )
    page.simulate_spa_transition()  # факт перехода — SPA-маркер в потоке записи
    page.simulate_record_batch('[{"type": "epoch_end", "epoch": 2}]')
    facts = await session.consume_record_facts()
    assert [fact["type"] for fact in facts] == ["click", "spa", "epoch_end"]
    assert await session.consume_record_facts() == ()


@pytest.mark.parametrize(
    ("message", "expected_attempts"),
    [
        ("backend broken", 1),
        ("Page.evaluate: Execution context was destroyed during navigation", 5),
    ],
)
async def test_record_barrier_retry_is_specific_bounded_and_preserves_facts(
    monkeypatch: pytest.MonkeyPatch, message: str, expected_attempts: int
) -> None:
    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    page.simulate_record_batch('[{"type": "click"}]')
    original_evaluate = page.evaluate
    attempts = 0
    sleeps: list[float] = []

    async def fail_evaluate(script: str, arg: object = None) -> object:
        nonlocal attempts
        attempts += 1
        raise RuntimeError(message)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(page, "evaluate", fail_evaluate)
    monkeypatch.setattr("fbg.platform.session.asyncio.sleep", fake_sleep)
    with pytest.raises(SessionError, match="синхронизация доставки биндинга"):
        await session.consume_record_facts()

    assert attempts == expected_attempts
    assert sleeps == [0.05] * (expected_attempts - 1)
    monkeypatch.setattr(page, "evaluate", original_evaluate)
    assert await session.consume_record_facts() == ({"type": "click"},)


async def test_record_facts_accumulate_only_in_record_mode() -> None:
    """Off ничего не слушает: биндинг записи не зарегистрирован, накопитель пуст."""

    page = FakePortalPage()
    session = await _confirmed_session(page)
    page.simulate_record_batch("[]")  # биндинга нет — вызов никуда не уходит
    assert page.bindings == []
    assert await session.consume_record_facts() == ()


async def test_malformed_record_batch_is_session_error() -> None:
    """Порченая пачка — SessionError: тишина маскировала бы потерю действий."""

    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    with pytest.raises(SessionError, match="пачка"):
        page.simulate_record_batch("{not json")
    with pytest.raises(SessionError, match="массивом"):
        page.simulate_record_batch('{"type": "click"}')
    with pytest.raises(SessionError, match="объектом"):
        page.simulate_record_batch("[42]")
    # Накопитель не тронут отказавшими пачками.
    assert await session.consume_record_facts() == ()


async def test_record_operations_blocked_before_login() -> None:
    """Операции записи — за тем же гейтом входа, что и операции прогона (AD-3)."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open(injection_mode=InjectionMode.RECORD)
    with pytest.raises(SessionError):
        await session.consume_record_facts()
    with pytest.raises(SessionError):
        await session.current_path()
    assert page.evaluations == []


async def test_current_path_returns_page_pathname_and_query() -> None:
    """Аксессор cli сохраняет query: она может нести обязательный контекст портала."""

    page = FakePortalPage()
    page.location_path = "/crm/dashboard"
    page.location_search = "?_sfa-orgctx=Apexmed"
    session = await _confirmed_session(page)
    assert await session.current_path() == "/crm/dashboard?_sfa-orgctx=Apexmed"


async def test_navigation_failure_wrapped_into_domain_error() -> None:
    page = FakePortalPage()
    page.fail_urls = ("http://localhost:9090/broken",)
    session = await _confirmed_session(page)
    with pytest.raises(NavigationFailed):
        await session.goto("http://localhost:9090/broken")


async def test_navigation_interrupted_by_another_navigation_waits_and_retries() -> None:
    class InterruptedNavigationPage(FakePortalPage):
        def __init__(self) -> None:
            super().__init__()
            self.interruptions = 0

        async def goto(self, url: str, *, wait_until: str, timeout: float) -> object:
            if url.endswith("/main") and self.interruptions < 2:
                self.interruptions += 1
                raise RuntimeError(
                    f'Navigation to "{url}" is interrupted by another navigation '
                    'to "http://localhost:9090/session"'
                )
            return await super().goto(url, wait_until=wait_until, timeout=timeout)

    page = InterruptedNavigationPage()
    readiness = _FakeReadiness()
    session = BrowserSession(PORTAL_URL, page=page, readiness=readiness)
    await session.open()
    session.confirm_login()

    await session.goto("http://localhost:9090/main")

    assert page.interruptions == 2
    assert page.visited[-1] == ("http://localhost:9090/main", "commit")
    assert readiness.calls == [60_000] * 4


async def test_navigation_interruption_retries_are_bounded() -> None:
    class AlwaysInterruptedNavigationPage(FakePortalPage):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def goto(self, url: str, *, wait_until: str, timeout: float) -> object:
            if url.endswith("/main"):
                self.attempts += 1
                raise RuntimeError(
                    f'Navigation to "{url}" is interrupted by another navigation'
                )
            return await super().goto(url, wait_until=wait_until, timeout=timeout)

    page = AlwaysInterruptedNavigationPage()
    readiness = _FakeReadiness()
    session = BrowserSession(PORTAL_URL, page=page, readiness=readiness)
    await session.open()
    session.confirm_login()

    with pytest.raises(NavigationFailed, match="interrupted by another navigation"):
        await session.goto("http://localhost:9090/main")

    assert page.attempts == 3
    assert readiness.calls == [60_000] * 3


async def test_unrelated_navigation_failure_is_not_retried() -> None:
    class BrokenNavigationPage(FakePortalPage):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def goto(self, url: str, *, wait_until: str, timeout: float) -> object:
            if url.endswith("/main"):
                self.attempts += 1
                raise RuntimeError("connection refused")
            return await super().goto(url, wait_until=wait_until, timeout=timeout)

    page = BrokenNavigationPage()
    readiness = _FakeReadiness()
    session = BrowserSession(PORTAL_URL, page=page, readiness=readiness)
    await session.open()
    session.confirm_login()

    with pytest.raises(NavigationFailed, match="connection refused"):
        await session.goto("http://localhost:9090/main")

    assert page.attempts == 1
    assert readiness.calls == [60_000]


async def test_close_makes_run_operations_unavailable() -> None:
    session = await _confirmed_session(FakePortalPage())
    await session.close()
    with pytest.raises(SessionError):
        await session.goto("http://localhost:9090/main")


async def test_close_is_idempotent() -> None:
    session = await _confirmed_session(FakePortalPage())
    await session.close()
    await session.close()


async def test_action_operations_blocked_before_login() -> None:
    """Все операции прогона, включая действия над элементами и наблюдение
    переходов, отклоняются гейтом (AD-3)."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open()
    with pytest.raises(SessionError):
        await session.click(_BTN, 5000)
    with pytest.raises(SessionError):
        await session.hover(_BTN, 5000)
    with pytest.raises(SessionError):
        await session.enter_text(_BTN, "текст", 5000)
    with pytest.raises(SessionError):
        await session.select_option(_BTN, "opt", 5000)
    with pytest.raises(SessionError):
        await session.press_key("Enter")
    with pytest.raises(SessionError):
        await session.scroll_to(0, 100)
    with pytest.raises(SessionError):
        await session.scroll_target_to(_BTN, 100, 50, 5000)
    with pytest.raises(SessionError):
        await session.wheel([])
    with pytest.raises(SessionError):
        await session.drag(10, 20, 30, 40)
    with pytest.raises(SessionError):
        await session.wait_ready()
    # Браузерных действий прогона нет: только открытие портала.
    assert page.actions == []
    assert page.keys_pressed == []
    assert page.mouse_events == []
    assert page.evaluations == []


async def test_kind_maps_to_locator_mechanism() -> None:
    """Маппинг kind → механизм поиска: css→locator, text→get_by_text и т.д. (AD-2)."""

    page = FakePortalPage()
    session = await _confirmed_session(page)
    cases: list[tuple[Target, str]] = [
        (Target(TargetKind.CSS, "#btn"), "css:#btn"),
        (Target(TargetKind.TEXT, "Войти"), "text:Войти"),
        (Target(TargetKind.LABEL, "Логин"), "label:Логин"),
        (Target(TargetKind.PLACEHOLDER, "искать"), "placeholder:искать"),
        (Target(TargetKind.TEST_ID, "submit"), "test-id:submit"),
    ]
    for target, _description in cases:
        await session.click(target, 5000)
    assert [action[1] for action in page.actions] == [description for _, description in cases]


async def test_vuetify_field_state_classes_are_ignored_during_replay() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    target = Target(
        TargetKind.CSS,
        "div.v-field.v-field--active.v-field--dirty.v-field--focused.v-theme--light",
    )

    await session.click(target, 5000)

    assert page.actions == [
        ("click", "css:div.v-field.v-theme--light", "", 5000.0)
    ]


async def test_wheel_replays_pointer_deltas_and_releases_shift() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    events = [
        WheelEvent(x=10, y=20, delta_x=0, delta_y=80, shift=False),
        WheelEvent(x=11, y=21, delta_x=0, delta_y=-120, shift=True),
        WheelEvent(x=12, y=22, delta_x=0, delta_y=120, shift=True),
    ]

    await session.wheel(events)

    assert page.mouse_events == [
        ("move", 10.0, 20.0),
        ("wheel", 0.0, 80.0),
        ("move", 11.0, 21.0),
        ("wheel", 0.0, -120.0),
        ("move", 12.0, 22.0),
        ("wheel", 0.0, 120.0),
    ]
    assert page.key_events == [("down", "Shift"), ("up", "Shift")]


async def test_targeted_scroll_records_element_offsets_and_timeout() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)

    await session.scroll_target_to(Target(TargetKind.TEST_ID, "table"), 120, 80, 5000)

    assert page.actions == [("scroll", "test-id:table", "120,80", 5000.0)]


async def test_enter_text_and_select_option_record_values() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    await session.enter_text(Target(TargetKind.LABEL, "Пароль"), "секрет-нет", 5000)
    await session.select_option(Target(TargetKind.TEST_ID, "sel"), "opt2", 5000)
    assert page.actions == [
        ("fill", "label:Пароль", "секрет-нет", 5000.0),
        ("select_option", "test-id:sel", "opt2", 5000.0),
    ]


async def test_page_level_actions_recorded() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    await session.press_key("Enter")
    await session.scroll_to(0, 600)
    await session.drag(10, 20, 30, 40)
    assert page.keys_pressed == ["Enter"]
    assert page.evaluations == [("([x, y]) => window.scrollTo(x, y)", [0, 600])]
    assert [(name, x, y) for name, x, y in page.mouse_events] == [
        ("move", 10.0, 20.0),
        ("down", 0.0, 0.0),
        ("move", 30.0, 40.0),
        ("up", 0.0, 0.0),
    ]


async def test_drag_translates_page_coords_to_viewport() -> None:
    """Схема v1 задаёт page-координаты; мышь Playwright ходит в viewport-координатах."""

    page = FakePortalPage()
    page.scroll_position = (100.0, 50.0)
    session = await _confirmed_session(page)
    await session.drag(300, 250, 450, 350)
    assert [(name, x, y) for name, x, y in page.mouse_events] == [
        ("move", 200.0, 200.0),
        ("down", 0.0, 0.0),
        ("move", 350.0, 300.0),
        ("up", 0.0, 0.0),
    ]


async def test_target_timeout_maps_to_target_not_found() -> None:
    """Таймаут готовности цели → TargetNotFound (ядро перебирает следующий кандидат)."""

    page = FakePortalPage()
    page.timeout_descriptions = frozenset({"text:нет такого"})
    session = await _confirmed_session(page)
    with pytest.raises(TargetNotFound):
        await session.click(Target(TargetKind.TEXT, "нет такого"), 5000)


async def test_non_timeout_element_action_failure_is_action_failed() -> None:
    """Не-таймаутный отказ элементной операции → ActionFailed (R8): подкласс
    SessionError, не маскируется под TargetNotFound."""

    page_fail = FakePortalPage()
    page_fail.error_descriptions = frozenset({"label:Поле"})
    session_fail = await _confirmed_session(page_fail)
    with pytest.raises(ActionFailed) as err:
        await session_fail.enter_text(Target(TargetKind.LABEL, "Поле"), "текст", 5000)
    assert isinstance(err.value, SessionError)
    assert not isinstance(err.value, TargetNotFound)
    assert "label:Поле" in str(err.value) or "Поле" in str(err.value)


async def test_strict_mode_violation_message_maps_to_strict_ambiguity() -> None:
    """Сообщение Playwright «strict mode violation» типизируется StrictAmbiguity —
    подклассом ActionFailed (точка смягчения AD-8/R8, авторизованная follow-up
    тикетом D-1/D-2): core вправе продолжить перебор кандидатов на него.
    Под TargetNotFound не маскируется, SessionError-родство сохранено; сообщение
    отказа несёт цель дословно."""

    page = FakePortalPage()
    page.error_messages = {
        "text:Кнопка": (
            "strict mode violation: locator('text=Кнопка') resolved to 2 elements"
        )
    }
    session = await _confirmed_session(page)
    with pytest.raises(StrictAmbiguity) as err:
        await session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert isinstance(err.value, ActionFailed)
    assert isinstance(err.value, SessionError)
    assert not isinstance(err.value, TargetNotFound)
    assert "Кнопка" in str(err.value)


async def test_press_key_failure_is_action_failed() -> None:
    """Отказ page-операции нажатия клавиши → ActionFailed (кандидат в срыв шага AD-8)."""

    class FailingKeyboardPage(FakePortalPage):
        @property
        def keyboard(self) -> FakeKeyboard:
            raise RuntimeError("имитация отказа клавиатуры")

    session = await _confirmed_session(FailingKeyboardPage())
    with pytest.raises(ActionFailed) as err:
        await session.press_key("Enter")
    assert isinstance(err.value, SessionError)
    assert "Enter" in str(err.value)


async def test_scroll_to_failure_is_action_failed() -> None:
    """Отказ page-операции прокрутки → ActionFailed (кандидат в срыв шага AD-8)."""

    class FailingScrollPage(FakePortalPage):
        async def evaluate(self, script: str, arg: object = None) -> object:
            if "window.scrollTo" in script:
                raise RuntimeError("имитация отказа прокрутки")
            return await super().evaluate(script, arg)

    session = await _confirmed_session(FailingScrollPage())
    with pytest.raises(ActionFailed):
        await session.scroll_to(0, 600)


async def test_drag_failure_is_action_failed() -> None:
    """Отказ page-операции переноса → ActionFailed (кандидат в срыв шага AD-8)."""

    class FailingMousePage(FakePortalPage):
        @property
        def mouse(self) -> FakeMouse:
            raise RuntimeError("имитация отказа мыши")

    session = await _confirmed_session(FailingMousePage())
    with pytest.raises(ActionFailed):
        await session.drag(10, 20, 30, 40)


async def test_gate_error_is_plain_session_error_not_action_failed() -> None:
    """Гейт входа — инфраструктурный SessionError, не ActionFailed: разделение
    AD-3 (до подтверждения входа) и AD-8 (срыв исполнения прогона) сохранено."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open()
    with pytest.raises(SessionError) as err:
        await session.click(_BTN, 5000)
    assert not isinstance(err.value, ActionFailed)


class _FakeReadiness:
    def __init__(self) -> None:
        self.calls: list[int] = []
        self.fail = False

    async def wait(self, timeout_ms: int = PAGE_READY_TIMEOUT_MS) -> None:
        self.calls.append(timeout_ms)
        if self.fail:
            raise ReadinessFailed("page did not render")


async def test_readiness_runs_at_open_navigation_and_after_actions() -> None:
    page = FakePortalPage()
    readiness = _FakeReadiness()
    session = BrowserSession(PORTAL_URL, page=page, readiness=readiness)

    await session.open()
    session.confirm_login()
    await session.goto("http://localhost:9090/main")
    await session.wait_ready()

    assert readiness.calls == [60_000, 60_000, 60_000]


async def test_readiness_failure_is_navigation_failed() -> None:
    readiness = _FakeReadiness()
    session = BrowserSession(PORTAL_URL, page=FakePortalPage(), readiness=readiness)
    await session.open()
    session.confirm_login()
    readiness.fail = True

    with pytest.raises(NavigationFailed, match="page did not render"):
        await session.wait_ready()


async def test_open_readiness_failure_is_session_error() -> None:
    readiness = _FakeReadiness()
    readiness.fail = True
    session = BrowserSession(PORTAL_URL, page=FakePortalPage(), readiness=readiness)

    with pytest.raises(SessionError, match="page did not render"):
        await session.open()


# ----------------------------------- аксессоры профиля окружения отчёта (AD-9)


async def test_browser_version_unknown_until_real_browser_launched() -> None:
    """Подменная страница: настоящий браузер не запускался — версия «unknown»
    и до открытия, и после подтверждения входа (аксессор cli, AD-9)."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    assert session.browser_version() == "unknown"
    await session.open()
    session.confirm_login()
    assert session.browser_version() == "unknown"


def test_runtime_mode_reflects_window_mode() -> None:
    """Режим окна для профиля отчёта: по умолчанию headed; с флагом headless —
    headless (флаг существует только для интеграционных тестов)."""

    assert BrowserSession(PORTAL_URL, page=FakePortalPage()).runtime_mode() == "headed"
    assert (
        BrowserSession(PORTAL_URL, page=FakePortalPage(), headless=True).runtime_mode()
        == "headless"
    )


@pytest.mark.parametrize("ignore_https_errors", [False, True])
async def test_new_context_passes_https_verification_policy(ignore_https_errors: bool) -> None:
    browser = AsyncMock()

    await _new_context(
        cast(Browser, browser),
        Viewport(width=800, height=600),
        ignore_https_errors=ignore_https_errors,
    )

    browser.new_context.assert_called_once_with(
        viewport={"width": 800, "height": 600},
        ignore_https_errors=ignore_https_errors,
    )


# -------------------------------------- диагностические события записи (OQ-3, R8)


async def test_record_mode_subscribes_diag_event_listeners() -> None:
    """Монтаж record подписывает сессию на события страницы: нативные диалоги и
    скачивания (уровень страницы), ответы xhr/fetch (слой сохранений v8) и
    новые страницы (уровень контекста — вкладку может открыть и пользователь
    headed-окна); вне record слушателей ответов нет."""

    record_page = FakePortalPage()
    await BrowserSession(PORTAL_URL, page=record_page).open(injection_mode=InjectionMode.RECORD)
    assert list(record_page.event_handlers) == ["dialog", "download", "response"]
    assert list(record_page.context.event_handlers) == ["page"]
    plain_page = FakePortalPage()
    await BrowserSession(PORTAL_URL, page=plain_page).open()
    assert list(plain_page.event_handlers) == ["dialog"]
    assert plain_page.context.event_handlers == {}


async def test_dialog_event_waits_for_user_and_records_cdp_outcome() -> None:
    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    dialog = await page.simulate_dialog("prompt", message="секретное сообщение")

    opened = await session.consume_record_facts()
    assert dialog.dismiss_calls == 0 and dialog.accept_calls == []
    assert [fact["type"] for fact in opened] == ["dialog", "ready"]
    assert all("секретное сообщение" not in str(fact) for fact in opened)

    page.simulate_dialog_closed(True, "")
    closed = await session.consume_record_facts()
    assert len(closed) == 1
    assert closed[0]["type"] == "dialog_result"
    assert closed[0]["accepted"] is True and closed[0]["value"] == ""
    assert "секретное сообщение" not in str(closed)


async def test_download_event_records_fact_without_url() -> None:
    """Матрица «скачивание файла»: только строка-факт без URL (NFR-6); скачивание
    не блокируется и не отменяется — обработчик ничего, кроме факта, не делает."""

    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    await page.simulate_download()
    assert await session.consume_record_facts() == ({"type": "download"},)


async def test_context_page_event_records_fact_and_closes_tab() -> None:
    """Матрица «вторая вкладка» (ссылка target=_blank или вкладка от пользователя
    headed-окна): факт {type: tab} без URL; лишняя вкладка закрыта немедленно —
    инвариант одной живой сессии (AD-3); сценарий записи не затронут."""

    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    new_page = await page.simulate_context_page()
    assert new_page.closed is True
    assert await session.consume_record_facts() == ({"type": "tab"},)


async def test_record_response_listener_emits_only_mutating_xhr_fetch_with_timing() -> None:
    """Слой сохранений v8: слушатель response отсекает чтения/preflight
    (GET/HEAD/OPTIONS) и не-API ресурсы, пропуская только мутирующие
    xhr/fetch (POST/PUT/PATCH/DELETE) с метками времени из request.timing."""

    class FakeRequest:
        def __init__(
            self,
            resource_type: str,
            method: str,
            timing: dict[str, float] | None = None,
        ) -> None:
            self.resource_type = resource_type
            self.method = method
            self.timing = timing

    class FakeResponse:
        def __init__(self, status: object, request: FakeRequest) -> None:
            self.status = status
            self.request = request

    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    handler = page.event_handlers["response"][0]

    # Игнорируются: GET, HEAD, OPTIONS, document, bool-status.
    handler(FakeResponse(200, FakeRequest("fetch", "GET")))
    handler(FakeResponse(200, FakeRequest("xhr", "HEAD")))
    handler(FakeResponse(204, FakeRequest("fetch", "OPTIONS")))
    handler(FakeResponse(200, FakeRequest("document", "POST")))
    handler(FakeResponse(True, FakeRequest("fetch", "POST")))

    # Принимаются: мутирующие xhr/fetch с timing браузера и с fallback без timing.
    handler(
        FakeResponse(
            200,
            FakeRequest(
                "fetch",
                "post",
                timing={"startTime": 1_700_000_000_000.4, "responseStart": 45.2},
            ),
        )
    )
    handler(FakeResponse(500, FakeRequest("xhr", "PATCH", timing=None)))

    facts = await session.consume_record_facts()
    assert len(facts) == 2
    assert facts[0] == {
        "type": "save_response",
        "status": 200,
        "method": "POST",
        "t": 1_700_000_000_046,
        "request_t": 1_700_000_000_000,
    }
    assert facts[1]["type"] == "save_response"
    assert facts[1]["status"] == 500
    assert facts[1]["method"] == "PATCH"
    assert type(facts[1]["t"]) is int
    assert "request_t" not in facts[1]


async def test_diag_events_keep_stream_order_with_batches() -> None:
    """Диагностические факты append'ятся в общий поток фактов — порядок прибытия
    среди пачек биндинга и SPA-маркеров сохранён."""

    page = FakePortalPage()
    session = await _confirmed_record_session(page)
    page.simulate_record_batch(json.dumps([{"type": "click", "epoch": 1, "text": "Раз"}]))
    await page.simulate_dialog("prompt")
    await page.simulate_download()
    page.simulate_spa_transition()
    await page.simulate_context_page()
    facts = await session.consume_record_facts()
    assert [fact.get("type") for fact in facts] == [
        "click",
        "dialog",
        "ready",
        "download",
        "spa",
        "tab",
    ]


# ---------------- зонд материализации целей (follow-up V-1, mechanics platform)


class _MaterializingPage(FakePortalPage):
    """Страница с лениво материализуемой целью: цель отсутствует в DOM, пока
    зонд не прокрутит контейнер заданное число раундов, затем появляется.
    Скрипт раунда зонда распознаётся по подстроке clientHeight; каждый раунд
    сообщает один продвинутый контейнер (лист «есть контейнеры») либо ноль
    (лист «прокручиваемых контейнеров нет»)."""

    def __init__(self, text: str, *, materialize_after_rounds: int, moved_per_round: int = 1) -> None:
        super().__init__()
        self._materialize_after_rounds = materialize_after_rounds
        self._moved_per_round = moved_per_round
        self.probe_rounds = 0
        self.absent_descriptions = frozenset({f"text:{text}"})

    async def evaluate(self, script: str, arg: object = None) -> object:
        if "clientHeight" in script:  # скрипт раунда прокрутки зонда
            self.probe_rounds += 1
            if self.probe_rounds >= self._materialize_after_rounds:
                self.absent_descriptions = frozenset()  # цель материализовалась
            return self._moved_per_round
        return await super().evaluate(script, arg)


async def test_probe_materialize_true_when_target_appears_between_rounds() -> None:
    """Цель материализуется прокруткой контейнера: зонд исполняет раунды до
    появления цели и завершается True; пред-проверка до зонда — False, после —
    True (механика count() без ожидания)."""

    page = _MaterializingPage("ИИ-решения", materialize_after_rounds=3)
    session = await _confirmed_session(page)
    targets = [Target(TargetKind.TEXT, "ИИ-решения")]

    assert await session.targets_present(targets) is False
    assert await session.probe_materialize(targets, 5000) is True
    assert page.probe_rounds == 3  # выход немедленно при появлении цели
    assert await session.targets_present(targets) is True


async def test_probe_materialize_false_at_deadline_when_target_never_appears() -> None:
    """Кап исчерпан, цель так и не появилась: зонд завершается False за
    ограниченное число раундов — дедлайн max_ms соблюдён, цикл конечен."""

    page = _MaterializingPage("Цель", materialize_after_rounds=10_000)
    session = await _confirmed_session(page)

    started = time.monotonic()
    result = await session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 400)
    elapsed_s = time.monotonic() - started

    assert result is False
    assert 0 < page.probe_rounds < 50  # раунды шли, но цикл остановлен капом
    assert elapsed_s < 5.0  # дедлайн — не бесконечное ожидание


async def test_probe_materialize_immediate_false_without_scrollable_containers() -> None:
    """Прокручиваемых контейнеров нет (проход двигает ноль контейнеров): зонд
    завершается немедленно после первого прохода — дальнейшие раунды нечего
    двигать (матрица follow-up V-1)."""

    page = _MaterializingPage("Цель", materialize_after_rounds=1, moved_per_round=0)
    session = await _confirmed_session(page)

    assert await session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 5000) is False
    assert page.probe_rounds == 1


async def test_probe_materialize_zero_cap_is_inert() -> None:
    """Кап 0 — зонд инертен: ни одного раунда прокрутки, немедленный False
    (защита механики; core вообще не вызывает зонд при выключенном капе)."""

    page = _MaterializingPage("Цель", materialize_after_rounds=1)
    session = await _confirmed_session(page)

    assert await session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 0) is False
    assert page.probe_rounds == 0


async def test_probe_materialize_mechanics_failure_returns_false_not_raise() -> None:
    """Отказ механики зонда (evaluate недоступен) — False, не SessionError:
    зонд добавочный механизм, поведение перебора сохраняется; реальная поломка
    страницы вскроется последующим перебором кандидатов."""

    class BrokenProbePage(_MaterializingPage):
        async def evaluate(self, script: str, arg: object = None) -> object:
            if "clientHeight" in script:
                raise RuntimeError("имитация отказа браузера при прокрутке")
            return await super().evaluate(script, arg)

    page = BrokenProbePage("Цель", materialize_after_rounds=1)
    session = await _confirmed_session(page)

    assert await session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 5000) is False


async def test_targets_present_checks_each_target_without_waiting() -> None:
    """Пред-проверка присутствия: отсутствие одной цели не мешает обнаружить
    присутствие другой; отказ проверки трактуется как отсутствие (best-effort)."""

    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:нет такого"})
    session = await _confirmed_session(page)
    targets = [
        Target(TargetKind.TEXT, "нет такого"),
        Target(TargetKind.CSS, "#btn"),
    ]

    assert await session.targets_present(targets) is True  # css-цель жива
    assert await session.targets_present([Target(TargetKind.TEXT, "нет такого")]) is False


# ------------------- дизамбигуация по видимости и аудит целей (follow-up V-2)


async def test_click_disambiguates_to_single_visible_clone() -> None:
    """Матрица «клоны, один видим» (follow-up V-2): локатор резолвится в два
    элемента, видим только второй — клик исполняется над видимым сразу,
    без strict-violation и без таймаута (человек кликал видимый элемент)."""

    page = FakePortalPage()
    page.multi_counts = {"text:Кнопка": 2}
    page.match_visibility = {"text:Кнопка": (False, True)}
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)

    assert page.actions == [("click", "text:Кнопка[1]", "", 5000.0)]


async def test_multiple_visible_clones_keep_strict_ambiguity() -> None:
    """Матрица «клоны, видимых >= 2» (follow-up V-2): дизамбигуация не вступает
    — прежний perform ловит strict mode violation и типизируется
    StrictAmbiguity, демотация 2.8 сохранена; ни один клон не исполняется."""

    page = FakePortalPage()
    page.multi_counts = {"text:Кнопка": 3}
    page.match_visibility = {"text:Кнопка": (True, False, True)}
    page.error_messages = {
        "text:Кнопка": "strict mode violation: locator resolved to 3 elements"
    }
    session = await _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        await session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert page.actions == []


async def test_all_invisible_clones_keep_undisambiguated_path() -> None:
    """Матрица «клоны, невидимы все» (follow-up V-2): дизамбигуация молчит —
    операция идёт над исходной гранью без вмешательства. В живом Playwright
    мульти-совпадение отвергается мгновенным strict mode violation независимо
    от видимости (прецедент fbg-report-6.json: 92 элемента за закрытым меню);
    фейк имитирует отказ ожидания — проверяемый инвариант один: дизамбигуация
    не избирает клон при нуле видимых, диагноз класса даёт аудит reason."""

    page = FakePortalPage()
    page.multi_counts = {"text:Кнопка": 2}
    page.match_visibility = {"text:Кнопка": (False, False)}
    page.timeout_descriptions = frozenset({"text:Кнопка"})
    session = await _confirmed_session(page)

    with pytest.raises(TargetNotFound):
        await session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert page.actions == []


async def test_single_visible_match_path_unchanged() -> None:
    """Матрица «единственный видимый» (follow-up V-2): count == 1 — путь
    дословно прежний, действие метится исходным описанием без индекса."""

    page = FakePortalPage()
    page.match_visibility = {"css:#btn": (True,)}  # видимость фиксирована: не читается
    session = await _confirmed_session(page)

    await session.click(_BTN, 5000)

    assert page.actions == [("click", "css:#btn", "", 5000.0)]


async def test_single_invisible_match_keeps_timeout_path() -> None:
    """Матрица «единственный невидимый» (follow-up V-2): ветка вне кодового
    лечения — прежний perform с автоожиданием даёт TargetNotFound за полный
    таймаут; диагноз класса отказа даёт аудит reason (см. diagnose_targets)."""

    page = FakePortalPage()
    page.match_visibility = {"text:Кнопка": (False,)}
    page.timeout_descriptions = frozenset({"text:Кнопка"})
    session = await _confirmed_session(page)

    with pytest.raises(TargetNotFound):
        await session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert page.actions == []


async def test_hover_disambiguates_to_single_visible_clone() -> None:
    """Дизамбигуация едина для всех элементных операций (follow-up V-2):
    hover над клонами с единственным видимым исполняется над видимым."""

    page = FakePortalPage()
    page.multi_counts = {"text:Кнопка": 2}
    page.match_visibility = {"text:Кнопка": (True, False)}
    session = await _confirmed_session(page)

    await session.hover(Target(TargetKind.TEXT, "Кнопка"), 5000)

    assert page.actions == [("hover", "text:Кнопка[0]", "", 5000.0)]


async def test_select_option_disambiguates_to_single_visible_clone() -> None:
    """Дизамбигуация едина для select_option (follow-up V-2): выбор опции
    исполняется над видимым из клонов."""

    page = FakePortalPage()
    page.multi_counts = {"css:.opt": 2}
    page.match_visibility = {"css:.opt": (False, True)}
    session = await _confirmed_session(page)

    await session.select_option(Target(TargetKind.CSS, ".opt"), "opt2", 5000)

    assert page.actions == [("select_option", "css:.opt[1]", "opt2", 5000.0)]


async def test_diagnose_targets_verdicts_without_waiting() -> None:
    """Аудит целей (follow-up V-2): вердикты различают классы состояния —
    «нет в DOM», «1 совпадение, видим», «1 совпадение, не видим»,
    «N совпадений, видимы M»; порядок результатов = порядку targets."""

    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:нет"})
    page.match_visibility = {"text:скрыта": (False,), "css:.клон": (True, False)}
    page.multi_counts = {"css:.клон": 2}
    session = await _confirmed_session(page)

    verdicts = await session.diagnose_targets(
        [
            Target(TargetKind.TEXT, "нет"),
            Target(TargetKind.TEXT, "живая"),
            Target(TargetKind.TEXT, "скрыта"),
            Target(TargetKind.CSS, ".клон"),
        ]
    )

    assert verdicts == [
        "нет в DOM",
        "1 совпадение, видим",
        "1 совпадение, не видим",
        "2 совпадений, видимы 1",
    ]


async def test_diagnose_targets_marks_unknown_on_mechanics_failure() -> None:
    """Аудит best-effort (follow-up V-2): отказ диагностики одной цели — честная
    пометка «неизвестно», вердикт остальных сохранён (аудит не срывает abort)."""

    class BrokenLocatorPage(FakePortalPage):
        def get_by_text(self, text: str) -> FakeLocator:
            if text == "ломается":
                raise RuntimeError("имитация отказа локатора")
            return super().get_by_text(text)

    page = BrokenLocatorPage()
    session = await _confirmed_session(page)

    verdicts = await session.diagnose_targets(
        [Target(TargetKind.TEXT, "ломается"), Target(TargetKind.TEXT, "живая")]
    )

    assert verdicts == ["неизвестно", "1 совпадение, видим"]


async def test_diagnose_targets_blocked_before_login() -> None:
    """Аудит целей — операция прогона за гейтом входа (AD-3), как targets_present."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    await session.open()

    with pytest.raises(SessionError):
        await session.diagnose_targets([_BTN])
    assert page.evaluations == []  # мгновенные count/is_visible: обращений к странице нет


# ------- структурное уточнение по записанному css-якорю (follow-up V-3)

#: Позиционная цепочка замыкающего css-кандидата (профиль шага 17 сценария №16).
_ANCHOR_V3 = "nav > a:nth-child(23)"


async def test_all_visible_with_anchor_executes_on_structural_winner() -> None:
    """Матрица V-3 «все видимы, якорь, уникальный лучший»: цепь первого клона
    совпадает с якорем на глубину 2, у второго расхождение уже на собственном
    сегменте — клик исполняется над клоном-победителем немедленно, без
    strict-violation и без таймаута; якорь сам не исполняется, родословные
    читаются без единого ожидания (page-маркер evaluate пуст)."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("a:nth-child(23)", "nav:nth-child(2)"),
            ("div:nth-child(5)", "main:nth-child(1)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]
    assert page.evaluations == []


async def test_all_visible_deepest_unique_wins_not_first() -> None:
    """Победитель — строгий argmax глубины, а не первый клон: оба клона живы,
    но второй совпадает с якорем глубже (3 звена против 2) — операция над ним."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("a:nth-child(23)", "nav:nth-child(2)"),
            ("a:nth-child(23)", "nav:nth-child(2)", "div:nth-child(4)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "ИИ-решения"),
        5000,
        hint="div:nth-child(4) > nav > a:nth-child(23)",
    )

    assert page.actions == [("click", "text:ИИ-решения[1]", "", 5000.0)]


async def test_choice_popup_matches_nested_span_for_label_recorded_target() -> None:
    page = FakePortalPage()
    page.multi_counts = {"text:ванильное": 2}
    page.match_visibility = {"text:ванильное": (True, True)}
    page.match_chains = {
        "text:ванильное": (
            ("span", "main"),
            ("span", "div"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "ванильное"),
        5000,
        hint="body > div > label:nth-child(2)",
        choice=True,
    )

    assert page.actions == [("click", "text:ванильное[1]", "", 5000.0)]


async def test_choice_popup_window_is_depth_independent_of_recorded_target() -> None:
    """Запись берёт `label.options-item`, `get_by_text` — вложенный в него
    `span.option-text`: клон лежит на звено глубже записанной цели. Окно
    контейнера сопоставляется с внешним концом родословной, поэтому глубина
    клона на выбор не влияет; со сдвигом от внутреннего конца окно съезжает
    на звено и опция не находится вовсе."""

    page = FakePortalPage()
    page.multi_counts = {"text:ванильное": 2}
    page.match_visibility = {"text:ванильное": (True, True)}
    page.match_chains = {
        "text:ванильное": (
            # Чип другой ячейки: расходятся на втором звене.
            (
                "span",
                "div:nth-child(2)",
                "div",
                "div",
                "div:nth-child(32)",
                "div",
                "div",
                "main",
            ),
            # Опция записанного popup: span внутри label:nth-child(2).
            (
                "span",
                "label:nth-child(2)",
                "div",
                "div",
                "div",
                "div:nth-child(9)",
                "div:nth-child(4)",
            ),
        )
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "ванильное"),
        5000,
        hint="body > div:nth-child(4) > div:nth-child(9) > div > div > div > label:nth-child(2)",
        choice=True,
    )

    assert page.actions == [("click", "text:ванильное[1]", "", 5000.0)]


async def test_popup_scope_restricts_option_to_opened_layer() -> None:
    """popup_scope чип-добавления (слой, открытый этой ячейкой): оба клона
    видимы и вне main, но опция кликается только в захваченном слое —
    «первый клон вне main» чужого попапа больше не исполняется."""

    page = FakePortalPage()
    page.multi_counts = {"text:Красный": 2}
    page.match_visibility = {"text:Красный": (True, True)}
    page.match_chains = {
        "text:Красный": (
            ("span", "div:nth-child(32)"),
            ("span", "label:nth-child(2)", "div", "div:nth-child(12)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "Красный"),
        5000,
        choice=True,
        popup_scope="body > div:nth-child(12)",
    )

    assert page.actions == [("click", "text:Красный[1]", "", 5000.0)]


async def test_popup_scope_without_match_falls_back_to_overlay_first() -> None:
    """В захваченном слое совпадений нет → прежние пути разрешения:
    первый видимый клон вне main (клон чужого слоя), поведение дословно
    прежнее — привязка не ужесточается молча в отказ."""

    page = FakePortalPage()
    page.multi_counts = {"text:Красный": 2}
    page.match_visibility = {"text:Красный": (True, True)}
    page.match_chains = {
        "text:Красный": (
            ("span", "div:nth-child(32)"),
            ("span", "main"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "Красный"),
        5000,
        choice=True,
        popup_scope="body > div:nth-child(12)",
    )

    assert page.actions == [("click", "text:Красный[0]", "", 5000.0)]


async def test_popup_scope_matches_menu_child_of_shared_overlay_layer() -> None:
    """Scope уровня экземпляра меню («… > div:nth-child(9)» внутри постоянного
    оверлея): портал монтирует все меню детьми одного слоя, новый попап не
    прямой ребёнок body — совпадение ищется по хвосту родословной клона,
    а не только по её вершине (2026-12-30: «новых слоёв попапа 0» на каждый
    клик опции)."""

    page = FakePortalPage()
    page.multi_counts = {"text:Красный": 2}
    page.match_visibility = {"text:Красный": (True, True)}
    page.match_chains = {
        "text:Красный": (
            ("span", "div:nth-child(32)"),
            (
                "span",
                "label:nth-child(2)",
                "div",
                "div",
                "div",
                "div:nth-child(9)",
                "div:nth-child(4)",
            ),
        )
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "Красный"),
        5000,
        choice=True,
        popup_scope="body > div:nth-child(4) > div:nth-child(9)",
    )

    assert page.actions == [("click", "text:Красный[1]", "", 5000.0)]


async def test_absent_candidate_uses_available_exact_fallback_without_action() -> None:
    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:старый текст"})
    session = await _confirmed_session(page)

    with pytest.raises(TargetNotFound, match="точный css-path"):
        await session.click(
            Target(TargetKind.TEXT, "старый текст"),
            15000,
            hint="body > div",
        )

    assert page.action_attempts == []


@pytest.mark.parametrize(
    "hint",
    [
        "body > div:nth-child(2) > table > tbody > tr:nth-child(6) > td:nth-child(1) > a",
        "body > div:nth-child(2) > ul:nth-child(3) > li:nth-child(4) > a",
    ],
)
async def test_absent_candidate_with_data_context_anchor_waits_full_timeout(hint: str) -> None:
    """Правка 2026-12-11 (регрессия ИФТ): якорь сквозь data-контекст (таблица/
    список) не запускает правило немедленного fallback — отсутствующий
    семантический кандидат уходит в полное ожидание операции (таймаут
    Playwright), а не в мгновенный TargetNotFound по присутствующему
    позиционному css-пути: позиция строки/пункта может вести к чужой сущности."""

    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:старый текст"})
    page.timeout_descriptions = frozenset({"text:старый текст"})
    session = await _confirmed_session(page)

    with pytest.raises(TargetNotFound, match="не найдена за"):
        await session.click(
            Target(TargetKind.TEXT, "старый текст"),
            15000,
            hint=hint,
        )

    # операция была испробована с полным таймаутом — не немедленный fallback
    assert page.actions == []
    assert page.action_attempts == [("click", "text:старый текст", "", 15000.0)]


async def test_data_context_anchor_skipping_fallback_is_journaled(
    tmp_path: Path,
) -> None:
    """Правка 2026-12-11: отказ правила немедленного fallback для якоря в
    data-контексте оставляют след в диагножурнале (AC1) — строка отличает этот
    класс от немедленного fallback; для не-data якоря строки нет вовсе."""

    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:старый текст"})
    page.timeout_descriptions = frozenset({"text:старый текст"})
    session = await _confirmed_session(page)
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        with pytest.raises(TargetNotFound, match="не найдена за"):
            await session.click(
                Target(TargetKind.TEXT, "старый текст"),
                15000,
                hint="body > div:nth-child(2) > table > tbody > tr:nth-child(6) > td:nth-child(1) > a",
            )
    finally:
        diaglog.close_diag_log()

    log_text = journal.read_text(encoding="utf-8")
    assert "якорь в data-контексте" in log_text
    assert "немедленный fallback не применяется" in log_text
    assert "точный css-path доступен → немедленный fallback" not in log_text


async def test_non_data_context_anchor_fallback_is_journaled(tmp_path: Path) -> None:
    """Правка 2026-12-11, граница AC1: не-data якорь (формы, навигация)
    сохраняет правило немедленного fallback дословно — журнал пишет именно
    эту строку, и строки data-контекста в нём нет."""

    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:старый текст"})
    session = await _confirmed_session(page)
    journal = tmp_path / "resolve.log"
    diaglog.open_diag_log(journal)
    try:
        with pytest.raises(TargetNotFound, match="точный css-path"):
            await session.click(
                Target(TargetKind.TEXT, "старый текст"),
                15000,
                hint="body > div > label:nth-child(2)",
            )
    finally:
        diaglog.close_diag_log()

    log_text = journal.read_text(encoding="utf-8")
    assert "точный css-path доступен → немедленный fallback" in log_text
    assert "якорь в data-контексте" not in log_text


async def test_all_visible_tie_falls_back_to_first_visible() -> None:
    """Матрица «все видимы, ничья»: равная максимальная глубина у двух клонов —
    структурной подсказки недостаточно, узкое правило выбирает первый видимый
    (nth(0)); ни один клон не отвергнут strict-отказом."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    page.match_chains = {
        "text:ИИ-решения": (("a:nth-child(23)", "nav:nth-child(2)"),) * 2
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


async def test_all_visible_shallow_best_falls_back_to_first_visible() -> None:
    """Матрица «все видимы, мелкий лучший»: лучший шанс совпадает с якорем
    только на глубину 1 (тег свой, звено родителя чужое) — глубина ниже порога
    2, структурной информации нет, узкое правило — первый видимый."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("a:nth-child(23)", "aside:nth-child(2)"),
            ("span:nth-child(9)", "footer:nth-child(3)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


async def test_all_visible_without_anchor_falls_back_to_first_visible() -> None:
    """Матрица «все видимы, якоря нет»: у шага нет цепочного css-кандидата —
    дубли-рельсы навигации разрешаются узким правилом первого видимого вместо
    немедленного strict-отказа; вызов кандидата дословно прежний."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000)  # hint=None

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


async def test_all_visible_unparsable_anchor_falls_back_to_first_visible() -> None:
    """Якорь из классовых звеньев парсинг не проходит («парсинг не удался») —
    ветка «якоря нет»: все видимы → первый видимый."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=".rail > .item")

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


async def test_partial_visibility_with_anchor_executes_on_structural_winner() -> None:
    """Матрица «частичная видимость, якорь, ясный победитель» — новое поведение
    V-3: среди видимых клонов избирается родословно ближайший к записи вместо
    вслепую-strict; скрытый клон в argmax не участвует вовсе."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 3}
    page.match_visibility = {"text:ИИ-решения": (False, True, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("скрытый",),  # невидимый клон: родословная не читается вовсе
            ("a:nth-child(24)", "nav:nth-child(2)"),  # дрейф индекса: глубина 0
            ("a:nth-child(23)", "nav:nth-child(2)"),  # глубина 2 — победитель
        )
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[2]", "", 5000.0)]


async def test_partial_visibility_without_clear_winner_keeps_strict_path() -> None:
    """Частичная видимость без ясного победителя (цепи недоступны) — прежний
    строгий путь дословно: StrictAmbiguity типизируется, ни один клон не
    исполняется (пин :769 дополнен якорной веткой)."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 3}
    page.match_visibility = {"text:ИИ-решения": (True, False, True)}
    page.error_messages = {
        "text:ИИ-решения": "strict mode violation: locator resolved to 3 elements"
    }
    session = await _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)
    assert page.actions == []


async def test_partial_visibility_anchor_tie_keeps_strict_path() -> None:
    """Частичная видимость при ничьей глубин — прежний строгий путь: узкое
    правило первого видимого на частичную видимость не распространяется."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 3}
    page.match_visibility = {"text:ИИ-решения": (True, False, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("a:nth-child(23)", "nav:nth-child(2)"),
            ("не читается",),
            ("a:nth-child(23)", "nav:nth-child(2)"),
        )
    }
    page.error_messages = {
        "text:ИИ-решения": "strict mode violation: locator resolved to 3 elements"
    }
    session = await _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)
    assert page.actions == []


async def test_chain_read_failure_excludes_only_that_clone_from_argmax() -> None:
    """Отказ чтения цепи одного клона исключает из argmax только его: остальные
    участвуют, победитель определён по уцелевшим цепям (best-effort V-3);
    дрейф индекса собственного звена другого клона снижает его глубину до нуля."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 3}
    page.match_visibility = {"text:ИИ-решения": (True, True, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("a:nth-child(24)", "nav:nth-child(2)"),  # дрейф индекса: глубина 0
            ("a:nth-child(23)", "nav:nth-child(2)"),  # глубина 2 — победитель
            # цепь третьего клона недоступна (за пределами маркера) — вне argmax
        )
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[1]", "", 5000.0)]


async def test_anchor_index_drift_stops_common_suffix() -> None:
    """Дрейф позиционного индекса звена останавливает общий суффикс: собственные
    теги совпали, nth-child разошёлся — глубина 0, якорь не подсказывает; все
    видимы → узкое правило первого видимого."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("a:nth-child(24)", "nav:nth-child(2)"),
            ("a:nth-child(25)", "nav:nth-child(2)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


async def test_unindexed_anchor_links_match_by_tag_alone() -> None:
    """Терпимость парсинга к пропускам индексов: звено якоря без nth-child
    сравнивается только по тегу — «nav > a» подводит победителя на глубину 2."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    page.match_chains = {
        "text:ИИ-решения": (
            ("a:nth-child(23)", "nav:nth-child(2)"),
            ("a:nth-child(23)", "header:nth-child(1)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint="nav > a")

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


async def test_hover_uses_structural_refinement() -> None:
    """Лестница решения едина для hover (единый _element_action, V-3):
    наведение исполняется над клоном-победителем по якорю."""

    page = FakePortalPage()
    page.multi_counts = {"text:Рельса": 2}
    page.match_visibility = {"text:Рельса": (True, True)}
    page.match_chains = {
        "text:Рельса": (
            ("a:nth-child(23)", "nav:nth-child(2)"),
            ("a:nth-child(30)", "nav:nth-child(2)"),
        )
    }
    session = await _confirmed_session(page)

    await session.hover(Target(TargetKind.TEXT, "Рельса"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("hover", "text:Рельса[0]", "", 5000.0)]


async def test_enter_text_and_select_option_use_structural_refinement() -> None:
    """Лестница решения едина для enter_text и select_option (V-3): операции
    исполняются над клоном-победителем; значения вводятся дословно."""

    page = FakePortalPage()
    page.multi_counts = {"css:.opt": 2, "label:Поле": 2}
    page.match_visibility = {"css:.opt": (True, True), "label:Поле": (True, True)}
    page.match_chains = {
        "css:.opt": (
            ("option:nth-child(4)", "select:nth-child(2)"),
            ("option:nth-child(9)", "select:nth-child(2)"),
        ),
        "label:Поле": (
            ("input:nth-child(3)", "form:nth-child(1)"),
            ("input:nth-child(8)", "form:nth-child(1)"),
        ),
    }
    session = await _confirmed_session(page)

    await session.enter_text(
        Target(TargetKind.LABEL, "Поле"), "текст", 5000, hint="form > input:nth-child(3)"
    )
    await session.select_option(
        Target(TargetKind.CSS, ".opt"), "opt2", 5000, hint="select > option:nth-child(4)"
    )

    assert page.actions == [
        ("fill", "label:Поле[0]", "текст", 5000.0),
        ("select_option", "css:.opt[0]", "opt2", 5000.0),
    ]


# ------- родокандидатная лестница fallback (follow-up V-4)

#: Клоны css-цели навигации (прецедент шага 14 прогона №20): записанный якорь
#: содержит звено div:nth-child(14), которого в перестроенном DOM больше нет —
#: структурный матчинг не различает клоны.
_CSS_TARGET_V4 = Target(TargetKind.CSS, ".dh-nav__title")


async def test_css_candidate_anchor_tie_keeps_strict_path() -> None:
    """Матрица V-4 «css-кандидат, все видимы, ничья»: равные максимальные
    глубины у клонов css-цели — победителя нет, nth(0)-fallback НЕ назначается
    (клоны css-цели взаимозаменяемыми не бывают): грань возвращается дословно,
    perform ловит strict mode violation → StrictAmbiguity — перебор продолжит
    следующий (текстовый и семантически верный) кандидат (демотация 2.8),
    ровно поведение №18 на шаге 14."""

    page = FakePortalPage()
    page.multi_counts = {"css:.dh-nav__title": 2}
    page.match_visibility = {"css:.dh-nav__title": (True, True)}
    page.match_chains = {
        "css:.dh-nav__title": (("a:nth-child(23)", "nav:nth-child(2)"),) * 2
    }
    page.error_messages = {
        "css:.dh-nav__title": "strict mode violation: locator resolved to 2 elements"
    }
    session = await _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        await session.click(_CSS_TARGET_V4, 5000, hint=_ANCHOR_V3)
    assert page.actions == []


async def test_css_candidate_without_anchor_keeps_strict_path() -> None:
    """Матрица V-4 «css-кандидат, все видимы, якоря нет» (hint=None): единое
    правило для всех причин отсутствия победителя — слепой nth(0) css-цели
    запрещён, грань дословно прежняя, strict-отказ типизируется и перебор
    продолжается штатно."""

    page = FakePortalPage()
    page.multi_counts = {"css:.opt": 2}
    page.match_visibility = {"css:.opt": (True, True)}
    page.error_messages = {
        "css:.opt": "strict mode violation: locator resolved to 2 elements"
    }
    session = await _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        await session.click(Target(TargetKind.CSS, ".opt"), 5000)  # hint=None
    assert page.actions == []


async def test_css_candidate_structural_winner_still_executes() -> None:
    """Матрица V-4 «css-кандидат, все видимы, якорь различил»: здоровая ветка
    структурного уточнения не затронута ни для какого kind (шаг 13 прогона №20
    живьём) — клик исполняется над клоном-победителем немедленно."""

    page = FakePortalPage()
    page.multi_counts = {"css:.dh-nav__title": 2}
    page.match_visibility = {"css:.dh-nav__title": (True, True)}
    page.match_chains = {
        "css:.dh-nav__title": (
            ("a:nth-child(23)", "nav:nth-child(2)"),
            ("span:nth-child(5)", "footer:nth-child(3)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(_CSS_TARGET_V4, 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "css:.dh-nav__title[0]", "", 5000.0)]


async def test_label_candidate_without_winner_uses_strict_path() -> None:
    """Label без структурного победителя не выбирает произвольный первый клон:
    StrictAmbiguity позволяет replayer перейти к записанной css-цели."""

    page = FakePortalPage()
    page.multi_counts = {"label:Поле": 2}
    page.match_visibility = {"label:Поле": (True, True)}
    page.match_chains = {
        "label:Поле": (("input:nth-child(3)", "form:nth-child(1)"),) * 2
    }
    page.error_messages["label:Поле"] = "strict mode violation: two labels"
    session = await _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        await session.click(Target(TargetKind.LABEL, "Поле"), 5000, hint="form > input:nth-child(3)")

    assert page.actions == []


# ------- семантическая сверка структурного победителя с записанным текстом
# (регрессия меню ДЗО 2026-12-03): css-класс общий для всех строк меню,
# позиционный якорь указал на соседнюю строку — тихий клик мимо уходит в
# чужую организацию. Победитель css-кандидата с чужим текстом отбрасывается,
# перебор продолжается; text-ожидания идут из targets[] шага (replayer).

#: Ожидание шага 9 сценария menu-for-each-dzo — полная запись текста строки.
_MENU_ROW_TEXT = "МинскинтеркапсБелоруссиябанк СахамедпромРеспублика"


async def test_css_winner_with_foreign_text_rejected_to_strict_path() -> None:
    """Структурный победитель css-цели называет чужой текст — победитель
    отброшен, грань дословно прежняя (strict path → StrictAmbiguity, кликов
    нет): перебор дойдёт до записанного text-кандидата, тихий клик мимо
    невозможен."""

    page = FakePortalPage()
    page.multi_counts = {"css:.arch-switcher-menu__name": 2}
    page.match_visibility = {"css:.arch-switcher-menu__name": (True, True)}
    page.match_chains = {
        "css:.arch-switcher-menu__name": (
            ("span:nth-child(1)", "button:nth-child(8)"),  # глубина 2
            # глубина 3 — строгий argmax-победитель
            ("span:nth-child(1)", "button:nth-child(8)", "div:nth-child(4)"),
        )
    }
    page.face_texts = {
        "css:.arch-switcher-menu__name[0]": _MENU_ROW_TEXT,
        "css:.arch-switcher-menu__name[1]": "Чужая организация",
    }
    page.error_messages = {
        "css:.arch-switcher-menu__name": "strict mode violation: 2 rows"
    }
    session = await _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        await session.click(
            Target(TargetKind.CSS, ".arch-switcher-menu__name"),
            5000,
            hint="body > div:nth-child(4) > button:nth-child(8) > span:nth-child(1)",
            expect_texts=(_MENU_ROW_TEXT,),
        )

    assert page.actions == []


async def test_css_winner_with_expected_text_executes() -> None:
    """Текст структурного победителя согласован с записанным шагом (вложение
    любой стороны) — здоровая ветка не затронута: клик над победителем."""

    page = FakePortalPage()
    page.multi_counts = {"css:.arch-switcher-menu__name": 2}
    page.match_visibility = {"css:.arch-switcher-menu__name": (True, True)}
    page.match_chains = {
        "css:.arch-switcher-menu__name": (
            ("span:nth-child(1)", "button:nth-child(8)"),  # глубина 2
            # глубина 3 — строгий argmax-победитель
            ("span:nth-child(1)", "button:nth-child(8)", "div:nth-child(4)"),
        )
    }
    page.face_texts = {
        "css:.arch-switcher-menu__name[0]": "Соседняя организация",
        # Нормализация: лишние пробелы и регистр не мешают согласованию.
        "css:.arch-switcher-menu__name[1]": f"  {' '.join(_MENU_ROW_TEXT.upper().split())} ",
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.CSS, ".arch-switcher-menu__name"),
        5000,
        hint="body > div:nth-child(4) > button:nth-child(8) > span:nth-child(1)",
        expect_texts=(_MENU_ROW_TEXT,),
    )

    assert page.actions == [
        ("click", "css:.arch-switcher-menu__name[1]", "", 5000.0)
    ]


async def test_css_winner_without_expect_texts_unchanged() -> None:
    """Вызовы без ожиданий (прежние сценарии, hover/ввод) — сверка не запускается
    вовсе, победитель исполняется как прежде (страховка не даёт новых отказов)."""

    page = FakePortalPage()
    page.multi_counts = {"css:.arch-switcher-menu__name": 2}
    page.match_visibility = {"css:.arch-switcher-menu__name": (True, True)}
    page.match_chains = {
        "css:.arch-switcher-menu__name": (
            ("span:nth-child(1)", "button:nth-child(8)"),  # глубина 2
            # глубина 3 — строгий argmax-победитель
            ("span:nth-child(1)", "button:nth-child(8)", "div:nth-child(4)"),
        )
    }
    page.face_texts = {"css:.arch-switcher-menu__name[1]": "Чужая организация"}
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.CSS, ".arch-switcher-menu__name"),
        5000,
        hint="body > div:nth-child(4) > button:nth-child(8) > span:nth-child(1)",
    )

    assert page.actions == [("click", "css:.arch-switcher-menu__name[1]", "", 5000.0)]


async def test_semantic_kind_winner_ignores_text_conflict() -> None:
    """Сверка действует только на structural-кандидатов css-вида: семантическому
    (text) победителю конфликт не приписывается — текстовые дубли
    взаимозаменяемы, узкое правило nth(0) остаётся прежним."""

    page = FakePortalPage()
    page.multi_counts = {"text:банк": 2}
    page.match_visibility = {"text:банк": (True, True)}
    page.match_chains = {
        "text:банк": (
            ("span:nth-child(8)", "div:nth-child(4)"),
            ("span:nth-child(8)", "div:nth-child(4)"),
        )
    }
    page.face_texts = {"text:банк[0]": "совсем не банк"}
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "банк"), 5000, expect_texts=("совсем другой банк",)
    )

    assert page.actions == [("click", "text:банк[0]", "", 5000.0)]


async def test_css_winner_unreadable_text_keeps_structural_choice() -> None:
    """Отказ чтения текста победителя — конфликта нет (страховка best-effort):
    структурный выбор исполняется, новых отказов сверка не даёт."""

    page = FakePortalPage()
    page.multi_counts = {"css:.row": 2}
    page.match_visibility = {"css:.row": (True, True)}
    page.match_chains = {
        "css:.row": (
            ("span:nth-child(1)", "button:nth-child(8)"),
            ("span:nth-child(1)", "button:nth-child(8)", "div:nth-child(4)"),
        )
    }
    # face_texts пуст — evaluate(fbg-face-text) отвечает None («не читается»).
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.CSS, ".row"),
        5000,
        hint="body > div:nth-child(4) > button:nth-child(8) > span:nth-child(1)",
        expect_texts=(_MENU_ROW_TEXT,),
    )

    assert page.actions == [("click", "css:.row[1]", "", 5000.0)]


async def test_css_winner_partial_match_text_accepted() -> None:
    """Совпадение подстрокой в любую сторону — согласовано: у части конкатената
    (D-1(4)) как text-цели шага достаточно вхождения в полный innerText."""

    page = FakePortalPage()
    page.multi_counts = {"css:.arch-switcher-menu__name": 2}
    page.match_visibility = {"css:.arch-switcher-menu__name": (True, True)}
    page.match_chains = {
        "css:.arch-switcher-menu__name": (
            ("span:nth-child(1)", "button:nth-child(8)"),  # глубина 2
            # глубина 3 — строгий argmax-победитель
            ("span:nth-child(1)", "button:nth-child(8)", "div:nth-child(4)"),
        )
    }
    page.face_texts = {
        "css:.arch-switcher-menu__name[0]": "Другой банк",
        "css:.arch-switcher-menu__name[1]": f"ББ {_MENU_ROW_TEXT}",
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.CSS, ".arch-switcher-menu__name"),
        5000,
        hint="body > div:nth-child(4) > button:nth-child(8) > span:nth-child(1)",
        expect_texts=("минскинтеркапс",),  # часть записанного текста
    )

    assert page.actions == [("click", "css:.arch-switcher-menu__name[1]", "", 5000.0)]


async def test_container_label_target_is_skipped_before_action() -> None:
    """Контейнерная aria-label (nav «Меню») не исполняется (HITL IFT
    2026-11-25): метка описывает область, а не кликнутый узел — клик по
    центру контейнера уводит состояние страницы от записи, и записанный
    сценарий срывается на следующем пункте меню. Кандидат отвергается
    TargetNotFound и уступает перебору следующий targets[] (css/путь)."""

    page = FakePortalPage()
    page.container_label_descriptions = frozenset({"label:Меню"})
    session = await _confirmed_session(page)

    with pytest.raises(TargetNotFound):
        await session.click(Target(TargetKind.LABEL, "Меню"), 5000)

    assert page.actions == []


async def test_control_label_target_is_clicked_as_before() -> None:
    """Метка управляющего узла (кнопка/поле) контейнером не считается:
    проверка label-цели действие не отменяет — прежний путь дословно."""

    page = FakePortalPage()
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.LABEL, "Добавить"), 5000)

    assert page.actions == [("click", "label:Добавить", "", 5000.0)]


async def test_double_click_uses_native_dblclick_dispatch() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)

    await session.double_click(_BTN, 5000)

    assert page.actions == [("double_click", "css:#btn", "", 5000.0)]


@pytest.mark.parametrize(
    ("accept", "value", "expected_accepts", "expected_dismisses"),
    [(True, "", [""], 0), (True, "ответ", ["ответ"], 0), (False, None, [], 1)],
)
async def test_replay_dialog_applies_only_armed_response(
    accept: bool,
    value: str | None,
    expected_accepts: list[str | None],
    expected_dismisses: int,
) -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    await session.arm_dialog(accept, value)

    dialog = await page.simulate_dialog("prompt", message="не попадает в ошибки")
    await session.consume_dialog_response(5000)

    assert dialog.accept_calls == expected_accepts
    assert dialog.dismiss_calls == expected_dismisses


async def test_replay_missing_dialog_fails_without_choosing_response() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    await session.arm_dialog(False, None)

    with pytest.raises(ActionFailed, match="не открылся"):
        await session.consume_dialog_response(1)

    later = await page.simulate_dialog("confirm")
    assert later.accept_calls == [] and later.dismiss_calls == 0


async def test_replay_unexpected_dialog_fails_without_dismissing_or_logging_message() -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)

    dialog = await page.simulate_dialog("confirm", message="секретный текст диалога")
    with pytest.raises(ActionFailed) as err:
        await session.click(_BTN, 5000)

    assert dialog.accept_calls == [] and dialog.dismiss_calls == 0
    assert "неожиданный" in str(err.value)
    assert "секретный текст диалога" not in str(err.value)


async def test_replay_dialog_accept_failure_closes_page_to_unblock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    await session.arm_dialog(True, None)
    dialog = FakeDialog("confirm")

    async def fail_accept(prompt_text: str | None = None) -> None:
        raise RuntimeError("accept failed")

    monkeypatch.setattr(dialog, "accept", fail_accept)
    await page._emit_page_event("dialog", dialog)
    with pytest.raises(ActionFailed, match="не удалось применить"):
        await session.consume_dialog_response(5000)

    assert page.closed is True


async def test_replay_dialog_waits_for_asynchronous_open_within_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = FakePortalPage()
    session = await _confirmed_session(page)
    await session.arm_dialog(True, "поздний ответ")
    original_evaluate = page.evaluate
    polls = 0

    async def open_on_second_poll(script: str, arg: object = None) -> object:
        nonlocal polls
        if script == "() => 0":
            polls += 1
            if polls == 2:
                await page.simulate_dialog("prompt")
        return await original_evaluate(script, arg)

    monkeypatch.setattr(page, "evaluate", open_on_second_poll)

    await session.consume_dialog_response(1000)

    assert polls == 2
    assert page.actions == []


async def test_enter_text_alternates_before_and_after_values() -> None:
    page = FakePortalPage()
    page.field_values["css:#cell"] = "4"
    session = await _confirmed_session(page)
    target = Target(TargetKind.CSS, "#cell")

    await session.enter_text(target, "6", 5000, before_value="4")
    await session.enter_text(target, "6", 5000, before_value="4")
    page.field_values["css:#cell"] = "9"
    await session.enter_text(target, "6", 5000, before_value="4")

    assert [action[:3] for action in page.actions] == [
        ("fill", "css:#cell", "6"),
        ("fill", "css:#cell", "4"),
        ("fill", "css:#cell", "6"),
    ]


async def test_hidden_choice_input_uses_visible_associated_label() -> None:
    page = FakePortalPage()
    page.hidden_choices["css:input.radio"] = {"for_id": "vanilla", "nested": False}
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.CSS, "input.radio"), 5000)

    assert page.actions == [
        ("click", 'css:label[for="vanilla"]', "", 5000.0)
    ]


async def test_container_label_with_choice_uses_visible_option_text() -> None:
    page = FakePortalPage()
    page.container_label_descriptions = frozenset({"label:ванильное"})
    page.choice_containers = {"label:ванильное"}
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.LABEL, "ванильное"), 5000)

    assert page.actions == [("click", "text:ванильное", "", 5000.0)]


async def test_semantic_timeout_retries_other_visible_matches() -> None:
    page = FakePortalPage()
    page.multi_counts = {"text:ванильное": 3}
    page.timeout_descriptions = frozenset({"text:ванильное[0]"})
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "ванильное"), 1000)

    assert page.actions == [("click", "text:ванильное[1]", "", 500.0)]
    assert [attempt[3] for attempt in page.action_attempts] == [1000.0, 500.0, 500.0]


async def test_double_click_retargets_textarea_covered_by_editable_cell() -> None:
    page = FakePortalPage()
    page.editable_covers = {"css:textarea.text-area"}
    session = await _confirmed_session(page)

    await session.double_click(Target(TargetKind.CSS, "textarea.text-area"), 5000)

    assert page.actions == [
        (
            "double_click",
            "css:textarea.text-area xpath=ancestor::*[contains(concat(' ', "
            "normalize-space(@class), ' '), ' cell_editable ')][1]",
            "",
            5000.0,
        )
    ]


async def test_hover_scrolls_target_covered_by_sticky_panel_before_operation() -> None:
    """Липкая панель портала накрывает центр цели (прогон #5, тикет 2.26):
    зонд fbg-scroll-if-covered центрирует цель в вьюпорте до операции, после
    чего операция исполняется прежним путём — hit-target больше не встречает
    чужой cover."""

    page = FakePortalPage()
    page.scroll_covers = {"css:textarea.text-area"}
    session = await _confirmed_session(page)

    await session.hover(Target(TargetKind.CSS, "textarea.text-area"), 5000)

    assert page.scroll_probes == [("css:textarea.text-area", _CHAIN_EVAL_TIMEOUT_MS)]
    assert [action[0] for action in page.actions] == ["hover"]


async def test_hover_covered_center_skips_without_waiting() -> None:
    """Центр цели закрыт чужим элементом и прокрутка его не освободила:
    наведение не ждёт таймаут hit-target, а сразу отдаёт TargetNotFound —
    перебор кандидатов и best-effort пропуск hover идут без ожидания."""

    page = FakePortalPage()
    page.center_covers = {"css:label.wrapper"}
    session = await _confirmed_session(page)

    with pytest.raises(TargetNotFound):
        await session.hover(Target(TargetKind.CSS, "label.wrapper"), 5000)

    assert page.actions == []
    assert page.scroll_probes == [("css:label.wrapper", _CHAIN_EVAL_TIMEOUT_MS)]


async def test_scroll_cover_probe_mechanics_failure_is_tolerated() -> None:
    """Отказ механики зонда (evaluate падает) и грань без evaluate — False, не
    SessionError: операция идёт прежним путём, реальную непоправимость закрытия
    вскроет перебор кандидатов; True — только явный ответ «прокручено»."""

    class BrokenFace:
        async def evaluate(
            self, script: str, arg: object = None, *, timeout: float | None = None
        ) -> object:
            raise RuntimeError("имитация отказа браузера при зонде прокрутки")

    class CoveredFace:
        async def evaluate(
            self, script: str, arg: object = None, *, timeout: float | None = None
        ) -> object:
            return True

    class BareFace:
        """Грань без evaluate (подмены тестов прежней сигнатуры)."""

    assert await _scroll_if_covered(cast("ElementFace", BrokenFace())) is False
    assert await _scroll_if_covered(cast("ElementFace", CoveredFace())) is True
    assert await _scroll_if_covered(cast("ElementFace", BareFace())) is False


async def test_choice_text_prefers_clone_outside_main() -> None:
    """Прогон #6 (тикет 2.26): среди видимых совпадений choice-текста приоритет
    у клона вне main (popup-слой): чипы чужих ячеек таблицы стоят в DOM раньше
    оверлея, и «первое видимое» попадало в них даже при открытом списке
    целевой ячейки — клик тихо исполнялся над другой строкой."""

    page = FakePortalPage()
    page.multi_counts = {"text:Зеленый": 2}
    page.match_chains = {
        "text:Зеленый": (
            ("button", "div:nth-child(1)", "main", "div:nth-child(3)"),
            ("label", "div:nth-child(9)", "div:nth-child(4)"),
        )
    }
    session = await _confirmed_session(page)

    await session.click(Target(TargetKind.TEXT, "Зеленый"), 5000, choice=True)

    assert page.actions == [("click", "text:Зеленый[1]", "", 5000.0)]


async def test_choice_scoping_skips_anchor_through_main() -> None:
    """Прогон #7: hint клика по опции мог наследовать якорь ячейки (цепь
    сквозь main) — дизамбигуация «записанного popup» по такому якорю выбирала
    клон таблицы (чип чужой строки) вместо опции popup; якорь сквозь main
    уступает место приоритету клона вне main."""

    page = FakePortalPage()
    page.multi_counts = {"text:Зеленый": 2}
    page.match_chains = {
        "text:Зеленый": (("label", "div", "main"), ("label",))
    }
    session = await _confirmed_session(page)

    await session.click(
        Target(TargetKind.TEXT, "Зеленый"), 5000, choice=True, hint="main > div"
    )

    assert page.actions == [("click", "text:Зеленый[1]", "", 5000.0)]


# ------- зонд записываемого документа для журнала пустого сегмента записи


async def test_record_diagnostics_reads_document_snapshot() -> None:
    """Зонд пустого сегмента читает снимок документа одним evaluate и отдаёт
    строку журнала: адрес, готовность, биндинг доставки, установившийся
    record-скрипт, верхний фрейм, iframe и объём отрисованного тела. По этой
    строке причина «фактов 0» устанавливается без повторного живого прогона
    (журнал записи 2026-12-21: 339 с, ноль фактов, причина не установлена)."""

    page = FakePortalPage()
    page.record_diagnostics_value = {
        "href": "https://portal.example/registry?domain=Euroday",
        "ready": "complete",
        "title": "Реестр",
        "binding": "function",
        "installed": True,
        "top": True,
        "iframes": 0,
        "body_chars": 48210,
    }
    session = await _confirmed_session(page)

    line = await session.record_diagnostics()

    assert line == (
        "адрес https://portal.example/registry?domain=Euroday; готовность complete; "
        "заголовок Реестр; биндинг доставки function; record-скрипт установлен да; "
        "верхний фрейм да; iframe 0; символов в теле 48210"
    )


async def test_record_diagnostics_tolerates_partial_snapshot() -> None:
    """Частичный снимок не роняет строку журнала: отсутствующие поля — «нет
    данных», прочитанное отдаётся как есть (страница могла ответить не всем)."""

    page = FakePortalPage()
    page.record_diagnostics_value = {
        "href": "https://portal.example/x",
        "binding": "undefined",
    }
    session = await _confirmed_session(page)

    line = await session.record_diagnostics()

    assert "адрес https://portal.example/x" in line
    assert "биндинг доставки undefined" in line
    assert line.count("нет данных") == 6


async def test_record_diagnostics_reports_read_failure() -> None:
    """Отказ чтения зонда — SessionError с текстом страницы: аксессор отказ не
    глушит (права рвать сессию записи у него нет), глушит потребитель — cli."""

    page = FakePortalPage()
    page.record_diagnostics_error = "execution context was destroyed"
    session = await _confirmed_session(page)

    with pytest.raises(
        SessionError, match="диагностика записываемого документа не прочитана"
    ):
        await session.record_diagnostics()


async def test_record_diagnostics_rejects_non_object() -> None:
    """Страница вернула не объект (снимка нет вовсе) — отказ чтения, а не
    строка журнала из пустых полей: молчаливая пустота диагностики не годится."""

    session = await _confirmed_session(FakePortalPage())

    with pytest.raises(SessionError, match="вернула не объект"):
        await session.record_diagnostics()


def test_diagnostics_probe_names_match_record_source() -> None:
    """Зонд читает те же имена, что ставит record-скрипт: имя биндинга доставки
    и флаг установившегося скрипта берутся из констант platform.injection.
    Расхождение имён было бы тихим — зонд всегда отвечал бы «биндинга нет» и
    водил бы проверку по ложному следу."""

    source = source_for(InjectionMode.RECORD)
    probe = record_diagnostics_script()

    assert "__FBG_INSTALLED_FLAG__" not in source  # маркер подставлен
    assert f"window.{RECORD_INSTALLED_FLAG}" in source
    assert f"window.{RECORD_INSTALLED_FLAG}" in probe
    assert f"window.{RECORD_BINDING_NAME}" in probe
