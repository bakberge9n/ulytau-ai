/* Administrator contact directory. Contacts are duties, not login accounts. */
(() => {
  'use strict';
  const CHANNELS = {telegram: 'Telegram', whatsapp: 'WhatsApp', gmail: 'Gmail'};
  const TOPICS = {camera_offline: 'Сбой камеры', camera_recovered: 'Восстановление камеры', violations: 'Нарушения Yellow Line', parking: 'События парковки'};
  const ROLES = {operator: 'Оператор', inspector: 'Сотрудник по оформлению штрафов', admin: 'Администратор', technician: 'Техник', other: 'Другая роль'};
  const DELIVERY = {disabled: 'Сотрудник отключён', not_selected: 'Не выбрано', contact_missing: 'Контакт не заполнен', binding_required: 'Нужна привязка Telegram', platform_disabled: 'Платформа выключена', credentials_missing: 'Нужна настройка платформы', ready: 'Настройка готова'};
  const T = {active: false, session: 0, readSequence: 0, readController: null, actionController: null,
    busy: false, loaded: false, revision: null, items: [], total: 0, offset: 0, limit: 12,
    filters: {q: '', role: '', status: 'all'}, selected: null, drafts: new Map(), editorVersion: 0,
    pendingOutcome: false, invites: new Map(), inviteTimer: null, providerStatus: null, managed: false, lock: null};
  const root = () => $('teamView');
  const button = (text, handler, className = 'btn secondary small') => {
    const el = node('button', text, className); el.type = 'button';
    if (handler) el.addEventListener('click', handler); return el;
  };
  const notice = (id, text) => {const el = $(id); if (el) {el.textContent = text; el.hidden = !text;}};
  const validSession = session => session === T.session && state.role === 'admin' && !!state.token;
  function build() {
    root().innerHTML = `
      <section class="team-intro card"><div class="card-body">
        <div class="fleet-toolbar"><div><div class="eyebrow">Ответственные сотрудники</div><h2>Кому сообщить о событии</h2><p class="fleet-help">Одна запись на человека: контакты, платформы и нужные ему уведомления.</p></div><button id="teamAdd" class="btn" type="button">Добавить сотрудника</button></div>
        <p class="team-access-note">Роль в команде описывает обязанности. Она не создаёт учётную запись и не меняет права входа в систему.</p>
        <div id="teamProviderStatus" class="team-provider-strip" aria-live="polite"></div>
        <div class="team-platform-link"><span class="fleet-help">Общие подключения Telegram, WhatsApp и Gmail настраиваются для всей команды.</span><button id="teamOpenPlatforms" class="btn secondary small" type="button">Настройки платформ</button></div>
      </div></section>
      <div id="teamError" class="error-box form-result" role="alert" hidden></div>
      <div id="teamNotice" class="notice form-result" role="status" hidden></div>
      <div class="team-layout">
        <section class="card team-directory" aria-labelledby="teamDirectoryTitle"><div class="card-head"><div><h2 id="teamDirectoryTitle">Сотрудники</h2><p id="teamCount" class="muted small" aria-live="polite">Список ещё не загружен.</p></div><button id="teamRefresh" class="btn secondary small" type="button">Обновить</button></div><div class="card-body">
          <form id="teamFilter" class="team-filter"><div class="team-search"><label for="teamQuery">Имя или контакт</label><input id="teamQuery" maxlength="120" placeholder="Найти сотрудника" autocomplete="off"></div><div><label for="teamRoleFilter">Роль в команде</label><select id="teamRoleFilter"><option value="">Все роли</option></select></div><div><label for="teamStatusFilter">Уведомления</label><select id="teamStatusFilter"><option value="all">Все сотрудники</option><option value="enabled">Включены</option><option value="disabled">Отключены</option></select></div><button class="btn secondary small" type="submit">Найти</button></form>
          <div id="teamList" class="team-list" aria-live="polite"></div><div id="teamPager" class="fleet-pager"></div>
        </div></section>
        <section id="teamEditor" class="card team-editor" aria-labelledby="teamEditorTitle"><div class="card-head"><div><h2 id="teamEditorTitle">Новый сотрудник</h2><p id="teamDraftState" class="team-draft-status" role="status">Заполните имя и контакты.</p></div><button id="teamCloseEditor" class="btn secondary small" type="button">Закрыть</button></div><div id="teamEditorBody" class="card-body"></div></section>
      </div>`;
    $('teamOpenPlatforms').addEventListener('click', () => window.FleetUI.open('settings', false, 'notifications'));
    for (const [value, label] of Object.entries(ROLES)) {const option = node('option', label); option.value = value; $('teamRoleFilter').append(option);}
    $('teamAdd').addEventListener('click', () => openEditor('__new__'));
    $('teamCloseEditor').addEventListener('click', () => {if (T.busy) return; captureDraft(); T.selected = null; renderEditor(); renderList();});
    $('teamRefresh').addEventListener('click', () => loadTeam({explicit: true}));
    $('teamFilter').addEventListener('submit', event => {
      event.preventDefault(); if (T.busy) return;
      T.filters = {q: $('teamQuery').value.trim().toLocaleLowerCase('ru-RU'), role: $('teamRoleFilter').value, status: $('teamStatusFilter').value};
      T.offset = 0; renderList();
    });
    renderEditor();
  }
  const clone = value => JSON.parse(JSON.stringify(value));
  function editable(member) {
    return {name: member?.name || '', role: member?.role || 'operator', enabled: member?.enabled !== false,
      contacts: {gmail: member?.contacts?.gmail || '', whatsapp: member?.contacts?.whatsapp || '', telegram_username: member?.contacts?.telegram_username || ''},
      platforms: Object.keys(CHANNELS).filter(key => member?.platforms?.includes(key)),
      topics: Object.keys(TOPICS).filter(key => (member?.topics || ['camera_offline']).includes(key))};
  }
  function draftFor(id) {
    if (!T.drafts.has(id)) {
      const payload = editable(T.items.find(item => item.id === id));
      T.drafts.set(id, {payload, baseline: JSON.stringify(payload), revision: T.revision, dirty: false});
    }
    return T.drafts.get(id);
  }
  function captureDraft() {
    if (!T.selected || !$('teamMemberForm')) return;
    const draft = draftFor(T.selected);
    draft.payload = {name: $('teamName').value, role: $('teamRole').value, enabled: $('teamEnabled').checked,
      contacts: {gmail: $('teamGmail').value, whatsapp: $('teamWhatsapp').value, telegram_username: $('teamTelegram').value},
      platforms: Object.keys(CHANNELS).filter(key => $('teamPlatform-' + key).checked),
      topics: Object.keys(TOPICS).filter(key => $('teamTopic-' + key).checked)};
    draft.dirty = JSON.stringify(draft.payload) !== draft.baseline;
    $('teamDraftState').textContent = draft.dirty ? 'Есть несохранённые изменения.' : T.selected === '__new__' ? 'Новая запись ещё не сохранена.' : 'Показана сохранённая запись.';
    $('teamDraftState').classList.toggle('dirty', draft.dirty);
    for (const id of ['teamTelegramStart', 'teamTelegramCheck', 'teamTelegramReset', 'teamTelegramResetConfirmButton']) if ($(id)) $(id).disabled = T.busy || draft.dirty || T.pendingOutcome || $(id).dataset.bindingDisabled === 'true';
    if ($('teamTelegramLink')) $('teamTelegramLink').hidden = draft.dirty;
    if ($('teamTelegramCopy')) $('teamTelegramCopy').disabled = T.busy || draft.dirty;
  }
  function setField(parent, label, id, value, options = {}) {
    const wrap = node('div'); const text = node('label', label); text.htmlFor = id;
    const input = node('input'); input.id = id; input.value = value; input.autocomplete = 'off';
    for (const [key, property] of Object.entries(options)) input[key] = property;
    wrap.append(text, input); parent.append(wrap); return input;
  }
  function check(parent, label, id, selected) {
    const wrap = node('label', null, 'check'); const input = node('input'); input.type = 'checkbox'; input.id = id; input.checked = selected;
    wrap.append(input, node('span', label)); parent.append(wrap); return input;
  }
  function renderProviders() {
    const box = $('teamProviderStatus'); box.replaceChildren();
    for (const [channel, label] of Object.entries(CHANNELS)) {
      const data = T.providerStatus, ready = data?.readiness?.[channel]; const card = node('div', null, 'team-provider');
      card.append(node('strong', label));
      let message = 'Не удалось получить настройки платформы.';
      if (data) message = !data[channel + '_enabled'] ? 'Выключена для всей команды.' : !ready?.credentials_present ? 'Включена. Подключение на сервере не завершено.' : 'Включена. Учётные данные заданы на сервере.';
      card.append(node('p', message), node('span', 'Доставка не проверена', 'badge unmonitored')); box.append(card);
    }
  }
  function renderList() {
    if (!$('teamList')) return;
    const {q, role, status} = T.filters;
    const rows = T.items.filter(item => (!role || item.role === role) && (status === 'all' || (status === 'enabled') === item.enabled) &&
      (!q || [item.name, ...Object.values(item.contacts || {}), item.telegram?.legacy_target || ''].join(' ').toLocaleLowerCase('ru-RU').includes(q)))
      .sort((a, b) => a.name.localeCompare(b.name, 'ru-RU') || a.id.localeCompare(b.id));
    if (T.offset >= rows.length && T.offset) T.offset = Math.max(0, Math.floor((rows.length - 1) / T.limit) * T.limit);
    const shown = rows.slice(T.offset, T.offset + T.limit), box = $('teamList'); box.replaceChildren();
    $('teamCount').textContent = T.loaded ? `Всего: ${T.items.length}. По фильтру: ${rows.length}.` : 'Получаем сохранённые контакты…';
    for (const member of shown) {
      const card = node('article', null, 'team-member' + (member.id === T.selected ? ' selected' : '') + (member.enabled ? '' : ' disabled-member')); card.dataset.teamMember = member.id;
      const head = node('div', null, 'team-member-header'), title = node('div'); title.append(node('h3', member.name), node('p', ROLES[member.role] || 'Другая роль', 'team-member-role'));
      head.append(title, node('span', member.enabled ? 'Включён' : 'Отключён', 'badge ' + (member.enabled ? 'healthy' : 'disabled'))); card.append(head);
      const contacts = node('dl', null, 'team-member-contacts');
      for (const [channel, value] of [['gmail', member.contacts?.gmail], ['whatsapp', member.contacts?.whatsapp], ['telegram', member.contacts?.telegram_username || (member.telegram?.status === 'verified' ? 'Личный чат привязан' : member.telegram?.legacy_target)]]) {
        if (!value) continue; const row = node('div'); row.append(node('dt', CHANNELS[channel]), node('dd', value)); contacts.append(row);
      }
      if (contacts.children.length) card.append(contacts); else card.append(node('p', 'Контакты пока не заполнены.', 'fleet-help form-result'));
      const routes = node('div', null, 'team-route-pills');
      for (const channel of member.platforms || []) {
        const delivery = member.delivery?.[channel]; const statusText = DELIVERY[delivery?.status] || 'Состояние не получено';
        routes.append(node('span', CHANNELS[channel] + ' · ' + statusText, 'team-route-pill ' + (delivery?.status === 'ready' ? 'ready' : member.enabled ? 'pending' : '')));
      }
      if (!routes.children.length) routes.append(node('span', 'Платформы не выбраны', 'team-route-pill'));
      card.append(routes, node('p', 'События: ' + (member.topics || []).map(topic => TOPICS[topic] || topic).join(', ') + '.', 'fleet-help'));
      if (member.source === 'legacy') card.append(node('p', 'Ранее настроенный получатель', 'fleet-help'));
      if (T.drafts.get(member.id)?.dirty) card.append(node('p', 'Есть локальный черновик', 'draft-marker'));
      const actions = node('div', null, 'actions'); const edit = button('Редактировать', () => openEditor(member.id)); edit.dataset.teamEdit = member.id;
      const toggle = button(member.enabled ? 'Отключить' : 'Включить', () => toggleMember(member)); toggle.dataset.teamToggle = member.id;
      edit.disabled = T.busy; toggle.disabled = T.busy || T.pendingOutcome || !T.revision; actions.append(edit, toggle); card.append(actions); box.append(card);
    }
    if (!shown.length) {
      const empty = node('div', null, 'fleet-empty'); empty.append(node('strong', T.items.length ? 'Сотрудники не найдены' : 'Команда ещё не добавлена'), node('span', T.items.length ? 'Измените имя, роль или фильтр уведомлений.' : 'Добавьте сотрудника, укажите контакт и выберите платформу. По умолчанию отмечен только сбой камеры.')); box.append(empty);
    }
    const pager = $('teamPager'); pager.replaceChildren(node('p', `${shown.length ? T.offset + 1 : 0}–${T.offset + shown.length} из ${rows.length}`, 'muted small'));
    const controls = node('div', null, 'actions');
    const previous = button('Назад', () => {T.offset = Math.max(0, T.offset - T.limit); renderList();}); previous.dataset.teamPage = 'previous'; previous.disabled = T.busy || T.offset === 0;
    const next = button('Далее', () => {T.offset += T.limit; renderList();}); next.dataset.teamPage = 'next'; next.disabled = T.busy || T.offset + T.limit >= rows.length;
    controls.append(previous, next); pager.append(controls);
  }
  function openEditor(id) {
    if (T.busy || !T.loaded) return; captureDraft(); T.selected = id; T.editorVersion++; draftFor(id); renderEditor(); renderList();
    $('teamEditor').scrollIntoView({block: 'start'}); $('teamName')?.focus({preventScroll: true});
  }
  function renderEditor() {
    if (!$('teamEditorBody')) return;
    clearTimeout(T.inviteTimer); T.inviteTimer = null;
    const box = $('teamEditorBody'); box.replaceChildren();
    $('teamCloseEditor').hidden = !T.selected;
    if (!T.selected) {
      $('teamEditorTitle').textContent = 'Контакты сотрудника'; $('teamDraftState').textContent = ''; $('teamDraftState').classList.remove('dirty');
      const empty = node('div', null, 'team-editor-empty'); empty.append(node('p', 'Выберите сотрудника из списка или добавьте нового.'));
      const add = button('Добавить сотрудника', () => openEditor('__new__'), 'btn secondary form-result'); add.disabled = !T.loaded || T.busy; empty.append(add); box.append(empty); return;
    }
    const id = T.selected, isNew = id === '__new__', draft = draftFor(id), member = T.items.find(item => item.id === id), payload = draft.payload;
    $('teamEditorTitle').textContent = isNew ? 'Новый сотрудник' : 'Настройки сотрудника';
    const form = node('form', null, 'team-form'); form.id = 'teamMemberForm';
    const basic = node('fieldset', null, 'team-form-section'); basic.append(node('legend', '1. Сотрудник'));
    const fields = node('div', null, 'team-form-grid'); setField(fields, 'Имя и фамилия', 'teamName', payload.name, {type: 'text', maxLength: 100, required: true});
    const roleWrap = node('div'); const roleLabel = node('label', 'Роль в команде'); roleLabel.htmlFor = 'teamRole'; const role = node('select'); role.id = 'teamRole';
    for (const [value, label] of Object.entries(ROLES)) {const option = node('option', label); option.value = value; role.append(option);} role.value = payload.role; roleWrap.append(roleLabel, role); fields.append(roleWrap); basic.append(fields);
    const enabled = node('div', null, 'team-enabled form-result'); check(enabled, 'Получать выбранные уведомления', 'teamEnabled', payload.enabled); basic.append(enabled); form.append(basic);
    const contacts = node('fieldset', null, 'team-form-section'); contacts.append(node('legend', '2. Контакты и платформы'), node('p', 'Сообщения направляются во все отмеченные платформы, когда контакт и подключение готовы. Контакт можно сохранить заранее.', 'fleet-help fleet-panel-note'));
    for (const [channel, label] of Object.entries(CHANNELS)) {
      const card = node('div', null, 'team-contact-row'); check(card, 'Уведомлять в ' + label, 'teamPlatform-' + channel, payload.platforms.includes(channel));
      const inputId = {gmail: 'teamGmail', whatsapp: 'teamWhatsapp', telegram: 'teamTelegram'}[channel];
      setField(card, {gmail: 'E-mail', whatsapp: 'Номер телефона', telegram: 'Имя пользователя Telegram'}[channel], inputId, payload.contacts[channel === 'telegram' ? 'telegram_username' : channel],
        {type: channel === 'gmail' ? 'email' : channel === 'whatsapp' ? 'tel' : 'text', maxLength: channel === 'telegram' ? 33 : channel === 'whatsapp' ? 64 : 254, placeholder: {gmail: 'name@example.com', whatsapp: '+7 700 000 00 00', telegram: '@username'}[channel], spellcheck: false});
      if (channel === 'telegram') card.append(node('p', 'Для личных сообщений сотрудник привязывает чат по персональной ссылке. Одного @username недостаточно.', 'field-help'));
      const delivery = member?.delivery?.[channel]; card.append(node('p', delivery ? DELIVERY[delivery.status] || 'Состояние не получено' : 'Состояние появится после сохранения.', 'team-contact-status'));
      if (channel === 'telegram' && !isNew) renderTelegram(card, member, draft);
      contacts.append(card);
    }
    form.append(contacts);
    const topics = node('fieldset', null, 'team-form-section'); topics.append(node('legend', '3. Какие события отправлять')); const topicGrid = node('div', null, 'team-topic-grid');
    for (const [key, label] of Object.entries(TOPICS)) check(topicGrid, label, 'teamTopic-' + key, payload.topics.includes(key)); topics.append(topicGrid); form.append(topics);
    const error = node('p', null, 'error-box'); error.id = 'teamEditorError'; error.hidden = true; error.setAttribute('role', 'alert');
    const result = node('p', null, 'success-box'); result.id = 'teamEditorResult'; result.hidden = true; result.setAttribute('role', 'status'); form.append(error, result);
    const footer = node('div', null, 'team-form-footer');
    if (!isNew) {const remove = button('Удалить сотрудника', () => {$('teamDeleteConfirm').hidden = false;}, 'btn secondary small'); remove.id = 'teamDelete'; footer.append(remove);}
    const actions = node('div', null, 'actions'); const reload = button(isNew ? 'Очистить' : 'Загрузить сохранённое', () => showReloadConfirmation()); reload.id = 'teamReloadMember';
    const save = node('button', isNew ? 'Добавить сотрудника' : 'Сохранить изменения', 'btn'); save.type = 'submit'; save.id = 'teamSave'; save.disabled = !draft.revision || T.pendingOutcome;
    actions.append(reload, save); footer.append(actions); form.append(footer);
    const discard = node('section', null, 'notice'); discard.id = 'teamReloadConfirm'; discard.hidden = true; discard.append(node('p', 'Несохранённые изменения этой записи будут заменены. Остальные черновики останутся.'));
    const discardActions = node('div', null, 'actions form-result'); discardActions.append(button('Заменить черновик', () => reloadEditor()), button('Оставить черновик', () => {discard.hidden = true;})); discard.append(discardActions); form.append(discard);
    if (!isNew) {
      const confirm = node('section', null, 'team-confirm'); confirm.id = 'teamDeleteConfirm'; confirm.hidden = true; confirm.append(node('strong', 'Удалить «' + (member?.name || payload.name) + '»?'), node('p', 'Запись будет удалена из команды. История событий и журнал системы сохранятся.'));
      const confirmActions = node('div', null, 'actions'); const yes = button('Да, удалить', () => deleteMember(id), 'btn danger small'); yes.id = 'teamDeleteConfirmButton'; confirmActions.append(yes, button('Отмена', () => {confirm.hidden = true;})); confirm.append(confirmActions); form.append(confirm);
    }
    form.addEventListener('input', () => {captureDraft(); notice('teamEditorResult', '');});
    form.addEventListener('change', () => {captureDraft(); renderList();});
    form.addEventListener('submit', saveMember); box.append(form); captureDraft();
  }
  function renderTelegram(parent, member, draft) {
    clearTimeout(T.inviteTimer); T.inviteTimer = null;
    const block = node('section', null, 'team-telegram-binding'); block.id = 'teamTelegramBinding'; block.append(node('h4', 'Личный чат Telegram'));
    const telegram = member?.telegram || {}, invite = T.invites.get(member.id), expires = invite?.expires_t || telegram.link_expires_t;
    const expired = !!expires && expires * 1000 <= Date.now(); if (expired) T.invites.delete(member.id);
    const descriptions = {missing: 'Контакт ещё не привязан.', needs_binding: 'Сотруднику нужно открыть персональную ссылку и нажать Start в Telegram.', link_pending: 'Ссылка создана. Ожидается действие сотрудника в Telegram.', verified: 'Личный чат привязан. Это подтверждает адрес получателя; доставка уведомлений ещё не проверялась.', legacy: 'Сохранён прежний маршрут Telegram. Он действует без ручного переноса chat ID.'};
    const status = node('p', expired ? 'Срок персональной ссылки истёк. Для нового подключения создайте другую ссылку.' : descriptions[telegram.status] || 'Состояние привязки не получено.'); status.id = 'teamTelegramStatus'; block.append(status);
    if (telegram.legacy_target) block.append(node('p', 'Прежний получатель: ' + telegram.legacy_target));
    if (invite?.url && !expired) {
      try {
        const url = new URL(invite.url);
        if (url.protocol !== 'https:' || url.hostname !== 't.me') throw new Error('Unsafe invitation URL');
        const link = node('a', invite.url, 'team-invite-link'); link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; link.id = 'teamTelegramLink'; block.append(link);
        block.append(node('p', 'Передайте ссылку только этому сотруднику. Откройте её в его аккаунте Telegram и нажмите Start.'));
        const copy = button('Скопировать ссылку', async () => {try {await navigator.clipboard.writeText(url.href); notice('teamEditorResult', 'Ссылка скопирована. Отправьте её сотруднику самостоятельно.');} catch {notice('teamEditorError', 'Не удалось скопировать автоматически. Выделите и скопируйте ссылку вручную.');}}); copy.id = 'teamTelegramCopy'; block.append(copy);
      } catch {block.append(node('p', 'Сервер вернул неподдерживаемую ссылку. Создайте новую после проверки настроек.'));}
    }
    if (expires) block.append(node('p', 'Действует до: ' + formatDate(expires) + '. После истечения создайте новую ссылку.'));
    const actions = node('div', null, 'actions');
    const start = button(telegram.status === 'verified' ? 'Перепривязать Telegram' : telegram.status === 'link_pending' ? 'Создать новую ссылку' : 'Создать ссылку подключения', () => telegramAction(member.id, 'start')); start.id = 'teamTelegramStart';
    const poll = button('Проверить подключение', () => telegramAction(member.id, 'check')); poll.id = 'teamTelegramCheck';
    const reset = button('Сбросить привязку', () => {$('teamTelegramResetConfirm').hidden = false;}); reset.id = 'teamTelegramReset';
    const eligible = !!member.enabled && member.platforms?.includes('telegram') && !!member.contacts?.telegram_username;
    start.dataset.bindingDisabled = String(!eligible); poll.dataset.bindingDisabled = String(!eligible || expired || !['link_pending', 'verified'].includes(telegram.status));
    start.disabled = draft.dirty || T.pendingOutcome || !eligible; poll.disabled = draft.dirty || T.pendingOutcome || poll.dataset.bindingDisabled === 'true';
    if (!eligible) block.append(node('p', 'Для привязки включите сотрудника, выберите Telegram и сохраните его @username.'));
    reset.dataset.bindingDisabled = String(!telegram.link_expires_t && !['verified', 'legacy'].includes(telegram.status)); reset.disabled = draft.dirty || T.pendingOutcome || reset.dataset.bindingDisabled === 'true';
    actions.append(start, poll, reset); block.append(actions, node('p', 'Сначала сохраните изменения контакта. Бот и общие настройки платформы задаются на сервере; персональная ссылка не отправляет сообщение.'));
    const resetConfirm = node('section', null, 'team-confirm'); resetConfirm.id = 'teamTelegramResetConfirm'; resetConfirm.hidden = true;
    resetConfirm.append(node('strong', 'Отозвать подключение Telegram?'), node('p', 'Привязанный чат, ожидающая ссылка и прежний маршрут Telegram будут сброшены. Для уведомлений сотруднику потребуется новое подключение.'));
    const resetActions = node('div', null, 'actions'); const resetYes = button('Да, сбросить', () => resetTelegram(member.id), 'btn danger small'); resetYes.id = 'teamTelegramResetConfirmButton';
    resetActions.append(resetYes, button('Отмена', () => {resetConfirm.hidden = true;})); resetConfirm.append(resetActions); block.append(resetConfirm); parent.append(block);
    if (expires && !expired) T.inviteTimer = setTimeout(() => {
      if (!T.active || T.selected !== member.id || !$('teamTelegramBinding')) return;
      refreshTelegramBlock();
    }, Math.min(60000, Math.max(1, expires * 1000 - Date.now() + 50)));
  }
  function refreshTelegramBlock() {
    if (!$('teamTelegramBinding') || !T.selected) return;
    captureDraft(); const member = T.items.find(item => item.id === T.selected);
    if (!member) {clearTimeout(T.inviteTimer); $('teamTelegramBinding').replaceChildren(node('p', 'Сотрудник больше не найден на сервере.')); return;}
    const holder = node('div'); renderTelegram(holder, member, draftFor(member.id)); $('teamTelegramBinding').replaceWith(holder.firstChild); captureDraft();
  }
  async function loadTeam({explicit = false, replaceEditor = false} = {}) {
    if (!T.active || state.role !== 'admin' || T.busy) return false;
    captureDraft();
    const replacement = replaceEditor ? {id: T.selected, version: T.editorVersion, payload: JSON.stringify(T.drafts.get(T.selected)?.payload)} : null;
    T.readController?.abort(); const controller = new AbortController(); T.readController = controller;
    const sequence = ++T.readSequence, session = T.session; $('teamRefresh').disabled = true; notice('teamError', '');
    try {
      const [teamResponse, providersResponse] = await Promise.all([request('/api/admin/team', {signal: controller.signal}), request('/api/admin/notifications', {signal: controller.signal})]);
      const [data, providers] = await Promise.all([teamResponse.json(), providersResponse.json()]);
      if (!validSession(session) || !T.active || sequence !== T.readSequence) return false;
      if (!Array.isArray(data.members)) throw new Error('API вернул некорректный список команды.');
      T.items = data.members; T.revision = teamResponse.headers.get('ETag'); T.providerStatus = providers; T.managed = !!data.team_managed; T.loaded = true;
      for (const [id, invite] of T.invites) {
        const member = T.items.find(item => item.id === id);
        if (!member?.enabled || !member.platforms?.includes('telegram') || !member.telegram?.link_expires_t ||
            member.telegram.link_expires_t !== invite.expires_t || member.contacts?.telegram_username !== invite.username || invite.expires_t * 1000 <= Date.now()) T.invites.delete(id);
      }
      if (!T.revision) notice('teamError', 'Сервер не вернул версию настроек. Сохранение выключено.');
      if (explicit && T.pendingOutcome) {T.pendingOutcome = false; notice('teamNotice', 'Список перечитан с сервера. Проверьте результат прерванного действия перед повторным сохранением.');}
      else if (!T.managed && T.items.length) notice('teamNotice', 'Показаны ранее настроенные получатели. Первое сохранение, отключение или удаление в «Команде» перенесёт все прежние маршруты сюда без их объединения.');
      else if (data.legacy_email_enabled) notice('teamNotice', 'Дополнительно включён старый канал e-mail в конфигурации сервера. Проверьте его отдельно, чтобы избежать лишних уведомлений.');
      else if (!T.pendingOutcome && explicit) notice('teamNotice', '');
      if (T.selected) {
        const draft = T.drafts.get(T.selected);
        const canReplace = replacement && replacement.id === T.selected && replacement.version === T.editorVersion && replacement.payload === JSON.stringify(draft?.payload);
        if (canReplace || !draft?.dirty) {
          if (T.selected !== '__new__' && !T.items.some(item => item.id === T.selected)) {
            notice('teamError', 'Эта запись больше не найдена на сервере. Локальный черновик сохранён.');
          } else {T.drafts.delete(T.selected); draftFor(T.selected); renderEditor();}
        }
        if (replacement && !canReplace) notice('teamNotice', 'Список обновлён. Редактор уже изменился, поэтому текущий черновик сохранён.');
        if (T.drafts.get(T.selected)?.dirty) refreshTelegramBlock();
      }
      renderProviders(); renderList(); if (!T.selected) renderEditor();
      if ($('teamSave')) $('teamSave').disabled = !T.drafts.get(T.selected)?.revision || T.pendingOutcome;
      const stamp = new Date().toLocaleTimeString('ru-RU'); $('fleetUpdated').textContent = 'Команда из API · обновлено ' + stamp; $('lastUpdated').textContent = 'Обновлено ' + stamp; setConnection('live', 'API: доступен');
      return true;
    } catch (problem) {
      if (validSession(session) && T.active && sequence === T.readSequence && problem.name !== 'AbortError') {
        notice('teamError', errorText(problem) + ' Сохранённый на экране список может быть устаревшим. Черновики остаются.'); setConnection('error', 'API: ошибка');
      }
      return false;
    } finally {if (validSession(session) && sequence === T.readSequence && $('teamRefresh')) $('teamRefresh').disabled = false;}
  }
  function showReloadConfirmation() {
    captureDraft(); const draft = T.drafts.get(T.selected);
    if (draft?.dirty) $('teamReloadConfirm').hidden = false; else reloadEditor();
  }
  async function reloadEditor() {
    if (T.busy || !T.selected) return;
    if (T.selected === '__new__') {T.drafts.delete('__new__'); draftFor('__new__'); renderEditor(); return;}
    await loadTeam({explicit: true, replaceEditor: true});
  }
  function unlockControls() {
    for (const [control, disabled] of T.lock || []) if (control.isConnected) control.disabled = disabled;
    T.lock = null; T.busy = false; root()?.setAttribute('aria-busy', 'false');
    if ($('teamSave')) $('teamSave').disabled = !T.drafts.get(T.selected)?.revision || T.pendingOutcome;
  }
  async function mutate({path, method = 'POST', payload, revision, apply, success}) {
    if (!T.active || T.busy || T.pendingOutcome || !revision || state.role !== 'admin') return;
    captureDraft(); T.readController?.abort(); T.readSequence++;
    const controller = new AbortController(), session = T.session, token = state.token; T.actionController = controller;
    const valid = () => validSession(session) && T.active && T.actionController === controller && !controller.signal.aborted && state.token === token;
    T.busy = true; root().setAttribute('aria-busy', 'true'); T.lock = Array.from(root().querySelectorAll('input,select,textarea,button')).map(control => [control, control.disabled]); for (const [control] of T.lock) control.disabled = true;
    notice('teamError', ''); notice('teamEditorError', ''); notice('teamEditorResult', '');
    let committed = false;
    try {
      const response = await request(path, {method, headers: {'Content-Type': 'application/json', 'If-Match': revision}, ...(payload === undefined ? {} : {body: JSON.stringify(payload)}), signal: controller.signal, timeoutMs: path.includes('/telegram/') ? 60000 : 15000});
      const data = await response.json(); if (!valid()) return;
      committed = true; const nextRevision = response.headers.get('ETag'); T.revision = nextRevision; apply(data, nextRevision); T.managed = true;
      window.FleetUI.invalidateNotifications(); notice('teamNotice', success || data.message || 'Изменения сохранены. Тестовые сообщения не отправлялись.');
      renderList();
    } catch (problem) {
      if (valid() && problem.name !== 'AbortError') {
        // Binding's explicit 502/503 responses occur before its config write.
        const bindingRejected = path.includes('/telegram/') && [502, 503].includes(problem.status);
        if (!problem.status || (problem.status >= 500 && !bindingRejected)) {
          T.pendingOutcome = true;
          notice('teamNotice', 'Ответ о результате не получен. Изменения могли сохраниться. Нажмите «Обновить» и проверьте запись перед повторным действием.');
        }
        const conflict = problem.status === 412 ? ' Другая сессия изменила настройки. Обновите список и загрузите сохранённую запись перед повтором; черновик остаётся.' : '';
        notice(T.selected ? 'teamEditorError' : 'teamError', errorText(problem) + conflict);
      }
    } finally {
      if (validSession(session) && T.actionController === controller) {T.actionController = null; unlockControls(); renderList();}
      if (committed && validSession(session) && T.active) await loadTeam();
    }
  }
  function acceptMember(member, revision, {replaceDraft = false} = {}) {
    if (!member || typeof member.id !== 'string') throw new Error('API не вернул сохранённую запись. Обновите список перед повтором.');
    const index = T.items.findIndex(item => item.id === member.id); if (index < 0) T.items.push(member); else T.items[index] = member;
    if (replaceDraft || !T.drafts.get(member.id)?.dirty) {const payload = editable(member); T.drafts.set(member.id, {payload, baseline: JSON.stringify(payload), revision, dirty: false});}
    if (T.selected === member.id) renderEditor();
  }
  async function saveMember(event) {
    event.preventDefault(); captureDraft(); const id = T.selected, draft = T.drafts.get(id); if (!draft) return;
    const payload = clone(draft.payload); payload.name = payload.name.trim(); for (const key of Object.keys(payload.contacts)) payload.contacts[key] = payload.contacts[key].trim();
    if (!payload.name) {notice('teamEditorError', 'Укажите имя сотрудника.'); return;}
    if (!payload.topics.length) {notice('teamEditorError', 'Выберите хотя бы один тип события.'); return;}
    const isNew = id === '__new__';
    await mutate({path: '/api/admin/team' + (isNew ? '' : '/' + encodeURIComponent(id)), method: isNew ? 'POST' : 'PUT', payload, revision: draft.revision,
      apply(data, revision) {
        if (!data.member || typeof data.member.id !== 'string') throw new Error('API не вернул сохранённую запись. Обновите список перед повтором.');
        if (isNew) {T.drafts.delete('__new__'); T.selected = data.member.id;} T.invites.delete(data.member.id); acceptMember(data.member, revision, {replaceDraft: true});
      },
      success: 'Сотрудник сохранён. Контакты и выбранные события применяются к новым уведомлениям; отправка здесь не проверялась.'});
  }
  async function toggleMember(member) {
    captureDraft(); if (T.drafts.get(member.id)?.dirty) {openEditor(member.id); notice('teamEditorError', 'Сначала сохраните или загрузите заново черновик этого сотрудника.'); return;}
    const payload = editable(member); payload.enabled = !member.enabled;
    await mutate({path: '/api/admin/team/' + encodeURIComponent(member.id), method: 'PUT', payload, revision: T.revision,
      apply(data, revision) {T.invites.delete(member.id); acceptMember(data.member, revision, {replaceDraft: true});}, success: payload.enabled ? 'Уведомления сотрудника включены. Готовность каждой платформы показана отдельно.' : 'Сотрудник отключён от новых уведомлений. Контакты сохранены.'});
  }
  async function deleteMember(id) {
    await mutate({path: '/api/admin/team/' + encodeURIComponent(id), method: 'DELETE', revision: T.drafts.get(id)?.revision,
      apply() {T.items = T.items.filter(item => item.id !== id); T.drafts.delete(id); T.invites.delete(id); if (T.selected === id) T.selected = null; renderEditor();}, success: 'Запись сотрудника удалена из команды. История событий сохранена.'});
  }
  async function telegramAction(id, action) {
    captureDraft(); const draft = T.drafts.get(id); if (draft?.dirty) {notice('teamEditorError', 'Сначала сохраните изменённые контакты.'); return;}
    await mutate({path: '/api/admin/team/' + encodeURIComponent(id) + '/telegram/' + action, revision: draft?.revision,
      apply(data, revision) {
        if (data.url) T.invites.set(id, {url: data.url, expires_t: data.expires_t, username: data.member?.contacts?.telegram_username || draft.payload.contacts.telegram_username});
        if (data.status === 'verified') T.invites.delete(id);
        if (data.member) acceptMember(data.member, revision, {replaceDraft: true});
        else {if (draft) draft.revision = revision; renderEditor();}
      }, success: action === 'start' ? 'Персональная ссылка создана. Передайте её сотруднику и затем проверьте подключение.' : undefined});
  }
  async function resetTelegram(id) {
    captureDraft(); const draft = T.drafts.get(id); if (draft?.dirty) {notice('teamEditorError', 'Сначала сохраните изменённые контакты.'); return;}
    await mutate({path: '/api/admin/team/' + encodeURIComponent(id) + '/telegram', method: 'DELETE', revision: draft?.revision,
      apply(data, revision) {T.invites.delete(id); acceptMember(data.member, revision, {replaceDraft: true});}, success: 'Привязка Telegram сброшена. Для уведомлений создайте новое подключение сотрудника.'});
  }
  function onLeave() {
    if (!T.active) return; captureDraft(); T.active = false; T.readController?.abort(); T.readController = null; T.readSequence++;
    clearTimeout(T.inviteTimer); T.inviteTimer = null;
    if (T.actionController) {T.actionController.abort(); T.actionController = null; T.pendingOutcome = true; unlockControls(); notice('teamNotice', 'Запрос прерван при переходе. Изменения могли сохраниться. Нажмите «Обновить» и проверьте список перед повторным действием.');}
    if ($('teamRefresh')) $('teamRefresh').disabled = false;
  }
  function onLogout() {
    onLeave(); T.session++; T.readController?.abort(); T.actionController?.abort();
    Object.assign(T, {active: false, loaded: false, revision: null, items: [], selected: null, offset: 0, busy: false,
      filters: {q: '', role: '', status: 'all'}, pendingOutcome: false, providerStatus: null, managed: false, lock: null});
    T.drafts.clear(); T.invites.clear(); root()?.replaceChildren();
  }
  function onActivate() {if (state.role !== 'admin') return; T.active = true; if (!$('teamList')) build(); loadTeam();}
  window.addEventListener('beforeunload', onLeave);
  window.TeamUI = {onActivate, onLeave, onLogout};
})();
