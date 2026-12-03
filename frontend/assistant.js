/* global $, state, node, request, jsonRequest, openCard, downloadBlob */
(() => {
  const toggle = node('button', 'ИИ-помощник', 'btn secondary small');
  toggle.type = 'button';
  toggle.id = 'assistantToggle';
  toggle.setAttribute('aria-controls', 'assistantPanel');
  toggle.setAttribute('aria-expanded', 'false');
  $('logoutButton').after(toggle);

  const panel = node('section', null, 'card assistant-panel');
  panel.id = 'assistantPanel';
  panel.hidden = true;
  panel.setAttribute('aria-labelledby', 'assistantTitle');
  panel.innerHTML = `
    <div class="card-head">
      <h2 id="assistantTitle">Yellow Line AI</h2>
      <div class="actions">
        <button id="assistantNew" class="btn secondary small" type="button">Новый диалог</button>
        <button id="assistantExpand" class="btn secondary small" type="button" aria-pressed="false">Расширить</button>
        <button id="assistantClose" class="btn secondary small" type="button">Закрыть</button>
      </div>
    </div>
    <div class="card-body assistant-body">
      <div id="assistantShortcuts" class="actions" aria-label="Быстрые команды"></div>
      <div id="assistantHistory" role="log" aria-label="Текущий диалог"></div>
      <form id="assistantForm">
        <label for="assistantQuestion">Вопрос или команда</label>
        <div class="assistant-input">
          <textarea id="assistantQuestion" required maxlength="300" rows="2" autocomplete="off" placeholder="Например, покажи нарушения за сегодня"></textarea>
          <button id="assistantSend" class="btn" type="submit">Спросить</button>
          <button id="assistantStop" class="btn secondary" type="button" hidden>Остановить</button>
        </div>
        <label id="assistantModelOption" hidden><input type="checkbox" id="assistantModel"> Разрешить обработку вопросов этого диалога в OpenAI</label>
      </form>
      <p id="assistantStatus" class="muted small" role="status"></p>
      <p id="assistantError" class="error-box" role="alert" hidden></p>
    </div>`;
  document.querySelector('.tabs').after(panel);

  const commands = [
    ['Камеры', 'Покажи камеры'], ['Карта', 'Открой карту'],
    ['Нарушения за сегодня', 'Покажи нарушения за сегодня'], ['PDF за сегодня', 'Сделай PDF за сегодня']
  ];
  const sections = {
    cameras: ['Камеры', 'tab-cameras', 'fleetCameraList'],
    map: ['Карта', 'tab-cameras', 'regionalMapHost'],
    violations: ['Журнал нарушений', 'tab-yellow', 'journalCard'],
    vehicle_search: ['Поиск по номеру', 'tab-yellow', 'plateFilter'],
    reviews: ['Проверка событий', 'tab-cases', 'casesFilter'],
    incidents: ['Сбои камер', 'tab-cameras', 'cameraIncidentsSection'],
    reports: ['Экспорт отчётов', 'tab-yellow', 'exportPdf'],
    timing: ['Время до фиксации', 'tab-settings', 'notificationsOpenTiming'],
    add_camera: ['Управление камерами', 'tab-settings', 'newCamera'],
    streams: ['Открыть трансляции', 'tab-cameras', 'openPhoneCameras'],
    phone_pairing: ['Открыть выдачу QR', 'tab-cameras', 'openPhoneCameras'],
    zones: ['Настроить линии и зоны', 'tab-cameras', 'fleetCameraList'],
    camera_settings: ['Настройки камеры', 'tab-settings', 'cameraEditor'],
    delete_camera: ['Открыть управление камерой', 'tab-settings', 'cameraEditor']
  };
  const health = {healthy: 'работает', offline: 'нет связи', suspect: 'возможен сбой',
    starting: 'запускается', recovering: 'восстанавливается', maintenance: 'обслуживание',
    disabled: 'выключена', unmonitored: 'без мониторинга', unknown: 'статус неизвестен'};
  const statuses = {detected: 'Обнаружено', fixed: 'Зафиксировано', review: 'На проверке',
    cured: 'Устранено', dismissed: 'Отклонено'};
  const date = new Intl.DateTimeFormat('ru-RU', {dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Qyzylorda'});
  let pending = null;
  let dialogue = null;
  let availability = null;
  let overviewRequest = null;

  function action(label, run) {
    const button = node('button', label, 'btn secondary small');
    button.type = 'button';
    button.addEventListener('click', run);
    return button;
  }

  function go(section, {cameraId = '', cameraState = '', reviewMode = '', streamIds = null, plate = '', inactiveOnly = null} = {}) {
    const destination = sections[section];
    if (!destination || $(destination[1]).hidden) return;
    setOpen(false);
    hideOverview();
    $(destination[1]).click();
    if (section === 'map' && cameraId) window.FleetUI?.focusMapCamera(cameraId);
    if ((section === 'cameras' || section === 'zones') && (cameraId || cameraState)) {
      $('cameraQuery').value = cameraId;
      $('cameraHealth').value = cameraState || 'all';
      $('camerasFilter').requestSubmit();
    }
    if (reviewMode) {
      $('caseMode').value = reviewMode;
      $('caseQuery').value = '';
      $('caseCamera').value = '';
      $('caseMode').dispatchEvent(new Event('change'));
    }
    $(destination[2])?.scrollIntoView({block: 'nearest'});
    if (section === 'timing') $('notificationsOpenTiming')?.click();
    if (section === 'add_camera') window.FleetUI?.openCameraSettings();
    if (section === 'reports') $('exportPdf').focus();
    if (section === 'vehicle_search') {
      if (plate) {
        $('filterForm').reset();
        $('plateFilter').value = plate;
        $('filterForm').requestSubmit();
      }
      $('plateFilter').focus();
    }
    if (section === 'streams' || section === 'phone_pairing') window.FleetUI?.openPhoneCameras(cameraId || null, section === 'streams' && !cameraId, streamIds);
    if (section === 'zones' && cameraId) openZones(cameraId);
    if (section === 'camera_settings' && cameraId) window.FleetUI?.openCameraSettings(cameraId);
    if (section === 'delete_camera' && cameraId) window.FleetUI?.prepareCameraDeletion(cameraId, inactiveOnly);
  }

  function openEvent(id) {
    go('violations');
    openCard(id);
  }

  const overviewToggle = action('Обзор', openOverview);
  overviewToggle.setAttribute('aria-expanded', 'false');
  overviewToggle.setAttribute('aria-controls', 'operatorOverview');
  toggle.before(overviewToggle);
  const overview = node('section', null, 'card assistant-panel');
  overview.id = 'operatorOverview';
  overview.hidden = true;
  overview.setAttribute('aria-labelledby', 'overviewTitle');
  const overviewHeader = node('div', null, 'card-head');
  const overviewTitle = node('h2', 'Рабочее место оператора');
  overviewTitle.id = 'overviewTitle';
  const overviewControls = node('div', null, 'actions');
  const overviewClose = action('Закрыть', () => {hideOverview(); overviewToggle.focus();});
  overviewControls.append(action('Обновить', loadOverview), overviewClose);
  overviewHeader.append(overviewTitle, overviewControls);
  const overviewBody = node('div', null, 'card-body assistant-body');
  overviewBody.setAttribute('aria-live', 'polite');
  overview.append(overviewHeader, overviewBody);
  panel.before(overview);

  function openOverview() {
    if (!overview.hidden) {
      hideOverview();
      return;
    }
    setOpen(false);
    overview.hidden = false;
    overviewToggle.setAttribute('aria-expanded', 'true');
    loadOverview();
  }

  function hideOverview() {
    overviewRequest?.abort();
    overviewRequest = null;
    overview.hidden = true;
    overviewToggle.setAttribute('aria-expanded', 'false');
    overviewBody.replaceChildren();
  }

  async function loadOverview() {
    overviewRequest?.abort();
    const controller = new AbortController();
    overviewRequest = controller;
    overviewBody.replaceChildren(node('p', 'Получаем данные камер и журнала…'));
    try {
      const data = await jsonRequest('/api/operator-overview', {signal: controller.signal});
      if (overviewRequest !== controller) return;
      const metrics = node('div', null, 'overview-metrics');
      const links = [
        ['Камер в системе', data.cameras, 'cameras'], ['Работают', data.online, 'cameras'],
        ['Нет связи', data.offline, 'cameras', {cameraState: 'offline'}],
        ['Отключены в настройках', data.disabled, 'cameras', {cameraState: 'disabled'}],
        ['Анализируют видео', data.analyzing, 'cameras'],
        ['Подтверждено сотрудником', data.confirmed, 'reviews', {reviewMode: 'confirmed'}],
        ['Ожидают проверки', data.pending, 'reviews', {reviewMode: 'pending'}]
      ];
      for (const [label, value, target, filters] of links) {
        metrics.append(action(`${value} · ${label}`, () => go(target, filters)));
      }
      const shortcuts = node('div', null, 'actions');
      for (const [label, target] of [['Карта', 'map'], ['Нарушения', 'violations'], ['Отчёты', 'reports']]) {
        shortcuts.append(action(label, () => go(target)));
      }
      overviewBody.replaceChildren(metrics, shortcuts, node('h3', 'Последние события'));
      for (const event of data.latest) {
        overviewBody.append(action(`№${event.id} · ${statuses[event.status] || 'Статус неизвестен'} · ${event.camera_id || 'Камера неизвестна'}`,
          () => openEvent(event.id)));
      }
      if (!data.latest.length) overviewBody.append(node('p', 'В журнале пока нет событий.', 'muted small'));
    } catch (error) {
      if (overviewRequest === controller && error.name !== 'AbortError') {
        overviewBody.replaceChildren(node('p', error.message, 'error-box'));
      }
    }
  }

  function showError(message) {
    $('assistantError').textContent = message;
    $('assistantError').hidden = !message;
  }

  async function savePdf(pdf, button) {
    button.disabled = true;
    showError('');
    try {
      const filters = new URLSearchParams();
      for (const key of ['from_t', 'to_t', 'camera_id', 'status', 'confirmed_only', 'operator_scope']) {
        if (pdf[key] !== null && pdf[key] !== undefined && pdf[key] !== '') filters.set(key, pdf[key]);
      }
      for (const cameraId of pdf.camera_ids || []) filters.append('camera_ids', cameraId);
      const card = Number.isSafeInteger(pdf.event_id) && pdf.event_id > 0;
      const kind = pdf.kind === 'incidents' ? 'camera-incidents' : pdf.kind === 'parkings' ? 'parkings' : 'violations';
      const path = card ? `/api/violations/${pdf.event_id}/card.pdf` : `/api/reports/${kind}.pdf?` + filters;
      const session = state.sessionId;
      const response = await request(path);
      const blob = await response.blob();
      if (session !== state.sessionId) return;
      if (blob.type !== 'application/pdf' || !blob.size) throw new Error('Сервер не вернул PDF.');
      downloadBlob(blob, card ? `violation-${pdf.event_id}.pdf` : kind + '.pdf');
    } catch (error) {
      if (error.name !== 'AbortError' && state.token) showError(error.message);
    } finally {
      button.disabled = false;
    }
  }

  function renderStep(turn, data) {
    turn.append(node('p', data.message));
    if (data.search_scope && data.search_scope.kind !== 'plate_search') {
      const scope = data.search_scope;
      const cameras = scope.camera_ids?.join(', ') || scope.camera_id || 'Все камеры';
      turn.append(node('p', cameras, 'muted small'));
    }
    if (data.section && sections[data.section] && (!data.camera_ids?.length || data.stream_ids)) {
      turn.append(action(sections[data.section][0], () => go(data.section, {
        cameraId: data.camera_id, cameraState: data.all_cameras ? 'all' : '', streamIds: data.stream_ids, plate: data.plate_query
      })));
    }
    for (const event of data.events || []) {
      const time = Number.isFinite(event.detected_t) ? ' · ' + date.format(event.detected_t * 1000) : '';
      const plate = event.plate ? ' · ' + event.plate + (event.plate_valid === 1 ? '' : ' (OCR, требует проверки)') : '';
      turn.append(action(`№${event.id}${plate} · ${statuses[event.status] || 'Статус неизвестен'} · ${event.camera_id || 'Камера неизвестна'}${time}`,
        () => openEvent(event.id)));
    }
    for (const camera of data.cameras || []) {
      const label = [camera.id, camera.address, health[camera.state] || 'статус неизвестен'].filter(Boolean).join(' · ');
      turn.append(action(data.inactive_only ? 'Проверить удаление · ' + label : label,
        () => go(data.choice_section || 'cameras', {cameraId: camera.id, inactiveOnly: data.inactive_only})));
      const analysis = {active: 'ИИ анализирует видео', disabled: 'ИИ выключен',
        waiting: 'ИИ ждёт кадры', error: 'Анализ сейчас недоступен'}[camera.analysis];
      const details = [camera.reason,
        Number.isInteger(camera.outages) ? 'Сбоев за период: ' + camera.outages : '',
        Number.isFinite(camera.outage_t) ? 'Сбой с ' + date.format(camera.outage_t * 1000) : '',
        data.show_last_online ? (Number.isFinite(camera.last_online_t)
          ? 'Последняя связь ' + date.format(camera.last_online_t * 1000)
          : 'Время последней связи неизвестно') : '',
        Number.isFinite(camera.last_frame_t) ? 'Последний кадр ' + date.format(camera.last_frame_t * 1000) : '',
        Number.isFinite(camera.last_analysis_t) ? 'Последний анализ ' + date.format(camera.last_analysis_t * 1000) : '',
        analysis].filter(Boolean);
      if (details.length) turn.append(node('p', details.join(' · '), 'muted small'));
      if (camera.on_map) turn.append(action(`На карте · ${camera.id}`, () => go('map', {cameraId: camera.id})));
    }
    if (data.more) turn.append(node('p', 'Показаны первые 8 результатов. Для уточнения добавьте период или ID камеры.', 'muted small'));
    if (data.report_manifest) {
      const manifest = data.report_manifest;
      turn.append(node('p', `${manifest.title} · Камер ${manifest.camera_count} · Событий ${manifest.event_count}`, 'muted small'));
      const cameras = node('ul');
      for (const camera of manifest.cameras) {
        cameras.append(node('li', `${camera.id} · ${camera.name} · Событий ${camera.event_count}`, 'small'));
      }
      if (cameras.childElementCount) turn.append(cameras);
    }
    if (data.pdf) {
      const pdf = data.pdf;
      if (!pdf.event_id) {
        const format = value => value !== null ? date.format(value * 1000) : '';
        const period = pdf.from_t === null ? 'За весь период' : `${format(pdf.from_t)} — ${format(pdf.to_t)} UTC+5`;
        const confirmation = pdf.confirmed_only ? 'Подтверждено сотрудником' : '';
        const cameras = pdf.camera_ids?.join(', ') || pdf.camera_id || 'Все камеры';
        turn.append(node('p', [period, cameras, statuses[pdf.status], confirmation].filter(Boolean).join(' · '), 'muted small'));
      }
      if (!data.share_only) {
        const button = action(pdf.kind === 'incidents' ? 'Скачать PDF о сбоях' : 'Скачать PDF', () => savePdf(pdf, button));
        turn.append(button);
      }
      if ((pdf.event_id || pdf.kind && pdf.kind !== 'parkings') && ['operator', 'admin'].includes(state.role)) {
        turn.append(action('Подготовить отправку PDF в Telegram', () => window.AssistantTelegram.open(pdf)));
      }
    }
  }

  function renderResult(question, data) {
    const turn = node('article', null, 'assistant-turn');
    turn.append(node('h3', question));
    for (const step of data.steps || [data]) renderStep(turn, step);
    if (data.notice) turn.append(node('p', data.notice, 'muted small'));
    if (data.feedback_receipt) turn.append(feedbackControl(data.feedback_receipt));
    const history = $('assistantHistory');
    if (history.childElementCount >= 12) history.firstElementChild.remove();
    history.append(turn);
    history.scrollTop = history.scrollHeight;
  }

  function feedbackControl(receipt) {
    const panel = node('details'); panel.append(node('summary', 'Оценить ответ'));
    const buttons = node('div', null, 'actions'), status = node('p', null, 'muted small');
    status.setAttribute('role', 'status');
    for (const [rating, label] of [['helpful','Помогло'], ['unhelpful','Не помогло'],
      ['incorrect_data','Неверные данные'], ['action_missing','Не выполнил действие']]) {
      buttons.append(action(label, async () => {
        for (const button of buttons.children) button.disabled = true;
        try {
          await request('/api/assistant/feedback', {method:'POST', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({receipt,rating})});
          buttons.hidden = true; status.textContent = 'Оценка сохранена.';
        } catch (problem) {
          status.textContent = problem.message;
          for (const button of buttons.children) button.disabled = false;
        }
      }));
    }
    panel.append(buttons,status); return panel;
  }

  async function ask(question, quick = false) {
    if (pending || !state.token) return;
    const controller = new AbortController();
    pending = controller;
    showError('');
    $('assistantStatus').textContent = 'Выполняется запрос…';
    $('assistantSend').disabled = true;
    $('assistantStop').hidden = false;
    const useModel = !quick && !$('assistantModelOption').hidden && $('assistantModel').checked;
    try {
      const data = await jsonRequest('/api/assistant', {method: 'POST', signal: controller.signal, timeoutMs: 45000,
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question, use_model: useModel, dialogue})});
      if (pending !== controller) return;
      dialogue = data.dialogue || null;
      renderResult(question, data);
      $('assistantQuestion').value = '';
      if (data.auto_open) go(data.section, {cameraId: data.camera_id, streamIds: data.stream_ids, plate: data.plate_query});
    } catch (error) {
      if (pending === controller && error.name !== 'AbortError') showError(error.message);
    } finally {
      if (pending === controller) {
        pending = null;
        $('assistantStatus').textContent = '';
        $('assistantSend').disabled = false;
        $('assistantStop').hidden = true;
      }
    }
  }

  function setOpen(open) {
    panel.hidden = !open;
    toggle.setAttribute('aria-expanded', String(open));
    if (!open) return;
    hideOverview();
    $('assistantQuestion').focus();
    if (availability) return;
    const controller = new AbortController();
    availability = controller;
    jsonRequest('/api/assistant', {signal: controller.signal}).then(data => {
      if (availability === controller) {
        $('assistantModelOption').hidden = !(data.cloud_opt_in_available ?? (data.model_available && !data.local_model));
      }
    }).catch(() => {
      if (availability === controller) availability = null;
    });
  }

  for (const [label, question] of commands) $('assistantShortcuts').append(action(label, () => ask(question, true)));
  toggle.addEventListener('click', () => setOpen(panel.hidden));
  $('assistantClose').addEventListener('click', () => {setOpen(false); toggle.focus();});
  $('assistantExpand').addEventListener('click', event => {
    const expanded = panel.classList.toggle('assistant-expanded');
    event.currentTarget.setAttribute('aria-pressed', String(expanded));
    event.currentTarget.textContent = expanded ? 'Свернуть' : 'Расширить';
  });
  panel.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      event.stopPropagation();
      setOpen(false);
      toggle.focus();
    }
  });
  $('assistantNew').addEventListener('click', () => {
    clearDialogue();
    $('assistantQuestion').focus();
  });
  $('assistantForm').addEventListener('submit', event => {
    event.preventDefault();
    const question = $('assistantQuestion').value.trim();
    if (question) ask(question);
  });
  $('assistantQuestion').addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      $('assistantForm').requestSubmit();
    }
  });
  $('assistantStop').addEventListener('click', () => pending?.abort());
  function clearDialogue() {
    if (dialogue && state.token) {
      request('/api/assistant/dialogue/' + encodeURIComponent(dialogue), {method: 'DELETE'}).catch(() => {});
    }
    dialogue = null;
    pending?.abort();
    pending = null;
    $('assistantForm').reset();
    $('assistantHistory').replaceChildren();
    $('assistantSend').disabled = false;
    $('assistantStop').hidden = true;
    $('assistantStatus').textContent = '';
    showError('');
  }
  window.OperatorAssistant = {reset() {
    window.AssistantTelegram.reset();
    clearDialogue();
    availability?.abort();
    availability = null;
    setOpen(false);
    hideOverview();
    $('assistantModelOption').hidden = true;
  }};
})();
