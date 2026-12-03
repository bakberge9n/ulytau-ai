/* Media stays in WebRTC. Fetch carries only authenticated signaling. */
(() => {
  'use strict';
  const api = (id, direction) => '/api/phone-cameras/' + encodeURIComponent(id) + '/' + direction;
  class UnsupportedBrowser extends Error {}
  function supportedCodecs() {
    if (typeof globalThis.RTCPeerConnection !== 'function' ||
        typeof globalThis.AbortSignal?.any !== 'function' ||
        typeof globalThis.AbortSignal?.timeout !== 'function') {
      throw new UnsupportedBrowser('Для видеосвязи нужен современный браузер с поддержкой WebRTC.');
    }
    const codecs = (globalThis.RTCRtpSender?.getCapabilities?.('video')?.codecs || [])
      .filter(codec => codec.mimeType.toLowerCase() === 'video/h264');
    if (!codecs.length) throw new UnsupportedBrowser('Этот браузер не поддерживает WebRTC H.264.');
    return codecs;
  }
  async function checked(response) {
    if (!response.ok) {
      const value = await response.json().catch(() => ({}));
      const error = new Error(typeof value.detail === 'string' ? value.detail : 'Ошибка видеосвязи (' + response.status + ')');
      error.status = response.status;
      throw error;
    }
    return response;
  }
  function servers(link) {
    return Array.from((link || '').matchAll(/<((?:stun|stuns|turn|turns):[^<> ]+)>\s*;\s*rel="ice-server"([^<]*)/gi), match => {
      const values = {};
      for (const value of match[2].matchAll(/\b(username|credential)="((?:[^"\\]|\\.)*)"/g)) {
        values[value[1]] = value[2].replace(/\\(.)/g, '$1');
      }
      return {urls: match[1], ...values};
    });
  }
  function collected(peer) {
    return new Promise(resolve => {
      function complete() {
        if (peer.iceGatheringState === 'complete') finish();
      }
      function finish() {
        peer.removeEventListener('icegatheringstatechange', complete);
        clearTimeout(timeout);
        resolve();
      }
      const timeout = setTimeout(finish, 6500);
      peer.addEventListener('icegatheringstatechange', complete);
      complete();
    });
  }
  async function remove(location, token) {
    if (!/^\/api\/phone-cameras\/PHONE-[\w-]{16}\/(whip|whep)\/[\w-]{24}$/.test(location || '')) return;
    const response = await fetch(location, {method: 'DELETE', headers: {Authorization: 'Bearer ' + token},
      keepalive: true, signal: AbortSignal.timeout(6000)});
    if (response.status !== 404) await checked(response);
  }
  async function connect({id, token, track, video, onState = () => {}, onPlaybackBlocked = () => {}, signal}) {
    const codecs = supportedCodecs();
    signal = AbortSignal.any([signal, AbortSignal.timeout(20000)]);
    const direction = track ? 'whip' : 'whep';
    const url = api(id, direction);
    const headers = {Authorization: 'Bearer ' + token};
    const options = await checked(await fetch(url, {method: 'OPTIONS', headers, signal}));
    const peer = new RTCPeerConnection({iceServers: servers(options.headers.get('Link'))});
    let location, closed = false, heartbeat, publisherWatch;
    async function close() {
      if (!closed) {
        closed = true;
        clearInterval(heartbeat);
        clearInterval(publisherWatch);
        peer.close();
        if (video) video.srcObject = null;
      }
      if (location) await remove(location, token);
    }
    try {
      const transceiver = peer.addTransceiver(track || 'video', {direction: track ? 'sendonly' : 'recvonly'});
      if (transceiver.setCodecPreferences) transceiver.setCodecPreferences(codecs);
      if (track) {
        const params = transceiver.sender.getParameters();
        if (params.encodings?.length) {
          params.encodings[0].maxBitrate = 1200000;
          params.encodings[0].maxFramerate = 15;
          await transceiver.sender.setParameters(params).catch(() => {});
        }
      }
      if (video) peer.ontrack = event => {
        video.srcObject = event.streams[0] || new MediaStream([event.track]);
        video.play().catch(error => {if (!closed && error.name === 'NotAllowedError') onPlaybackBlocked();});
      };
      peer.onconnectionstatechange = () => onState(peer.connectionState);
      await peer.setLocalDescription(await peer.createOffer());
      await collected(peer);
      const response = await checked(await fetch(url, {
        method: 'POST', headers: {...headers, 'Content-Type': 'application/sdp'},
        body: peer.localDescription.sdp, signal,
      }));
      location = response.headers.get('Location');
      if (!location) throw new Error('Сервер не создал видеосессию.');
      await peer.setRemoteDescription({type: 'answer', sdp: await response.text()});
      heartbeat = setInterval(async () => {
        try {
          const result = await fetch(location, {method: 'PUT', headers, signal: AbortSignal.timeout(6000)});
          if ([401, 404].includes(result.status) && !closed) {
            await close().catch(() => {});
            onState('failed');
          }
        } catch {}
      }, 12000);
      if (track) {
        let lastBytes = 0, lastProgress = performance.now(), reportedFlow = false;
        publisherWatch = setInterval(async () => {
          if (closed) return;
          if (document.visibilityState !== 'visible' || !navigator.onLine) {
            lastProgress = performance.now();
            return;
          }
          if (peer.connectionState === 'connected') {
            const media = await diagnostics().catch(() => null);
            if (closed) return;
            const bytes = media?.bytesSent;
            if (Number.isFinite(bytes) && bytes > lastBytes) {
              lastProgress = performance.now();
              if (!reportedFlow) {
                reportedFlow = true;
                onState('media-flowing');
              }
            }
            if (Number.isFinite(bytes)) lastBytes = bytes;
          }
          if (performance.now() - lastProgress < 18000) return;
          await close().catch(() => {});
          onState('failed');
        }, 1000);
      }
      async function diagnostics() {
        const rows = Array.from((await peer.getStats()).values());
        const media = rows.find(row => row.type === (track ? 'outbound-rtp' : 'inbound-rtp') &&
          (row.kind || row.mediaType) === 'video');
        const transport = rows.find(row => row.type === 'transport' && row.selectedCandidatePairId);
        const pair = rows.find(row => row.id === transport?.selectedCandidatePairId);
        return {
          bytesSent: media?.bytesSent,
          bytesReceived: media?.bytesReceived, framesReceived: media?.framesReceived,
          framesDecoded: media?.framesDecoded, framesPerSecond: media?.framesPerSecond,
          localCandidateType: rows.find(row => row.id === pair?.localCandidateId)?.candidateType,
          remoteCandidateType: rows.find(row => row.id === pair?.remoteCandidateId)?.candidateType,
          roundTripSeconds: pair?.currentRoundTripTime,
        };
      }
      return {close, location, diagnostics};
    } catch (error) {
      await close().catch(() => {});
      throw error;
    }
  }
  window.PhoneRTC = {connect, remove, checked, supportedCodecs, UnsupportedBrowser};
})();
