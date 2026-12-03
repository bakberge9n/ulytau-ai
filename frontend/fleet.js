/* Authenticated fleet views. No simulator data, browser secrets or external transport. */
(() => {
  'use strict';
  const CHANNELS = {telegram: 'Telegram', whatsapp: 'WhatsApp', gmail: 'Gmail'};
  const incidentDateFormatter = new Intl.DateTimeFormat('ru-RU', {timeZone: 'Etc/GMT-5',
    day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit'});
  function incidentDate(value) {
    return value == null ? '—' : incidentDateFormatter.format(new Date(value * 1000)) + ' (UTC+5)';
  }
  const TOPICS = {violations: 'Нарушения Yellow Line', parking: 'События парковки', camera_offline: 'Сбой камеры', camera_recovered: 'Восстановление камеры'};
  const HEALTH = {healthy: 'Работает', offline: 'Сбой', suspect: 'Проверяется сбой', recovering: 'Проверяется восстановление', unknown: 'Состояние неизвестно', starting: 'Запуск / ожидание', maintenance: 'Обслуживание', disabled: 'Отключена в настройках', unmonitored: 'Без мониторинга'};
  const REVIEWS = {pending: 'Ожидает сотрудника', confirmed: 'Подтверждено сотрудником', rejected: 'Отклонено сотрудником', resolved: 'Устранено / закрыто'};
  const ROLE_HELP = {
    operator: 'Оператор · журнал, поиск автомобилей, аналитика, уведомления и состояние камер.',
    inspector: 'Сотрудник, оформляющий штрафы · проверка материалов и подтверждение неустранённых нарушений. Решения сохраняются с именем учётной записи и временем.',
    admin: 'Администратор · камеры, зоны, пороги, сроки устранения и получатели уведомлений; проверка материалов.'
  };
  let auditRequest = null;
  const F = {sessionVersion: 0, view: 'journal', controller: null, sequence: 0, timer: null, dialogController: null, dialogSequence: 0,
    actions: new Set(), caseCursors: [''], casePage: 0, caseNext: null, caseOffset: 0, caseNextOffset: null, caseFilters: {},
    cameraOffset: 0, incidentOffset: 0, cameraTotal: 0, incidentTotal: 0, cameras: [],
    regionMap: null, previewUrl: null, pendingIncidentCamera: null,
    notificationRevision: null, notificationsStale: false, teamManaged: false, settingsRevision: null, settingsBase: null, sourceRevision: null,
    sources: [], adminOffset: 0, adminQuery: '', editedCamera: null, editorVersion: 0, editorKey: null, cameraDrafts: new Map(), settingsBusy: false, adminLoaded: false,
    caseApplied: {mode: 'current', limit: 20, q: '', camera_id: ''}, cameraApplied: {limit: 20, state: 'all', q: ''}, incidentApplied: {camera_id: '', status: 'all'}};
  const panel = $('fleetPanel');
  const button = (text, handler, className = 'btn secondary small') => {
    const result = node('button', text, className); result.type = 'button';
    if (handler) result.addEventListener('click', handler);
    return result;
  };
  const badge = (text, kind = 'unknown') => node('span', text, 'badge ' + kind);
  const errorBox = (id, message) => showError(id, message);
  const canReview = () => ['inspector', 'admin'].includes(state.role);
  const empty = (title, explanation) => {
    const el = node('div', null, 'fleet-empty');
    el.append(node('strong', title), node('span', explanation)); return el;
  };
  function dateInput(id) {
    if (!$(id).value) return undefined;
    const value = new Date($(id).value).getTime() / 1000;
    if (!Number.isFinite(value)) throw new Error('Укажите корректную дату и время.');
    return value;
  }
  function build() {
    panel.innerHTML = `
      <div id="fleetError" class="error-box fleet-error" role="alert" hidden></div>
      <div id="casesView" class="fleet-stack" hidden>
        <section class="card"><div class="card-body">
          <div class="fleet-toolbar"><div><h2>Материалы со всех камер</h2><p class="fleet-help">Один подтверждённый номер — одна актуальная карточка. Каждое событие камеры сохраняет свои кадры, время и решение.</p></div><button id="casesRefresh" class="btn secondary small" type="button">Обновить</button></div>
          <p class="notice fleet-panel-note">В актуальные карточки входят неустранённые события, проверенные сотрудником. Совпадение формата номера или уверенность OCR сами по себе не означают подтверждение. Похожие номера автоматически не объединяются.</p>
          <form id="casesFilter"><div class="fleet-controls">
            <div><label for="caseMode">Список</label><select id="caseMode"><option value="current">Актуальные подтверждённые</option><option value="pending">Очередь проверки</option><option value="confirmed">Подтверждённые события</option><option value="rejected">Отклонённые события</option><option value="resolved">Устранённые события</option><option value="all">Вся история проверки</option></select></div>
            <div><label for="caseQuery">Поиск по ГРНЗ</label><input id="caseQuery" maxlength="64" placeholder="Номер или его часть" autocomplete="off"></div>
            <div><label for="caseCamera">Камера</label><select id="caseCamera"><option value="">Все камеры</option></select></div>
            <div id="caseFromWrap"><label for="caseFrom">Зафиксировано с</label><input id="caseFrom" type="datetime-local"></div>
            <div id="caseToWrap"><label for="caseTo">Зафиксировано до, не включая</label><input id="caseTo" type="datetime-local"></div>
            <div><label for="caseLimit">На странице</label><select id="caseLimit"><option value="20">20</option><option value="50">50</option></select></div>
          </div><div class="filter-footer"><p id="caseScope" class="fleet-help">Период по времени фиксации и камера ограничивают исходные события в карточках.</p><button class="btn small" type="submit">Применить</button></div></form>
        </div></section>
        <div><div id="caseSummary" class="fleet-toolbar muted small" aria-live="polite"></div><div id="caseList" class="case-grid"></div><section id="caseAttention" hidden><h3 style="margin:20px 0 12px">Материалы требуют внимания</h3><p class="fleet-help fleet-panel-note">Подтверждённые ранее материалы сейчас не удалось проверить целиком. Они не представлены как готовые карточки.</p><div id="caseAttentionList" class="case-grid"></div></section><div id="casePager" class="fleet-pager"></div></div>
      </div>
      <div id="camerasView" class="fleet-stack" hidden>
        <div class="actions"><button id="openPhoneCameras" class="btn" type="button">Подключение и трансляции</button><button id="openIncidents" class="btn secondary" type="button">Сбои камер</button><button id="camerasRefresh" class="btn secondary small" type="button">Обновить</button></div>
        <section class="card" data-camera-pane="cameras"><div class="card-body">
          <div class="fleet-toolbar"><div><h2>Список камер</h2><p id="monitorStatus" class="fleet-help">Состояние службы мониторинга ещё не получено.</p></div></div>
          <details class="fleet-panel-note"><summary>Состояние служб</summary><div id="fleetServiceSummary" class="fleet-service-grid"></div></details><form id="camerasFilter"><div class="fleet-controls">
            <div><label for="cameraHealth">Состояние</label><select id="cameraHealth"><option value="all">Все состояния</option><option value="healthy">Работает</option><option value="offline">Сбой</option><option value="suspect">Проверяется сбой</option><option value="recovering">Проверяется восстановление</option><option value="unknown">Состояние неизвестно</option><option value="starting">Запуск / ожидание</option><option value="maintenance">Обслуживание</option><option value="disabled">Отключена в настройках</option><option value="unmonitored">Без мониторинга</option></select></div>
            <div><label for="cameraQuery">Камера или адрес</label><input id="cameraQuery" maxlength="100" placeholder="ID или часть адреса" autocomplete="off"></div>
            <div><label for="cameraPageSize">На странице</label><select id="cameraPageSize"><option value="20">20</option><option value="50">50</option><option value="100">100</option></select></div>
          </div><div class="filter-footer"><p class="fleet-help">Завершение обработки файла показывается отдельно от сбоя камеры. Отключённый мониторинг не подтверждает исправность.</p><button class="btn small" type="submit">Применить</button></div></form>
        </div></section>
        <section class="card" data-camera-pane="map"><div id="regionalMapHost" class="card-body"></div></section>
        <section data-camera-pane="cameras"><div id="cameraListError" class="error-box fleet-error" role="alert" hidden></div><p id="fleetCameraSummary" class="muted small fleet-panel-note" aria-live="polite"></p><div id="fleetCameraList" class="camera-grid"></div><div id="cameraPager" class="fleet-pager"></div></section>
        <section class="card" id="cameraIncidentsSection" data-camera-pane="incidents"><div class="card-head"><h2>Сбои и восстановление</h2></div><div class="card-body">
          <form id="incidentsFilter"><div class="fleet-controls">
            <div><label for="incidentCamera">Камера</label><select id="incidentCamera"><option value="">Все камеры</option></select></div>
            <div><label for="incidentStatus">Инциденты</label><select id="incidentStatus"><option value="all">Все</option><option value="open">Открытые</option><option value="closed">Закрытые</option></select></div>
            <div><label><input id="incidentUnreadOnly" type="checkbox"> Только непрочитанные</label></div>
            <div style="align-self:end"><button class="btn small" type="submit">Применить</button></div>
          </div></form>
          <div id="incidentError" class="error-box form-result" role="alert" hidden></div><p class="fleet-help" style="margin:15px 0">Время начала сбоя, время его обнаружения и последнее исправное наблюдение хранятся отдельно. Закрытие при обслуживании или смене настроек не равно подтверждённому восстановлению потока.</p>
          <p id="incidentUnreadSummary" class="muted small" aria-live="polite"></p><div id="incidentList" class="event-list"></div><div id="incidentPager" class="fleet-pager"></div>
        </div></section>
      </div>
      <nav id="settingsNavigation" class="actions workspace-subnav" aria-label="Настройки" hidden>
        <button class="btn secondary small" id="settingsCameras" type="button">Камеры</button>
        <button class="btn secondary small" id="settingsAnalysis" type="button">Анализ и сроки</button>
        <button class="btn secondary small" id="settingsNotifications" type="button">Оповещения</button>
        <button class="btn secondary small" id="tab-team" type="button">Команда</button>
        <button class="btn secondary small" id="tab-users" type="button">Пользователи</button>
        <button class="btn secondary small" id="settingsSystem" type="button">Журнал действий</button>
      </nav>
      <section id="usersView" hidden></section><div id="teamView" hidden></div>
      <div id="settingsView" class="settings-layout" hidden>
        <section class="card" data-settings-pane="notifications"><div class="card-head"><h2>Платформы уведомлений</h2><button id="reloadNotifications" class="btn secondary small" type="button">Загрузить сохранённое</button></div><div class="card-body">
          <div class="team-platform-link fleet-panel-note"><p class="fleet-help">Сотрудники, контакты и персональный выбор событий находятся в разделе «Команда».</p><button id="notificationsOpenTeam" class="btn secondary small" type="button">Открыть команду</button></div>
          <div class="team-platform-link fleet-panel-note"><p class="fleet-help">Уведомление о нарушении ставится в очередь после фиксации.</p><button id="notificationsOpenTiming" class="btn secondary small" type="button">Настроить время до фиксации</button></div>
          <p class="notice fleet-panel-note">Здесь включаются общие подключения для всей команды. Сохранение не отправляет тестовое сообщение. Секреты задаются в окружении сервера; в браузере они не вводятся.</p>
          <div id="notificationError" class="error-box fleet-error" role="alert" hidden></div>
          <form id="notificationForm"><div id="notificationChannels" class="channel-grid"></div><p id="legacyEmailNotice" class="notice" hidden></p><div class="filter-footer"><p class="fleet-help">Заполненная конфигурация не подтверждает доставку. Состояние отправок доступно в карточках и журнале сбоев.</p><button id="saveNotifications" class="btn" type="submit" disabled>Сохранить платформы</button></div><p id="notificationResult" class="success-box form-result" role="status" hidden></p></form>
          <details id="legacyNotificationRoutes" class="legacy-routes" hidden><summary>Расширенные настройки: прежние ручные маршруты</summary><p class="notice team-legacy-notice">Для новых сотрудников используйте «Команду». При первом изменении команды прежние маршруты автоматически станут её записями, а этот редактор закроется.</p><form id="legacyNotificationForm"><div id="legacyNotificationChannels" class="channel-grid"></div><div class="filter-footer"><p class="fleet-help">Раздел сохраняет совместимость с ранее настроенными адресатами. Это отдельные правила доставки, пока команда ещё не сохранена.</p><button id="saveLegacyNotifications" class="btn secondary" type="submit" disabled>Сохранить ручные маршруты</button></div></form></details>
          <p id="teamManagedNotice" class="notice form-result" hidden>Получатели управляются в «Команде». Ручное редактирование маршрутов выключено, чтобы контакты не расходились.</p>
        </div></section>
        <section class="card" data-settings-pane="cameras"><div class="card-head"><h2>Камеры и координаты</h2><button id="reloadCameraSettings" class="btn secondary small" type="button">Загрузить сохранённое</button></div><div class="card-body">
          <p class="fleet-help fleet-panel-note">Камеры, зоны и события имеют устойчивые ID. История не удаляется при отключении камеры. Для потока указывается только имя локальной переменной окружения.</p>
          <form id="adminCameraFilter"><label for="adminCameraQuery">Найти камеру или адрес</label><input id="adminCameraQuery" maxlength="200" autocomplete="off"><div class="filter-footer"><button class="btn secondary small" type="submit">Найти</button><button id="newCamera" class="btn small" type="button" disabled>Добавить камеру</button></div></form>
          <div id="cameraSettingsError" class="error-box form-result" role="alert" hidden></div><div id="adminCameraList" class="admin-camera-list"></div><div id="adminCameraPager" class="fleet-pager"></div><div id="cameraEditor" class="camera-editor" hidden></div>
        </div></section>
        <section class="card" data-settings-pane="analysis"><div class="card-head"><h2>Порог и сроки</h2></div><div class="card-body">
          <p class="fleet-help fleet-panel-note">Результат сохранения покажет, каким обработчикам нужно обновить конфигурацию. Супервизор применяет такие изменения автоматически; при ручном запуске нужен перезапуск указанных камер.</p>
          <form id="processingForm"><div class="fleet-controls cols-2">
            <div><label for="settingThreshold">Порог остановки, с</label><input id="settingThreshold" type="number" min="1" max="86400" step="1" required aria-describedby="processingTiming"></div>
            <div><label for="settingCure">На устранение, с</label><input id="settingCure" type="number" min="1" max="86400" step="1" required aria-describedby="processingTiming"></div>
            <div><label for="settingMotion">Порог движения, пиксели</label><input id="settingMotion" type="number" min="0.000001" step="any" required></div>
            <div><label for="settingFree">Бесплатная парковка, мин</label><input id="settingFree" type="number" min="0" step="1" required></div>
            <div><label for="settingTariff">Тариф парковки за час, ₸</label><input id="settingTariff" type="number" min="0" step="1" required></div>
          </div><p id="processingTiming" class="fleet-help form-result" aria-live="polite">Фиксация происходит после порога остановки и срока на устранение.</p><div id="processingError" class="error-box form-result" role="alert" hidden></div><div class="filter-footer"><button id="saveProcessing" class="btn" type="submit" disabled>Сохранить параметры</button></div><p id="processingResult" class="success-box form-result" role="status" hidden></p></form>
          <div class="notice" style="margin-top:22px"><h3>Разделение доступа</h3><p class="fleet-help" style="margin-top:8px">Оператор ведёт журнал, ищет автомобили и смотрит аналитику. Сотрудник, оформляющий штрафы, проверяет и закрывает материалы. Администратор настраивает камеры, зоны, интервалы и получателей.</p></div>
        </div></section>
        <details id="adminAudit" class="card" data-settings-pane="system"><summary class="card-head"><strong>Журнал действий по событиям</strong></summary><div class="card-body">
          <button id="reloadAudit" class="btn secondary small" type="button">Обновить журнал</button>
          <p id="auditStatus" class="muted small" aria-live="polite"></p>
          <div class="table-wrap"><table><thead><tr><th>Время</th><th>Сотрудник</th><th>Действие</th><th>Запись</th><th>Примечание</th></tr></thead><tbody id="auditRows"></tbody></table></div>
          <div id="auditPager" class="fleet-pager"></div></div></details>
      </div><p id="fleetUpdated" class="fleet-updated" role="status"></p>`;
    // All markup above is a static template. Server/user strings use textContent.
    bind();
  }
  const dialog = node('dialog'); dialog.id = 'fleetDialog'; dialog.setAttribute('aria-labelledby', 'fleetDialogTitle');
  const dialogHead = node('div', null, 'dialog-head'); const dialogTitle = node('h2'); dialogTitle.id = 'fleetDialogTitle';
  const dialogClose = button('Закрыть', () => closeFleetDialog()); dialogClose.id = 'closeFleetDialog';
  dialogHead.append(dialogTitle, dialogClose); const dialogBody = node('div', null, 'dialog-body'); dialogBody.id = 'fleetDialogBody';
  dialog.append(dialogHead, dialogBody); document.body.append(dialog);
  dialog.addEventListener('cancel', e => {e.preventDefault(); closeFleetDialog();});
  function closeFleetDialog(clearRoute = true) {
    if (clearRoute && F.incidentId && location.hash === '#/camera-incidents/' + F.incidentId) {
      restoreWorkspaceRoute();
    }
    F.incidentId = null; F.pendingIncidentCamera = null;
    F.dialogSequence++; F.dialogController?.abort(); F.dialogController = null;
    if (F.previewUrl) {URL.revokeObjectURL(F.previewUrl); F.previewUrl = null;}
    if (dialog.open) dialog.close(); dialogBody.replaceChildren();
  }
  function stop() {
    clearTimeout(F.timer); F.timer = null; F.controller?.abort(); F.controller = null; F.sequence++;
    for (const controller of F.actions) controller.abort(); F.actions.clear();
    if (auditRequest) {
      auditRequest.abort(); auditRequest = null;
      $('reloadAudit').disabled = false; $('auditStatus').textContent = '';
    }
  }
  function begin() {
    stop(); F.controller = new AbortController();
    return {sequence: F.sequence, signal: F.controller.signal, view: F.view, token: state.token};
  }
  function valid(ctx) {return ctx.sequence === F.sequence && ctx.view === F.view && ctx.token === state.token && !!state.token;}
  function failure(ctx, id, problem) {
    if (!valid(ctx) || problem.name === 'AbortError') return;
    errorBox(id, errorText(problem) + ' Ранее показанные записи могут быть устаревшими.');
    setConnection('error', 'API: ошибка');
  }
  function updated(ctx) {
    if (!valid(ctx)) return;
    const stamp = new Date().toLocaleTimeString('ru-RU');
    $('fleetUpdated').textContent = 'Состояние из API · обновлено ' + stamp;
    $('lastUpdated').textContent = 'Обновлено ' + stamp; setConnection('live', 'API: доступен');
  }
  function later(ctx, fn, milliseconds = 15000) {if (valid(ctx)) F.timer = setTimeout(fn, milliseconds);}
  function cameraOptions(id, previous) {
    const select = $(id), choice = previous === undefined ? select.value : previous;
    select.replaceChildren(node('option', 'Все камеры')); select.firstChild.value = '';
    for (const camera of state.settings?.cameras || []) {
      const item = node('option', camera.id + ' · ' + (camera.address || 'Адрес не задан')); item.value = camera.id; select.append(item);
    }
    select.value = Array.from(select.options).some(option => option.value === choice) ? choice : '';
  }
  const cameraViews = ['cameras', 'map', 'incidents'];
  const settingsControls = {
    cameras: 'settingsCameras', analysis: 'settingsAnalysis', notifications: 'settingsNotifications',
    system: 'settingsSystem', team: 'tab-team', users: 'tab-users'
  };
  function activate(view, keepRoute = false, pane = 'cameras') {
    const adminView = ['settings', 'team', 'users'].includes(view);
    if (!state.token || (adminView && state.role !== 'admin')) return;
    const cameraView = cameraViews.includes(view);
    window.TeamUI?.onLeave(); window.AccountsUI?.onLeave();
    if ($('cameraSourceUrl')) $('cameraSourceUrl').value = '';
    stop(); cancelRequests(); closeCard(false); closeFleetDialog(false); closeZones();
    F.view = cameraView ? 'cameras' : view;
    $('journalArea').hidden = true; panel.hidden = view === 'home';
    for (const item of ['cases', 'team', 'users', 'settings']) $(item + 'View').hidden = item !== view;
    $('camerasView').hidden = !cameraView;
    $('openPhoneCameras').hidden = view !== 'cameras';
    $('openIncidents').hidden = view === 'incidents';
    $('settingsNavigation').hidden = !adminView;
    for (const section of panel.querySelectorAll('[data-camera-pane]')) section.hidden = section.dataset.cameraPane !== view;
    for (const section of panel.querySelectorAll('[data-settings-pane]')) section.hidden = section.dataset.settingsPane !== pane;
    for (const [name, id] of Object.entries(settingsControls)) {
      $(id).setAttribute('aria-pressed', String(view === 'settings' ? name === pane : name === view));
    }
    const titles = {home: 'Главная', cases: 'Проверка событий', cameras: 'Камеры', map: 'Карта',
      incidents: 'Сбои камер', team: 'Команда', users: 'Пользователи', settings: 'Настройки'};
    $('pageTitle').textContent = titles[view]; $('pageDescription').textContent = '';
    setWorkspace(view, keepRoute, view === 'settings' && pane !== 'cameras' ? pane : '');
    if (!keepRoute) focusWorkspaceTitle();
    errorBox('requestError', ''); errorBox('fleetError', '');
    if (view === 'home') {window.OperatorAssistant?.showHome(true); return;}
    for (const id of ['caseCamera', 'incidentCamera']) cameraOptions(id);
    if (view === 'cases') loadCases();
    if (cameraView) {
      if (view === 'map') {ensureRegionMap(); F.regionMap?.invalidateSize();}
      loadCameras();
    }
    if (view === 'team') window.TeamUI?.onActivate();
    if (view === 'users') window.AccountsUI?.onActivate();
    $('adminAudit').open = view === 'settings' && pane === 'system';
    if (view === 'settings' && !F.adminLoaded) return loadAdmin();
    if (view === 'settings' && F.notificationsStale) return reloadNotificationSettings();
  }
  function onJournalSwitch(selected) {
    const resumed = F.view !== 'journal';
    window.TeamUI?.onLeave(); window.AccountsUI?.onLeave();
    $('adminAudit').open = false;
    if ($('cameraSourceUrl')) $('cameraSourceUrl').value = '';
    stop(); closeFleetDialog(); F.view = 'journal'; panel.hidden = true; $('journalArea').hidden = false;

    $('pageTitle').textContent = selected === 'yellow' ? 'Журнал нарушений' : 'Парковки';
    $('pageDescription').textContent = '';
    if (resumed) errorBox('requestError', '');
    return resumed;
  }
  function onLogin() {
    F.sessionVersion++;
    $('tab-users').hidden = state.role !== 'admin'; $('tab-settings').hidden = state.role !== 'admin'; $('tab-team').hidden = state.role !== 'admin'; $('roleSummary').textContent = ROLE_HELP[state.role] || '';
    $('openPhoneCameras').textContent = state.role === 'inspector' ? 'Камеры смартфонов' : 'Подключение и трансляции';
    onJournalSwitch(state.module);
    for (const id of ['caseCamera', 'incidentCamera']) cameraOptions(id);
  }
  function onLogout() {
    F.sessionVersion++;
    window.TeamUI?.onLogout(); window.AccountsUI?.onLogout();
    $('adminAudit').open = false; $('auditRows').replaceChildren(); $('auditPager').replaceChildren();
    $('auditStatus').textContent = ''; $('incidentUnreadSummary').textContent = '';
    $('incidentUnreadOnly').checked = false;
    stop(); closeFleetDialog(false); F.regionMap?.destroy();
    Object.assign(F, {view: 'journal', regionMap: null, previewUrl: null, settingsBase: null, settingsRevision: null, notificationRevision: null, sourceRevision: null, notificationsStale: false, teamManaged: false,
      sources: [], cameras: [], editedCamera: null, caseCursors: [''], casePage: 0, caseOffset: 0,
      cameraOffset: 0, incidentOffset: 0, adminOffset: 0, adminQuery: '', adminLoaded: false, caseFilters: {}, caseNext: null, caseNextOffset: null,
      editorVersion: F.editorVersion + 1, editorKey: null, cameraDrafts: new Map(), settingsBusy: false,
      caseApplied: {mode: 'current', limit: 20, q: '', camera_id: ''}, cameraApplied: {limit: 20, state: 'all', q: ''}, incidentApplied: {camera_id: '', status: 'all'}});
    panel.hidden = true; $('journalArea').hidden = false; $('roleSummary').textContent = ''; $('tab-users').hidden = true; $('tab-settings').hidden = true; $('tab-team').hidden = true;
    build();
  }
  function resetCasePages() {F.caseCursors = ['']; F.casePage = 0; F.caseOffset = 0; F.caseNext = null; F.caseNextOffset = null;}
  function applyCaseFilters() {
    try {
      const next = {mode: $('caseMode').value, limit: Number($('caseLimit').value), q: $('caseQuery').value.trim(), camera_id: $('caseCamera').value};
      if (next.mode === 'current') {
        next.from_t = dateInput('caseFrom'); next.to_t = dateInput('caseTo');
        if (next.from_t !== undefined && next.to_t !== undefined && next.from_t >= next.to_t) throw new Error('Начало периода должно быть раньше его конца.');
      }
      F.caseApplied = next; resetCasePages(); loadCases();
    } catch (problem) {errorBox('fleetError', errorText(problem));}
  }
  function applyCameraFilters() {
    F.cameraApplied = {limit: Number($('cameraPageSize').value), state: $('cameraHealth').value, q: $('cameraQuery').value.trim()};
    F.cameraOffset = 0; loadCameras();
  }
  function applyIncidentFilters() {
    F.incidentApplied = {camera_id: $('incidentCamera').value, status: $('incidentStatus').value,
      unread_only: $('incidentUnreadOnly').checked};
    F.incidentOffset = 0; loadCameras();
  }
  function caseModeChanged() {
    const current = $('caseMode').value === 'current'; $('caseFromWrap').hidden = !current; $('caseToWrap').hidden = !current;
    $('caseScope').textContent = current ? 'Период по времени фиксации и камера ограничивают исходные события в карточках.' : 'История проверки отдельных событий; фильтры номера и камеры. Решения доступны инспектору и администратору.';
    $('caseScope').textContent += ' Время браузера: ' + Intl.DateTimeFormat().resolvedOptions().timeZone + '.';
    applyCaseFilters();
  }
  function pager(containerId, label, previous, next) {
    const box = $(containerId); box.replaceChildren(node('p', label, 'muted small'));
    const actions = node('div', null, 'actions');
    const prev = button('Назад', previous); prev.disabled = !previous; prev.dataset.page = 'previous';
    const forward = button('Далее', next); forward.disabled = !next; forward.dataset.page = 'next';
    actions.append(prev, forward); box.append(actions);
  }
  async function loadAudit(cursors = [null]) {
    if (F.view !== 'settings' || state.role !== 'admin' || !$('adminAudit').open) return;
    auditRequest?.abort();
    const controller = new AbortController(); auditRequest = controller;
    const before = cursors.at(-1);
    $('reloadAudit').disabled = true; $('auditStatus').textContent = 'Загружаем журнал…';
    for (const control of $('auditPager').querySelectorAll('button')) control.disabled = true;
    try {
      const result = await jsonRequest('/api/admin/audit' + (before ? `?before=${before}` : ''), {signal: controller.signal});
      if (auditRequest !== controller || !$('adminAudit').open) return;
      if (!Array.isArray(result.items)) throw new Error('API вернул некорректный журнал действий.');
      const tables = {violations: 'Нарушение', notification_jobs: 'Отправка уведомления'};
      const actions = {dismiss: 'Отклонено оператором', guard_release: 'Снята защита от дубля',
        case_confirm: 'Нарушение подтверждено', case_reject: 'Нарушение отклонено',
        case_resolve: 'Материал закрыт', case_evidence_relocated: 'Проверены перенесённые доказательства',
        notification_retry: 'Повторная отправка', notification_test: 'Запрошена проверка канала'};
      const rows = result.items.map(item => {
        const row = node('tr');
        row.append(node('td', formatDate(item.created_t)), node('td', item.actor),
          node('td', actions[item.action] || item.action));
        const source = node('td');
        const label = `${tables[item.source_table] || item.source_table} №${item.source_id}`;
        if (item.source_table === 'violations') {
          source.append(button(label, () => {switchModule('yellow'); openCard(item.source_id);}));
        } else {
          source.textContent = label;
        }
        row.append(source, node('td', item.note || '—'));
        return row;
      });
      $('auditRows').replaceChildren(...rows);
      $('auditStatus').textContent = rows.length ? '' : 'Записей в журнале пока нет.';
      pager('auditPager', `Страница ${cursors.length}`,
        cursors.length > 1 ? () => loadAudit(cursors.slice(0, -1)) : null,
        Number.isSafeInteger(result.next_before) && result.next_before > 0 ?
          () => loadAudit([...cursors, result.next_before]) : null);
    } catch (problem) {
      if (auditRequest !== controller || problem.name === 'AbortError') return;
      $('auditRows').replaceChildren(); $('auditPager').replaceChildren();
      $('auditStatus').textContent = errorText(problem);
    } finally {
      if (auditRequest === controller) {auditRequest = null; $('reloadAudit').disabled = false;}
    }
  }
  async function loadCases() {
    if (F.view !== 'cases' || !state.token) return;
    const ctx = begin(); errorBox('fleetError', ''); $('casesRefresh').disabled = true;
    try {
      const {mode, limit, q, camera_id, from_t, to_t} = F.caseApplied;
      const params = new URLSearchParams({limit, q, camera_id});
      if (mode === 'current') {
        if (from_t !== undefined) params.set('from_t', from_t); if (to_t !== undefined) params.set('to_t', to_t);
        const cursor = F.caseCursors[F.casePage]; if (cursor) params.set('after', cursor);
        const data = await jsonRequest('/api/cases?' + params, {signal: ctx.signal});
        if (!valid(ctx)) return;
        if (!Array.isArray(data.items) || !Array.isArray(data.attention)) throw new Error('API вернул некорректный список материалов.');
        F.caseNext = data.next_after || null;
        F.caseFilters = Object.fromEntries(Array.from(params.entries()).filter(([key]) => !['limit', 'after'].includes(key)));
        $('caseList').replaceChildren(...data.items.map(item => renderCase(item)));
        if (!data.items.length) $('caseList').append(empty('Готовых материалов на этой странице нет', 'Проверьте очередь сотрудника и раздел «Материалы требуют внимания». Здесь нет автоматически созданных подтверждений.'));
        $('caseAttention').hidden = !data.attention.length;
        $('caseAttentionList').replaceChildren(...data.attention.map(item => renderCase(item, true)));
        $('caseSummary').textContent = `На странице: ${data.items.length} подтверждённых карточек, ${data.attention.length} требуют внимания. Всего групп по фильтру: ${number(data.total_groups)}.`;
        pager('casePager', `Страница ${F.casePage + 1} · до ${limit} номеров`, F.casePage > 0 ? () => {F.casePage--; loadCases();} : null,
          F.caseNext ? () => {F.caseCursors = F.caseCursors.slice(0, F.casePage + 1); F.caseCursors.push(F.caseNext); F.casePage++; loadCases();} : null);
      } else {
        params.set('state', mode); params.set('offset', F.caseOffset);
        const data = await jsonRequest('/api/violation-reviews?' + params, {signal: ctx.signal});
        if (!valid(ctx)) return; if (!Array.isArray(data.items)) throw new Error('API вернул некорректную очередь проверки.');
        $('caseAttention').hidden = true; $('caseList').replaceChildren(...data.items.map(item => eventCard(item)));
        if (!data.items.length) $('caseList').append(empty('Событий по условиям нет', 'История и исходные материалы каждой камеры сохраняются отдельно.'));
        $('caseSummary').textContent = `События: ${data.items.length} из ${number(data.total)}. ${REVIEWS[mode] || 'Все состояния проверки'}.`;
        F.caseNextOffset = data.next_offset;
        pager('casePager', `Записи ${data.items.length ? F.caseOffset + 1 : 0}–${F.caseOffset + data.items.length} из ${number(data.total)}`,
          F.caseOffset > 0 ? () => {F.caseOffset = Math.max(0, F.caseOffset - limit); loadCases();} : null,
          data.next_offset !== null && data.next_offset !== undefined ? () => {F.caseOffset = data.next_offset; loadCases();} : null);
      }
      updated(ctx);
    } catch (problem) {failure(ctx, 'fleetError', problem);}
    finally {if (valid(ctx)) {$('casesRefresh').disabled = false; later(ctx, loadCases, 30000);}}
  }
  function renderCase(item, attention = false) {
    const card = node('article', null, 'case-card' + (attention ? ' attention' : '')); card.dataset.plateKey = item.plate_key;
    const title = node('div', null, 'case-title'); title.append(node('h3', item.plate, 'plate'), badge(attention ? 'Проверка материалов' : item.complete ? 'Материалы целы' : 'Есть неполные материалы', attention || !item.complete ? 'attention' : 'confirmed'));
    card.append(title);
    const meta = node('div', null, 'case-meta');
    for (const [label, value] of [['Неустранённых событий', number(item.event_count)], ['Камер', number(item.camera_count)], ['Первое обнаружение', formatDate(item.first_detected_t)], ['Последняя фиксация', formatDate(item.last_fixed_t)]]) {
      const cell = node('div'); cell.append(node('span', label), node('strong', value)); meta.append(cell);
    }
    card.append(meta, node('p', `Проверены материалы: ${number(item.verified_event_count)}. Недоступны / изменены: ${number(item.unavailable_event_count)}. Ещё не проверены: ${number(item.unchecked_event_count)}.`, 'fleet-help'));
    const events = node('ul', null, 'case-events');
    for (const event of item.events || []) {
      const li = node('li'); li.append(node('span', event.camera_id || '—', 'camera-id'), node('span', event.address || 'Адрес не задан'));
      li.append(node('p', `Событие №${event.id} · ${formatDate(event.fixed_t)}`, 'muted small')); events.append(li);
    }
    card.append(events);
    const open = button('Открыть материалы', () => openCase(item.plate_key)); open.dataset.openCase = item.plate_key; card.append(open);
    return card;
  }
  function reviewState(record) {return record.review?.state || 'pending';}
  function integrityLabel(review) {
    if (!review || review.integrity_state === 'not_reviewed') return 'Материалы ещё не проверены сотрудником.';
    if (review.integrity_state === 'not_applicable') return 'Материалы отклонены сотрудником и не входят в актуальные подтверждённые карточки.';
    if (review?.complete === true) return 'Текущие материалы проверены.';
    if (review?.complete === false) return 'Материалы неполные, изменены или недоступны; требуется проверка.';
    return 'Полнота материалов в этом списке ещё не проверена.';
  }
  function eventCard(record) {
    const card = node('article', null, 'event-item'); card.dataset.sourceEvent = String(record.id);
    const heading = node('div', null, 'event-heading'); const review = record.review || {};
    heading.append(node('h3', `Событие №${record.id} · ${record.camera_id || '—'}`), badge(REVIEWS[reviewState(record)], reviewState(record)));
    card.append(heading); const dl = node('dl', null, 'details');
    detail(dl, 'Проверенный ГРНЗ', review.plate || 'Не подтверждён'); detail(dl, 'Кандидат OCR', record.plate || 'Не распознан');
    detail(dl, 'Адрес', record.address || 'Не задан'); detail(dl, 'Зона', record.zone || 'Не задана');
    detail(dl, 'Обнаружено', formatDate(record.detected_t)); detail(dl, 'Зафиксировано', formatDate(record.fixed_t));
    if (review.actor) detail(dl, 'Последнее решение', review.actor + ' · ' + formatDate(review.updated_t || review.reviewed_t));
    card.append(dl, node('p', integrityLabel(review), 'fleet-help'));
    const open = button('Карточка камеры и кадры', () => openViolation(record.id)); open.dataset.openFleetEvent = String(record.id); card.append(open);
    return card;
  }
  function openViolation(id) {closeFleetDialog(); switchModule('yellow'); openCard(id);}
  async function openCase(plateKey, offset = 0) {
    if (!state.token) return;
    closeFleetDialog(); const controller = new AbortController(); F.dialogController = controller;
    const sequence = F.dialogSequence; dialogTitle.textContent = 'Материалы · ' + plateKey;
    dialogBody.append(node('p', 'Загрузка исходных событий…', 'muted')); dialog.showModal();
    try {
      const params = new URLSearchParams({...F.caseFilters, limit: 20, offset});
      const data = await jsonRequest('/api/cases/' + encodeURIComponent(plateKey) + '?' + params, {signal: controller.signal});
      if (sequence !== F.dialogSequence || !state.token) return;
      dialogTitle.textContent = 'Материалы · ' + data.plate; dialogBody.replaceChildren();
      dialogBody.append(node('p', 'Показаны события по применённым фильтрам. Каждый эпизод принадлежит своей камере. Подтверждение или закрытие одного эпизода не удаляет остальные и не подавляет новые события.', 'notice fleet-panel-note'));
      const list = node('div', null, 'event-list'); for (const event of data.events || []) list.append(eventCard(event));
      if (!list.children.length) list.append(empty('Неустранённых событий нет', 'Материалы могли быть закрыты другой сессией. Обновите список.'));
      const pages = node('div', null, 'fleet-pager'); pages.append(node('p', `Показано ${data.events?.length || 0} из ${number(data.total_events)} событий.`, 'muted small'));
      const actions = node('div', null, 'actions');
      if (offset > 0) actions.append(button('Назад', () => openCase(plateKey, Math.max(0, offset - 20))));
      if (data.next_offset !== null && data.next_offset !== undefined) actions.append(button('Далее', () => openCase(plateKey, data.next_offset)));
      pages.append(actions); dialogBody.append(list, pages);
    } catch (problem) {if (sequence === F.dialogSequence && state.token && problem.name !== 'AbortError') dialogBody.replaceChildren(node('p', errorText(problem), 'error-box'));}
  }
  async function openReviewHistory(id, offset = 0) {
    closeFleetDialog(); const controller = new AbortController(); F.dialogController = controller;
    const sequence = F.dialogSequence; dialogTitle.textContent = 'История решений · событие №' + id;
    dialogBody.append(node('p', 'Загрузка решений…', 'muted')); dialog.showModal();
    try {
      const data = await jsonRequest('/api/violations/' + id + '/review-history?limit=20&offset=' + offset, {signal: controller.signal});
      if (sequence !== F.dialogSequence || !state.token) return;
      dialogBody.replaceChildren(); const list = node('div', null, 'event-list');
      for (const item of data.items || []) {
        const entry = node('section', null, 'event-item'); entry.dataset.reviewVersion = item.version;
        entry.append(node('h3', (REVIEWS[item.state] || item.state) + ' · версия ' + item.version));
        const dl = node('dl', null, 'details'); detail(dl, 'Сотрудник', item.actor); detail(dl, 'Время решения', formatDate(item.created_t));
        detail(dl, 'ГРНЗ в решении', item.plate || 'Не подтверждён'); detail(dl, 'Основание', item.note); entry.append(dl); list.append(entry);
      }
      if (!list.children.length) list.append(empty('Решений ещё нет', 'Событие ожидает сотрудника.'));
      const pages = node('div', null, 'fleet-pager'); pages.append(node('p', `Показано ${data.items?.length || 0} из ${number(data.total)} решений.`, 'muted small'));
      const actions = node('div', null, 'actions');
      if (offset > 0) actions.append(button('Назад', () => openReviewHistory(id, Math.max(0, offset - 20))));
      if (data.next_offset !== null && data.next_offset !== undefined) actions.append(button('Далее', () => openReviewHistory(id, data.next_offset)));
      pages.append(actions); dialogBody.append(list, pages);
    } catch (problem) {if (sequence === F.dialogSequence && state.token && problem.name !== 'AbortError') dialogBody.replaceChildren(node('p', errorText(problem), 'error-box'));}
  }
  function renderReviewActions(body, record, cardVersion) {
    const review = record.review || {state: 'pending', version: 0}; const current = review.state || 'pending';
    const summary = node('section', null, 'review-summary' + (review.complete === false ? ' attention' : '')); summary.id = 'humanReviewSummary';
    summary.append(node('h3', REVIEWS[current] || 'Статус проверки неизвестен'));
    summary.append(node('p', review.plate ? 'Подтверждённый ГРНЗ: ' + review.plate : 'ГРНЗ ещё не подтверждён сотрудником.', 'review-note'));
    if (review.actor) summary.append(node('p', 'Последнее решение: ' + review.actor + ' · ' + formatDate(review.updated_t || review.reviewed_t), 'review-note'));
    if (review.note) summary.append(node('p', 'Основание: ' + review.note, 'review-note'));
    summary.append(node('p', integrityLabel(review), 'review-note'));
    if (number(review.version) > 0) {const history = button('История решений', () => openReviewHistory(record.id)); history.id = 'reviewHistoryButton'; summary.append(history);}
    body.append(summary);
    if (!canReview()) {summary.append(node('p', 'Подтверждение, отклонение и закрытие материалов доступны инспектору и администратору.', 'review-note')); return;}
    const form = node('form', null, 'review-form'); form.id = 'humanReviewForm';
    form.append(node('h3', current === 'confirmed' ? 'Решение по подтверждённому событию' : 'Проверка сотрудником'));
    form.append(node('p', 'Сверьте номер, адрес, зону, время и оба исходных кадра. Решение касается только этого события камеры.', 'fleet-help'));
    if (['rejected', 'resolved'].includes(current)) form.append(node('p', 'Повторное подтверждение вернёт это событие в актуальные карточки. Предыдущие решения сохранятся в истории.', 'notice'));
    const actions = node('select'); actions.id = 'reviewAction'; const options = [];
    if (record.status === 'fixed') options.push(['confirm', current === 'pending' ? 'Подтвердить материалы и ГРНЗ' : ['rejected', 'resolved'].includes(current) ? 'Повторно открыть и подтвердить материалы' : 'Перепроверить / исправить ГРНЗ']);
    if (current !== 'pending' || ['fixed', 'review'].includes(record.status)) options.push(['reject', 'Отклонить материалы']);
    if (current === 'confirmed') options.unshift(['resolve', 'Отметить устранение / закрыть']);
    for (const [value, label] of options) {const option = node('option', label); option.value = value; actions.append(option);}
    if (!options.length) return;
    const actionLabel = node('label', 'Решение'); actionLabel.htmlFor = actions.id; form.append(actionLabel, actions);
    const plateWrap = node('div'); const plate = node('input'); plate.id = 'reviewPlate'; plate.maxLength = 32; plate.autocomplete = 'off'; plate.value = review.plate || record.plate || '';
    const plateLabel = node('label', 'ГРНЗ, прочитанный сотрудником с кадров'); plateLabel.htmlFor = plate.id; plateWrap.append(plateLabel, plate); form.append(plateWrap);
    const note = node('textarea'); note.id = 'reviewNote'; note.required = true; note.minLength = 5; note.maxLength = 1000;
    const noteLabel = node('label', 'Основание решения, не менее пяти символов'); noteLabel.htmlFor = note.id; form.append(noteLabel, note);
    const error = node('p', null, 'error-box small'); error.id = 'humanReviewError'; error.hidden = true; error.setAttribute('role', 'alert');
    const save = button('Сохранить решение', null, 'btn'); save.id = 'saveHumanReview'; save.type = 'submit';
    const change = () => {plateWrap.hidden = actions.value !== 'confirm'; plate.required = actions.value === 'confirm';}; actions.addEventListener('change', change); change();
    form.append(error, save); body.append(form);
    form.addEventListener('submit', async event => {
      event.preventDefault(); error.hidden = true;
      const reason = note.value.trim(); if (reason.length < 5) {error.textContent = 'Укажите основание не короче пяти символов.'; error.hidden = false; return;}
      const payload = {action: actions.value, note: reason, expected_version: number(review.version)};
      if (actions.value === 'confirm') payload.plate = plate.value.trim();
      save.disabled = true;
      try {
        await jsonRequest('/api/violations/' + record.id + '/review', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload), signal: state.cardController?.signal});
        if (cardVersion !== state.cardId || !state.token) return;
        refresh(); openCard(record.id);
      } catch (problem) {
        if (problem.name === 'AbortError' || cardVersion !== state.cardId || !state.token) return;
        error.textContent = errorText(problem) + ' Черновик решения сохранён на экране. При конфликте откройте карточку заново и проверьте последнее решение.'; error.hidden = false;
      } finally {save.disabled = false;}
    });
  }
  function renderServices(services, containerId) {
    const target = $(containerId); if (!target) return; target.replaceChildren();
    const names = {monitor: 'Контроль сбоев', fleet: 'Автозапуск камер', notifier: 'Отправка уведомлений'};
    const labels = {running: 'Работает', stopped: 'Остановлена', error: 'Ошибка', stale: 'Нет свежего состояния', not_started: 'Не запущена'};
    const details = {capacity_exceeded: 'Превышен лимит одновременно работающих камер. Часть потоков может не обрабатываться.', configuration_error: 'Ошибка конфигурации службы.', storage_error: 'Ошибка доступа к хранилищу.'};
    for (const [key, title] of Object.entries(names)) {
      const service = services[key] || {}; const item = node('section', null, 'service-state'); item.dataset.service = key;
      item.append(node('p', title, 'service-title'), badge(labels[service.state] || 'Состояние неизвестно', service.state === 'running' ? 'healthy' : ['error', 'stale'].includes(service.state) ? 'offline' : 'unknown'));
      if (service.updated_at) item.append(node('p', 'Обновление: ' + formatDate(service.updated_at), 'fleet-help'));
      if (details[service.detail]) item.append(node('p', details[service.detail], 'fleet-help'));
      if (key === 'notifier' && service.state !== 'running') item.append(node('p', 'Наличие заданий в очереди не означает их отправку.', 'fleet-help'));
      target.append(item);
    }
  }
  function healthState(camera) {return camera.health?.state || 'unknown';}
  function healthReason(camera) {
    if (camera.worker?.source_kind === 'file' && camera.worker?.state === 'completed') {
      if (camera.configured_source_kind === 'file') return 'Обработка настроенного видеофайла завершена штатно. Видеофайл не контролируется как живая камера.';
      if (!camera.monitoring_enabled) return 'Обработка видеофайла завершена штатно. Мониторинг этой камеры выключен; состояние живого потока не подтверждено.';
    }
    return camera.health?.reason_text || ({monitoring_disabled: 'Мониторинг для камеры выключен.', maintenance: 'Плановое обслуживание.', disabled: 'Камера выключена в конфигурации.'}[camera.health?.reason] || 'Подробности доступны в состоянии обработчика и журнале сбоев.');
  }
  function validCoordinate(camera) {
    return typeof camera.latitude === 'number' && typeof camera.longitude === 'number' && Number.isFinite(camera.latitude) && Number.isFinite(camera.longitude) && Math.abs(camera.latitude) <= 90 && Math.abs(camera.longitude) <= 180;
  }
  async function loadCameras() {
    if (F.view !== 'cameras' || !state.token) return;
    const ctx = begin(); $('camerasRefresh').disabled = true;
    const limit = F.cameraApplied.limit;
    const params = new URLSearchParams({...F.cameraApplied, offset: F.cameraOffset});
    const incidentParams = new URLSearchParams({...F.incidentApplied, limit: 20, offset: F.incidentOffset});
    const [cameras, incidents, mapData] = await Promise.allSettled([
      jsonRequest('/api/cameras?' + params, {signal: ctx.signal}), jsonRequest('/api/camera-incidents?' + incidentParams, {signal: ctx.signal}),
      jsonRequest('/api/map/cameras', {signal: ctx.signal})
    ]);
    if (!valid(ctx)) return;
    let cameraLoaded = false, incidentsLoaded = false;
    if (cameras.status === 'fulfilled' && Array.isArray(cameras.value?.items)) {
      cameraLoaded = true;
      const data = cameras.value; F.cameras = data.items; F.cameraTotal = number(data.total); errorBox('cameraListError', '');
      $('fleetCameraList').replaceChildren(...data.items.map(renderCamera));
      if (!data.items.length) $('fleetCameraList').append(empty('Камеры по условиям не найдены', 'Измените фильтр. Новые камеры добавляет администратор.'));
      $('fleetCameraSummary').textContent = `На странице: ${data.items.length} камер. Всего по фильтру: ${number(data.total)}.`;
      const monitor = data.monitor || {};
      $('monitorStatus').textContent = 'Служба мониторинга: ' + ({running: 'работает', healthy: 'работает', disabled: 'выключена', stale: 'нет свежего подтверждения работы', not_started: 'не запущена', unknown: 'состояние неизвестно'}[monitor.state] || monitor.state || 'состояние неизвестно') + '. Обновление: ' + formatDate(monitor.updated_at) + '.';
      pager('cameraPager', `Камеры ${data.items.length ? F.cameraOffset + 1 : 0}–${F.cameraOffset + data.items.length} из ${number(data.total)}`,
        F.cameraOffset ? () => {F.cameraOffset = Math.max(0, F.cameraOffset - limit); loadCameras();} : null,
        F.cameraOffset + data.items.length < number(data.total) ? () => {F.cameraOffset += limit; loadCameras();} : null);
      renderServices(data.services || {}, 'fleetServiceSummary');
    } else {
      renderServices({}, 'fleetServiceSummary'); $('monitorStatus').textContent = 'Состояние службы мониторинга неизвестно: API не ответил.';
      failure(ctx, 'cameraListError', cameras.status === 'rejected' ? cameras.reason : new Error('API вернул некорректный список камер.'));
    }
    if (incidents.status === 'fulfilled' && Array.isArray(incidents.value?.items)) {
      incidentsLoaded = true;
      const data = incidents.value; F.incidentTotal = number(data.total); errorBox('incidentError', '');
      $('incidentUnreadSummary').textContent = Number.isSafeInteger(data.unread_total) ?
        `Непрочитано вами по выбранной камере и состоянию: ${data.unread_total}.` : '';
      if (!data.items.length && F.incidentOffset > 0 && F.incidentOffset >= F.incidentTotal) {
        F.incidentOffset = Math.max(0, Math.floor((F.incidentTotal - 1) / 20) * 20);
        return loadCameras();
      }
      $('incidentList').replaceChildren(...data.items.map(renderIncident));
      if (!data.items.length) $('incidentList').append(empty('Инцидентов по условиям нет', 'Отсутствие записей при выключенном или недоступном мониторинге не подтверждает отсутствие сбоев.'));
      pager('incidentPager', `Инциденты ${data.items.length ? F.incidentOffset + 1 : 0}–${F.incidentOffset + data.items.length} из ${number(data.total)}`,
        F.incidentOffset ? () => {F.incidentOffset = Math.max(0, F.incidentOffset - 20); loadCameras();} : null,
        F.incidentOffset + data.items.length < number(data.total) ? () => {F.incidentOffset += 20; loadCameras();} : null);
    } else {
      $('incidentUnreadSummary').textContent = '';
      failure(ctx, 'incidentError', incidents.status === 'rejected' ? incidents.reason : new Error('API вернул некорректный список инцидентов.'));
    }
    if (mapData.status === 'fulfilled' && Array.isArray(mapData.value?.items)) {
      F.regionMap?.update(mapData.value);
      if (F.pendingIncidentCamera && F.regionMap?.showCamera(F.pendingIncidentCamera)) F.pendingIncidentCamera = null;
    }
    else F.regionMap?.setError('Карта не обновлена: ' + errorText(mapData.status === 'rejected' ? mapData.reason : new Error('Некорректные данные карты')));
    if (cameraLoaded && incidentsLoaded && mapData.status === 'fulfilled') updated(ctx);
    $('camerasRefresh').disabled = false; later(ctx, loadCameras);
  }
  function renderCamera(camera) {
    const card = node('article', null, 'fleet-camera'); card.dataset.cameraId = camera.id;
    const top = node('div', null, 'camera-head'); const kind = healthState(camera);
    top.append(node('h3', camera.id, 'camera-id'), badge(HEALTH[kind] || 'Состояние неизвестно', kind));
    card.append(top, node('p', camera.address || 'Адрес не задан', 'camera-address'));
    const technical = node('details');
    technical.append(node('summary', 'Состояние и сведения'), node('p', healthReason(camera), 'fleet-help'));
    const worker = camera.worker || {};
    technical.append(node('p', 'Обработчик: ' + (workerNames[worker.state] || 'состояние неизвестно') + '. Обновление: ' + formatDate(worker.updated_at) + '.', 'camera-preview-state'));
    if (camera.phone_status && window.PhoneConsole) card.append(node('p', PhoneConsole.statusLabel(camera.phone_status), 'camera-preview-state'));
    if (camera.health?.unhealthy_since) technical.append(node('p', 'Нарушение работы наблюдается с: ' + formatDate(camera.health.unhealthy_since), 'camera-preview-state'));
    technical.append(node('p', camera.role === 'parking' ? 'Назначение: Smart Parking' : 'Назначение: Yellow Line Guard', 'camera-preview-state'));
    const counts = camera.event_counts || {};
    technical.append(node('p', `Материалы: ${number(counts.confirmed_open)} подтверждённых неустранённых; ${number(counts.review_pending)} ждут сотрудника; ${number(counts.fixed)} машинных фиксаций за всё время.`, 'fleet-help'));
    technical.append(node('p', validCoordinate(camera) ? 'Координаты: ' + camera.latitude.toFixed(5) + ', ' + camera.longitude.toFixed(5) : 'Координаты не заданы. На карте эта камера не отображается.', 'camera-preview-state'));
    const actions = node('div', null, 'actions');
    if (camera.phone) actions.append(button('Смотреть трансляцию', () => openPhoneCameras(camera.id)));
    actions.append(button('Кадр камеры', () => openCameraFrame(camera.id)), button('Журнал камеры', () => cameraJournal(camera)), button('Материалы', () => cameraCases(camera.id)));
    if (validCoordinate(camera)) actions.append(button('На карте', () => {activate('map'); focusMapCamera(camera.id);}, 'btn secondary small'));
    const incidents = button('История сбоев', () => showCameraIncidents(camera.id));
    actions.append(incidents);
    if (state.role === 'admin') {const zones = button('Настроить линии и зоны', () => openZones(camera.id)); zones.dataset.fleetEditZones = camera.id; actions.append(zones, button('Настроить камеру', () => openCameraSettings(camera.id)));}
    card.append(actions, technical); return card;
  }
  function cameraJournal(camera) {
    switchModule(camera.role === 'parking' ? 'parking' : 'yellow');
    $('filterForm').reset();
    const filter = $('cameraFilter');
    if (!Array.from(filter.options).some(option => option.value === camera.id)) {
      const option = document.createElement('option');
      option.value = camera.id;
      option.textContent = camera.address || camera.id;
      filter.append(option);
    }
    filter.value = camera.id;
    applyFilters();
  }
  function openPhoneCameras(cameraId = null, playAll = false, streamIds = null) {
    window.PhoneConsole?.open(cameraId, cameraJournal, playAll, streamIds);
  }
  function cameraCases(cameraId) {activate('cases'); $('caseMode').value = 'current'; $('caseQuery').value = ''; $('caseFrom').value = ''; $('caseTo').value = ''; $('caseCamera').value = cameraId; caseModeChanged();}
  function showCameraIncidents(cameraId) {
    activate('incidents');
    $('incidentCamera').value = cameraId;
    $('incidentStatus').value = 'all';
    $('incidentUnreadOnly').checked = false;
    applyIncidentFilters();
    $('cameraIncidentsSection').scrollIntoView({behavior: 'smooth', block: 'start'});
  }
  function incidentDuration(item) {
    const end = item.recovered_t ?? item.closed_t ?? Date.now() / 1000;
    return formatDuration(Math.max(0, end - item.started_t));
  }
  function renderIncident(item) {
    const card = node('article', null, 'event-item'); card.dataset.incidentId = item.id;
    const top = node('div', null, 'event-heading');
    top.append(node('h3', `Сбой №${item.id} · ${item.camera_id}`), badge(item.recovered_t ? 'Поток восстановлен' : item.closed_t ? 'Закрыт без подтверждения восстановления' : 'Открыт', item.recovered_t ? 'healthy' : item.closed_t ? 'unknown' : 'offline'));
    card.append(top, node('p', item.address || 'Адрес не задан', 'camera-address'));
    const dl = node('dl', null, 'details'); detail(dl, 'Наблюдаемый сбой с', incidentDate(item.started_t)); detail(dl, 'Зарегистрирован', incidentDate(item.detected_t));
    detail(dl, 'Причина', item.reason_text || item.reason);
    detail(dl, 'Продолжительность', incidentDuration(item));
    if (item.acknowledged_t != null) detail(dl, 'Просмотрено вами', incidentDate(item.acknowledged_t));
    if (item.recovered_t != null) detail(dl, 'Восстановление', incidentDate(item.recovered_t));
    if (item.closed_t != null && item.recovered_t == null) detail(dl, 'Закрытие', incidentDate(item.closed_t));
    card.append(dl); const open = button('Подробнее и уведомления', () => openIncident(item.id)); open.dataset.openIncident = item.id; card.append(open); return card;
  }
  function openIncidentRoute(id) {
    activate('incidents', true);
    openIncident(id, true);
  }
  async function openIncident(id, keepRoute = false) {
    closeFleetDialog(!keepRoute);
    closeCard(); closeZones();
    F.incidentId = id;
    if (!keepRoute) writeWorkspaceHash('#/camera-incidents/' + id);
    const controller = new AbortController(); F.dialogController = controller; const sequence = F.dialogSequence;
    dialogTitle.textContent = 'Сбой камеры №' + id; dialogBody.append(node('p', 'Загрузка…', 'muted')); dialog.showModal();
    try {
      const item = await jsonRequest('/api/camera-incidents/' + encodeURIComponent(id), {signal: controller.signal});
      if (sequence !== F.dialogSequence || !state.token) return; dialogBody.replaceChildren();
      if (!F.regionMap?.showCamera(item.camera_id)) F.pendingIncidentCamera = item.camera_id;
      const dl = node('dl', null, 'details'); detail(dl, 'Камера', item.camera_id); detail(dl, 'Адрес', item.address);
      detail(dl, 'Сбой наблюдается с', incidentDate(item.started_t)); detail(dl, 'Зарегистрирован', incidentDate(item.detected_t));
      detail(dl, 'Последнее исправное', incidentDate(item.last_healthy_t)); detail(dl, 'Причина', item.reason_text || item.reason);
      if (item.recovered_t != null) detail(dl, 'Первые признаки восстановления', incidentDate(item.recovered_t));
      detail(dl, item.recovered_t != null ? 'Восстановление подтверждено' : 'Закрыто', incidentDate(item.closed_t));
      detail(dl, 'Продолжительность сбоя', incidentDuration(item));
      if (item.close_reason) detail(dl, 'Основание закрытия', item.close_reason_text || item.close_reason);
      const receipt = node('p', item.acknowledged_t != null
        ? 'Вы отметили прочтение: ' + incidentDate(item.acknowledged_t) : 'Инцидент ещё не отмечен вами как прочитанный.', 'fleet-help');
      receipt.setAttribute('role', 'status');
      const tools = node('div', null, 'actions fleet-panel-note');
      const mark = button('Отметить прочитанным', async () => {
        mark.disabled = true;
        try {
          const result = await jsonRequest('/api/camera-incidents/' + encodeURIComponent(id) + '/read',
            {method: 'PUT', signal: controller.signal});
          if (sequence !== F.dialogSequence) return;
          receipt.textContent = 'Вы отметили прочтение: ' + incidentDate(result.acknowledged_t);
          mark.hidden = true;
          if (F.view === 'cameras') loadCameras();
        } catch (problem) {
          if (sequence === F.dialogSequence && problem.name !== 'AbortError') {
            receipt.textContent = errorText(problem);
            mark.disabled = false;
          }
        }
      });
      mark.hidden = item.acknowledged_t != null;
      tools.append(mark, button('Кадр камеры', () => openCameraFrame(item.camera_id)),
        button('Материалы', () => cameraCases(item.camera_id)));
      if (item.phone_camera_available) tools.append(button('Смотреть трансляцию', () => {
        closeFleetDialog(); openPhoneCameras(item.camera_id);
      }));
      dialogBody.append(dl, receipt, tools, node('p', 'Время сбоя отражает наблюдения системы. Точный момент физического отключения может отличаться. Закрытие по конфигурации или обслуживанию не считается восстановлением потока.', 'notice fleet-panel-note'), node('h3', 'Уведомления команде'));
      const jobs = item.notifications || [];
      if (!jobs.length) dialogBody.append(node('p', 'Заданий на отправку нет. Проверьте выбранные каналы и получателей, если уведомления требуются.', 'fleet-help'));
      for (const job of jobs) {
        const row = node('section', null, 'notification-item'); row.dataset.incidentNotification = String(job.id);
        row.append(node('p', (CHANNELS[job.channel] || 'E-mail') + ' · ' + (deliveryNames[job.status] || job.status), 'service-title'));
        if (job.recipient_label) row.append(node('p', job.recipient_label, 'small'));
        if (TOPICS[job.topic]) row.append(node('p', TOPICS[job.topic], 'fleet-help'));
        row.append(node('p', 'Попыток: ' + number(job.attempts) + '. Обновление: ' + formatDate(job.updated_t) + '.', 'fleet-help'));
        if (job.last_error) row.append(node('p', 'Код результата: ' + job.last_error, 'fleet-help'));
        if (job.delivered_t) row.append(node('p', 'Принято внешним сервисом: ' + formatDate(job.delivered_t) + '. Прочтение не подтверждено.', 'fleet-help'));
        dialogBody.append(row);
      }
    } catch (problem) {if (sequence === F.dialogSequence && state.token && problem.name !== 'AbortError') dialogBody.replaceChildren(node('p', errorText(problem), 'error-box'));}
  }
  function ensureRegionMap() {
    if (F.regionMap) return;
    if (!window.RegionMapUI) {$('regionalMapHost').replaceChildren(node('p', 'Модуль карты не загрузился. Список камер остаётся доступен.', 'error-box')); return;}
    F.regionMap = RegionMapUI.create($('regionalMapHost'), {
      canManage: () => state.role === 'admin', onCases: cameraCases,
      onFrame: id => F.regionMap?.camera(id)?.phone ? openPhoneCameras(id) : openCameraFrame(id),
      onEdit: (id, point) => openCameraSettings(id, point),
      onIncident: openIncident,
      onCreateAt: point => openCameraSettings(null, point), onRefresh: loadCameras
    });
  }
  async function openCameraSettings(cameraId = null, point = null) {
    if (state.role !== 'admin') return;
    const session = F.sessionVersion;
    await activate('settings');
    if (F.sessionVersion !== session || F.view !== 'settings' || state.role !== 'admin') return;
    if (F.settingsBusy) {errorBox('cameraSettingsError', 'Дождитесь завершения сохранения и повторите выбор камеры.'); return;}
    if (!F.settingsBase || !F.settingsRevision || (cameraId && !F.settingsBase.cameras?.some(camera => camera.id === cameraId))) {
      const ctx = begin();
      try {await fetchCameraSettings(ctx);} catch (problem) {failure(ctx, 'cameraSettingsError', problem); return;}
      if (!valid(ctx)) return;
    }
    if (!editCamera(cameraId)) {
      $('cameraEditor').hidden = true;
      errorBox('cameraSettingsError', 'Камера больше не доступна для редактирования. Обновите список камер.'); return;
    }
    if (point && $('cameraEditLatitude')) {
      $('cameraEditLatitude').value = point.latitude.toFixed(7);
      $('cameraEditLongitude').value = point.longitude.toFixed(7);
      captureCameraDraft();
    }
    $('cameraEditor')?.scrollIntoView({behavior: 'smooth', block: 'start'});
  }
  async function openCameraFrame(cameraId) {
    closeFleetDialog(); const controller = new AbortController(); F.dialogController = controller;
    const sequence = F.dialogSequence;
    dialogTitle.textContent = 'Камера · ' + cameraId;
    const camera = F.regionMap?.camera(cameraId) || F.cameras.find(item => item.id === cameraId);
    const meta = node('dl', null, 'details');
    if (camera) {
      detail(meta, 'Состояние', HEALTH[camera.health?.state] || 'Состояние неизвестно');
      detail(meta, 'Проверено', incidentDate(camera.health?.updated_t));
    }
    const tools = node('div', null, 'actions fleet-panel-note');
    if (camera?.health?.incident_id) tools.append(button('Текущий инцидент', () => openIncident(camera.health.incident_id)));
    tools.append(button('История сбоев', () => showCameraIncidents(cameraId)),
      button('Материалы', () => cameraCases(cameraId)));
    dialogBody.append(node('p', 'Загрузка последнего полученного кадра…', 'muted')); dialog.showModal();
    try {
      const response = await request('/api/cameras/' + encodeURIComponent(cameraId) + '/frame', {signal: controller.signal});
      const blob = await response.blob();
      if (sequence !== F.dialogSequence || !state.token || controller.signal.aborted) return;
      F.previewUrl = URL.createObjectURL(blob);
      const picture = node('img'); picture.src = F.previewUrl; picture.alt = 'Последний кадр камеры ' + cameraId; picture.className = 'fleet-camera-frame';
      const stamp = Number(response.headers.get('X-Frame-Timestamp'));
      const age = stamp ? formatDuration(Math.max(0, Date.now() / 1000 - stamp)) : 'неизвестен';
      dialogBody.replaceChildren(meta, tools, node('p', 'Последний полученный кадр: ' +
        incidentDate(stamp || null) + '. Возраст: ' + age + '. Сохранённый снимок.', 'notice'), picture,
        button('Обновить кадр', () => openCameraFrame(cameraId)));
    } catch (problem) {
      if (sequence === F.dialogSequence && state.token && problem.name !== 'AbortError') dialogBody.replaceChildren(meta, tools, node('p', errorText(problem), 'error-box'), node('p', 'Кадр появится после успешного подключения и обработки камеры.', 'fleet-help'));
    }
  }
  function editableNotifications(data) {
    return {telegram_enabled: !!data.telegram_enabled, gmail_enabled: !!data.gmail_enabled, whatsapp_enabled: !!data.whatsapp_enabled,
      recipients: {telegram: data.recipients?.telegram || [], gmail: data.recipients?.gmail || [], whatsapp: data.recipients?.whatsapp || []},
      whatsapp: {template_name: data.whatsapp?.template_name || '', language: data.whatsapp?.language || 'ru'}};
  }
  const newId = () => 'recipient-' + Array.from(crypto.getRandomValues(new Uint32Array(3)), v => v.toString(16).padStart(8, '0')).join('');
  function field(parent, title, id, options = {}) {
    const wrap = node('div'); const label = node('label', title); label.htmlFor = id;
    const input = node('input'); input.id = id;
    for (const [key, value] of Object.entries(options)) {if (key in input) input[key] = value; else input.setAttribute(key, value);}
    wrap.append(label, input); parent.append(wrap); return input;
  }
  function checkbox(parent, label, id, checked) {
    const wrap = node('label', null, 'check'); const input = node('input'); input.type = 'checkbox'; input.id = id; input.checked = checked;
    wrap.append(input, node('span', label)); parent.append(wrap); return input;
  }
  function recipientRow(channel, recipient = {}) {
    const row = node('section', null, 'recipient-card'); row.dataset.recipientId = recipient.id || newId(); row.dataset.channel = channel;
    const head = node('div', null, 'recipient-head'); checkbox(head, 'Получатель включён', row.dataset.recipientId + '-enabled', recipient.enabled !== false);
    const remove = button('Убрать', () => row.remove(), 'btn secondary small recipient-remove'); remove.setAttribute('aria-label', 'Убрать получателя ' + (recipient.label || CHANNELS[channel])); head.append(remove); row.append(head);
    field(row, 'Название получателя / команды', row.dataset.recipientId + '-label', {value: recipient.label || '', maxLength: 100, required: true, autocomplete: 'off'}).dataset.field = 'label';
    const target = field(row, {telegram: 'Chat ID или @username', gmail: 'E-mail получателя', whatsapp: 'Телефон в формате +77001234567'}[channel], row.dataset.recipientId + '-target', {value: channel === 'whatsapp' && recipient.target && !recipient.target.startsWith('+') ? '+' + recipient.target : recipient.target || '', maxLength: 254, required: true, autocomplete: 'off', spellcheck: false});
    target.dataset.field = 'target'; if (channel === 'gmail') target.type = 'email';
    if (channel === 'whatsapp') target.type = 'tel';
    const topics = node('fieldset', null, 'recipient-topics'); topics.append(node('legend', 'Какие события отправлять'));
    for (const [key, label] of Object.entries(TOPICS)) {
      const input = checkbox(topics, label, row.dataset.recipientId + '-' + key, recipient.topics ? recipient.topics.includes(key) : ['camera_offline', 'camera_recovered'].includes(key)); input.dataset.topic = key;
    }
    row.append(topics); return row;
  }
  function providerSetup(channel, managed) {
    const guide = node('details', null, 'fleet-help');
    guide.append(node('summary', 'Подключить ' + CHANNELS[channel]));
    const gmail = channel === 'gmail';
    const link = node('a', gmail ? 'Пароли приложений Google' : 'Настройка WhatsApp Cloud API');
    link.href = gmail ? 'https://support.google.com/accounts/answer/185833' :
      'https://developers.facebook.com/documentation/business-messaging/whatsapp/overview/';
    link.target = '_blank'; link.rel = 'noopener noreferrer';
    const steps = node('ol');
    const credentialStep = node('li', gmail ? 'Включите двухэтапную аутентификацию и создайте пароль приложения. ' : 'Подготовьте бизнес-номер и токен Meta с правом отправки. ');
    credentialStep.append(link);
    steps.append(credentialStep, node('li', gmail ?
      'На сервере задайте GMAIL_USERNAME и GMAIL_APP_PASSWORD в закрытом окружении API и notifier. Перезапустите обе службы и обновите настройки.' :
      'На сервере задайте WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID и WHATSAPP_API_VERSION в закрытом окружении API и notifier. Перезапустите обе службы и обновите настройки. Сохраните имя и язык одобренного шаблона. Порядок шести полей шаблона: событие, камера, адрес, время, детали, карточка.'));
    const contactStep = node('li', managed ? 'Укажите согласованный контакт и темы на вкладке «Команда». ' : 'Добавьте согласованный контакт на вкладке «Команда» или сохраните ручной маршрут ниже. ');
    contactStep.append(button('Открыть команду', () => activate('team'), 'btn secondary small'));
    steps.append(contactStep, node('li', 'Выберите получателя и отправьте тест. После подтверждения получения включите автоматические уведомления и сохраните настройки.'));
    guide.append(steps);
    return guide;
  }
  function renderTestStatus(output, job) {
    const labels = {pending: 'В очереди', sending: 'Отправляется', delivered: 'Сервис принял сообщение. Проверьте получение у адресата.',
      failed: 'Тест завершился ошибкой', uncertain: 'Результат не подтверждён. Уточните получение перед новым тестом.'};
    output.textContent = job ? `Последний тест №${job.id} · ` + (job.recipient_label ? job.recipient_label + ' · ' : '') +
      incidentDate(job.created_t) + ' · ' + labels[job.status] +
      (job.last_error ? ' (' + job.last_error + ')' : '') : 'Тестов пока нет.';
  }
  function renderNotificationTest(card, channel, title, ready, data, revision, templateReady) {
    const recipients = data.recipients[channel] || [];
    const select = selectField(card, 'Получатель теста', 'notify-' + channel + '-test-recipient',
      [['', 'Выберите получателя'], ...recipients.map(item => [item.id, item.label ? item.label + ' · ' + item.target : item.target])], '');
    const actions = node('div', null, 'actions');
    const result = node('p', null, 'fleet-help'); result.setAttribute('role', 'status');
    renderTestStatus(result, data.latest[channel]);
    const send = button('Отправить тест', () => runTest(true));
    const refresh = button('Проверить статус', () => runTest(false));
    const available = !!revision && ready.credentials_present && recipients.length > 0 && templateReady;
    select.disabled = !available;
    send.disabled = true;
    select.addEventListener('change', () => {send.disabled = !available || !select.value;});
    actions.append(send, refresh); card.append(actions, result);
    async function runTest(submit) {
      if (F.settingsBusy || F.view !== 'settings') return;
      const recipient = recipients.find(item => item.id === select.value);
      if (submit && (!recipient || !window.confirm(`Отправить одно тестовое сообщение через ${title} получателю ${select.selectedOptions[0].textContent}?`))) return;
      const action = startAction();
      send.disabled = true; refresh.disabled = true; select.disabled = true;
      const signal = action.controller.signal;
      try {
        if (submit) {
          const queued = await jsonRequest('/api/admin/notification-tests/' + channel, {method: 'POST', signal,
            headers: {'Content-Type': 'application/json', 'If-Match': revision},
            body: JSON.stringify({recipient_id: recipient.id, expected_target: recipient.target, confirmed: true})});
          if (actionValid(action)) result.textContent = `Тест в очереди (№${queued.id}). Проверьте статус через несколько секунд.`;
        } else {
          const current = await jsonRequest('/api/admin/notification-tests', {signal});
          if (actionValid(action)) renderTestStatus(result, current.latest[channel]);
        }
      } catch (problem) {
        if (actionValid(action)) result.textContent = errorText(problem) + ' Перед повтором проверьте статус последнего теста.';
      } finally {
        F.actions.delete(action.controller);
        refresh.disabled = false; select.disabled = !available; send.disabled = !available || !select.value;
      }
    }
  }
  function renderNotificationsSettings(data, tests, testRevision) {
    const config = editableNotifications(data), container = $('notificationChannels'); container.replaceChildren();
    F.teamManaged = !!data.team_managed;
    const hints = {
      telegram: 'Бот и его токен настраиваются на сервере. Получатель должен разрешить боту писать в выбранный чат.',
      gmail: 'Отправка через Gmail SMTP. Аккаунт и пароль приложения хранятся в окружении сервера; обычный пароль здесь не нужен.',
      whatsapp: 'Официальный WhatsApp Business Cloud API. Для автоматических уведомлений нужен одобренный шаблон с шестью текстовыми параметрами и согласованный получатель.'
    };
    if (!tests.incident_link_configured) container.append(node('p', 'Ссылка на карточку в уведомлении о сбое появится после настройки доступного команде адреса ULYTAU_PUBLIC_URL.', 'notice'));
    for (const [channel, title] of Object.entries(CHANNELS)) {
      const card = node('section', null, 'channel-card'); card.dataset.channelSettings = channel;
      checkbox(card, title, 'notify-' + channel + '-enabled', config[channel + '_enabled']);
      const ready = data.readiness?.[channel] || {}; const status = node('div', null, 'channel-readiness ' + (ready.configuration_complete ? 'ready' : 'incomplete')); status.id = 'notify-' + channel + '-readiness';
      status.append(node('p', 'Конфигурация: ' + (ready.configuration_complete ? 'заполнена' : 'не завершена') + '. Секреты в окружении: ' + (ready.credentials_present ? 'есть' : 'не заданы') + '.'), node('p', 'Активных получателей: ' + number(ready.recipient_count) + '. Доставка здесь не проверялась.'));
      if (Array.isArray(ready.missing) && ready.missing.length) status.append(node('p', 'Не хватает: ' + ready.missing.join(', ') + '.'));
      card.append(status, node('p', hints[channel], 'fleet-help'));
      if (channel !== 'telegram') card.append(providerSetup(channel, F.teamManaged));
      if (channel === 'whatsapp') {
        const template = node('div', null, 'template-settings');
        field(template, 'Имя одобренного шаблона', 'notify-whatsapp-template', {value: config.whatsapp.template_name, maxLength: 512, autocomplete: 'off'});
        field(template, 'Код языка шаблона', 'notify-whatsapp-language', {value: config.whatsapp.language, maxLength: 20, autocomplete: 'off'}); card.append(template);
      }
      renderNotificationTest(card, channel, title, ready, tests, testRevision,
        channel !== 'whatsapp' || !!config.whatsapp.template_name);
      container.append(card);
    }
    renderLegacyRecipients(config.recipients);
    $('legacyEmailNotice').hidden = !data.legacy_email_enabled;
    $('legacyEmailNotice').textContent = 'Старый канал e-mail включён в серверной конфигурации. Он настраивается отдельно; учтите его при переходе на Gmail, чтобы не отправлять одинаковые события дважды.';
    $('saveNotifications').disabled = !F.notificationRevision;
  }
  function renderLegacyRecipients(recipients) {
    const container = $('legacyNotificationChannels'); container.replaceChildren();
    $('legacyNotificationRoutes').hidden = F.teamManaged; $('teamManagedNotice').hidden = !F.teamManaged;
    $('saveLegacyNotifications').disabled = F.teamManaged || !F.notificationRevision;
    if (F.teamManaged) return;
    for (const [channel, title] of Object.entries(CHANNELS)) {
      const card = node('section', null, 'channel-card'); card.append(node('h3', title));
      const list = node('div', null, 'recipient-list'); list.id = 'notify-' + channel + '-recipients';
      for (const recipient of recipients[channel] || []) list.append(recipientRow(channel, recipient));
      const add = button('Добавить ручной маршрут', () => {const row = recipientRow(channel); list.append(row); row.querySelector('[data-field="label"]').focus();}, 'btn secondary small add-recipient'); add.dataset.addRecipient = channel;
      card.append(list, add); container.append(card);
    }
  }
  function notificationPayload(legacy = false) {
    const payload = {whatsapp: {template_name: $('notify-whatsapp-template').value.trim(), language: $('notify-whatsapp-language').value.trim()}};
    if (legacy) payload.recipients = {};
    for (const channel of Object.keys(CHANNELS)) {
      payload[channel + '_enabled'] = $('notify-' + channel + '-enabled').checked;
      if (legacy) payload.recipients[channel] = Array.from($('notify-' + channel + '-recipients').children).map(row => ({id: row.dataset.recipientId,
        label: row.querySelector('[data-field="label"]').value.trim(), target: row.querySelector('[data-field="target"]').value.trim(),
        enabled: row.querySelector('.recipient-head input').checked,
        topics: Array.from(row.querySelectorAll('[data-topic]:checked')).map(input => input.dataset.topic)}));
    }
    return payload;
  }
  async function fetchNotificationSettings(ctx) {
    await readNotificationSettings(ctx.signal, () => valid(ctx));
    if (!valid(ctx)) return; F.notificationsStale = false; errorBox('notificationError', '');
    if (!F.notificationRevision) errorBox('notificationError', 'Сервер не вернул версию настроек. Сохранение выключено, чтобы не перезаписать другую сессию.');
  }
  async function readNotificationSettings(signal, current) {
    const [settings, tests] = await Promise.all([request('/api/admin/notifications', {signal}),
      request('/api/admin/notification-tests', {signal})]);
    const [data, testData] = await Promise.all([settings.json(), tests.json()]);
    if (!current()) return;
    F.notificationRevision = settings.headers.get('ETag');
    const testRevision = tests.headers.get('ETag');
    renderNotificationsSettings(data, testData, testRevision === F.notificationRevision ? testRevision : null);
  }
  async function fetchCameraSettings(ctx) {
    $('newCamera').disabled = true; $('saveProcessing').disabled = true;
    for (const edit of $('adminCameraList').querySelectorAll('[data-edit-camera]')) edit.disabled = true;
    const [response, sourcesResponse] = await Promise.all([request('/api/settings', {signal: ctx.signal}), request('/api/admin/camera-sources', {signal: ctx.signal})]);
    const [data, sources] = await Promise.all([response.json(), sourcesResponse.json()]); if (!valid(ctx)) return;
    F.settingsRevision = response.headers.get('ETag'); F.settingsBase = data; F.sourceRevision = sourcesResponse.headers.get('ETag'); F.sources = sources.items || []; F.cameraDrafts.clear(); F.editorKey = null; F.editorVersion++;
    state.settings = data; state.settingsVersion = F.settingsRevision; F.editedCamera = null; $('cameraEditor').hidden = true; $('cameraEditor').replaceChildren();
    errorBox('cameraSettingsError', '');
    if (!F.settingsRevision) errorBox('cameraSettingsError', 'Не получена версия конфигурации. Сохранение выключено.');
    renderAdminCameras(); renderProcessing(); renderCameras(); renderSettings();
  }
  async function loadAdmin() {
    if (F.view !== 'settings' || state.role !== 'admin') return;
    const ctx = begin(); $('saveNotifications').disabled = true; $('saveProcessing').disabled = true;
    $('notificationResult').hidden = true; $('processingResult').hidden = true;
    const results = await Promise.allSettled([fetchNotificationSettings(ctx), fetchCameraSettings(ctx)]);
    if (!valid(ctx)) return;
    if (results[0].status === 'rejected') failure(ctx, 'notificationError', results[0].reason);
    if (results[1].status === 'rejected') failure(ctx, 'cameraSettingsError', results[1].reason);
    F.adminLoaded = true;
    if (results.every(result => result.status === 'fulfilled')) updated(ctx);
  }
  function startAction() {const controller = new AbortController(); F.actions.add(controller); return {controller, token: state.token, view: F.view, sessionVersion: F.sessionVersion};}
  function actionValid(action) {return action.sessionVersion === F.sessionVersion && !action.controller.signal.aborted && action.token === state.token && !!state.token && action.view === F.view;}
  function lockSettings(action) {
    F.settingsBusy = true; $('settingsView').setAttribute('aria-busy', 'true');
    const controls = Array.from($('settingsView').querySelectorAll('input,select,textarea,button')).map(control => [control, control.disabled]);
    for (const [control] of controls) control.disabled = true;
    return errorId => {
      if (action.sessionVersion !== F.sessionVersion || action.token !== state.token || state.role !== 'admin') return;
      F.settingsBusy = false; $('settingsView').setAttribute('aria-busy', 'false');
      for (const [control, disabled] of controls) if (control.isConnected) control.disabled = disabled;
      if (F.settingsBase) renderAdminCameras();
      for (const [id, revision] of [['saveNotifications', F.notificationRevision], ['saveProcessing', F.settingsRevision], ['newCamera', F.settingsRevision], ['saveCameraMetadata', F.settingsRevision], ['saveCameraSource', F.sourceRevision]]) if ($(id)) $(id).disabled = !revision;
      if (action.controller.signal.aborted && $(errorId)) errorBox(errorId, 'Запрос был прерван при переходе между разделами. Изменения могли сохраниться на сервере. Черновик остаётся на экране; проверьте сохранённую версию перед повтором.');
    };
  }
  function restartAdvice(result) {
    if (!result.worker_restart_required) return 'Перезапуск обработчиков не требуется. Изменения координат и мониторинга будут прочитаны службами при следующем обновлении.';
    const affected = Array.isArray(result.affected_cameras) ? result.affected_cameras : [];
    const cameras = affected.length ? ' Камеры: ' + affected.slice(0, 5).join(', ') + (affected.length > 5 ? ` и ещё ${affected.length - 5}` : '') + '.' : '';
    return 'Нужно обновить обработчики.' + cameras + ' Работающий супервизор применит изменения автоматически. При ручном запуске перезапустите указанные камеры. Проверьте новое состояние процессов.';
  }
  const CAMERA_DRAFT_FIELDS = ['cameraEditId', 'cameraEditAddress', 'cameraEditRole', 'cameraEditFps', 'cameraEditLatitude', 'cameraEditLongitude', 'cameraEditEnabled', 'cameraEditMonitoring', 'cameraEditMaintenance', 'cameraSourceEnv', 'cameraSourceMode'];
  function captureCameraDraft() {
    if (!F.editorKey || !$('cameraMetadataForm')) return;
    const draft = {};
    for (const id of CAMERA_DRAFT_FIELDS) if ($(id)) draft[id] = $(id).type === 'checkbox' ? $(id).checked : $(id).value;
    F.cameraDrafts.set(F.editorKey, draft);
  }
  function restoreCameraDraft(draft) {
    if (!draft) return;
    for (const [id, value] of Object.entries(draft)) if ($(id)) {
      if ($(id).type === 'checkbox') $(id).checked = value; else if (!$(id).readOnly) $(id).value = value;
    }
    $('cameraSourceMode')?.dispatchEvent(new Event('change'));
  }
  async function reloadNotificationSettings() {
    if (F.settingsBusy || F.view !== 'settings') return;
    const ctx = begin(); $('notificationResult').hidden = true; $('saveNotifications').disabled = true; $('saveLegacyNotifications').disabled = true;
    try {await fetchNotificationSettings(ctx);} catch (problem) {failure(ctx, 'notificationError', problem);}
  }
  async function saveNotificationSettings(event, legacy = false) {
    event.preventDefault(); if (state.role !== 'admin' || !F.notificationRevision || F.settingsBusy || (legacy && F.teamManaged)) return;
    // Platform saves must not discard an independently edited legacy route draft.
    const legacyDraft = !legacy && !F.teamManaged ? notificationPayload(true).recipients : null;
    const action = startAction(), unlock = lockSettings(action); $('saveNotifications').disabled = true; $('notificationResult').hidden = true; errorBox('notificationError', '');
    try {
      const payload = notificationPayload(legacy);
      if (legacy) for (const rows of Object.values(payload.recipients)) if (rows.some(row => !row.topics.length)) throw new Error('Для каждого получателя выберите хотя бы один тип события.');
      const response = await request(legacy ? '/api/admin/notifications' : '/api/admin/notification-platforms', {method: 'PUT', headers: {'Content-Type': 'application/json', 'If-Match': F.notificationRevision}, body: JSON.stringify(payload), signal: action.controller.signal});
      if (!actionValid(action)) return; F.notificationRevision = response.headers.get('ETag');
      await readNotificationSettings(action.controller.signal, () => actionValid(action));
      if (!actionValid(action)) return;
      if (legacyDraft && !F.teamManaged) renderLegacyRecipients(legacyDraft);
      $('notificationResult').textContent = (legacy ? 'Ручные маршруты и платформы сохранены.' : 'Настройки платформ сохранены.') + ' Тестовые сообщения не отправлялись. Для реальной доставки проверьте окружение сервера и службу отправки.'; $('notificationResult').hidden = false;
    } catch (problem) {if (actionValid(action) && problem.name !== 'AbortError') errorBox('notificationError', errorText(problem) + ' Черновик остаётся на экране. При конфликте загрузите сохранённую версию и повторите изменения.');}
    finally {F.actions.delete(action.controller); unlock('notificationError');}
  }
  function renderAdminCameras() {
    const query = F.adminQuery;
    const cameras = (F.settingsBase?.cameras || []).filter(camera => (camera.id + ' ' + (camera.address || '')).toLocaleLowerCase('ru-RU').includes(query));
    if (F.adminOffset >= cameras.length && F.adminOffset) F.adminOffset = Math.max(0, Math.floor((cameras.length - 1) / 10) * 10);
    const rows = cameras.slice(F.adminOffset, F.adminOffset + 10); const box = $('adminCameraList'); box.replaceChildren();
    for (const camera of rows) {
      const row = node('div', null, 'admin-camera-row'); const text = node('div'); text.append(node('strong', camera.id, 'camera-id'), node('p', camera.address || 'Адрес не задан', 'small'));
      const edit = button('Настроить', () => editCamera(camera.id)); edit.dataset.editCamera = camera.id; edit.disabled = F.settingsBusy; row.append(text, edit); box.append(row);
    }
    if (!rows.length) box.append(empty('Камеры не найдены', 'Измените поиск или добавьте камеру.'));
    pager('adminCameraPager', `${rows.length ? F.adminOffset + 1 : 0}–${F.adminOffset + rows.length} из ${cameras.length}`,
      F.adminOffset ? () => {F.adminOffset -= 10; renderAdminCameras();} : null,
      F.adminOffset + 10 < cameras.length ? () => {F.adminOffset += 10; renderAdminCameras();} : null);
    $('newCamera').disabled = !F.settingsRevision || F.settingsBusy;
  }
  function renderProcessingTiming() {
    const threshold = $('settingThreshold');
    const cure = $('settingCure');
    const validTiming = threshold.validity.valid && cure.validity.valid;
    $('processingTiming').textContent = validTiming
      ? `До фиксации при непрерывной остановке: ${threshold.valueAsNumber} + ${cure.valueAsNumber} = ${threshold.valueAsNumber + cure.valueAsNumber} с. Затем уведомление попадает в очередь доставки.`
      : 'Введите порог остановки и срок на устранение от 1 до 86400 секунд.';
  }
  function renderProcessing() {
    if (!F.settingsBase) return;
    const settings = F.settingsBase;
    const values = {settingThreshold: settings.yellow_line?.threshold_n_sec, settingCure: settings.yellow_line?.cure_sec,
      settingMotion: settings.yellow_line?.motion_px_threshold, settingFree: settings.parking?.free_minutes,
      settingTariff: settings.parking?.tariff_per_hour, settingStale: settings.monitoring?.stale_after_sec ?? 30,
      settingFailure: settings.monitoring?.failure_after_sec ?? 15, settingGrace: settings.monitoring?.startup_grace_sec ?? 180,
      settingRecovery: settings.monitoring?.recovery_after_sec ?? 10};
    for (const [id, value] of Object.entries(values)) if ($(id)) $(id).value = value ?? '';
    renderProcessingTiming();
    if ($('settingMonitoring')) $('settingMonitoring').checked = settings.monitoring?.enabled !== false;
    $('saveProcessing').disabled = !F.settingsRevision;
  }
  function selectField(parent, title, id, choices, selected) {
    const wrap = node('div'); const label = node('label', title); label.htmlFor = id; const select = node('select'); select.id = id;
    for (const [value, text] of choices) {const option = node('option', text); option.value = value; select.append(option);}
    select.value = selected; wrap.append(label, select); parent.append(wrap); return select;
  }
  function editCamera(cameraId = null) {
    if (!F.settingsBase || !F.settingsRevision || state.role !== 'admin' || F.settingsBusy) return false;
    captureCameraDraft();
    const existing = F.settingsBase.cameras?.find(camera => camera.id === cameraId);
    if (cameraId && !existing) return false;
    const camera = existing || {id: '', address: '', role: 'yellow_line', fps_process: 5, enabled: true, monitoring_enabled: false, maintenance: false, latitude: null, longitude: null};
    F.editedCamera = cameraId; F.editorKey = cameraId || '__new__'; F.editorVersion++; const draft = F.cameraDrafts.get(F.editorKey); const box = $('cameraEditor'); box.hidden = false; box.replaceChildren(node('h3', existing ? 'Камера · ' + cameraId : 'Новая камера'));
    const form = node('form'); form.id = 'cameraMetadataForm'; const grid = node('div', null, 'fleet-controls cols-2');
    field(grid, 'Устойчивый ID камеры', 'cameraEditId', {value: camera.id, required: true, readOnly: !!existing, maxLength: 64, autocomplete: 'off', pattern: '[A-Za-z0-9_-]+'});
    field(grid, 'Адрес / описание места', 'cameraEditAddress', {value: camera.address || '', required: true, maxLength: 500, autocomplete: 'off'});
    selectField(grid, 'Назначение', 'cameraEditRole', [['yellow_line', 'Yellow Line Guard'], ['parking', 'Smart Parking']], camera.role);
    field(grid, 'Обрабатываемых кадров / с', 'cameraEditFps', {value: camera.fps_process ?? 5, type: 'number', min: 0.001, max: 120, step: 'any', required: true});
    field(grid, 'Широта (необязательно)', 'cameraEditLatitude', {value: camera.latitude ?? '', type: 'number', min: -90, max: 90, step: 'any'});
    field(grid, 'Долгота (необязательно)', 'cameraEditLongitude', {value: camera.longitude ?? '', type: 'number', min: -180, max: 180, step: 'any'});
    const flags = node('div', null, 'fleet-checkboxes wide');
    checkbox(flags, 'Камера включена', 'cameraEditEnabled', camera.enabled !== false);
    checkbox(flags, 'Следить за сбоями этой камеры', 'cameraEditMonitoring', !!camera.monitoring_enabled);
    checkbox(flags, 'Плановое обслуживание', 'cameraEditMaintenance', !!camera.maintenance); grid.append(flags); form.append(grid);
    const help = node('p', 'Мониторинг требует работающей службы. Результат сохранения покажет, нужен ли перезапуск обработчика. Координаты не определяются автоматически по адресу.', 'field-help');
    const error = node('p', null, 'error-box form-result'); error.id = 'cameraEditError'; error.hidden = true; error.setAttribute('role', 'alert');
    const result = node('p', null, 'success-box form-result'); result.id = 'cameraEditResult'; result.hidden = true; result.setAttribute('role', 'status');
    const actions = node('div', null, 'actions'); const save = button('Сохранить камеру', null, 'btn'); save.type = 'submit'; save.id = 'saveCameraMetadata'; actions.append(save);
    if (existing) {const remove = button('Удалить камеру', () => confirmDeleteCamera(cameraId), 'btn danger'); remove.id = 'deleteCamera'; actions.append(remove);}
    form.append(help, error, actions, result); box.append(form); form.addEventListener('submit', saveCamera);
    if (existing) mountCameraEditorSections(box, form, cameraId, camera.role);
    else {const hint = node('p', 'Сначала сохраните камеру. Затем укажите адрес видеопотока, включите мониторинг и настройте зоны на её кадре.', 'notice form-result'); hint.id = 'newCameraHint'; box.append(hint);}
    restoreCameraDraft(draft);
    return true;
  }
  function mountCameraEditorSections(box, form, cameraId, role) {
    const nav = node('div', null, 'actions workspace-subnav');
    nav.setAttribute('aria-label', 'Раздел настройки камеры');
    const source = node('section'), analysis = node('section');
    const panes = {overview: form, source};
    if (role === 'yellow_line') panes.analysis = analysis;
    const labels = {overview: 'Камера', source: 'Подключение', analysis: 'Пороги ИИ'};
    const openPane = name => {
      for (const [key, pane] of Object.entries(panes)) pane.hidden = key !== name;
      for (const control of nav.children) control.setAttribute('aria-pressed', String(control.dataset.cameraEditorPane === name));
      if (name !== 'source' && $('cameraSourceUrl')) $('cameraSourceUrl').value = '';
    };
    for (const name of Object.keys(panes)) {
      const control = button(labels[name], () => openPane(name));
      control.dataset.cameraEditorPane = name;
      nav.append(control);
    }
    nav.append(button('Линии и зоны', () => openZones(cameraId)));
    form.before(nav); box.append(source, analysis);
    renderSourceForm(source, cameraId);
    if (panes.analysis) renderCameraYellowPolicy(analysis, cameraId);
    openPane('overview');
  }
  async function renderCameraYellowPolicy(box, cameraId) {
    const version = F.editorVersion;
    const endpoint = '/api/admin/cameras/' + encodeURIComponent(cameraId) + '/yellow-policy';
    const current = () => F.editorVersion === version && F.view === 'settings' && state.role === 'admin';
    const fields = [['threshold_n_sec', 'Порог остановки, с', 1, 86400, 1],
      ['cure_sec', 'Срок на устранение, с', 1, 86400, 1], ['motion_px_threshold', 'Порог движения, px', 0.001, undefined, 'any']];
    const summary = values => fields.map(([key, title]) => `${title}: ${values[key] ?? 'общее'}`).join(' · ');
    let response;
    try {response = await request(endpoint);} catch (problem) {
      if (current() && problem.status !== 404) box.append(node('p', errorText(problem), 'error-box'));
      return;
    }
    const data = await response.json();
    if (!current()) return;
    let revision = response.headers.get('ETag');
    const form = node('form', null, 'form-result'); form.id = 'cameraYellowPolicy';
    const inputs = node('div', null, 'fleet-controls cols-2');
    for (const [key, title, min, max, step] of fields) {
      field(inputs, title, 'cameraPolicy-' + key, {type: 'number', min, max, step, value: data.overrides[key] ?? ''});
      inputs.querySelector('#cameraPolicy-' + key).placeholder = String(data.defaults[key]);
    }
    const effective = node('p', 'Действует: ' + summary(data.effective), 'field-help');
    const outcome = node('p', null, 'field-help'); outcome.setAttribute('aria-live', 'polite');
    const history = node('details'); history.append(node('summary', 'История порогов'));
    const historyRows = node('ul'); history.append(historyRows);
    const paintHistory = items => historyRows.replaceChildren(...items.map(item => node('li', formatDate(item.saved_t) + ' · ' + summary(item.after))));
    paintHistory(data.history);
    const save = button('Сохранить пороги камеры', null, 'btn'); save.type = 'submit'; save.disabled = !revision;
    form.append(node('h3', 'Индивидуальные пороги камеры'), node('p', 'Пустое поле наследует общее значение.', 'field-help'),
      inputs, effective, save, outcome, history);
    box.append(form);
    form.addEventListener('submit', async event => {
      event.preventDefault(); if (!current() || !revision || F.settingsBusy) return;
      const action = startAction(), unlock = lockSettings(action);
      try {
        const overrides = Object.fromEntries(fields.map(([key]) => {
          const input = $('cameraPolicy-' + key); return [key, input.value === '' ? null : input.valueAsNumber];
        }));
        const result = await jsonRequest(endpoint, {method: 'PUT', headers: {'Content-Type': 'application/json', 'If-Match': revision},
          body: JSON.stringify(overrides), signal: action.controller.signal});
        if (!actionValid(action) || !current()) return;
        const latest = await request(endpoint, {signal: action.controller.signal});
        const persisted = await latest.json();
        if (!await refreshSharedSettings(action) || !current()) return;
        revision = latest.headers.get('ETag');
        effective.textContent = 'Действует: ' + summary(persisted.effective); paintHistory(persisted.history);
        outcome.textContent = 'Пороги сохранены. ' + restartAdvice(result);
      } catch (problem) {
        if (current() && problem.name !== 'AbortError') outcome.textContent = errorText(problem);
      } finally {F.actions.delete(action.controller); unlock('cameraSettingsError');}
    });
  }
  function renderSourceForm(box, cameraId) {
    const source = F.sources.find(item => item.id === cameraId) || {};
    if (source.kind === 'phone') {
      const info = node('section', null, 'form-result'); info.id = 'phoneCameraSource';
      info.append(node('h3', 'Подключение смартфона'),
        node('p', 'Источник привязан к QR-подключению этой камеры.', 'field-help'),
        button('Смотреть трансляцию', () => openPhoneCameras(cameraId)));
      box.append(info); return;
    }
    const form = node('form'); form.id = 'cameraSourceForm'; form.append(node('h3', 'Подключение камеры'));
    const status = node('p', source.configured ? (source.kind === 'environment' ? 'Источник настроен через окружение сервера.' : 'Адрес сохранён в закрытых настройках. Чтобы заменить его, введите новый.') : 'Адрес видеопотока ещё не настроен.', 'notice source-status'); status.id = 'cameraSourceStatus'; form.append(status);
    const mode = selectField(form, 'Способ подключения', 'cameraSourceMode', [['direct', 'Ввести адрес камеры'], ['environment', 'Переменная сервера (для специалиста)']], source.source_env ? 'environment' : 'direct');
    const direct = node('div'); direct.id = 'cameraSourceDirectFields';
    field(direct, 'Адрес видеопотока RTSP', 'cameraSourceUrl', {type: 'password', placeholder: 'rtsp://имя:пароль@IP-камеры/поток', maxLength: 4096, autocomplete: 'new-password', spellcheck: false});
    direct.append(node('p', 'Адрес выдаёт установщик камеры. Он сохраняется на сервере и не возвращается в браузер. Вводить код не нужно; подключение проверьте по состоянию камеры и её кадру.', 'field-help'));
    const environment = node('div'); environment.id = 'cameraSourceEnvironmentFields';
    field(environment, 'Имя переменной окружения, заканчивается на _SOURCE', 'cameraSourceEnv', {value: source.source_env || '', placeholder: 'CAM01_SOURCE', maxLength: 127, pattern: '[A-Z][A-Z0-9_]{0,119}_SOURCE', autocomplete: 'off', spellcheck: false, className: 'fleet-source-name'});
    environment.append(node('p', 'Дополнительный способ: значение переменной заранее задаёт установщик на сервере.', 'field-help'));
    form.append(direct, environment);
    const applyMode = () => {const isDirect = mode.value === 'direct'; direct.hidden = !isDirect; environment.hidden = isDirect; $('cameraSourceUrl').required = isDirect; $('cameraSourceUrl').disabled = !isDirect; $('cameraSourceEnv').required = !isDirect; $('cameraSourceEnv').disabled = isDirect; $('cameraSourceUrl').value = '';};
    mode.addEventListener('change', applyMode);
    const error = node('p', null, 'error-box form-result'); error.id = 'cameraSourceError'; error.hidden = true; error.setAttribute('role', 'alert');
    const result = node('p', null, 'success-box form-result'); result.id = 'cameraSourceResult'; result.hidden = true; result.setAttribute('role', 'status');
    const actions = node('div', null, 'actions'); const save = button('Сохранить подключение', null, 'btn secondary'); save.id = 'saveCameraSource'; save.type = 'submit'; save.disabled = !F.sourceRevision; actions.append(save); form.append(error, actions, result); box.append(form);
    // DOM-dependent field access becomes available only after the form mounts.
    applyMode();
    form.addEventListener('submit', event => saveCameraSource(event, cameraId));
  }
  function confirmDeleteCamera(cameraId, inactiveOnly = null) {
    if (state.role !== 'admin' || F.settingsBusy || !F.settingsRevision) return;
    closeFleetDialog(); dialogTitle.textContent = 'Удалить камеру ' + cameraId + '?';
    const camera = F.settingsBase?.cameras?.find(item => item.id === cameraId);
    dialogBody.append(node('p', camera?.address || 'Адрес не задан'), node('p', 'Камера исчезнет из активного списка и карты, её зоны будут удалены. История нарушений, решений и сбоев сохранится. Для новой камеры потребуется новый ID.', 'notice'));
    const error = node('p', null, 'error-box'); error.hidden = true; error.id = 'deleteCameraError'; dialogBody.append(error);
    const actions = node('div', null, 'actions'); const remove = button('Удалить камеру', () => deleteCamera(cameraId, inactiveOnly), 'btn danger'); remove.id = 'confirmDeleteCamera';
    actions.append(button('Отмена', closeFleetDialog), remove); dialogBody.append(actions); dialog.showModal();
  }
  async function deleteCamera(cameraId, inactiveOnly) {
    if (state.role !== 'admin' || F.settingsBusy || !F.settingsRevision) return;
    const action = startAction(), unlock = lockSettings(action); $('confirmDeleteCamera').disabled = true; let removed = false;
    try {
      const query = inactiveOnly ? '?' + new URLSearchParams({inactive_only: inactiveOnly}) : '';
      const result = await jsonRequest('/api/admin/cameras/' + encodeURIComponent(cameraId) + query, {method: 'DELETE', headers: {'If-Match': F.settingsRevision}, signal: action.controller.signal});
      if (!actionValid(action)) return;
      removed = true;
      F.cameraDrafts.delete(cameraId); F.editedCamera = null; F.editorKey = null; F.editorVersion++;
      $('cameraEditor').hidden = true; $('cameraEditor').replaceChildren(); closeFleetDialog();
      await refreshSharedSettings(action);
      if (!actionValid(action)) return;
      const sourcesResponse = await request('/api/admin/camera-sources', {signal: action.controller.signal});
      const sources = await sourcesResponse.json();
      if (!actionValid(action)) return;
      F.sourceRevision = sourcesResponse.headers.get('ETag'); F.sources = sources.items || [];
      $('cameraSettingsError').hidden = true;
      $('fleetUpdated').textContent = 'Камера ' + cameraId + ' удалена из активной сети. История сохранена; супервизор остановит обработчик.';
      if (result.media_cleanup_pending) $('fleetUpdated').textContent += ' Закрытие старых видеосессий ожидает фоновой очистки.';
    } catch (problem) {
      if (actionValid(action) && problem.name !== 'AbortError') {errorBox($('deleteCameraError') ? 'deleteCameraError' : 'cameraSettingsError', (removed ? 'Камера удалена, но список не обновился. ' : '') + errorText(problem) + ' Загрузите сохранённый список перед следующими действиями.'); F.settingsRevision = null;}
    } finally {F.actions.delete(action.controller); unlock('cameraSettingsError');}
  }
  async function refreshSharedSettings(action) {
    const response = await request('/api/settings', {signal: action.controller.signal}); const data = await response.json();
    if (!actionValid(action)) return false;
    F.settingsBase = data; F.settingsRevision = response.headers.get('ETag'); state.settings = data; state.settingsVersion = F.settingsRevision;
    renderAdminCameras(); renderCameras(); renderSettings(); return true;
  }
  async function saveCamera(event) {
    event.preventDefault(); if (!F.settingsRevision || state.role !== 'admin' || F.settingsBusy) return;
    const cameraId = $('cameraEditId').value.trim(), existingId = F.editedCamera;
    const editorVersion = F.editorVersion;
    const action = startAction(), unlock = lockSettings(action); const save = $('saveCameraMetadata'); save.disabled = true; errorBox('cameraEditError', ''); $('cameraEditResult').hidden = true;
    try {
      if (!existingId && F.settingsBase.cameras?.some(camera => camera.id === cameraId)) throw new Error('Камера с этим ID уже существует. Выберите её для редактирования.');
      const latitude = $('cameraEditLatitude').value === '' ? null : Number($('cameraEditLatitude').value);
      const longitude = $('cameraEditLongitude').value === '' ? null : Number($('cameraEditLongitude').value);
      if ((latitude === null) !== (longitude === null)) throw new Error('Укажите обе координаты либо оставьте оба поля пустыми.');
      const camera = {id: cameraId, address: $('cameraEditAddress').value.trim(), role: $('cameraEditRole').value, fps_process: Number($('cameraEditFps').value),
        enabled: $('cameraEditEnabled').checked, monitoring_enabled: $('cameraEditMonitoring').checked, maintenance: $('cameraEditMaintenance').checked, latitude, longitude};
      const cameras = structuredClone(F.settingsBase.cameras || []); const index = cameras.findIndex(item => item.id === existingId);
      if (index >= 0) cameras[index] = {...cameras[index], ...camera}; else cameras.push(camera);
      const result = await jsonRequest('/api/settings', {method: 'PUT', headers: {'Content-Type': 'application/json', 'If-Match': F.settingsRevision}, body: JSON.stringify({cameras}), signal: action.controller.signal});
      if (!actionValid(action) || !await refreshSharedSettings(action)) return;
      // Reload only source metadata after a camera save; notification drafts remain untouched.
      const sources = await request('/api/admin/camera-sources', {signal: action.controller.signal}); const data = await sources.json();
      if (!actionValid(action) || editorVersion !== F.editorVersion) return; F.sourceRevision = sources.headers.get('ETag'); F.sources = data.items || [];
      // Keep the existing form: a separate unsaved source binding must survive metadata saves.
      F.cameraDrafts.delete(F.editorKey); F.editedCamera = cameraId; F.editorKey = cameraId; $('cameraEditId').readOnly = true;
      $('cameraEditor').querySelector('h3').textContent = 'Камера · ' + cameraId;
      if (!$('deleteCamera')) {
        const actions = $('cameraMetadataForm').querySelector('.actions');
        const remove = button('Удалить камеру', () => confirmDeleteCamera(cameraId), 'btn danger'); remove.id = 'deleteCamera'; actions.append(remove);
      }
      if (!existingId) {
        $('newCameraHint')?.remove();
        mountCameraEditorSections($('cameraEditor'), $('cameraMetadataForm'), cameraId, camera.role);
      }
      captureCameraDraft();
      $('cameraEditResult').textContent = 'Камера ' + cameraId + ' сохранена. ' + restartAdvice(result); $('cameraEditResult').hidden = false;
    } catch (problem) {if (actionValid(action) && editorVersion === F.editorVersion && problem.name !== 'AbortError') errorBox('cameraEditError', errorText(problem) + ' Черновик остаётся на экране; при конфликте загрузите сохранённую конфигурацию.');}
    finally {F.actions.delete(action.controller); unlock(editorVersion === F.editorVersion ? 'cameraEditError' : 'cameraSettingsError');}
  }
  async function saveCameraSource(event, cameraId) {
    event.preventDefault(); if (state.role !== 'admin' || !F.sourceRevision || F.settingsBusy) return;
    const editorVersion = F.editorVersion;
    const direct = $('cameraSourceMode').value === 'direct';
    const payload = direct ? {source_url: $('cameraSourceUrl').value} : {source_env: $('cameraSourceEnv').value.trim()};
    $('cameraSourceUrl').value = '';
    const action = startAction(), unlock = lockSettings(action), save = $('saveCameraSource'); save.disabled = true; errorBox('cameraSourceError', ''); $('cameraSourceResult').hidden = true;
    try {
      if (!direct && !/^[A-Z][A-Z0-9_]{0,119}_SOURCE$/.test(payload.source_env)) throw new Error('Введите имя переменной, заканчивающееся на _SOURCE.');
      const result = await jsonRequest('/api/admin/camera-sources/' + encodeURIComponent(cameraId), {method: 'PUT', headers: {'Content-Type': 'application/json', 'If-Match': F.sourceRevision}, body: JSON.stringify(payload), signal: action.controller.signal});
      const response = await request('/api/admin/camera-sources', {signal: action.controller.signal}); const data = await response.json(); if (!actionValid(action) || editorVersion !== F.editorVersion) return;
      F.sources = data.items || []; F.sourceRevision = response.headers.get('ETag');
      const source = F.sources.find(item => item.id === cameraId);
      $('cameraSourceStatus').textContent = source?.configured ? 'Источник сохранён. Успешное подключение проверьте по состоянию камеры и её кадру.' : 'Привязка сохранена, но значение источника ещё не задано в окружении сервера.';
      $('cameraSourceResult').textContent = 'Камера ' + cameraId + ': подключение сохранено. ' + restartAdvice({...result, affected_cameras: result.affected_cameras || [cameraId]}); $('cameraSourceResult').hidden = false;
      await refreshSharedSettings(action); captureCameraDraft();
    } catch (problem) {if (actionValid(action) && editorVersion === F.editorVersion && problem.name !== 'AbortError') errorBox('cameraSourceError', errorText(problem) + (direct ? ' Поле адреса очищено. Обновите сохранённое состояние перед повторным вводом.' : ' Введённое имя осталось на экране. При конфликте загрузите сохранённую версию.'));}
    finally {payload.source_url = undefined; F.actions.delete(action.controller); unlock(editorVersion === F.editorVersion ? 'cameraSourceError' : 'cameraSettingsError');}
  }
  async function saveProcessing(event) {
    event.preventDefault(); if (state.role !== 'admin' || !F.settingsRevision || F.settingsBusy) return;
    const action = startAction(), unlock = lockSettings(action); $('saveProcessing').disabled = true; errorBox('processingError', ''); $('processingResult').hidden = true;
    try {
      const patch = {yellow_line: {threshold_n_sec: Number($('settingThreshold').value), cure_sec: Number($('settingCure').value), motion_px_threshold: Number($('settingMotion').value)},
        parking: {free_minutes: Number($('settingFree').value), tariff_per_hour: Number($('settingTariff').value)},
        monitoring: {enabled: $('settingMonitoring').checked, stale_after_sec: Number($('settingStale').value), failure_after_sec: Number($('settingFailure').value), startup_grace_sec: Number($('settingGrace').value), recovery_after_sec: Number($('settingRecovery').value)}};
      const result = await jsonRequest('/api/settings', {method: 'PUT', headers: {'Content-Type': 'application/json', 'If-Match': F.settingsRevision}, body: JSON.stringify(patch), signal: action.controller.signal});
      if (!actionValid(action) || !await refreshSharedSettings(action)) return;
      $('processingResult').textContent = 'Параметры сохранены. ' + restartAdvice(result); $('processingResult').hidden = false;
    } catch (problem) {if (actionValid(action) && problem.name !== 'AbortError') errorBox('processingError', errorText(problem) + ' Значения остаются на экране; при конфликте загрузите сохранённую конфигурацию.');}
    finally {F.actions.delete(action.controller); unlock('processingError');}
  }
  function bind() {
    for (const view of ['team', 'users']) $('tab-' + view).addEventListener('click', () => activate(view));
    for (const pane of ['cameras', 'analysis', 'notifications', 'system']) {
      $(settingsControls[pane]).addEventListener('click', () => activate('settings', false, pane));
    }
    $('caseScope').textContent += ' Время браузера: ' + Intl.DateTimeFormat().resolvedOptions().timeZone + '.';
    $('casesFilter').addEventListener('submit', event => {event.preventDefault(); applyCaseFilters();});
    $('caseMode').addEventListener('change', caseModeChanged);
    $('casesRefresh').addEventListener('click', loadCases);
    $('camerasFilter').addEventListener('submit', event => {event.preventDefault(); applyCameraFilters();});
    $('openIncidents').addEventListener('click', () => activate('incidents'));
    $('incidentsFilter').addEventListener('submit', event => {event.preventDefault(); applyIncidentFilters();});
    $('adminAudit').addEventListener('toggle', () => {if ($('adminAudit').open) loadAudit();});
    $('reloadAudit').addEventListener('click', () => loadAudit());
    $('camerasRefresh').addEventListener('click', loadCameras);
    $('openPhoneCameras').addEventListener('click', () => openPhoneCameras());
    $('adminCameraFilter').addEventListener('submit', event => {event.preventDefault(); F.adminQuery = $('adminCameraQuery').value.trim().toLocaleLowerCase('ru-RU'); F.adminOffset = 0; renderAdminCameras();});
    $('newCamera').addEventListener('click', () => editCamera());
    $('notificationForm').addEventListener('submit', saveNotificationSettings);
    $('legacyNotificationForm').addEventListener('submit', event => saveNotificationSettings(event, true));
    $('notificationsOpenTeam').addEventListener('click', () => activate('team'));
    $('notificationsOpenTiming').addEventListener('click', async () => {await activate('settings', false, 'analysis'); $('settingThreshold').focus();});
    for (const id of ['settingThreshold', 'settingCure']) $(id).addEventListener('input', renderProcessingTiming);
    $('processingForm').addEventListener('submit', saveProcessing);
    $('reloadNotifications').addEventListener('click', reloadNotificationSettings);
    $('reloadCameraSettings').addEventListener('click', async () => {
      if (F.settingsBusy) return;
      const ctx = begin(); $('processingResult').hidden = true; $('saveProcessing').disabled = true;
      try {await fetchCameraSettings(ctx);} catch (problem) {failure(ctx, 'cameraSettingsError', problem);}
    });
    // Monitoring policy is separate from per-camera enable/maintenance flags.
    const form = $('processingForm'); const monitor = node('details', null, 'action-panel');
    monitor.append(node('summary', 'Контроль сбоев камер'));
    checkbox(monitor, 'Служба мониторинга включена в конфигурации', 'settingMonitoring', false);
    const fields = node('div', null, 'fleet-controls cols-2');
    field(fields, 'Кадр устарел через, с', 'settingStale', {type: 'number', min: 1, step: 1, required: true});
    field(fields, 'Подтвердить сбой после, с', 'settingFailure', {type: 'number', min: 1, step: 1, required: true});
    field(fields, 'Ожидание запуска, с', 'settingGrace', {type: 'number', min: 1, step: 1, required: true});
    field(fields, 'Подтвердить восстановление после, с', 'settingRecovery', {type: 'number', min: 1, step: 1, required: true});
    monitor.append(fields, node('p', 'Эти интервалы подавляют кратковременные сбои и определяют момент уведомления. Сохранение флага не запускает службу на сервере.', 'fleet-help'));
    form.insertBefore(monitor, $('processingError'));
  }
  build();
  for (const view of ['home', 'cases', 'cameras', 'map', 'settings']) $('tab-' + view).addEventListener('click', () => activate(view));
  function focusMapCamera(id) {if (!F.regionMap?.showCamera(id)) F.pendingIncidentCamera = id;}
  window.addEventListener('beforeunload', () => {stop(); closeFleetDialog(false); F.regionMap?.destroy();});
  window.FleetUI = {active: () => F.view !== 'journal', open: activate, openIncidentRoute, openPhoneCameras, openCameraSettings,
    prepareCameraDeletion: async (id, inactiveOnly = null) => {
      if (state.role !== 'admin') return;
      await openCameraSettings(id);
      if (F.view === 'settings' && F.editedCamera === id) confirmDeleteCamera(id, inactiveOnly);
    },
    focusMapCamera, closeIncident: clearRoute => {if (F.incidentId) closeFleetDialog(clearRoute);},
    invalidateNotifications: () => {F.notificationsStale = true;}, onLogin, onLogout, onJournalSwitch, renderReviewActions, renderServices};
})();
