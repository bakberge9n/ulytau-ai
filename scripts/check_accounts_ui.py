"""Real multiuser browser acceptance against a disposable production-mode API.

Only synthetic credentials and camera metadata are used. No worker, dispatcher,
camera stream or real recipient is started; nonlocal network calls are blocked.
--preflight-only checks the real API but never claims browser execution.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_SERVER = r'''
import socket, sys
sys.path.insert(0, sys.argv[1])
from backend.app.main import app
import uvicorn
original_connect = socket.socket.connect
def local_only(sock, address):
    if isinstance(address, tuple) and address[0] not in {"127.0.0.1", "localhost", "::1"}:
        raise AssertionError("External transport is blocked in the accounts fixture")
    return original_connect(sock, address)
socket.socket.connect = local_only
uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[2]), log_level="warning")
'''


def run(chromium: str | None = None, screenshots: Path | None = None, preflight_only: bool = False) -> None:
    checks: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ulytau-accounts-ui-") as directory:
        work = Path(directory)
        config_path = work / "settings.json"
        config = json.loads((ROOT / "config/settings.json").read_text(encoding="utf-8"))
        config.pop("accounts", None)
        config["cameras"] = [{"id": "SYN-ACCOUNT-01", "address": "Synthetic regional camera; no physical device",
            "role": "yellow_line", "fps_process": 5, "enabled": True, "monitoring_enabled": False,
            "maintenance": False, "latitude": 47.804, "longitude": 67.714}]
        config["zones"] = []
        config["notifications"] = {"telegram_enabled": False, "gmail_enabled": False, "whatsapp_enabled": False,
            "email_enabled": False, "recipients": {"telegram": [], "gmail": [], "whatsapp": []},
            "whatsapp": {"template_name": "", "language": "ru"}}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        wrapper = work / "fixture_server.py"
        wrapper.write_text(FIXTURE_SERVER, encoding="utf-8")
        env = dict(os.environ, ULYTAU_ENV="production", ULYTAU_CONFIG=str(config_path), ULYTAU_DB=str(work / "test.sqlite3"),
            ULYTAU_RUNTIME=str(work / "runtime"), ULYTAU_FRAMES=str(work / "frames"),
            ULYTAU_SECRET="synthetic-accounts-browser-secret-never-for-deployment",
            ULYTAU_ADMIN_PW="synthetic-accounts-admin-password", ULYTAU_OPERATOR_PW="synthetic-accounts-operator-password",
            ULYTAU_INSPECTOR_PW="synthetic-accounts-inspector-password", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
            GMAIL_USERNAME="", GMAIL_APP_PASSWORD="", SMTP_PASSWORD="", WHATSAPP_ACCESS_TOKEN="", WHATSAPP_PHONE_NUMBER_ID="", WHATSAPP_API_VERSION="")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0)); port = available.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"

        def api(path, token=None, payload=None, method=None, revision=None):
            headers = {"Content-Type": "application/json"}
            if token: headers["Authorization"] = "Bearer " + token
            if revision: headers["If-Match"] = revision
            req = urllib.request.Request(origin + path, headers=headers, method=method,
                data=json.dumps(payload).encode() if payload is not None else None)
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response), response.headers.get("ETag")

        def rejected(status, path, token=None, payload=None, method=None, revision=None):
            try:
                api(path, token, payload, method, revision)
                raise AssertionError(f"Expected HTTP {status} for {method or 'GET'} {path}")
            except urllib.error.HTTPError as error:
                assert error.code == status, (status, error.code, path)

        passwords = {name: f"synthetic-account-{name}-password" for name in
                     ("dispatch_a", "dispatch_b", "reviewer_a", "reviewer_b", "supervisor_b", "supervisor_c")}

        def token_for(name, password=None):
            return api("/api/login", payload={"username": name, "password": password or passwords[name]})[0]["token"]

        with (work / "server.log").open("w+", encoding="utf-8") as log:
            server = subprocess.Popen([sys.executable, str(wrapper), str(ROOT), str(port)], cwd=ROOT, env=env,
                                      stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0)
            try:
                for _ in range(100):
                    try:
                        api("/api/health"); break
                    except OSError:
                        if server.poll() is not None: raise RuntimeError("Synthetic accounts API exited")
                        time.sleep(.1)
                else: raise RuntimeError("Synthetic accounts API did not start")
                admin = token_for("admin", env["ULYTAU_ADMIN_PW"])
                initial, revision = api("/api/admin/users", admin)
                assert not initial["managed"] and len(initial["users"]) == 3
                for name, password in passwords.items():
                    role = "operator" if name.startswith("dispatch") else "inspector" if name.startswith("reviewer") else "admin"
                    result, revision = api("/api/admin/users", admin,
                        {"username": name, "display_name": "Synthetic " + name, "role": role, "enabled": True, "password": password}, "POST", revision)
                    assert result["user"]["role"] == role
                directory_data, revision = api("/api/admin/users", admin)
                assert directory_data["managed"] and len(directory_data["users"]) == 9
                assert "password" not in json.dumps(directory_data).lower()
                tokens = {name: token_for(name) for name in passwords}
                admin = tokens["supervisor_b"]
                for name, token in tokens.items():
                    identity, _ = api("/api/me", token)
                    assert identity["username"] == name
                    inventory, _ = api("/api/cameras", token)
                    atlas, _ = api("/api/map/cameras", token)
                    assert inventory["total"] == atlas["total"] == 1
                    assert "stream_url" not in json.dumps(atlas)
                    if identity["role"] != "admin":
                        rejected(403, "/api/admin/users", token)
                        rejected(403, "/api/admin/users", token, {"username": "blocked", "display_name": "Forbidden",
                            "role": "admin", "enabled": True, "password": "synthetic-blocked-password"}, "POST", revision)
                        rejected(403, "/api/settings", token, {"yellow_line": {"cure_sec": 999}}, "PUT", revision)
                checks.append("api_two_named_users_per_role_private_accounts_legacy_migration_camera_map_read_and_write_permissions")
                if preflight_only:
                    print(json.dumps({"result": "api_preflight_passed", "checks": checks, "browser_executed": False,
                                      "external_messages_sent": False}, indent=2)); return

                with sync_playwright() as playwright:
                    launch = {"headless": True}
                    if chromium: launch["executable_path"] = chromium
                    browser = playwright.chromium.launch(**launch)
                    context = browser.new_context(viewport={"width": 1440, "height": 1100}, timezone_id="Asia/Qyzylorda")
                    external = []
                    def local_route(route):
                        if route.request.url.startswith(origin + "/"): route.continue_()
                        else: external.append(route.request.url); route.abort()
                    context.route("**/*", local_route)
                    page = context.new_page(); errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin + "/")

                    def login(name, password=None):
                        page.locator("#username").fill(name); page.locator("#password").fill(password or passwords[name]); page.locator("#loginButton").click()
                        expect(page.locator("#dashboard")).to_be_visible(); expect(page.locator("#roleWorkspace")).not_to_be_empty()
                        expect(page.locator("#userLabel")).to_contain_text(name)

                    def users():
                        page.locator("#tab-settings").click(); page.locator("#tab-users").click(); expect(page.locator("#accountsAdd")).to_be_enabled()

                    def edit(name):
                        page.locator(f'[data-edit-account="{name}"]').click(); expect(page.locator("#accountUsername")).to_have_value(name)

                    def save():
                        page.locator("#accountSave").click(); expect(page.locator("#accountsNotice")).to_contain_text("сохранены"); expect(page.locator("#accountSave")).to_be_enabled()

                    def directory_now(): return api("/api/admin/users", admin)

                    def reload_saved():
                        page.locator("#accountForm").get_by_role("button", name="Загрузить сохранённое").click()
                        expect(page.locator("#accountsNotice")).to_contain_text("Загружены сохранённые")

                    def no_secrets_in_app():
                        assert page.evaluate("Array.from(document.querySelectorAll('[data-account-secret]')).every(el => !el.value)")
                        assert page.evaluate("localStorage.length === 0 && sessionStorage.length === 0")

                    def snap(name):
                        if not screenshots: return
                        screenshots.mkdir(parents=True, exist_ok=True)
                        page.evaluate("async () => {await document.fonts.ready; scrollTo(0,0); await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame);}")
                        metrics = page.evaluate("""() => {const main=document.querySelector('main.shell'),footer=main.querySelector('footer.footer');return {height:document.documentElement.scrollHeight,width:document.documentElement.scrollWidth,viewport:innerWidth,viewport_height:innerHeight,footer_bottom:footer.getBoundingClientRect().bottom+scrollY,padding:parseFloat(getComputedStyle(main).paddingBottom)}}""")
                        assert metrics["width"] <= metrics["viewport"] + 1, metrics
                        assert abs(metrics["height"] - max(metrics["viewport_height"], metrics["footer_bottom"] + metrics["padding"])) <= 2, metrics
                        png = page.screenshot(path=str(screenshots / name), full_page=True); metrics["png_height"] = int.from_bytes(png[20:24], "big")
                        assert abs(metrics["png_height"] - metrics["height"]) <= 2, metrics
                        (screenshots / (Path(name).stem + ".layout.json")).write_text(json.dumps(metrics, indent=2), encoding="utf-8")

                    for name, view in (("dispatch_a", "operatorOverview"), ("reviewer_a", "casesView"), ("supervisor_b", "operatorOverview")):
                        login(name); expect(page.locator("#" + view)).to_be_visible()
                        if name == "reviewer_a":
                            expect(page.locator("#caseMode")).to_have_value("current")
                            expect(page.locator("#roleWorkspace")).to_contain_text("Сотрудник по оформлению штрафов")
                        if name != "supervisor_b":
                            for tab in ("users", "team", "settings"): expect(page.locator("#tab-" + tab)).to_be_hidden()
                        page.locator("#tab-cameras").click(); expect(page.locator("#camerasView")).to_be_visible()
                        expect(page.locator("#regionalMapHost")).to_be_hidden()
                        page.locator("#tab-map").click()
                        expect(page.locator("#regionalMapHost")).to_be_visible()
                        page.locator("#logoutButton").click(); no_secrets_in_app()
                    checks.append("role_specific_default_workspaces_personal_identity_all_role_cameras_and_map")

                    # Invalid or unsupported fragments must not suppress a role's
                    # landing page; a supported numeric link keeps its priority.
                    for fragment, name, view in (("#/cases/123", "reviewer_a", "casesView"),
                            ("#/violations/not-a-number", "supervisor_b", "operatorOverview"),
                            ("#/parkings/99999999999999999999", "supervisor_b", "operatorOverview")):
                        page.evaluate("fragment => history.replaceState(null, '', location.pathname + fragment)", fragment)
                        login(name); expect(page.locator("#" + view)).to_be_visible()
                        expect(page.locator("#recordDialog")).not_to_be_visible(); page.locator("#logoutButton").click()
                    page.evaluate("history.replaceState(null, '', location.pathname + '#/violations/765432')")
                    login("reviewer_a"); expect(page.locator("#recordDialog")).to_be_visible()
                    expect(page.locator("#recordTitle")).to_have_text("Карточка №765432")
                    page.locator("#closeCardButton").click(); page.locator("#logoutButton").click()
                    checks.append("unsupported_malformed_unsafe_hashes_keep_role_defaults_valid_record_link_takes_priority")

                    login("dispatch_a")
                    held_auth = []
                    def delayed_unauthorized(route):
                        # Produce an actual 401 from the API, then deliver it
                        # after a different person has completed a new login.
                        headers = dict(route.request.headers, authorization="Bearer synthetic-invalid-token")
                        response = route.fetch(headers=headers); assert response.status == 401
                        held_auth.append((route, response))
                    page.route("**/api/me?stale_session=1", delayed_unauthorized)
                    page.evaluate("""() => {window.oldSessionResult = 'pending';
                        void request('/api/me?stale_session=1').then(() => {window.oldSessionResult='resolved';})
                            .catch(error => {window.oldSessionResult=error.name;});}""")
                    page.locator("#logoutButton").click(); login("reviewer_a")
                    assert len(held_auth) == 1
                    held_auth[0][0].fulfill(response=held_auth[0][1])
                    page.wait_for_function("window.oldSessionResult === 'AbortError'")
                    expect(page.locator("#dashboard")).to_be_visible(); expect(page.locator("#userLabel")).to_contain_text("reviewer_a")
                    expect(page.locator("#casesView")).to_be_visible()
                    page.unroute("**/api/me?stale_session=1", delayed_unauthorized); page.locator("#logoutButton").click()

                    held_settings = []
                    def delayed_settings(route):
                        if not held_settings:
                            held_settings.append((route, route.fetch()))
                        else: route.continue_()
                    login("dispatch_a")
                    page.route("**/api/settings", delayed_settings)
                    with page.expect_request("**/api/settings"):
                        page.evaluate("() => { void loadSettings().catch(() => {}); }")
                    page.locator("#logoutButton").click(); login("reviewer_a"); assert len(held_settings) == 1
                    held_settings[0][0].fulfill(response=held_settings[0][1])
                    page.wait_for_timeout(50)
                    expect(page.locator("#userLabel")).to_contain_text("reviewer_a")
                    expect(page.locator("#casesView")).to_be_visible(); expect(page.locator("#roleWorkspace")).to_contain_text("Сотрудник по оформлению штрафов")
                    page.unroute("**/api/settings", delayed_settings); page.locator("#logoutButton").click()
                    checks.append("late_401_and_previous_login_settings_response_cannot_expire_or_replace_new_person_session")

                    login("supervisor_b"); users(); edit("supervisor_b")
                    expect(page.locator("#accountRole")).to_be_disabled(); expect(page.locator("#accountEnabled")).to_be_disabled()
                    expect(page.locator("#accountDeleteStart")).to_have_count(0)
                    edit("dispatch_a"); page.locator("#accountName").fill("Unsaved operator draft")
                    edit("reviewer_a"); page.locator("#accountResetPassword").fill("synthetic-not-saved-password")
                    edit("dispatch_a"); expect(page.locator("#accountName")).to_have_value("Unsaved operator draft"); no_secrets_in_app()
                    current, etag = directory_now(); other = next(item for item in current["users"] if item["username"] == "dispatch_b")
                    api("/api/admin/users/" + other["id"], admin, {"display_name": "Changed concurrently", "role": other["role"], "enabled": True, "version": other["version"]}, "PUT", etag)
                    page.locator("#accountSave").click(); expect(page.locator("#accountsError")).to_contain_text("Черновик сохранён")
                    expect(page.locator("#accountName")).to_have_value("Unsaved operator draft")
                    page.once("dialog", lambda dialog: dialog.accept()); reload_saved()
                    expect(page.locator("#accountName")).to_have_value("Synthetic dispatch_a")
                    page.locator("#accountName").fill("Synthetic dispatcher day shift"); save()
                    assert next(item for item in directory_now()[0]["users"] if item["username"] == "dispatch_a")["display_name"] == "Synthetic dispatcher day shift"
                    checks.append("self_lockout_controls_nonsecret_per_user_drafts_password_erasure_and_stale_cas_recovery")

                    page.locator("#accountsAdd").click(); page.locator("#accountUsername").fill("shift_added")
                    page.locator("#accountName").fill('<img src=x onerror="window.accountInjected=1"> Synthetic')
                    page.locator("#accountPassword").fill("synthetic-initial-shift-password"); page.locator("#accountPasswordRepeat").fill("synthetic-initial-shift-password")
                    page.locator("#accountSave").click(); expect(page.locator("#accountsNotice")).to_contain_text("Пользователь создан")
                    expect(page.locator("#accountUsername")).to_have_value("shift_added"); expect(page.locator("#accountSave")).to_be_enabled(); no_secrets_in_app()
                    assert page.evaluate("window.accountInjected === undefined")
                    old_token = token_for("shift_added", "synthetic-initial-shift-password")
                    page.locator("#accountResetPassword").fill("synthetic-reset-shift-password"); page.locator("#accountResetRepeat").fill("synthetic-reset-shift-password")
                    page.locator("#accountResetSubmit").click(); expect(page.locator("#accountsNotice")).to_contain_text("Новый пароль установлен"); expect(page.locator("#accountSave")).to_be_enabled(); no_secrets_in_app()
                    rejected(401, "/api/me", old_token); rejected(401, "/api/login", payload={"username": "shift_added", "password": "synthetic-initial-shift-password"})
                    new_token = token_for("shift_added", "synthetic-reset-shift-password")
                    page.locator("#accountEnabled").uncheck(); save(); rejected(401, "/api/me", new_token)
                    rejected(401, "/api/login", payload={"username": "shift_added", "password": "synthetic-reset-shift-password"})
                    page.locator("#accountEnabled").check(); page.locator("#accountRole").select_option("inspector"); save()
                    restored_token = token_for("shift_added", "synthetic-reset-shift-password")
                    assert api("/api/me", restored_token)[0]["role"] == "inspector"
                    page.locator("#accountDeleteStart").click(); page.locator("#accountDeleteName").fill("shift_added")
                    page.locator("#accountDeleteSubmit").click(); expect(page.locator("#accountsNotice")).to_contain_text("Учётная запись удалена")
                    rejected(401, "/api/me", restored_token)
                    assert not any(item["username"] == "shift_added" for item in directory_now()[0]["users"])
                    checks.append("browser_create_safe_text_password_reset_disable_enable_role_change_delete_and_session_revocation")

                    page.locator("#accountsAdd").click(); page.locator("#accountUsername").fill("lost_reply")
                    page.locator("#accountName").fill("Synthetic lost response"); page.locator("#accountPassword").fill("synthetic-lost-response-password"); page.locator("#accountPasswordRepeat").fill("synthetic-lost-response-password")
                    lost = {"done": False}
                    def lost_response(route):
                        if route.request.method == "POST" and not lost["done"]:
                            response = route.fetch(); assert response.status == 201; lost["done"] = True; route.abort()
                        else: route.continue_()
                    page.route("**/api/admin/users", lost_response)
                    page.locator("#accountSave").click(); expect(page.locator("#accountsError")).to_contain_text("Не удалось подтвердить результат")
                    expect(page.locator("#accountSave")).to_be_disabled(); no_secrets_in_app(); page.unroute("**/api/admin/users", lost_response)
                    page.locator("#accountsRefresh").click(); expect(page.locator("#accountsNotice")).to_contain_text("Список обновлён")
                    assert sum(item["username"] == "lost_reply" for item in directory_now()[0]["users"]) == 1
                    page.locator("#accountsQuery").fill("lost_reply"); page.locator('#accountsFilter button[type="submit"]').click(); edit("lost_reply")
                    expect(page.locator("#accountName")).to_have_value("Synthetic lost response")
                    checks.append("committed_write_with_lost_response_requires_refresh_no_blind_duplicate_or_password_retention")

                    snap("accounts-desktop.png")
                    page.set_viewport_size({"width": 390, "height": 844}); snap("accounts-mobile.png")
                    page.set_viewport_size({"width": 1440, "height": 1100})
                    page.locator("#accountResetPassword").fill("synthetic-erased-on-logout-password")
                    page.locator("#logoutButton").click(); no_secrets_in_app()
                    assert "Synthetic lost response" not in page.content()
                    login("dispatch_b"); page.locator("#profileButton").click()
                    expect(page.locator("#accountProfileSave")).to_be_enabled(); expect(page.locator("#accountProfileDetails")).to_contain_text("dispatch_b")
                    page.locator("#accountCurrentPassword").fill(passwords["dispatch_b"]); page.locator("#accountOwnPassword").fill("synthetic-new-own-password")
                    page.locator("#accountOwnRepeat").fill("synthetic-new-own-password"); page.locator("#accountProfileSave").click()
                    expect(page.locator("#loginScreen")).to_be_visible(); expect(page.locator("#loginError")).to_contain_text("Пароль изменён"); no_secrets_in_app()
                    rejected(401, "/api/me", tokens["dispatch_b"])
                    login("dispatch_b", "synthetic-new-own-password"); expect(page.locator("#operatorOverview")).to_be_visible()
                    page.locator("#profileButton").click(); expect(page.locator("#accountProfileSave")).to_be_enabled()
                    page.locator("#accountOwnPassword").fill("synthetic-profile-clear-password"); page.locator("#accountProfileClose").click()
                    expect(page.locator("#accountProfileDialog")).not_to_be_visible(); no_secrets_in_app()
                    checks.append("responsive_layout_logout_erasure_and_nonadmin_self_password_change_revokes_prior_session")
                    assert not errors, errors
                    assert not external, external
                    browser.close()
            except Exception:
                log.flush(); log.seek(0); print(log.read(), file=sys.stderr); raise
            finally:
                if server.poll() is None:
                    if os.name == "nt":
                        server.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        server.terminate()
                try: server.wait(timeout=10)
                except subprocess.TimeoutExpired: server.kill(); server.wait(timeout=5)
    print(json.dumps({"result": "passed", "checks": checks, "passed": len(checks), "browser_executed": True,
        "fixture": "synthetic users and camera metadata; no external messages or camera streams"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--preflight-only", action="store_true")
    arguments = parser.parse_args()
    run(arguments.chromium, arguments.screenshots, arguments.preflight_only)
