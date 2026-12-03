(() => {
  'use strict';
  const get = id => document.getElementById('phone-' + id);
  const key = 'ylg-phone-device-v1';
  const status = text => {get('status').textContent = text;};
  let device, stream, session, abort, wake, requested = false, reconnect, failures = 0;
  let starting = false, acquiringWake = false, generation = 0;
  let locating = false, hasPublished = false;
  function controls() {
    get('permission').disabled = !device || requested;
    get('lens').disabled = !device || requested;
    get('start').disabled = !stream || requested;
    get('stop').disabled = !requested && !stream;
    get('location-option').hidden = !hasPublished;
    get('location').disabled = !hasPublished || locating;
  }
  function save() {
    try {localStorage.setItem(key, JSON.stringify(device));} catch {}
  }
  const locationPath = camera => '/api/phone-cameras/' + encodeURIComponent(camera.camera_id) + '/location';
  async function keepScreenAwake() {
    if (!requested || acquiringWake || (wake && !wake.released) ||
        !navigator.wakeLock || document.visibilityState !== 'visible') return;
    const attempt = generation;
    acquiringWake = true;
    try {
      const lock = await navigator.wakeLock.request('screen');
      if (!requested || attempt !== generation) await lock.release();
      else wake = lock;
    } catch {} finally {acquiringWake = false;}
  }
  function retry() {
    clearTimeout(reconnect);
    if (!requested) return;
    if (!navigator.onLine) {
      status('Нет сети. Ожидаем восстановления…');
      return;
    }
    status(failures >= 3
      ? 'Не удаётся передать видео. Проверьте, что телефон и сервер в одной сети Wi-Fi. Повторяем подключение…'
      : 'Связь потеряна. Восстанавливаем соединение…');
    reconnect = setTimeout(start, Math.min(10000, 1200 * (2 ** Math.min(4, failures++))));
  }
  async function camera() {
    try {PhoneRTC.supportedCodecs();}
    catch (error) {status(error.message); return;}
    if (!navigator.mediaDevices?.getUserMedia) {
      status('Для камеры нужен защищённый HTTPS-адрес и современный браузер.');
      return;
    }
    get('permission').disabled = true;
    stream?.getTracks().forEach(track => track.stop());
    stream = null;
    try {
      const attempt = generation;
      const acquired = await navigator.mediaDevices.getUserMedia({audio: false, video: {
        facingMode: {ideal: get('lens').value}, width: {ideal: 1280, max: 1280},
        height: {ideal: 720, max: 720}, frameRate: {ideal: 15, max: 15},
      }});
      if (attempt !== generation) {acquired.getTracks().forEach(track => track.stop()); return;}
      stream = acquired;
      get('preview').srcObject = stream;
      status('Камера готова. Начните трансляцию.');
    } catch (error) {
      status(error.name === 'NotAllowedError' ? 'Разрешите камеру в настройках браузера и повторите.' :
        'Камера недоступна. Проверьте объектив и разрешения.');
    } finally {controls();}
  }
  async function start() {
    if (starting) {retry(); return;}
    if (!requested) return;
    if (!navigator.onLine) {retry(); return;}
    starting = true;
    const attempt = generation;
    requested = true;
    void keepScreenAwake();
    controls();
    status('Подключаем видеопоток…');
    try {
      await session?.close();
      if (device.session) {
        await PhoneRTC.remove(device.session, device.token);
        delete device.session;
        save();
      }
      if (!requested || attempt !== generation) return;
      const previousTrack = stream?.getVideoTracks()[0];
      if (!previousTrack || previousTrack.readyState !== 'live' || previousTrack.muted) await camera();
      if (!requested || attempt !== generation) return;
      const track = stream?.getVideoTracks()[0];
      if (!track) {retry(); return;}
      abort = new AbortController();
      const result = await PhoneRTC.connect({id: device.camera_id, token: device.token,
        track, signal: abort.signal,
        onState: state => {
          if (!requested || attempt !== generation) return;
          if (state === 'connected') {
            status('Соединение установлено. Ждём отправки кадров…');
          } else if (state === 'media-flowing') {
            clearTimeout(reconnect); failures = 0; status('LIVE · Трансляция идёт');
            hasPublished = true;
            controls();
          } else if (['failed', 'disconnected'].includes(state)) retry();
        }});
      if (!requested || attempt !== generation) {await result.close(); return;}
      session = result;
      device.session = result.location;
      save();
    } catch (error) {
      if (attempt !== generation) return;
      if (error instanceof PhoneRTC.UnsupportedBrowser) {
        await stop(false);
        status(error.message);
      } else if (error.status === 401 || error.status === 404) {
        await stop(false);
        status('Подключение отозвано. Отсканируйте новый QR-код.');
      } else if (requested) retry();
    } finally {starting = false;}
  }
  async function stop(show = true) {
    generation++;
    requested = false;
    hasPublished = false;
    clearTimeout(reconnect);
    abort?.abort();
    stream?.getTracks().forEach(track => track.stop());
    stream = null;
    get('preview').srcObject = null;
    const closing = session?.close().then(() => true, () => false);
    await wake?.release().catch(() => {});
    wake = null;
    const closed = await closing;
    session = null;
    if (closed && device) {delete device.session; save();}
    if (show) status('Трансляция остановлена.');
    controls();
  }
  async function init() {
    const invitation = location.hash.slice(1);
    if (invitation) history.replaceState(null, '', location.pathname + location.search);
    try {
      if (invitation) {
        const response = await PhoneRTC.checked(await fetch('/api/phone-cameras/claim', {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token: invitation}),
        }));
        device = await response.json();
        save();
      } else {
        device = JSON.parse(localStorage.getItem(key) || 'null');
      }
      if (!device) {status('Откройте ссылку из QR-кода в разделе «Камеры и карта».'); return;}
      get('camera').textContent = 'Камера ' + device.camera_id;
      status('Разрешите доступ к камере.');
      controls();
    } catch (error) {status(error.message);}
  }
  get('permission').onclick = camera;
  get('lens').onchange = () => {if (stream) camera();};
  get('start').onclick = () => {requested = true; start();};
  get('stop').onclick = () => stop();
  get('location').onclick = async () => {
    if (!hasPublished || locating) return;
    const result = get('location-status');
    if (!navigator.geolocation) {result.textContent = 'Браузер не поддерживает передачу геопозиции.';return;}
    const selected = device;
    locating = true; controls(); result.textContent = 'Запрашиваем геопозицию…';
    try {
      const position = await new Promise((resolve, reject) => navigator.geolocation.getCurrentPosition(resolve, reject,
        {maximumAge: 0, timeout: 12000}));
      if (device !== selected) return;
      const {latitude, longitude} = position.coords;
      const response = await PhoneRTC.checked(await fetch(locationPath(selected), {
        method:'PUT', headers:{'Authorization':'Bearer '+selected.token,'Content-Type':'application/json'},
        body:JSON.stringify({latitude,longitude}), signal:AbortSignal.timeout(8000),
      }));
      const value = await response.json();
      result.textContent = value.monitoring_enabled ? 'Координаты сохранены. Включён контроль связи камеры.' : 'Координаты сохранены. Мониторинг выключен администратором.';
    } catch (error) {
      result.textContent = error.code === 1 ? 'Разрешите геопозицию для сайта и повторите.' :
        error.code === 2 || error.code === 3 ? 'Не удалось получить координаты. Повторите попытку.' : error.message;
    } finally {locating = false; controls();}
  };
  addEventListener('offline', retry);
  addEventListener('online', () => {if (requested) retry();});
  document.addEventListener('visibilitychange', () => {
    if (!requested || document.visibilityState !== 'visible') return;
    void keepScreenAwake();
    const track = stream?.getVideoTracks()[0];
    if (!track || track.readyState !== 'live' || track.muted) retry();
  });
  addEventListener('pagehide', () => {stop(false);});
  init();
})();
