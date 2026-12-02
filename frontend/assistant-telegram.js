/* global $, node, request, jsonRequest */
(() => {
  const base = '/api/assistant/telegram-card';
  const dialog = node('dialog', null, 'telegram-card-dialog');
  dialog.setAttribute('aria-labelledby', 'telegramCardTitle');
  dialog.innerHTML = `
    <div class="card-head">
      <h2 id="telegramCardTitle">PDF в Telegram</h2>
      <button id="telegramCardClose" type="button" class="btn secondary small">Закрыть</button>
    </div>
    <div class="card-body stack">
      <form id="telegramCardForm">
        <label for="telegramCardRecipient">Сохранённый получатель</label>
        <div class="assistant-input">
          <select id="telegramCardRecipient" required></select>
          <button id="telegramCardPrepare" type="submit" class="btn secondary">Показать PDF</button>
        </div>
      </form>
      <div id="telegramCardPreview" class="stack" hidden>
        <p id="telegramCardTo"></p>
        <section id="telegramCardManifest" aria-label="Состав отчёта" hidden></section>
        <iframe id="telegramCardPdf" title="Предварительный просмотр PDF"></iframe>
        <a id="telegramCardDownload">Скачать этот PDF</a>
        <p class="muted small">После подтверждения этот файл будет поставлен в очередь отправки выбранному получателю.</p>
        <div class="actions">
          <button id="telegramCardConfirm" type="button" class="btn">Подтвердить отправку в Telegram</button>
        </div>
      </div>
      <p id="telegramCardStatus" role="status"></p>
      <p id="telegramCardError" class="error-box" role="alert" hidden></p>
    </div>`;
  document.body.append(dialog);
  let current = null;
  const messages = {
    pending: 'Поставлено в очередь Telegram.',
    sending: 'Отправляется в Telegram…',
    retry: 'Telegram запросил повторную попытку. Задание остаётся в очереди.',
    delivered: 'Telegram принял PDF.',
    failed: 'PDF не отправлен. Сообщите администратору.',
    uncertain: 'Telegram не подтвердил приём. Проверьте чат перед повторной отправкой.'
  };

  function error(message) {
    $('telegramCardError').textContent = message;
    $('telegramCardError').hidden = !message;
  }

  function clearPreview() {
    $('telegramCardPreview').hidden = true;
    $('telegramCardPdf').removeAttribute('src');
    $('telegramCardDownload').removeAttribute('href');
    $('telegramCardConfirm').disabled = true;
    $('telegramCardManifest').replaceChildren();
    $('telegramCardManifest').hidden = true;
  }

  function showManifest(manifest) {
    if (!manifest) return;
    const box = $('telegramCardManifest');
    const date = new Intl.DateTimeFormat('ru-RU', {dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Qyzylorda'});
    const from = manifest.from_t === null ? 'без начала' : date.format(manifest.from_t * 1000);
    const to = manifest.to_t === null ? 'без конца' : date.format(manifest.to_t * 1000);
    const list = node('ul');
    for (const camera of manifest.cameras) {
      list.append(node('li', `${camera.id} · ${camera.name} · событий: ${camera.event_count}`));
    }
    box.replaceChildren(node('h3', manifest.title), node('p', `Период: ${from} — ${to} (UTC+5)`),
      node('p', `Камер: ${manifest.camera_count} · Событий: ${manifest.event_count}`), list);
    if (!manifest.event_count) box.append(node('p', 'За выбранный период событий нет.'));
    box.hidden = false;
  }

  function cleanup({discard = true} = {}) {
    const view = current;
    current = null;
    if (view) {
      view.controller.abort();
      clearTimeout(view.timer);
      if (view.url) URL.revokeObjectURL(view.url);
      if (discard && view.reference && !view.confirmed) request(view.reference, {method: 'DELETE'}).catch(() => {});
    }
    clearPreview();
  }

  async function open(document) {
    cleanup();
    const view = {document, controller: new AbortController()};
    current = view;
    const title = document.event_id ? `Карточка №${document.event_id}` :
      document.kind === 'incidents' ? 'Отчёт о сбоях камер' : 'Отчёт о нарушениях';
    $('telegramCardTitle').textContent = title + ' · PDF в Telegram';
    $('telegramCardForm').hidden = false;
    $('telegramCardRecipient').replaceChildren();
    $('telegramCardPrepare').disabled = true;
    $('telegramCardClose').disabled = false;
    $('telegramCardStatus').textContent = 'Загружаем сохранённых получателей…';
    error('');
    if (!dialog.open) dialog.showModal();
    try {
      const data = await jsonRequest(base + '/recipients', {signal: view.controller.signal});
      if (current !== view) return;
      for (const recipient of data.recipients) {
        const option = node('option', recipient.label);
        option.value = recipient.id;
        $('telegramCardRecipient').append(option);
      }
      $('telegramCardPrepare').disabled = !data.recipients.length;
      $('telegramCardStatus').textContent = data.recipients.length ? '' :
        'Нет доступных получателей. Проверьте подключение Telegram и сохранённые контакты.';
    } catch (problem) {
      if (current === view) {error(problem.message); $('telegramCardStatus').textContent = '';}
    }
  }

  async function prepare(event) {
    event.preventDefault();
    const view = current;
    if (!view || $('telegramCardPrepare').disabled) return;
    $('telegramCardPrepare').disabled = true;
    $('telegramCardRecipient').disabled = true;
    $('telegramCardStatus').textContent = 'Формируем PDF…';
    error('');
    try {
      if (view.reference) {
        await request(view.reference, {method: 'DELETE', signal: view.controller.signal});
        view.reference = null;
      }
      const pdf = view.document;
      const fields = {recipient_id: $('telegramCardRecipient').value};
      if (!pdf.event_id) {
        for (const key of ['kind', 'from_t', 'to_t', 'camera_id', 'camera_ids', 'status', 'confirmed_only', 'operator_scope']) fields[key] = pdf[key];
      }
      const endpoint = pdf.event_id ? `/violations/${pdf.event_id}` : '/reports';
      const draft = await jsonRequest(base + endpoint, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, signal: view.controller.signal,
        body: JSON.stringify(fields)
      });
      if (current !== view) return;
      view.reference = base + '/drafts/' + encodeURIComponent(draft.reference);
      const response = await request(view.reference + '/document.pdf', {signal: view.controller.signal});
      const blob = await response.blob();
      if (current !== view) return;
      if (blob.type !== 'application/pdf' || !blob.size) throw new Error('Сервер не вернул PDF.');
      view.url = URL.createObjectURL(blob);
      $('telegramCardPdf').src = view.url;
      $('telegramCardDownload').href = view.url;
      $('telegramCardDownload').download = draft.filename;
      $('telegramCardTo').textContent = `Получатель: ${draft.recipient_label} · ${draft.filename}`;
      showManifest(draft.manifest);
      $('telegramCardForm').hidden = true;
      $('telegramCardPreview').hidden = false;
      $('telegramCardConfirm').disabled = false;
    } catch (problem) {
      if (current === view) error(problem.message);
    } finally {
      if (current === view) {
        $('telegramCardStatus').textContent = '';
        $('telegramCardRecipient').disabled = false;
        $('telegramCardPrepare').disabled = false;
      }
    }
  }

  function showDelivery(view, stage) {
    $('telegramCardStatus').textContent = messages[stage] || 'Статус отправки уточняется.';
    if (['pending', 'sending', 'retry'].includes(stage)) {
      view.timer = setTimeout(async () => {
        try {
          const result = await jsonRequest(view.reference, {signal: view.controller.signal});
          if (current === view) showDelivery(view, result.status);
        } catch (problem) {
          if (current === view) error(problem.message);
        }
      }, stage === 'retry' ? 8000 : 2500);
    }
  }

  async function confirm() {
    const view = current;
    if (!view?.url || $('telegramCardConfirm').disabled) return;
    $('telegramCardConfirm').disabled = true;
    $('telegramCardClose').disabled = true;
    error('');
    try {
      const result = await jsonRequest(view.reference + '/confirm', {method: 'POST', signal: view.controller.signal});
      if (current !== view) return;
      view.confirmed = true;
      showDelivery(view, result.status);
    } catch (problem) {
      if (current === view) {
        error(problem.message);
        $('telegramCardConfirm').disabled = false;
      }
    } finally {
      if (current === view) $('telegramCardClose').disabled = false;
    }
  }

  $('telegramCardForm').addEventListener('submit', prepare);
  $('telegramCardConfirm').addEventListener('click', confirm);
  $('telegramCardClose').addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', event => {if ($('telegramCardClose').disabled) event.preventDefault();});
  dialog.addEventListener('close', () => cleanup());
  window.AssistantTelegram = {open, reset() {
    cleanup({discard: false});
    if (dialog.open) dialog.close();
  }};
})();
