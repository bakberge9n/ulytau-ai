"""Real-browser team acceptance against a temporary API and fake Telegram transport.

No real contact, camera, model or notification dispatcher is used. The API runs
with a synthetic Telegram _api stub; all other outbound server connections and
all non-local browser requests are blocked. A successful binding here is a
synthetic protocol/UI test, never evidence of real Telegram delivery.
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
import urllib.parse
import urllib.request

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
EDITABLE = ("name", "role", "enabled", "contacts", "platforms", "topics")

# Runs only in the disposable subprocess. Production modules are not modified.
FIXTURE_SERVER = r'''
import itertools, json, os, socket, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from backend.app.main import app
from backend.app.notify import telegram_binding
import uvicorn
control, calls = Path(sys.argv[3]), Path(sys.argv[4])
def fake_telegram(method, token, parameters=None):
    assert method in {"getMe", "getWebhookInfo", "getUpdates"}, "No message transport is allowed"
    with calls.open("a", encoding="utf-8") as output:
        output.write(json.dumps({"method": method}) + "\n")
    data = json.loads(control.read_text(encoding="utf-8"))
    if method == "getMe":
        return {"id": 123456789, "is_bot": True, "username": "SyntheticGuardBot"}
    if method == "getWebhookInfo":
        return {"url": ""}
    return data.get("updates", [])
telegram_binding._api = fake_telegram
# Binding rate limits have separate unit coverage. Advance only the limiter's
# monotonic clock so this UI fixture does not sleep between deliberate actions.
telegram_binding._limits.clock = itertools.count(1000, 61).__next__
connect = socket.create_connection
def local_only(address, *args, **kwargs):
    if address[0] not in {"127.0.0.1", "localhost", "::1"}:
        raise AssertionError("External server transport is blocked in the team fixture")
    return connect(address, *args, **kwargs)
socket.create_connection = local_only
@app.middleware("http")
async def synthetic_credentials(request, call_next):
    enabled = json.loads(control.read_text(encoding="utf-8")).get("token_enabled", False)
    os.environ["TELEGRAM_BOT_TOKEN"] = "123456789:" + "A" * 35 if enabled else ""
    return await call_next(request)
uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[2]), log_level="warning")
'''


def run(chromium: str | None = None, screenshots: Path | None = None, preflight_only: bool = False) -> None:
    checks: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ulytau-team-ui-") as directory:
        work = Path(directory)
        cfg, control, calls = work / "settings.json", work / "telegram.json", work / "transport.jsonl"
        config = json.loads((ROOT / "config/settings.json").read_text(encoding="utf-8"))
        config["cameras"], config["zones"] = [], []
        config["notifications"] = {
            "telegram_enabled": False, "gmail_enabled": False, "whatsapp_enabled": False, "email_enabled": False,
            "recipients": {"telegram": [], "whatsapp": [], "gmail": [{"id": "legacy-team-route", "label": "Synthetic legacy recipient",
                "target": "legacy-team@example.invalid", "topics": ["camera_offline"], "enabled": True}]},
            "whatsapp": {"template_name": "", "language": "ru"}}
        cfg.write_text(json.dumps(config), encoding="utf-8")
        control.write_text(json.dumps({"token_enabled": False, "updates": []}), encoding="utf-8")
        wrapper = work / "fixture_server.py"
        wrapper.write_text(FIXTURE_SERVER, encoding="utf-8")
        env = dict(os.environ, ULYTAU_ENV="production", ULYTAU_CONFIG=str(cfg), ULYTAU_DB=str(work / "test.sqlite3"),
                   ULYTAU_RUNTIME=str(work / "runtime"), ULYTAU_FRAMES=str(work / "frames"),
                   ULYTAU_SECRET="synthetic-team-browser-secret-never-for-deployment",
                   ULYTAU_ADMIN_PW="synthetic-team-admin-password", ULYTAU_OPERATOR_PW="synthetic-team-operator-password",
                   ULYTAU_INSPECTOR_PW="synthetic-team-inspector-password", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
                   GMAIL_USERNAME="", GMAIL_APP_PASSWORD="", SMTP_PASSWORD="", WHATSAPP_ACCESS_TOKEN="",
                   WHATSAPP_PHONE_NUMBER_ID="", WHATSAPP_API_VERSION="")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0)); port = available.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"

        def api(path, token=None, payload=None, method=None, revision=None):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            if revision:
                headers["If-Match"] = revision
            request = urllib.request.Request(origin + path, headers=headers, method=method,
                data=json.dumps(payload).encode() if payload is not None else None)
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response), response.headers.get("ETag")

        def set_transport(enabled=True, updates=None):
            temporary = work / "telegram.next.json"
            temporary.write_text(json.dumps({"token_enabled": enabled, "updates": updates or []}), encoding="utf-8")
            temporary.replace(control)

        with (work / "server.log").open("w+", encoding="utf-8") as log:
            server = subprocess.Popen([sys.executable, str(wrapper), str(ROOT), str(port), str(control), str(calls)],
                                      cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0)
            try:
                for _ in range(100):
                    try:
                        api("/api/health"); break
                    except OSError:
                        if server.poll() is not None:
                            raise RuntimeError("Synthetic team API exited")
                        time.sleep(.1)
                else:
                    raise RuntimeError("Synthetic team API did not start")
                tokens = {role: api("/api/login", payload={"username": role, "password": env[f"ULYTAU_{role.upper()}_PW"]})[0]["token"]
                          for role in ("admin", "operator", "inspector")}
                admin = tokens["admin"]
                initial, revision = api("/api/admin/team", admin)
                assert not initial["team_managed"] and len(initial["members"]) == 1
                legacy_id = initial["members"][0]["id"]
                for role in ("operator", "inspector"):
                    for method in ("GET", "POST"):
                        try:
                            api("/api/admin/team", tokens[role], {"name": "Must be forbidden"} if method == "POST" else None,
                                method, revision)
                            raise AssertionError("Team access unexpectedly permitted")
                        except urllib.error.HTTPError as error:
                            assert error.code == 403
                members = []
                for index in range(1, 14):
                    name = f"Synthetic member {index:02d}" if index != 13 else '<img src=x onerror="window.teamInjected=1"> Synthetic'
                    result, revision = api("/api/admin/team", admin,
                        {"name": name, "role": "operator", "enabled": index != 1,
                         "contacts": {"gmail": f"person{index:02d}@example.invalid"}, "platforms": ["gmail"]}, "POST", revision)
                    assert result["member"]["topics"] == ["camera_offline"]
                    members.append(result["member"])
                directory, revision = api("/api/admin/team", admin)
                assert directory["team_managed"] and len(directory["members"]) == 14
                assert any(item["id"] == legacy_id for item in directory["members"])
                api("/api/admin/notification-platforms", admin, {"telegram_enabled": True, "gmail_enabled": True,
                    "whatsapp_enabled": True, "whatsapp": {"template_name": "synthetic_team_alert", "language": "ru"}}, "PUT", revision)
                provider, _ = api("/api/admin/notifications", admin)
                assert provider["team_managed"] and not any(item["credentials_present"] for item in provider["readiness"].values())
                checks.append("api_admin_only_legacy_migration_stable_ids_offline_default_and_platform_configuration")
                assert not calls.exists(), "Fixture setup must not call a Telegram transport"
                if preflight_only:
                    print(json.dumps({"result": "api_preflight_passed", "checks": checks, "browser_executed": False,
                                      "external_messages_sent": False}, ensure_ascii=False, indent=2)); return

                with sync_playwright() as playwright:
                    launch = {"headless": True}
                    if chromium:
                        launch["executable_path"] = chromium
                    browser = playwright.chromium.launch(**launch)
                    context = browser.new_context(viewport={"width": 1440, "height": 1100}, timezone_id="Asia/Qyzylorda")
                    external = []
                    def local_route(route):
                        if route.request.url.startswith(origin + "/"):
                            route.continue_()
                        else:
                            external.append(route.request.url); route.abort()
                    context.route("**/*", local_route)
                    page = context.new_page(); errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin + "/")

                    def login(role):
                        page.locator("#username").fill(role); page.locator("#password").fill(env[f"ULYTAU_{role.upper()}_PW"])
                        page.locator("#loginButton").click(); expect(page.locator("#dashboard")).to_be_visible()
                        expect(page.locator("#roleSummary")).not_to_be_empty()

                    def filter_team(query="", role="", status="all"):
                        page.locator("#teamQuery").fill(query); page.locator("#teamRoleFilter").select_option(role)
                        page.locator("#teamStatusFilter").select_option(status); page.locator('#teamFilter button[type="submit"]').click()

                    def snap(name):
                        if not screenshots:
                            return
                        screenshots.mkdir(parents=True, exist_ok=True)
                        page.evaluate("async () => {await document.fonts.ready; scrollTo(0,0); await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame);}")
                        metrics = page.evaluate("""() => {const main=document.querySelector('main.shell'),footer=main.querySelector('footer.footer');return {height:document.documentElement.scrollHeight,width:document.documentElement.scrollWidth,viewport:innerWidth,viewport_height:innerHeight,footer_bottom:footer.getBoundingClientRect().bottom+scrollY,padding:parseFloat(getComputedStyle(main).paddingBottom)}}""")
                        assert metrics["width"] <= metrics["viewport"] + 1, metrics
                        assert abs(metrics["height"] - max(metrics["viewport_height"], metrics["footer_bottom"] + metrics["padding"])) <= 2, metrics
                        png = page.screenshot(path=str(screenshots / name), full_page=True)
                        metrics["png_height"] = int.from_bytes(png[20:24], "big")
                        assert abs(metrics["png_height"] - metrics["height"]) <= 2, metrics
                        (screenshots / (Path(name).stem + ".layout.json")).write_text(json.dumps(metrics, indent=2), encoding="utf-8")
                        print(json.dumps({"screenshot": name, "layout": metrics}), flush=True)

                    for role in ("operator", "inspector"):
                        login(role); expect(page.locator("#tab-team")).to_be_hidden(); assert "person01@example.invalid" not in page.content()
                        page.locator("#logoutButton").click()
                    login("admin"); page.locator("#tab-settings").click(); page.locator("#tab-team").click()
                    expect(page.locator("#teamRefresh")).to_be_enabled()
                    expect(page.locator("#teamList [data-team-member]")).to_have_count(12)
                    page.locator('[data-team-page="next"]').click(); expect(page.locator("#teamList [data-team-member]")).to_have_count(2)
                    page.locator('[data-team-page="previous"]').click(); expect(page.locator("#teamList [data-team-member]")).to_have_count(12)
                    filter_team("person01"); expect(page.locator("#teamList [data-team-member]")).to_have_count(1)
                    page.locator("#teamQuery").fill("person02"); page.locator("#teamRefresh").click()
                    expect(page.locator("#teamRefresh")).to_be_enabled(); expect(page.locator("#teamList")).to_contain_text("person01@example.invalid")
                    filter_team("", "operator", "disabled"); expect(page.locator("#teamList [data-team-member]")).to_have_count(1)
                    filter_team("person13"); expect(page.locator("#teamList")).to_contain_text("<img src=x")
                    assert page.evaluate("window.teamInjected === undefined")
                    filter_team(); checks.append("role_visibility_paginated_directory_applied_filters_and_safe_contact_rendering")

                    page.locator("#teamAdd").click()
                    expect(page.locator("#teamTopic-camera_offline")).to_be_checked()
                    for topic in ("camera_recovered", "violations", "parking"):
                        expect(page.locator("#teamTopic-" + topic)).not_to_be_checked()
                    expect(page.locator('#teamView input[type="password"]')).to_have_count(0)
                    page.locator("#teamName").fill("Синтетический техник"); page.locator("#teamRole").select_option("technician")
                    page.locator("#teamGmail").fill("synthetic-person@example.invalid")
                    page.locator("#teamWhatsapp").fill("8 (700) 123-45-67"); page.locator("#teamTelegram").fill("@demo_worker")
                    for channel in ("telegram", "gmail", "whatsapp"):
                        page.locator("#teamPlatform-" + channel).check()
                    page.locator("#teamSave").click(); expect(page.locator("#teamNotice")).to_contain_text("Сотрудник сохранён")
                    expect(page.locator("#teamWhatsapp")).to_have_value("+77001234567")
                    directory, _ = api("/api/admin/team", admin)
                    primary = next(item for item in directory["members"] if item["contacts"]["gmail"] == "synthetic-person@example.invalid")
                    primary_id = primary["id"]; assert primary["topics"] == ["camera_offline"]
                    filter_team("synthetic-person", "technician")
                    expect(page.locator("#teamList [data-team-member]")).to_have_count(1)
                    page.locator("#teamTelegramStart").click(); expect(page.locator("#teamEditorError")).to_contain_text("ещё не настроен")
                    expect(page.locator("#teamSave")).to_be_enabled()
                    set_transport(); page.locator("#teamRefresh").click(); expect(page.locator("#teamRefresh")).to_be_enabled()
                    page.locator("#teamTelegramStart").click(); expect(page.locator("#teamTelegramLink")).to_be_visible()
                    first_link = page.locator("#teamTelegramLink").get_attribute("href")
                    page.locator("#teamTelegram").fill("@demo_changed")
                    expect(page.locator("#teamTelegramLink")).to_be_hidden()
                    page.locator("#teamSave").click(); expect(page.locator("#teamTelegramLink")).to_have_count(0)
                    expect(page.locator("#teamSave")).to_be_enabled()
                    page.locator("#teamTelegramStart").click(); expect(page.locator("#teamTelegramLink")).to_be_visible()
                    link = page.locator("#teamTelegramLink").get_attribute("href"); assert link != first_link
                    page.locator("#teamTelegramCheck").click(); expect(page.locator("#teamNotice")).to_contain_text("Ожидается команда Start")
                    code = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)["start"][0]
                    set_transport(updates=[{"update_id": 101, "message": {"message_id": 1, "date": int(time.time()), "text": "/start " + code,
                        "from": {"id": 421001, "is_bot": False, "username": "demo_changed"},
                        "chat": {"id": 421001, "type": "private", "username": "demo_changed"}}}])
                    page.locator("#teamTelegramCheck").click(); expect(page.locator("#teamTelegramStatus")).to_contain_text("Личный чат привязан")
                    expect(page.locator("#teamTelegramLink")).to_have_count(0)
                    directory, _ = api("/api/admin/team", admin)
                    bound = next(item for item in directory["members"] if item["id"] == primary_id)
                    assert bound["telegram"]["chat_id"] == "421001" and bound["delivery"]["telegram"]["status"] == "ready"
                    assert bound["delivery"]["gmail"]["status"] == "credentials_missing"
                    snap("team-desktop.png"); page.set_viewport_size({"width": 390, "height": 844}); snap("team-mobile.png")
                    page.set_viewport_size({"width": 1440, "height": 1100})
                    page.locator("#teamTelegramReset").click(); expect(page.locator("#teamTelegramResetConfirm")).to_be_visible()
                    directory, _ = api("/api/admin/team", admin)
                    assert next(item for item in directory["members"] if item["id"] == primary_id)["telegram"]["status"] == "verified"
                    page.locator("#teamTelegramResetConfirmButton").click(); expect(page.locator("#teamNotice")).to_contain_text("Привязка Telegram сброшена")
                    directory, _ = api("/api/admin/team", admin)
                    assert next(item for item in directory["members"] if item["id"] == primary_id)["telegram"]["chat_id"] is None
                    checks.append("personal_contacts_offline_only_default_credential_warning_mock_telegram_binding_and_stale_link_removal")

                    page.locator("#teamName").fill("Локальный черновик техника")
                    filter_team("person02"); page.locator(f'[data-team-edit="{members[1]["id"]}"]').click()
                    page.locator("#teamName").fill("Другой локальный черновик")
                    page.locator("#tab-yellow").click(); page.locator("#tab-settings").click(); page.locator("#tab-team").click(); expect(page.locator("#teamRefresh")).to_be_enabled()
                    expect(page.locator("#teamName")).to_have_value("Другой локальный черновик")
                    filter_team("synthetic-person"); page.locator(f'[data-team-edit="{primary_id}"]').click()
                    expect(page.locator("#teamName")).to_have_value("Локальный черновик техника")
                    directory, revision = api("/api/admin/team", admin)
                    concurrent = next(item for item in directory["members"] if item["id"] == primary_id)
                    payload = {key: concurrent[key] for key in EDITABLE}; payload["name"] = "Сохранено другой сессией"
                    api("/api/admin/team/" + primary_id, admin, payload, "PUT", revision)
                    page.locator("#teamSave").click(); expect(page.locator("#teamEditorError")).to_contain_text("Другая сессия")
                    expect(page.locator("#teamName")).to_have_value("Локальный черновик техника")
                    page.locator("#teamReloadMember").click(); expect(page.locator("#teamReloadConfirm")).to_be_visible()
                    delayed_reads = []
                    def hold_reload(route):
                        if route.request.method == "GET":
                            delayed_reads.append(route)
                        else:
                            route.continue_()
                    context.route("**/api/admin/team", hold_reload)
                    with page.expect_request(lambda request: request.url.endswith("/api/admin/team") and request.method == "GET"):
                        page.locator("#teamReloadConfirm").get_by_role("button", name="Заменить черновик").click()
                    filter_team("person02"); page.locator(f'[data-team-edit="{members[1]["id"]}"]').click()
                    expect(page.locator("#teamName")).to_have_value("Другой локальный черновик")
                    for delayed in delayed_reads:
                        delayed.continue_()
                    context.unroute("**/api/admin/team", hold_reload)
                    expect(page.locator("#teamRefresh")).to_be_enabled()
                    expect(page.locator("#teamName")).to_have_value("Другой локальный черновик")
                    filter_team("synthetic-person"); page.locator(f'[data-team-edit="{primary_id}"]').click()
                    expect(page.locator("#teamName")).to_have_value("Локальный черновик техника")
                    page.locator("#teamReloadMember").click()
                    page.locator("#teamReloadConfirm").get_by_role("button", name="Заменить черновик").click()
                    expect(page.locator("#teamName")).to_have_value("Сохранено другой сессией")
                    page.locator(f'[data-team-toggle="{primary_id}"]').click(); expect(page.locator(f'[data-team-member="{primary_id}"]')).to_contain_text("Отключён")
                    page.locator(f'[data-team-toggle="{primary_id}"]').click(); expect(page.locator(f'[data-team-member="{primary_id}"]')).to_contain_text("Включён")
                    checks.append("per_member_drafts_navigation_cas_conflict_explicit_reload_and_enable_disable")

                    page.locator("#teamAdd").click(); page.locator("#teamName").fill("Synthetic duplicate contact")
                    page.locator("#teamGmail").fill("synthetic-person@example.invalid"); page.locator("#teamPlatform-gmail").check()
                    page.locator("#teamSave").click(); expect(page.locator("#teamEditorError")).to_be_visible()
                    expect(page.locator("#teamName")).to_have_value("Synthetic duplicate contact")
                    directory, _ = api("/api/admin/team", admin); assert len(directory["members"]) == 15
                    page.locator(f'[data-team-edit="{primary_id}"]').click(); page.locator("#teamName").fill("Черновик после прерывания")
                    held = []
                    def hold_update(route):
                        if route.request.method == "PUT":
                            held.append(route)
                        else:
                            route.continue_()
                    path = "**/api/admin/team/" + primary_id
                    context.route(path, hold_update)
                    with page.expect_request(lambda request: request.url.endswith("/api/admin/team/" + primary_id) and request.method == "PUT"):
                        page.locator("#teamSave").click()
                    expect(page.locator("#teamSave")).to_be_disabled()
                    page.locator("#tab-yellow").click(); page.locator("#tab-settings").click(); page.locator("#tab-team").click()
                    expect(page.locator("#teamNotice")).to_contain_text("Изменения могли сохраниться")
                    expect(page.locator("#teamSave")).to_be_disabled()
                    for pending in held:
                        pending.abort()
                    context.unroute(path, hold_update)
                    page.locator("#teamRefresh").click(); expect(page.locator("#teamRefresh")).to_be_enabled()
                    expect(page.locator("#teamSave")).to_be_enabled(); expect(page.locator("#teamName")).to_have_value("Черновик после прерывания")
                    page.locator("#teamDelete").click(); expect(page.locator("#teamDeleteConfirm")).to_be_visible()
                    directory, _ = api("/api/admin/team", admin); assert any(item["id"] == primary_id for item in directory["members"])
                    page.locator("#teamDeleteConfirmButton").click(); expect(page.locator("#teamNotice")).to_contain_text("удалена")
                    directory, _ = api("/api/admin/team", admin); assert not any(item["id"] == primary_id for item in directory["members"])
                    checks.append("duplicate_contact_validation_interrupted_save_outcome_and_explicit_delete_confirmation")

                    page.locator("#settingsNotifications").click(); expect(page.locator("#saveNotifications")).to_be_enabled()
                    expect(page.locator("#legacyNotificationRoutes")).to_be_hidden()
                    expect(page.locator("#legacyNotificationChannels input")).to_have_count(0)
                    expect(page.locator("#teamManagedNotice")).to_be_visible()
                    page.locator("#notify-whatsapp-enabled").uncheck(); page.locator("#saveNotifications").click()
                    expect(page.locator("#notificationResult")).to_contain_text("платформ сохранены")
                    directory, _ = api("/api/admin/team", admin); assert len(directory["members"]) == 14
                    page.locator("#logoutButton").click(); login("operator")
                    expect(page.locator("#tab-team")).to_be_hidden()
                    for private_value in ("synthetic-person@example.invalid", "Другой локальный черновик", "Synthetic duplicate contact", "person01@example.invalid"):
                        assert private_value not in page.content()
                    assert not errors, errors
                    assert not external, external
                    methods = [json.loads(line)["method"] for line in calls.read_text(encoding="utf-8").splitlines()]
                    assert methods and set(methods) <= {"getMe", "getWebhookInfo", "getUpdates"}
                    checks.append("native_directory_blocks_legacy_editor_global_platform_save_logout_privacy_and_no_external_transport")
                    browser.close()
            except Exception:
                log.flush(); log.seek(0); print(log.read(), file=sys.stderr); raise
            finally:
                if server.poll() is None:
                    if os.name == "nt":
                        server.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill(); server.wait(timeout=5)
    print(json.dumps({"result": "passed", "checks": checks, "passed": len(checks),
                      "fixture": "synthetic; Telegram transport stub; no real accounts, cameras or external messages"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium")
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--preflight-only", action="store_true")
    arguments = parser.parse_args()
    run(arguments.chromium, arguments.screenshots, arguments.preflight_only)
