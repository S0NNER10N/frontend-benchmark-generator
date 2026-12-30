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
полной готовности страницы. Нативный диалог живой записью: alert во время записи даёт
диагностический факт (шагов не создаёт), диалог закрыт dismiss, запись
продолжается.
Pointer-линия живой записью: select, hover, оконный scroll и обе оси прокрутки
контейнера записываются шагами и реплеятся; Shift+wheel задаёт горизонтальное
смещение элемента. Перенос HTML5 DnD —
только запись пары dragstart/dragend и строгий разбор: синтетическая мышь
Playwright событий DnD не порождает, реплей переноса живой записью не
исполняется (R-6).
Без Chrome — skip (паттерн test_injection).
Follow-up D-1(4): клик по элементу из двух текстовых узлов («имя» + «алиас»
строки switcher) даёт факт с text_parts — нормализованные тексты прямых детей
со счётчиками совпадений каждой; сборщик ставит part-кандидаты перед полным
text-конкатенатом.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final, cast

import pytest

from fbg.cli.main import _capture_ready_facts, _record_loop
from fbg.core.benchmark.errors import RunAborted
from fbg.core.benchmark.runner import BenchmarkRunner
from fbg.core.recorder import build_scenario, collect_steps
from fbg.core.replayer.replayer import Replayer
from fbg.core.reporting.render import write_report
from fbg.models.report import EnvProfile, Outcome, parse_report, serialize_report
from fbg.models.scenario import (
    MASKED_VALUE,
    Coords,
    DragCoords,
    Step,
    StepType,
    Target,
    TargetKind,
    Transition,
    Viewport,
    WheelCoords,
    parse_scenario,
    serialize_scenario,
)
from fbg.platform.injection import InjectionMode
from fbg.platform.readiness import ReadinessFailed
from fbg.platform.session import BrowserSession, SessionError

from .test_injection import _SiteHandler

pytestmark = pytest.mark.asyncio(loop_scope="module")

_INDEX_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <a id="next" href="/second.html">Перейти далее</a>
</body>
</html>
"""

_DYNAMIC_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body>
  <style>@keyframes fbg-spin { to { transform: rotate(360deg); } }</style>
  <div id="visible-status">Готово</div>
  <svg id="infinite-spinner" width="24" height="24"
       style="animation:fbg-spin 1s linear infinite;">
    <rect x="4" y="4" width="16" height="16"></rect>
  </svg>
  <div id="hidden-status" hidden></div>
  <div id="visibility-hidden" role="progressbar" style="visibility:hidden;"></div>
  <div style="position:relative;width:40px;height:20px;overflow:hidden;">
    <div id="clipped" role="progressbar" style="position:absolute;top:50px;"></div>
  </div>
  <div id="offscreen" style="position:absolute;left:-10000px;top:0;"></div>
  <script>
    let revision = 0;
    setInterval(() => {
      revision += 1;
      const hidden = document.getElementById('hidden-status');
      hidden.dataset.revision = String(revision);
      hidden.textContent = String(revision);
      document.getElementById('visibility-hidden').textContent = String(revision);
      const clipped = document.getElementById('clipped');
      clipped.style.width = String(100 + revision) + 'px';
      clipped.textContent = String(revision);
      const offscreen = document.getElementById('offscreen');
      offscreen.style.width = String(100 + revision) + 'px';
      offscreen.textContent = String(revision);
    }, 20);
  </script>
</body>
</html>
"""


_LOADING_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body>
  <style>@keyframes fbg-spin { to { transform: rotate(360deg); } }</style>
  <div id="loading" role="progressbar">
    <svg width="24" height="24" style="animation:fbg-spin 1s linear infinite;">
      <rect x="4" y="4" width="16" height="16"></rect>
    </svg>
  </div>
  <div id="content">Waiting</div>
  <script>
    setTimeout(() => {
      document.getElementById('loading').remove();
      document.getElementById('content').textContent = 'Loaded';
    }, 1200);
  </script>
</body>
</html>
"""


_TRIPLE_CLICK_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="switcher" class="switcher-trigger"
          style="width:160px;height:32px;">СПб 21</button>
  <script>
    window.switcherClicks = 0;
    document.getElementById('switcher').addEventListener('click', () => {
      window.switcherClicks += 1;
    });
  </script>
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

_EDITING_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <table><tbody><tr><td id="cell" data-testid="edit-cell"
    style="width:180px;height:36px;border:1px solid #888;">Исходная ячейка</td></tr></tbody></table>
  <div id="note" contenteditable="true" data-testid="plain-note"
    style="width:240px;min-height:32px;border:1px solid #aaa;"></div>
  <script>
    window.cellClicks = 0;
    window.cellDoubleClicks = 0;
    const cell = document.getElementById('cell');
    cell.addEventListener('click', () => { window.cellClicks += 1; });
    cell.addEventListener('dblclick', () => {
      window.cellDoubleClicks += 1;
      cell.contentEditable = 'true';
      cell.focus();
    });
  </script>
</body>
</html>
"""

_VALUE_CYCLE_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <div id="cell" contenteditable="true" style="width:200px;height:36px;">4</div>
  <script>
    window.cellDoubleClicks = 0;
    document.getElementById('cell').addEventListener('dblclick', () => {
      window.cellDoubleClicks += 1;
    });
  </script>
</body>
</html>
"""


_CHECKBOX_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <div id="options">
    <label class="options-item">Красный<input id="red" class="checkbox focus-element" type="checkbox"></label>
    <label class="options-item">Синий<input id="blue" class="checkbox focus-element" type="checkbox"></label>
  </div>
</body>
</html>
"""


_INLINE_CHECKBOX_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <div id="cell" class="cell_editable" style="width:160px;height:60px;">
    <label class="wrapper" style="display:inline-block;width:160px;height:60px;">
      <input id="smile" class="checkbox focus-element" type="checkbox"
             style="margin:20px 0 0 20px;">
    </label>
  </div>
</body>
</html>
"""


_MULTI_MENU_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <button aria-label="Открыть список">Первый</button>
  <div id="menu-first" hidden>Первый список</div>
  <button aria-label="Открыть список">Второй</button>
  <div id="menu-second" hidden>Второй список</div>
  <script>
    document.querySelectorAll('button').forEach((button, index) => {
      button.addEventListener('click', () => {
        document.getElementById(index === 0 ? 'menu-first' : 'menu-second').hidden = false;
      });
    });
  </script>
</body>
</html>
"""


_TEXT_RETRY_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <button disabled>ванильное</button>
  <button id="choice">ванильное</button>
  <script>
    window.choiceClicks = 0;
    document.getElementById('choice').addEventListener('click', () => {
      window.choiceClicks += 1;
    });
  </script>
</body>
</html>
"""


_COVERED_EDITOR_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8">
<style>
.cell_editable { position:relative; width:240px; height:60px; }
.cell_editable::before {
  content: attr(data-value); position:absolute; inset:0; z-index:1; background:white;
}
.cell_editable.is_editing::before { display:none; }
textarea { width:220px; height:40px; }
</style></head>
<body>
  <div id="cell" class="cell_editable cell cell_body text" data-value="2">
    <textarea class="text-area focus-element">2</textarea>
  </div>
  <script>
    window.cellDoubleClicks = 0;
    document.getElementById('cell').addEventListener('dblclick', () => {
      window.cellDoubleClicks += 1;
      document.getElementById('cell').classList.add('is_editing');
    });
  </script>
</body>
</html>
"""


_CHOICE_EDITOR_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body>
  <div id="cell" class="cell_editable" data-testid="choice-cell">ванильное</div>
  <div id="duplicates"><span>ванильное</span><span>шоколадное</span></div>
  <div id="menu" hidden>
    <input id="vanilla" type="radio" name="flavor" checked hidden>
    <label for="vanilla">ванильное</label>
    <input id="chocolate" type="radio" name="flavor" hidden>
    <label for="chocolate">шоколадное</label>
  </div>
  <script>
    window.choiceHistory = [];
    const cell = document.getElementById('cell');
    const menu = document.getElementById('menu');
    cell.addEventListener('dblclick', () => { menu.hidden = !menu.hidden; });
    document.querySelectorAll('label').forEach(label => {
      label.addEventListener('click', () => {
        label.control.checked = true;
        cell.textContent = label.textContent;
        window.choiceHistory.push(label.textContent);
        menu.hidden = true;
      });
    });
  </script>
</body>
</html>
"""


_CHECKBOX_EDITOR_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body>
  <div id="cell" class="cell_editable" data-testid="color-cell">Зеленый</div>
  <div id="menu" hidden>
    <input id="red" type="checkbox" hidden>
    <label for="red"><span class="option-text">Красный</span></label>
    <input id="green" type="checkbox" hidden checked>
    <label for="green"><span class="option-text">Зеленый</span></label>
  </div>
  <script>
    const cell = document.getElementById('cell');
    const menu = document.getElementById('menu');
    const red = document.getElementById('red');
    const green = document.getElementById('green');
    const names = { red: 'Красный', green: 'Зеленый' };
    cell.addEventListener('dblclick', () => { menu.hidden = !menu.hidden; });
    for (const input of [red, green]) {
      input.addEventListener('change', () => {
        (input === red ? green : red).checked = false;
        cell.textContent = input.checked ? names[input.id] : '';
        menu.hidden = true;
      });
    }
  </script>
</body>
</html>
"""

_HIDDEN_CHOICE_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <input id="vanilla" class="radio" type="radio" name="flavor" hidden>
  <label for="vanilla"><span class="option-text">ванильное</span></label>
</body>
</html>
"""


_HTML_MODAL_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="open" data-testid="open-modal">Открыть</button>
  <div id="modal" role="dialog" aria-modal="true" aria-label="Подтверждение" hidden>
    <button id="ok" data-testid="modal-ok">OK</button>
    <button id="cancel" data-testid="modal-cancel">Cancel</button>
  </div>
  <output id="choice"></output>
  <script>
    const modal = document.getElementById('modal');
    document.getElementById('open').addEventListener('click', () => { modal.hidden = false; });
    for (const choice of ['ok', 'cancel']) {
      document.getElementById(choice).addEventListener('click', () => {
        document.getElementById('choice').textContent = choice;
        modal.hidden = true;
      });
    }
  </script>
</body>
</html>
"""

_NATIVE_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <button id="confirm" data-testid="native-confirm">Confirm</button>
  <button id="prompt" data-testid="native-prompt">Prompt</button>
  <button id="dismiss" data-testid="native-dismiss">Dismiss</button>
  <button id="async" data-testid="native-async">Async dialog</button>
  <button id="noop" data-testid="native-noop">No dialog</button>
  <script>
    window.nativeResults = {};
    document.getElementById('confirm').addEventListener('click', () => {
      window.nativeResults.confirm = confirm('native confirm secret message');
    });
    document.getElementById('prompt').addEventListener('click', () => {
      window.nativeResults.prompt = prompt('native prompt secret message', 'default');
    });
    document.getElementById('dismiss').addEventListener('click', () => {
      window.nativeResults.dismiss = confirm('native dismiss secret message');
    });
    document.getElementById('async').addEventListener('click', () => {
      setTimeout(() => {
        window.nativeResults.async = confirm('native async secret message');
      }, 150);
    });
  </script>
</body>
</html>
"""

#: Секрет, вводимый живой клавиатурой в password-поле; в файле его быть не должно.
_SECRET: Final[str] = "супер-секрет-007"

#: Страница pointer-линии: select, зона наведения, двухосный прокручиваемый
#: контейнер, перетаскиваемый блок HTML5 DnD и высокое тело для окна.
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
  <div id="scroller" data-testid="scroll-area"
       style="width:240px;height:120px;overflow:auto;margin-top:12px;">
    <div style="width:900px;height:600px;">Содержимое контейнера</div>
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


_NESTED_SCROLL_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <div id="outer" style="width:240px;height:120px;overflow-y:auto;overflow-x:hidden;">
    <div id="inner" style="width:240px;height:40px;overflow-x:auto;overflow-y:hidden;">
      <div style="width:900px;height:40px;">Горизонтальная таблица</div>
    </div>
    <div style="height:600px;">Вертикальное содержимое</div>
  </div>
</body>
</html>
"""


_FIELD_STATE_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0;">
  <div>10</div>
  <div id="field" role="button"
       class="v-field v-field--active v-field--dirty v-field--focused v-field--appended v-field--center-affix v-theme--light"
       style="width:200px;height:40px;">10</div>
  <script>
    window.fieldClicks = 0;
    window.selected = '';
    document.getElementById('field').addEventListener('click', () => {
      window.fieldClicks += 1;
      if (document.getElementById('all-option')) return;
      const option = document.createElement('div');
      option.id = 'all-option';
      option.className = 'v-list-item';
      option.textContent = 'Все';
      option.addEventListener('click', () => {
        window.selected = 'all';
        option.remove();
      });
      document.body.appendChild(option);
    });
  </script>
</body>
</html>
"""


_ZOOM_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <div id="diagram" data-testid="diagram" data-scale="1"
       style="width:240px;height:140px;background:#dde;margin:40px;transform-origin:center;">
    Схема
  </div>
  <script>
    window.zoomEvents = [];
    let scale = 1;
    const diagram = document.getElementById('diagram');
    diagram.addEventListener('wheel', (event) => {
      if (!event.shiftKey) return;
      event.preventDefault();
      const delta = event.deltaY || event.deltaX;
      scale = Math.min(3, Math.max(0.5, scale + (delta < 0 ? 0.25 : -0.25)));
      diagram.dataset.scale = String(scale);
      diagram.style.transform = 'scale(' + String(scale) + ')';
      window.zoomEvents.push({
        deltaX: event.deltaX, deltaY: event.deltaY, shiftKey: event.shiftKey,
      });
    }, {passive: false});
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


#: Страница дрейфа строк меню ДЗО (регрессия HITL 2026-12-03): скрытый клон
#: оверлея перед первой строкой сдвигает nth-child позиции кнопок — записанный
#: позиционный якорь второй строки на реплее совпадает с первой, и структурный
#: победитель «успешно» кликнул бы чужую строку (тихий промах, переход ушёл в
#: чужую организацию). Классовый css общий для обеих строк; записанный текст
#: шага различает их — семантическая сверка отбрасывает победителя-чужака.
_MENU_DRIFT_PAGE: Final[str] = """<!doctype html>
<html lang="ru">
<head><meta charset="utf-8"></head>
<body style="margin:0; font-family: sans-serif;">
  <div id="menu" style="display:block; width:320px;">
    <div class="overlay-clone" style="display:none;"></div>
    <button class="switcher-row" style="display:block;width:300px;height:36px;padding:0;border:0;">
      <span class="name" style="pointer-events:none;">Первая строка</span><span class="alias" style="pointer-events:none;">алиас-1</span>
    </button>
    <button class="switcher-row" style="display:block;width:300px;height:36px;padding:0;border:0;">
      <span class="name" style="pointer-events:none;">Вторая строка</span><span class="alias" style="pointer-events:none;">алиас-2</span>
    </button>
  </div>
  <div id="result" data-clicks="0"></div>
  <script>
    document.getElementById('menu').addEventListener('click', (event) => {
      const row = event.target.closest('.switcher-row');
      if (!row) return;
      const name = row.querySelector('.name');
      const result = document.getElementById('result');
      result.textContent = name ? name.textContent : '';
      result.dataset.clicks = String(parseInt(result.dataset.clicks || '0', 10) + 1);
    });
  </script>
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
    """Локальный HTTP-сайт; сервер живёт весь модуль."""

    root = tmp_path_factory.mktemp("record-site")
    (root / "index.html").write_text(_INDEX_PAGE, encoding="utf-8")
    (root / "second.html").write_text(_SECOND_PAGE, encoding="utf-8")
    (root / "dynamic.html").write_text(_DYNAMIC_PAGE, encoding="utf-8")
    (root / "loading.html").write_text(_LOADING_PAGE, encoding="utf-8")
    (root / "spa.html").write_text(_SPA_PAGE, encoding="utf-8")
    (root / "form.html").write_text(_FORM_PAGE, encoding="utf-8")
    (root / "done.html").write_text(_DONE_PAGE, encoding="utf-8")
    (root / "alert.html").write_text(_ALERT_PAGE, encoding="utf-8")
    (root / "editing.html").write_text(_EDITING_PAGE, encoding="utf-8")
    (root / "triple-click.html").write_text(_TRIPLE_CLICK_PAGE, encoding="utf-8")
    (root / "value-cycle.html").write_text(_VALUE_CYCLE_PAGE, encoding="utf-8")
    (root / "checkbox.html").write_text(_CHECKBOX_PAGE, encoding="utf-8")
    (root / "checkbox-inline.html").write_text(_INLINE_CHECKBOX_PAGE, encoding="utf-8")
    (root / "multi-menu.html").write_text(_MULTI_MENU_PAGE, encoding="utf-8")
    (root / "text-retry.html").write_text(_TEXT_RETRY_PAGE, encoding="utf-8")
    (root / "covered-editor.html").write_text(_COVERED_EDITOR_PAGE, encoding="utf-8")
    (root / "choice-editor.html").write_text(_CHOICE_EDITOR_PAGE, encoding="utf-8")
    (root / "checkbox-editor.html").write_text(_CHECKBOX_EDITOR_PAGE, encoding="utf-8")
    (root / "hidden-choice.html").write_text(_HIDDEN_CHOICE_PAGE, encoding="utf-8")
    (root / "html-modal.html").write_text(_HTML_MODAL_PAGE, encoding="utf-8")
    (root / "native.html").write_text(_NATIVE_PAGE, encoding="utf-8")
    (root / "pointer.html").write_text(_POINTER_PAGE, encoding="utf-8")
    (root / "nested-scroll.html").write_text(_NESTED_SCROLL_PAGE, encoding="utf-8")
    (root / "field-state.html").write_text(_FIELD_STATE_PAGE, encoding="utf-8")
    (root / "zoom.html").write_text(_ZOOM_PAGE, encoding="utf-8")
    (root / "targets.html").write_text(_TARGETS_PAGE, encoding="utf-8")
    (root / "switcher.html").write_text(_SWITCHER_PAGE, encoding="utf-8")
    (root / "menu-drift.html").write_text(_MENU_DRIFT_PAGE, encoding="utf-8")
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


async def _drain_until(
    session: BrowserSession,
    predicate: Callable[[list[dict[str, object]]], bool],
    timeout_s: float = 5.0,
) -> list[dict[str, object]]:
    """Собирает факты, опрашивая накопитель до выполнения предиката; сливы
    накапливаются в порядке прибытия (чтение обнуляет накопитель)."""

    collected: list[dict[str, object]] = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        collected.extend(await session.consume_record_facts())
        if predicate(collected):
            return collected
        await asyncio.sleep(0.1)
    return collected


def _has_fact_of_type(facts: list[dict[str, object]], fact_type: str) -> bool:
    return any(fact.get("type") == fact_type for fact in facts)


async def _open_record_session(portal_url: str) -> BrowserSession:
    session = BrowserSession(portal_url, headless=True)
    try:
        await session.open(injection_mode=InjectionMode.RECORD)
    except SessionError as exc:
        await session.close()
        pytest.skip(f"системный Chrome недоступен: {exc}")
    session.confirm_login()
    return session


async def _open_replay_session(portal_url: str) -> BrowserSession:
    session = BrowserSession(portal_url, headless=True)
    try:
        await session.open()
    except SessionError as exc:
        await session.close()
        pytest.skip(f"системный Chrome недоступен: {exc}")
    session.confirm_login()
    return session


async def test_chrome_current_path_preserves_query(record_site: tuple[str, Path]) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html?_sfa-orgctx=Apexmed")
    try:
        assert await session.current_path() == "/index.html?_sfa-orgctx=Apexmed"
    finally:
        await session.close()


async def test_chrome_only_requested_reuse_preserves_current_document(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = session._page
        assert page is not None
        scenario = build_scenario(
            "/index.html",
            Viewport(width=1280, height=800),
            [Step(id="0892a0b2-1fb4-45ae-9358-e538fa34c38d", type=StepType.KEYPRESS, key="Tab")],
        )
        replayer = Replayer(session, origin, step_delay_ms=0)
        await page.evaluate("() => { window.replayMarker = 'preserved'; }")

        await replayer.run_iteration(scenario, reuse_current_start=True)
        assert await page.evaluate("() => window.replayMarker") == "preserved"

        await replayer.run_iteration(scenario)
        assert await page.evaluate("() => window.replayMarker") is None
    finally:
        await session.close()


async def test_chrome_record_barrier_retries_navigation_context_loss(
    record_site: tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Цепочка переходов может уничтожить контекст дважды подряд: барьер
    повторяет временный отказ с паузой и дожидается нового документа."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = session._page
        assert page is not None
        original_evaluate = page.evaluate
        invalidated = 0

        async def invalidate_twice(script: str, arg: object = None) -> object:
            nonlocal invalidated
            if script == "() => 0" and invalidated < 2:
                invalidated += 1
                return await original_evaluate(
                    "() => { location.href = '/second.html?invalidated="
                    + str(invalidated)
                    + "'; return new Promise(() => {}); }"
                )
            return await original_evaluate(script, arg)

        monkeypatch.setattr(page, "evaluate", invalidate_twice)

        await session.consume_record_facts()
        assert invalidated == 2
    finally:
        await session.close()


async def test_chrome_readiness_ignores_invisible_changes_and_infinite_animation(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = cast("Any", session._page)
        await page.goto(f"{origin}/dynamic.html", wait_until="commit")
        readiness = session._readiness
        assert readiness is not None
        geometry = await page.evaluate(
            """async () => {
                const spinner = document.getElementById('infinite-spinner');
                const before = spinner.getBoundingClientRect();
                await new Promise(resolve => setTimeout(resolve, 100));
                const after = spinner.getBoundingClientRect();
                return {
                    before: [before.x, before.y, before.width, before.height],
                    after: [after.x, after.y, after.width, after.height],
                    infinite: document.getAnimations().some(animation =>
                        animation.effect?.target?.id === 'infinite-spinner' &&
                        animation.effect.getComputedTiming().endTime === Infinity
                    ),
                };
            }"""
        )
        assert geometry["infinite"] is True
        assert geometry["before"] != geometry["after"]

        await readiness.wait(timeout_ms=3000)

        await page.evaluate(
            "() => setInterval(() => {"
            " document.getElementById('visible-status').textContent = String(performance.now());"
            " }, 20)"
        )
        with pytest.raises(ReadinessFailed, match="page is still changing") as error:
            await readiness.wait(timeout_ms=3000)
        assert "last visible change: div#visible-status" in str(error.value)
    finally:
        await session.close()


async def test_chrome_readiness_waits_for_visible_progress_indicator(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = cast("Any", session._page)
        await page.goto(f"{origin}/loading.html", wait_until="commit")
        readiness = session._readiness
        assert readiness is not None

        await readiness.wait(timeout_ms=3000)

        assert await page.evaluate("() => document.getElementById('content').textContent") == "Loaded"
        assert await page.evaluate("() => document.getElementById('loading')") is None
    finally:
        await session.close()


async def test_chrome_readiness_requires_paint_frames_only_when_visible(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = cast("Any", session._page)
        await page.evaluate(
            """() => {
                window.fakeHidden = true;
                Object.defineProperty(document, 'hidden', {get: () => window.fakeHidden});
                Object.defineProperty(document, 'visibilityState', {
                    get: () => window.fakeHidden ? 'hidden' : 'visible',
                });
                window.paintRequests = 0;
                window.requestAnimationFrame = () => {
                    window.paintRequests += 1;
                    return 1;
                };
            }"""
        )
        readiness = session._readiness
        assert readiness is not None

        await readiness.wait(timeout_ms=3000)

        assert await page.evaluate("() => window.paintRequests") == 0
        await page.evaluate("() => { window.fakeHidden = false; }")
        with pytest.raises(
            ReadinessFailed, match="paint frames did not arrive while document is visible"
        ):
            await readiness.wait(timeout_ms=1500)
        assert await page.evaluate("() => window.paintRequests") > 0
    finally:
        await session.close()


async def test_chrome_action_to_ready_duration_survives_full_navigation(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = cast("Any", session._page)
        await page.evaluate("() => document.getElementById('next').click()")
        facts: list[dict[str, object]] = []

        await _capture_ready_facts(session, facts)
        steps = collect_steps(facts)

        assert len(steps) == 1
        assert steps[0].type is StepType.CLICK
        assert steps[0].duration_ms is not None and steps[0].duration_ms > 0
        scenario = build_scenario("/index.html", Viewport(width=1280, height=800), steps)
        assert scenario.duration_ms == steps[0].duration_ms
        assert parse_scenario(serialize_scenario(scenario)) == scenario
    finally:
        await session.close()


async def test_chrome_record_loop_and_replay_report_duration_comparison(
    record_site: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = cast("Any", session._page)
        scheduled = False
        original_wait = session.wait_ready

        async def wait_and_schedule() -> None:
            nonlocal scheduled
            await original_wait()
            if not scheduled:
                scheduled = True
                await page.evaluate(
                    "() => setTimeout(() => document.getElementById('next').click(), 100)"
                )

        monkeypatch.setattr(session, "wait_ready", wait_and_schedule)
        commands = iter(("start", "stop", "save", "quit"))

        def fake_input(_prompt: str = "") -> str:
            try:
                command = next(commands)
            except StopIteration:
                raise EOFError from None
            if command == "stop":
                time.sleep(3.0)
            return command

        monkeypatch.setattr("builtins.input", fake_input)
        output = tmp_path / "timed.json"
        # Viewport прежнего дефолта записи: цикл получает его явно (тикет 23).
        assert await _record_loop(session, output, Viewport(width=1280, height=800)) == 0
        scenario = parse_scenario(output.read_bytes())
        assert scenario.duration_ms is not None and scenario.duration_ms > 0
        recorded = scenario.steps[0].duration_ms
        assert recorded is not None and recorded > 0
        assert recorded == scenario.duration_ms

        env = EnvProfile(
            portal_profile="test",
            portal_url=origin,
            browser_version="test",
            mode="headless",
            machine="test",
            python_version="test",
        )
        runner = BenchmarkRunner(
            Replayer(session, origin, step_delay_ms=0),
            repeat=1,
            warmup=0,
            env_profile=env,
        )
        report = await runner.run(scenario)

        assert report.outcome is Outcome.COMPLETED
        step = report.iterations[0].steps[0]
        assert step.recorded_duration_ms == recorded
        assert step.duration_delta_ms == step.duration_ms - recorded
        assert report.recorded_duration_ms == scenario.duration_ms
        assert report.duration_delta_ms == step.duration_delta_ms
        assert report.page_overrun_ms >= 0
    finally:
        await session.close()


async def test_chrome_failed_replay_report_keeps_completed_steps(
    record_site: tuple[str, Path],
    tmp_path: Path,
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = cast("Any", session._page)
        await page.evaluate("() => document.getElementById('next').click()")
        facts = await _drain_until(
            session,
            lambda collected: sum(fact.get("type") == "doc_start" for fact in collected) >= 2,
        )
        recorded_step = replace(collect_steps(facts)[0], duration_ms=1000.0)
        scenario = build_scenario(
            "/index.html",
            Viewport(width=1280, height=800),
            [
                recorded_step,
                Step(
                    id="70c8c19d-27e8-46ea-8526-a56e8efbe0f7",
                    type=StepType.CLICK,
                    targets=(Target(TargetKind.CSS, "#missing"),),
                    duration_ms=100.0,
                ),
            ],
        )
        env = EnvProfile(
            portal_profile="test",
            portal_url=origin,
            browser_version="test",
            mode="headless",
            machine="test",
            python_version="test",
        )
        runner = BenchmarkRunner(
            Replayer(session, origin, step_delay_ms=0, step_timeout_ms=100),
            repeat=1,
            warmup=0,
            env_profile=env,
        )

        report = await runner.run(scenario)
        output = tmp_path / "failed.json"
        write_report(report, output)
        restored = parse_report(output.read_bytes())

        assert restored.outcome is Outcome.FAILED
        assert restored.reason is not None
        assert "; состояние страницы: {" in restored.reason
        assert '"ready_state": "complete"' in restored.reason
        assert '"progress_indicators": 0' in restored.reason
        assert len(restored.iterations) == 1
        iteration = restored.iterations[0]
        assert [step.step_number for step in iteration.steps] == [1]
        step = iteration.steps[0]
        assert step.duration_ms > 0
        assert step.recorded_duration_ms == 1000.0
        assert step.duration_delta_ms == step.duration_ms - 1000.0
        assert iteration.recorded_duration_ms == 1000.0
        assert iteration.duration_delta_ms == step.duration_delta_ms
        assert restored.duration_ms == step.duration_ms
        assert restored.recorded_duration_ms == 1000.0
        assert restored.duration_delta_ms == step.duration_delta_ms
    finally:
        await session.close()


async def test_chrome_click_before_full_navigation_is_recorded_and_replayed(
    record_site: tuple[str, Path],
) -> None:
    """AC пули: клик по ссылке непосредственно перед полной навигацией попадает
    в файл (capture-доставка R-9); сценарий строгим разбором валиден и
    реплеится без правок."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = session._page  # доступ к грани страницы из теста; публичного ацессора нет
        assert page is not None
        # start_path фиксируется на момент start — до действий пользователя.
        start_path = await session.current_path()
        assert start_path == "/index.html"
        rect = await page.evaluate(
            "() => { const r = document.getElementById('next')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        center_x, center_y = float(rect[0]), float(rect[1])
        # Живой клик пользователя: capture-слушатель инъекции доставит событие
        # раньше обработчика перехода; полная навигация следует за кликом.
        mouse = page.mouse
        await mouse.move(center_x, center_y)
        await mouse.down()
        await mouse.up()

        facts = await _drain_until(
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
        await Replayer(session, origin, step_delay_ms=0).run_iteration(reparsed)
        final_path = await session.current_path()
        assert final_path == "/second.html"
    finally:
        await session.close()


async def test_chrome_spa_click_is_classified_spa(record_site: tuple[str, Path]) -> None:
    """SPA-переход после клика классифицируется spa по наблюдаемому исходу
    (SPA-биндинг, AD-5); синтетических переходов от инъекции нет."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/spa.html")
    try:
        page = session._page
        assert page is not None
        rect = await page.evaluate(
            "() => { const r = document.getElementById('push')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        mouse = page.mouse
        await mouse.move(float(rect[0]), float(rect[1]))
        await mouse.down()
        await mouse.up()

        facts = await _drain_until(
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
        count = await page.evaluate("() => window.__fbgSpaCount ?? 0")
        assert count == 1
    finally:
        await session.close()


async def _keyboard_type(session: BrowserSession, text: str) -> None:
    """Живая печать по сфокусированному элементу. Посимвольный type есть только
    у настоящей клавиатуры playwright (грань PortalPage несёт лишь press —
    реплей печатает enter_text'ом), поэтому тест обращается к странице напрямую.

    """

    page = cast("Any", session._page)
    assert page is not None
    await page.keyboard.type(text)


async def _mouse_click_center(session: BrowserSession, selector: str) -> None:
    """Живой клик мышью по центру элемента (образец существующих тестов пули)."""

    page = session._page
    assert page is not None
    rect = await page.evaluate(
        f"() => {{ const r = document.querySelector({selector!r})"
        ".getBoundingClientRect();"
        " return [r.x + r.width / 2, r.y + r.height / 2]; }"
    )
    assert isinstance(rect, list) and len(rect) == 2
    center_x, center_y = float(rect[0]), float(rect[1])
    mouse = page.mouse
    await mouse.move(center_x, center_y)
    await mouse.down()
    await mouse.up()


async def _wait_for_path(session: BrowserSession, expected: str, timeout_s: float = 5.0) -> None:
    """Ждёт pathname без query (навигация от keypress реплея асинхронна:
    keyboard.press не ждёт сабмита формы, в отличие от locator.click)."""

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if (await session.current_path()).split("?", 1)[0] == expected:
                return
        except Exception:
            pass  # контекст исполнения пересоздаётся навигацией — опрос продолжается
        await asyncio.sleep(0.1)
    raise AssertionError(f"страница не пришла на {expected}")


async def test_chrome_typing_is_coalesced_and_password_masked(record_site: tuple[str, Path]) -> None:
    """AC пули по вводу: живая печать в форму логина — периоды фокуса дают шаги
    type, Enter даёт отдельный keypress с исходом навигации, пароль в файле —
    только MASKED_VALUE; сохранённый сценарий строгим разбором валиден и
    реплеится без правок: поля заполняются (пароль маркером дословно), форма
    сабмитится."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/form.html")
    try:
        page = session._page
        assert page is not None
        start_path = await session.current_path()
        assert start_path == "/form.html"

        await _mouse_click_center(session, "#login")
        await _keyboard_type(session, "admin")
        await _mouse_click_center(session, "#pass")
        await _keyboard_type(session, _SECRET)
        await page.keyboard.press("Enter")

        # Ждём второй doc_start: первый — анонс начального документа form.html,
        # второй — документ после сабмита; иначе слив может завершиться до
        # навигации и исход keypress остался бы неклассифицированным.
        facts = await _drain_until(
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
        await Replayer(session, origin, step_delay_ms=0).run_iteration(reparsed)
        await _wait_for_path(session, "/done.html")
        search = await page.evaluate("() => location.search")
        assert isinstance(search, str)
        assert "u=admin" in search
        # Пароль введён маркером дословно — подстановка схемы v1, не секрет.
        assert "p=__FBG_MASKED__" in search
    finally:
        await session.close()


async def test_chrome_tab_splits_fields_without_navigation(record_site: tuple[str, Path]) -> None:
    """Матрица «Esc/Tab» живой записью: Tab закрывает type и даёт отдельный
    keypress без навигации; следующее поле пишется в свой type (цель по
    placeholder); клик мимо полей закрывает ввод и теперь тоже записывается —
    css-путь (D-1) опознал classless div, ранее невидимый для сборщика."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/form.html")
    try:
        page = session._page
        assert page is not None

        await _mouse_click_center(session, "#login")
        await _keyboard_type(session, "первый")
        await page.keyboard.press("Tab")
        await _keyboard_type(session, "второй")
        await _mouse_click_center(session, "#blank")  # клик мимо полей уводит фокус

        facts = await _drain_until(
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
        await session.close()


async def test_chrome_ownerless_navigation_gives_navigate_step_and_replays(
    record_site: tuple[str, Path],
) -> None:
    """Матрица «адресная строка / назад-вперёд» живой записью: кросс-документный
    переход без записанного действия (оформлен пере-открытием страницы
    существующим методом грани session.goto — адресная строка headless-клику
    недоступна) даёт navigate с путём нового документа; поток фактов собирается
    с момента открытия сессии — ведущий doc_start означает начало записи и
    navigate не создаёт. Сценарий строгим разбором валиден и реплеится: goto
    с ожиданием полной готовности страницы (AC пули)."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        # Факты с момента открытия сессии: первый doc_start — анонс стартового
        # документа (начало записи); его переход ещё ничем не учтён.
        collected: list[dict[str, object]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not _has_fact_of_type(
            collected, "doc_start"
        ):
            collected.extend(await session.consume_record_facts())
            await asyncio.sleep(0.1)
        assert sum(1 for f in collected if f.get("type") == "doc_start") == 1, (
            f"ожидался только анонс стартового документа до перехода: {collected}"
        )
        # Живой кросс-документный переход без записанного действия.
        await session.goto(f"{origin}/second.html")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not any(
            f.get("type") == "doc_start" and f.get("path") == "/second.html"
            for f in collected
        ):
            collected.extend(await session.consume_record_facts())
            await asyncio.sleep(0.1)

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

        await Replayer(session, origin, step_delay_ms=0).run_iteration(reparsed)
        assert await session.current_path() == "/second.html"
    finally:
        await session.close()


async def test_chrome_native_alert_records_user_accept_as_dialog_step(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/alert.html")
    try:
        page = cast("Any", session._page)
        page.once("dialog", lambda dialog: dialog.accept())
        await _mouse_click_center(session, "#alerter")

        facts = await _drain_until(session, lambda c: _has_fact_of_type(c, "dialog_result"))

        assert [fact for fact in facts if fact.get("type") == "dialog"] == [
            {"type": "dialog", "method": "alert"}
        ]
        steps = collect_steps(facts)
        assert [step.type for step in steps] == [StepType.CLICK, StepType.DIALOG]
        assert steps[1].key == "Enter"
        assert "Диалог во время записи" not in serialize_scenario(
            build_scenario("/alert.html", Viewport(width=1280, height=800), steps)
        )
        assert await page.evaluate("() => 1") == 1
    finally:
        await session.close()


async def test_chrome_cell_double_click_and_contenteditable_record_and_replay(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/editing.html")
    try:
        page = cast("Any", session._page)
        await page.dblclick("#cell")
        await page.keyboard.press("Control+A")
        await page.keyboard.type("temporary")
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.click("#note")
        await page.keyboard.type("plain text")
        facts = await _drain_until(
            session,
            lambda c: any(
                fact.get("type") == "field_input" and fact.get("value") == "plain text"
                for fact in c
            ),
        )

        steps = collect_steps(facts)
        assert [step.type for step in steps] == [
            StepType.DOUBLE_CLICK,
            StepType.TYPE,
            StepType.CLICK,
            StepType.TYPE,
        ]
        assert steps[1].value == ""
        assert steps[3].value == "plain text"
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario("/editing.html", Viewport(width=1280, height=800), steps)
            )
        )
        assert scenario.schema_version == 8
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/editing.html")
    try:
        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)
        page = cast("Any", session._page)
        assert await page.evaluate("() => window.cellDoubleClicks") == 1
        assert await page.evaluate("() => window.cellClicks") == 2
        assert await page.evaluate("() => document.getElementById('cell').textContent") == ""
        assert await page.evaluate("() => document.getElementById('note').innerText") == "plain text"
    finally:
        await session.close()


async def test_chrome_triple_click_records_extra_click_and_replays_three_clicks(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/triple-click.html")
    try:
        page = cast("Any", session._page)
        await page.click("#switcher", click_count=3)
        facts = await _drain_until(
            session,
            lambda c: any(
                fact.get("type") == "click" and fact.get("detail") == 3
                for fact in c
            )
            and _has_fact_of_type(c, "dblclick"),
        )

        click_facts = [fact for fact in facts if fact.get("type") == "click"]
        assert [fact.get("detail") for fact in click_facts] == [1, 3]
        steps = collect_steps(facts)
        assert [step.type for step in steps] == [
            StepType.DOUBLE_CLICK,
            StepType.CLICK,
        ]
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario(
                    "/triple-click.html",
                    Viewport(width=1280, height=800),
                    steps,
                )
            )
        )
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/triple-click.html")
    try:
        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)
        page = cast("Any", session._page)
        assert await page.evaluate("() => window.switcherClicks") == 3
    finally:
        await session.close()


async def test_chrome_covered_textarea_double_click_targets_cell_then_fills(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/covered-editor.html")
    try:
        target = Target(TargetKind.CSS, "textarea.text-area.focus-element")
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario(
                    "/covered-editor.html",
                    Viewport(width=1280, height=800),
                    [
                        Step(
                            id="ab977e0f-c07c-4996-a58e-b556578ad768",
                            type=StepType.DOUBLE_CLICK,
                            targets=(target,),
                        ),
                        Step(
                            id="ad58a20d-857c-4c4c-a7a6-e69c396ba1dc",
                            type=StepType.TYPE,
                            targets=(target,),
                            value="6",
                        ),
                    ],
                )
            )
        )

        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)

        page = cast("Any", session._page)
        assert await page.evaluate("() => window.cellDoubleClicks") == 1
        assert await page.locator("textarea").input_value() == "6"
    finally:
        await session.close()


async def test_chrome_covered_textarea_type_reactivates_cell_then_fills(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/covered-editor.html")
    try:
        target = Target(TargetKind.CSS, "textarea.text-area.focus-element")
        scenario = build_scenario(
            "/covered-editor.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="b76dd27e-a12a-4e4b-aeb1-4b94a2195276",
                    type=StepType.TYPE,
                    targets=(target,),
                    value="6",
                )
            ],
        )

        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)

        page = cast("Any", session._page)
        assert await page.evaluate("() => window.cellDoubleClicks") == 1
        assert await page.locator("textarea").input_value() == "6"
    finally:
        await session.close()


async def test_chrome_before_after_value_and_text_alias_cycle(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/value-cycle.html")
    try:
        page = cast("Any", session._page)
        await page.click("#cell")
        await page.keyboard.press("Control+A")
        await page.keyboard.type("6")
        facts = await _drain_until(
            session,
            lambda collected: any(
                fact.get("type") == "field_input" and fact.get("value") == "6"
                for fact in collected
            ),
        )
        type_step = next(step for step in collect_steps(facts) if step.type is StepType.TYPE)
        assert type_step.before_value == "4"
        activation = Step(
            id="68c0e47f-a9c0-4c62-a6bc-c21f92a3f840",
            type=StepType.DOUBLE_CLICK,
            targets=(Target(TargetKind.TEXT, "4"), Target(TargetKind.CSS, "#cell")),
        )
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario(
                    "/value-cycle.html",
                    Viewport(width=1280, height=800),
                    [activation, type_step],
                )
            )
        )
        assert scenario.schema_version == 8
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/value-cycle.html")
    try:
        replayer = Replayer(session, origin, step_delay_ms=0)
        page = cast("Any", session._page)
        for expected in ("6", "4", "6"):
            await replayer.run_iteration(scenario, reuse_current_start=True)
            assert await page.evaluate("() => document.getElementById('cell').innerText") == expected
        assert await page.evaluate("() => window.cellDoubleClicks") == 3
    finally:
        await session.close()


async def test_chrome_nested_checkbox_uses_semantic_label_after_layout_change(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/checkbox.html")
    try:
        page = cast("Any", session._page)
        await page.click("#red")
        facts = await _drain_until(session, lambda collected: _has_fact_of_type(collected, "click"))
        click_step = next(step for step in collect_steps(facts) if step.type is StepType.CLICK)
        assert click_step.targets[0] == Target(TargetKind.LABEL, "Красный")
        scenario = build_scenario(
            "/checkbox.html", Viewport(width=1280, height=800), [click_step]
        )
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/checkbox.html")
    try:
        page = cast("Any", session._page)
        await page.evaluate(
            """() => {
                const options = document.getElementById('options');
                options.appendChild(options.children[0]);
                document.getElementById('red').checked = false;
            }"""
        )
        await Replayer(session, origin, step_delay_ms=0).run_iteration(
            scenario, reuse_current_start=True
        )
        assert await page.evaluate("() => document.getElementById('red').checked") is True
    finally:
        await session.close()


async def test_chrome_inline_checkbox_records_factual_states(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/checkbox-inline.html")
    try:
        page = cast("Any", session._page)
        all_facts: list[dict[str, object]] = []

        async def click_and_click_facts(action: Any) -> list[dict[str, object]]:
            await action()
            facts = await _drain_until(
                session,
                lambda collected: any(
                    fact.get("type") == "click"
                    and fact.get("editor_css_path") is not None
                    for fact in collected
                ),
            )
            all_facts.extend(facts)
            return [
                fact
                for fact in facts
                if fact.get("type") == "click"
                and fact.get("editor_css_path") is not None
            ]

        first = await click_and_click_facts(lambda: page.click("#smile"))
        assert len(first) == 1
        assert (
            first[0].get("css"),
            first[0].get("choice_before"),
            first[0].get("choice_value"),
        ) == ("input.checkbox.focus-element", "false", "true")
        assert await page.locator("#smile").is_checked() is True

        second = await click_and_click_facts(lambda: page.click("#smile"))
        assert len(second) == 1
        assert (
            second[0].get("css"),
            second[0].get("choice_before"),
            second[0].get("choice_value"),
        ) == ("input.checkbox.focus-element", "true", "false")
        assert await page.locator("#smile").is_checked() is False

        third = await click_and_click_facts(
            lambda: page.locator("#cell label.wrapper").click()
        )
        assert len(third) == 1
        assert (
            third[0].get("css"),
            third[0].get("choice_before"),
            third[0].get("choice_value"),
        ) == ("label.wrapper", "false", "true")
        assert await page.locator("#smile").is_checked() is True

        steps = collect_steps(all_facts)
        click_steps = [step for step in steps if step.type is StepType.CLICK]
        assert [(step.before_value, step.value) for step in click_steps] == [
            ("false", "true"),
            ("true", "false"),
            ("false", "true"),
        ]
        scenario = build_scenario(
            "/checkbox-inline.html", Viewport(width=1280, height=800), steps
        )
        editor = next(ed for ed in scenario.editors if ed.id == click_steps[0].editor)
        assert [(change.before, change.after) for change in editor.history] == [
            ("false", "true"),
            ("true", "false"),
            ("false", "true"),
        ]
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/checkbox-inline.html")
    try:
        page = cast("Any", session._page)
        await page.evaluate("() => { document.getElementById('smile').checked = true; }")
        replayer = Replayer(session, origin, step_delay_ms=0)
        for iteration, expected in ((0, False), (1, True), (2, False)):
            await replayer.run_iteration(
                scenario, reuse_current_start=True, iteration=iteration
            )
            assert await page.locator("#smile").is_checked() is expected
    finally:
        await session.close()


async def test_chrome_ambiguous_open_list_uses_recorded_structural_target(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/multi-menu.html")
    try:
        scenario = build_scenario(
            "/multi-menu.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="a1d44c3a-88a2-4d69-aef0-b1e0b1b46b32",
                    type=StepType.CLICK,
                    targets=(
                        Target(TargetKind.LABEL, "Открыть список"),
                        Target(TargetKind.CSS, "body > button:nth-child(3)"),
                    ),
                )
            ],
        )

        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)

        page = cast("Any", session._page)
        assert await page.evaluate("() => document.getElementById('menu-second').hidden") is False
        assert await page.evaluate("() => document.getElementById('menu-first').hidden") is True
    finally:
        await session.close()


async def test_chrome_text_timeout_retries_uncovered_visible_match(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/text-retry.html")
    try:
        scenario = build_scenario(
            "/text-retry.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="dca0cf61-f17d-4b57-a6c0-30a11b4fa6e4",
                    type=StepType.CLICK,
                    targets=(Target(TargetKind.TEXT, "ванильное"),),
                )
            ],
        )

        await Replayer(session, origin, step_delay_ms=0, step_timeout_ms=100).run_iteration(
            scenario
        )

        assert session._page is not None
        assert await session._page.evaluate("() => window.choiceClicks") == 1
    finally:
        await session.close()


async def test_chrome_timeout_reports_disabled_state_without_page_text(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/text-retry.html")
    try:
        scenario = build_scenario(
            "/text-retry.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="a2b8c91b-e4d9-4f5e-97e7-2f8e5c47f3f2",
                    type=StepType.CLICK,
                    targets=(Target(TargetKind.CSS, "button:disabled"),),
                )
            ],
        )

        with pytest.raises(RunAborted) as error:
            await Replayer(session, origin, step_delay_ms=0, step_timeout_ms=100).run_iteration(
                scenario
            )

        assert '"disabled": true' in str(error.value)
        assert '"cover"' in str(error.value)
    finally:
        await session.close()


async def test_chrome_hidden_radio_replays_through_visible_label(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/hidden-choice.html")
    try:
        scenario = build_scenario(
            "/hidden-choice.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="d6b7d63e-7e1e-46b4-a8f8-f9e0e17e6a74",
                    type=StepType.CLICK,
                    targets=(
                        Target(TargetKind.LABEL, "ванильное"),
                        Target(TargetKind.CSS, "input.radio"),
                        Target(TargetKind.CSS, "body > input"),
                    ),
                )
            ],
        )

        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)

        page = cast("Any", session._page)
        assert await page.evaluate("() => document.getElementById('vanilla').checked") is True
    finally:
        await session.close()


async def test_chrome_choice_editor_records_once_and_cycles_on_replay(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/choice-editor.html")
    try:
        page = cast("Any", session._page)
        await page.dblclick("#cell")
        await page.locator('label[for="chocolate"]').click()
        await page.dblclick("#cell")
        await page.locator('label[for="vanilla"]').click()
        facts = await _drain_until(
            session,
            lambda collected: sum(
                fact.get("type") == "click" and fact.get("choice_value") is not None
                for fact in collected
            )
            >= 2,
        )
        steps = collect_steps(facts)
        choices = [step for step in steps if step.value in {"ванильное", "шоколадное"}]
        assert [step.value for step in choices] == ["шоколадное", "ванильное"]
        assert len({step.editor for step in choices}) == 1
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario("/choice-editor.html", Viewport(width=1280, height=800), steps)
            )
        )
        assert scenario.schema_version == 8
        assert [
            (change.before, change.after) for change in scenario.editors[0].history
        ] == [("ванильное", "шоколадное"), ("шоколадное", "ванильное")]
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/choice-editor.html")
    try:
        page = cast("Any", session._page)
        replayer = Replayer(session, origin, step_delay_ms=0, step_timeout_ms=500)
        for count in (1, 2, 3):
            await replayer.run_iteration(scenario, reuse_current_start=True)
            assert await page.evaluate("() => window.choiceHistory") == [
                "шоколадное", "ванильное"
            ] * count
            assert await page.locator("#cell").text_content() == "ванильное"
            assert await page.locator("#menu").is_hidden()
        assert [
            (change.before, change.after) for change in scenario.editors[0].history
        ] == [("ванильное", "шоколадное"), ("шоколадное", "ванильное")]
    finally:
        await session.close()


async def test_chrome_checkbox_editor_records_option_identity_chain(
    record_site: tuple[str, Path],
) -> None:
    """2.26/AC1: контрол-чекбокс в поповере — это опция списка, а не булев
    переключатель ячейки. В историю попадает имя выбранного значения, повтор
    ходит по цепочке имён и разрешает шаг по text-идентичности опции."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/checkbox-editor.html")
    try:
        page = cast("Any", session._page)
        await page.dblclick("#cell")
        await page.locator('label[for="red"]').click()
        await page.dblclick("#cell")
        await page.locator('label[for="green"]').click()
        facts = await _drain_until(
            session,
            lambda collected: sum(
                fact.get("type") == "click"
                and fact.get("choice_value") in {"Красный", "Зеленый"}
                for fact in collected
            )
            >= 2,
        )
        steps = collect_steps(facts)
        choices = [step for step in steps if step.type is StepType.CLICK]
        assert len(choices) == 2
        assert [(step.before_value, step.value) for step in choices] == [
            ("Зеленый", "Красный"),
            ("Красный", "Зеленый"),
        ]
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario("/checkbox-editor.html", Viewport(width=1280, height=800), steps)
            )
        )
        assert [
            (change.before, change.after) for change in scenario.editors[0].history
        ] == [("Зеленый", "Красный"), ("Красный", "Зеленый")]
        replayer = Replayer(session, origin, step_delay_ms=0, step_timeout_ms=500)

        await replayer.run_iteration(scenario, reuse_current_start=True, iteration=0)
        assert await page.locator("#cell").text_content() == "Зеленый"
        assert await page.locator("#green").is_checked() is True
        assert await page.locator("#red").is_checked() is False
        await replayer.run_iteration(scenario, reuse_current_start=True, iteration=1)
        assert await page.locator("#cell").text_content() == "Зеленый"
        assert await page.locator("#green").is_checked() is True
        assert await page.locator("#red").is_checked() is False
    finally:
        await session.close()


async def test_chrome_chip_observer_tracks_multi_single_and_empty_state(
    record_site: tuple[str, Path],
) -> None:
    """Наблюдатель чипов эмитит editor_state не только для набора из двух и
    более чипов, но и при переходе к одиночному чипу и пустоте — конечное
    состояние ячейки не остаётся устаревшим мульти-набором."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/index.html")
    try:
        page = cast("Any", session._page)
        await page.evaluate(
            """() => {
              const cell = document.createElement('div');
              cell.id = 'color';
              cell.className = 'cell_editable';
              for (const text of ['Белый', 'Синий']) {
                const chip = document.createElement('span');
                chip.className = 'selected-item';
                chip.textContent = text;
                const cross = document.createElement('i');
                cross.className = 'mdi-close-circle';
                chip.appendChild(cross);
                cell.appendChild(chip);
              }
              document.body.appendChild(cell);
            }"""
        )
        facts = await _drain_until(
            session, lambda c: any(f.get("type") == "editor_state" for f in c)
        )
        states = [f for f in facts if f.get("type") == "editor_state"]
        assert states[-1]["editor_values"] == ["Белый", "Синий"]

        await page.evaluate(
            """() => {
              document.querySelector('#color .selected-item').remove();
            }"""
        )
        facts = await _drain_until(
            session, lambda c: any(f.get("type") == "editor_state" for f in c)
        )
        states = [f for f in facts if f.get("type") == "editor_state"]
        assert states[-1]["editor_values"] == "Синий"

        await page.evaluate(
            """() => {
              document.getElementById('color').replaceChildren();
            }"""
        )
        facts = await _drain_until(
            session, lambda c: any(f.get("type") == "editor_state" for f in c)
        )
        states = [f for f in facts if f.get("type") == "editor_state"]
        assert states[-1]["editor_values"] == ""
    finally:
        await session.close()


@pytest.mark.parametrize("choice", ["ok", "cancel"])
async def test_chrome_html_modal_choice_replays_as_ordinary_clicks(
    record_site: tuple[str, Path], choice: str
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/html-modal.html")
    try:
        page = cast("Any", session._page)
        await page.click("#open")
        await page.click(f"#{choice}")
        facts = await _drain_until(
            session, lambda c: sum(fact.get("type") == "click" for fact in c) >= 2
        )
        steps = collect_steps(facts)
        assert [step.type for step in steps if step.type is not StepType.HOVER] == [
            StepType.CLICK,
            StepType.CLICK,
        ]
        assert all(step.type is not StepType.DIALOG for step in steps)
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario("/html-modal.html", Viewport(width=1280, height=800), steps)
            )
        )
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/html-modal.html")
    try:
        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)
        page = cast("Any", session._page)
        assert await page.evaluate("() => document.getElementById('choice').textContent") == choice
        assert await page.evaluate("() => document.getElementById('modal').hidden") is True
    finally:
        await session.close()


async def test_chrome_native_confirm_prompt_and_dismiss_record_and_replay(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/native.html")
    try:
        page = cast("Any", session._page)
        page.once("dialog", lambda dialog: dialog.accept())
        await page.click("#confirm")
        page.once("dialog", lambda dialog: dialog.accept(""))
        await page.click("#prompt")
        page.once("dialog", lambda dialog: dialog.dismiss())
        await page.click("#dismiss")
        facts = await _drain_until(
            session,
            lambda c: sum(fact.get("type") == "dialog_result" for fact in c) >= 3,
        )

        steps = collect_steps(facts)
        assert [step.type for step in steps] == [
            StepType.CLICK,
            StepType.DIALOG,
            StepType.CLICK,
            StepType.DIALOG,
            StepType.CLICK,
            StepType.DIALOG,
        ]
        assert [steps[index].key for index in (1, 3, 5)] == ["Enter", "Enter", "Escape"]
        assert steps[3].value == ""
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario("/native.html", Viewport(width=1280, height=800), steps)
            )
        )
        assert scenario.schema_version == 8
        assert "secret message" not in serialize_scenario(scenario)
    finally:
        await session.close()

    session = await _open_replay_session(f"{origin}/native.html")
    try:
        env = EnvProfile(
            portal_profile="test",
            portal_url=origin,
            browser_version="test",
            mode="headless",
            machine="test",
            python_version="test",
        )
        report = await BenchmarkRunner(
            Replayer(session, origin, step_delay_ms=0, step_timeout_ms=2000),
            repeat=1,
            warmup=0,
            env_profile=env,
        ).run(scenario)
        assert report.outcome is Outcome.COMPLETED
        assert json.loads(serialize_report(report))["report_version"] == 2
        page = cast("Any", session._page)
        assert await page.evaluate("() => window.nativeResults") == {
            "confirm": True,
            "prompt": "",
            "dismiss": False,
        }
    finally:
        await session.close()


async def test_chrome_async_dialog_is_consumed_after_trigger_returns(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/native.html")
    try:
        scenario = build_scenario(
            "/native.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="e663a7a2-99a3-4936-b539-e828a80c755c",
                    type=StepType.CLICK,
                    targets=(Target(TargetKind.TEST_ID, "native-async"),),
                ),
                Step(
                    id="aa119c62-56f4-428b-baa7-f7b413f57327",
                    type=StepType.DIALOG,
                    key="Enter",
                ),
            ],
        )

        await Replayer(session, origin, step_delay_ms=0, step_timeout_ms=1000).run_iteration(
            scenario
        )

        page = cast("Any", session._page)
        assert await page.evaluate("() => window.nativeResults.async") is True
    finally:
        await session.close()


async def test_chrome_missing_dialog_report_keeps_completed_steps(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/native.html")
    try:
        scenario = build_scenario(
            "/native.html",
            Viewport(width=1280, height=800),
            [
                Step(id="b5fd2ce2-24d0-4c5b-a6aa-c4a708cf64a8", type=StepType.KEYPRESS, key="Tab"),
                Step(
                    id="f5c75670-f827-4f27-8a25-0f47ca326c05",
                    type=StepType.CLICK,
                    targets=(Target(TargetKind.TEST_ID, "native-noop"),),
                ),
                Step(id="f3e6b4d0-2830-485b-a4a5-e3b502b8f06d", type=StepType.DIALOG, key="Enter"),
            ],
        )
        env = EnvProfile(
            portal_profile="test",
            portal_url=origin,
            browser_version="test",
            mode="headless",
            machine="test",
            python_version="test",
        )
        report = await BenchmarkRunner(
            Replayer(session, origin, step_delay_ms=0, step_timeout_ms=1000),
            repeat=1,
            warmup=0,
            env_profile=env,
        ).run(scenario)

        assert report.outcome is Outcome.FAILED
        assert report.reason is not None and "не открылся" in report.reason
        assert [step.step_number for step in report.iterations[0].steps] == [1]
    finally:
        await session.close()


async def test_chrome_unexpected_dialog_fails_without_auto_dismiss(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/native.html")
    try:
        scenario = build_scenario(
            "/native.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="cbe1b3a9-c120-4413-a54c-89ea49c8244f",
                    type=StepType.CLICK,
                    targets=(Target(TargetKind.TEST_ID, "native-confirm"),),
                )
            ],
        )
        started = time.monotonic()
        with pytest.raises(RunAborted) as err:
            await Replayer(session, origin, step_delay_ms=0, step_timeout_ms=1000).run_iteration(
                scenario
            )

        assert time.monotonic() - started < 10
        assert "неожиданный" in str(err.value)
        assert "secret message" not in str(err.value)
    finally:
        await session.close()


async def test_chrome_vertical_wheel_does_not_duplicate_nested_horizontal_scroller(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/nested-scroll.html")
    try:
        page = cast("Any", session._page)
        await page.evaluate(
            """() => {
                document.getElementById('inner').dispatchEvent(
                    new WheelEvent('wheel', {bubbles: true, deltaY: 100}),
                );
                const outer = document.getElementById('outer');
                outer.scrollTop = 100;
                outer.dispatchEvent(new Event('scroll'));
            }"""
        )
        facts = await session.consume_record_facts()

        assert await page.evaluate("() => document.getElementById('outer').scrollTop") == 100
        assert sum(fact.get("type") == "wheel" for fact in facts) == 1
        assert [fact for fact in facts if fact.get("type") == "scroll"] == []
    finally:
        await session.close()


async def test_chrome_field_state_classes_survive_record_and_replay(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/field-state.html")
    try:
        page = cast("Any", session._page)
        await page.click("#field")
        await page.click("#all-option")
        facts = await _drain_until(
            session,
            lambda collected: sum(
                fact.get("type") == "click" for fact in collected
            )
            >= 2,
        )
        click_steps = [
            step for step in collect_steps(facts) if step.type is StepType.CLICK
        ]
        assert len(click_steps) == 2
        assert click_steps[0].targets[0] == Target(
            TargetKind.CSS,
            "div.v-field.v-field--appended.v-field--center-affix.v-theme--light",
        )
        await page.evaluate(
            """() => {
                document.getElementById('field').className =
                    'v-field v-field--appended v-field--center-affix v-theme--light';
                document.getElementById('all-option')?.remove();
                window.fieldClicks = 0;
                window.selected = '';
            }"""
        )
        scenario = build_scenario(
            "/field-state.html",
            Viewport(width=1280, height=800),
            click_steps,
        )

        await Replayer(
            session, origin, step_delay_ms=0, step_timeout_ms=200
        ).run_iteration(scenario, reuse_current_start=True)

        assert await page.evaluate("() => window.fieldClicks") == 1
        assert await page.evaluate("() => window.selected") == "all"
    finally:
        await session.close()


async def test_chrome_native_select_reverses_and_repeats(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/pointer.html")
    try:
        page = cast("Any", session._page)
        await page.focus("#city")
        await page.select_option("#city", "msk")
        facts = await _drain_until(session, lambda c: _has_fact_of_type(c, "select"))
        steps = collect_steps(facts)
        scenario = parse_scenario(
            serialize_scenario(
                build_scenario("/pointer.html", Viewport(width=1280, height=800), steps)
            )
        )
        assert scenario.editors[0].history[0].before == ""
        replayer = Replayer(session, origin, step_delay_ms=0, step_timeout_ms=500)

        await replayer.run_iteration(scenario, reuse_current_start=True)
        assert await page.locator("#city").input_value() == ""
        await replayer.run_iteration(scenario, reuse_current_start=True)
        assert await page.locator("#city").input_value() == "msk"
    finally:
        await session.close()


async def test_chrome_pointer_actions_are_recorded_and_replayed(
    record_site: tuple[str, Path],
) -> None:
    """Запись и replay покрывают select, hover, оконный scroll и обе оси
    прокрутки контейнера: обычный wheel по вертикали и Shift+wheel по горизонтали."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/pointer.html")
    try:
        # Грань Any: живые page.select_option и mouse.wheel шире протокола
        # PortalPage (образец _keyboard_type).
        page = cast("Any", session._page)
        assert page is not None
        start_path = await session.current_path()
        assert start_path == "/pointer.html"

        # 1. Выбор опции нативного select — живой change от select_option.
        await page.focus("#city")
        await page.select_option("#city", "msk")
        facts = await _drain_until(session, lambda c: _has_fact_of_type(c, "select"))
        assert _has_fact_of_type(facts, "select"), f"факт select потерян: {facts}"

        # 2. Обычный wheel прокручивает контейнер по вертикали, Shift+wheel —
        # по горизонтали. Последовательные wheel-события образуют одну серию.
        rect = await page.evaluate(
            "() => { const r = document.getElementById('scroller')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        await page.mouse.move(float(rect[0]), float(rect[1]))
        await page.mouse.wheel(0, 80)
        facts.extend(
            await _drain_until(
                session,
                lambda c: any(
                    fact.get("type") == "wheel" and fact.get("test_id") == "scroll-area"
                    for fact in c
                ),
            )
        )
        await page.keyboard.down("Shift")
        try:
            await page.mouse.wheel(0, 120)
        finally:
            await page.keyboard.up("Shift")
        facts.extend(
            await _drain_until(
                session,
                lambda c: any(
                    fact.get("type") == "wheel"
                    and fact.get("test_id") == "scroll-area"
                    and fact.get("shift") is True
                    for fact in c
                ),
            )
        )
        await asyncio.sleep(0.4)
        facts.extend(await session.consume_record_facts())

        # 3. Наведение на зону: обработчик страницы показывает метку.
        rect = await page.evaluate(
            "() => { const r = document.getElementById('zone')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        mouse = page.mouse
        await mouse.move(float(rect[0]), float(rect[1]))

        # 4. Оконная прокрутка колёсиком: курсор над зоной (не над контейнером);
        # небольшой сдвиг — зона остаётся под неподвижным курсором после
        # прокрутки, Chrome не пересчитывает hover-состояние (иначе транзитный
        # mouseover по пролетающему контенту css-путём D-1 перебил бы цель
        # серии наведения).
        await page.mouse.wheel(0, 20)
        facts.extend(
            await _drain_until(
                session,
                lambda c: any(
                    fact.get("type") == "wheel" and fact.get("test_id") == "hover-zone"
                    for fact in c
                ),
            )
        )
        await asyncio.sleep(0.6)
        await page.evaluate("() => window.scrollTo(0, 40)")
        facts.extend(
            await _drain_until(
                session,
                lambda c: any(
                    fact.get("type") == "scroll" and fact.get("test_id") is None
                    for fact in c
                ),
            )
        )
        await page.mouse.move(1200, 750)
        rect = await page.evaluate(
            "() => { const r = document.getElementById('zone')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        await page.mouse.move(float(rect[0]), float(rect[1]))
        await asyncio.sleep(0.2)
        facts.extend(await session.consume_record_facts())

        types = [fact.get("type") for fact in facts]
        assert "hover" in types, f"факт hover потерян: {facts}"
        assert types.count("wheel") >= 3, f"факты wheel потеряны: {facts}"
        assert types.count("scroll") == 1, f"лишние нативные scroll после wheel: {facts}"
        assert types.count("doc_start") == 1  # только анонс стартового документа
        select_facts = [f for f in facts if f.get("type") == "select"]
        assert select_facts[0].get("value") == "msk"
        assert select_facts[0].get("before_value") == ""
        assert select_facts[0].get("test_id") == "city-select"

        steps = collect_steps(facts)
        assert steps[0].type is StepType.SELECT_OPTION
        select_step = steps[0]
        hover_step = next(
            step
            for step in steps
            if step.type is StepType.HOVER
            and step.targets
            and step.targets[0] == Target(TargetKind.TEST_ID, "hover-zone")
        )
        window_scroll_step = next(
            step
            for step in steps
            if step.type is StepType.SCROLL
            and isinstance(step.coords, Coords)
            and not step.targets
        )
        wheel_events = [
            event
            for step in steps
            if isinstance(step.coords, WheelCoords)
            for event in step.coords.events
        ]
        assert all(step.transition is Transition.NONE for step in steps)
        # Упорядоченный targets[]: select с aria-label несёт label второй целью.
        assert select_step.targets == (
            Target(TargetKind.TEST_ID, "city-select"),
            Target(TargetKind.LABEL, "Город"),
            Target(TargetKind.CSS, "body > select"),
        )
        assert select_step.value == "msk"
        assert select_step.before_value == "" and select_step.editor is not None
        # Зона наведения опознана test-id с текстовым хвостом; css-путь (D-1)
        # замыкает targets[] — зона без классов различима структурой
        # (второй ребёнок body среди одноимённых соседей-div).
        assert hover_step.targets == (
            Target(TargetKind.TEST_ID, "hover-zone"),
            Target(TargetKind.TEXT, "Зона наведения"),
            Target(TargetKind.CSS, "body > div:nth-child(2)"),
        )
        assert len(wheel_events) == 3
        assert wheel_events[0].delta_y == 80
        assert wheel_events[0].shift is False
        assert wheel_events[1].shift is True
        assert wheel_events[2].delta_y == 20
        final_scroll_y = await page.evaluate("() => window.scrollY")
        assert isinstance(final_scroll_y, (int, float)) and int(final_scroll_y) == 40
        assert window_scroll_step.coords == Coords(x=0, y=40)
        assert window_scroll_step.targets == () and window_scroll_step.value is None

        # Файл собирается сборщиком, каноничен и принимается строгим разбором.
        scenario = build_scenario(start_path, Viewport(width=1280, height=800), steps)
        raw = serialize_scenario(scenario)
        reparsed = parse_scenario(raw.encode("utf-8"))
        assert serialize_scenario(parse_scenario(raw.encode("utf-8"))) == raw

        # Возврат на start перезагружает select в before; replay применяет after.
        await Replayer(session, origin, step_delay_ms=0).run_iteration(reparsed)
        selected = await page.evaluate("() => document.getElementById('city').value")
        assert selected == "msk"
        mark_display = await page.evaluate(
            "() => document.getElementById('hover-mark').style.display"
        )
        assert isinstance(mark_display, str) and mark_display == "block"
        replayed_y = await page.evaluate("() => window.scrollY")
        assert isinstance(replayed_y, (int, float)) and 35 <= replayed_y <= 40
        replayed_container = await page.evaluate(
            "() => { const element = document.getElementById('scroller');"
            " return [element.scrollLeft, element.scrollTop]; }"
        )
        assert replayed_container == [120, 80]
    finally:
        await session.close()


async def test_chrome_shift_wheel_zoom_is_recorded_and_replayed(
    record_site: tuple[str, Path],
) -> None:
    origin, _root = record_site
    session = await _open_record_session(f"{origin}/zoom.html")
    try:
        page = cast("Any", session._page)
        rect = await page.evaluate(
            "() => { const r = document.getElementById('diagram')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        await page.mouse.move(float(rect[0]), float(rect[1]))
        await page.keyboard.down("Shift")
        try:
            await page.mouse.wheel(0, -120)
            await page.mouse.wheel(0, -120)
            await page.mouse.wheel(0, 120)
        finally:
            await page.keyboard.up("Shift")
        facts = await _drain_until(
            session,
            lambda c: sum(fact.get("type") == "wheel" for fact in c) >= 3,
        )

        steps = collect_steps(facts)
        scroll_steps = [step for step in steps if step.type is StepType.SCROLL]
        assert len(scroll_steps) == 1
        coords = scroll_steps[0].coords
        assert isinstance(coords, WheelCoords)
        assert len(coords.events) == 3
        assert all(event.shift for event in coords.events)
        signs = [(event.delta_y or event.delta_x) < 0 for event in coords.events]
        assert signs == [True, True, False]

        scenario = build_scenario("/zoom.html", Viewport(width=1280, height=800), steps)
        reparsed = parse_scenario(serialize_scenario(scenario))
        await Replayer(session, origin, step_delay_ms=0).run_iteration(reparsed)

        replayed_events = await page.evaluate("() => window.zoomEvents")
        assert isinstance(replayed_events, list) and len(replayed_events) == 3
        assert all(event["shiftKey"] for event in replayed_events)
        assert await page.evaluate("() => document.getElementById('diagram').dataset.scale") == "1.25"
    finally:
        await session.close()


async def test_chrome_drag_pair_is_recorded_without_replay(record_site: tuple[str, Path]) -> None:
    """Матрица «Перетаскивание» живой записью: пара dragstart/dragend HTML5 DnD
    сворачивается страницей в один факт drag с целыми page-координатами; dragend
    без парного dragstart (файл, тащенный извне окна) игнорируется молча; шаг
    DRAG_AND_DROP ждёт исхода — конец потока закрывает его none. Сценарий валиден
    строгим разбором; реплей переноса живой записью не проверяется (R-6):
    синтетическая мышь Playwright событий DnD не порождает."""

    origin, _root = record_site
    session = await _open_record_session(f"{origin}/pointer.html")
    try:
        page = session._page
        assert page is not None
        # Сирота-_dragend диспетчеризуется первой: инъекция игнорирует её молча;
        # затем пара с координатами центра блока и смещением к точке броска.
        coords = await page.evaluate(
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
            collected.extend(await session.consume_record_facts())
            await asyncio.sleep(0.1)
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
        await session.close()


async def test_chrome_ordered_targets_survive_dom_change_between_record_and_replay(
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
    session = await _open_record_session(f"{origin}/targets.html")
    try:
        page = session._page
        assert page is not None
        start_path = await session.current_path()
        assert start_path == "/targets.html"

        for selector in ("#multi", "#bare", "#shifter"):
            await _mouse_click_center(session, selector)

        facts = await _drain_until(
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
        await page.evaluate(
            "() => {"
            " localStorage.setItem('__fbgMutateSemantics', '1');"
            " localStorage.setItem('__fbgMutateClass', '1');"
            " }"
        )

        # Реплей без правок файла: возврат на start_path применяет мутации,
        # перебор целей строго по порядку находит элементы живыми кандидатами.
        await Replayer(session, origin, step_delay_ms=0).run_iteration(reparsed)
        assert (
            await page.evaluate("() => document.getElementById('mark-multi').style.display")
            == "block"
        )
        assert (
            await page.evaluate("() => document.getElementById('mark-bare').style.display")
            == "block"
        )
        assert (
            await page.evaluate("() => document.getElementById('mark-shifter').style.display")
            == "block"
        )
    finally:
        await session.close()


async def test_chrome_container_aria_label_is_not_recorded_as_target(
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
    session = await _open_record_session(f"{origin}/nav-label.html")
    try:
        page = session._page
        assert page is not None
        start_path = await session.current_path()
        assert start_path == "/nav-label.html"

        # Шеврон без собственной метки (метка только у контейнера nav) и с
        # меткой на неинтерактивном span — плюс иконочная кнопка со своей
        # aria-label на самом управляющем узле.
        for selector in ("#toggle-plain i", "#toggle-labelled i", "#icon-button"):
            await _mouse_click_center(session, selector)

        facts = await _drain_until(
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

        await Replayer(session, origin, step_delay_ms=0).run_iteration(reparsed)
        assert (
            await page.evaluate("() => document.getElementById('toggle-plain').dataset.clicks")
            == "1"
        )
        assert (
            await page.evaluate("() => document.getElementById('toggle-labelled').dataset.clicks")
            == "1"
        )
        assert (
            await page.evaluate("() => document.getElementById('icon-button').dataset.clicks")
            == "1"
        )
    finally:
        await session.close()


async def test_chrome_click_on_concatenated_row_carries_text_parts(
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
    session = await _open_record_session(f"{origin}/switcher.html")
    try:
        page = session._page
        assert page is not None
        start_path = await session.current_path()
        assert start_path == "/switcher.html"

        rect = await page.evaluate(
            "() => { const r = document.getElementById('row')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        # Наведение перед кликом: серия к тем же целям должна погаситься
        # правилом значимости, несмотря на text_parts факта клика.
        mouse = page.mouse
        await mouse.move(float(rect[0]), float(rect[1]))
        await mouse.down()
        await mouse.up()

        facts = await _drain_until(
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
        await session.close()


async def test_chrome_click_on_native_select_writes_no_text_parts(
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
    session = await _open_record_session(f"{origin}/select.html")
    try:
        page = session._page
        assert page is not None
        start_path = await session.current_path()
        assert start_path == "/select.html"

        rect = await page.evaluate(
            "() => { const r = document.getElementById('pick')"
            ".getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        assert isinstance(rect, list) and len(rect) == 2
        mouse = page.mouse
        await mouse.move(float(rect[0]), float(rect[1]))
        await mouse.down()
        await mouse.up()

        facts = await _drain_until(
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
        await session.close()


async def test_chrome_menu_row_drift_clicks_recorded_row(
    record_site: tuple[str, Path],
) -> None:
    """Регрессия меню ДЗО (HITL 2026-12-03) на живом реплее: скрытый клон
    оверлея сдвигает nth-child позиции строк — записанный якорь второй строки
    совпадает с первой, структурный победитель-чужак отвергается семантической
    сверкой с записанным текстом шага (уровень 2), строгий отказ уводит перебор
    к записанному text-кандидату, и клик исполняется по записанной строке
    ровно один раз. Порядок целей повторяет демотацию записи: классовый css
    (общий обеим строкам) впереди записанного текста."""

    origin, _root = record_site
    session = await _open_replay_session(f"{origin}/menu-drift.html")
    try:
        page = session._page
        assert page is not None
        scenario = build_scenario(
            "/menu-drift.html",
            Viewport(width=1280, height=800),
            [
                Step(
                    id="7c1f5a4e-1111-4111-8111-3f2b9a1d5e01",
                    type=StepType.CLICK,
                    targets=(
                        Target(TargetKind.CSS, ".switcher-row .name"),
                        Target(TargetKind.TEXT, "Вторая строка"),
                        Target(
                            TargetKind.CSS,
                            "body > div:nth-child(1) > button:nth-child(2)"
                            " > span:nth-child(1)",
                        ),
                    ),
                    transition=Transition.NONE,
                ),
            ],
        )

        await Replayer(session, origin, step_delay_ms=0).run_iteration(scenario)

        # Клик дошёл до записанной строки, а не до структурного победителя-чужака.
        assert (
            await page.evaluate("() => document.getElementById('result').textContent")
            == "Вторая строка"
        )
        assert (
            await page.evaluate("() => document.getElementById('result').dataset.clicks")
            == "1"
        )
    finally:
        await session.close()
