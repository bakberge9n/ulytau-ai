/* Regional camera map. Coordinates and health come only from the authenticated API.
 * OSM outline provenance and tile policy: docs/REGIONAL_MAP.md. */
(() => {
  'use strict';
  const REGION_BOUNDS = [[45.9996097, 62.9500893], [49.9381768, 72.1225863]];
  const CITY_CENTER = [47.79411, 67.70628];
  const COLORS = {healthy: '#258367', offline: '#dc5963', attention: '#c58d36', unknown: '#738394'};
  const HEALTH = {healthy: 'Работает', offline: 'Сбой', suspect: 'Проверяется сбой', recovering: 'Проверяется восстановление', starting: 'Запуск / ожидание', unknown: 'Состояние неизвестно', disabled: 'Отключена в настройках', maintenance: 'Обслуживание', unmonitored: 'Без мониторинга'};
  const PAGE_SIZE = 30;
  const CLUSTER_CELL_PX = 36;
  const SYMBOLS = {healthy: '✓', offline: '!', attention: '◔', unknown: '?', inactive: '–'};
  const timestamp = value => new Intl.DateTimeFormat('ru-RU', {timeZone: 'Etc/GMT-5',
    dateStyle: 'short', timeStyle: 'medium'}).format(value) + ' (UTC+5)';
  const text = (tag, value, className) => {
    const el = document.createElement(tag);
    if (value !== undefined && value !== null) el.textContent = String(value);
    if (className) el.className = className;
    return el;
  };
  const coordinates = c => typeof c?.latitude === 'number' && typeof c?.longitude === 'number' && Number.isFinite(c.latitude) && Number.isFinite(c.longitude) && Math.abs(c.latitude) <= 90 && Math.abs(c.longitude) <= 180;
  const stateOf = c => Object.hasOwn(HEALTH, c?.health?.state) ? c.health.state : 'unknown';
  const groupOf = s => s === 'disabled' ? 'offline' : ['suspect', 'recovering', 'starting'].includes(s) ? 'attention' : ['maintenance', 'unmonitored'].includes(s) ? 'inactive' : s;
  const colorOf = s => COLORS[groupOf(s)] || COLORS.unknown;
  const integer = value => Number.isFinite(Number(value)) ? Math.max(0, Math.floor(Number(value))) : 0;
  function installStyles() {
    if (document.getElementById('regionMapStyles')) return;
    const style = text('style'); style.id = 'regionMapStyles';
    style.textContent = `
      .region-map-ui{min-width:0}.region-map-ui .rm-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:18px;flex-wrap:wrap;padding-bottom:17px;border-bottom:1px solid var(--line)}
      .region-map-ui h3{font-size:19px;letter-spacing:-.3px}.region-map-ui .rm-subtitle{color:var(--muted);font-size:12px;margin-top:5px;max-width:650px}.region-map-ui .rm-count{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums;margin-top:5px}
      .region-map-ui .rm-tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:15px 0}.region-map-ui .rm-tools .check{margin:0 8px 0 0}.region-map-ui .rm-tools .check input{min-height:0;width:auto}
      .region-map-ui .rm-filters{display:grid;grid-template-columns:minmax(180px,1.3fr) minmax(150px,.8fr);gap:12px;margin:14px 0}.region-map-ui .rm-filters>*{min-width:0}.region-map-ui .rm-filters label{margin-bottom:5px}
      .region-map-ui .rm-layout{display:grid;grid-template-columns:minmax(0,1fr) 290px;gap:0;border:1px solid var(--line);border-radius:13px;overflow:hidden;background:#0d1926}.region-map-ui .rm-map-wrap{position:relative;min-width:0}.region-map-ui .fleet-map{height:480px;border:0;border-radius:0;background:#192c38}
      .region-map-ui .rm-map-wrap.picking .leaflet-container{cursor:crosshair}.region-map-ui .rm-sidebar{display:flex;flex-direction:column;min-height:0;min-width:0;max-height:480px;border-left:1px solid var(--line);background:#0c1926}.region-map-ui .rm-sidebar-heading{padding:12px 14px;font-size:11px;color:var(--muted);border-bottom:1px solid var(--line)}
      .region-map-ui .rm-list{flex:1;min-height:0;overflow:auto;overscroll-behavior:contain}.region-map-ui .rm-item{padding:13px 14px;border-bottom:1px solid var(--line);min-width:0}.region-map-ui .rm-item.selected{background:#183136;box-shadow:inset 3px 0 var(--teal)}
      .region-map-ui .rm-select{display:flex;align-items:flex-start;gap:9px;width:100%;text-align:left;padding:0;border:0;background:transparent;color:var(--text);font-weight:700;overflow-wrap:anywhere}.region-map-ui .rm-dot{display:block;width:11px;height:11px;flex:0 0 11px;margin-top:5px;border-radius:50%;box-shadow:0 0 0 3px #ffffff0a}
      .region-map-ui .rm-address{font-size:11px;color:var(--muted);line-height:1.6;overflow-wrap:anywhere;margin:6px 0 3px 20px}.region-map-ui .rm-health{font-size:10px;color:var(--muted);margin-left:20px}.region-map-ui .rm-item .actions{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0 0 20px}.region-map-ui .rm-item .btn{font-size:10px;padding:4px 7px}.region-map-ui .rm-pagination{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:10px;border-top:1px solid var(--line);font-size:10px;color:var(--muted)}
      .region-map-ui .rm-legend{display:flex;align-items:center;flex-wrap:wrap;gap:10px 17px;margin:14px 0 10px;font-size:11px;color:var(--muted)}.region-map-ui .rm-legend span{display:inline-flex;align-items:center;gap:7px}.region-map-ui .rm-legend i{width:9px;height:9px;border-radius:50%;display:inline-block}.region-map-ui .rm-note{font-size:11px;color:var(--muted);line-height:1.65;margin:9px 0}.region-map-ui .rm-note a{color:var(--teal)}
      .region-map-ui .map-status{margin:10px 0 0}.region-map-ui .rm-empty{padding:13px 15px;margin-top:10px;border:1px dashed var(--line);border-radius:9px;font-size:12px;color:var(--muted)}.region-map-ui .rm-pick{margin:10px 0;border:1px solid #786238;background:#332d1f;color:#ffe0a3;padding:10px 12px;border-radius:9px;font-size:12px;display:flex;align-items:center;justify-content:space-between;gap:10px}
      .region-map-ui .rm-popup{font-size:12px;min-width:190px;max-width:280px;color:#152433;overflow-wrap:anywhere}.region-map-ui .rm-popup h4{margin:0 0 7px;font-size:14px}.region-map-ui .rm-popup p{margin:6px 0}.region-map-ui .rm-popup .actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}.region-map-ui .rm-popup .btn{background:#e9f5f1;border:1px solid #b8cfc7;color:#173d35;font-size:11px}.region-map-ui .leaflet-popup-content{margin:15px 18px}.region-map-ui .leaflet-control-attribution{color:#263f43}.region-map-ui .leaflet-control-attribution a{color:#226d65}
      .region-map-ui .rm-map-marker{display:grid;place-items:center;height:100%;border:2px solid #f2f6f9;border-radius:50%;color:#fff;font-size:13px;font-weight:800;box-shadow:0 2px 8px #151e32ac}.region-map-ui .rm-map-marker[data-health=attention]{color:#111d29}.region-map-ui .rm-pin:focus-visible{outline:3px solid #254ed1;border-radius:50%}.region-map-ui .rm-cluster-list{max-height:210px;overflow:auto;margin:7px 0 0;padding:0;list-style:none}.region-map-ui .rm-cluster-list .btn{max-width:100%;text-align:left;margin:3px 0;overflow-wrap:anywhere}.region-map-ui .rm-health-symbol{font-weight:750;font-size:12px;line-height:1.3;flex:0 0 12px;text-align:center}
      .region-map-ui.expanded .fleet-map{height:70vh;min-height:520px}.region-map-ui.expanded .rm-sidebar{max-height:70vh;min-height:520px}.region-map-ui .rm-refresh{margin-top:8px}.region-map-ui .rm-map-error{margin-bottom:10px}
      @media(max-width:900px){.region-map-ui .rm-layout{grid-template-columns:minmax(0,1fr) 250px}.region-map-ui .fleet-map{height:450px}.region-map-ui .rm-sidebar{max-height:450px}}
      @media(max-width:650px){.region-map-ui .rm-layout{grid-template-columns:1fr}.region-map-ui .fleet-map{height:360px}.region-map-ui .rm-sidebar{max-height:290px;border-left:0;border-top:1px solid var(--line)}.region-map-ui .rm-filters{grid-template-columns:1fr}.region-map-ui .rm-heading{gap:8px}.region-map-ui .rm-tools .check{width:100%;margin:0 0 3px}.region-map-ui.expanded .fleet-map{min-height:380px;height:62vh}.region-map-ui.expanded .rm-sidebar{min-height:0;max-height:280px}}
    `;
    document.head.append(style);
  }
  function create(host, callbacks = {}) {
    if (!host) throw new Error('Не найден контейнер карты.');
    installStyles();
    const abort = new AbortController();
    const M = {map: null, markers: null, tiles: null, outline: null, all: [], visible: [], byId: new Map(), cameraPopup: null, loaded: false, stale: false, destroyed: false, outlineFailed: false, listOffset: 0, selected: null, picking: false, pickCamera: null, error: '', receivedAt: null, lastUpdated: null};
    const canManage = () => typeof callbacks.canManage === 'function' ? !!callbacks.canManage() : !!callbacks.canManage;
    host.classList.add('region-map-ui');
    host.innerHTML = `
      <div class="rm-heading"><div><div class="eyebrow">География сети</div><h3>Карта Ұлытауской области</h3><p class="rm-subtitle">Камеры всей сети, адреса и состояние. Масштаб карты и список камер управляются отдельно.</p></div><p id="mapCount" class="rm-count" aria-live="polite">Получаем камеры…</p></div>
      <div id="regionalMapError" class="error-box rm-map-error" role="alert" hidden></div>
      <div class="rm-tools"><label class="check"><input type="checkbox" id="mapTiles">Подложка OpenStreetMap</label><button id="mapRegion" class="btn secondary small" type="button">Область Ұлытау</button><button id="mapCity" class="btn secondary small" type="button">Жезқазған</button><button id="mapFit" class="btn secondary small" type="button" disabled>Все точки</button><button id="mapExpand" class="btn secondary small" type="button" aria-pressed="false">Развернуть</button><button id="mapCreate" class="btn small" type="button" hidden disabled>Добавить на карте</button></div>
      <div class="rm-filters"><div><label for="mapQuery">Найти камеру или адрес на карте</label><input id="mapQuery" type="search" autocomplete="off" maxlength="100" placeholder="Номер камеры, улица или населённый пункт"></div><div><label for="mapHealth">Состояние на карте</label><select id="mapHealth"><option value="all">Все состояния</option><option value="offline">Сбой</option><option value="healthy">Работает</option><option value="attention">Проверка / запуск</option><option value="unknown">Неизвестно</option><option value="inactive">Мониторинг не активен</option><option value="unlocated">Без координат</option></select></div></div>
      <div id="mapPickHint" class="rm-pick" hidden><span id="mapPickText">Нажмите точку установки на карте. Затем заполните карточку камеры и сохраните её.</span><button id="mapPickCancel" type="button" class="btn secondary small">Отмена</button></div>
      <div class="rm-layout"><div class="rm-map-wrap"><div id="fleetMap" class="fleet-map" role="region" aria-label="Карта всех настроенных камер Ұлытауской области"></div></div><aside class="rm-sidebar" aria-label="Адреса камер на карте"><p id="mapListCount" class="rm-sidebar-heading">Камеры ещё не получены</p><div id="mapCameraList" class="rm-list"></div><div id="mapListPager" class="rm-pagination"></div></aside></div>
      <div id="mapEmpty" class="rm-empty" hidden></div>
      <div class="rm-legend" aria-label="Цвета состояния камер"><span><i style="background:#258367"></i>Работает</span><span><i style="background:#dc5963"></i>Подтверждённый сбой</span><span><i style="background:#c58d36"></i>Проверка / запуск</span><span><i style="background:#738394"></i>Неизвестно / не активен</span></div>
      <div class="map-status"><p id="mapStatus" class="notice" role="status">Подложка выключена. Камеры и контур области доступны без внешних запросов.</p><button id="mapRetryTiles" class="btn secondary small rm-refresh" type="button" hidden>Повторить загрузку подложки</button></div>
      <p class="rm-note">Подложка включается по вашему выбору. Её поставщик получает IP-адрес браузера, область просмотра и адрес сервера приложения. Номера автомобилей, адреса камер и видеокадры не отправляются.</p>
      <p class="rm-note">Контур: <a href="https://www.openstreetmap.org/relation/14312737" target="_blank" rel="noopener noreferrer">© OpenStreetMap contributors, ODbL</a> · обзорные границы, не кадастровая схема. <a href="https://www.geonames.org/1516589/zhezqazghan.html" target="_blank" rel="noopener noreferrer">Центр Жезқазғана: GeoNames</a>.</p>
    `;
    const $ = id => host.querySelector('#' + id);
    const listen = (element, event, handler) => element.addEventListener(event, handler, {signal: abort.signal});
    const button = (label, handler, className = 'btn secondary small') => {
      const el = text('button', label, className); el.type = 'button';
      // Transient list/popup nodes own their listeners. Do not retain every poll's
      // detached nodes on the long-lived AbortSignal.
      if (handler) el.addEventListener('click', handler);
      return el;
    };
    const effectiveState = camera => {
      if (M.stale) return 'unknown';
      const state = stateOf(camera);
      if (state === 'unknown' && camera.health?.incident_id && camera.health.reason !== 'monitor_unavailable') return 'offline';
      return state;
    };
    let retryOnShow = false;
    function hint(message) {
      $('mapEmpty').hidden = !message;
      $('mapEmpty').textContent = message || '';
    }
    function status() {
      if (M.destroyed) return;
      const output = $('mapStatus');
      output.className = 'notice';
      $('mapRetryTiles').hidden = true;
      if (!window.L) {output.textContent = 'Модуль карты не загрузился. Адреса и действия доступны в списке.'; return;}
      let message = 'Подложка выключена. Камеры и контур области доступны без внешних запросов.';
      if (M.tiles) {
        const mapBounds = $('fleetMap').getBoundingClientRect();
        const tiles = Array.from(M.tiles.getContainer().querySelectorAll('img.leaflet-tile')).filter(tile => {
          const bounds = tile.getBoundingClientRect();
          return bounds.right > mapBounds.left && bounds.left < mapBounds.right &&
            bounds.bottom > mapBounds.top && bounds.top < mapBounds.bottom;
        });
        const loaded = tiles.some(tile => tile.complete && tile.naturalWidth > 0);
        const failed = tiles.some(tile => tile.complete && !tile.naturalWidth);
        if (failed) {
          output.className = 'error-box';
          $('mapRetryTiles').hidden = false;
          message = `Подложка OpenStreetMap ${loaded ? 'загружена не полностью' : 'недоступна'}. Камеры и контур доступны.`;
        } else {
          message = loaded && tiles.every(tile => tile.complete) ? 'Подложка OpenStreetMap включена.' : 'Загружаем подложку OpenStreetMap…';
        }
      }
      if (M.outlineFailed) message += ' Контур области не удалось загрузить; обзор региона и точки доступны.';
      if (M.stale) message += ' Данные устарели. Показаны последние координаты.' +
        (M.lastUpdated ? ' Получены ' + timestamp(M.lastUpdated) + '.' : ' Список камер ещё не получен.');
      output.textContent = message;
    }
    function picking(enabled, cameraId = null) {
      M.picking = !!enabled && canManage() && M.loaded && !M.stale && !!M.map;
      M.pickCamera = M.picking ? cameraId : null;
      $('mapPickHint').hidden = !M.picking;
      $('mapPickText').textContent = M.pickCamera
        ? 'Укажите точку для камеры ' + M.pickCamera + '. Затем сохраните карточку.'
        : 'Нажмите точку установки на карте. Затем заполните карточку камеры и сохраните её.';
      $('fleetMap').parentElement.classList.toggle('picking', M.picking);
      $('mapCreate').setAttribute('aria-pressed', String(M.picking));
      if (M.picking) M.map.closePopup();
    }
    function fitRegion() {
      if (!M.map) return;
      M.map.invalidateSize(); M.map.fitBounds(REGION_BOUNDS, {padding: [25, 25], animate: false});
    }
    function fitPoints() {
      const points = M.visible.filter(coordinates);
      if (!M.map || !points.length) return;
      M.map.invalidateSize();
      M.map.fitBounds(points.map(c => [c.latitude, c.longitude]), {padding: [30, 30], maxZoom: 16, animate: false});
    }
    function toggleTiles() {
      const previous = M.tiles;
      M.tiles = null;
      if (previous && M.map) M.map.removeLayer(previous);
      if ($('mapTiles').checked && M.map) {
        // Browser HTTP cache remains enabled; no proxy, prefetch or offline download.
        const layer = window.L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
          minZoom: 1, maxZoom: 19, updateWhenIdle: true, updateWhenZooming: false, keepBuffer: 1,
          referrerPolicy: 'origin',
          attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors'
        });
        layer.on('tileerror tileload load tileunload', () => {
          requestAnimationFrame(() => {if (!M.destroyed && M.tiles === layer) status();});
        });
        M.tiles = layer; layer.addTo(M.map);
      }
      status();
    }
    function actions(camera, withFocus = false) {
      const row = text('div', null, 'actions');
      if (withFocus && coordinates(camera)) row.append(button('На карте', () => showCamera(camera.id)));
      if (withFocus && !coordinates(camera) && canManage() && !M.stale && M.map && callbacks.onEdit)
        row.append(button('Указать на карте', () => {picking(true, camera.id); $('fleetMap').scrollIntoView({block: 'center'});}));
      if (camera.health?.incident_id && callbacks.onIncident && !M.stale)
        row.append(button('Инцидент', () => callbacks.onIncident(camera.health.incident_id)));
      if (typeof callbacks.onCases === 'function') row.append(button('Материалы', () => callbacks.onCases(camera.id)));
      if (typeof callbacks.onFrame === 'function') row.append(button(camera.phone ? 'Смотреть трансляцию' : 'Кадр', () => callbacks.onFrame(camera.id)));
      if (canManage() && typeof callbacks.onEdit === 'function') {
        const edit = button('Изменить', () => callbacks.onEdit(camera.id)); edit.dataset.mapEdit = camera.id; row.append(edit);
      }
      return row;
    }
    function popup(camera) {
      const el = text('div', null, 'rm-popup');
      el.append(text('h4', camera.id), text('p', camera.address || 'Адрес не задан'));
      el.append(text('p', HEALTH[effectiveState(camera)]));
      if (M.stale) el.append(text('p', 'Данные устарели. Последнее состояние: ' + HEALTH[stateOf(camera)] + '.'));
      if (Number.isFinite(camera.health?.updated_t)) el.append(text('p', 'Проверено ' + timestamp(camera.health.updated_t * 1000)));
      if (camera.health?.reason_text) el.append(text('p', camera.health.reason_text));
      if (camera.phone_status && !M.stale && window.PhoneConsole) el.append(text('p', PhoneConsole.statusLabel(camera.phone_status)));
      if (coordinates(camera)) el.append(text('p', camera.latitude.toFixed(6) + ', ' + camera.longitude.toFixed(6)));
      if (camera.event_counts) el.append(text('p', 'Подтверждено и не устранено: ' + integer(camera.event_counts.confirmed_open) + '. Ожидает проверки: ' + integer(camera.event_counts.review_pending) + '.'));
      el.append(actions(camera)); return el;
    }
    function renderList() {
      const list = $('mapCameraList'); list.replaceChildren();
      const cameras = M.visible;
      M.listOffset = Math.min(M.listOffset, Math.max(0, Math.ceil(cameras.length / PAGE_SIZE) - 1) * PAGE_SIZE);
      for (const camera of cameras.slice(M.listOffset, M.listOffset + PAGE_SIZE)) {
        const item = text('article', null, 'rm-item'); item.dataset.mapCamera = camera.id;
        item.classList.toggle('selected', camera.id === M.selected);
        const select = button('', () => showCamera(camera.id), 'rm-select');
        select.setAttribute('aria-label', 'Показать камеру ' + camera.id);
        const health = groupOf(effectiveState(camera));
        const dot = text('span', SYMBOLS[health], 'rm-health-symbol'); dot.style.color = colorOf(health); dot.setAttribute('aria-hidden', 'true');
        select.append(dot, text('span', camera.id)); item.append(select);
        item.append(text('p', camera.address || 'Адрес не задан', 'rm-address'));
        const state = M.stale ? 'Ранее: ' + HEALTH[stateOf(camera)] : HEALTH[effectiveState(camera)];
        item.append(text('p', state + (coordinates(camera) ? '' : ' · Без координат'), 'rm-health'));
        if (camera.phone_status && !M.stale && window.PhoneConsole) item.append(text('p', PhoneConsole.statusLabel(camera.phone_status), 'rm-health'));
        item.append(actions(camera, true)); list.append(item);
      }
      if (!cameras.length) list.append(text('p', M.loaded ? 'Камеры по этим условиям не найдены.' : 'Получаем список камер…', 'rm-item rm-note'));
      $('mapListCount').textContent = 'По условиям карты: ' + cameras.length + ' · Вся сеть: ' + M.all.length;
      const pager = $('mapListPager'); pager.replaceChildren();
      const previous = button('Назад', () => {M.listOffset = Math.max(0, M.listOffset - PAGE_SIZE); renderList();});
      previous.disabled = M.listOffset === 0;
      const next = button('Далее', () => {M.listOffset += PAGE_SIZE; renderList();});
      next.disabled = M.listOffset + PAGE_SIZE >= cameras.length;
      pager.append(previous, text('span', cameras.length ? `${M.listOffset + 1}–${Math.min(M.listOffset + PAGE_SIZE, cameras.length)} из ${cameras.length}` : '0 камер'), next);
      pager.hidden = cameras.length <= PAGE_SIZE;
    }
    function showCamera(id, center = true) {
      const camera = M.byId.get(id);
      if (!camera) return false;
      if (!M.visible.some(c => c.id === id)) {$('mapQuery').value = ''; $('mapHealth').value = 'all'; applyFilters();}
      M.selected = id; M.listOffset = Math.floor(M.visible.findIndex(c => c.id === id) / PAGE_SIZE) * PAGE_SIZE; renderList();
      $('mapCameraList').querySelector('.selected')?.scrollIntoView({behavior: 'auto', block: 'nearest'});
      if (M.map && coordinates(camera)) {
        const at = [camera.latitude, camera.longitude];
        if (center) {M.map.invalidateSize(); M.map.setView(at, 16, {animate: false});}
        M.cameraPopup = window.L.popup().setLatLng(at).setContent(popup(camera)).openOn(M.map);
      } else if (!coordinates(camera)) hint('Камера ' + camera.id + ': координаты не заданы. Администратор может указать точку в списке камер.');
      return true;
    }
    function clusterPopup(cameras, outages) {
      const panel = text('div', null, 'rm-popup');
      panel.append(text('h4', 'Камеры рядом: ' + cameras.length));
      if (outages) panel.append(text('p', 'Подтверждённые сбои: ' + outages));
      const list = text('ul', null, 'rm-cluster-list');
      for (const camera of cameras) {
        const item = text('li');
        item.append(button(camera.id + ' · ' + HEALTH[effectiveState(camera)], () => showCamera(camera.id, false)));
        list.append(item);
      }
      panel.append(list);
      return panel;
    }
    function renderMarkers() {
      if (!M.map || !M.markers) return;
      M.markers.clearLayers();
      const groups = new Map();
      for (const camera of M.visible.filter(coordinates)) {
        const point = M.map.project([camera.latitude, camera.longitude], M.map.getZoom());
        const cell = Math.floor(point.x / CLUSTER_CELL_PX) + ':' + Math.floor(point.y / CLUSTER_CELL_PX);
        if (!groups.has(cell)) groups.set(cell, []);
        groups.get(cell).push(camera);
      }
      for (const members of groups.values()) {
        const clustered = members.length > 1;
        const outages = members.filter(c => groupOf(effectiveState(c)) === 'offline').length;
        const hasAttention = members.some(c => groupOf(effectiveState(c)) === 'attention');
        const hasHealthy = members.some(c => effectiveState(c) === 'healthy');
        const camera = members[0];
        const health = clustered ? (outages ? 'offline' : hasAttention ? 'attention' : hasHealthy ? 'healthy' : 'unknown') : effectiveState(camera);
        const group = groupOf(health);
        const mark = text('span', clustered ? (outages ? '! ' : '') + members.length : SYMBOLS[group], 'rm-map-marker');
        mark.style.backgroundColor = colorOf(health);
        mark.dataset.health = health;
        const size = clustered ? 36 : 24;
        const label = clustered ? 'Камеры: ' + members.length + ', сбоев: ' + outages
          : camera.id + ' · ' + HEALTH[health] + ' · ' + (camera.address || 'Адрес не задан');
        const lat = members.reduce((sum, cam) => sum + cam.latitude, 0) / members.length;
        const lon = members.reduce((sum, cam) => sum + cam.longitude, 0) / members.length;
        const icon = window.L.divIcon({className: 'rm-pin', html: mark, iconSize: [size, size]});
        const pin = window.L.marker([lat, lon], {icon, title: label, zIndexOffset: outages ? 1000 : 0});
        if (clustered) pin.bindPopup(() => clusterPopup(members, outages));
        else pin.on('click', () => showCamera(camera.id, false));
        pin.addTo(M.markers);
        const element = pin.getElement();
        element.setAttribute('aria-label', label);
        if (clustered) element.dataset.clusterSize = String(members.length);
        else element.dataset.mapMarker = camera.id;
        element.addEventListener('keydown', event => {
          if (event.key === ' ' || event.key === 'Enter') {event.preventDefault(); clustered ? pin.openPopup() : showCamera(camera.id, false);}
        });
      }
      if (M.cameraPopup && M.map.hasLayer(M.cameraPopup)) {
        const selected = M.visible.find(c => c.id === M.selected);
        if (selected) M.cameraPopup.setContent(popup(selected));
        else M.map.closePopup(M.cameraPopup);
      }
    }
    function applyFilters() {
      const query = $('mapQuery').value.trim().toLocaleLowerCase();
      const selected = $('mapHealth').value;
      M.visible = M.all.filter(c => (!query || (c.id + ' ' + (c.address || '')).toLocaleLowerCase().includes(query)) &&
        (selected === 'all' || (selected === 'unlocated' ? !coordinates(c) : groupOf(effectiveState(c)) === selected)));
      renderMarkers(); renderList();
      const located = M.visible.filter(coordinates).length;
      const counts = {healthy: 0, offline: 0, attention: 0, other: 0};
      for (const camera of M.all) {
        const group = groupOf(effectiveState(camera));
        counts[Object.hasOwn(counts, group) ? group : 'other']++;
      }
      $('mapCount').textContent = `${located} на карте · ${M.visible.length - located} без координат · Всего: ${M.all.length} · ✓ ${counts.healthy} · ! ${counts.offline} · ◔ ${counts.attention} · ? ${counts.other}`;
      $('mapFit').disabled = !located || !M.map;
      if (!M.loaded) hint('Список камер ещё не получен. Точки появятся после ответа системы.');
      else if (!M.all.length) hint('В системе пока нет камер. Администратор может добавить камеру и её точку на карте.');
      else if (!M.visible.length) hint('По условиям карты камер нет. Измените поиск или состояние; основной список камер имеет свои фильтры.');
      else if (!located) hint('У выбранных камер нет координат. Они доступны в списке адресов. Администратор задаёт точку установки в карточке камеры.');
      else hint('');
    }
    function update(payload) {
      if (M.destroyed) return;
      if (!Array.isArray(payload?.items) || payload.items.some(c => !c || typeof c.id !== 'string' || !c.id) ||
          new Set(payload.items.map(c => c.id)).size !== payload.items.length || (payload.total !== undefined && Number(payload.total) !== payload.items.length)) {
        setError('Система вернула неполный или некорректный список камер. Карта всей сети не обновлена.'); return;
      }
      M.all = payload.items; M.byId = new Map(M.all.map(c => [c.id, c])); M.loaded = true; M.stale = false; M.error = ''; M.receivedAt = performance.now(); M.lastUpdated = Date.now();
      if (!M.byId.has(M.selected)) M.selected = null;
      $('regionalMapError').hidden = true; $('regionalMapError').textContent = '';
      $('mapCreate').hidden = !canManage() || typeof callbacks.onCreateAt !== 'function';
      $('mapCreate').disabled = !M.map;
      applyFilters(); status();
      M.map?.invalidateSize();
    }
    function setError(message) {
      if (M.destroyed) return;
      M.stale = true; M.error = String(message || 'Не удалось получить камеры всей сети.');
      const error = $('regionalMapError'); error.replaceChildren(text('span', (M.loaded ? 'Данные устарели. ' : '') + M.error)); error.hidden = false;
      if (typeof callbacks.onRefresh === 'function') error.append(button('Повторить', callbacks.onRefresh, 'btn secondary small rm-refresh'));
      picking(false); $('mapCreate').disabled = true; applyFilters(); status();
    }
    listen($('mapTiles'), 'change', toggleTiles);
    listen($('mapRetryTiles'), 'click', toggleTiles);
    listen(window, 'online', () => {
      if (!M.tiles || $('mapRetryTiles').hidden) return;
      if ($('fleetMap').getClientRects().length) toggleTiles();
      else retryOnShow = true;
    });
    listen($('mapFit'), 'click', fitPoints); listen($('mapRegion'), 'click', fitRegion);
    listen($('mapCity'), 'click', () => {M.map?.invalidateSize(); M.map?.setView(CITY_CENTER, 13, {animate: false});});
    listen($('mapExpand'), 'click', () => {const expanded = host.classList.toggle('expanded'); $('mapExpand').setAttribute('aria-pressed', String(expanded)); $('mapExpand').textContent = expanded ? 'Свернуть' : 'Развернуть'; M.map?.invalidateSize();});
    listen($('mapQuery'), 'input', () => {M.listOffset = 0; applyFilters();});
    listen($('mapHealth'), 'change', () => {M.listOffset = 0; applyFilters();});
    listen($('mapCreate'), 'click', () => picking(!M.picking));
    listen($('mapPickCancel'), 'click', () => picking(false));
    listen(document, 'keydown', event => {if (event.key === 'Escape') picking(false);});
    if (window.L) {
      M.map = window.L.map($('fleetMap'), {zoomControl: true, attributionControl: true, fadeAnimation: false, scrollWheelZoom: false, minZoom: 1, maxZoom: 19});
      M.markers = window.L.layerGroup().addTo(M.map);
      M.map.on('moveend', () => requestAnimationFrame(status));
      M.map.on('zoomend', renderMarkers);
      M.map.createPane('ulytauRegion'); M.map.getPane('ulytauRegion').style.zIndex = '350';
      M.map.attributionControl.addAttribution('<a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">Контур © OpenStreetMap contributors</a>');
      window.L.control.scale({imperial: false, position: 'bottomleft'}).addTo(M.map);
      const zoomIn = host.querySelector('.leaflet-control-zoom-in'), zoomOut = host.querySelector('.leaflet-control-zoom-out');
      if (zoomIn) {zoomIn.title = 'Приблизить'; zoomIn.setAttribute('aria-label', 'Приблизить');}
      if (zoomOut) {zoomOut.title = 'Отдалить'; zoomOut.setAttribute('aria-label', 'Отдалить');}
      fitRegion();
      M.map.on('click', event => {
        if (!M.picking || !canManage() || M.stale || typeof callbacks.onCreateAt !== 'function') return;
        const longitude = ((event.latlng.lng + 180) % 360 + 360) % 360 - 180;
        const point = {latitude: Number(event.latlng.lat.toFixed(6)), longitude: Number(longitude.toFixed(6))};
        if (!coordinates(point)) return;
        const cameraId = M.pickCamera;
        picking(false);
        if (cameraId) callbacks.onEdit(cameraId, point);
        else callbacks.onCreateAt(point);
      });
      fetch('/app/maps/ulytau-region.geojson', {signal: abort.signal, credentials: 'same-origin'}).then(response => {
        if (!response.ok) throw new Error('outline'); return response.json();
      }).then(data => {
        if (M.destroyed) return;
        if (data?.type !== 'Feature' || !['Polygon', 'MultiPolygon'].includes(data.geometry?.type)) throw new Error('outline');
        M.outline = window.L.geoJSON(data, {pane: 'ulytauRegion', interactive: false, style: {color: '#e9be6c', opacity: .8, weight: 2, dashArray: '6 6', fillColor: '#e9be6c', fillOpacity: .035}}).addTo(M.map);
      }).catch(error => {if (!M.destroyed && error.name !== 'AbortError') {M.outlineFailed = true; status();}});
    } else {
      $('fleetMap').hidden = true;
      for (const id of ['mapTiles', 'mapRegion', 'mapCity', 'mapExpand']) $(id).disabled = true;
    }
    applyFilters(); status();
    return Object.freeze({
      update, setError, showCamera, fitRegion,
      camera: id => {
        const camera = M.byId.get(id);
        return camera && (M.stale ? {...camera, health: {...camera.health, state: 'unknown'}} : camera);
      },
      invalidateSize: () => {
        M.map?.invalidateSize();
        if (retryOnShow && $('fleetMap').getClientRects().length) {
          retryOnShow = false;
          if ($('mapTiles').checked) toggleTiles();
        }
        // Polling stops on other workspaces. On return, old green/red dots must
        // not look current while the first new API request is in flight.
        if (!M.destroyed && M.loaded && !M.stale && M.receivedAt !== null && performance.now() - M.receivedAt > 30000)
          setError('Ожидаем свежие данные камер. Последнее обновление было более 30 секунд назад.');
      },
      destroy: () => {if (M.destroyed) return; M.destroyed = true; abort.abort(); M.map?.remove(); M.byId.clear(); M.cameraPopup = null; M.all = []; M.visible = []; host.replaceChildren(); host.classList.remove('region-map-ui', 'expanded');}
    });
  }
  window.RegionMapUI = Object.freeze({create});
})();
