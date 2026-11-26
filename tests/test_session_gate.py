"""Гейт сессии и стейт-машина opened → login_confirmed (AD-3) на fake-странице."""

from __future__ import annotations

import json
import time
from typing import cast
from unittest.mock import Mock

import pytest
from playwright.sync_api import Browser

from fbg.models.enums import WaitStrategy
from fbg.models.scenario import Target, TargetKind, Viewport
from fbg.platform.injection import (
    RECORD_BINDING_NAME,
    SPA_BINDING_NAME,
    ActionInjection,
    InjectionMode,
    source_for,
)
from fbg.platform.session import (
    ActionFailed,
    BrowserSession,
    NavigationFailed,
    SessionError,
    SessionState,
    StrictAmbiguity,
    TargetNotFound,
    _new_context,
)

from .conftest import FakeKeyboard, FakeLocator, FakeMouse, FakePortalPage

PORTAL_URL = "http://localhost:9090"

_BTN = Target(TargetKind.CSS, "#btn")


def _confirmed_session(page: FakePortalPage) -> BrowserSession:
    session = BrowserSession(PORTAL_URL, page=page)
    session.open()
    session.confirm_login()
    return session


def _confirmed_observe_session(page: FakePortalPage) -> BrowserSession:
    session = BrowserSession(PORTAL_URL, page=page)
    session.open(injection_mode=InjectionMode.OBSERVE)
    session.confirm_login()
    return session


def test_gate_blocks_navigation_before_login() -> None:
    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    session.open()
    with pytest.raises(SessionError):
        session.goto("http://localhost:9090/main", WaitStrategy.LOAD)
    # Браузерных действий прогона нет: сессия совершила только открытие портала.
    assert page.visited == [("http://localhost:9090", "load")]


def test_confirm_login_requires_opened_state() -> None:
    session = BrowserSession(PORTAL_URL, page=FakePortalPage())
    with pytest.raises(SessionError):
        session.confirm_login()


def test_double_open_rejected() -> None:
    session = BrowserSession(PORTAL_URL, page=FakePortalPage())
    session.open()
    with pytest.raises(SessionError):
        session.open()


def test_full_flow_allows_navigation_after_confirmation() -> None:
    page = FakePortalPage()
    session = _confirmed_session(page)
    assert session.state is SessionState.LOGIN_CONFIRMED
    session.goto("http://localhost:9090/main", WaitStrategy.NETWORK_IDLE)
    assert page.visited == [
        ("http://localhost:9090", "load"),
        ("http://localhost:9090/main", "networkidle"),
    ]


def test_portal_url_trailing_slash_normalized() -> None:
    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL + "/", page=page)
    session.open()
    assert page.visited[-1][0] == PORTAL_URL


def test_open_mounts_injection_in_off_mode() -> None:
    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    session.open()
    assert page.init_scripts == [source_for(InjectionMode.OFF)]
    assert page.bindings == []  # off: биндинг не регистрируется (AD-4)


def test_open_in_observe_mode_registers_binding() -> None:
    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    session.open(injection_mode=InjectionMode.OBSERVE)
    assert page.bindings == [SPA_BINDING_NAME]
    assert page.init_scripts == [source_for(InjectionMode.OBSERVE)]


def test_retry_after_failed_open_mounts_script_once() -> None:
    page = FakePortalPage()
    page.fail_urls = (PORTAL_URL,)
    session = BrowserSession(PORTAL_URL, page=page)
    with pytest.raises(SessionError):
        session.open()
    page.fail_urls = ()
    session.open()
    assert len(page.init_scripts) == 1
    assert page.bindings == []


def test_off_script_neither_buffers_nor_calls_binding() -> None:
    script = source_for(InjectionMode.OFF)
    assert "addEventListener" not in script
    assert "addBinding" not in script
    assert "buffer" not in script.lower()


def test_set_mode_locked_after_mount() -> None:
    controller = ActionInjection()
    controller.mount(FakePortalPage())
    with pytest.raises(RuntimeError):
        controller.set_mode(InjectionMode.RECORD)


# ------------------------------------------------------------- запись (AD-4, пуля)


def _confirmed_record_session(page: FakePortalPage) -> BrowserSession:
    session = BrowserSession(PORTAL_URL, page=page)
    session.open(injection_mode=InjectionMode.RECORD)
    session.confirm_login()
    return session


def test_open_in_record_mode_registers_both_bindings() -> None:
    """Монтаж record: биндинг событий записи и биндинг SPA-переходов, скрипт
    record — до первого документа (AD-4)."""

    page = FakePortalPage()
    BrowserSession(PORTAL_URL, page=page).open(injection_mode=InjectionMode.RECORD)
    assert page.bindings == [RECORD_BINDING_NAME, SPA_BINDING_NAME]
    assert page.init_scripts == [source_for(InjectionMode.RECORD)]


def test_record_facts_accumulate_and_drain_in_order() -> None:
    """Поток фактов записи: события пачек и SPA-маркеры вперемешку, порядок
    прибытия сохранён; чтение обнуляет накопитель (AD-4)."""

    page = FakePortalPage()
    session = _confirmed_record_session(page)
    page.simulate_record_batch(
        json.dumps([{"type": "click", "epoch": 1, "text": "Раз"}])
    )
    page.simulate_spa_transition()  # факт перехода — SPA-маркер в потоке записи
    page.simulate_record_batch('[{"type": "epoch_end", "epoch": 2}]')
    facts = session.consume_record_facts()
    assert [fact["type"] for fact in facts] == ["click", "spa", "epoch_end"]
    assert session.consume_record_facts() == ()


@pytest.mark.parametrize(
    ("message", "expected_attempts"),
    [
        ("backend broken", 1),
        ("Page.evaluate: Execution context was destroyed during navigation", 5),
    ],
)
def test_record_barrier_retry_is_specific_bounded_and_preserves_facts(
    monkeypatch: pytest.MonkeyPatch, message: str, expected_attempts: int
) -> None:
    page = FakePortalPage()
    session = _confirmed_record_session(page)
    page.simulate_record_batch('[{"type": "click"}]')
    original_evaluate = page.evaluate
    attempts = 0
    sleeps: list[float] = []

    def fail_evaluate(script: str, arg: object = None) -> object:
        nonlocal attempts
        attempts += 1
        raise RuntimeError(message)

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(page, "evaluate", fail_evaluate)
    monkeypatch.setattr("fbg.platform.session.time.sleep", fake_sleep)
    with pytest.raises(SessionError, match="синхронизация доставки биндинга"):
        session.consume_record_facts()

    assert attempts == expected_attempts
    assert sleeps == [0.05] * (expected_attempts - 1)
    monkeypatch.setattr(page, "evaluate", original_evaluate)
    assert session.consume_record_facts() == ({"type": "click"},)


def test_record_facts_accumulate_only_in_record_mode() -> None:
    """Off ничего не слушает: биндинг записи не зарегистрирован, накопитель пуст;
    observe тоже не наполняет поток записи."""

    page = FakePortalPage()
    session = _confirmed_session(page)
    page.simulate_record_batch("[]")  # биндинга нет — вызов никуда не уходит
    assert page.bindings == []
    assert session.consume_record_facts() == ()
    observe_page = FakePortalPage()
    observe_session = _confirmed_observe_session(observe_page)
    observe_page.simulate_record_batch(json.dumps([{"type": "click"}]))  # нет приёмника
    assert observe_session.consume_record_facts() == ()
    # При этом наблюдение переходов в observe работает как прежде (AD-5).
    observe_page.simulate_spa_transition()
    assert observe_session.consume_transitions() == 1


def test_malformed_record_batch_is_session_error() -> None:
    """Порченая пачка — SessionError: тишина маскировала бы потерю действий."""

    page = FakePortalPage()
    session = _confirmed_record_session(page)
    with pytest.raises(SessionError, match="пачка"):
        page.simulate_record_batch("{not json")
    with pytest.raises(SessionError, match="массивом"):
        page.simulate_record_batch('{"type": "click"}')
    with pytest.raises(SessionError, match="объектом"):
        page.simulate_record_batch("[42]")
    # Накопитель не тронут отказавшими пачками.
    assert session.consume_record_facts() == ()


def test_record_operations_blocked_before_login() -> None:
    """Операции записи — за тем же гейтом входа, что и операции прогона (AD-3)."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    session.open(injection_mode=InjectionMode.RECORD)
    with pytest.raises(SessionError):
        session.consume_record_facts()
    with pytest.raises(SessionError):
        session.current_path()
    assert page.evaluations == []


def test_current_path_returns_page_pathname() -> None:
    """Аксессор cli: путь текущего документа без хоста (start_path момента start)."""

    page = FakePortalPage()
    page.location_path = "/crm/dashboard"
    session = _confirmed_session(page)
    assert session.current_path() == "/crm/dashboard"


def test_navigation_failure_wrapped_into_domain_error() -> None:
    page = FakePortalPage()
    page.fail_urls = ("http://localhost:9090/broken",)
    session = _confirmed_session(page)
    with pytest.raises(NavigationFailed):
        session.goto("http://localhost:9090/broken", WaitStrategy.LOAD)


def test_close_makes_run_operations_unavailable() -> None:
    session = _confirmed_session(FakePortalPage())
    session.close()
    with pytest.raises(SessionError):
        session.goto("http://localhost:9090/main", WaitStrategy.LOAD)


def test_close_is_idempotent() -> None:
    session = _confirmed_session(FakePortalPage())
    session.close()
    session.close()


def test_action_operations_blocked_before_login() -> None:
    """Все операции прогона, включая действия над элементами и наблюдение
    переходов, отклоняются гейтом (AD-3)."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    session.open()
    with pytest.raises(SessionError):
        session.click(_BTN, 5000)
    with pytest.raises(SessionError):
        session.hover(_BTN, 5000)
    with pytest.raises(SessionError):
        session.enter_text(_BTN, "текст", 5000)
    with pytest.raises(SessionError):
        session.select_option(_BTN, "opt", 5000)
    with pytest.raises(SessionError):
        session.press_key("Enter")
    with pytest.raises(SessionError):
        session.scroll_to(0, 100)
    with pytest.raises(SessionError):
        session.drag(10, 20, 30, 40)
    with pytest.raises(SessionError):
        session.consume_transitions()
    with pytest.raises(SessionError):
        session.settle(WaitStrategy.LOAD, 5000)
    with pytest.raises(SessionError):
        session.wait_network_idle(500)
    # Браузерных действий прогона нет: только открытие портала.
    assert page.actions == []
    assert page.keys_pressed == []
    assert page.mouse_events == []
    assert page.evaluations == []


def test_kind_maps_to_locator_mechanism() -> None:
    """Маппинг kind → механизм поиска: css→locator, text→get_by_text и т.д. (AD-2)."""

    page = FakePortalPage()
    session = _confirmed_session(page)
    cases: list[tuple[Target, str]] = [
        (Target(TargetKind.CSS, "#btn"), "css:#btn"),
        (Target(TargetKind.TEXT, "Войти"), "text:Войти"),
        (Target(TargetKind.LABEL, "Логин"), "label:Логин"),
        (Target(TargetKind.PLACEHOLDER, "искать"), "placeholder:искать"),
        (Target(TargetKind.TEST_ID, "submit"), "test-id:submit"),
    ]
    for target, _description in cases:
        session.click(target, 5000)
    assert [action[1] for action in page.actions] == [description for _, description in cases]


def test_enter_text_and_select_option_record_values() -> None:
    page = FakePortalPage()
    session = _confirmed_session(page)
    session.enter_text(Target(TargetKind.LABEL, "Пароль"), "секрет-нет", 5000)
    session.select_option(Target(TargetKind.TEST_ID, "sel"), "opt2", 5000)
    assert page.actions == [
        ("fill", "label:Пароль", "секрет-нет", 5000.0),
        ("select_option", "test-id:sel", "opt2", 5000.0),
    ]


def test_page_level_actions_recorded() -> None:
    page = FakePortalPage()
    session = _confirmed_session(page)
    session.press_key("Enter")
    session.scroll_to(0, 600)
    session.drag(10, 20, 30, 40)
    assert page.keys_pressed == ["Enter"]
    assert page.evaluations == [("([x, y]) => window.scrollTo(x, y)", [0, 600])]
    assert [(name, x, y) for name, x, y in page.mouse_events] == [
        ("move", 10.0, 20.0),
        ("down", 0.0, 0.0),
        ("move", 30.0, 40.0),
        ("up", 0.0, 0.0),
    ]


def test_drag_translates_page_coords_to_viewport() -> None:
    """Схема v1 задаёт page-координаты; мышь Playwright ходит в viewport-координатах."""

    page = FakePortalPage()
    page.scroll_position = (100.0, 50.0)
    session = _confirmed_session(page)
    session.drag(300, 250, 450, 350)
    assert [(name, x, y) for name, x, y in page.mouse_events] == [
        ("move", 200.0, 200.0),
        ("down", 0.0, 0.0),
        ("move", 350.0, 300.0),
        ("up", 0.0, 0.0),
    ]


def test_target_timeout_maps_to_target_not_found() -> None:
    """Таймаут готовности цели → TargetNotFound (ядро перебирает следующий кандидат)."""

    page = FakePortalPage()
    page.timeout_descriptions = frozenset({"text:нет такого"})
    session = _confirmed_session(page)
    with pytest.raises(TargetNotFound):
        session.click(Target(TargetKind.TEXT, "нет такого"), 5000)


def test_non_timeout_element_action_failure_is_action_failed() -> None:
    """Не-таймаутный отказ элементной операции → ActionFailed (R8): подкласс
    SessionError, не маскируется под TargetNotFound."""

    page_fail = FakePortalPage()
    page_fail.error_descriptions = frozenset({"label:Поле"})
    session_fail = _confirmed_session(page_fail)
    with pytest.raises(ActionFailed) as err:
        session_fail.enter_text(Target(TargetKind.LABEL, "Поле"), "текст", 5000)
    assert isinstance(err.value, SessionError)
    assert not isinstance(err.value, TargetNotFound)
    assert "label:Поле" in str(err.value) or "Поле" in str(err.value)


def test_strict_mode_violation_message_maps_to_strict_ambiguity() -> None:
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
    session = _confirmed_session(page)
    with pytest.raises(StrictAmbiguity) as err:
        session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert isinstance(err.value, ActionFailed)
    assert isinstance(err.value, SessionError)
    assert not isinstance(err.value, TargetNotFound)
    assert "Кнопка" in str(err.value)


def test_press_key_failure_is_action_failed() -> None:
    """Отказ page-операции нажатия клавиши → ActionFailed (кандидат в срыв шага AD-8)."""

    class FailingKeyboardPage(FakePortalPage):
        @property
        def keyboard(self) -> FakeKeyboard:
            raise RuntimeError("имитация отказа клавиатуры")

    session = _confirmed_session(FailingKeyboardPage())
    with pytest.raises(ActionFailed) as err:
        session.press_key("Enter")
    assert isinstance(err.value, SessionError)
    assert "Enter" in str(err.value)


def test_scroll_to_failure_is_action_failed() -> None:
    """Отказ page-операции прокрутки → ActionFailed (кандидат в срыв шага AD-8)."""

    class FailingScrollPage(FakePortalPage):
        def evaluate(self, script: str, arg: object = None) -> object:
            if "window.scrollTo" in script:
                raise RuntimeError("имитация отказа прокрутки")
            return super().evaluate(script, arg)

    session = _confirmed_session(FailingScrollPage())
    with pytest.raises(ActionFailed):
        session.scroll_to(0, 600)


def test_drag_failure_is_action_failed() -> None:
    """Отказ page-операции переноса → ActionFailed (кандидат в срыв шага AD-8)."""

    class FailingMousePage(FakePortalPage):
        @property
        def mouse(self) -> FakeMouse:
            raise RuntimeError("имитация отказа мыши")

    session = _confirmed_session(FailingMousePage())
    with pytest.raises(ActionFailed):
        session.drag(10, 20, 30, 40)


def test_gate_error_is_plain_session_error_not_action_failed() -> None:
    """Гейт входа — инфраструктурный SessionError, не ActionFailed: разделение
    AD-3 (до подтверждения входа) и AD-8 (срыв исполнения прогона) сохранено."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    session.open()
    with pytest.raises(SessionError) as err:
        session.click(_BTN, 5000)
    assert not isinstance(err.value, ActionFailed)


def test_consume_transitions_reads_binding_facts_and_resets() -> None:
    """Факты переходов накапливаются биндингом; чтение возвращает и обнуляет (AD-5)."""

    page = FakePortalPage()
    session = _confirmed_observe_session(page)
    page.simulate_spa_transition()
    page.simulate_spa_transition()
    assert session.consume_transitions() == 2
    assert session.consume_transitions() == 0


def test_consume_in_off_mode_returns_zero_without_drain() -> None:
    """Off ничего не слушает: фактов нет, барьер доставки не выполняется."""

    page = FakePortalPage()
    session = _confirmed_session(page)
    assert page.bindings == []
    assert session.consume_transitions() == 0
    assert page.evaluations == []


def test_settle_waits_for_strategy_on_current_document() -> None:
    page = FakePortalPage()
    session = _confirmed_observe_session(page)
    session.settle(WaitStrategy.NETWORK_IDLE, 1500)
    assert page.load_waits == [("networkidle", 1500.0)]


def test_settle_failure_wrapped_into_navigation_failed() -> None:
    """Страница не достигла критерия за таймаут — NavigationFailed (кандидат
    в срыв шага AD-8); replayer переводит его в RunAborted «шаг N»."""

    page = FakePortalPage()
    page.fail_load_wait_states = frozenset({"networkidle"})
    session = _confirmed_observe_session(page)
    with pytest.raises(NavigationFailed):
        session.settle(WaitStrategy.NETWORK_IDLE, 1000)


def test_wait_network_idle_waits_networkidle_on_current_document() -> None:
    """Ожидание сетевого покоя (follow-up Q-1): критерий 'networkidle' применён
    к текущему документу без навигации; True — покой достигнут до капа."""

    page = FakePortalPage()
    session = _confirmed_observe_session(page)
    assert session.wait_network_idle(1500) is True
    assert page.load_waits == [("networkidle", 1500.0)]


def test_wait_network_idle_timeout_returns_false_not_failure() -> None:
    """Истечение капа — не отказ (follow-up Q-1): Playwright-таймаут глотается,
    False («покоя нет») — нормальный исход; NavigationFailed не поднимается."""

    page = FakePortalPage()
    page.timeout_load_wait_states = frozenset({"networkidle"})
    session = _confirmed_observe_session(page)
    assert session.wait_network_idle(900) is False
    assert page.load_waits == []


def test_wait_network_idle_other_failure_is_session_error() -> None:
    """Прочий отказ ожидания покоя (вне TimeoutError) — SessionError насквозь
    (AD-3): не глотается и не маскируется под NavigationFailed."""

    page = FakePortalPage()
    page.fail_load_wait_states = frozenset({"networkidle"})
    session = _confirmed_observe_session(page)
    with pytest.raises(SessionError):
        session.wait_network_idle(1000)


def test_binding_delivers_through_registered_receiver() -> None:
    """Сценарий observe от скрипта до приёмника: вызов страницы попадает в счётчик."""

    page = FakePortalPage()
    session = _confirmed_observe_session(page)
    page.simulate_spa_transition()
    assert session.consume_transitions() == 1
    # Барьер доставки observe выполняется один раз на чтение (холостая evaluate).
    assert ("() => 0", None) in page.evaluations


def test_goto_resets_stale_transition_facts() -> None:
    """Полный переход открывает новый документ: факты, накопленные вне шагов
    прогона (ручной вход, стартовый роутинг страницы), не переживают navigate —
    пост-шаговое наблюдение начинается с нуля, чужой переход не даёт ложного
    settle после первого непереходного шага (AD-5)."""

    page = FakePortalPage()
    session = _confirmed_observe_session(page)
    page.simulate_spa_transition()
    page.simulate_spa_transition()
    session.goto("http://localhost:9090/main", WaitStrategy.LOAD)
    assert session.consume_transitions() == 0


# ----------------------------------- аксессоры профиля окружения отчёта (AD-9)


def test_browser_version_unknown_until_real_browser_launched() -> None:
    """Подменная страница: настоящий браузер не запускался — версия «unknown»
    и до открытия, и после подтверждения входа (аксессор cli, AD-9)."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    assert session.browser_version() == "unknown"
    session.open()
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
def test_new_context_passes_https_verification_policy(ignore_https_errors: bool) -> None:
    browser = Mock()

    _new_context(
        cast(Browser, browser),
        Viewport(width=800, height=600),
        ignore_https_errors=ignore_https_errors,
    )

    browser.new_context.assert_called_once_with(
        viewport={"width": 800, "height": 600},
        ignore_https_errors=ignore_https_errors,
    )


# -------------------------------------- диагностические события записи (OQ-3, R8)


def test_record_mode_subscribes_diag_event_listeners() -> None:
    """Монтаж record подписывает сессию на события страницы: нативные диалоги и
    скачивания (уровень страницы), новые страницы (уровень контекста — вкладку
    может открыть и пользователь headed-окна); вне record слушателей нет."""

    record_page = FakePortalPage()
    BrowserSession(PORTAL_URL, page=record_page).open(injection_mode=InjectionMode.RECORD)
    assert list(record_page.event_handlers) == ["dialog", "download"]
    assert list(record_page.context.event_handlers) == ["page"]
    plain_page = FakePortalPage()
    BrowserSession(PORTAL_URL, page=plain_page).open()
    assert plain_page.event_handlers == {}
    assert plain_page.context.event_handlers == {}
    observe_page = FakePortalPage()
    BrowserSession(PORTAL_URL, page=observe_page).open(injection_mode=InjectionMode.OBSERVE)
    assert observe_page.event_handlers == {}
    assert observe_page.context.event_handlers == {}


def test_dialog_event_records_fact_and_dismisses() -> None:
    """Матрица «нативный диалог»: факт {type: dialog, method} без текста и
    значений в общем потоке записи; диалог закрыт dismiss — прежнее
    авто-поведение окна без записи сохранено."""

    page = FakePortalPage()
    session = _confirmed_record_session(page)
    dialog = page.simulate_dialog("confirm")
    assert dialog.dismiss_calls == 1
    assert session.consume_record_facts() == ({"type": "dialog", "method": "confirm"},)
    assert session.consume_record_facts() == ()


def test_download_event_records_fact_without_url() -> None:
    """Матрица «скачивание файла»: только строка-факт без URL (NFR-6); скачивание
    не блокируется и не отменяется — обработчик ничего, кроме факта, не делает."""

    page = FakePortalPage()
    session = _confirmed_record_session(page)
    page.simulate_download()
    assert session.consume_record_facts() == ({"type": "download"},)


def test_context_page_event_records_fact_and_closes_tab() -> None:
    """Матрица «вторая вкладка» (ссылка target=_blank или вкладка от пользователя
    headed-окна): факт {type: tab} без URL; лишняя вкладка закрыта немедленно —
    инвариант одной живой сессии (AD-3); сценарий записи не затронут."""

    page = FakePortalPage()
    session = _confirmed_record_session(page)
    new_page = page.simulate_context_page()
    assert new_page.closed is True
    assert session.consume_record_facts() == ({"type": "tab"},)


def test_diag_events_keep_stream_order_with_batches() -> None:
    """Диагностические факты append'ятся в общий поток фактов — порядок прибытия
    среди пачек биндинга и SPA-маркеров сохранён."""

    page = FakePortalPage()
    session = _confirmed_record_session(page)
    page.simulate_record_batch(json.dumps([{"type": "click", "epoch": 1, "text": "Раз"}]))
    page.simulate_dialog("prompt")
    page.simulate_download()
    page.simulate_spa_transition()
    page.simulate_context_page()
    facts = session.consume_record_facts()
    assert [fact.get("type") for fact in facts] == [
        "click",
        "dialog",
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

    def evaluate(self, script: str, arg: object = None) -> object:
        if "clientHeight" in script:  # скрипт раунда прокрутки зонда
            self.probe_rounds += 1
            if self.probe_rounds >= self._materialize_after_rounds:
                self.absent_descriptions = frozenset()  # цель материализовалась
            return self._moved_per_round
        return super().evaluate(script, arg)


def test_probe_materialize_true_when_target_appears_between_rounds() -> None:
    """Цель материализуется прокруткой контейнера: зонд исполняет раунды до
    появления цели и завершается True; пред-проверка до зонда — False, после —
    True (механика count() без ожидания)."""

    page = _MaterializingPage("ИИ-решения", materialize_after_rounds=3)
    session = _confirmed_session(page)
    targets = [Target(TargetKind.TEXT, "ИИ-решения")]

    assert session.targets_present(targets) is False
    assert session.probe_materialize(targets, 5000) is True
    assert page.probe_rounds == 3  # выход немедленно при появлении цели
    assert session.targets_present(targets) is True


def test_probe_materialize_false_at_deadline_when_target_never_appears() -> None:
    """Кап исчерпан, цель так и не появилась: зонд завершается False за
    ограниченное число раундов — дедлайн max_ms соблюдён, цикл конечен."""

    page = _MaterializingPage("Цель", materialize_after_rounds=10_000)
    session = _confirmed_session(page)

    started = time.monotonic()
    result = session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 400)
    elapsed_s = time.monotonic() - started

    assert result is False
    assert 0 < page.probe_rounds < 50  # раунды шли, но цикл остановлен капом
    assert elapsed_s < 5.0  # дедлайн — не бесконечное ожидание


def test_probe_materialize_immediate_false_without_scrollable_containers() -> None:
    """Прокручиваемых контейнеров нет (проход двигает ноль контейнеров): зонд
    завершается немедленно после первого прохода — дальнейшие раунды нечего
    двигать (матрица follow-up V-1)."""

    page = _MaterializingPage("Цель", materialize_after_rounds=1, moved_per_round=0)
    session = _confirmed_session(page)

    assert session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 5000) is False
    assert page.probe_rounds == 1


def test_probe_materialize_zero_cap_is_inert() -> None:
    """Кап 0 — зонд инертен: ни одного раунда прокрутки, немедленный False
    (защита механики; core вообще не вызывает зонд при выключенном капе)."""

    page = _MaterializingPage("Цель", materialize_after_rounds=1)
    session = _confirmed_session(page)

    assert session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 0) is False
    assert page.probe_rounds == 0


def test_probe_materialize_mechanics_failure_returns_false_not_raise() -> None:
    """Отказ механики зонда (evaluate недоступен) — False, не SessionError:
    зонд добавочный механизм, поведение перебора сохраняется; реальная поломка
    страницы вскроется последующим перебором кандидатов."""

    class BrokenProbePage(_MaterializingPage):
        def evaluate(self, script: str, arg: object = None) -> object:
            if "clientHeight" in script:
                raise RuntimeError("имитация отказа браузера при прокрутке")
            return super().evaluate(script, arg)

    page = BrokenProbePage("Цель", materialize_after_rounds=1)
    session = _confirmed_session(page)

    assert session.probe_materialize([Target(TargetKind.TEXT, "Цель")], 5000) is False


def test_targets_present_checks_each_target_without_waiting() -> None:
    """Пред-проверка присутствия: отсутствие одной цели не мешает обнаружить
    присутствие другой; отказ проверки трактуется как отсутствие (best-effort)."""

    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:нет такого"})
    session = _confirmed_session(page)
    targets = [
        Target(TargetKind.TEXT, "нет такого"),
        Target(TargetKind.CSS, "#btn"),
    ]

    assert session.targets_present(targets) is True  # css-цель жива
    assert session.targets_present([Target(TargetKind.TEXT, "нет такого")]) is False


# ------------------- дизамбигуация по видимости и аудит целей (follow-up V-2)


def test_click_disambiguates_to_single_visible_clone() -> None:
    """Матрица «клоны, один видим» (follow-up V-2): локатор резолвится в два
    элемента, видим только второй — клик исполняется над видимым сразу,
    без strict-violation и без таймаута (человек кликал видимый элемент)."""

    page = FakePortalPage()
    page.multi_counts = {"text:Кнопка": 2}
    page.match_visibility = {"text:Кнопка": (False, True)}
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)

    assert page.actions == [("click", "text:Кнопка[1]", "", 5000.0)]


def test_multiple_visible_clones_keep_strict_ambiguity() -> None:
    """Матрица «клоны, видимых >= 2» (follow-up V-2): дизамбигуация не вступает
    — прежний perform ловит strict mode violation и типизируется
    StrictAmbiguity, демотация 2.8 сохранена; ни один клон не исполняется."""

    page = FakePortalPage()
    page.multi_counts = {"text:Кнопка": 3}
    page.match_visibility = {"text:Кнопка": (True, False, True)}
    page.error_messages = {
        "text:Кнопка": "strict mode violation: locator resolved to 3 elements"
    }
    session = _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert page.actions == []


def test_all_invisible_clones_keep_undisambiguated_path() -> None:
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
    session = _confirmed_session(page)

    with pytest.raises(TargetNotFound):
        session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert page.actions == []


def test_single_visible_match_path_unchanged() -> None:
    """Матрица «единственный видимый» (follow-up V-2): count == 1 — путь
    дословно прежний, действие метится исходным описанием без индекса."""

    page = FakePortalPage()
    page.match_visibility = {"css:#btn": (True,)}  # видимость фиксирована: не читается
    session = _confirmed_session(page)

    session.click(_BTN, 5000)

    assert page.actions == [("click", "css:#btn", "", 5000.0)]


def test_single_invisible_match_keeps_timeout_path() -> None:
    """Матрица «единственный невидимый» (follow-up V-2): ветка вне кодового
    лечения — прежний perform с автоожиданием даёт TargetNotFound за полный
    таймаут; диагноз класса отказа даёт аудит reason (см. diagnose_targets)."""

    page = FakePortalPage()
    page.match_visibility = {"text:Кнопка": (False,)}
    page.timeout_descriptions = frozenset({"text:Кнопка"})
    session = _confirmed_session(page)

    with pytest.raises(TargetNotFound):
        session.click(Target(TargetKind.TEXT, "Кнопка"), 5000)
    assert page.actions == []


def test_hover_disambiguates_to_single_visible_clone() -> None:
    """Дизамбигуация едина для всех элементных операций (follow-up V-2):
    hover над клонами с единственным видимым исполняется над видимым."""

    page = FakePortalPage()
    page.multi_counts = {"text:Кнопка": 2}
    page.match_visibility = {"text:Кнопка": (True, False)}
    session = _confirmed_session(page)

    session.hover(Target(TargetKind.TEXT, "Кнопка"), 5000)

    assert page.actions == [("hover", "text:Кнопка[0]", "", 5000.0)]


def test_select_option_disambiguates_to_single_visible_clone() -> None:
    """Дизамбигуация едина для select_option (follow-up V-2): выбор опции
    исполняется над видимым из клонов."""

    page = FakePortalPage()
    page.multi_counts = {"css:.opt": 2}
    page.match_visibility = {"css:.opt": (False, True)}
    session = _confirmed_session(page)

    session.select_option(Target(TargetKind.CSS, ".opt"), "opt2", 5000)

    assert page.actions == [("select_option", "css:.opt[1]", "opt2", 5000.0)]


def test_diagnose_targets_verdicts_without_waiting() -> None:
    """Аудит целей (follow-up V-2): вердикты различают классы состояния —
    «нет в DOM», «1 совпадение, видим», «1 совпадение, не видим»,
    «N совпадений, видимы M»; порядок результатов = порядку targets."""

    page = FakePortalPage()
    page.absent_descriptions = frozenset({"text:нет"})
    page.match_visibility = {"text:скрыта": (False,), "css:.клон": (True, False)}
    page.multi_counts = {"css:.клон": 2}
    session = _confirmed_session(page)

    verdicts = session.diagnose_targets(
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


def test_diagnose_targets_marks_unknown_on_mechanics_failure() -> None:
    """Аудит best-effort (follow-up V-2): отказ диагностики одной цели — честная
    пометка «неизвестно», вердикт остальных сохранён (аудит не срывает abort)."""

    class BrokenLocatorPage(FakePortalPage):
        def get_by_text(self, text: str) -> FakeLocator:
            if text == "ломается":
                raise RuntimeError("имитация отказа локатора")
            return super().get_by_text(text)

    page = BrokenLocatorPage()
    session = _confirmed_session(page)

    verdicts = session.diagnose_targets(
        [Target(TargetKind.TEXT, "ломается"), Target(TargetKind.TEXT, "живая")]
    )

    assert verdicts == ["неизвестно", "1 совпадение, видим"]


def test_diagnose_targets_blocked_before_login() -> None:
    """Аудит целей — операция прогона за гейтом входа (AD-3), как targets_present."""

    page = FakePortalPage()
    session = BrowserSession(PORTAL_URL, page=page)
    session.open()

    with pytest.raises(SessionError):
        session.diagnose_targets([_BTN])
    assert page.evaluations == []  # мгновенные count/is_visible: обращений к странице нет


# ------- структурное уточнение по записанному css-якорю (follow-up V-3)

#: Позиционная цепочка замыкающего css-кандидата (профиль шага 17 сценария №16).
_ANCHOR_V3 = "nav > a:nth-child(23)"


def test_all_visible_with_anchor_executes_on_structural_winner() -> None:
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
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]
    assert page.evaluations == []


def test_all_visible_deepest_unique_wins_not_first() -> None:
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
    session = _confirmed_session(page)

    session.click(
        Target(TargetKind.TEXT, "ИИ-решения"),
        5000,
        hint="div:nth-child(4) > nav > a:nth-child(23)",
    )

    assert page.actions == [("click", "text:ИИ-решения[1]", "", 5000.0)]


def test_all_visible_tie_falls_back_to_first_visible() -> None:
    """Матрица «все видимы, ничья»: равная максимальная глубина у двух клонов —
    структурной подсказки недостаточно, узкое правило выбирает первый видимый
    (nth(0)); ни один клон не отвергнут strict-отказом."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    page.match_chains = {
        "text:ИИ-решения": (("a:nth-child(23)", "nav:nth-child(2)"),) * 2
    }
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


def test_all_visible_shallow_best_falls_back_to_first_visible() -> None:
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
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


def test_all_visible_without_anchor_falls_back_to_first_visible() -> None:
    """Матрица «все видимы, якоря нет»: у шага нет цепочного css-кандидата —
    дубли-рельсы навигации разрешаются узким правилом первого видимого вместо
    немедленного strict-отказа; вызов кандидата дословно прежний."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000)  # hint=None

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


def test_all_visible_unparsable_anchor_falls_back_to_first_visible() -> None:
    """Якорь из классовых звеньев парсинг не проходит («парсинг не удался») —
    ветка «якоря нет»: все видимы → первый видимый."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 2}
    page.match_visibility = {"text:ИИ-решения": (True, True)}
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=".rail > .item")

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


def test_partial_visibility_with_anchor_executes_on_structural_winner() -> None:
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
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[2]", "", 5000.0)]


def test_partial_visibility_without_clear_winner_keeps_strict_path() -> None:
    """Частичная видимость без ясного победителя (цепи недоступны) — прежний
    строгий путь дословно: StrictAmbiguity типизируется, ни один клон не
    исполняется (пин :769 дополнен якорной веткой)."""

    page = FakePortalPage()
    page.multi_counts = {"text:ИИ-решения": 3}
    page.match_visibility = {"text:ИИ-решения": (True, False, True)}
    page.error_messages = {
        "text:ИИ-решения": "strict mode violation: locator resolved to 3 elements"
    }
    session = _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)
    assert page.actions == []


def test_partial_visibility_anchor_tie_keeps_strict_path() -> None:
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
    session = _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)
    assert page.actions == []


def test_chain_read_failure_excludes_only_that_clone_from_argmax() -> None:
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
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[1]", "", 5000.0)]


def test_anchor_index_drift_stops_common_suffix() -> None:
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
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


def test_unindexed_anchor_links_match_by_tag_alone() -> None:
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
    session = _confirmed_session(page)

    session.click(Target(TargetKind.TEXT, "ИИ-решения"), 5000, hint="nav > a")

    assert page.actions == [("click", "text:ИИ-решения[0]", "", 5000.0)]


def test_hover_uses_structural_refinement() -> None:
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
    session = _confirmed_session(page)

    session.hover(Target(TargetKind.TEXT, "Рельса"), 5000, hint=_ANCHOR_V3)

    assert page.actions == [("hover", "text:Рельса[0]", "", 5000.0)]


def test_enter_text_and_select_option_use_structural_refinement() -> None:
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
    session = _confirmed_session(page)

    session.enter_text(
        Target(TargetKind.LABEL, "Поле"), "текст", 5000, hint="form > input:nth-child(3)"
    )
    session.select_option(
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


def test_css_candidate_anchor_tie_keeps_strict_path() -> None:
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
    session = _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        session.click(_CSS_TARGET_V4, 5000, hint=_ANCHOR_V3)
    assert page.actions == []


def test_css_candidate_without_anchor_keeps_strict_path() -> None:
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
    session = _confirmed_session(page)

    with pytest.raises(StrictAmbiguity):
        session.click(Target(TargetKind.CSS, ".opt"), 5000)  # hint=None
    assert page.actions == []


def test_css_candidate_structural_winner_still_executes() -> None:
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
    session = _confirmed_session(page)

    session.click(_CSS_TARGET_V4, 5000, hint=_ANCHOR_V3)

    assert page.actions == [("click", "css:.dh-nav__title[0]", "", 5000.0)]


def test_label_candidate_without_winner_falls_back_to_first_visible() -> None:
    """Матрица V-4 «семантический кандидат, все видимы, нет победителя»:
    узкое правило nth(0) сохранено любому kind кроме css (дубль-рельсы ведут
    в один раздел) — label-цель при ничьей цепей исполняется первым видимым
    (симметрия к текстовым fallback-пинам :976/:994/:1015/:1030)."""

    page = FakePortalPage()
    page.multi_counts = {"label:Поле": 2}
    page.match_visibility = {"label:Поле": (True, True)}
    page.match_chains = {
        "label:Поле": (("input:nth-child(3)", "form:nth-child(1)"),) * 2
    }
    session = _confirmed_session(page)

    session.click(Target(TargetKind.LABEL, "Поле"), 5000, hint="form > input:nth-child(3)")

    assert page.actions == [("click", "label:Поле[0]", "", 5000.0)]


def test_container_label_target_is_skipped_before_action() -> None:
    """Контейнерная aria-label (nav «Меню») не исполняется (HITL IFT
    2026-11-25): метка описывает область, а не кликнутый узел — клик по
    центру контейнера уводит состояние страницы от записи, и записанный
    сценарий срывается на следующем пункте меню. Кандидат отвергается
    TargetNotFound и уступает перебору следующий targets[] (css/путь)."""

    page = FakePortalPage()
    page.container_label_descriptions = frozenset({"label:Меню"})
    session = _confirmed_session(page)

    with pytest.raises(TargetNotFound):
        session.click(Target(TargetKind.LABEL, "Меню"), 5000)

    assert page.actions == []


def test_control_label_target_is_clicked_as_before() -> None:
    """Метка управляющего узла (кнопка/поле) контейнером не считается:
    проверка label-цели действие не отменяет — прежний путь дословно."""

    page = FakePortalPage()
    session = _confirmed_session(page)

    session.click(Target(TargetKind.LABEL, "Добавить"), 5000)

    assert page.actions == [("click", "label:Добавить", "", 5000.0)]
