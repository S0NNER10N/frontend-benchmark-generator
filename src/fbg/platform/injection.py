"""Механика перехвата действий: инжектируемый скрипт слушателей (AD-4, AD-5).

В режиме OFF скрипт не устанавливает слушатели и ничего не буферизует. В RECORD
capture-слушатели действий (клик и двойной клик, фокус/увод
фокуса, ввод в input/textarea/contenteditable со снимками начального и конечного значений,
клавиши, выбор опции нативного select,
наведение с дедупликацией подряд идущих сигнатур, прокрутка окна и элементов, пара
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
факты действий несут абсолютную метку времени (t = timeOrigin + event.timeStamp,
мс) — порог транзитных наведений и action-to-ready длительности;
немедленная пакетная доставка биндингом и флуш перед выгрузкой с маркером
конца документа; SPA-переходы записываются для классификации шагов (AD-5).
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum
from typing import Final, Protocol


class InjectionMode(Enum):
    """Явный режим инъекции (AD-4); устанавливается только её владельцем."""

    RECORD = "record"
    OFF = "off"


#: Имя биндинга доставки SPA-переходов: скрипт record вызывает
#: окно-функцию с этим именем, монтирование регистрирует приёмник под тем же
#: именем (AD-5).
SPA_BINDING_NAME: Final[str] = "__fbgSpaTransition"

#: Имя биндинга доставки событий записи: скрипт record передаёт по нему пачки
#: событий (JSON-строки) приёмнику, которого регистрирует сессия (AD-4).
RECORD_BINDING_NAME: Final[str] = "__fbgRecordEvents"

#: Имя window-флага установившегося record-скрипта: повторный запуск скрипта
#: в том же окне ничего не ставит (AD-4). Имя подставляется в источник маркером
#: и читается диагностикой пустого сегмента записи — одна точка имени для
#: скрипта и зонда, чтобы зонд не расходился с реально стоящим в странице кодом.
RECORD_INSTALLED_FLAG: Final[str] = "__fbgRecordInstalled"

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
    """Приёмник инжектируемой механики; playwright.async_api.Page совместим структурно.

    Две грани монтажа (AD-4): скрипт — addScriptToEvaluateOnNewDocument,
    биндинг — Runtime.addBinding. add_init_script и expose_binding в async
    API — корутины.
    """

    async def add_init_script(self, script: str) -> None:
        """Регистрирует скрипт для каждого нового документа страницы."""
        ...

    async def expose_binding(self, name: str, callback: Callable[..., None]) -> None:
        """Регистрирует окно-функцию ``name``, вызывающую callback в Python."""
        ...


_OFF_SOURCE: Final[str] = (
    "(() => { /* fbg injection: mode=off (AD-4). Перехват отключён: слушатели "
    "не устанавливаются, буфер не создаётся, биндинг не вызывается. */ })();"
)

_RECORD_SOURCE: Final[str] = """(() => {
  /* fbg injection: mode=record (AD-4/AD-5), механика записи пули epic-recorder.
     Capture-слушатели действий наполняют буфер страницы: клик, фокус/увод
     фокуса, ввод текста (снимок значения на каждый input), нажатия клавиш и
     pointer-линия — выбор опции нативного <select>, наведение, wheel-жесты,
     нативная прокрутка окна и элементов, пара dragstart/dragend HTML5-переноса;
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
     сигнатурами; wheel — исходные дельты, viewport-точка и Shift каждого
     события; scroll — конечные смещения окна или элемента вне wheel-жеста;
     drag — только HTML5 DnD, fact
     пары dragstart/dragend (dragend без парного dragstart — файл, тащенный
     извне окна, — игнорируется молча; мышиные имитации переносов событий DnD
     не порождают). Смещения scroll — scrollLeft/Top элемента или scrollX/Y окна;
     координаты drag — client + scroll; значения округляются до целых. */
  if (window.__FBG_INSTALLED_FLAG__) return;
  if (window !== window.top) return;
  window.__FBG_INSTALLED_FLAG__ = true;
  let epoch = 1;
  try {
    epoch = (parseInt(sessionStorage.getItem('__fbgDocEpoch') || '0', 10) || 0) + 1;
    sessionStorage.setItem('__fbgDocEpoch', String(epoch));
  } catch (e) { /* file:// или запрет хранилищ: граница останется на маркере */ }
  const buffer = [];
  const eventTime = (event) => Math.round(performance.timeOrigin + event.timeStamp);
  const now = () => Math.round(performance.timeOrigin + performance.now());
  const flush = (final) => {
    const batch = buffer.slice();
    buffer.length = 0;
    if (final) batch.push({ type: 'epoch_end', epoch: epoch, t: now() });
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
  const isEditingField = (element) => isTextField(element) ||
    Boolean(element && element.isContentEditable === true);
  const editingHost = (element) => {
    if (isTextField(element)) return element;
    if (!element || element.isContentEditable !== true ||
        typeof element.closest !== 'function') return null;
    return element.closest('[contenteditable]');
  };
  const editingValue = (element) => {
    if (isTextField(element)) return String(element.value == null ? '' : element.value);
    if (String(element.textContent == null ? '' : element.textContent).length === 0) return '';
    return String(element.innerText == null ? '' : element.innerText);
  };
  const editingFactValue = (element) => {
    const masked = isTextField(element) &&
      (element.getAttribute('type') || 'text').toLowerCase() === 'password';
    return masked ? '__FBG_MASKED__' : editingValue(element);
  };
  const boundLabel = (element) => {
    const nodes = [];
    if (typeof element.id === 'string' && element.id !== '') {
      const safe = element.id.replace(/[\\\\"]/g, '\\\\$&');
      nodes.push(...document.querySelectorAll('label[for="' + safe + '"]'));
    }
    const nested = element.closest ? element.closest('label') : null;
    if (nested && !nodes.includes(nested)) nodes.push(nested);
    for (const node of nodes) {
      const raw = node.textContent || '';
      const clean = raw.replace(/\\s+/g, ' ').trim().slice(0, 200);
      if (clean.length > 0) return clean;
    }
    return null;
  };
  // Css-кандидат дескриптора: тег в нижнем регистре + валидные классы элемента.
  // Регулярка с якорями страхует селектор от инъекции произвольными классами.
  // Состояния поля Vuetify active/dirty/focused меняются при клике, поэтому
  // записанный после клика класс нельзя использовать для поиска до клика.
  // Строка обрезается до 200 символов, как текст. Элемент без единого валидного
  // класса css-кандидата не даёт.
  const VOLATILE_FIELD_CLASSES = new Set([
    'v-field--active', 'v-field--dirty', 'v-field--focused',
    'cell_selected', 'cell_active',
  ]);
  const cssOf = (element) => {
    if (!element || typeof element.tagName !== 'string') return null;
    const safe = [];
    if (element.classList) {
      for (const name of element.classList) {
        if (/^[A-Za-z_][\\w-]*$/.test(name) && !VOLATILE_FIELD_CLASSES.has(name)) {
          safe.push(name);
        }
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
      const node = walker.currentNode;
      // Учитываются только видимые элементы (регрессия HITL 2026-12-03:
      // скрытый клон оверлея меню портит счётчик — записанный текст строки
      // демотируется ниже class-css, и реплей кликает по позиции, уходя на
      // соседнюю строку; невидимый элемент реплеем кликнут быть не может,
      // поэтому в уникальности семантической цели он участия не принимает).
      // Проверка повторяет политику готовности страницы (checkOpacity +
      // visibility); API недоступен или отказ — элемент считается видимым
      // (прежнее поведение, занижение безопасно).
      if (
        typeof node.checkVisibility !== 'function' ||
        !node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })
      ) {
        continue;
      }
      const raw = node.textContent;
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
    if (tag === 'SELECT' || isEditingField(element)) return null;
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
  const isChoiceInput = (element) => element instanceof HTMLInputElement &&
    (element.type === 'radio' || element.type === 'checkbox');
  const choiceControlOf = (element) => {
    if (isChoiceInput(element)) return element;
    const label = element.closest ? element.closest('label') : null;
    if (label && isChoiceInput(label.control)) return label.control;
    return element.closest ? element.closest(
      'option, [role="option"], [role="menuitemradio"], [role="menuitemcheckbox"]'
    ) : null;
  };
  const choiceKind = (element) => {
    const control = choiceControlOf(element);
    if (!control) return null;
    if (control instanceof HTMLInputElement) return control.type;
    return control.hasAttribute('aria-checked') ? 'checkbox' : 'option';
  };
  // Опция выпадающего списка и инлайновый чекбокс ячейки несут один и тот же
  // контрол — input[type=checkbox], choiceKind их не различает. Различие
  // позиционное: опция рисуется в поповере вне редактируемой ячейки и
  // подписана собственным текстом, инлайновый чекбокс — внутри ячейки и без
  // текста. Булево состояние опции описывает лишь её собственный признак
  // выбранности и теряет историю значений колонки («» → «Зелёный» → «Красный»
  // схлопывается в false/true), поэтому опция отдаёт своё имя, а «до» остаётся
  // неизвестным — сборщик берёт его из последнего значения редактора.
  const choiceOptionName = (element) => {
    if (element.closest && element.closest('.cell_editable')) return null;
    const control = choiceControlOf(element);
    let raw = element === control ? '' : (element.textContent || '');
    if (!raw.trim()) raw = boundLabel(element) || '';
    const clean = raw.replace(/\\s+/g, ' ').trim().slice(0, 200);
    return clean.length > 0 ? clean : null;
  };
  // Стирание — член цепочки значений (2.26/AC5): клик по крестику очистки внутри
  // редактируемой ячейки обнуляет редактор, и повтор обязан уметь вернуть
  // пустое состояние. choiceValue его не несёт — контролом выбора крестик не
  // является, поэтому признак отдаётся отдельным полем факта. У крестиков
  // портала aria-label пуста, опираться на подпись нельзя: сверяем класс
  // кликнутого узла и его кнопки, а также наличие крестика внутри самой
  // кнопки-обёртки. Клик по контейнеру списка внутри ячейки стиранием не
  // считается, хотя крестики у него в потомках: проверка только у button.
  // Вне ячейки стиранием не считается — там вьюэтовский clearable чужого поля.
  const editorClearTarget = (element) => {
    const cell = element.closest ? element.closest('.cell_editable') : null;
    if (!cell) return null;
    const control = element.closest('button, [role="button"]');
    const hintNode = control || element;
    const hints = [
      element.className || '',
      hintNode.className || '',
      hintNode.getAttribute('aria-label') || '',
    ].join(' ');
    if (/close-circle|clear|сброс|очист/i.test(hints)) return cell;
    if (control && control.querySelector('i.mdi-close-circle')) return cell;
    return null;
  };
  let lastChoicePress = null;
  document.addEventListener('pointerdown', (event) => {
    const element = event.target;
    lastChoicePress = null;
    if (!element || typeof element.closest !== 'function') return;
    const control = choiceControlOf(element);
    if (control instanceof HTMLInputElement && control.type === 'checkbox') {
      lastChoicePress = { control: control, checked: control.checked };
    }
  }, true);
  const choiceBefore = (element) => {
    const control = choiceControlOf(element);
    if (!control) return null;
    if (control instanceof HTMLInputElement && control.type === 'checkbox') {
      if (choiceOptionName(element) !== null) return null;
      if (lastChoicePress && lastChoicePress.control === control) {
        return String(lastChoicePress.checked);
      }
      // Нативный checkbox переключает checked до dispatching click, поэтому
      // при прямом клике по input capture-фаза видит уже новое состояние.
      if (element === control) return String(!control.checked);
      return String(control.checked);
    }
    if (control instanceof HTMLInputElement && control.type === 'radio') {
      const cell = control.closest('.cell_editable');
      if (!cell) return null;
      const selected = Array.from(cell.querySelectorAll('input[type="radio"]')).find(
        input => input.name === control.name && input.checked
      );
      return selected ? boundLabel(selected) : null;
    }
    return control.hasAttribute('aria-checked')
      ? String(control.getAttribute('aria-checked') === 'true') : null;
  };
  const choiceValue = (element) => {
    const control = choiceControlOf(element);
    if (!control) return null;
    if (choiceKind(element) === 'checkbox') {
      const option = choiceOptionName(element);
      if (option !== null) return option;
      const before = choiceBefore(element);
      return before === null ? null : String(before !== 'true');
    }
    let raw = element === control ? '' : (element.textContent || '');
    if (!raw.trim()) raw = isChoiceInput(control)
      ? (boundLabel(control) || '') : (control.textContent || '');
    const clean = raw.replace(/\\s+/g, ' ').trim().slice(0, 200);
    return clean.length > 0 ? clean : null;
  };
  const choiceBoolState = (control) => {
    if (control instanceof HTMLInputElement && control.type === 'checkbox') {
      return String(control.checked);
    }
    return control.hasAttribute('aria-checked')
      ? String(control.getAttribute('aria-checked') === 'true') : null;
  };
  // Опция-переключатель поповера: клик по выбранной опции снимает её выбор.
  // Флаг «опция была выбрана до клика» читается на capture-фазе, до toggle
  // контрола; radio и опции без признака выбранности не снимаются (null).
  const choiceChecked = (element) => {
    if (choiceOptionName(element) === null) return null;
    const control = choiceControlOf(element);
    if (!control) return null;
    if (control instanceof HTMLInputElement && control.type === 'checkbox') {
      if (lastChoicePress && lastChoicePress.control === control) {
        return lastChoicePress.checked;
      }
      return element === control ? !control.checked : control.checked;
    }
    return control.hasAttribute('aria-checked')
      ? control.getAttribute('aria-checked') === 'true' : null;
  };
  const editorPathOf = (element) => {
    const cell = element.closest ? element.closest('.cell_editable') : null;
    return cell ? cssPathOf(cell) : null;
  };
  const editorValueOf = (element) => {
    const cell = element.closest ? element.closest('.cell_editable') : null;
    if (!cell) return null;
    const before = choiceBefore(element);
    if (before !== null) return before;
    return String(cell.innerText || cell.textContent || '').replace(/\\s+/g, ' ').trim();
  };
  // Модель наборов (2.26): мульти-ячейка с выбором нескольких значений держит
  // чипы, каждый со своим крестиком очистки. Её текстовое состояние — склейка
  // чипов (innerText), и такая склейка не совпадает ни с одним before/after
  // истории, записанной поштучно. Чипы читаются по крестику очистки: каждый
  // i.mdi-close-circle — descendant своего чипа, текст чипа — ближайший
  // предок-контейнер крестика. Меньше двух чипов — набор не отдаём (одиночная
  // ячейка описывается editorValueOf как прежде).
  const chipListOf = (cell) => {
    if (!cell || typeof cell.querySelectorAll !== 'function') return [];
    const crosses = Array.from(cell.querySelectorAll('i.mdi-close-circle'));
    if (!crosses.length) return [];
    const texts = [];
    const seen = new Set();
    for (const cross of crosses) {
      const chip = cross.closest('.selected-item, [class*="tag"], [class*="chip"]') || cross.parentElement;
      if (!chip) continue;
      const raw = String(chip.innerText || chip.textContent || '').replace(/\\s+/g, ' ').trim();
      if (!raw || seen.has(raw)) continue;
      seen.add(raw);
      texts.push(raw);
      if (texts.length >= 8) break;
    }
    return texts;
  };
  const chipTextsOf = (cell) => {
    const texts = chipListOf(cell);
    return texts.length >= 2 ? texts : null;
  };
  // Набор чипов ячейки для факта записи: массив строк для мульти-ячейки, иначе
  // null (сборщик берёт editor_value). Снимок снимается до мутации кликом.
  const editorValuesOf = (element) => {
    const cell = element.closest ? element.closest('.cell_editable') : null;
    if (!cell) return null;
    return chipTextsOf(cell);
  };
  const describe = (element) => {
    const field = isEditingField(element);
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
    const semanticLabel = owner ? owner.getAttribute('aria-label') : boundLabel(element);
    const label = field
      ? (element.getAttribute('aria-label') || boundLabel(element))
      : (text.length > 0 ? null : semanticLabel);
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
  const selectValues = new WeakMap();
  let lastChoiceLabel = null;
  document.addEventListener('click', (event) => {
    const element = event.target;
    // Второй клик жеста несёт факт dblclick; клики 3+ (тройное нажатие) — отдельные шаги.
    if (event.detail === 2) return;
    if (!element || typeof element.closest !== 'function') return;
    if (element instanceof HTMLSelectElement) selectValues.set(element, element.value);
    const control = choiceControlOf(element);
    if (isChoiceInput(control) && lastChoiceLabel &&
        lastChoiceLabel.control === control && event.timeStamp - lastChoiceLabel.t <= 500) {
      lastChoiceLabel = null;
      return;
    }
    const described = describe(element);
    const booleanCheckbox = choiceKind(element) === 'checkbox' &&
      choiceOptionName(element) === null;
    const value = booleanCheckbox ? null : choiceValue(element);
    const before = choiceBefore(element);
    const label = element.closest('label');
    const labelTriggered = Boolean(
      (booleanCheckbox || value) && label && label.control === control &&
      element !== control
    );
    const labelMarker = {};
    lastChoiceLabel = labelTriggered
      ? { control: control, t: event.timeStamp, marker: labelMarker } : null;
    if (labelTriggered) {
      setTimeout(() => {
        if (lastChoiceLabel && lastChoiceLabel.marker === labelMarker) {
          lastChoiceLabel = null;
        }
      }, 0);
    }
    const fact = {
      type: 'click',
      epoch: epoch,
      detail: event.detail,
      choice_value: value,
      choice_before: before,
      choice_checked: choiceChecked(element),
      choice_kind: choiceKind(element),
      choice_list: Boolean(element.closest(
        '[role="combobox"], [aria-haspopup="listbox"], [aria-expanded], .dropdown-icon'
      )),
      editor_clear: Boolean(editorClearTarget(element)),
      editor_css_path: editorPathOf(element),
      editor_value: editorValueOf(element),
      // Модель наборов (2.26): набор чипов мульти-ячейки до мутации кликом —
      // «до» состояния ячейки как множества, а не склейки. null у одиночных
      // ячеек (сборщик берёт editor_value).
      editor_values: editorValuesOf(element),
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
      t: eventTime(event),
    };
    lastChoicePress = null;
    if (booleanCheckbox) {
      // Итоговое состояние читается после default action (toggle label/input):
      // capture-фаза для прямого input уже видит новое checked, а для label —
      // прежнее, поэтому фактическую пару даёт только отложенное чтение.
      const stateControl = control;
      setTimeout(() => {
        if (stateControl) {
          const after = choiceBoolState(stateControl);
          if (after !== null) {
            fact.choice_value = after;
            fact.choice_before = before;
          }
        }
        buffer.push(fact);
        flush(false);
      }, 0);
    } else {
      buffer.push(fact);
      flush(false);
    }
  }, true);
  document.addEventListener('dblclick', (event) => {
    const element = event.target;
    if (!element || typeof element.closest !== 'function') return;
    const described = describe(element);
    buffer.push({
      type: 'dblclick',
      epoch: epoch,
      editor_css_path: editorPathOf(element),
      editor_value: editorValueOf(element),
      editor_values: editorValuesOf(element),
      test_id: described.test_id,
      label: described.label,
      text: described.text,
      css: described.css,
      text_matches: textMatches(described.text),
      text_parts: textPartsOf(element),
      css_path: described.css_path,
      t: eventTime(event),
    });
    flush(false);
  }, true);
  document.addEventListener('focusin', (event) => {
    if (event.target instanceof HTMLSelectElement) {
      selectValues.set(event.target, event.target.value);
    }
    const element = editingHost(event.target);
    if (!element || typeof element.closest !== 'function') return;
    const described = describe(element);
    buffer.push({
      type: 'field_focus',
      epoch: epoch,
      t: eventTime(event),
      editor_css_path: editorPathOf(element),
      value: editingFactValue(element),
      test_id: described.test_id,
      label: described.label,
      placeholder: described.placeholder,
      css: described.css,
      css_path: described.css_path,
    });
    flush(false);
  }, true);
  document.addEventListener('focusout', (event) => {
    if (!editingHost(event.target)) return;
    buffer.push({ type: 'field_end', epoch: epoch, t: eventTime(event) });
    flush(false);
  }, true);
  document.addEventListener('input', (event) => {
    const element = editingHost(event.target);
    if (!element) return;
    const value = editingFactValue(element);
    // Снимок самодостаточен: фокус мог начаться до старта записи (автофокус,
    // возобновление stop→start) — факты field_focus такого периода могли не
    // дожить до приёмника, дескриптор в снимке позволяет собрать шаг.
    const described = describe(element);
    buffer.push({
      type: 'field_input',
      epoch: epoch,
      t: eventTime(event),
      editor_css_path: editorPathOf(element),
      value: value,
      test_id: described.test_id,
      label: described.label,
      placeholder: described.placeholder,
      css: described.css,
      css_path: described.css_path,
    });
    flush(false);
  }, true);
  document.addEventListener('keydown', (event) => {
    const key = event.key;
    if (typeof key !== 'string' || key === '') return;
    if (key === 'Shift' || key === 'Control' || key === 'Alt' || key === 'Meta') return;
    buffer.push({ type: 'key', epoch: epoch, key: key, t: eventTime(event) });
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
    const value = String(element.value == null ? '' : element.value);
    const before = selectValues.has(element) ? selectValues.get(element) : value;
    selectValues.set(element, value);
    buffer.push({
      type: 'select',
      epoch: epoch,
      value: value,
      before_value: before,
      editor_css_path: editorPathOf(element),
      test_id: element.getAttribute('data-testid') || null,
      label: element.getAttribute('aria-label') || boundLabel(element),
      css: cssOf(element),
      css_path: cssPathOf(element),
      // Метка события (D-2(iii)): закрывает серию наведений по порогу сборщика.
      t: eventTime(event),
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
      t: eventTime(event),
    });
    flush(false);
  }, true);
  const wheelScrollTimes = new Map();
  const wheelScrollTargets = (element) => {
    const targets = [document];
    let node = element;
    while (node && node.nodeType === 1) {
      if (node === document.body || node === document.documentElement) break;
      const style = window.getComputedStyle(node);
      const scrollable = /(auto|scroll)/.test(style.overflowX + ' ' + style.overflowY) &&
        (node.scrollWidth > node.clientWidth || node.scrollHeight > node.clientHeight);
      if (scrollable) targets.push(node);
      node = node.parentElement;
    }
    return targets;
  };
  document.addEventListener('wheel', (event) => {
    const element = event.target;
    if (!element || typeof element.closest !== 'function') return;
    const described = describe(element);
    for (const target of wheelScrollTargets(element)) {
      wheelScrollTimes.set(target, event.timeStamp);
    }
    const deltaFactor = event.deltaMode === 1 ? 16 :
      (event.deltaMode === 2 ? window.innerHeight : 1);
    buffer.push({
      type: 'wheel',
      epoch: epoch,
      t: eventTime(event),
      test_id: described.test_id,
      label: described.label,
      css: described.css,
      css_path: described.css_path,
      x: Math.round(event.clientX),
      y: Math.round(event.clientY),
      delta_x: event.deltaX * deltaFactor,
      delta_y: event.deltaY * deltaFactor,
      shift: event.shiftKey === true,
    });
    flush(false);
  }, true);
  window.addEventListener('scroll', (event) => {
    const source = event.target;
    const isWindow = source === document || source === window;
    const scrollTarget = isWindow ? document : source;
    const wheelTime = wheelScrollTimes.get(scrollTarget);
    if (wheelTime !== undefined) {
      const age = event.timeStamp - wheelTime;
      if (age >= 0 && age < 500) {
        wheelScrollTimes.set(scrollTarget, event.timeStamp);
        return;
      }
      wheelScrollTimes.delete(scrollTarget);
    }
    if (!isWindow && (!source || typeof source.scrollLeft !== 'number' ||
        typeof source.scrollTop !== 'number')) return;
    const described = isWindow ? null : describe(source);
    if (described && !described.test_id && !described.css && !described.css_path) return;
    buffer.push({
      type: 'scroll',
      epoch: epoch,
      t: eventTime(event),
      test_id: described ? described.test_id : null,
      label: described ? described.label : null,
      css: described ? described.css : null,
      css_path: described ? described.css_path : null,
      x: Math.round(isWindow ? window.scrollX : source.scrollLeft),
      y: Math.round(isWindow ? window.scrollY : source.scrollTop),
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
        t: eventTime(event),
      });
      dragFrom = null;
      flush(false);
    }, true);
  });
  // Модель наборов (2.26): наблюдатель ячеек. Факт клика снимает набор чипов
  // ДО мутации (capture-фаза), поэтому конечное состояние мульти-ячейки (после
  // последнего клика) иначе не фиксируется: история получила бы after=кликнутой
  // опцией, а не полным набором, и реплей не смог бы сопоставить состояние.
  // MutationObserver читает набор ПОСЛЕ мутации DOM и отдаёт факт
  // editor_state; дедупликация — по изменению набора (ячейка, у которой чипы
  // не изменились, факта не даёт). Наблюдатель заводится после готовности
  // документа: на document_start documentElement может ещё не существовать.
  // Мульти-ячейка сопровождается и после ухода из мульти-набора: одиночный
  // чип и пустота тоже пишутся срезом, иначе в editor_final_states остаётся
  // устаревший набор. Обычные одиночные ячейки ведёт editor_value.
  const lastChipSetSignatures = new Map();
  const trackedChipPaths = new Set();
  let chipScanScheduled = false;
  let chipObserverArmed = false;
  const scanChipCells = () => {
    chipScanScheduled = false;
    const cells = document.querySelectorAll('.cell_editable');
    for (const cell of cells) {
      const texts = chipListOf(cell);
      const isMulti = texts.length >= 2;
      const path = cssPathOf(cell);
      const signature = JSON.stringify(texts);
      if (lastChipSetSignatures.get(path) === signature) continue;
      lastChipSetSignatures.set(path, signature);
      if (isMulti) {
        trackedChipPaths.add(path);
      } else if (!trackedChipPaths.has(path)) {
        continue; // одиночная ячейка — состояние ведёт editor_value
      }
      buffer.push({
        type: 'editor_state',
        epoch: epoch,
        editor_css_path: path,
        editor_values: isMulti ? texts : (texts.length === 1 ? texts[0] : ''),
        t: now(),
      });
    }
    if (buffer.length > 0) flush(false);
  };
  const scheduleChipScan = () => {
    if (chipScanScheduled) return;
    chipScanScheduled = true;
    // setTimeout(0) — макрозадача после всех микрозадач текущей мутации,
    // включая перерисовку Vue: снимок видит уже обновлённый DOM ячейки.
    setTimeout(scanChipCells, 0);
  };
  const mutationTouchesCell = (mutation) => {
    let node = mutation.target;
    if (node.nodeType === 3) node = node.parentElement; // текстовый узел
    if (node && node.nodeType === 1 && typeof node.closest === 'function' &&
        node.closest('.cell_editable')) {
      return true;
    }
    const lists = [mutation.addedNodes, mutation.removedNodes];
    for (const list of lists) {
      for (const child of list) {
        if (!child || child.nodeType !== 1) continue;
        if (typeof child.matches === 'function' && child.matches('.cell_editable')) {
          return true;
        }
        if (typeof child.querySelector === 'function' &&
            child.querySelector('.cell_editable')) {
          return true;
        }
      }
    }
    return false;
  };
  const armChipObserver = () => {
    if (chipObserverArmed) return;
    chipObserverArmed = true;
    if (typeof MutationObserver !== 'function' || !document.documentElement) return;
    const chipObserver = new MutationObserver((mutations) => {
      for (const mutation of mutations) {
        if (mutationTouchesCell(mutation)) {
          scheduleChipScan();
          return;
        }
      }
    });
    chipObserver.observe(document.documentElement, {
      childList: true,
      subtree: true,
      characterData: true,
    });
    scheduleChipScan();
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', armChipObserver, { once: true });
  } else {
    armChipObserver();
  }
  window.addEventListener('pagehide', () => flush(true));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flush(false);
  });
  if (typeof window.__fbgRecordEvents === 'function') {
    window.__fbgRecordEvents(JSON.stringify([{ type: 'doc_start', epoch: epoch,
      path: location.pathname + location.search, t: now() }]));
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

    Пределы структурного css-пути записи (follow-up D-2(v)) и имя флага
    установившегося скрипта подставляются в источник RECORD заменой
    уникальных маркеров — ``str.format`` запрещён, источник полон фигурных
    скобок; OFF пределов не несёт и возвращается дословно.
    """

    if mode is InjectionMode.OFF:
        return _OFF_SOURCE
    if mode is InjectionMode.RECORD:
        source = _RECORD_SOURCE
        source = source.replace("__FBG_CSS_PATH_MAX_DEPTH__", str(css_path_max_depth))
        source = source.replace("__FBG_CSS_PATH_MAX_CHARS__", str(css_path_max_chars))
        source = source.replace("__FBG_INSTALLED_FLAG__", RECORD_INSTALLED_FLAG)
        return source
    raise NotImplementedError(f"режим инъекции '{mode.value}' не поддерживается")


def record_diagnostics_script() -> str:
    """Скрипт-зонд состояния записываемого документа для журнала записи.

    Потребитель — аксессор записи сессии: зонд читается один раз, когда сегмент
    закрылся без единого факта, и должен ответить, доходит ли поток фактов до
    Python и наблюдает ли скрипт тот документ, где происходили действия.
    Возвращает объект одного evaluate; имена биндинга доставки и флага
    установившегося скрипта берутся из констант модуля — единственного владельца
    механики record (AD-4), — поэтому зонд не расходится с тем, что реально
    стоит в странице.

    Состав снимка: адрес и готовность документа, ``typeof`` биндинга доставки,
    признак установившегося record-скрипта, признаки верхнего фрейма (скрипт
    ставит слушатели только в нём), число iframe и объём отрисованного тела —
    по последней видно и пустой, и ещё не отрисовавшийся документ.
    """

    return (
        "(() => ({"
        "href: location.href,"
        "ready: document.readyState,"
        "title: document.title,"
        f"binding: typeof window.{RECORD_BINDING_NAME},"
        f"installed: window.{RECORD_INSTALLED_FLAG} === true,"
        "top: window === window.top,"
        "iframes: document.querySelectorAll('iframe').length,"
        "body_chars: document.body ? document.body.innerHTML.length : -1,"
        "}))()"
    )


class ActionInjection:
    """Владелец режима инъекции (AD-4): mount разворачивает механику в странице.

    Смена режима после монтирования запрещена. RECORD регистрирует биндинги
    событий и SPA-переходов; OFF ничего не регистрирует. Пределы структурного
    css-пути фиксируются при создании и действуют только в RECORD.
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

    async def mount(
        self,
        mounter: InitScriptMounter,
        on_transition: Callable[..., None] | None = None,
        on_events: Callable[..., None] | None = None,
    ) -> None:
        """Доставляет механику текущего режима приёмнику (AD-4/AD-5).

        Скрипт — до первого перехода страницы; биндинги — только в RECORD
        (Runtime.addBinding), регистрация до той же навигации.
        В record приёмники событий записи и переходов обязательны оба.
        """

        if self._mode is InjectionMode.RECORD:
            if on_events is None or on_transition is None:
                raise RuntimeError(
                    "режим record требует приёмников событий и переходов (биндинги)"
                )
            await mounter.expose_binding(RECORD_BINDING_NAME, on_events)
            await mounter.expose_binding(SPA_BINDING_NAME, on_transition)
        await mounter.add_init_script(
            source_for(
                self._mode,
                css_path_max_depth=self._css_path_max_depth,
                css_path_max_chars=self._css_path_max_chars,
            )
        )
        self._mounted = True
