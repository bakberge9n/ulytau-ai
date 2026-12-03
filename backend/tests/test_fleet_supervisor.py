"""Exercise process orchestration without loading a model or contacting cameras."""
from copy import deepcopy
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from backend import fleet
from backend.app import db, monitoring, runtime


def camera(identifier, **changes):
    result = {"id": identifier, "address": "Адрес " + identifier, "role": "yellow_line",
              "stream_url": "rtsp://private:do-not-log@camera.invalid/stream", "fps_process": 5,
              "enabled": True, "maintenance": False}
    result.update(changes)
    return result


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Process:
    def __init__(self, *, stubborn=False):
        self.returncode = None
        self.stubborn = stubborn
        self.signals = []
        self.killed = False
        self.waited = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.signals.append("terminate")
        if not self.stubborn:
            self.returncode = 130

    def send_signal(self, number):
        self.signals.append(number)
        if not self.stubborn:
            self.returncode = 130

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake-worker", timeout)
        self.waited = True
        return self.returncode


class Spawner:
    def __init__(self):
        self.calls = []
        self.processes = []
        self.fail_next = False
        self.stubborn = False

    def __call__(self, command, **options):
        self.calls.append((command, options))
        if self.fail_next:
            self.fail_next = False
            raise OSError("must-not-log: rtsp://private:password@camera")
        process = Process(stubborn=self.stubborn)
        self.processes.append(process)
        return process


def supervisor(raw, **options):
    clock, spawn, beats = Clock(), Spawner(), []
    value = fleet.FleetSupervisor(config_reader=lambda: deepcopy(raw), clock=clock, sleep=clock.sleep,
        spawn=spawn, heartbeat=lambda name, **fields: beats.append((clock.now, name, fields)), **options)
    return value, clock, spawn, beats


def test_cold_start_capacity_error_spawns_no_arbitrary_subset():
    value, _, spawn, beats = supervisor({"cameras": [camera(f"CAM-{i}") for i in range(5)]}, max_workers=4)
    with pytest.raises(fleet.FleetConfigurationError, match="capacity_exceeded"):
        value.run()
    assert spawn.calls == [] and value.children == {}
    assert beats[-1][2] == {"state": "error", "detail": "capacity_exceeded"}


def test_phone_pairing_and_zone_change_control_worker_without_extra_config_reads(app_state):
    from backend.app import phone_pairing

    invitation = phone_pairing.issue("operator")
    identifier = invitation.camera_id
    raw = {"cameras": [camera(identifier, phone=True)]}
    value, _, spawn, _ = supervisor(raw, max_workers=1)
    assert value.step()["started"] == []
    assert phone_pairing.claim(invitation.token)
    assert value.step()["started"] == [identifier]
    assert "--preview-only" in spawn.calls[0][0]
    raw["zones"] = [{"id": "area", "camera_id": identifier, "kind": "forbidden",
                     "polygon": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9]]}]
    assert value.step()["started"] == [identifier]
    assert spawn.processes[0].waited and "--preview-only" not in spawn.calls[1][0]
    assert phone_pairing.revoke(identifier)
    assert value.step()["stopped"] == [identifier]


def test_enabled_workers_use_live_source_and_private_configuration_from_any_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", "/existing/path")
    raw = {"cameras": [camera("CAM-A"), camera("CAM-B", enabled=False), camera("CAM-C", maintenance=True)]}
    value, _, spawn, _ = supervisor(raw, max_workers=1)
    report = value.step()
    assert report["configured"] == 1 and report["started"] == ["CAM-A"]
    command, options = spawn.calls[0]
    assert command == [sys.executable, "-m", "backend.worker", "--camera=CAM-A", "--require-live-source"]
    assert options["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(fleet.PROJECT_ROOT)
    assert options["env"]["PYTHONPATH"].endswith(os.pathsep + "/existing/path")
    assert options["stdin"] == subprocess.DEVNULL and not options.get("shell", False)
    assert "rtsp://" not in repr(command) and "do-not-log" not in repr(command)
    assert os.getcwd() == str(tmp_path)
    value.close()
    assert spawn.processes[0].waited


def test_explicit_subset_validates_every_id_and_does_not_count_unselected_cameras():
    raw = {"cameras": [camera("CAM-A"), camera("CAM-B"), camera("CAM-C")]}
    value, _, spawn, _ = supervisor(raw, cameras=["CAM-B"], max_workers=1)
    assert value.step()["started"] == ["CAM-B"]
    value.close()
    invalid, _, calls, _ = supervisor(raw, cameras=["CAM-MISSING"], max_workers=1)
    with pytest.raises(fleet.FleetConfigurationError):
        invalid.step()
    assert calls.calls == []
    with pytest.raises(fleet.FleetConfigurationError):
        supervisor(raw, cameras=["CAM-A", "CAM-A"])


@pytest.mark.parametrize("bad", [
    {"cameras": "rtsp://secret@camera"},
    {"cameras": [camera("CAM-A"), camera("CAM-A")]},
    {"cameras": [camera("ENV:PRIVATE_TOKEN")]},
    {"cameras": [camera("CAM-A", enabled="false")]},
])
def test_malformed_camera_configuration_never_launches_workers_or_exposes_values(bad, caplog):
    value, _, spawn, _ = supervisor(bad)
    with pytest.raises(fleet.FleetConfigurationError, match="^configuration_error$"):
        value.run()
    assert spawn.calls == []
    assert "rtsp://" not in caplog.text and "PRIVATE_TOKEN" not in caplog.text


def test_each_crashed_camera_has_its_own_bounded_backoff():
    value, clock, spawn, _ = supervisor({"cameras": [camera("CAM-A"), camera("CAM-B")]},
                                      restart_base=2, restart_max=5)
    value.step()
    stable = value.children["CAM-B"].process
    crashed = value.children["CAM-A"].process
    crashed.returncode = 7
    clock.now = 1
    value.step()
    assert value.children["CAM-A"].next_start == 3 and len(spawn.processes) == 2
    assert crashed.waited
    clock.now = 2.9
    value.step()
    assert len(spawn.processes) == 2
    clock.now = 3
    value.step()
    assert len(spawn.processes) == 3
    value.children["CAM-A"].process.returncode = 5
    clock.now = 4
    value.step()
    assert value.children["CAM-A"].next_start == 8
    clock.now = 8
    value.step()
    value.children["CAM-A"].process.returncode = 7
    clock.now = 9
    value.step()
    assert value.children["CAM-A"].next_start == 14
    assert value.children["CAM-B"].process is stable and stable.signals == []
    value.close()


def test_sustained_process_uptime_resets_backoff():
    value, clock, _, _ = supervisor({"cameras": [camera("CAM-A")]}, stable_seconds=60)
    value.step()
    value.children["CAM-A"].process.returncode = 7
    clock.now = 1
    value.step()
    clock.now = 3
    value.step()
    value.children["CAM-A"].process.returncode = 7
    clock.now = 70
    value.step()
    assert value.children["CAM-A"].failures == 1
    assert value.children["CAM-A"].next_start == 72
    value.close()


def test_exit_code_six_restarts_and_notifications_do_not_restart_healthy_camera():
    raw = {"cameras": [camera("CAM-A")], "notifications": {"telegram_enabled": False}}
    value, clock, spawn, _ = supervisor(raw)
    value.step()
    first = value.children["CAM-A"].process
    raw["notifications"]["telegram_enabled"] = True
    value.step()
    assert value.children["CAM-A"].process is first and first.signals == []
    first.returncode = 6
    value.step()
    assert first.waited and value.children["CAM-A"].next_start == 2
    clock.now = 2
    value.step()
    assert len(spawn.processes) == 2
    value.close()


def test_camera_specific_config_change_restarts_only_affected_worker():
    raw = {"cameras": [camera("CAM-A"), camera("CAM-B")]}
    value, _, spawn, _ = supervisor(raw)
    value.step()
    a, b = value.children["CAM-A"].process, value.children["CAM-B"].process
    raw["cameras"][0]["fps_process"] = 4
    value.step()
    assert a.signals and a.waited and value.children["CAM-A"].process is not a
    assert value.children["CAM-B"].process is b and b.signals == []
    assert len(spawn.processes) == 3
    raw["cameras"][1]["latitude"] = 43.2
    raw["cameras"][1]["longitude"] = 76.8
    raw["cameras"][1]["monitoring_enabled"] = True
    value.step()
    assert value.children["CAM-B"].process is b and b.signals == []
    value.close()


def test_add_remove_disable_and_maintenance_reconcile_without_orphan_processes():
    raw = {"cameras": [camera("CAM-A"), camera("CAM-B")]}
    value, _, spawn, _ = supervisor(raw)
    value.step()
    a, b = value.children["CAM-A"].process, value.children["CAM-B"].process
    raw["cameras"] = [camera("CAM-B"), camera("CAM-C")]
    value.step()
    c = value.children["CAM-C"].process
    assert a.waited and set(value.children) == {"CAM-B", "CAM-C"}
    assert value.children["CAM-B"].process is b
    raw["cameras"][0]["maintenance"] = True
    raw["cameras"][1]["enabled"] = False
    value.step()
    assert value.children == {} and b.waited and c.waited
    assert all(process.poll() is not None for process in spawn.processes)


def test_running_capacity_error_preserves_existing_cameras_and_starts_no_new_subset():
    raw = {"cameras": [camera("CAM-A"), camera("CAM-B")]}
    value, _, spawn, beats = supervisor(raw, max_workers=2)
    value.step()
    a, b = value.children["CAM-A"].process, value.children["CAM-B"].process
    raw["cameras"].extend([camera("CAM-C"), camera("CAM-D")])
    assert value.step()["capacity_exceeded"] is True
    assert len(spawn.processes) == 2 and not a.signals and not b.signals
    assert beats[-1][2] == {"state": "error", "detail": "capacity_exceeded"}
    raw["cameras"][0]["enabled"] = False  # Still three enabled with a limit of two.
    value.step()
    assert a.waited and value.children["CAM-B"].process is b
    assert set(value.children) == {"CAM-B"} and len(spawn.processes) == 2
    raw["cameras"] = [camera("CAM-B"), camera("CAM-C")]
    report = value.step()
    assert report["capacity_exceeded"] is False and report["started"] == ["CAM-C"]
    assert value.children["CAM-B"].process is b and len(spawn.processes) == 3
    assert beats[-1][2] == {"state": "running", "detail": ""}
    value.close()


def test_existing_slot_can_recover_while_new_additions_are_held_over_capacity():
    raw = {"cameras": [camera("CAM-A")]}
    value, clock, spawn, _ = supervisor(raw, max_workers=1)
    value.step()
    raw["cameras"].append(camera("CAM-B"))
    value.children["CAM-A"].process.returncode = 7
    value.step()
    clock.now = 2
    value.step()
    assert len(spawn.processes) == 2 and set(value.children) == {"CAM-A"}
    assert value.state == "error" and value.detail == "capacity_exceeded"
    value.close()


def test_shutdown_requests_all_children_together_then_forces_and_reaps_stubborn_ones():
    value, clock, spawn, beats = supervisor({"cameras": [camera("CAM-A"), camera("CAM-B")]}, shutdown_grace=3)
    spawn.stubborn = True
    value.step()
    value.close()
    assert value.children == {} and value.state == "stopped"
    assert all(process.signals and process.killed and process.waited for process in spawn.processes)
    assert 3 <= clock.now < 3.2  # One shared grace period, not one per camera.
    assert any(beat[0] >= 2 for beat in beats)
    assert beats[-1][2] == {"state": "stopped", "detail": ""}


class StopAfterWait:
    def __init__(self, clock, waits=1):
        self.clock, self.remaining = clock, waits

    def is_set(self):
        return self.remaining <= 0

    def wait(self, seconds):
        self.clock.sleep(seconds)
        self.remaining -= 1


def test_run_shutdown_reaps_all_processes():
    value, clock, spawn, _ = supervisor({"cameras": [camera("CAM-A"), camera("CAM-B")]})
    value.run(StopAfterWait(clock))
    assert value.children == {} and value.state == "stopped"
    assert len(spawn.processes) == 2 and all(p.waited for p in spawn.processes)


def test_malformed_config_after_start_stops_children_and_keeps_error_visible():
    raw = {"cameras": [camera("CAM-A")]}
    value, clock, spawn, beats = supervisor(raw)
    calls = 0
    def read():
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ValueError("private rtsp://password@camera must not escape")
        return deepcopy(raw)
    value.config_reader = read
    with pytest.raises(fleet.FleetConfigurationError, match="^configuration_error$"):
        value.run(StopAfterWait(clock, waits=2))
    assert len(spawn.processes) == 1 and spawn.processes[0].waited
    assert value.children == {} and beats[-1][2] == {"state": "error", "detail": "configuration_error"}


def test_worker_spawn_failure_has_backoff_and_never_logs_private_exception(caplog):
    value, clock, spawn, _ = supervisor({"cameras": [camera("CAM-A"), camera("CAM-B")]})
    spawn.fail_next = True
    value.step()
    assert value.children["CAM-A"].process is None and value.children["CAM-A"].next_start == 2
    assert value.children["CAM-B"].process is not None
    assert "worker_start_failed" in caplog.text and "rtsp://" not in caplog.text and "password" not in caplog.text
    clock.now = 2
    value.step()
    assert value.children["CAM-A"].process is not None
    value.close()


def test_heartbeat_storage_failure_during_cleanup_cannot_leave_children_running():
    value, _, spawn, _ = supervisor({"cameras": [camera("CAM-A")]}, shutdown_grace=1)
    spawn.stubborn = True
    value.step()
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("private storage path")
    value.heartbeat = broken
    value._last_heartbeat = float("-inf")
    value.close()
    assert spawn.processes[0].killed and spawn.processes[0].waited and value.children == {}


def test_main_cold_capacity_failure_records_error_and_never_spawns(app_state, monkeypatch):
    calls = []
    monkeypatch.setattr(fleet.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(SystemExit) as exc:
        fleet.main(["--max-workers", "1"])
    assert exc.value.code == 2 and calls == []
    assert db.query("SELECT state,detail FROM service_heartbeats WHERE name='fleet'") == [
        {"state": "error", "detail": "capacity_exceeded"}]


def test_windows_uses_separate_process_group_and_cooperative_break_signal(monkeypatch):
    monkeypatch.setattr(fleet, "os", SimpleNamespace(name="nt", environ=os.environ, pathsep=os.pathsep))
    monkeypatch.setattr(fleet.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, raising=False)
    monkeypatch.setattr(fleet.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    value, _, spawn, _ = supervisor({"cameras": [camera("CAM-A")]})
    value.step()
    options = spawn.calls[0][1]
    assert options["creationflags"] == 0x00000200 and "start_new_session" not in options
    value.close()
    assert spawn.processes[0].signals == [1]
    assert spawn.processes[0].waited and not spawn.processes[0].killed


def test_second_supervisor_cannot_spawn_or_overwrite_existing_service_status(app_state, monkeypatch):
    calls = []
    monkeypatch.setattr(fleet.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    monitoring.service_heartbeat("fleet", now=123)
    with runtime.camera_lock("__fleet_supervisor__"):
        with pytest.raises(SystemExit) as exc:
            fleet.main([])
    assert exc.value.code == 2 and calls == []
    assert db.query("SELECT state,updated_t FROM service_heartbeats WHERE name='fleet'") == [
        {"state": "running", "updated_t": 123}]


def test_isolated_supervisor_restarts_only_selected_camera(app_state, monkeypatch):
    clock, spawn = Clock(), Spawner()
    raw = {"cameras": [camera("CAM-A"), camera("CAM-B")]}

    def run(value, stop_event):
        value.config_reader = lambda: raw
        value.clock = clock
        assert value.restart_max == 8
        assert value.step()["started"] == ["CAM-B"]
        spawn.processes[0].returncode = 4
        assert value.step()["started"] == []
        clock.sleep(value.restart_base)
        assert value.step()["started"] == ["CAM-B"]
        value.close()

    monkeypatch.setattr(fleet.subprocess, "Popen", spawn)
    monkeypatch.setattr(fleet.FleetSupervisor, "run", run)
    monitoring.service_heartbeat("fleet", now=123, state="error", detail="capacity_exceeded")
    with runtime.camera_lock("__fleet_supervisor__"):
        fleet.main(["--isolated", "--camera", "CAM-B", "--max-workers", "1"])
    assert len(spawn.calls) == 2 and all("--camera=CAM-B" in cmd for cmd, _ in spawn.calls)
    assert db.query("SELECT state,updated_t FROM service_heartbeats WHERE name='fleet'") == [
        {"state": "error", "updated_t": 123}]


def test_phone_pool_discovers_publishers_and_recovers_independently(app_state, monkeypatch):
    from backend.app import phone_media, phone_pairing

    first, second, waiting, occupied = [f"PHONE-{letter * 16}" for letter in "ABCD"]
    raw = {"cameras": [camera("CAM-FIXED"), *(camera(key, phone=True) for key in (first, second, waiting, occupied))]}
    active = {first, second, waiting, occupied}
    monkeypatch.setattr(phone_pairing, "paired_camera_ids", lambda: {first, second, waiting, occupied})
    monkeypatch.setattr(phone_media, "publishing_camera_ids", lambda: active)
    raw["cameras"].insert(0, raw["cameras"].pop())
    pool, clock, spawn, _ = supervisor(raw, phones=True, max_workers=2, restart_max=8)
    with runtime.camera_lock(occupied):
        assert pool.step()["started"] == [first, second]
        left, right = spawn.processes
        active.remove(first)
        assert pool.step()["stopped"] == []  # Give the worker time to record the failure.
        left.returncode = 4
        assert pool.step()["started"] == [waiting]
        assert right.poll() is None and right.signals == []
        active.add(first)
        assert pool.step()["started"] == []  # Never preempt an assigned publisher.
        spawn.processes[-1].returncode = 4
        active.remove(waiting)
        clock.sleep(2)
        assert pool.step()["started"] == [first]
        assert right.poll() is None and right.signals == []
        spawn.processes[-1].returncode = 4
        assert pool.step()["started"] == []
        clock.sleep(2)
        assert pool.step()["started"] == [first]
        pool.close()
