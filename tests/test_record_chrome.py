"""Сквозной цикл записи на системном Chrome (headless в тестах): AC пули.

Запись живого клика против локального HTTP-сайта: реальный ввод мышью по ссылке,
полная навигация; клик доходит немедленной capture-доставкой биндинга ещё до
начала навигации (R-9 — вызовы биндинга из pagehide конвейером CDP не
доставляются, проверено на живом Chrome), границу документов сигнализирует
doc_start нового документа; собранный шаг классифицирован full, файл валиден
строгим разбором и реплеится движком без правок. SPA-переход при записи
классифицируется spa.
Ввод текста: печать клавиатурой по форме логина — периоды фокуса коалесцируются
в шаги type, Tab/Enter дают отдельные keypress, пароль маскируется на странице
(секрета в файле нет), сохранённый сценарий реплеится: type и keypress
исполняются, пароль вводится маркером дословно (NFR-6).
Navigate-синтез (Матрица «адресная строка/назад-вперёд»): кросс-документный
переход без записанного действия оформлен пере-открытием страницы существующим
методом грани session.goto (адресная строка headless-клику недоступна) — поток
фактов с момента открытия сессии даёт navigate с путём нового документа;
сохранённый сценарий строгим разбором валиден и реплеится goto'м с ожиданием
выбранной стратегии. Нативный диалог живой записью: alert во время записи даёт
диагностический факт (шагов не создаёт), диалог закрыт dismiss, запись
продолжается.
Pointer-линия живой записью: выбор опции нативного select, наведение на зону
и оконная прокрутка колёсиком записываются шагами SELECT_OPTION/HOVER/SCROLL,
скролл внутри контейнера факта не даёт; сценарий строгим разбором валиден и
реплеится (опция выбрана, метка показана, окно в точке). Перенос HTML5 DnD —
только запись пары dragstart/dragend и строгий разбор: синтетическая мышь
Playwright событий DnD не порождает, реплей переноса живой записью не
исполняется (R-6).
Без Chrome — skip (паттерн test_injection_observe).
Follow-up D-1(4): клик по элементу из двух текстовых узлов («имя» + «алиас»
строки switcher) даёт факт с text_parts — нормализованные тексты прямых детей
со счётчиками совпадений каждой; сборщик ставит part-кандидаты перед полным
text-конкатенатом.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final, cast

import pytest

from fbg.core.recorder import build_scenario, collect_steps
from fbg.core.replayer.replayer import Replayer
from fbg.models.enums import WaitStrategy
from fbg.models.scenario import (
    MASKED_VALUE,
    Coords,
    DragCoords,
    StepType,
    Target,
    TargetKind,
    Transition,
    Viewport,
    parse_scenario,
    serialize_scenario,
)
from fbg.platform.injection import InjectionMode
from fbg.platform.session import BrowserSession, SessionError

from .test_injection_observe import RecordingGateway, _SiteHandler

_INDEX_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <a id="next" href="/second.html">Перейти далее</a>
</body>
</html>
"""

_SECOND_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <p id="mark">Вторая страница</p>
</body>
</html>
"""

_SPA_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="push" data-testid="push-state">Открыть раздел</button>
  <script>
    document.getElementById('push').addEventListener('click', () => {
      history.pushState({}, '', '?section=1');
    });
  </script>
</body>
</html>
"""

#: Форма логина — без кнопки сабмита. Неявный сабмит по Enter форма со многими
#: блокирующими полями сама не делает (спецификация HTML), и раньше его
#: обеспечивала кнопка input[type=submit], чей синтетический клик Chrome был
#: неопознаваемым фактом (нет текста и атрибутов) — шага click он не давал.
#: follow-up D-1/D-2 дал каждому клику структурный css-путь: такой клик стал
#: опознаваемым шагом и перехватил бы исход навигации у keypress'а Enter.
#: Поэтому сабмит вызывает requestSubmit() по keydown Enter — отправка без
#: синтетического клика; исход навигации остаётся за клавишей пользователя.
_FORM_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <form id="auth" action="/done.html" method="get">
    <input id="login" name="u" data-testid="login-field" placeholder="логин">
    <input id="email" placeholder="эл. почта">
    <input id="pass" name="p" type="password" data-testid="password-field" placeholder="пароль">
  </form>
  <div id="blank" style="height:300px;"></div>
  <script>
    document.getElementById('auth').addEventListener('keydown', (event) => {
      if (event.key === 'Enter') document.getElementById('auth').requestSubmit();
    });
  </script>
</body>
</html>
"""

_DONE_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <p id="mark">Готово</p>
</body>
</html>
"""

#: Страница с нативным диалогом: обработчик кнопки открывает alert — живая
#: запись должна дать диагностический факт (строку журнала), шагов не создавая.
_ALERT_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="alerter" data-testid="alerter">Показать диалог</button>
  <script>
    document.getElementById('alerter').addEventListener('click', () => {
      alert('Диалог во время записи');
    });
  </script>
</body>
</html>
"""

#: Секрет, вводимый живой клавиатурой в password-поле; в файле его быть не должно.
_SECRET: Final[str] = "супер-секрет-007"

#: Страница pointer-линии: нативный select с test-id, зона наведения с
#: обработчиком mouseover (показ метки), прокручиваемый контейнер (его скролл
#: факта scroll не даёт — фильтр источника), перетаскиваемый блок HTML5 DnD и
#: высокое тело для оконной прокрутки колёсиком.
_POINTER_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <select id="city" data-testid="city-select" aria-label="Город">
    <option value="">— выбор —</option>
    <option value="msk">Москва</option>
    <option value="spb">Петербург</option>
  </select>
  <div id="zone" data-testid="hover-zone"
       style="width:200px;height:80px;background:#ddd;margin-top:16px;">Зона наведения</div>
  <p id="hover-mark" style="display:none;margin:4px 0;">Метка наведения</p>
  <div id="scroller" style="height:120px;overflow:auto;margin-top:12px;">
    <div style="height:600px;">Содержимое контейнера</div>
  </div>
  <div id="box" draggable="true" data-testid="drag-box"
       style="width:80px;height:40px;background:#bbf;margin-top:12px;">Блок переноса</div>
  <div style="height:3000px;"></div>
  <script>
    document.getElementById('zone').addEventListener('mouseover', () => {
      document.getElementById('hover-mark').style.display = 'block';
    });
  </script>
</body>
</html>
"""


#: Страница стратегии целей (история targets[]): кнопка с data-testid + текст +
#: классы (упорядоченный targets[]), элемент «только классы» без семантики и
#: кнопка с текстом + классами. Флаги localStorage (тест ставит их между записью
#: и реплеем) заставляют страницу мутировать элементы при каждой загрузке —
#: смена DOM переживает возврат реплея на start_path (reload).
_TARGETS_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="multi" data-testid="multi-target" class="btn primary"
          style="width:160px;height:36px;">Двойная цель</button>
  <p id="mark-multi" style="display:none;margin:4px 0;">Отклик первый</p>
  <span id="bare" class="dh-bare-toggle"
        style="display:inline-block;width:120px;height:32px;background:#ddd;"></span>
  <p id="mark-bare" style="display:none;margin:4px 0;">Отклик второй</p>
  <button id="shifter" class="live orig" style="width:160px;height:36px;">Сменный</button>
  <p id="mark-shifter" style="display:none;margin:4px 0;">Отклик третий</p>
  <script>
    const show = (id) => { document.getElementById(id).style.display = 'block'; };
    document.getElementById('multi').addEventListener('click', () => show('mark-multi'));
    document.getElementById('bare').addEventListener('click', () => show('mark-bare'));
    document.getElementById('shifter').addEventListener('click', () => show('mark-shifter'));
    if (localStorage.getItem('__fbgMutateSemantics') === '1') {
      const multi = document.getElementById('multi');
      multi.removeAttribute('data-testid');
      multi.textContent = '';
    }
    if (localStorage.getItem('__fbgMutateClass') === '1') {
      document.getElementById('shifter').className = 'mutated';
    }
  </script>
</body>
</html>
"""


#: Страница строки-конкатената (follow-up D-1(4)): кнопка switcher из двух
#: текстовых узлов — «имя» + «алиас». Дочерние span'ы отключены от hit-testing
#: (pointer-events:none): живой курсор описывает кликнутый элемент-строку
#: (event.target = кнопка), как строка меню портала, чьи имя и алиас сидят в
#: собственных вложенных узлах одной кнопки.
_SWITCHER_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="row" class="switcher-row"
          style="display:block;width:280px;height:36px;padding:0;border:0;">
    <span style="pointer-events:none;">Двойная строка</span><span class="alias" style="pointer-events:none;">алиас-хвост</span>
  </button>
</body>
</html>
"""


#: Страница нативного select (закрепление ревью D-1(4)): дети select —
#: option'ы с непустыми метками; без фильтра textPartsOf они стали бы
#: мусорными text-кандидатами клика, сжигающими таймаут готовности скрытых
#: меток на реплее (Never «не писать parts у полей ввода и select»).
_SELECT_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <select id="pick" class="native-select" style="width:220px;height:34px;">
    <option value="a">Первая опция</option>
    <option value="b">Вторая опция</option>
  </select>
</body>
</html>
"""

#: Страница контейнерной метки (регрессия HITL IFT 2026-11-25): иконки
#: раскрытия ветвей внутри nav[aria-label="Меню"] не должны получать label
#: контейнера (клик по метке на реплее уходит в центр nav — произвольный
#: потомок), а иконочная кнопка со своей aria-label подпись сохраняет.
_NAV_LABEL_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <nav aria-label="Меню" style="display:block; width:240px;">
    <span id="toggle-plain" class="dh-nav__toggle"
          style="display:inline-block;width:24px;height:24px;background:#ddd;">
      <i class="mdi-menu-right icon-toggle"
         style="display:inline-block;width:12px;height:12px;background:#333;"></i>
    </span>
    <span id="toggle-labelled" class="dh-nav__toggle" aria-label="Меню"
          style="display:inline-block;width:24px;height:24px;background:#ccc;">
      <i class="mdi-menu-right icon-toggle"
         style="display:inline-block;width:12px;height:12px;background:#333;"></i>
    </span>
    <button id="icon-button" aria-label="Добавить"
            style="width:80px;height:24px;margin-top:8px;background:#eee;"></button>
    <a id="nav-item" class="dh-nav__item" href="#" style="display:block;">Пункт меню</a>
  </nav>
  <script>
    const bump = (id) => {
      const node = document.getElementById(id);
      node.dataset.clicks = String((parseInt(node.dataset.clicks || '0', 10)) + 1);
    };
    document.getElementById('toggle-plain').addEventListener('click', () => bump('toggle-plain'));
    document.getElementById('toggle-labelled').addEventListener('click', () => bump('toggle-labelled'));
    document.getElementById('icon-button').addEventListener('click', () => bump('icon-button'));
  </script>
</body>
</html>
"""


@pytest.fixture(scope="module")
def record_site(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, Path]]:
    """Локальный HTTP-сайт из десяти страниц; сервер живёт весь модуль."""

    root = tmp_path_factory.mktemp("record-site")
    (root / "index.html").write_text(_INDEX_PAGE, encoding="utf-8")
    (root / "second.html").write_text(_SECOND_PAGE, encoding="utf-8")
    (root / "spa.html").write_text(_SPA_PAGE, encoding="utf-8")
    (root / "form.html").write_text(_FORM_PAGE, encoding="utf-8")
    (root / "done.html").write_text(_DONE_PAGE, encoding="utf-8")
    (root / "alert.html").write_text(_ALERT_PAGE, encoding="utf-8")
    (root / "pointer.html").write_text(_POINTER_PAGE, encoding="utf-8")
    (root / "targets.html").write_text(_TARGETS_PAGE, encoding="utf-8")
    (root / "switcher.html").write_text(_SWITCHER_PAGE, encoding="utf-8")
    (root / "select.html").write_text(_SELECT_PAGE, encoding="utf-8")
    (root / "nav-label.html").write_text(_NAV_LABEL_PAGE, encoding="utf-8")
    _SiteHandler.root = root
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield origin, root
    finally:
        server.shutdown()
        server.server_close()


def _drain_until(
    session: BrowserSession,
    predicate: Callable[[list[dict[str, object]]], bool],
    timeout_s: float = 5.0,
) -> list[dict[str, object]]:
    """Собирает факты, опрашивая накопитель до выполнения предиката; сливы
    накапливаются в порядке прибытия (чтение обнуляет накопитель)."""

    collected: list[dict[str, object]] = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        collected.extend(session.consume_record_facts())
        if predicate(collected):
            return collected
        time.sleep(0.1)
    return collected


def _has_fact_of_type(facts: list[dict[str, object]], fact_type: str) -> bool:
    return any(fact.get("type") == fact_type for fact in facts)


def _open_record_session(portal_url: str) -> BrowserSession:
    session = BrowserSession(portal_url, headless=True)
    try:
        session.open(injection_mode=InjectionMode.RECORD)
    except SessionError as exc:
        session.close()
        pytest.skip(f"системный Chrome недоступен: {exc}")
    session.confirm_login()
    return session


def test_chrome_record_barrier_retries_navigation_context_loss(
    record_site: tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Цепочка переходов может уничтожить контекст дважды подряд: барьер
    повторяет временный отказ с паузой и дожидается нового документа."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/index.html")
    try:
        page = session._page
        assert page is not None
        original_evaluate = page.evaluate
        invalidated = 0

        def invalidate_twice(script: str, arg: object = None) -> object:
            nonlocal invalidated
            if script == "() => 0" and invalidated < 2:
                invalidated += 1
                return original_evaluate(
                    "() => { location.href = '/second.html?invalidated="
                    + str(invalidated)
                    + "'; return new Promise(() => {}); }"
                )
            return original_evaluate(script, arg)

        monkeypatch.setattr(page, "evaluate", invalidate_twice)

        session.consume_record_facts()
        assert invalidated == 2
    finally:
        session.close()


def test_chrome_click_before_full_navigation_is_recorded_and_replayed(
    record_site: tuple[str, Path],
) -> None:
    """AC пули: клик по ссылке непосредственно перед полной навигацией попадает
    в файл (capture-доставка R-9); сценарий строгим разбором валиден и
    реплеится без правок."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/index.html")
    try:
        page = session._page  # доступ к грани страницы из теста; публичного ацессора нет
        assert page is not None
        # start_path фиксируется на момент start — до действий пользователя.
        start_path = session.current_path()
        assert start_path == "/index.html"
        rect = page.evaluate(
            "() => { const r = document.getElementById('next')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        center_x, center_y = float(rect[0]), float(rect[1])
        # Живой клик пользователя: capture-слушатель инъекции доставит событие
        # раньше обработчика перехода; полная навигация следует за кликом.
        mouse = page.mouse
        mouse.move(center_x, center_y)
        mouse.down()
        mouse.up()

        facts = _drain_until(
            session,
            lambda collected: _has_fact_of_type(collected, "click")
            and _has_fact_of_type(collected, "doc_start"),
        )
        types = [fact.get("type") for fact in facts]
        assert "click" in types, f"клик потерян: {facts}"
        assert "doc_start" in types, (
            f"граница документов (новый документ) не наблюдалась: {facts}"
        )

        steps = collect_steps(facts)
        assert len(steps) == 1
        step = steps[0]
        assert step.transition is Transition.FULL  # классификация по исходу
        targets = [(target.kind.value, target.value) for target in step.targets]
        assert ("text", "Перейти далее") in targets or ("css", "#next") in targets

        # Файл собирается сборщиком, каноничен и принимается строгим разбором.
        scenario = build_scenario(start_path, Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw
        assert reparsed == scenario

        # Реплей без правок: click-шаг ведёт браузер на вторую страницу.
        gateway = RecordingGateway(session)
        Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(reparsed)
        final_path = session.current_path()
        assert final_path == "/second.html"
    finally:
        session.close()


def test_chrome_spa_click_is_classified_spa(record_site: tuple[str, Path]) -> None:
    """SPA-переход после клика классифицируется spa по наблюдаемому исходу
    (SPA-биндинг, AD-5); синтетических переходов от инъекции нет."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/spa.html")
    try:
        page = session._page
        assert page is not None
        rect = page.evaluate(
            "() => { const r = document.getElementById('push')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        mouse = page.mouse
        mouse.move(float(rect[0]), float(rect[1]))
        mouse.down()
        mouse.up()

        facts = _drain_until(
            session,
            lambda collected: _has_fact_of_type(collected, "click")
            and _has_fact_of_type(collected, "spa"),
        )
        types = [fact.get("type") for fact in facts]
        assert "click" in types and "spa" in types
        (step,) = collect_steps(facts)
        assert step.transition is Transition.SPA
        assert step.targets[0].kind.value == "test-id"  # data-testid приоритетнее
        assert step.targets[0].value == "push-state"
        # Счётчик страницы видел ровно настоящий pushState (AD-5).
        count = page.evaluate("() => window.__fbgSpaCount ?? 0")
        assert count == 1
    finally:
        session.close()


def _keyboard_type(session: BrowserSession, text: str) -> None:
    """Живая печать по сфокусированному элементу. Посимвольный type есть только
    у настоящей клавиатуры playwright (грань PortalPage несёт лишь press —
    реплей печатает enter_text'ом), поэтому тест обращается к странице напрямую.

    """

    page = cast("Any", session._page)
    assert page is not None
    page.keyboard.type(text)


def _mouse_click_center(session: BrowserSession, selector: str) -> None:
    """Живой клик мышью по центру элемента (образец существующих тестов пули)."""

    page = session._page
    assert page is not None
    rect = page.evaluate(
        f"() => {{ const r = document.querySelector({selector!r})"
        ".getBoundingClientRect();"
        " return [r.x + r.width / 2, r.y + r.height / 2]; }"
    )
    assert isinstance(rect, list) and len(rect) == 2
    center_x, center_y = float(rect[0]), float(rect[1])
    mouse = page.mouse
    mouse.move(center_x, center_y)
    mouse.down()
    mouse.up()


def _wait_for_path(session: BrowserSession, expected: str, timeout_s: float = 5.0) -> None:
    """Ждёт путь текущего документа (навигация от keypress реплея асинхронна:
    keyboard.press не ждёт сабмита формы, в отличие от locator.click)."""

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if session.current_path() == expected:
                return
        except Exception:
            pass  # контекст исполнения пересоздаётся навигацией — опрос продолжается
        time.sleep(0.1)
    raise AssertionError(f"страница не пришла на {expected}")


def test_chrome_typing_is_coalesced_and_password_masked(record_site: tuple[str, Path]) -> None:
    """AC пули по вводу: живая печать в форму логина — периоды фокуса дают шаги
    type, Enter даёт отдельный keypress с исходом навигации, пароль в файле —
    только MASKED_VALUE; сохранённый сценарий строгим разбором валиден и
    реплеится без правок: поля заполняются (пароль маркером дословно), форма
    сабмитится."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/form.html")
    try:
        page = session._page
        assert page is not None
        start_path = session.current_path()
        assert start_path == "/form.html"

        _mouse_click_center(session, "#login")
        _keyboard_type(session, "admin")
        _mouse_click_center(session, "#pass")
        _keyboard_type(session, _SECRET)
        page.keyboard.press("Enter")

        # Ждём второй doc_start: первый — анонс начального документа form.html,
        # второй — документ после сабмита; иначе слив может завершиться до
        # навигации и исход keypress остался бы неклассифицированным.
        facts = _drain_until(
            session,
            lambda collected: (
                sum(1 for f in collected if f.get("type") == "click") >= 2
                and sum(1 for f in collected if f.get("type") == "doc_start") >= 2
            ),
        )
        steps = collect_steps(facts)
        assert [step.type.value for step in steps] == [
            "click",
            "type",
            "click",
            "type",
            "keypress",
        ]
        assert steps[0].targets[0].value == "login-field"
        assert steps[1].value == "admin"
        assert steps[2].targets[0].value == "password-field"
        assert steps[3].value == MASKED_VALUE
        assert steps[4].key == "Enter"
        assert steps[4].transition is Transition.FULL  # сабмит формы → полная навигация

        # Файл собирается сборщиком; секрета в нём нет ни целью, ни значением.
        scenario = build_scenario(start_path, Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        assert _SECRET not in raw
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw

        # Реплей без правок: заполнение полей и Enter сабмитят форму.
        gateway = RecordingGateway(session)
        Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(reparsed)
        _wait_for_path(session, "/done.html")
        search = page.evaluate("() => location.search")
        assert isinstance(search, str)
        assert "u=admin" in search
        # Пароль введён маркером дословно — подстановка схемы v1, не секрет.
        assert "p=__FBG_MASKED__" in search
    finally:
        session.close()


def test_chrome_tab_splits_fields_without_navigation(record_site: tuple[str, Path]) -> None:
    """Матрица «Esc/Tab» живой записью: Tab закрывает type и даёт отдельный
    keypress без навигации; следующее поле пишется в свой type (цель по
    placeholder); клик мимо полей закрывает ввод и теперь тоже записывается —
    css-путь (D-1) опознал classless div, ранее невидимый для сборщика."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/form.html")
    try:
        page = session._page
        assert page is not None

        _mouse_click_center(session, "#login")
        _keyboard_type(session, "первый")
        page.keyboard.press("Tab")
        _keyboard_type(session, "второй")
        _mouse_click_center(session, "#blank")  # клик мимо полей уводит фокус

        facts = _drain_until(
            session,
            lambda collected: (
                sum(1 for f in collected if f.get("type") == "click") >= 2
                and any(
                    f.get("type") == "field_input" and f.get("value") == "второй"
                    for f in collected
                )
            ),
        )
        steps = collect_steps(facts)
        assert [(step.type.value, step.transition) for step in steps] == [
            ("click", Transition.NONE),
            ("type", Transition.NONE),
            ("keypress", Transition.NONE),
            ("type", Transition.NONE),
            ("click", Transition.NONE),
        ]
        assert steps[1].value == "первый"
        assert steps[1].targets[0].value == "login-field"
        assert steps[2].key == "Tab"
        assert steps[2].targets == ()
        assert steps[3].value == "второй"
        assert steps[3].targets[0].kind.value == "placeholder"
        assert steps[3].targets[0].value == "эл. почта"
        # Classless div без семантики и классов: единственная цель — css-путь.
        assert steps[4].targets == (Target(TargetKind.CSS, "body > div"),)
    finally:
        session.close()


def test_chrome_ownerless_navigation_gives_navigate_step_and_replays(
    record_site: tuple[str, Path],
) -> None:
    """Матрица «адресная строка / назад-вперёд» живой записью: кросс-документный
    переход без записанного действия (оформлен пере-открытием страницы
    существующим методом грани session.goto — адресная строка headless-клику
    недоступна) даёт navigate с путём нового документа; поток фактов собирается
    с момента открытия сессии — ведущий doc_start означает начало записи и
    navigate не создаёт. Сценарий строгим разбором валиден и реплеится: goto
    с ожиданием выбранной стратегии (AC пули)."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/index.html")
    try:
        # Факты с момента открытия сессии: первый doc_start — анонс стартового
        # документа (начало записи); его переход ещё ничем не учтён.
        collected: list[dict[str, object]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not _has_fact_of_type(
            collected, "doc_start"
        ):
            collected.extend(session.consume_record_facts())
            time.sleep(0.1)
        assert sum(1 for f in collected if f.get("type") == "doc_start") == 1, (
            f"ожидался только анонс стартового документа до перехода: {collected}"
        )
        # Живой кросс-документный переход без записанного действия.
        session.goto(f"{origin}/second.html", WaitStrategy.LOAD)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not any(
            f.get("type") == "doc_start" and f.get("path") == "/second.html"
            for f in collected
        ):
            collected.extend(session.consume_record_facts())
            time.sleep(0.1)

        types = [fact.get("type") for fact in collected]
        assert types.count("doc_start") == 2, f"границы документов: {collected}"
        assert "click" not in types and "spa" not in types, f"чужие факты: {collected}"

        steps = collect_steps(collected)
        assert [step.type.value for step in steps] == ["navigate"]
        navigate = steps[0]
        assert navigate.type is StepType.NAVIGATE
        assert navigate.value == "/second.html"
        assert navigate.transition is Transition.FULL
        assert navigate.targets == ()

        scenario = build_scenario("/index.html", Viewport(width=1280, height=800), [navigate])
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw

        gateway = RecordingGateway(session)
        Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(reparsed)
        assert session.current_path() == "/second.html"
    finally:
        session.close()


def test_chrome_native_alert_is_diag_fact_dismissed_and_no_step(
    record_site: tuple[str, Path],
) -> None:
    """Матрица «нативный диалог» живой записью: alert во время записи даёт
    диагностический факт {type: dialog, method} — шагов он не создаёт (клик по
    кнопке доходит capture-доставкой и остаётся единственным шагом); диалог
    закрыт dismiss (прежнее авто-поведение окна), запись продолжается — страница
    отвечает после диалога."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/alert.html")
    try:
        page = session._page
        assert page is not None
        rect = page.evaluate(
            "() => { const r = document.getElementById('alerter')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        mouse = page.mouse
        mouse.move(float(rect[0]), float(rect[1]))
        mouse.down()
        mouse.up()

        facts = _drain_until(
            session,
            lambda c: _has_fact_of_type(c, "dialog") and _has_fact_of_type(c, "click"),
        )
        dialog_facts = [fact for fact in facts if fact.get("type") == "dialog"]
        assert dialog_facts == [{"type": "dialog", "method": "alert"}]

        steps = collect_steps(facts)
        assert [step.type.value for step in steps] == ["click"]
        assert steps[0].transition is Transition.NONE  # исхода диалог не даёт

        # Диалог закрыт dismiss: страница исполняет JS — запись продолжается.
        assert page.evaluate("() => 1") == 1
    finally:
        session.close()


def test_chrome_pointer_actions_are_recorded_and_replayed(
    record_site: tuple[str, Path],
) -> None:
    """Pointer-линия живой записью: выбор опции нативного select, наведение на
    зону и оконная прокрутка колёсиком собираются в шаги SELECT_OPTION/HOVER/
    SCROLL; скролл внутри прокручиваемого контейнера факта scroll не даёт
    (фильтр источника окна/документа). Сценарий строгим разбором валиден и
    реплеится без правок: опция выбрана, метка наведения показана, окно
    прокручено до записанной точки."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/pointer.html")
    try:
        # Грань Any: живые page.select_option и mouse.wheel шире протокола
        # PortalPage (образец _keyboard_type).
        page = cast("Any", session._page)
        assert page is not None
        start_path = session.current_path()
        assert start_path == "/pointer.html"

        # 1. Выбор опции нативного select — живой change от select_option.
        page.select_option("#city", "msk")
        facts = _drain_until(session, lambda c: _has_fact_of_type(c, "select"))
        assert _has_fact_of_type(facts, "select"), f"факт select потерян: {facts}"

        # 2. Прокрутка внутри контейнера — не окна: факт scroll не даёт.
        scrolls_before = sum(1 for f in facts if f.get("type") == "scroll")
        page.evaluate("() => { document.getElementById('scroller').scrollTop = 80; }")
        time.sleep(0.5)
        facts.extend(session.consume_record_facts())
        scrolls_after = sum(1 for f in facts if f.get("type") == "scroll")
        assert scrolls_after == scrolls_before, (
            f"контейнерный скролл дал оконный факт: {facts}"
        )

        # 3. Наведение на зону: обработчик страницы показывает метку.
        rect = page.evaluate(
            "() => { const r = document.getElementById('zone')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        mouse = page.mouse
        mouse.move(float(rect[0]), float(rect[1]))

        # 4. Оконная прокрутка колёсиком: курсор над зоной (не над контейнером);
        # небольшой сдвиг — зона остаётся под неподвижным курсором после
        # прокрутки, Chrome не пересчитывает hover-состояние (иначе транзитный
        # mouseover по пролетающему контенту css-путём D-1 перебил бы цель
        # серии наведения).
        page.mouse.wheel(0, 20)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not _has_fact_of_type(facts, "scroll"):
            facts.extend(session.consume_record_facts())
            time.sleep(0.1)
        time.sleep(0.4)  # хвост серии прокрутки: последнее событие дошивает серию
        facts.extend(session.consume_record_facts())

        types = [fact.get("type") for fact in facts]
        assert "hover" in types, f"факт hover потерян: {facts}"
        assert types.count("scroll") >= 1, f"факт scroll потерян: {facts}"
        assert types.count("doc_start") == 1  # только анонс стартового документа
        select_facts = [f for f in facts if f.get("type") == "select"]
        assert select_facts[0].get("value") == "msk"
        assert select_facts[0].get("test_id") == "city-select"

        steps = collect_steps(facts)
        assert [step.type.value for step in steps] == ["select_option", "hover", "scroll"]
        select_step, hover_step, scroll_step = steps
        assert all(step.transition is Transition.NONE for step in steps)
        # Упорядоченный targets[]: select с aria-label несёт label второй целью.
        assert select_step.targets == (
            Target(TargetKind.TEST_ID, "city-select"),
            Target(TargetKind.LABEL, "Город"),
        )
        assert select_step.value == "msk"
        # Зона наведения опознана test-id с текстовым хвостом; css-путь (D-1)
        # замыкает targets[] — зона без классов различима структурой
        # (второй ребёнок body среди одноимённых соседей-div).
        assert hover_step.targets == (
            Target(TargetKind.TEST_ID, "hover-zone"),
            Target(TargetKind.TEXT, "Зона наведения"),
            Target(TargetKind.CSS, "body > div:nth-child(2)"),
        )
        # Серия scroll свернулась к последней точке — фактической прокрутке окна.
        final_scroll_y = page.evaluate("() => window.scrollY")
        assert isinstance(final_scroll_y, (int, float)) and int(final_scroll_y) == 20
        assert scroll_step.coords == Coords(x=0, y=int(final_scroll_y))
        assert scroll_step.targets == () and scroll_step.value is None

        # Файл собирается сборщиком, каноничен и принимается строгим разбором.
        scenario = build_scenario(start_path, Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw

        # Реплей без правок: select выбирает опцию, hover показывает метку,
        # scroll ведёт окно в записанную точку.
        gateway = RecordingGateway(session)
        Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(reparsed)
        selected = page.evaluate("() => document.getElementById('city').value")
        assert isinstance(selected, str) and selected == "msk"
        mark_display = page.evaluate(
            "() => document.getElementById('hover-mark').style.display"
        )
        assert isinstance(mark_display, str) and mark_display == "block"
        replayed_y = page.evaluate("() => window.scrollY")
        assert isinstance(replayed_y, (int, float)) and int(replayed_y) == 20
    finally:
        session.close()


def test_chrome_drag_pair_is_recorded_without_replay(record_site: tuple[str, Path]) -> None:
    """Матрица «Перетаскивание» живой записью: пара dragstart/dragend HTML5 DnD
    сворачивается страницей в один факт drag с целыми page-координатами; dragend
    без парного dragstart (файл, тащенный извне окна) игнорируется молча; шаг
    DRAG_AND_DROP ждёт исхода — конец потока закрывает его none. Сценарий валиден
    строгим разбором; реплей переноса живой записью не проверяется (R-6):
    синтетическая мышь Playwright событий DnD не порождает."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/pointer.html")
    try:
        page = session._page
        assert page is not None
        # Сирота-_dragend диспетчеризуется первой: инъекция игнорирует её молча;
        # затем пара с координатами центра блока и смещением к точке броска.
        coords = page.evaluate(
            "() => {"
            " const box = document.getElementById('box');"
            " box.dispatchEvent(new DragEvent('dragend',"
            " {bubbles: true, clientX: 7, clientY: 9}));"
            " const r = box.getBoundingClientRect();"
            " const fx = Math.round(r.x + r.width / 2);"
            " const fy = Math.round(r.y + r.height / 2);"
            " const tx = fx + 30; const ty = fy + 120;"
            " box.dispatchEvent(new DragEvent('dragstart',"
            " {bubbles: true, clientX: fx, clientY: fy}));"
            " box.dispatchEvent(new DragEvent('dragend',"
            " {bubbles: true, clientX: tx, clientY: ty}));"
            " return [fx, fy, tx, ty];"
            " }"
        )
        assert isinstance(coords, list) and len(coords) == 4
        from_x, from_y, to_x, to_y = (int(item) for item in coords)

        collected: list[dict[str, object]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not _has_fact_of_type(collected, "drag"):
            collected.extend(session.consume_record_facts())
            time.sleep(0.1)
        drag_facts = [f for f in collected if f.get("type") == "drag"]
        assert len(drag_facts) == 1, f"ожидался ровно один факт пары: {collected}"
        assert drag_facts[0].get("from_x") == from_x
        assert drag_facts[0].get("to_y") == to_y

        steps = collect_steps(collected)
        assert [step.type.value for step in steps] == ["drag_and_drop"]
        (drag_step,) = steps
        assert drag_step.coords == DragCoords(
            from_x=from_x, from_y=from_y, to_x=to_x, to_y=to_y
        )
        assert drag_step.transition is Transition.NONE
        assert drag_step.targets == ()
        assert drag_step.value is None and drag_step.key is None

        # Файл собирается сборщиком и принимается строгим разбором; реплей
        # переноса живой записью не исполняется (см. докстринг, R-6).
        scenario = build_scenario("/pointer.html", Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert reparsed == scenario
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw
    finally:
        session.close()


def test_chrome_ordered_targets_survive_dom_change_between_record_and_replay(
    record_site: tuple[str, Path],
) -> None:
    """Verify-критерий тикета живой записью. Клик по элементу с data-testid +
    текст + классы даёт упорядоченный targets[] (test-id → text → css; label
    подавлена непустым текстом — overscope-защита); клик по элементу «только
    классы» впервые записывается css-целью; решённый порядок follow-up D-1/D-2
    замыкает каждый targets[] структурным css-путём (переживает смену классов).
    Сценарий каноничен строгим разбором
    и реплеится БЕЗ ПРАВОК ФАЙЛА после смены DOM между записью и реплеем:
    у первой кнопки сняты семантические кандидаты — перебор пропускает мёртвые
    test-id/text, побеждает живой css; у третьей сменён класс — мёртвый css
    перебор пропускает, побеждает текст; элемент «только классы» откликается
    своей css-целью."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/targets.html")
    try:
        page = session._page
        assert page is not None
        start_path = session.current_path()
        assert start_path == "/targets.html"

        for selector in ("#multi", "#bare", "#shifter"):
            _mouse_click_center(session, selector)

        facts = _drain_until(
            session,
            lambda collected: sum(1 for f in collected if f.get("type") == "click") >= 3,
        )
        steps = collect_steps(facts)
        assert [step.type.value for step in steps] == ["click", "click", "click"]
        multi_step, bare_step, shifter_step = steps
        # Упорядоченный targets[]: семантика первична, css замыкает всегда;
        # решённый порядок D-1/D-2 добавляет структурный css-путь последним
        # рубежом (кнопки-однофамильцы различаются позицией среди детей body).
        assert [(t.kind.value, t.value) for t in multi_step.targets] == [
            ("test-id", "multi-target"),
            ("text", "Двойная цель"),
            ("css", "button.btn.primary"),
            ("css", "body > button:nth-child(1)"),
        ]
        # Элемент-«только классы»: опознаваемые цели — css и css-путь (D-1:
        # классless-сосед закрыт и сменой классов, и реструктуризацией DOM).
        assert [(t.kind.value, t.value) for t in bare_step.targets] == [
            ("css", "span.dh-bare-toggle"),
            ("css", "body > span"),
        ]
        assert [(t.kind.value, t.value) for t in shifter_step.targets] == [
            ("text", "Сменный"),
            ("css", "button.live.orig"),
            ("css", "body > button:nth-child(5)"),
        ]

        # Файл собирается сборщиком, каноничен и принимается строгим разбором.
        scenario = build_scenario(start_path, Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw
        assert reparsed == scenario

        # Смена DOM между записью и реплеем, переживаемая через флаги
        # localStorage: страница применяет мутации при каждой загрузке.
        page.evaluate(
            "() => {"
            " localStorage.setItem('__fbgMutateSemantics', '1');"
            " localStorage.setItem('__fbgMutateClass', '1');"
            " }"
        )

        # Реплей без правок файла: возврат на start_path применяет мутации,
        # перебор целей строго по порядку находит элементы живыми кандидатами.
        gateway = RecordingGateway(session)
        Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(reparsed)
        assert (
            page.evaluate("() => document.getElementById('mark-multi').style.display")
            == "block"
        )
        assert (
            page.evaluate("() => document.getElementById('mark-bare').style.display")
            == "block"
        )
        assert (
            page.evaluate("() => document.getElementById('mark-shifter').style.display")
            == "block"
        )
    finally:
        session.close()


def test_chrome_container_aria_label_is_not_recorded_as_target(
    record_site: tuple[str, Path],
) -> None:
    """Живой пин регрессии HITL ИФТ 2026-11-25: контейнерная aria-label не
    становится целью клика. Клик по иконке раскрытия ветки внутри
    nav[aria-label="Меню"] раньше записывался label='Меню' (ближайший предок
    с aria-label при пустом тексте); на реплее Playwright-движок label матчит
    ЛЮБОЙ узел с такой меткой, включая сам nav, поэтому клик попадал в центр
    контейнера, дерево раскрывалось не так, как при записи, и следующий пункт
    сценария отсутствовал в DOM. Теперь метка пишется только с управляющего
    узла: у иконки без собственной подписи label нет — шаг реплеится своей css
    целью и структурным путём; у иконочной кнопки с собственной aria-label
    подпись сохраняется. Реплей без правок файла кликает именно оба шеврона
    (счётчики на странице) и кнопку."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/nav-label.html")
    try:
        page = session._page
        assert page is not None
        start_path = session.current_path()
        assert start_path == "/nav-label.html"

        # Шеврон без собственной метки (метка только у контейнера nav) и с
        # меткой на неинтерактивном span — плюс иконочная кнопка со своей
        # aria-label на самом управляющем узле.
        for selector in ("#toggle-plain i", "#toggle-labelled i", "#icon-button"):
            _mouse_click_center(session, selector)

        facts = _drain_until(
            session,
            lambda collected: sum(1 for f in collected if f.get("type") == "click") >= 3,
        )
        click_facts = [fact for fact in facts if fact.get("type") == "click"]
        assert len(click_facts) == 3, click_facts
        plain_fact, labelled_fact, button_fact = click_facts
        assert plain_fact.get("label") is None
        assert labelled_fact.get("label") is None
        assert button_fact.get("label") == "Добавить"

        steps = collect_steps(facts)
        assert [step.type.value for step in steps] == ["click", "click", "click"]
        plain_step, labelled_step, button_step = steps
        assert all(target.kind is not TargetKind.LABEL for target in plain_step.targets)
        assert all(target.kind is not TargetKind.LABEL for target in labelled_step.targets)
        assert button_step.targets[0] == Target(TargetKind.LABEL, "Добавить")
        assert any(target.kind is TargetKind.CSS for target in plain_step.targets)
        assert any(target.kind is TargetKind.CSS for target in labelled_step.targets)

        scenario = build_scenario(start_path, Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw
        assert reparsed == scenario

        gateway = RecordingGateway(session)
        Replayer(gateway, origin, WaitStrategy.LOAD, step_delay_ms=0).run_iteration(reparsed)
        assert (
            page.evaluate("() => document.getElementById('toggle-plain').dataset.clicks")
            == "1"
        )
        assert (
            page.evaluate("() => document.getElementById('toggle-labelled').dataset.clicks")
            == "1"
        )
        assert (
            page.evaluate("() => document.getElementById('icon-button').dataset.clicks")
            == "1"
        )
    finally:
        session.close()


def test_chrome_click_on_concatenated_row_carries_text_parts(
    record_site: tuple[str, Path],
) -> None:
    """Интеграционный пин follow-up D-1(4): клик по строке из двух текстовых
    узлов («имя» + «алиас») даёт факт с text_parts — нормализованные тексты
    прямых детей со счётчиком совпадений каждой (обе части уникальны на
    странице); сборщик ставит part-кандидаты перед полным text-конкатенатом,
    полный text сохранён ниже; правило значимости наведения гасит серию к тем
    же целям (hover-факт частей не несёт). Сценарий каноничен строгим
    разбором."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/switcher.html")
    try:
        page = session._page
        assert page is not None
        start_path = session.current_path()
        assert start_path == "/switcher.html"

        rect = page.evaluate(
            "() => { const r = document.getElementById('row')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        # Наведение перед кликом: серия к тем же целям должна погаситься
        # правилом значимости, несмотря на text_parts факта клика.
        mouse = page.mouse
        mouse.move(float(rect[0]), float(rect[1]))
        mouse.down()
        mouse.up()

        facts = _drain_until(
            session,
            lambda collected: any(
                fact.get("type") == "click"
                and isinstance(fact.get("text_parts"), list)
                for fact in collected
            ),
        )
        click_facts = [fact for fact in facts if fact.get("type") == "click"]
        assert len(click_facts) == 1, f"ожидался ровно один факт клика: {facts}"
        click_fact = click_facts[0]
        # Живой факт несёт части прямых детей со счётчиками textMatches каждой;
        # обе части уникальны на странице (ранний выход счётчика — единицы).
        assert click_fact["text_parts"] == [
            {"value": "Двойная строка", "matches": 1},
            {"value": "алиас-хвост", "matches": 1},
        ]

        steps = collect_steps(facts)
        assert [step.type.value for step in steps] == ["click"]
        (step,) = steps
        assert step.transition is Transition.NONE
        full_text = click_fact["text"]
        assert isinstance(full_text, str) and full_text
        # Part-кандидаты перед полным text; полный text сохранён; css и
        # структурный путь замыкают как прежде (порядок кнопки среди детей body
        # единственный — nth-child не пишется).
        assert [(target.kind.value, target.value) for target in step.targets] == [
            ("text", "Двойная строка"),
            ("text", "алиас-хвост"),
            ("text", full_text),
            ("css", "button.switcher-row"),
            ("css", "body > button"),
        ]

        # Файл собирается сборщиком, каноничен и принимается строгим разбором.
        scenario = build_scenario(start_path, Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw
        assert reparsed == scenario
    finally:
        session.close()


def test_chrome_click_on_native_select_writes_no_text_parts(
    record_site: tuple[str, Path],
) -> None:
    """Закрепление находки ревью follow-up D-1(4): Never «не писать parts у
    полей ввода и select». Клик по нативному select даёт факт клика БЕЗ
    text_parts: дети select — option'ы с непустыми метками, без фильтра они
    стали бы text-кандидатами шага, сжигающими таймаут готовности скрытых
    меток на реплее. Полный text-конкатенат меток ставит сам описатель клика,
    как и прежде (pre-existing, вне объёма D-1(4)) — метки опций сами по себе
    кандидатами не становятся."""

    origin, _root = record_site
    session = _open_record_session(f"{origin}/select.html")
    try:
        page = session._page
        assert page is not None
        start_path = session.current_path()
        assert start_path == "/select.html"

        rect = page.evaluate(
            "() => { const r = document.getElementById('pick')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        mouse = page.mouse
        mouse.move(float(rect[0]), float(rect[1]))
        mouse.down()
        mouse.up()

        facts = _drain_until(
            session,
            lambda collected: any(fact.get("type") == "click" for fact in collected),
        )
        click_facts = [fact for fact in facts if fact.get("type") == "click"]
        assert len(click_facts) == 1, f"ожидался ровно один факт клика: {facts}"
        click_fact = click_facts[0]
        assert click_fact.get("text_parts") is None

        steps = collect_steps(facts)
        assert [step.type.value for step in steps] == ["click"]
        (step,) = steps
        kinds_values = [(target.kind.value, target.value) for target in step.targets]
        # Части-метки опций не пишутся: единственный text-кандидат — полный
        # innerText select'а, который описатель ставил и до D-1(4).
        texts = [value for kind, value in kinds_values if kind == "text"]
        assert texts == ["Первая опция Вторая опция"], kinds_values
        assert ("css", "select.native-select") in kinds_values
    finally:
        session.close()
