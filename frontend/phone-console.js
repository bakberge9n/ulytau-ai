/* Smartphone controls inside the authenticated fleet workspace. */
(() => {
  'use strict';
  const views = new Map();
  const cards = new Map();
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
  let generation = 0, refreshId = 0, selected = null, items = [], journal = null, expiry, streamIds = null;
  const say = message => {get('status').textContent = message;};
  function statusLabel(worker) {
    const analysis = {active: 'Аналитика работает', error: 'Ошибка аналитики',
      disabled: 'AI выключен', waiting: 'Ожидаем аналитику'};
    const video = worker.video_online == null ? 'Состояние видео на сервере неизвестно' :
      worker.video_online ? 'Видео на сервере: онлайн' : 'Видео на сервере: офлайн';
    return [video,
      analysis[worker.analysis_state]].filter(Boolean).join(' · ');
  }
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
    for (const {abort, timer, clearFrame} of cards.values()) {
      clearInterval(timer);
      abort.abort();
      clearFrame();
    }
    cards.clear();
  }
  function select(id, play = false) {
    selected = id;
    for (const [cameraId, {card, watch, enlarge}] of cards) {
      card.hidden = Boolean(id && id !== cameraId);
      enlarge.hidden = Boolean(id);
      if (play && !card.hidden && !watch.disabled) watch.click();
    }
  }
  async function render(play = false) {
    const sequence = ++generation;
    const watching = new Set(views.keys());
    stopViews();
    get('streams').replaceChildren();
    for (const item of items) {
      const canView = item.can_view ?? item.paired;
      const canDisconnect = item.can_disconnect ?? ['admin', 'operator'].includes(state.role);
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
      status.textContent = canView ? 'Просмотр выключен' : item.paired ?
        'Камера отключена или на обслуживании' : 'Ожидаем подключения телефона';
      const diagnostics = document.createElement('small');
      diagnostics.dataset.phoneDiagnostics = '';
      diagnostics.textContent = canView ? 'Получаем состояние видео и AI…' : 'AI выключен';
      const browserStats = document.createElement('small');
      browserStats.className = 'phone-browser-stats';
      const frame = document.createElement('img');
      frame.className = 'phone-analysis-frame';
      frame.alt = 'Последний проанализированный кадр камеры ' + item.name;
      frame.hidden = true;
      const frameTime = document.createElement('small');
      frameTime.hidden = true;
      let frameUrl;
      function clearFrame() {
        if (frameUrl) URL.revokeObjectURL(frameUrl);
        frameUrl = undefined;
        frame.removeAttribute('src');
        frame.hidden = frameTime.hidden = true;
      }
      const number = (value, digits = 0) => Number.isFinite(value) ? value.toFixed(digits) : '—';
      const abort = new AbortController();
      let reading = false;
      async function readDiagnostics() {
        if (card.hidden || reading || abort.signal.aborted) return;
        reading = true;
        try {
          const worker = await jsonRequest('/api/phone-cameras/' + encodeURIComponent(item.id) + '/diagnostics',
            {signal: AbortSignal.any([abort.signal, AbortSignal.timeout(4500)])});
          if (abort.signal.aborted) return;
          if (worker.analysis_state == null) {
            const analysisAge = worker.sampled_at - (worker.last_analyzed_at ?? -Infinity);
            worker.analysis_state = worker.state === 'preview' ? 'disabled' :
              worker.state === 'error' ? 'error' :
              worker.state === 'running' && analysisAge >= 0 && analysisAge <= 15 ? 'active' : 'waiting';
          }
          diagnostics.textContent = [statusLabel(worker),
            worker.analysis_state === 'disabled' && 'Для анализа нужна зона', `вход ${number(worker.input_fps, 1)} кадр/с`,
            `анализ ${number(worker.analysis_fps, 1)} кадр/с`, `получено ${number(worker.received_frames)}`,
            `передано на анализ ${number(worker.submitted_frames)}`, `обработано ${number(worker.analyzed_frames)}`,
            `последний анализ ${formatDate(worker.last_analyzed_at)}`,
            `возраст кадра на сервере ${number(worker.frame_age_seconds, 1)} с`,
            `длительность анализа ${number(worker.analysis_seconds == null ? undefined : worker.analysis_seconds * 1000)} мс`,
            `ошибок анализа ${number(worker.analysis_errors)}`, worker.error_code && `состояние обработчика: ${worker.error_code}`,
          ].filter(Boolean).join(' · ');
        } catch (error) {
          if (!abort.signal.aborted) diagnostics.textContent = 'Диагностика недоступна. ' + error.message;
        } finally {reading = false;}
      }
      const actions = document.createElement('div');
      actions.className = 'actions';
      const startVideo = button('Запустить видео', async () => {
        try {await video.play();startVideo.hidden = true;status.textContent = 'Ожидаем кадры…';}
        catch {status.textContent = 'Браузер пока не разрешил запуск видео. Нажмите «Запустить видео» ещё раз.';}
      });
      startVideo.hidden = true;
      const showFrame = button('Кадр анализа', async () => {
        showFrame.disabled = true;
        clearFrame();
        try {
          const response = await request('/api/phone-cameras/' + encodeURIComponent(item.id) + '/analysis-frame',
            {signal: AbortSignal.any([abort.signal, AbortSignal.timeout(4500)])});
          const image = await response.blob();
          if (abort.signal.aborted) return;
          frameUrl = URL.createObjectURL(image);
          frame.src = frameUrl;
          frameTime.textContent = 'Кадр анализа · ' + formatDate(response.headers.get('X-Frame-Timestamp'));
          frame.hidden = frameTime.hidden = false;
        } catch (error) {
          if (!abort.signal.aborted) say(error.message);
        } finally {showFrame.disabled = false;}
      });
      const watch = button('Смотреть', () => {
        if (views.has(item.id)) return;
        const handle = {abort: new AbortController()};
        views.set(item.id, handle);
        watch.disabled = true;
        const live = () => views.get(item.id) === handle && sequence === generation && dialog.open;
        let failures = 0;
        function retry() {
          if (!live()) return;
          startVideo.hidden = true;
          clearInterval(handle.monitor);
          status.textContent = 'OFFLINE · Кадры не поступают. Переподключаем просмотр…';
          browserStats.textContent = '';
          handle.retry = setTimeout(attach, Math.min(10000, 900 * 2 ** Math.min(failures++, 4)));
        }
        async function updatePlaybackStats(session) {
          const media = await session.diagnostics();
          if (!live() || handle.session !== session || !status.textContent.startsWith('LIVE')) return;
          browserStats.textContent = [
            `принято в браузере ${number(media.framesReceived)}`,
            `декодировано в браузере ${number(media.framesDecoded)}`,
            `байт в браузере ${number(media.bytesReceived)}`,
            `ICE ${media.localCandidateType || '—'} / ${media.remoteCandidateType || '—'}`,
            `RTT ${number(media.roundTripSeconds == null ? undefined : media.roundTripSeconds * 1000)} мс`,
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
              onPlaybackBlocked: () => {
                if (!live()) return;
                startVideo.hidden = false;
                status.textContent = 'Нажмите «Запустить видео», чтобы начать просмотр.';
              },
              onState: value => {interrupted = ['failed', 'disconnected'].includes(value);}});
            if (!live()) {
              await handle.session.close();
              return;
            }
            const receivedFrames = () => {
              const quality = video.getVideoPlaybackQuality?.();
              return quality ? quality.totalVideoFrames - quality.droppedVideoFrames : video.currentTime;
            };
            let current = receivedFrames();
            let lastFrame = performance.now();
            let nextDiagnostics = 0;
            handle.monitor = setInterval(() => {
              const frames = receivedFrames();
              if (frames > current) {
                current = frames;
                lastFrame = performance.now();
                failures = 0;
                status.textContent = 'LIVE · ' + item.id;
              }
              if ((card.hidden || !startVideo.hidden) && !interrupted) {
                lastFrame = performance.now();
                return;
              }
              if (interrupted || performance.now() - lastFrame >= 6000) {
                retry();
              } else if (performance.now() >= nextDiagnostics) {
                nextDiagnostics = performance.now() + 5000;
                updatePlaybackStats(handle.session).catch(() => {});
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
      watch.disabled = !canView;
      actions.append(watch, startVideo);
      if (item.can_view) actions.append(showFrame);
      const enlarge = button('Увеличить', () => select(item.id, true));
      actions.append(enlarge);
      if (canView && (document.fullscreenEnabled || video.webkitEnterFullscreen)) {
        actions.append(button('На весь экран', async () => {
          if (!video.videoWidth) {say('Полноэкранный режим доступен после начала просмотра.'); return;}
          try {
            if (document.fullscreenEnabled) await video.requestFullscreen();
            else video.webkitEnterFullscreen();
          } catch (error) {say(error.message);}
        }));
      }
      if (journal) actions.append(button('Журнал камеры', () => {
        dialog.close(); journal({id: item.id, address: item.name, role: item.role ?? 'yellow_line'});
      }));
      if (canDisconnect) {
        actions.append(button('Отозвать доступ', async () => {
          if (!confirm('Отозвать доступ телефона и завершить его трансляцию?')) return;
          try {await request('/api/phone-cameras/' + encodeURIComponent(item.id) + '/connection', {method: 'DELETE'}); await refresh();}
          catch (error) {say(error.message);}
        }));
      }
      card.append(title, video, status, diagnostics, browserStats, actions, frame, frameTime);
      get('streams').append(card);
      cards.set(item.id, {card, watch, enlarge, abort, clearFrame,
        timer: canView ? setInterval(readDiagnostics, 5000) : null});
      card.hidden = Boolean(selected && item.id !== selected);
      if (canView) {
        readDiagnostics();
        if (watching.has(item.id)) watch.click();
      }
    }
    select(selected, play);
  }
  async function refresh(play = false) {
    const id = ++refreshId;
    try {
      const response = await request('/api/phone-cameras');
      const data = await response.json();
      if (!dialog.open || id !== refreshId) return;
      const scoped = streamIds ? data.items.filter(item => item.can_view && streamIds.has(item.id)) : data.items;
      const unchanged = JSON.stringify(items) === JSON.stringify(scoped);
      items = scoped;
      get('invite').hidden = !data.enabled || !['operator', 'admin'].includes(state.role);
      say(data.enabled ? (items.length ? '' : 'Смартфоны ещё не подключены.') : 'Подключение смартфонов выключено в настройках сервера.');
      if (selected && !items.some(item => item.id === selected)) {
        say('Выбранная камера недоступна.');
        selected = null;
        play = false;
      }
      if (!unchanged || cards.size !== items.length) await render(play);
      else select(selected, play);
    } catch (error) {if (dialog.open && id === refreshId) say(error.message);}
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
  get('grid').onclick = () => select(null, true);
  function resetConsole() {
    generation++;
    refreshId++;
    stopViews();
    get('streams').replaceChildren();
    clearTimeout(expiry);
    get('result').replaceChildren();
    get('result').hidden = true;
  }
  dialog.addEventListener('close', () => {if (!dialog.open) resetConsole();});
  window.PhoneConsole = {
    statusLabel,
    open(id = null, onJournal = null, playAll = false, allowedIds = null) {
      selected = id;
      journal = onJournal;
      streamIds = Array.isArray(allowedIds) ? new Set(allowedIds) : null;
      if (!dialog.open) {
        resetConsole();
        say('Загружаем список камер…');
        dialog.showModal();
      } else select(id);
      refresh(Boolean(id) || playAll);
    },
    close() {if (dialog.open) dialog.close();},
  };
})();
