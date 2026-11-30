/* Personal workspaces and administrator account directory. No credential persistence. */
(() => {
  'use strict';
  const ROLES = {operator: 'Оператор', inspector: 'Сотрудник по оформлению штрафов', admin: 'Администратор'};
  const DUTIES = {
    operator: 'Журналы событий, поиск по номеру, аналитика и проверка неоднозначных наблюдений. Получатели внешних уведомлений выбираются в разделе «Команда».',
    inspector: 'Проверка неустранённых нарушений и кадров по всем камерам. Решение принимает сотрудник; проверка карточки не означает автоматическое назначение штрафа.',
    admin: 'Камеры и зоны, пороги обнаружения, время на устранение, доступ пользователей и получатели уведомлений.'
  };
  const A = {active: false, session: 0, readSeq: 0, readController: null, actionController: null, busy: false,
    loaded: false, revision: null, items: [], selected: null, drafts: new Map(), editorVersion: 0,
    pendingOutcome: false, filters: {q: '', role: '', enabled: 'all'}, page: 0, limit: 10, maxUsers: 500};
  const P = {version: 0, controller: null, busy: false, me: null, revision: null};
  const root = () => $('usersView');
  const clone = value => JSON.parse(JSON.stringify(value));
  const valid = session => session === A.session && state.role === 'admin' && !!state.token;
  const notice = (id, text) => {const el = $(id); if (el) {el.textContent = text; el.hidden = !text;}};
  const button = (text, handler, style = 'btn secondary small') => {const el = node('button', text, style); el.type = 'button'; if (handler) el.addEventListener('click', handler); return el;};
  function field(parent, label, id, value = '', properties = {}) {
    const wrap = node('div'), caption = node('label', label), input = node('input'); caption.htmlFor = id; input.id = id;
    input.autocomplete = 'off'; input.value = value; for (const [key, property] of Object.entries(properties)) input[key] = property;
    wrap.append(caption, input); parent.append(wrap); return input;
  }
  function clearSecrets(scope = document) {for (const input of scope.querySelectorAll('[data-account-secret]')) input.value = '';}
  const editable = item => ({username: item?.username || '', display_name: item?.display_name || '', role: item?.role || 'operator', enabled: item?.enabled !== false});
  function makeDraft(item) {const payload = editable(item); return {payload, baseline: JSON.stringify(payload), id: item?.id || null, version: item?.version || null, revision: A.revision, dirty: false};}
  function draftFor(key) {if (!A.drafts.has(key)) A.drafts.set(key, makeDraft(A.items.find(item => item.username === key))); return A.drafts.get(key);}
  function captureDraft() {
    if (!A.selected || !$('accountForm')) return;
    const draft = draftFor(A.selected);
    draft.payload = {username: $('accountUsername').value, display_name: $('accountName').value, role: $('accountRole').value, enabled: $('accountEnabled').checked};
    draft.dirty = JSON.stringify(draft.payload) !== draft.baseline;
    $('accountDraftState').textContent = draft.dirty ? 'Есть несохранённые изменения.' : A.selected === '__new__' ? 'Новая учётная запись.' : 'Сохранённые данные пользователя.';
    $('accountDraftState').classList.toggle('dirty', draft.dirty);
    $('accountRoleGuide').textContent = DUTIES[draft.payload.role];
    if ($('accountResetSubmit')) $('accountResetSubmit').disabled = A.busy || A.pendingOutcome || draft.dirty;
    if ($('accountDeleteStart')) $('accountDeleteStart').disabled = A.busy || A.pendingOutcome || draft.dirty;
  }
  function build() {
    if (!root()) return;
    root().innerHTML = `
      <section class="card accounts-intro"><div class="card-body">
        <div class="accounts-intro-head"><div><div class="eyebrow">Доступ к системе</div><h2>Пользователи и роли</h2><p class="muted small">Создайте личный вход каждому сотруднику. Операторов, администраторов и сотрудников по оформлению штрафов может быть несколько. Камеры и карта доступны всем.</p></div><button id="accountsAdd" class="btn" type="button">Добавить пользователя</button></div>
        <div class="accounts-team-link"><p class="muted small">Уведомления на телефон, в Telegram или по почте настраиваются отдельно для человека в разделе «Команда».</p><button id="accountsOpenTeam" class="btn secondary small" type="button">Контакты и уведомления</button></div>
      </div></section>
      <div id="accountsError" class="error-box form-result" role="alert" hidden></div>
      <div id="accountsNotice" class="notice form-result" role="status" hidden></div>
      <div class="accounts-layout">
        <section class="card accounts-directory" aria-labelledby="accountsDirectoryTitle"><div class="card-head"><div><h2 id="accountsDirectoryTitle">Личные учётные записи</h2><p id="accountsCount" class="muted small" aria-live="polite">Получаем пользователей…</p></div><button id="accountsRefresh" class="btn secondary small" type="button">Обновить</button></div><div class="card-body">
          <form id="accountsFilter" class="accounts-filter"><div class="account-search"><label for="accountsQuery">Имя или логин</label><input id="accountsQuery" maxlength="100" placeholder="Найти пользователя" autocomplete="off"></div><div><label for="accountsRoleFilter">Роль</label><select id="accountsRoleFilter"><option value="">Все роли</option></select></div><div><label for="accountsStatusFilter">Доступ</label><select id="accountsStatusFilter"><option value="all">Все пользователи</option><option value="enabled">Разрешён</option><option value="disabled">Отключён</option></select></div><button class="btn secondary small" type="submit">Найти</button></form>
          <div id="accountsList" class="accounts-list" aria-live="polite"></div><div id="accountsPager" class="fleet-pager"></div>
        </div></section>
        <section id="accountsEditor" class="card accounts-editor" aria-labelledby="accountEditorTitle"><div class="card-head"><div><h2 id="accountEditorTitle">Данные пользователя</h2><p id="accountDraftState" class="account-draft-status" role="status"></p></div><button id="accountClose" class="btn secondary small" type="button">Закрыть</button></div><div id="accountsEditorBody" class="card-body"></div></section>
      </div>`;
    $('accountsAdd').addEventListener('click', () => openEditor('__new__'));
    $('accountsOpenTeam').addEventListener('click', () => window.FleetUI?.open('team'));
    $('accountsRefresh').addEventListener('click', () => loadDirectory(true));
    $('accountClose').addEventListener('click', () => {if (A.busy) return; captureDraft(); clearSecrets(root()); A.selected = null; A.editorVersion++; renderEditor(); renderList();});
    for (const [value, label] of Object.entries(ROLES)) {const option = node('option', label); option.value = value; $('accountsRoleFilter').append(option);}
    $('accountsFilter').addEventListener('submit', event => {event.preventDefault(); if (A.busy) return;
      A.filters = {q: $('accountsQuery').value.trim().toLocaleLowerCase('ru-RU'), role: $('accountsRoleFilter').value, enabled: $('accountsStatusFilter').value}; A.page = 0; renderList();});
    renderEditor(); renderList();
  }
  function renderList() {
    if (!$('accountsList')) return;
    const {q, role, enabled} = A.filters;
    const matches = A.items.filter(item => (!role || item.role === role) && (enabled === 'all' || (enabled === 'enabled') === item.enabled)
      && (!q || (item.username + ' ' + item.display_name).toLocaleLowerCase('ru-RU').includes(q)))
      .sort((a, b) => a.display_name.localeCompare(b.display_name, 'ru-RU') || a.username.localeCompare(b.username));
    A.page = Math.min(A.page, Math.max(0, Math.ceil(matches.length / A.limit) - 1));
    const list = $('accountsList'); list.replaceChildren();
    $('accountsCount').textContent = A.loaded ? `Всего: ${A.items.length} из ${A.maxUsers}. По фильтру: ${matches.length}.` : 'Получаем пользователей…';
    for (const item of matches.slice(A.page * A.limit, (A.page + 1) * A.limit)) {
      const card = node('article', null, 'account-person' + (A.selected === item.username ? ' selected' : '') + (item.enabled ? '' : ' disabled-person')); card.dataset.accountUser = item.username;
      const head = node('div', null, 'account-person-head'), title = node('div'); title.append(node('h3', item.display_name), node('p', item.username, 'account-login'), node('p', ROLES[item.role], 'account-person-role'));
      head.append(title, node('span', item.enabled ? 'Доступ разрешён' : 'Вход отключён', 'badge ' + (item.enabled ? 'healthy' : 'disabled'))); card.append(head);
      card.append(node('p', 'Камеры и карта · ' + (item.role === 'admin' ? 'настройка и управление' : 'просмотр'), 'account-person-meta'));
      const actions = node('div', null, 'account-person-actions'); actions.append(node('span', item.username === state.username ? 'Вы вошли под этой записью' : '', 'muted small'));
      const edit = button('Редактировать', () => openEditor(item.username)); edit.dataset.editAccount = item.username; edit.disabled = A.busy; actions.append(edit); card.append(actions); list.append(card);
    }
    if (!matches.length) list.append(node('p', A.loaded ? 'Пользователей с такими условиями нет.' : 'Список ещё не получен.', 'accounts-empty'));
    const pager = $('accountsPager'); pager.replaceChildren();
    if (matches.length > A.limit) {pager.append(node('p', `Страница ${A.page + 1} из ${Math.ceil(matches.length / A.limit)}`, 'muted small')); const actions = node('div', null, 'actions');
      for (const [label, delta] of [['Назад', -1], ['Далее', 1]]) {const control = button(label, () => {A.page += delta; renderList();}); control.disabled = A.busy || (delta < 0 ? !A.page : (A.page + 1) * A.limit >= matches.length); actions.append(control);} pager.append(actions);}
    $('accountsAdd').disabled = A.busy || A.pendingOutcome || !A.loaded || A.items.length >= A.maxUsers;
  }
  function openEditor(key) {
    if (A.busy || !A.loaded) return;
    captureDraft(); clearSecrets(root()); A.selected = key; A.editorVersion++;
    draftFor(key); notice('accountsError', ''); renderEditor(); renderList();
    if (matchMedia('(max-width:780px)').matches) $('accountsEditor').scrollIntoView({behavior: 'smooth', block: 'start'});
  }
  function secretField(parent, label, id) {const input = field(parent, label, id, '', {type: 'password', required: true, minLength: 10, maxLength: 1024, autocomplete: 'new-password'}); input.dataset.accountSecret = 'true'; return input;}
  function renderEditor() {
    if (!$('accountsEditorBody')) return;
    const body = $('accountsEditorBody'); clearSecrets(body); body.replaceChildren();
    $('accountClose').hidden = !A.selected;
    if (!A.selected) {$('accountEditorTitle').textContent = 'Данные пользователя'; $('accountDraftState').textContent = ''; body.append(node('p', 'Выберите пользователя слева или добавьте нового. Права определяются ролью, а не названием логина.', 'accounts-empty')); return;}
    const isNew = A.selected === '__new__', draft = draftFor(A.selected), data = draft.payload, isSelf = data.username === state.username;
    $('accountEditorTitle').textContent = isNew ? 'Новый пользователь' : data.display_name || data.username;
    const form = node('form', null, 'account-form'); form.id = 'accountForm'; form.autocomplete = 'off'; const fields = node('div', null, 'account-fields');
    const login = field(fields, 'Личный логин', 'accountUsername', data.username, {required: true, minLength: 3, maxLength: 64, readOnly: !isNew, pattern: '[a-z][a-z0-9_.-]{2,63}', spellcheck: false});
    login.parentElement.append(node('p', isNew ? 'От 3 до 64 символов: строчная латинская буква в начале, затем буквы, цифры, точка, дефис или подчёркивание.' : 'Логин закреплён за этой учётной записью.', 'account-password-hint'));
    field(fields, 'Имя сотрудника', 'accountName', data.display_name, {required: true, maxLength: 100});
    const roleWrap = node('div', null, 'wide'), label = node('label', 'Роль в системе'); label.htmlFor = 'accountRole'; const select = node('select'); select.id = 'accountRole';
    for (const [key, text] of Object.entries(ROLES)) {const option = node('option', text); option.value = key; select.append(option);} select.value = data.role; select.disabled = isSelf; roleWrap.append(label, select); fields.append(roleWrap);
    const guide = node('p', DUTIES[data.role], 'account-role-guide'); guide.id = 'accountRoleGuide';
    const enabled = node('label', null, 'account-checkbox'), check = node('input'); check.type = 'checkbox'; check.id = 'accountEnabled'; check.checked = data.enabled; check.disabled = isSelf;
    enabled.append(check, node('span', 'Разрешить вход в систему. Отключение завершит активные сеансы этого пользователя.'));
    form.append(fields, guide, enabled);
    if (isSelf) form.append(node('p', 'Вы можете изменить своё имя. Роль и доступ к собственной записи защищены от случайной блокировки.', 'muted small'));
    if (isNew) {secretField(form, 'Начальный пароль', 'accountPassword'); secretField(form, 'Повторите пароль', 'accountPasswordRepeat'); form.append(node('p', 'Не менее 10 символов. Передайте пароль сотруднику лично; после входа он сможет изменить его в профиле.', 'account-password-hint'));}
    const actions = node('div', null, 'actions'), save = node('button', isNew ? 'Создать пользователя' : 'Сохранить изменения', 'btn'); save.id = 'accountSave'; save.type = 'submit'; actions.append(save);
    if (!isNew) actions.append(button('Загрузить сохранённое', reloadSaved)); form.append(actions); form.addEventListener('input', captureDraft); form.addEventListener('change', captureDraft);
    form.addEventListener('submit', event => {event.preventDefault(); mutate(isNew ? 'create' : 'update');}); body.append(form);
    const revisionNote = node('p', null, 'account-revision-note'); revisionNote.id = 'accountRevisionNote'; body.append(revisionNote);
    if (!isNew && !isSelf) {
      const reset = node('form', null, 'account-secret-panel'); reset.id = 'accountResetForm'; reset.append(node('h3', 'Сброс пароля'), node('p', 'Новый пароль завершит все сеансы этого пользователя. Имя и роль останутся прежними.'));
      secretField(reset, 'Новый пароль', 'accountResetPassword'); secretField(reset, 'Повторите новый пароль', 'accountResetRepeat'); const resetSubmit = node('button', 'Установить новый пароль', 'btn secondary'); resetSubmit.type = 'submit'; resetSubmit.id = 'accountResetSubmit'; reset.append(resetSubmit);
      reset.addEventListener('submit', event => {event.preventDefault(); mutate('password');}); body.append(reset);
      const removal = node('section', null, 'account-secret-panel'); removal.append(node('h3', 'Удаление доступа'), node('p', 'История действий и материалов сохранится. Для временной приостановки снимите флажок «Разрешить вход».'));
      const start = button('Удалить учётную запись', () => {$('accountDeleteConfirm').hidden = false; $('accountDeleteName').focus();}, 'btn secondary danger'); start.id = 'accountDeleteStart'; removal.append(start);
      const confirm = node('form', null, 'account-delete-confirm'); confirm.id = 'accountDeleteConfirm'; confirm.hidden = true;
      confirm.append(node('p', `Для удаления введите логин: ${data.username}. Повторно использовать удалённый логин нельзя.`)); field(confirm, 'Подтвердите логин', 'accountDeleteName', '', {required: true, autocomplete: 'off', spellcheck: false});
      const remove = node('button', 'Удалить доступ окончательно', 'btn secondary danger'); remove.type = 'submit'; remove.id = 'accountDeleteSubmit'; confirm.append(remove, button('Отмена', () => {confirm.hidden = true; $('accountDeleteName').value = '';}));
      confirm.addEventListener('submit', event => {event.preventDefault(); mutate('delete');}); removal.append(confirm); body.append(removal);
    } else if (isSelf) body.append(button('Изменить свой пароль', openProfile));
    captureDraft(); setBusy();
  }
  function setBusy() {
    if (!root()) return;
    for (const input of root().querySelectorAll('input,select,button')) input.disabled = A.busy;
    if ($('accountRole') && A.selected === state.username) {$('accountRole').disabled = true; $('accountEnabled').disabled = true;}
    const blocked = A.pendingOutcome || !A.loaded;
    for (const id of ['accountSave', 'accountResetSubmit', 'accountDeleteStart', 'accountDeleteSubmit']) if ($(id)) $(id).disabled = A.busy || blocked;
    if ($('accountResetSubmit') && draftFor(A.selected).dirty) $('accountResetSubmit').disabled = true;
    if ($('accountDeleteStart') && draftFor(A.selected).dirty) $('accountDeleteStart').disabled = true;
    if ($('accountsAdd')) $('accountsAdd').disabled = A.busy || blocked || A.items.length >= A.maxUsers;
    if ($('accountRevisionNote')) $('accountRevisionNote').textContent = A.pendingOutcome ? 'Результат операции не подтверждён. Обновите список и проверьте сохранённую запись перед повторением.'
      : A.selected && draftFor(A.selected).revision !== A.revision ? 'Настройки на сервере изменились. Загрузите сохранённую запись перед следующим изменением.' : '';
  }
  async function loadDirectory(explicit = false) {
    if (!A.active || !state.token || state.role !== 'admin' || A.busy) return false;
    captureDraft(); const session = A.session, sequence = ++A.readSeq; A.readController?.abort(); const controller = new AbortController(); A.readController = controller;
    if (explicit) {notice('accountsError', ''); clearSecrets(root());}
    try {
      const response = await request('/api/admin/users', {signal: controller.signal}), data = await response.json();
      if (!valid(session) || !A.active || sequence !== A.readSeq) return false;
      if (!Array.isArray(data.users) || !response.headers.get('ETag')) throw new Error('Не удалось получить список пользователей с версией настроек.');
      A.items = data.users; A.revision = response.headers.get('ETag'); A.maxUsers = data.max_users || 500; A.loaded = true;
      // A create draft has no existing record to overwrite. Refreshing its CAS
      // token is safe; duplicate usernames are still rejected by the server.
      if (explicit && A.drafts.has('__new__')) A.drafts.get('__new__').revision = A.revision;
      if (A.pendingOutcome && explicit) {A.pendingOutcome = false; notice('accountsNotice', 'Список обновлён. Проверьте состояние пользователя. Пароль не отображается: если его сброс не подтверждён, установите новый после загрузки сохранённых данных.');}
      renderList(); setBusy(); return true;
    } catch (problem) {if (valid(session) && sequence === A.readSeq && problem.name !== 'AbortError') notice('accountsError', errorText(problem) + (A.loaded ? ' Показан ранее загруженный список.' : '')); return false;}
    finally {if (sequence === A.readSeq) A.readController = null;}
  }
  async function reloadSaved() {
    if (!A.selected || A.selected === '__new__' || A.busy) return;
    captureDraft(); const key = A.selected, editorVersion = A.editorVersion, snapshot = JSON.stringify(draftFor(key).payload);
    if (draftFor(key).dirty && !window.confirm('Заменить несохранённые изменения этой записи данными с сервера?')) return;
    clearSecrets(root()); if (!await loadDirectory(true)) return;
    if (A.selected !== key || A.editorVersion !== editorVersion || JSON.stringify(draftFor(key).payload) !== snapshot) return;
    const saved = A.items.find(item => item.username === key);
    if (!saved) {notice('accountsError', 'Учётная запись уже удалена. Черновик оставлен для просмотра.'); return;}
    A.drafts.set(key, makeDraft(saved)); A.editorVersion++; renderEditor(); notice('accountsNotice', 'Загружены сохранённые данные. Поля пароля очищены.');
  }
  function getPassword(first, repeat) {
    const value = $(first)?.value || '';
    if (value.length < 10 || value.length > 1024) throw new Error('Пароль должен содержать от 10 до 1024 символов.');
    if (value !== $(repeat)?.value) throw new Error('Пароли не совпадают.');
    return value;
  }
  async function mutate(kind) {
    if (A.busy || A.pendingOutcome || !A.selected || !A.loaded) return;
    captureDraft(); const key = A.selected, draft = draftFor(key), payload = clone(draft.payload), session = A.session;
    let path = '/api/admin/users', method = 'POST', data;
    try {
      if (!draft.revision) throw new Error('Сначала обновите список пользователей.');
      if (kind === 'create') data = {...payload, username: payload.username.trim().toLowerCase(), display_name: payload.display_name.trim(), password: getPassword('accountPassword', 'accountPasswordRepeat')};
      else {
        path += '/' + encodeURIComponent(draft.id);
        if (kind === 'update') {method = 'PUT'; data = {display_name: payload.display_name.trim(), role: payload.role, enabled: payload.enabled, version: draft.version};}
        if (kind === 'password') {if (draft.dirty) throw new Error('Сначала сохраните изменения имени и роли либо загрузите сохранённые данные.'); path += '/password'; data = {password: getPassword('accountResetPassword', 'accountResetRepeat'), version: draft.version};}
        if (kind === 'delete') {if (draft.dirty) throw new Error('Сначала сохраните изменения либо загрузите сохранённые данные.'); if ($('accountDeleteName').value !== payload.username) throw new Error('Введите точный логин удаляемого пользователя.'); method = 'DELETE'; path += '?version=' + encodeURIComponent(draft.version);}
      }
    } catch (problem) {notice('accountsError', errorText(problem)); return;}
    A.busy = true; const controller = new AbortController(); A.actionController = controller; clearSecrets(root()); setBusy(); notice('accountsError', ''); notice('accountsNotice', '');
    try {
      const response = await request(path, {method, headers: {'Content-Type': 'application/json', 'If-Match': draft.revision}, body: data ? JSON.stringify(data) : undefined, signal: controller.signal});
      data = null; const result = await response.json();
      if (!valid(session)) return;
      A.revision = response.headers.get('ETag') || A.revision;
      if (kind === 'delete') {A.items = A.items.filter(item => item.username !== key); A.drafts.delete(key); A.selected = null;}
      else if (result.user) {
        const saved = result.user; A.items = A.items.filter(item => item.username !== saved.username); A.items.push(saved); A.drafts.delete(key); A.drafts.set(saved.username, makeDraft(saved)); A.selected = saved.username;
        if (saved.username === state.username) {state.displayName = saved.display_name; state.userId = saved.id; state.accountVersion = saved.version; updateIdentity();}
      } else throw new Error('Сервер не подтвердил данные пользователя. Обновите список.');
      A.editorVersion++; renderEditor(); renderList();
      notice('accountsNotice', kind === 'delete' ? 'Учётная запись удалена. История действий сохранена.' : kind === 'password' ? 'Новый пароль установлен. Предыдущие сеансы этого пользователя завершены.' : kind === 'create' ? 'Пользователь создан. Теперь он может войти под личным логином.' : 'Изменения сохранены.');
    } catch (problem) {
      data = null; if (!valid(session)) return;
      if (!problem.status || problem.status >= 500) {A.pendingOutcome = true; notice('accountsError', 'Не удалось подтвердить результат операции. Обновите список и проверьте пользователя перед повторением. Поля пароля очищены.');}
      else notice('accountsError', errorText(problem) + (problem.status === 412 ? kind === 'create' ? ' Черновик сохранён. Обновите список пользователей и повторите ввод пароля.' : ' Черновик сохранён. Нажмите «Загрузить сохранённое», проверьте новую версию и повторите изменения.' : kind === 'password' || kind === 'create' ? ' Для повторения введите пароль заново.' : ''));
    } finally {
      if (valid(session)) {A.busy = false; A.actionController = null; setBusy(); renderList(); if (!A.pendingOutcome && A.active) await loadDirectory();}
    }
  }
  function updateIdentity() {$('userLabel').textContent = [state.displayName || state.username, state.displayName && state.displayName !== state.username ? state.username : '', ROLES[state.role] || state.role].filter(Boolean).join(' · ');}
  function buildProfile() {
    const dialog = node('dialog', null, 'account-profile'); dialog.id = 'accountProfileDialog'; dialog.setAttribute('aria-labelledby', 'accountProfileTitle');
    dialog.innerHTML = `<div class="dialog-head"><h2 id="accountProfileTitle">Мой профиль</h2><button id="accountProfileClose" class="btn secondary small" type="button">Закрыть</button></div><div class="dialog-body">
      <div class="account-profile-summary"><dl id="accountProfileDetails" class="details"></dl></div><div id="accountProfileError" class="error-box" role="alert" hidden></div>
      <p class="muted small">После смены пароля потребуется снова войти на всех устройствах. Имя и роль вашей учётной записи меняет администратор.</p>
      <form id="accountProfileForm" class="account-profile-form"><div><label for="accountCurrentPassword">Текущий пароль</label><input id="accountCurrentPassword" type="password" autocomplete="current-password" maxlength="1024" required data-account-secret></div><div><label for="accountOwnPassword">Новый пароль</label><input id="accountOwnPassword" type="password" autocomplete="new-password" minlength="10" maxlength="1024" required data-account-secret></div><div><label for="accountOwnRepeat">Повторите новый пароль</label><input id="accountOwnRepeat" type="password" autocomplete="new-password" minlength="10" maxlength="1024" required data-account-secret></div><button id="accountProfileSave" class="btn" type="submit">Изменить пароль и выйти</button></form>
      <button id="accountProfileRefresh" class="btn secondary small" type="button">Обновить профиль</button></div>`;
    document.body.append(dialog); $('accountProfileClose').addEventListener('click', () => closeProfile()); dialog.addEventListener('cancel', event => {event.preventDefault(); closeProfile();});
    $('profileButton').addEventListener('click', openProfile); $('accountProfileRefresh').addEventListener('click', loadProfile); $('accountProfileForm').addEventListener('submit', changeOwnPassword);
  }
  function profileBusy(busy) {for (const element of $('accountProfileForm').elements) element.disabled = busy; $('accountProfileRefresh').disabled = P.busy; $('accountProfileClose').disabled = P.busy;}
  async function openProfile() {if (!state.token) return; if (!$('accountProfileDialog').open) $('accountProfileDialog').showModal(); await loadProfile();}
  async function loadProfile() {
    if (!state.token || P.busy) return;
    clearSecrets($('accountProfileDialog')); const version = ++P.version, session = A.session; P.controller?.abort(); P.controller = new AbortController(); P.me = null; P.revision = null; profileBusy(true); notice('accountProfileError', '');
    $('accountProfileDetails').replaceChildren(node('dt', 'Профиль'), node('dd', 'Загрузка…'));
    try {
      const response = await request('/api/me', {signal: P.controller.signal}), data = await response.json();
      if (version !== P.version || session !== A.session || !state.token) return;
      P.me = data.user || data; P.revision = response.headers.get('ETag'); if (!P.me.version || !P.revision) throw new Error('Не удалось получить текущую версию профиля.');
      const list = $('accountProfileDetails'); list.replaceChildren(); for (const [label, value] of [['Имя', P.me.display_name], ['Логин', P.me.username], ['Роль', ROLES[P.me.role]]]) list.append(node('dt', label), node('dd', value));
      state.displayName = P.me.display_name; state.userId = P.me.id; state.accountVersion = P.me.version; updateIdentity(); profileBusy(false);
    } catch (problem) {if (version === P.version && session === A.session && state.token && problem.name !== 'AbortError') notice('accountProfileError', errorText(problem));}
  }
  function closeProfile(force = false) {
    if (P.busy && !force) return;
    ++P.version; P.controller?.abort(); clearSecrets($('accountProfileDialog')); P.controller = null; P.me = null; P.revision = null; P.busy = false;
    $('accountProfileDialog').close(); $('accountProfileDetails').replaceChildren(); notice('accountProfileError', '');
  }
  async function changeOwnPassword(event) {
    event.preventDefault(); if (P.busy || !P.me || !P.revision) return;
    let data; try {data = {current_password: $('accountCurrentPassword').value, new_password: getPassword('accountOwnPassword', 'accountOwnRepeat'), version: P.me.version};}
    catch (problem) {notice('accountProfileError', errorText(problem)); return;}
    const session = A.session, revision = P.revision; P.busy = true; P.controller = new AbortController(); clearSecrets($('accountProfileDialog')); profileBusy(true); notice('accountProfileError', '');
    try {
      await request('/api/me/password', {method: 'POST', headers: {'Content-Type': 'application/json', 'If-Match': revision}, body: JSON.stringify(data), signal: P.controller.signal}); data = null;
      if (session !== A.session || !state.token) return; P.busy = false; closeProfile(); logout('Пароль изменён. Войдите с новым паролем.');
    } catch (problem) {
      data = null; if (session !== A.session || !state.token) return; P.busy = false;
      if (!problem.status || problem.status >= 500) {closeProfile(); logout('Результат смены пароля не подтверждён. Попробуйте войти с новым паролем; если он не подходит — с прежним.'); return;}
      notice('accountProfileError', errorText(problem) + (problem.status === 412 ? ' Обновите профиль и повторите ввод.' : ' Введите пароли заново.')); profileBusy(problem.status === 412);
    }
  }
  function onLogin() {
    A.session++; updateIdentity(); const workspace = $('roleWorkspace'); workspace.replaceChildren();
    $('tab-users').hidden = state.role !== 'admin';
    const intro = node('div'); intro.append(node('div', 'Моё рабочее место', 'eyebrow'), node('h2', ROLES[state.role] || 'Пользователь'), node('p', DUTIES[state.role] || '')); workspace.append(intro);
    const links = node('div', null, 'workspace-links');
    const journal = () => switchModule('yellow');
    const choices = state.role === 'admin' ? [['Камеры и карта', () => window.FleetUI?.open('cameras')], ['Пользователи', () => window.FleetUI?.open('users')], ['Контакты команды', () => window.FleetUI?.open('team')], ['Правила и зоны', () => window.FleetUI?.open('settings')]]
      : state.role === 'inspector' ? [['Проверить карточки', () => window.FleetUI?.open('cases')], ['Камеры и карта', () => window.FleetUI?.open('cameras')], ['Журнал событий', journal]]
      : [['Журнал и события', journal], ['Найти автомобиль', () => {journal(); $('plateFilter').focus();}], ['Аналитика', () => {journal(); $('stats').scrollIntoView({behavior: 'smooth', block: 'center'});}], ['Камеры и карта', () => window.FleetUI?.open('cameras')]];
    for (const [label, handler] of choices) links.append(button(label, handler)); workspace.append(links);
    if (!recordRoute()) {
      if (state.role === 'admin') window.FleetUI?.open('cameras');
      else if (state.role === 'inspector') window.FleetUI?.open('cases');
      else journal();
    }
  }
  function onActivate() {if (state.role !== 'admin') return; A.active = true; if (!$('accountsList')) build(); loadDirectory();}
  function onLeave() {
    captureDraft(); clearSecrets(root() || document); A.active = false; A.readSeq++; A.readController?.abort();
    if (A.actionController) {A.pendingOutcome = true; A.actionController.abort();}
  }
  function onLogout() {
    A.session++; A.readSeq++; A.readController?.abort(); A.actionController?.abort(); closeProfile(true); clearSecrets();
    Object.assign(A, {active: false, busy: false, loaded: false, revision: null, items: [], selected: null, drafts: new Map(), readController: null, actionController: null, pendingOutcome: false, filters: {q: '', role: '', enabled: 'all'}, page: 0});
    root()?.replaceChildren(); $('roleWorkspace').replaceChildren(); $('tab-users').hidden = true;
  }
  buildProfile();
  window.AccountsUI = {onLogin, onActivate, onLeave, onLogout};
})();
