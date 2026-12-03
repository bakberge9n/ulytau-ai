"""Exercise phone publishing and recovery in Edge with synthetic RTC and HTTP."""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
CAMERA = "PHONE-AbCdEf1234567890"
SESSION = f"/api/phone-cameras/{CAMERA}/whip/AbCdEf123456789012345678"
DEVICE_FIXTURE = """
window.publishing = true;
window.locks = [];
window.visibility = 'visible';
Object.defineProperty(document, 'visibilityState', {get: () => window.visibility});
Object.defineProperty(navigator, 'wakeLock', {value: {async request() {
  const lock = {released: false, async release() {this.released = true;}};
  window.locks.push(lock);
  return lock;
}}});
Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {value: async () =>
  document.createElement('canvas').captureStream(15)});
window.RTCRtpSender = {getCapabilities: () => ({codecs: [{mimeType: 'video/H264'}]})};
window.RTCPeerConnection = class extends EventTarget {
  constructor() {
    super();
    this.iceGatheringState = 'complete';
    this.bytes = 0;
  }
  addTransceiver() {return {sender: {getParameters: () => ({})}};}
  async createOffer() {return {sdp: 'fixture'};}
  async setLocalDescription(value) {this.localDescription = value;}
  async setRemoteDescription() {
    this.connectionState = 'connected';
    this.onconnectionstatechange();
  }
  async getStats() {
    if (window.publishing) this.bytes += 1000;
    return new Map([['video', {type: 'outbound-rtp', kind: 'video', bytesSent: this.bytes}]]);
  }
  close() {this.connectionState = 'closed';}
};
"""


def run(executable):
    claims, offers = [], []

    def respond(route):
        path = route.request.url.split("?", 1)[0].removeprefix("https://phone.invalid")
        if path == "/app/phone.html":
            route.fulfill(path=FRONTEND / "phone.html", content_type="text/html")
        elif path in {"/app/phone.js", "/app/phone-rtc.js", "/app/phone.css"}:
            route.fulfill(path=FRONTEND / Path(path).name)
        elif path == "/api/phone-cameras/claim":
            claims.append(route.request.post_data_json)
            route.fulfill(json={"camera_id": CAMERA, "token": "fixture"})
        elif path == f"/api/phone-cameras/{CAMERA}/whip" and route.request.method == "POST":
            offers.append(path)
            route.fulfill(status=201, headers={"Location": SESSION}, body="fixture")
        else:
            route.fulfill(status=204)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=executable)
        page = browser.new_page()
        page.clock.install()
        page.add_init_script(DEVICE_FIXTURE)
        page.route("https://phone.invalid/**", respond)
        page.goto("https://phone.invalid/app/phone.html#fixture-invite")
        page.locator("#phone-permission").click()
        page.evaluate("publishing = false")
        page.locator("#phone-start").click()
        expect(page.locator("#phone-status")).to_contain_text("Ждём отправки кадров")
        page.clock.run_for(3000)
        expect(page.locator("#phone-status")).not_to_contain_text("LIVE")
        page.evaluate("publishing = true")
        page.clock.run_for(2000)
        expect(page.locator("#phone-status")).to_contain_text("LIVE")
        page.wait_for_function("locks.length === 1")
        page.clock.run_for(6 * 60 * 1000)
        assert len(offers) == 1 and len(claims) == 1
        page.evaluate("""async () => {
            await locks[0].release();
            visibility = 'hidden';
            document.dispatchEvent(new Event('visibilitychange'));
            visibility = 'visible';
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_function("locks.length === 2")
        page.evaluate("publishing = false")
        page.clock.run_for(22000)
        expect(page.locator("#phone-status")).to_contain_text("Восстанавливаем")
        page.evaluate("publishing = true")
        page.clock.run_for(4000)
        expect(page.locator("#phone-status")).to_contain_text("LIVE")
        assert len(offers) == 2 and len(claims) == 1
        page.locator("#phone-stop").click()
        expect(page.locator("#phone-status")).to_contain_text("остановлена")
        assert page.evaluate("locks[1].released")
        browser.close()
    print("Six minutes of mock publishing, screen-lock reacquisition, media-stall reconnect and explicit stop passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium")
    run(parser.parse_args().chromium)
