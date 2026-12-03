"""Testy jednostkowe monitoringu dostarczeń SMS-Gate, auto-pauzy SIM oraz powrotu niedostarczonych leadów."""

from __future__ import annotations

import copy
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import app as samograj_app  # noqa: E402


class FakeResponse:
    def __init__(self, status_code: int, payload: object = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or ("" if payload is None else str(payload))

    def json(self) -> object:
        return self._payload


@pytest.fixture()
def isolated_samograj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(samograj_app, "STATE_FILE", tmp_path / "sms_state.json")
    monkeypatch.setattr(samograj_app, "SENT_NUMBERS_FILE", tmp_path / "sent_numbers.json")
    monkeypatch.setattr(samograj_app, "BLACKLIST_FILE", tmp_path / "blacklist.json")
    monkeypatch.setattr(samograj_app, "OUTBOUND_SMS_LOG_FILE", tmp_path / "outbound_cold_sms.jsonl")
    monkeypatch.setattr(samograj_app, "blacklist_sync_loop", lambda: None)
    monkeypatch.setattr(samograj_app, "delivery_monitor_loop", lambda: None)
    monkeypatch.setattr(samograj_app, "ensure_worker_running", lambda: None)

    orig_state = copy.deepcopy(samograj_app.state)
    orig_sent = set(samograj_app.sent_numbers_set)
    orig_bl = set(samograj_app.blacklist_set)
    orig_bl_meta = copy.deepcopy(samograj_app.blacklist_meta)

    try:
        samograj_app.sent_numbers_set.clear()
        samograj_app.blacklist_set.clear()
        samograj_app.blacklist_meta.clear()
        with samograj_app.state_lock:
            samograj_app.state["status"] = "PAUSED"
            samograj_app.state["csv_queue"] = ""
            samograj_app.state["stats_date"] = samograj_app.now_pl().strftime("%Y-%m-%d")
            samograj_app.state["sent_today_total"] = 0
            samograj_app.state["sent_today_per_sim"] = {}
            samograj_app.state["sent_total_all_time"] = 0
            samograj_app.state["failed_today"] = 0
            samograj_app.state["requeued_today"] = 0
            samograj_app.state["requeued_phones_today"] = {}
            samograj_app.state["sim_auto_pause_enabled"] = True
            samograj_app.state["sim_fail_threshold"] = 5
            samograj_app.state["auto_requeue_failed"] = True
            samograj_app.state["sim_health"] = {}
            samograj_app.state["device_health"] = {}
            samograj_app.state["pending_deliveries"] = []
            samograj_app.state["logs"] = []
            samograj_app.state["devices"] = copy.deepcopy(samograj_app.DEFAULT_DEVICES[:2])
        yield samograj_app
    finally:
        with samograj_app.state_lock:
            samograj_app.state.clear()
            samograj_app.state.update(orig_state)
        samograj_app.sent_numbers_set.clear()
        samograj_app.sent_numbers_set.update(orig_sent)
        samograj_app.blacklist_set.clear()
        samograj_app.blacklist_set.update(orig_bl)
        samograj_app.blacklist_meta.clear()
        samograj_app.blacklist_meta.update(orig_bl_meta)


def test_send_sms_request_returns_msg_id(isolated_samograj, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, json=None, auth=None, timeout=None):
        return FakeResponse(202, {"id": "msg-abc-123", "state": "Pending"})

    monkeypatch.setattr(isolated_samograj.requests, "post", fake_post)
    sim = {"device_id": 1, "slot": 1, "username": "MYVTZQ", "password": "pw", "label": "Tel 1 – SIM 1"}
    ok, skip_wait, detail, msg_id = isolated_samograj.send_sms_request("+48601111222", "Cześć", sim)
    assert (ok, skip_wait, detail, msg_id) == (True, False, "OK", "msg-abc-123")


def test_delivery_monitor_sent_failed_requeue_and_auto_pause(
    isolated_samograj,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = isolated_samograj
    mock_messages: dict[str, dict] = {}

    def fake_get(url: str, params=None, auth=None, timeout=None):
        if url.endswith("/device"):
            return FakeResponse(
                200,
                [{"id": "dev-1", "name": "HUAWEI/ATU-L21", "lastSeen": app.now_pl().isoformat()}],
            )
        if url.rstrip("/").endswith("/messages"):
            today_prefix = app.now_pl().strftime("%Y-%m-%d")
            return FakeResponse(
                200,
                [
                    {"id": "h1", "state": "Sent", "states": {"Pending": f"{today_prefix}T12:00:00+01:00"}},
                    {
                        "id": "h2",
                        "state": "Failed",
                        "states": {"Pending": f"{today_prefix}T12:05:00+01:00"},
                        "recipients": [{"error": "Send result: RESULT_ERROR_GENERIC_FAILURE (Generic failure cause)"}],
                    },
                ],
            )
        msg_id = url.rsplit("/", 1)[-1]
        if msg_id in mock_messages:
            return FakeResponse(200, mock_messages[msg_id])
        return FakeResponse(404, {"message": "not found"})

    monkeypatch.setattr(app.requests, "get", fake_get)

    now_ts = time.time()
    # 1. Potwierdzenie Sent resetuje consecutive_failures i zlicza sent_ok_today
    app.state["sim_health"]["2_2"] = {
        "consecutive_failures": 3,
        "sent_ok_today": 0,
        "failed_today": 3,
        "last_state": "Failed",
        "last_error": "RESULT_ERROR_GENERIC_FAILURE",
        "last_checked_at": now_ts - 60,
        "auto_disabled": False,
        "auto_disabled_at": "",
        "auto_disabled_reason": "",
    }
    app.state["pending_deliveries"] = [
        {
            "msg_id": "m-ok-1",
            "device_id": 2,
            "slot": 2,
            "sim_key": "2_2",
            "sim_label": "Tel 2 – SIM 2",
            "phone": "+48600100101",
            "raw_line": "Willa A,Zakopane,600100101",
            "queued_at": now_ts - 20.0,
        }
    ]
    mock_messages["m-ok-1"] = {"id": "m-ok-1", "state": "Sent", "recipients": [{"state": "Sent"}]}

    res1 = app.process_pending_deliveries_once(now_ts=now_ts)
    assert res1["confirmed_ok"] == 1
    assert app.state["sim_health"]["2_2"]["consecutive_failures"] == 0
    assert app.state["sim_health"]["2_2"]["sent_ok_today"] == 1
    assert app.state["sim_health"]["2_2"]["last_error"] == ""

    # 2. Seria 5 Failed na Tel 2 – SIM 2 -> licznik błędów, odpis z sent, requeue leadów (poza blacklistą), AUTO-PAUZA SIM 2 (SIM 1 zostaje!)
    app.blacklist_set.add("+48600999000")
    fail_phones = ["+48600200001", "+48600200002", "+48600200003", "+48600200004", "+48600999000"]
    app.state["sent_today_total"] = 5
    app.state["sent_today_per_sim"]["2_2"] = 5
    app.state["pending_deliveries"] = []
    for idx, ph in enumerate(fail_phones):
        mid = f"m-fail-{idx}"
        app.sent_numbers_set.add(ph)
        app.state["pending_deliveries"].append(
            {
                "msg_id": mid,
                "device_id": 2,
                "slot": 2,
                "sim_key": "2_2",
                "sim_label": "Tel 2 – SIM 2",
                "phone": ph,
                "raw_line": f"Obiekt {idx},Kraków,{ph}",
                "queued_at": now_ts - 30.0,
            }
        )
        mock_messages[mid] = {
            "id": mid,
            "state": "Failed",
            "recipients": [{"state": "Failed", "error": "Send result: RESULT_ERROR_GENERIC_FAILURE (Generic failure cause)"}],
        }

    res2 = app.process_pending_deliveries_once(now_ts=now_ts)
    assert res2["confirmed_failed"] == 5
    assert app.state["failed_today"] == 5
    assert app.state["sent_today_total"] == 0
    assert app.state["sent_today_per_sim"]["2_2"] == 0
    assert app.state["requeued_today"] == 4  # 5. numer na blackliście nie wrócił do kolejki!
    assert "+48600999000" not in app.state["csv_queue"]
    assert "Obiekt 0,Kraków,+48600200001" in app.state["csv_queue"]
    assert "+48600200001" not in app.sent_numbers_set

    dev2 = next(d for d in app.state["devices"] if d["id"] == 2)
    sim2_slot1 = next(s for s in dev2["sims"] if s["slot"] == 1)
    sim2_slot2 = next(s for s in dev2["sims"] if s["slot"] == 2)
    assert sim2_slot2["enabled"] is False
    assert sim2_slot1["enabled"] is True  # Drugi slot pozostaje włączony!
    assert app.state["sim_health"]["2_2"]["auto_disabled"] is True
    assert "RESULT_ERROR_GENERIC_FAILURE" in app.state["sim_health"]["2_2"]["last_error"]

    # 3. Sprawdź limit MAX_REQUEUE_PER_PHONE = 2 (3. raz ten sam numer nie wraca w kółko)
    assert "+48600200001" in app.state["csv_queue"]
    with app.state_lock:
        app.state["csv_queue"] = ""  # wyjmij jak po pobraniu z kolejki
        assert app._requeue_failed_lead_locked("+48600200001", "Obiekt 0,Kraków,+48600200001") is True  # 2. raz OK
        app.state["csv_queue"] = ""
        assert app._requeue_failed_lead_locked("+48600200001", "Obiekt 0,Kraków,+48600200001") is False  # 3. raz limit!

    # 4. Timeout: Pending > 300s -> błąd + requeue, Processed > 300s -> czyste usunięcie bez błędu
    app.state["csv_queue"] = ""
    app.state["pending_deliveries"] = [
        {
            "msg_id": "m-stale-pend",
            "device_id": 1,
            "slot": 1,
            "sim_key": "1_1",
            "sim_label": "Tel 1 – SIM 1",
            "phone": "+48600300001",
            "raw_line": "Stary Pending,Gdynia,+48600300001",
            "queued_at": now_ts - 400.0,
        },
        {
            "msg_id": "m-stale-proc",
            "device_id": 1,
            "slot": 1,
            "sim_key": "1_1",
            "sim_label": "Tel 1 – SIM 1",
            "phone": "+48600300002",
            "raw_line": "Stary Processed,Gdynia,+48600300002",
            "queued_at": now_ts - 400.0,
        },
    ]
    mock_messages["m-stale-pend"] = {"id": "m-stale-pend", "state": "Pending"}
    mock_messages["m-stale-proc"] = {"id": "m-stale-proc", "state": "Processed"}
    res3 = app.process_pending_deliveries_once(now_ts=now_ts)
    assert res3["timed_out"] == 1
    assert res3["remaining"] == 0
    assert "+48600300001" in app.state["csv_queue"]
    assert "+48600300002" not in app.state["csv_queue"]
    assert app.state["sim_health"]["1_1"]["failed_today"] == 1

    # 5. API: Ponowne włączenie Tel 2 SIM 2 czyści alert auto-pauzy + /api/sim/health-check działa
    with TestClient(app.app) as client:
        r_tog = client.post("/api/sim/toggle", json={"device_id": 2, "slot": 2, "enabled": True})
        assert r_tog.status_code == 200
        assert app.state["sim_health"]["2_2"]["auto_disabled"] is False
        assert app.state["sim_health"]["2_2"]["consecutive_failures"] == 0

        r_hc = client.post("/api/sim/health-check")
        assert r_hc.status_code == 200
        dh = r_hc.json()["device_health"]
        assert dh["2"]["online"] is True
        assert dh["2"]["recent_fail_pct"] == 50.0


def test_device_test_endpoint_reports_real_phone_failure_and_success(
    isolated_samograj,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = isolated_samograj
    poll_state = {"state": "Failed"}

    async def fast_sleep(_sec: float) -> None:
        return None

    def fake_post(url: str, json=None, auth=None, timeout=None):
        return FakeResponse(202, {"id": "test-msg-99", "state": "Pending"})

    def fake_get(url: str, params=None, auth=None, timeout=None):
        if poll_state["state"] == "Failed":
            return FakeResponse(
                200,
                {
                    "id": "test-msg-99",
                    "state": "Failed",
                    "recipients": [{"state": "Failed", "error": "Send result: RESULT_ERROR_GENERIC_FAILURE (Generic failure cause)"}],
                },
            )
        return FakeResponse(200, {"id": "test-msg-99", "state": "Sent", "recipients": [{"state": "Sent"}]})

    monkeypatch.setattr(app.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(app.requests, "post", fake_post)
    monkeypatch.setattr(app.requests, "get", fake_get)

    with TestClient(app.app) as client:
        r_fail = client.post("/api/device/test", json={"device_id": 2, "slot": 2, "phone": "601222333"})
        assert r_fail.status_code == 200
        j_fail = r_fail.json()
        assert j_fail["status"] == "error"
        assert j_fail["delivery_state"] == "Failed"
        assert "RESULT_ERROR_GENERIC_FAILURE" in j_fail["message"]

        poll_state["state"] = "Sent"
        r_ok = client.post("/api/device/test", json={"device_id": 1, "slot": 1, "phone": "601222333"})
        assert r_ok.status_code == 200
        j_ok = r_ok.json()
        assert j_ok["status"] == "ok"
        assert j_ok["delivery_state"] == "Sent"
