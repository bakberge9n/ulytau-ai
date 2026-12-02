/* Smartphone controls inside the authenticated fleet workspace. */
(() => {
  'use strict';
  const views = new Map();
  const dialog = document.createElement('dialog');
  dialog.className = 'phone-console';
  dialog.innerHTML = `
    <div class="fleet-toolbar"><h2>Камеры смартфонов</h2><button type="button" data-close class="btn secondary">Закрыть</button></div>
    <form data-invite class="actions"><label>Название камеры <input name="name" required maxlength="120"></label>
      <button class="btn" type="submit">Выдать QR-код</button></form>
    <div data-result class="phone-invite" hidden></div>
    <p data-status role="status" aria-live="polite"></p>
    <div class="actions"><button type="button" data-refresh class="btn secondary">Обновить список</button>
      <button type="button" data-grid class="btn secondary">Все потоки</button></div>
    <div data-streams class="phone-grid"></div>`;
  document.body.append(dialog);
  const get = key => dialog.querySelector('[data-' + key + ']');
  let generation = 0, selected = null, items = [], journal = null, expiry;
  const say = message => {get('status').textContent = message;};
  function button(text, action) {
    const element = document.createElement('button');
    element.type = 'button';
    element.className = 'btn secondary small';
    element.textContent = text;
    element.onclick = action;
    return element;
  }
  function stopViews() {
    for (const view of views.values()) {
      clearTimeout(view.retry);
      clearInterval(view.monitor);
      view.abort.abort();
      view.session?.close().catch(() => {});
    }
    views.clear();
  }
  async function render(play = false) {
    const sequence = ++generation;
    stopViews();
    get('streams').replaceChildren();
    for (const item of items.filter(item => !selected || item.id === selected)) {
      const card = document.createElement('article');
      card.className = 'phone-stream';
      const title = document.createElement('h3');
      title.textContent = item.name;
      const video = document.createElement('video');
      video.autoplay = true;
      video.muted = true;
      video.playsInline = true;
      video.setAttribute('aria-label', 'Поток ' + item.name);
      const status = document.createElement('p');
      status.textContent = item.paired ? 'Просмотр выключен' : 'Ожидаем подключения телефона';
      video.onplaying = () => {status.textContent = 'LIVE · ' + item.id;};
      const diagnostics = document.createElement('small');
      const actions = document.createElement('div');
      actions.className = 'actions';
      const watch = button('Смотреть', () => {
        if (views.has(item.id)) return;
        const handle = {abort: new AbortController()};
        views.set(item.id, handle);
        watch.disabled = true;
        const live = () => views.get(item.id) === handle && sequence === generation && dialog.open;
        let failures = 0;
        function retry() {
          if (!live()) return;
          clearInterval(handle.monitor);
          status.textContent = 'OFFLINE · Кадры не поступают. Переподключаем просмотр…';
          diagnostics.textContent = '';
          handle.retry = setTimeout(attach, Math.min(10000, 900 * 2 ** Math.min(failures++, 4)));
        }
        async function updateDiagnostics(session) {
          const response = await request('/api/phone-cameras/' + encodeURIComponent(item.id) + '/diagnostics',
            {signal: AbortSignal.any([handle.abort.signal, AbortSignal.timeout(4500)])});
          const [worker, media] = await Promise.all([response.json(), session.diagnostics()]);
          if (!live() || handle.session !== session || !status.textContent.startsWith('LIVE')) return;
          const age = worker.last_analyzed_at == null ? Infinity : worker.sampled_at - worker.last_analyzed_at;
          const result = worker.state === 'preview' ? 'Предпросмотр без анализа' :
            worker.state === 'running' && age <= 15 ? 'Аналитика работает' :
            ['initializing', 'config_changed'].includes(worker.state) ?
              'Ожидаем аналитику' : 'ANALYTICS ERROR';
          const number = (value, digits = 0) => Number.isFinite(value) ? value.toFixed(digits) : '—';
          diagnostics.textContent = [
            result,
            `получено кадров ${number(worker.received_frames)}`,
            `передано на анализ ${number(worker.submitted_frames)}`,
            `обработано ${number(worker.analyzed_frames)}`,
            `ошибок анализа ${number(worker.analysis_errors)}`,
            `принято в браузере ${number(media.framesReceived)}`,
            `декодировано в браузере ${number(media.framesDecoded)}`,
            `байт в браузере ${number(media.bytesReceived)}`,
            `ICE ${media.localCandidateType || '—'} / ${media.remoteCandidateType || '—'}`,
            `RTT ${number(media.roundTripSeconds * 1000)} мс`,
            `возраст кадра на сервере ${number(worker.frame_age_seconds, 1)} с`,
            `длительность анализа ${number(worker.analysis_seconds == null ? undefined : worker.analysis_seconds * 1000)} мс`,
            `вход ${number(worker.input_fps, 1)} кадр/с`,
            `анализ ${number(worker.analysis_fps, 1)} кадр/с`,
          ].join(' · ');
        }
        async function attach() {
          if (!live()) return;
          let interrupted = false;
          try {
            await handle.session?.close();
            if (!live()) return;
            handle.session = await PhoneRTC.connect({id: item.id, token: state.token, video,
              signal: handle.abort.signal,
              onState: value => {interrupted = ['failed', 'disconnected'].includes(value);}});
            if (!live()) {
              await handle.session.close();
              return;
            }
            const receivedFrames = () => video.getVideoPlaybackQuality?.().totalVideoFrames ?? video.currentTime;
            let current = receivedFrames();
            let lastFrame = performance.now();
            let nextDiagnostics = 0;
            handle.monitor = setInterval(() => {
              const frames = receivedFrames();
              if (frames > current) {
                current = frames;
                lastFrame = performance.now();
                failures = 0;
              }
              if (interrupted || performance.now() - lastFrame >= 6000) {
                retry();
              } else if (performance.now() >= nextDiagnostics) {
                nextDiagnostics = performance.now() + 5000;
                updateDiagnostics(handle.session).catch(() => {});
              }
            }, 1000);
          } catch (error) {
            if (!live()) return;
            if (!(error instanceof PhoneRTC.UnsupportedBrowser) &&
                (!error.status || [409, 502, 503, 504].includes(error.status))) {
              retry();
              return;
            }
            views.delete(item.id);
            watch.disabled = false;
            status.textContent = error.message;
          }
        }
        status.textContent = 'Подключаем поток…';
        attach();
      });
      watch.disabled = !item.paired;
      actions.append(watch);
      if (!selected) actions.append(button('Увеличить', () => {selected = item.id; render(true);}));
      if (journal) actions.append(button('Журнал камеры', () => {dialog.close(); journal(item.id);}));
      if (['admin', 'operator'].includes(state.role)) {
        actions.append(button('Отозвать доступ', async () => {
          if (!confirm('Отозвать доступ телефона и завершить его трансляцию?')) return;
          try {await request('/api/phone-cameras/' + encodeURIComponent(item.id) + '/connection', {method: 'DELETE'}); await refresh();}
          catch (error) {say(error.message);}
        }));
      }
      card.append(title, video, status, diagnostics, actions);
      get('streams').append(card);
      if (play && item.paired) watch.click();
    }
  }
  async function refresh(play = false) {
    try {
      const response = await request('/api/phone-cameras');
      const data = await response.json();
      if (!dialog.open) return;
      items = data.items;
      get('invite').hidden = !data.enabled || !['operator', 'admin'].includes(state.role);
      say(data.enabled ? (items.length ? '' : 'Смартфоны ещё не подключены.') : 'Подключение смартфонов выключено в настройках сервера.');
      await render(play);
    } catch (error) {say(error.message);}
  }
  get('invite').onsubmit = async event => {
    event.preventDefault();
    const form = event.currentTarget;
    try {
      const response = await request('/api/phone-cameras/invitations', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: form.elements.name.value.trim()}),
      });
      const invite = await response.json();
      const image = document.createElement('img');
      image.src = invite.qr;
      image.alt = 'QR-код для подключения телефона';
      const instruction = document.createElement('p');
      instruction.textContent = 'Отсканируйте QR-код телефоном, чтобы подключить его как камеру. Ссылка действует 5 минут.';
      const label = document.createElement('input');
      label.readOnly = true;
      label.value = invite.url;
      label.setAttribute('aria-label', 'Одноразовая ссылка');
      get('result').replaceChildren(instruction, image, label, button('Скопировать ссылку', async () => {
        try {await navigator.clipboard.writeText(invite.url); say('Ссылка скопирована.');}
        catch {label.focus(); label.select();}
      }));
      get('result').hidden = false;
      clearTimeout(expiry);
      expiry = setTimeout(() => {get('result').replaceChildren(); get('result').hidden = true;}, 300000);
      form.reset();
      await refresh();
    } catch (error) {say(error.message);}
  };
  get('close').onclick = () => dialog.close();
  get('refresh').onclick = () => refresh();
  get('grid').onclick = () => {selected = null; render(true);};
  dialog.addEventListener('close', () => {
    generation++;
    stopViews();
    clearTimeout(expiry);
    get('result').replaceChildren();
    get('result').hidden = true;
  });
  window.PhoneConsole = {
    open(id = null, onJournal = null) {
      selected = id;
      journal = onJournal;
      if (!dialog.open) dialog.showModal();
      refresh(Boolean(id));
    },
    close() {if (dialog.open) dialog.close();},
  };
})();
