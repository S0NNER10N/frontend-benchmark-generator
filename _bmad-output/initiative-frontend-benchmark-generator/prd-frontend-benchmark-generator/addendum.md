# Addendum к PRD Frontend Benchmark Generator

Материалы глубже уровня требований: исследования, отклонённые альтернативы,
технические детали для архитектуры и UX-спецификации.

## 1. Исследование аналогов (веб-дайджест, 2026-11-19)

Часть страниц недоступна (404/пустая SPA); данные взяты из официальных репозиториев
или помечены как недоступные.

### Chrome DevTools Recorder
Запись в JSON: шаги `click`, `change`, `navigate`, `waitForElement`, `waitForExpression` и др.;
несколько fallback-селекторов на шаг; вне DevTools UI запись программно недоступна,
но есть экспорт и программный реплей. Кнопка «Measure performance» = реплей + трейс.
Самый близкий образец формата сценария.
- https://developer.chrome.com/docs/devtools/recorder (+ /reference)

### @puppeteer/replay
Официальный движок реплея Recorder-JSON: CLI (`npx @puppeteer/replay rec.json`) и
библиотека (`parse`/`createRunner`); класс `PuppeteerRunnerExtension` с хуками
beforeAllSteps/beforeEachStep/afterEachStep — готовая точка для пошаговых замеров.
Есть конвертеры в Cypress/Nightwatch/WebdriverIO/TestCafe. Экосистема Node — не Python.
- https://github.com/puppeteer/replay (docs/Schema.md — 404)

### Playwright
Codegen пишет код (не декларативный JSON). Locators + actionability-автожидание
(visible/stable/receives events/enabled). `page.goto` ждёт `load` по умолчанию;
опции commit/domcontentloaded/networkidle — networkidle официально DISCOURAGED
(«нет соединений ≥500 мс»), доки признают отсутствие универсального сигнала
«страница загружена» (гидрация). Tracing → trace.zip. Лучшая база для реплея/замеров.
- https://playwright.dev/docs/codegen, /docs/navigations, /docs/actionability,
  /docs/trace-viewer, /docs/api/class-page

### CDP напрямую
Домен Input умеет только синтезировать ввод (dispatchMouseEvent/dispatchKeyEvent/
dispatchTouchEvent/insertText); событий о действиях пользователя в протоколе нет.
«Подслушивание» — только инъекцией JS-листенеров (addScriptToEvaluateOnNewDocument /
Runtime.addBinding), так устроены рекордеры-расширения.
- https://chromedevtools.github.io/devtools-protocol/tot/Input/ (SPA пустая; протокол
  взят из json/browser_protocol.json репозитория ChromeDevTools)

### Прочее
- **Selenium IDE** — Electron+расширение, сценарии .side (JSON), несколько локаторов
  с фолбэком, CLI-runner; перфоманс не умеет (схема .side — 404). https://www.selenium.dev/selenium-ide/
- **Headless Recorder (Checkly)** — deprecated с 12.2022. https://github.com/checkly/headless-recorder
- **sitespeed.io / Browsertime** — синтетика по URL/сценариям, throttling, статистика
  регрессий Mann-Whitney U; записи пользователя нет. https://www.sitespeed.io/documentation/sitespeed.io/
- **Grafana k6 browser** (xk6-browser влился в ядро v0.52+) — CDP-браузер с
  Playwright-подобным API, scenario-итераторы, thresholds, метрики
  browser_web_vital_fcp/lcp/cls/inp/ttfb и browser_http_req_duration c p90/p95.
  Важно: Web Vitals не агрегируются для клиентских переходов SPA.
  https://grafana.com/docs/k6/latest/javascript-api/k6-browser/, https://github.com/grafana/xk6-browser
- **Lighthouse user flows (v10)** — режимы navigation / timespan / snapshot;
  многошаговый флоу — только через API (Puppeteer).
  https://github.com/GoogleChrome/lighthouse/blob/main/docs/user-flows.md

### Выводы исследования
1. Формат сценария стандартизован индустрией: JSON Chrome Recorder — брать за образец
   (шаги + fallback-селекторы + waitForElement); интерпретатор писать свой на Playwright.
2. Ожидание «отработано» как load + автоожидание целевого элемента шага; networkidle
   ненадёжен; для SPA ждать элемент, а не сеть.
3. Методика замера: хуки вокруг шага (per-step тайминги), N повторений, отброс warmup,
   percentiles, Mann-Whitney U для регрессий — всё уже изобретено в k6/sitespeed.
4. Аутентификация: ручной логин один раз + перенос состояния (storageState) — ровно схема ТЗ.
5. Связка «запись → бенчмарк с вырезанием простоёв» из коробки не существует ни у кого — ниша подтверждена.
6. Питфоллы: динамические селекторы (нужен fallback-набор), гидрация (ранние клики теряются),
   логин между итерациями, Web Vitals на клиентских роутах SPA.

## 2. Осмотр SUT: seaf-archtool-core (2026-11-19)

Портал «Архитектура как код» на базе DocHub. Не монорепо: один package.json,
`main: src/backend/main.mjs`; внутри `src/`: `frontend/` (Vue SPA), `backend/`
(Express), `ide/` (мосты IDEA/VSCode), `building/`; плюс `plugins/` и `libs/`.

- **Frontend:** Vue 3.5 + Vuetify 4 + Vuex 4 + vue-router 5; сборщик @vue/cli-service
  (webpack 5), конфиг `vue.config.cjs`; точка входа `src/frontend/main.js`/`index.js`.
- **Порты:** dev-server UI — 9090 (`vue.config.cjs`); backend Express — 3030
  (`src/backend/main.mjs:65`), вариант 3000 через dev-скрипты.
- **Аутентификация:** OIDC через `oidc-client-ts`; настройки `src/frontend/oidc-settings.js`
  (authority из env, `redirect_uri=/login`, `response_type=code`); `signinRedirect` в
  `src/frontend/auth/oidc-client.js:280`; маршруты `/login`, `/logout`
  (`src/frontend/router/routes.js:65–74`); собственная форма логина отсутствует —
  редирект на внешний IdP; OIDC опционален (`env.hasOidcAuthority`) — локально портал
  работоспособен без него.
- **Маршрутизация:** одно SPA, history-mode (`createWebHistory`,
  `src/frontend/router/index.js`); hash — только в режиме IDE-плагина. Маршруты:
  `/main`, `/problems`, `/techradar`, `/search`, `/architect/*`, `/docs/*`.
- **Локальный запуск:** только UI — `npm run serve` (:9090); полный стек —
  `dev-backend-bh-up` (backend :3000) + `dev-backend-ui-up` (UI :9090 с прокси
  `VUE_APP_PROXY_BACKEND_URL`). Прод: `npm run backend` (build + Express), есть Dockerfile.
- **Тестовая инфраструктура:** e2e/perf отсутствуют; только Jest unit/snapshot
  (`tests/frontend`, `tests/browser/plantuml`, `tests/backend`) и Stryker mutation
  (`test:mutation`). Единственный CDP-опыт — хелпер JCEF-браузера IDE:
  `tests/plugins/kadzo/support/jcef-cdp.ts`.

Следствие для архитектуры: стартовый маршрут прогона — параметр сценария
(`start_path`), а не URL целиком; auth-редирект — главный риск интеграционных сценариев;
SPA-переходы нужно отличать от полных навигаций при записи.

## 3. Отклонённые альтернативы и обоснования

- **Генерируемый Python-код вместо JSON** (как у Playwright codegen): удобен для
  ручной правки, но плохо машиночитаем и плохо валидируется, усложняет версионирование
  схемы и переиспользование прогонщиком. Отклонено (NG-5); пересмотр — только если
  спрос на ручную доработку сценариев окажется массовым.
- **Фиксированная стратегия networkidle:** точнее для SPA, но официально не рекомендуется
  в Playwright (discouraged) и опасна на polling/WS-соединениях портала (R-5).
  Выбрана конфигурируемая стратегия с экспериментальной фиксацией дефолта (OQ-1).
- **@puppeteer/replay как движок реплея:** готовые хуки шагов, но Node-экосистема
  против заданного стека Python; перенос форматных решений проще, чем встраивание JS-движка.
- **Слушание пользовательских действий через CDP-события:** невозможно по спецификации
  протокола; единственный путь — инъекция слушателей (см. R-4).

## 4. Заметки на будущее (после v1)

- Сравнение прогонов: Mann-Whitney U по распределению времён итераций двух прогонов
  (практика sitespeed.io); JSON-отчёты FR-18 уже дают входные данные.
- Дополнительные метрики из браузера (FCP/LCP/INP и т.п.) на navigation-шагах;
  помнить: на SPA-переходах Web Vitals не агрегируются надёжно.
- storageState для запуска прогона без ручного логина в CI — но это NG-3, изменение целей.

## 5. Фаза-блокеры для архитектуры (из ревью 2026-11-19)

Решения, которые PRD намеренно оставил архитектуре, но принять их нужно ДО начала
имплементации ядра — переделка после реализации означает переписывание.

Из числа блокеров снято решением пользователя (2026-11-19) проектирование модели
сессий аутентификации: инструмент не участвует в аутентификации вовсе (FR-3, FR-13) —
окно портала открывается на URL из конфига, вход выполняется вручную, прогон идёт
в той же живой сессии. Истечение OIDC-сессии внутри длинного прогона остаётся
риском (R-3, OQ-2); невидимый режим прогона исключён из v1 (FR-14) как несовместимый
с ручным входом без переноса состояния.

- **АБ-1. Методика учёта накладных инструмента.** Настенное время шага неизбежно
  включает подбор локатора, actionability-ожидание и обмен по CDP. Требуется:
  какие интервалы выделяются в самостоятельные тайминги отчёта, как считается бюджет
  добавленной задержки между «загрузка завершена» и «следующий шаг начат»
  (значение — ASSUMPTION A11 в PRD), как валидировать, что инструмент не искажает замер.
  Связано: NFR-3.
- **АБ-2. Таксономия шагов и схема JSON.** Классификация переходный/непереходный
  (включая распознавание pushState при записи), правила коалесинга ввода, значимость
  hover/scroll, представление траектории drag & drop, набор резервных селекторов,
  viewport и `start_path`. Определяет схему сценария (`schema_version`), интерпретатор
  реплея и агрегаты шагов; изменение после реализации = переписывание ядра.
  Связано: FR-4, FR-5, FR-7, FR-20, R-9.

В состав АБ-2 также входят (из ревью, не блокируют старт, влияют на ядро): два класса
завершения шага в реплее (переходный ждёт стратегию из FR-2; непереходный — только
actionability) и буферизация событий рекордера с доставкой при навигации (R-9).
