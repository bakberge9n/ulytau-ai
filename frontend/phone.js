(() => {
  'use strict';
  const get = id => document.getElementById('phone-' + id);
  const key = 'ylg-phone-device-v1';
  const status = text => {get('status').textContent = text;};
  let device, stream, session, abort, wake, requested = false, reconnect, failures = 0;
  let starting = false, generation = 0;
  let locating = false;
  function controls() {
    get('permission').disabled = !device || requested;
    get('lens').disabled = !device || requested;
    get('start').disabled = !stream || requested;
    get('stop').disabled = !requested && !stream;
    get('location').disabled = !device || locating;
  }
  function save() {
    try {localStorage.setItem(key, JSON.stringify(device));} catch {}
  }
  const locationPath = camera => '/api/phone-cameras/' + encodeURIComponent(camera.camera_id) + '/location';
  async function showLocationOption(camera) {
    try {
      const response = await fetch(locationPath(camera), {headers:{Authorization:'Bearer '+camera.token},
        signal:AbortSignal.timeout(4000), cache:'no-store'});
      get('location-option').hidden = device !== camera || response.status !== 204;
    } catch {}
  }
  function retry() {
    clearTimeout(reconnect);
    if (!requested) return;
    if (!navigator.onLine) {
      status('Нет сети. Ожидаем восстановления…');
      return;
    }
    status('Связь потеряна. Восстанавливаем соединение…');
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
      stream = await navigator.mediaDevices.getUserMedia({audio: false, video: {
        facingMode: {ideal: get('lens').value}, width: {ideal: 1280, max: 1280},
        height: {ideal: 720, max: 720}, frameRate: {ideal: 15, max: 15},
      }});
      get('preview').srcObject = stream;
      status('Камера готова. Начните трансляцию.');
    } catch (error) {
      status(error.name === 'NotAllowedError' ? 'Разрешите камеру в настройках браузера и повторите.' :
        'Камера недоступна. Проверьте объектив и разрешения.');
    } finally {controls();}
  }
  async function start() {
    if (starting) {retry(); return;}
    if (!stream) return;
    if (!navigator.onLine) {retry(); return;}
    starting = true;
    const attempt = generation;
    requested = true;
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
      abort = new AbortController();
      const result = await PhoneRTC.connect({id: device.camera_id, token: device.token,
        track: stream.getVideoTracks()[0], signal: abort.signal,
        onState: state => {
          if (!requested || attempt !== generation) return;
          if (state === 'connected') {
            clearTimeout(reconnect); failures = 0; status('LIVE · Трансляция идёт');
          } else if (['failed', 'disconnected'].includes(state)) retry();
        }});
      if (!requested || attempt !== generation) {await result.close(); return;}
      session = result;
      device.session = result.location;
      save();
      if ('wakeLock' in navigator && document.visibilityState === 'visible' && !wake?.released && !wake) {
        wake = await navigator.wakeLock.request('screen').catch(() => null);
      }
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
    if (invitation) history.replaceState(null, '', location.pathname);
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
      showLocationOption(device);
    } catch (error) {status(error.message);}
  }
  get('permission').onclick = camera;
  get('lens').onchange = () => {if (stream) camera();};
  get('start').onclick = () => {requested = true; start();};
  get('stop').onclick = () => stop();
  get('location').onclick = async () => {
    if (!device || locating) return;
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
  addEventListener('pagehide', () => {stop(false);});
  init();
})();
