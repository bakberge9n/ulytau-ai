"""Private Telegram recipient proofs. Every provider boundary is a local fake."""
from copy import deepcopy
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from backend.app import config, team
from backend.app.notify import telegram_binding as binding


TOKEN = "123456789:" + "A" * 35
OTHER_TOKEN = "987654321:" + "B" * 35
NOW = 1_800_000_000
MEMBER = "tm_demo_worker"
USERNAME = "@demo_worker"
RAW = {"telegram_bot_token": "ENV:TELEGRAM_BOT_TOKEN"}
REAL_API = binding._api


@pytest.fixture(autouse=True)
def isolate_provider(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Install a local Telegram fake before provider I/O")
    monkeypatch.setattr(binding, "_api", blocked)
    monkeypatch.setattr(binding.http.client, "HTTPSConnection", blocked)
    monkeypatch.setattr(binding, "_limits", binding._ActionLimiter())
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)


@pytest.fixture
def provider(monkeypatch):
    calls = []
    results = {"getMe": {"id": 123456789, "is_bot": True, "username": "DemoGuardBot",
                         "active_usernames": ["DemoGuardBot"]},
               "getWebhookInfo": {"url": "", "pending_update_count": 0}, "getUpdates": []}

    def call(method, token, parameters=None):
        assert token == TOKEN
        calls.append((method, deepcopy(parameters)))
        result = results[method]
        if isinstance(result, Exception):
            raise result
        return deepcopy(result)

    monkeypatch.setattr(binding, "_api", call)
    return results, calls


def prepared(provider, *, member_id=MEMBER, now=NOW):
    return binding.begin(member_id, USERNAME, generation=1, token=TOKEN, now=now)


def link_code(result):
    return parse_qs(urlsplit(result["public"]["url"]).query)["start"][0]


def update(code, *, username="demo_worker", chat_id=421001, date=NOW):
    return {"update_id": 100, "message": {"message_id": 5, "date": date,
            "chat": {"id": chat_id, "type": "private", "username": username},
            "from": {"id": chat_id, "is_bot": False, "username": username},
            "text": "/start " + code}}


def proof(pending, updates, *, now=NOW, member_id=MEMBER, username=USERNAME, generation=1):
    return binding.proof_from_updates(member_id, username, pending, updates,
                                      generation=generation, now=now)


def assert_code(code, call):
    with pytest.raises(binding.BindingError) as caught:
        call()
    assert caught.value.code == code
    assert TOKEN not in str(caught.value)
    return caught.value


def test_link_has_256_bit_nonce_and_only_hash_is_persistable(provider):
    result = prepared(provider)
    code = link_code(result)
    assert result["public"]["url"].startswith("https://t.me/DemoGuardBot?start=ylg_")
    assert len(code) == 47 and binding._CODE.fullmatch(code)
    assert result["pending"]["nonce_hash"] == hashlib.sha256(code.encode()).hexdigest()
    assert result["pending"]["expires_t"] == NOW + 900
    assert result["pending"]["username"] == USERNAME
    serialized = json.dumps(result["pending"])
    assert code not in serialized and TOKEN not in serialized and "https://" not in serialized
    assert "credential_fingerprint" not in result["public"]
    assert provider[1] == [("getMe", None), ("getWebhookInfo", None)]


def test_two_members_receive_unrelated_nonces(provider):
    first, second = prepared(provider), prepared(provider, member_id="tm_second")
    assert link_code(first) != link_code(second)
    assert first["pending"]["nonce_hash"] != second["pending"]["nonce_hash"]


def test_get_me_supports_bot_full_info_active_usernames(provider):
    provider[0]["getMe"].pop("username")
    assert prepared(provider)["public"]["bot_username"] == "DemoGuardBot"


@pytest.mark.parametrize("field,value", [("id", 777), ("id", True), ("id", 2 ** 52),
                                         ("is_bot", False), ("username", "@bad")])
def test_get_me_must_verify_the_configured_bot(provider, field, value):
    provider[0]["getMe"].pop("active_usernames")
    provider[0]["getMe"][field] = value
    assert_code("invalid_provider_response", lambda: prepared(provider))


def test_active_webhook_blocks_link_without_mutating_provider(provider):
    provider[0]["getWebhookInfo"]["url"] = "https://existing.example.invalid/webhook"
    assert_code("webhook_active", lambda: prepared(provider))
    assert provider[1] == [("getMe", None), ("getWebhookInfo", None)]


@pytest.mark.parametrize("token,code", [("", "missing_credentials"), ("bad/secret", "invalid_credentials"),
                                       ("123:" + "a" * 20 + "\n", "invalid_credentials")])
def test_unconfigured_or_malformed_token_never_opens_network(token, code):
    assert_code(code, lambda: binding.begin(MEMBER, USERNAME, generation=1, token=token, now=NOW))


def test_valid_private_proof_selects_exact_member_instead_of_first_update(provider):
    result = prepared(provider)
    code = link_code(result)
    updates = [update(code, username="different_worker", chat_id=123),
               {"edited_message": update(code)["message"]},
               update("ylg_" + "Z" * 43), update(code, username="DEMO_WORKER")]
    verified = proof(result["pending"], updates)
    assert verified["chat_id"] == "421001"
    assert verified["bot_id"] == "123456789"
    assert verified["username"] == USERNAME
    assert verified["verified_t"] == NOW
    assert binding.binding_current(verified, RAW)


@pytest.mark.parametrize("field,value", [
    ("chat.type", "supergroup"), ("chat.type", "channel"), ("chat.id", -421001),
    ("chat.id", True), ("chat.id", 2 ** 52), ("from.id", 421002), ("from.id", "421001"),
    ("from.is_bot", True), ("from.is_bot", None), ("from.username", "somebody_else"),
    ("chat.username", "somebody_else"), ("from.username", None),
    ("date", NOW - 31), ("date", NOW + 31), ("date", str(NOW)), ("date", True),
    ("text", "/start ylg_" + "Z" * 43), ("text", "/start anything"),
    ("is_automatic_forward", True), ("is_from_offline", True),
])
def test_wrong_or_stale_message_cannot_bind(provider, field, value):
    result = prepared(provider)
    candidate = update(link_code(result))
    target = candidate["message"]
    parts = field.split(".")
    for part in parts[:-1]:
        target = target[part]
    target[parts[-1]] = value
    assert proof(result["pending"], [candidate]) is None


@pytest.mark.parametrize("field", ["forward_origin", "forward_from", "forward_date", "forward_from_chat",
                                 "forward_sender_name", "forward_signature", "edit_date", "sender_chat",
                                 "via_bot", "business_connection_id", "guest_query_id", "guest_bot_caller_user",
                                 "guest_bot_caller_chat"])
def test_forwarded_edited_business_or_guest_messages_are_not_private_proofs(provider, field):
    result = prepared(provider)
    candidate = update(link_code(result))
    candidate["message"][field] = None
    assert proof(result["pending"], [candidate]) is None


@pytest.mark.parametrize("suffix", [" ", "\n", " another", "\u0000"])
def test_exact_start_command_only(provider, suffix):
    result = prepared(provider)
    candidate = update(link_code(result))
    candidate["message"]["text"] += suffix
    assert proof(result["pending"], [candidate]) is None


def test_conflicting_numeric_identities_fail_closed(provider):
    result = prepared(provider)
    code = link_code(result)
    assert_code("ambiguous_identity", lambda: proof(result["pending"], [update(code), update(code, chat_id=421002)]))


@pytest.mark.parametrize("field,value", [("member_id", "tm_replaced"), ("username", "@somebody_else"),
                                         ("generation", 2), ("generation", True)])
def test_member_replacement_invalidates_pending_proof(provider, field, value):
    result = prepared(provider)
    result["pending"][field] = value
    assert_code("member_changed", lambda: proof(result["pending"], [update(link_code(result))]))


@pytest.mark.parametrize("field,value", [("nonce_hash", "bad"), ("credential_fingerprint", "bad"),
                                         ("bot_id", None), ("bot_id", str(2 ** 52)),
                                         ("bot_username", "../other"), ("bot_username", "@another_bot"),
                                         ("created_t", True), ("expires_t", NOW + 901)])
def test_corrupt_private_pending_state_fails_closed(provider, field, value):
    result = prepared(provider)
    result["pending"][field] = value
    assert_code("pending_missing", lambda: proof(result["pending"], []))


def test_expired_missing_and_replaced_nonces_are_not_accepted(provider):
    result = prepared(provider)
    candidate = update(link_code(result))
    assert_code("link_expired", lambda: proof(result["pending"], [candidate], now=NOW + 900))
    assert_code("pending_missing", lambda: proof(None, [candidate]))
    result["pending"]["nonce_hash"] = hashlib.sha256(("ylg_" + "Z" * 43).encode()).hexdigest()
    assert proof(result["pending"], [candidate]) is None


def test_check_never_acknowledges_updates_or_changes_webhook(provider):
    result = prepared(provider)
    provider[0]["getUpdates"] = [update(link_code(result))]
    verified = binding.check(MEMBER, USERNAME, result["pending"], generation=1, token=TOKEN, now=NOW)
    assert verified["chat_id"] == "421001"
    assert provider[1][-3:] == [("getMe", None), ("getWebhookInfo", None),
                               ("getUpdates", {"limit": 100, "timeout": 0})]


def test_full_unmatched_queue_is_an_explicit_readonly_limitation(provider):
    result = prepared(provider)
    provider[0]["getUpdates"] = [{"update_id": value} for value in range(100)]
    assert_code("queue_full", lambda: binding.check(MEMBER, USERNAME, result["pending"],
                                                    generation=1, token=TOKEN, now=NOW))
    assert provider[1][-1] == ("getUpdates", {"limit": 100, "timeout": 0})


def test_check_rechecks_expiry_after_network(provider, monkeypatch):
    result = prepared(provider)
    provider[0]["getUpdates"] = [update(link_code(result))]
    # proof_from_updates calls _clock again; after the network check the actual
    # clock reader must still return the later value.
    clock = iter([NOW + 899, NOW + 901, NOW + 901])
    monkeypatch.setattr(binding, "_clock", lambda ignored: next(clock))
    assert_code("link_expired", lambda: binding.check(MEMBER, USERNAME, result["pending"], generation=1, token=TOKEN))


@pytest.mark.parametrize("rotated", [OTHER_TOKEN, "123456789:" + "C" * 35])
def test_rotating_bot_or_token_revokes_pending_and_routing(provider, monkeypatch, rotated):
    result = prepared(provider)
    verified = proof(result["pending"], [update(link_code(result))])
    assert binding.pending_current(result["pending"], RAW, member_id=MEMBER, username=USERNAME, generation=1, now=NOW)
    before = len(provider[1])
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", rotated)
    assert not binding.binding_current(verified, RAW)
    assert not binding.pending_current(result["pending"], RAW, member_id=MEMBER, username=USERNAME, generation=1, now=NOW)
    assert_code("bot_changed", lambda: binding.check(MEMBER, USERNAME, result["pending"], generation=1,
                                                     token=rotated, now=NOW))
    assert len(provider[1]) == before  # Guard is offline, before provider I/O.


@pytest.mark.parametrize("now", [0, -1, True, float("nan"), float("inf"), "1800000000"])
def test_invalid_server_clock_is_rejected_before_io(now):
    assert_code("invalid_clock", lambda: binding.begin(MEMBER, USERNAME, generation=1, token=TOKEN, now=now))


def test_saved_pending_and_process_limiter_prevent_rapid_regeneration(provider):
    result = prepared(provider)
    error = assert_code("rate_limited", lambda: binding.begin(MEMBER, USERNAME, generation=1,
        previous_pending=result["pending"], token=TOKEN, now=NOW + 2))
    assert error.retry_after == 28
    assert_code("rate_limited", lambda: prepared(provider, now=NOW + 31))
    assert len(provider[1]) == 2


def test_limiter_has_bounded_keys_and_global_volume():
    clock = [1000.0]
    limiter = binding._ActionLimiter(clock=lambda: clock[0])
    for index in range(120):
        limiter.acquire("check", str(index), "fingerprint")
    assert_code("rate_limited", lambda: limiter.acquire("check", "next", "fingerprint"))
    clock[0] += 61
    limiter.acquire("check", "next", "fingerprint")
    assert len(limiter.recent) == 1 and len(limiter.last) == 121
    clock[0] += 301
    limiter.acquire("check", "next", "fingerprint")
    assert len(limiter.last) == 1


def wire(monkeypatch, payload=None, *, status=200, raw=None, failure=False):
    records = {"connections": [], "requests": [], "read_sizes": [], "closed": 0}
    content = raw if raw is not None else json.dumps(payload or {"ok": True, "result": {}}).encode()

    class Response:
        def __init__(self):
            self.status = status

        def read(self, size):
            records["read_sizes"].append(size)
            return content[:size]

    class Connection:
        def __init__(self, host, **kwargs):
            records["connections"].append((host, kwargs))

        def request(self, method, path, **kwargs):
            records["requests"].append((method, path, kwargs))
            if failure:
                raise RuntimeError("Private provider path /bot" + TOKEN + "/getMe")

        def getresponse(self):
            return Response()

        def close(self):
            records["closed"] += 1

    monkeypatch.setattr(binding, "_api", REAL_API)
    monkeypatch.setattr(binding.http.client, "HTTPSConnection", Connection)
    return records


def test_transport_uses_fixed_tls_host_timeout_json_and_read_cap(monkeypatch):
    records = wire(monkeypatch, {"ok": True, "result": []})
    assert binding._api("getUpdates", TOKEN, {"limit": 100, "timeout": 0}) == []
    assert records["connections"][0][0] == "api.telegram.org"
    assert records["connections"][0][1]["timeout"] == binding.REQUEST_TIMEOUT
    assert records["requests"][0][0] == "POST"
    assert json.loads(records["requests"][0][2]["body"]) == {"limit": 100, "timeout": 0}
    assert records["read_sizes"] == [binding.MAX_RESPONSE_BYTES + 1]
    assert records["closed"] == 1


def test_redirects_do_not_send_the_token_to_another_host(monkeypatch):
    records = wire(monkeypatch, status=302, raw=b"redirect body")
    assert_code("redirect_refused", lambda: binding._api("getMe", TOKEN))
    assert len(records["connections"]) == 1 and len(records["requests"]) == 1
    assert records["read_sizes"] == [] and records["closed"] == 1


@pytest.mark.parametrize("status,payload,code", [
    (401, {"ok": False, "description": TOKEN}, "bot_auth_failed"),
    (403, {"ok": False, "description": TOKEN}, "bot_auth_failed"),
    (409, {"ok": False, "description": TOKEN}, "polling_conflict"),
    (503, {"ok": False, "description": TOKEN}, "provider_unavailable"),
    (200, {"ok": False, "error_code": 400, "description": TOKEN}, "provider_rejected"),
    (200, {"ok": True}, "invalid_provider_response"),
    (200, [TOKEN], "invalid_provider_response"),
])
def test_transport_errors_redact_all_provider_content(monkeypatch, status, payload, code):
    records = wire(monkeypatch, payload, status=status)
    error = assert_code(code, lambda: binding._api("getMe", TOKEN))
    assert TOKEN not in repr(error) and records["closed"] == 1


def test_rate_limit_hint_is_bounded_and_provider_text_is_redacted(monkeypatch):
    wire(monkeypatch, {"ok": False, "description": TOKEN, "parameters": {"retry_after": 100000}}, status=429)
    error = assert_code("rate_limited", lambda: binding._api("getMe", TOKEN))
    assert error.retry_after == 3600


@pytest.mark.parametrize("raw", [b"not json", b"\xff", b"x" * (binding.MAX_RESPONSE_BYTES + 1)])
def test_bad_or_oversized_responses_are_bounded(monkeypatch, raw):
    records = wire(monkeypatch, raw=raw)
    assert_code("invalid_provider_response", lambda: binding._api("getMe", TOKEN))
    assert records["closed"] == 1


def test_network_exception_is_not_propagated_or_logged(monkeypatch, caplog):
    records = wire(monkeypatch, failure=True)
    error = assert_code("provider_unavailable", lambda: binding._api("getMe", TOKEN))
    assert error.__suppress_context__ is True
    assert TOKEN not in caplog.text and records["closed"] == 1


@pytest.mark.parametrize("method", ["sendMessage", "deleteWebhook", "setWebhook", "unknown"])
def test_transport_cannot_send_messages_or_change_bot_configuration(method, monkeypatch):
    monkeypatch.setattr(binding, "_api", REAL_API)
    with pytest.raises(ValueError, match="Unsupported Telegram binding method"):
        binding._api(method, TOKEN)


def member_in_config(app_state):
    app_state.settings["notifications"]["telegram_bot_token"] = "ENV:TELEGRAM_BOT_TOKEN"
    app_state.config_path.write_text(json.dumps(app_state.settings), encoding="utf-8")
    _, revision = config.raw_settings_snapshot()
    payload = {"name": "Тестовый сотрудник", "role": "technician", "enabled": True,
               "contacts": {"telegram_username": USERNAME}, "platforms": ["telegram"],
               "topics": ["camera_offline"]}
    result, revision = team.create(payload, expected_revision=revision)
    return result["member"]["id"], revision, payload


def test_service_round_trip_persists_hash_then_binds_once_and_clears_pending(app_state, provider):
    identifier, revision, _ = member_in_config(app_state)
    public, started_revision = binding.start(identifier, revision)
    code = parse_qs(urlsplit(public["url"]).query)["start"][0]
    assert public["status"] == "pending" and started_revision != revision
    private, _ = team.telegram_context(identifier)
    assert private["pending"] and private["binding"] is None
    assert code not in app_state.config_path.read_text(encoding="utf-8")
    exported, _ = team.snapshot()
    assert "nonce_hash" not in json.dumps(exported) and "credential_fingerprint" not in json.dumps(exported)
    provider[0]["getUpdates"] = [update(code, date=int(time.time()))]
    verified, verified_revision = binding.confirm(identifier, started_revision)
    assert verified["status"] == "verified" and verified_revision != started_revision
    private, _ = team.telegram_context(identifier)
    assert private["pending"] is None and private["binding"]["chat_id"] == "421001"
    routes = team.generated_recipients(private["raw_notifications"])
    assert routes["telegram"][0]["target"] == "421001"
    before = len(provider[1])
    again, unchanged_revision = binding.confirm(identifier, verified_revision)
    assert again["status"] == "verified" and unchanged_revision == verified_revision
    assert len(provider[1]) == before  # Consumed one-time proof cannot be rebound.


def test_service_waiting_does_not_mutate_revision(app_state, provider):
    identifier, revision, _ = member_in_config(app_state)
    _, revision = binding.start(identifier, revision)
    answer, same_revision = binding.confirm(identifier, revision)
    assert answer["status"] == "waiting" and same_revision == revision
    assert team.telegram_context(identifier)[0]["binding"] is None


def test_concurrent_edit_during_provider_io_cannot_commit_stale_proof(app_state, provider, monkeypatch):
    identifier, revision, payload = member_in_config(app_state)
    started, revision = binding.start(identifier, revision)
    code = parse_qs(urlsplit(started["url"]).query)["start"][0]
    provider[0]["getUpdates"] = [update(code, date=int(time.time()))]
    original = binding._api

    def edit_while_checking(method, token, parameters=None):
        result = original(method, token, parameters)
        if method == "getUpdates":
            edited = dict(payload, name="Изменённое имя")
            team.update(identifier, edited, expected_revision=revision)
        return result

    monkeypatch.setattr(binding, "_api", edit_while_checking)
    with pytest.raises(config.SettingsConflict):
        binding.confirm(identifier, revision)
    private, _ = team.telegram_context(identifier)
    assert private["binding"] is None and private["pending"] is None


@pytest.mark.parametrize("change", [{"enabled": False}, {"platforms": []}])
def test_disabled_or_deselected_member_has_no_network_binding(app_state, provider, change):
    identifier, revision, payload = member_in_config(app_state)
    _, revision = team.update(identifier, dict(payload, **change), expected_revision=revision)
    assert_code("member_unavailable", lambda: binding.start(identifier, revision))
    assert provider[1] == []


def test_service_never_returns_a_link_if_compare_and_swap_fails(app_state, provider, monkeypatch):
    identifier, revision, _ = member_in_config(app_state)

    def rejected(*args, **kwargs):
        raise config.SettingsConflict("Synthetic concurrent edit")

    monkeypatch.setattr(team, "save_pending", rejected)
    with pytest.raises(config.SettingsConflict):
        binding.start(identifier, revision)
    assert team.telegram_context(identifier)[0]["pending"] is None
