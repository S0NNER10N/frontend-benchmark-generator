"""Механика перехвата действий: инжектируемый скрипт слушателей (AD-4, AD-5).

Режимы: ``off`` — скрипт не устанавливает слушатели, ничего не буферизует и
биндинг не вызывает (синтетический ввод реплея не порождает призрачных
событий); ``observe`` — скрипт оборачивает history.pushState/replaceState и
слушает popstate, доставляя каждый наблюдаемый SPA-переход биндингом (AD-5):
счётчик инкрементируется в странице, факт перехода уходит приёмнику, которого
регистрирует сессия. DOM-слушателей ввода нет; флаш буфера перед выгрузкой —
механика записи (record), сюда не входит. Доставка — только через
addScriptToEvaluateOnNewDocument + Runtime.addBinding. Режим record реализован
в пули записи (epic-recorder): capture-слушатели действий (клик, фокус/увод
фокуса, ввод с снимком значения, клавиши, выбор опции нативного select,
наведение с дедупликацией подряд идущих сигнатур, оконная прокрутка, пара
dragstart/dragend HTML5-переноса) наполняют буфер страницы; значение
пароля маскируется на странице, решение о шагах принимает core.recorder;
дескриптор цели несёт кандидатов семантики (test-id; условная label — страница
ставит её только при пустом тексте и только с управляющего узла: контейнерные
метки nav/диалогов не пишутся — overscope, регрессия HITL IFT 2026-11-25;
видимый текст; placeholder), css-запасной
рубеж (тег + валидные классы, регулярка с якорями исключает инъекцию в
селектор) и два дизамбигуатора follow-up D-1/D-2: счётчик совпадений текста
(факт клика; подсчёт с ранним выходом на втором совпадении — на mouseover-потоке
цена недопустима) и структурный css-путь от body (факты клика и наведения;
последний рубеж для элементов без классов; пределы конфигурируемы follow-up
D-2(v) — ключи TOML css_path_max_depth/css_path_max_chars, дефолты
100 звеньев / 2000 символов подставляются маркерами при генерации источника);
третий дизамбигуатор follow-up D-1(4) — текстовые части конкатената в факте
клика: нормализованные тексты прямых дочерних элементов строки (≥ 2 непустых,
кап 4×200, первые в порядке DOM), каждая со счётчиком совпадений textMatches;
часть сматчивается собственным узлом там, где полный text-конкатенат «имя+алиас»
не матчится вовсе, а клик по дочернему элементу всплывает к обработчику строки.
факты hover, click, select и drag несут метку времени события (t = округлённый event.timeStamp,
мс) — материал порога транзитных наведений сборщика (follow-up D-2(iii));
немедленная пакетная доставка биндингом и флуш перед выгрузкой с маркером
конца документа; SPA-механика observe включена в скрипт record (AD-5).
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum
from typing import Final, Protocol


class InjectionMode(Enum):
    """Явный режим инъекции (AD-4); устанавливается только её владельцем."""

    RECORD = "record"
    OBSERVE = "observe"
    OFF = "off"


#: Имя биндинга доставки SPA-переходов: скрипты observe и record вызывают
#: окно-функцию с этим именем, монтирование регистрирует приёмник под тем же
#: именем (AD-5).
SPA_BINDING_NAME: Final[str] = "__fbgSpaTransition"

#: Имя биндинга доставки событий записи: скрипт record передаёт по нему пачки
#: событий (JSON-строки) приёмнику, которого регистрирует сессия (AD-4).
RECORD_BINDING_NAME: Final[str] = "__fbgRecordEvents"

#: Предел глубины структурного css-пути записи: звеньев от body к элементу,
#: не считая body. Дефолт follow-up D-2(v); ключ TOML css_path_max_depth
#: (cli/config — единственная точка валидации, AD-10), источник значения —
#: только этот модуль, владелец механики пути.
DEFAULT_CSS_PATH_MAX_DEPTH: Final[int] = 100

#: Кап длины целого структурного css-пути в символах: длиннее — кандидат не
#: выдаётся вовсе (семантика ревью follow-up D-2(iv)). Дефолт follow-up
#: D-2(v); ключ TOML css_path_max_chars (cli/config — единственная точка
#: валидации, AD-10).
DEFAULT_CSS_PATH_MAX_CHARS: Final[int] = 2000


class InitScriptMounter(Protocol):
    """Приёмник инжектируемой механики; playwright.Page совместим структурно.

    Две грани монтажа (AD-4): скрипт — addScriptToEvaluateOnNewDocument,
    биндинг — Runtime.addBinding.
    """

    def add_init_script(self, script: str) -> None:
        """Регистрирует скрипт для каждого нового документа страницы."""
        ...

    def expose_binding(self, name: str, callback: Callable[..., None]) -> None:
        """Регистрирует окно-функцию ``name``, вызывающую callback в Python."""
        ...


_OFF_SOURCE: Final[str] = (
    "(() => { /* fbg injection: mode=off (AD-4). Перехват отключён: слушатели "
    "не устанавливаются, буфер не создаётся, биндинг не вызывается. */ })();"
)

_OBSERVE_SOURCE: Final[str] = """(() => {
  /* fbg injection: mode=observe (AD-4/AD-5). Наблюдается только история:
     обёртки pushState/replaceState и слушатель popstate доставляют переходы
     биндингом. DOM-слушателей ввода нет — синтетический ввод реплея не
     порождает призрачных переходов; флаш буфера перед выгрузкой — механика
     записи (record), здесь не нужна. */
  if (window.__fbgObserveInstalled) return;
  window.__fbgObserveInstalled = true;
  const notify = () => {
    window.__fbgSpaCount = (window.__fbgSpaCount || 0) + 1;
    if (typeof window.__fbgSpaTransition === 'function') {
      window.__fbgSpaTransition(window.__fbgSpaCount);
    }
  };
  const wrap = (method) => {
    const original = history[method];
    if (typeof original === 'function') {
      history[method] = function (...args) {
        const result = original.apply(this, args);
        notify();
        return result;
      };
    }
  };
  wrap('pushState');
  wrap('replaceState');
  window.addEventListener('popstate', notify);
})();"""

_RECORD_SOURCE: Final[str] = """(() => {
  /* fbg injection: mode=record (AD-4/AD-5), механика записи пули epic-recorder.
     Capture-слушатели действий наполняют буфер страницы: клик, фокус/увод
     фокуса, ввод текста (снимок значения на каждый input), нажатия клавиш и
     pointer-линия — выбор опции нативного <select>, наведение, оконная
     прокрутка, пара dragstart/dragend HTML5-переноса;
     пачки доставляются единственным биндингом немедленно — в capture-фазе,
     раньше любых обработчиков страницы: порядок относительно SPA-фактов
     сохраняется, действие непосредственно перед полной навигацией доходит до
     приёмника ещё до начала навигации (R-9 — вызовы биндинга из pagehide
     конвейером CDP не доставляются, проверено на живой Chrome). Снимок значения
     input[type=password] заменяется маркером MASKED_VALUE ещё на странице —
     реальный пароль за пределы браузера не уходит (NFR-6); куки и локальные
     хранилища страницы не читаются вовсе, токены фактами не становятся.
     Границу документов надёжно сигнализирует маркер doc_start каждого нового
     документа с путём нового документа (pathname + search) — адресом для
     navigate-синтеза сборщика; флуш перед выгрузкой с маркером epoch_end
     оставлен как механика буфера (AD-4) — если конвейер донесёт его, граница
     классифицируется тем же путём.
     Эпоха документа (sessionStorage) страхует границу и без маркеров — по
     скачку эпохи между фактами. Обёртки history.pushState/replaceState и
     слушатель popstate доставляют SPA-переходы отдельным биндингом (AD-5).
     Pointer-линия: change фильтруется до нативного <select> и цели его
     собственными атрибутами и css самого селекта (реплей locator.select_option
     осмыслен лишь на нём; кастомные выпадашки компонентных библиотек
     записываются своими кликами); mouseover дедуплицируется подряд идущими
     сигнатурами; scroll —
     только окна/документа (контейнерные скроллы вне v1: шаг схемы не имеет
     целей, реплей умеет лишь scrollTo окна); drag — только HTML5 DnD, fact
     пары dragstart/dragend (dragend без парного dragstart — файл, тащенный
     извне окна, — игнорируется молча; мышиные имитации переносов событий DnD
     не порождают). Координаты scroll/drag — page-координаты (client + scroll),
     округлённые до целых на странице. */
  if (window.__fbgRecordInstalled) return;
  if (window !== window.top) return;
  window.__fbgRecordInstalled = true;
  let epoch = 1;
  try {
    epoch = (parseInt(sessionStorage.getItem('__fbgDocEpoch') || '0', 10) || 0) + 1;
    sessionStorage.setItem('__fbgDocEpoch', String(epoch));
  } catch (e) { /* file:// или запрет хранилищ: граница останется на маркере */ }
  const buffer = [];
  const flush = (final) => {
    const batch = buffer.slice();
    buffer.length = 0;
    if (final) batch.push({ type: 'epoch_end', epoch: epoch });
    if (batch.length > 0 && typeof window.__fbgRecordEvents === 'function') {
      window.__fbgRecordEvents(JSON.stringify(batch));
    }
  };
  const FIELD_TYPES = ['text', 'password', 'search', 'email', 'url', 'tel', 'number'];
  const isTextField = (element) => {
    if (!element || typeof element.tagName !== 'string') return false;
    const tag = element.tagName.toUpperCase();
    if (tag === 'TEXTAREA') return true;
    if (tag !== 'INPUT') return false;
    const kind = (element.getAttribute('type') || 'text').toLowerCase();
    return FIELD_TYPES.indexOf(kind) !== -1;
  };
  const boundLabel = (element) => {
    if (typeof element.id !== 'string' || element.id === '') return null;
    const safe = element.id.replace(/[\\\\"]/g, '\\\\$&');
    const node = document.querySelector('label[for="' + safe + '"]');
    const raw = node ? (node.textContent || '') : '';
    const clean = raw.replace(/\\s+/g, ' ').trim().slice(0, 200);
    return clean.length > 0 ? clean : null;
  };
  // Css-кандидат дескриптора: тег в нижнем регистре + валидные классы элемента.
  // Регулярка с якорями страхует селектор от инъекции произвольными классами
  // (осмотр SUT 2026-11-21: классы портала стабильны, BEM-подобные dh-*;
  // нестабильные data-v-* живут атрибутами вне className, генерируемые id —
  // вне классов); строка обрезается до 200 символов, как текст. Элемент без
  // единого валидного класса css-кандидата не даёт.
  const cssOf = (element) => {
    if (!element || typeof element.tagName !== 'string') return null;
    const safe = [];
    if (element.classList) {
      for (const name of element.classList) {
        if (/^[A-Za-z_][\\w-]*$/.test(name)) safe.push(name);
      }
    }
    if (safe.length === 0) return null;
    return (element.tagName.toLowerCase() + '.' + safe.join('.')).slice(0, 200);
  };
  // Структурный css-путь (follow-up D-1): цепочка «тег[:nth-child(k)]» от body
  // к элементу — последний рубеж кандидатов, переживает смену классов и закрывает
  // элементы вовсе без классов; ломается на реструктуризации DOM — потому
  // замыкает targets[], а не возглавляет. nth-child ставится только при
  // одноимённых соседях (позиция среди всех детей родителя); пределы пути —
  // cssPathMaxDepth звеньев и cssPathMaxChars символов целого пути,
  // конфигурируемые follow-up D-2(v) ключами TOML css_path_max_depth /
  // css_path_max_chars (дефолты 100 звеньев / 2000 символов в cli/config,
  // значения доставляются подстановкой маркеров при генерации источника).
  // История лимитов: 6 → 10 звеньев follow-up D-2(iii) (живые Vue-деревья
  // портала глубже шести оставляли последний рубеж недоступным), кап 200 →
  // 400 символов follow-up D-2(iv); снятие прежних констант — follow-up
  // D-2(v): пагинация Vuetify и пункты дерева ДЗО сидят глубже десятка звеньев.
  // Путь, не достающий до корня (глубже лимита), не строится — относительный
  // селектор был бы двусмысленным.
  const cssPathOf = (element) => {
    if (!element || typeof element.tagName !== 'string') return null;
    const segments = [];
    let node = element;
    while (true) {
      if (typeof node.tagName !== 'string') return null;
      const name = node.tagName.toLowerCase();
      if (name === 'body' || name === 'html') {
        segments.unshift(name);
        const path = segments.join(' > ');
        // Посимвольная обрезка пути недопустима (кап достижим при достаточной
        // глубине): срезанный хвост — либо сломанный селектор, либо валидный
        // селектор предка, тихо матчящий чужой элемент. Перебор капа —
        // кандидат не выдаётся вовсе.
        return path.length <= __FBG_CSS_PATH_MAX_CHARS__ ? path : null;
      }
      if (segments.length >= __FBG_CSS_PATH_MAX_DEPTH__) return null;
      const parent = node.parentElement;
      if (!parent) return null;
      const children = parent.children;
      let position = 0;
      let sameTag = 0;
      for (let i = 0; i < children.length; i++) {
        if (children[i] === node) position = i + 1;
        if (children[i].tagName === node.tagName) sameTag++;
      }
      segments.unshift(sameTag > 1 ? name + ':nth-child(' + position + ')' : name);
      node = parent;
    }
  };
  // Счётчик совпадений текста (follow-up D-1): сколько элементов документа несут
  // тот же нормализованный текст, что записан в факте клика — 2 и больше означает
  // неуникальный get_by_text и демотацию полного text сборщиком. Сверка по
  // textContent (раскладку страницы не трогаем), равенство без регистра; ранний
  // выход на втором совпадении; поддеревья script/style/noscript/template
  // пропускаются. Равенство — сознательно не подстрока: занижение счётчика
  // безопасно, недостающую дизамбигуацию добирает продолжение перебора на
  // StrictAmbiguity при реплее, а подстрочный учёт двоил бы предка с потомком
  // и демотировал вложенные тексты поголовно (ревью follow-up). Вызывается
  // только для кликов: mouseover-поток живой сессии даёт тысячи фактов —
  // подсчёт на каждом наведении недопустим (сессия №3: 1031 факт hover).
  const textMatches = (needle) => {
    if (typeof needle !== 'string' || needle.length === 0) return null;
    const wanted = needle.toLowerCase();
    const root = document.body || document.documentElement;
    if (!root) return null;
    let count = 0;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT, {
      acceptNode: function (node) {
        const tag = typeof node.tagName === 'string' ? node.tagName.toUpperCase() : '';
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') {
          return NodeFilter.FILTER_REJECT;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    while (walker.nextNode()) {
      const raw = walker.currentNode.textContent;
      if (typeof raw !== 'string' || raw.length === 0) continue;
      if (raw.replace(/\\s+/g, ' ').trim().toLowerCase() === wanted) {
        count += 1;
        if (count >= 2) return count;
      }
    }
    return count;
  };
  // Текстовые части конкатената (follow-up D-1(4)): нормализованные тексты
  // прямых дочерних элементов строки меню («имя» + алиас записываются полным
  // text конкатенатом и не матчатся родителем при реплее — гипотеза β сессии
  // №5): часть — реальный текст одного вложенного узла, substring-матч
  // get_by_text ловит её в собственном узле, а клик по дочернему элементу
  // всплывает к обработчику строки. Части собираются только при двух и больше
  // непустых текстах (единственный текстовый узел описывается полным text),
  // в порядке DOM; кап четыре части (первые в порядке DOM) — простота, длина
  // каждой ограничена 200 символами, как полный text. Счётчик совпадений
  // каждой части ставит textMatches (тот же подсчёт с ранним выходом на втором
  // совпадении); неуникальная часть кандидатом не станет — решение по
  // счётчику принимает сборщик. null — частей нет: прежний дескриптор
  // достаточен. Вызывается только для кликов: подсчёт совпадений на
  // mouseover-потоке недопустим (сессия №3: 1031 факт hover).
  const textPartsOf = (element) => {
    if (!element || typeof element.children !== 'object') return null;
    // Нативный select и текстовые поля частей не дают (Never D-1(4)): у
    // select дети — option'ы, чьи скрытые метки стали бы мусорными
    // text-кандидатами, сжигающими таймаут готовности на реплее; цель поля
    // собирается его собственными атрибутами без текста по построению.
    const tag = typeof element.tagName === 'string' ? element.tagName.toUpperCase() : '';
    if (tag === 'SELECT' || isTextField(element)) return null;
    const parts = [];
    for (const child of element.children) {
      const raw = child.innerText || child.textContent || '';
      const clean = raw.replace(/\\s+/g, ' ').trim().slice(0, 200);
      if (clean.length === 0) continue;
      parts.push({ value: clean, matches: textMatches(clean) });
      if (parts.length >= 4) break;
    }
    if (parts.length < 2) return null;
    return parts;
  };
  // Метка не-поля принимается только с управляющего узла (собственного или
  // предка): aria-label контейнера (nav «Меню», диалог) описывает область, а не
  // кликнутый иконочный элемент, и реплей по ней целится в чужой узел —
  // регрессия HITL IFT 2026-11-25 (клики по шевронам раскрывали не те ветви,
  // записанный сценарий срывался на пункте меню). Отсутствие метки безопасно:
  // css-кандидат и структурный путь описывают клик дословно, а подпись
  // собственного контрола (иконочная кнопка без текста) сохраняется.
  const LABEL_CONTROL_SELECTOR = [
    'button', 'a', 'input', 'select', 'textarea', 'summary',
    '[role="button"]', '[role="link"]', '[role="menuitem"]',
    '[role="menuitemcheckbox"]', '[role="menuitemradio"]', '[role="treeitem"]',
    '[role="tab"]', '[role="switch"]', '[role="checkbox"]', '[role="radio"]',
    '[role="option"]', '[role="combobox"]', '[role="textbox"]',
    '[role="searchbox"]', '[role="spinbutton"]', '[role="slider"]',
  ].join(', ');
  const labelOwner = (element, labelled) => {
    if (!labelled) return null;
    if (labelled === element) return labelled;
    if (typeof labelled.matches !== 'function') return null;
    return labelled.matches(LABEL_CONTROL_SELECTOR) ? labelled : null;
  };
  const describe = (element) => {
    const field = isTextField(element);
    // Поле целим только по его собственным атрибутам: closest к предкам дал бы
    // обёртку, fill по которой невозможен; клики сохраняют поведение с предками.
    const scoped = element.closest ? element.closest('[data-testid]') : null;
    const labelled = element.closest ? element.closest('[aria-label]') : null;
    const raw = field ? '' : (element.innerText || element.textContent || '');
    const text = raw.replace(/\\s+/g, ' ').trim().slice(0, 200);
    // Предковая aria-label читается, но пишется только при пустом тексте и
    // только с управляющего узла: контейнерные метки (nav, диалог «О версии»)
    // не описывают кликнутый узел (overscope, осмотр SUT 2026-11-21; реплей
    // по такой метке целится в чужой элемент — регрессия HITL IFT 2026-11-25),
    // а у иконочных кнопок без текста подпись остаётся опознаваемой целью.
    // Порядок кандидатов сборщика решён follow-up D-1/D-2 и D-1(4): test-id →
    // части конкатената при единственном совпадении → text при единственном
    // совпадении → сразу за ним стабилизированный префикс → label → css →
    // демотированный text с его префиксом рядом → css-путь (замыкает всегда);
    // канон порядка живёт в _interaction_targets сборщика.
    const owner = field ? null : labelOwner(element, labelled);
    const label = field
      ? (element.getAttribute('aria-label') || boundLabel(element))
      : (text.length > 0 || owner === null ? null : owner.getAttribute('aria-label'));
    const placeholder = field ? (element.getAttribute('placeholder') || null) : null;
    return {
      test_id: field
        ? (element.getAttribute('data-testid') || null)
        : (scoped ? scoped.getAttribute('data-testid') : null),
      label: label,
      placeholder: placeholder,
      text: text.length > 0 ? text : null,
      css: cssOf(element),
      css_path: cssPathOf(element),
    };
  };
  document.addEventListener('click', (event) => {
    const element = event.target;
    if (!element || typeof element.closest !== 'function') return;
    const described = describe(element);
    buffer.push({
      type: 'click',
      epoch: epoch,
      test_id: described.test_id,
      label: described.label,
      text: described.text,
      css: described.css,
      // Дизамбигуаторы D-1/D-2 и D-1(4) — только в факте клика: подсчёт
      // совпадений текста и его частей на mouseover-потоке недопустим,
      // css-путь дешев всегда. Части — нормализованные тексты прямых детей
      // кликнутого элемента (меньше двух непустых — null): сборщик ставит
      // их кандидатами перед полным text по счётчикам каждой.
      text_matches: textMatches(described.text),
      text_parts: textPartsOf(element),
      css_path: described.css_path,
      // Метка события (D-2(iii)): материал порога транзитных наведений
      // сборщика — серия закрывается этим действием по дельте до hover.
      t: Math.round(event.timeStamp),
    });
    flush(false);
  }, true);
  document.addEventListener('focusin', (event) => {
    const element = event.target;
    if (!isTextField(element) || typeof element.closest !== 'function') return;
    const described = describe(element);
    buffer.push({
      type: 'field_focus',
      epoch: epoch,
      test_id: described.test_id,
      label: described.label,
      placeholder: described.placeholder,
      css: described.css,
    });
    flush(false);
  }, true);
  document.addEventListener('focusout', (event) => {
    if (!isTextField(event.target)) return;
    buffer.push({ type: 'field_end', epoch: epoch });
    flush(false);
  }, true);
  document.addEventListener('input', (event) => {
    const element = event.target;
    if (!isTextField(element)) return;
    const masked = (element.getAttribute('type') || 'text').toLowerCase() === 'password';
    const value = masked ? '__FBG_MASKED__' : String(element.value == null ? '' : element.value);
    // Снимок самодостаточен: фокус мог начаться до старта записи (автофокус,
    // возобновление stop→start) — факты field_focus такого периода могли не
    // дожить до приёмника, дескриптор в снимке позволяет собрать шаг.
    const described = describe(element);
    buffer.push({
      type: 'field_input',
      epoch: epoch,
      value: value,
      test_id: described.test_id,
      label: described.label,
      placeholder: described.placeholder,
      css: described.css,
    });
    flush(false);
  }, true);
  document.addEventListener('keydown', (event) => {
    const key = event.key;
    if (typeof key !== 'string' || key === '') return;
    if (key === 'Shift' || key === 'Control' || key === 'Alt' || key === 'Meta') return;
    buffer.push({ type: 'key', epoch: epoch, key: key });
    flush(false);
  }, true);
  document.addEventListener('change', (event) => {
    const element = event.target;
    if (!element || typeof element.tagName !== 'string') return;
    if (element.tagName.toUpperCase() !== 'SELECT') return;
    // Целится только сам <select> — собственными атрибутами и css самого
    // элемента: реплей вызывает locator.select_option, осмысленный лишь на
    // нём; кастомные выпадашки компонентных библиотек записываются своими
    // кликами.
    buffer.push({
      type: 'select',
      epoch: epoch,
      value: String(element.value == null ? '' : element.value),
      test_id: element.getAttribute('data-testid') || null,
      label: element.getAttribute('aria-label') || boundLabel(element),
      css: cssOf(element),
      // Метка события (D-2(iii)): закрывает серию наведений по порогу сборщика.
      t: Math.round(event.timeStamp),
    });
    flush(false);
  }, true);
  let lastHoverSig = null;
  document.addEventListener('mouseover', (event) => {
    const element = event.target;
    if (!element || typeof element.closest !== 'function') return;
    const described = describe(element);
    const sig = JSON.stringify([
      described.test_id,
      described.label,
      described.text,
      described.css,
      described.css_path,
    ]);
    // Дедуп подряд идущих сигнатур: транзит по неописанным элементам и возврат
    // на тот же элемент факт не переписывают; чужая цель — переписывает.
    // Сигнатура несёт всех кандидатов дескриптора: css различает элементы без
    // семантики (2.5), css-путь — классless-соседи (D-1) — два подряд наведения
    // на такие элементы не склеиваются.
    if (sig === lastHoverSig) return;
    lastHoverSig = sig;
    buffer.push({
      type: 'hover',
      epoch: epoch,
      test_id: described.test_id,
      label: described.label,
      text: described.text,
      css: described.css,
      css_path: described.css_path,
      // Метка события (D-2(iii)): t последнего факта серии — точка отсчёта
      // паузы до закрывающего действия; метка — не дескриптор цели, сигнатура
      // дедупа её не несёт.
      t: Math.round(event.timeStamp),
    });
    flush(false);
  }, true);
  window.addEventListener('scroll', (event) => {
    const source = event.target;
    // Только прокрутка окна/документа: контейнерные скроллы вне v1 — шаг
    // схемы не имеет целей, реплей умеет лишь scrollTo окна.
    if (source !== document && source !== window) return;
    buffer.push({
      type: 'scroll',
      epoch: epoch,
      x: Math.round(window.scrollX),
      y: Math.round(window.scrollY),
    });
    flush(false);
  }, true);
  let dragFrom = null;
  ['dragstart', 'dragend'].forEach((name) => {
    document.addEventListener(name, (event) => {
      // HTML5 DnD: from — точка dragstart, to — точка dragend; page-координаты
      // (client + scroll), округлённые до целых на странице. dragend без
      // парного dragstart (файл, перетащенный извне окна) игнорируется молча;
      // мышиные имитации переносов (sortable на mousedown/mouseup) событий DnD
      // не порождают и в факты не попадают.
      const point = {
        x: Math.round(event.clientX + window.scrollX),
        y: Math.round(event.clientY + window.scrollY),
      };
      if (name === 'dragstart') {
        dragFrom = point;
        return;
      }
      if (!dragFrom) return;
      buffer.push({
        type: 'drag',
        epoch: epoch,
        from_x: dragFrom.x,
        from_y: dragFrom.y,
        to_x: point.x,
        to_y: point.y,
        // Метка события (D-2(iii)): закрывает серию наведений по порогу
        // сборщика.
        t: Math.round(event.timeStamp),
      });
      dragFrom = null;
      flush(false);
    }, true);
  });
  window.addEventListener('pagehide', () => flush(true));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flush(false);
  });
  if (typeof window.__fbgRecordEvents === 'function') {
    window.__fbgRecordEvents(JSON.stringify([{ type: 'doc_start', epoch: epoch,
      path: location.pathname + location.search }]));
  }
  const notify = () => {
    window.__fbgSpaCount = (window.__fbgSpaCount || 0) + 1;
    if (typeof window.__fbgSpaTransition === 'function') {
      window.__fbgSpaTransition(window.__fbgSpaCount);
    }
  };
  const wrap = (method) => {
    const original = history[method];
    if (typeof original === 'function') {
      history[method] = function (...args) {
        const result = original.apply(this, args);
        notify();
        return result;
      };
    }
  };
  wrap('pushState');
  wrap('replaceState');
  window.addEventListener('popstate', notify);
})();"""


def source_for(
    mode: InjectionMode,
    *,
    css_path_max_depth: int = DEFAULT_CSS_PATH_MAX_DEPTH,
    css_path_max_chars: int = DEFAULT_CSS_PATH_MAX_CHARS,
) -> str:
    """Исходный код инжектируемого скрипта для режима (доставляет platform.injection).

    Пределы структурного css-пути записи (follow-up D-2(v)) подставляются
    в источник RECORD заменой уникальных маркеров — ``str.format`` запрещён,
    источник полон фигурных скобок; OBSERVE/OFF пределов не несут и возвращаются
    дословно.
    """

    if mode is InjectionMode.OFF:
        return _OFF_SOURCE
    if mode is InjectionMode.OBSERVE:
        return _OBSERVE_SOURCE
    if mode is InjectionMode.RECORD:
        source = _RECORD_SOURCE
        source = source.replace("__FBG_CSS_PATH_MAX_DEPTH__", str(css_path_max_depth))
        source = source.replace("__FBG_CSS_PATH_MAX_CHARS__", str(css_path_max_chars))
        return source
    raise NotImplementedError(f"режим инъекции '{mode.value}' не поддерживается")


class ActionInjection:
    """Владелец режима инъекции (AD-4): mount разворачивает механику в странице.

    Смена режима после монтирования запрещена. В observe монтирование, кроме
    скрипта, регистрирует биндинг доставки переходов — приёмник обязан быть
    передан владельцем сессии (AD-5); в record регистрируются оба биндинга —
    событий записи и SPA-переходов (скрипт record содержит механику SPA), и
    обязательны оба приёмника; вне observe/record приёмники игнорируются —
    off ничего не регистрирует и не слушает. Пределы структурного css-пути
    записи (follow-up D-2(v)) фиксируются при создании и действуют только
    в record.
    """

    def __init__(
        self,
        *,
        css_path_max_depth: int = DEFAULT_CSS_PATH_MAX_DEPTH,
        css_path_max_chars: int = DEFAULT_CSS_PATH_MAX_CHARS,
    ) -> None:
        self._mode = InjectionMode.OFF
        self._mounted = False
        self._css_path_max_depth = css_path_max_depth
        self._css_path_max_chars = css_path_max_chars

    def set_mode(self, mode: InjectionMode) -> None:
        """Устанавливает режим; до монтирования."""

        if self._mounted:
            raise RuntimeError("режим инъекции устанавливается до монтирования")
        self._mode = mode

    def mount(
        self,
        mounter: InitScriptMounter,
        on_transition: Callable[..., None] | None = None,
        on_events: Callable[..., None] | None = None,
    ) -> None:
        """Доставляет механику текущего режима приёмнику (AD-4/AD-5).

        Скрипт — до первого перехода страницы; биндинги приёмников — только в
        observe и record (Runtime.addBinding), регистрация до той же навигации.
        В record приёмники событий записи и переходов обязательны оба.
        """

        if self._mode is InjectionMode.OBSERVE:
            if on_transition is None:
                raise RuntimeError("режим observe требует приёмника переходов (биндинг)")
            mounter.expose_binding(SPA_BINDING_NAME, on_transition)
        elif self._mode is InjectionMode.RECORD:
            if on_events is None or on_transition is None:
                raise RuntimeError(
                    "режим record требует приёмников событий и переходов (биндинги)"
                )
            mounter.expose_binding(RECORD_BINDING_NAME, on_events)
            mounter.expose_binding(SPA_BINDING_NAME, on_transition)
        mounter.add_init_script(
            source_for(
                self._mode,
                css_path_max_depth=self._css_path_max_depth,
                css_path_max_chars=self._css_path_max_chars,
            )
        )
        self._mounted = True
