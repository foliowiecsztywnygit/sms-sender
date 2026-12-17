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
    monkeypatch.setattr(samograj_app, "whatsapp_worker_loop", lambda: None)
    monkeypatch.setattr(samograj_app, "ensure_worker_running", lambda: None)

    orig_state = copy.deepcopy(samograj_app.state)
    orig_sent = set(samograj_app.sent_numbers_set)
    orig_bl = set(samograj_app.blacklist_set)
    orig_bl_meta = copy.deepcopy(samograj_app.blacklist_meta)

    try:
        samograj_app.sent_numbers_set.clear()
        samograj_app.blacklist_set.clear()
        samograj_app.blacklist_meta.clear()
        samograj_app.device_timeout_cooldown_until.clear()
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
    captured: dict = {}

    def fake_post(url: str, json=None, auth=None, timeout=None):
        captured["json"] = json
        return FakeResponse(202, {"id": "msg-abc-123", "state": "Pending"})

    monkeypatch.setattr(isolated_samograj.requests, "post", fake_post)
    sim = {"device_id": 1, "slot": 1, "username": "MYVTZQ", "password": "pw", "label": "Tel 1 – SIM 1"}
    ok, skip_wait, detail, msg_id = isolated_samograj.send_sms_request("+48601111222", "Cześć", sim)
    assert (ok, skip_wait, detail, msg_id) == (True, False, "OK", "msg-abc-123")
    assert captured["json"]["ttl"] == isolated_samograj.SMSGATE_MESSAGE_TTL_SEC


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

    deleted_ids: list[str] = []

    def fake_delete(url: str, auth=None, timeout=None):
        msg_id = url.rsplit("/", 1)[-1]
        deleted_ids.append(msg_id)
        if msg_id in mock_messages:
            return FakeResponse(200, {"id": msg_id, "state": "Cancelling"})
        return FakeResponse(404, {"message": "not found"})

    monkeypatch.setattr(app.requests, "get", fake_get)
    monkeypatch.setattr(app.requests, "delete", fake_delete)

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
    assert res3["cancelled_in_smsgate"] == 1
    assert "m-stale-pend" in deleted_ids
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


def test_v10_templates_strict_single_segment_gsm7(isolated_samograj) -> None:
    app = isolated_samograj
    assert app.TEMPLATES_VERSION == 10
    dt_day = app.now_pl().replace(hour=12, minute=0)
    dt_eve = app.now_pl().replace(hour=20, minute=0)

    for day_key, raw in app.DEFAULT_DAILY_TEMPLATES.items():
        variants = [v.strip() for v in raw.split("---") if v.strip()]
        assert len(variants) == 14
        for tpl in variants:
            assert "{name" not in tpl.lower()
            for dt_val in (dt_day, dt_eve):
                for _ in range(10):
                    spun = app.resolve_spintax(tpl, {"name": "Sanatorium Testowe", "city": "Zakopane", "dt": dt_val})
                    final = app.apply_obfuscation(spun, strict_gsm7=True)
                    seg = app.count_sms_segments(final)
                    assert seg["encoding"] == "GSM-7", f"Day {day_key} non-GSM7: {final}"
                    assert seg["segments"] == 1, f"Day {day_key} >1 seg ({seg}): {final}"
                    assert seg["chars"] <= 155, f"Day {day_key} >155 chars ({seg['chars']}): {final}"
                    assert seg["chars"] <= 160
                    low = final.lower()
                    assert "brosystem" not in low
                    assert "bro system" not in low
                    assert "telefoniczn" not in low
                    assert "czy tylko telefon" not in low
                    assert "blik" not in low
                    assert "prowizj" not in low
                    assert "podglad rezerwacji" not in low

    for wa_tpl in app.DEFAULT_WA_TEMPLATES:
        low_wa = wa_tpl.lower()
        assert "telefoniczn" not in low_wa
        assert "brosystem" not in low_wa
        assert "bro system" not in low_wa


def test_canary_shadow_ban_hard_fail_and_auto_discovery(
    isolated_samograj,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = isolated_samograj
    app.state["canary_secret"] = "test-secret"
    app.state["canary_timeout_sec"] = 60.0
    app.state["canary_receiver_fallback"] = "+48500111222"
    app.state["pending_canaries"] = []
    app.state["canary_history"] = []
    app.state["sim_phone_numbers"] = {}

    counter = {"idx": 0}
    mock_msgs: dict[str, dict] = {}

    def fake_post(url: str, json=None, auth=None, timeout=None):
        counter["idx"] += 1
        mid = f"can-msg-{counter['idx']}"
        mock_msgs[mid] = {"id": mid, "state": "Delivered", "recipients": [{"state": "Delivered"}]}
        return FakeResponse(202, {"id": mid, "state": "Pending"})

    def fake_get(url: str, params=None, auth=None, timeout=None):
        mid = url.rsplit("/", 1)[-1]
        if mid in mock_msgs:
            return FakeResponse(200, mock_msgs[mid])
        return FakeResponse(404, {})

    monkeypatch.setattr(app.requests, "post", fake_post)
    monkeypatch.setattr(app.requests, "get", fake_get)
    monkeypatch.setattr(
        app.requests,
        "delete",
        lambda url, auth=None, timeout=None: FakeResponse(200, {"id": url.rsplit("/", 1)[-1], "state": "Cancelling"}),
    )

    # 1. Wyślij kanarka z Tel 2 SIM 1 -> dotrze fizycznie przez /api/canary/inbound -> VERIFIED_OK + auto-discovery numeru
    res1 = app.send_canary_for_sim(2, 1)
    assert res1["status"] == "ok"
    tok1 = res1["canary"]["canary_id"]

    with TestClient(app.app) as client:
        # Zwykły SMS nie jest kanarkiem -> is_canary=False (idzie do Chatwoota)
        r_norm = client.post("/api/canary/inbound", json={
            "secret": "test-secret",
            "from_phone": "+48601999888",
            "to_device_id": 1,
            "to_sim": 1,
            "text": "Dziekuje, poprosze o link",
        })
        assert r_norm.status_code == 200
        assert r_norm.json()["is_canary"] is False

        # Kanarek [CHK-...] -> is_canary=True, matched=True, zapisuje odkryty numer dla 2_1
        r_can = client.post("/api/canary/inbound", json={
            "secret": "test-secret",
            "from_phone": "+48500222333",
            "to_device_id": 1,
            "to_sim": 1,
            "text": res1["canary"]["text"],
        })
        assert r_can.status_code == 200
        j_can = r_can.json()
        assert j_can["is_canary"] is True
        assert j_can["matched"] is True
        assert app.state["sim_phone_numbers"]["2_1"] == "+48500222333"
        assert app.state["sim_health"]["2_1"]["canary_status"] == "VERIFIED_OK"

    # 2. Wyślij kanarka z Tel 1 SIM 2: API mówi Delivered, ale SMS fizycznie NIE dociera przez >75s -> SHADOW_BANNED + AUTO-PAUZA!
    res2 = app.send_canary_for_sim(1, 2)
    assert res2["status"] == "ok"
    # Pierwsze sprawdzenie w T+10s aktualizuje api_state = Delivered, ale jeszcze przed timeoutem
    res_poll_early = app.process_pending_canaries_once(now_ts=time.time() + 10.0)
    assert res_poll_early["shadow_banned"] == 0
    assert app.state["pending_canaries"][0]["api_state"] == "Delivered"

    # Po upływie timeoutu (>60s) bez /api/canary/inbound -> SHADOW_BANNED i wyłącza Tel 1 SIM 2
    res_poll_late = app.process_pending_canaries_once(now_ts=time.time() + 80.0)
    assert res_poll_late["shadow_banned"] == 1
    assert app.state["sim_health"]["1_2"]["canary_status"] == "SHADOW_BANNED"
    assert app.state["sim_health"]["1_2"]["auto_disabled"] is True
    assert app.state["sim_health"]["1_2"]["needs_replacement"] is True
    dev1 = next(d for d in app.state["devices"] if d["id"] == 1)
    assert next(s for s in dev1["sims"] if s["slot"] == 2)["enabled"] is False

    # 3. Kanarek z Tel 1 SIM 1: API zwraca Failed -> HARD_FAIL i auto-pauza
    res3 = app.send_canary_for_sim(1, 1)
    assert res3["status"] == "ok"
    mid3 = res3["canary"]["msg_id"]
    mock_msgs[mid3] = {
        "id": mid3,
        "state": "Failed",
        "recipients": [{"state": "Failed", "error": "RESULT_ERROR_GENERIC_FAILURE"}],
    }
    res_poll_fail = app.process_pending_canaries_once(now_ts=time.time() + 5.0)
    assert res_poll_fail["failed"] == 1
    assert app.state["sim_health"]["1_1"]["canary_status"] == "HARD_FAIL"
    assert app.state["sim_health"]["1_1"]["needs_replacement"] is True
    assert next(s for s in dev1["sims"] if s["slot"] == 1)["enabled"] is False

    # 4. pick_canary_receiver pomija telefon offline (nawet jeśli miał VERIFIED_OK)
    app.state["device_health"] = {
        "1": {"online": True, "checked_at": time.time()},
        "2": {"online": False, "checked_at": time.time()},
    }
    app.state["sim_phone_numbers"] = {"1_1": "+48500111222", "2_1": "+48500222333"}
    app.state["canary_receiver_fallback"] = "+48500222333"  # przypisany do offline Tel 2 -> też pominięty
    assert app.pick_canary_receiver(1) is None

    app.state["canary_receiver_fallback"] = "+48500999888"  # zewnętrzny odbiornik online
    picked = app.pick_canary_receiver(1)
    assert picked is not None and picked["phone"] == "+48500999888"


def test_sim_replacement_marking_and_1day_warmup(isolated_samograj) -> None:
    from datetime import timedelta

    app = isolated_samograj
    app.state["daily_limit_per_sim"] = 80
    app.state["sim_phone_numbers"] = {"2_1": "+48500111999"}
    app.state["sent_today_per_sim"] = {"2_1": 15}

    with TestClient(app.app) as client:
        # 1. Ręczne oznaczenie Tel 2 SIM 1 jako DO WYMIANY wyłącza SIM i wyklucza z get_interleaved_sims
        r_mark = client.post(
            "/api/sim/mark-replacement",
            json={"device_id": 2, "slot": 1, "needs_replacement": True, "reason": "Shadow-ban Orange"},
        )
        assert r_mark.status_code == 200
        assert app.state["sim_health"]["2_1"]["needs_replacement"] is True
        dev2 = next(d for d in app.state["devices"] if d["id"] == 2)
        assert next(s for s in dev2["sims"] if s["slot"] == 1)["enabled"] is False

        active_keys = [s["key"] for s in app.get_interleaved_sims(app.state["devices"], check_daily_limit=False)[0]]
        assert "2_1" not in active_keys

        # 2. Potwierdzenie wymiany na nową SIM -> zeruje błędy i stary numer, włącza SIM i startuje rozgrzewkę D1 (limit 40)
        r_rep = client.post(
            "/api/sim/replaced",
            json={"device_id": 2, "slot": 1, "new_phone_number": "600888777", "enable_now": True, "start_warmup": True},
        )
        assert r_rep.status_code == 200
        j_rep = r_rep.json()
        assert j_rep["replaced_count"] == 1
        assert j_rep["warmup_day"] == 1
        assert j_rep["effective_limit"] == 40
        assert app.state["sim_health"]["2_1"]["needs_replacement"] is False
        assert app.state["sim_phone_numbers"]["2_1"] == "+48600888777"
        assert app.state["sent_today_per_sim"]["2_1"] == 0

        # Sprawdź egzekwowanie limitu rozgrzewki w get_interleaved_sims
        app.state["sent_today_per_sim"]["2_1"] = 40
        avail_keys = [s["key"] for s in app.get_interleaved_sims(app.state["devices"], check_daily_limit=True)[0]]
        assert "2_1" not in avail_keys  # Limit D1 = 40 osiągnięty!

        # Dzień 2 (wczorajsza data startu) -> pełny limit 80 (koniec 1-dniowej rozgrzewki)
        today_d = app.now_pl().date()
        app.state["sim_health"]["2_1"]["warmup_start_date"] = (today_d - timedelta(days=1)).strftime("%Y-%m-%d")
        assert app.get_effective_sim_daily_limit("2_1") == (80, 0)
        avail_keys_d2 = [s["key"] for s in app.get_interleaved_sims(app.state["devices"], check_daily_limit=True)[0]]
        assert "2_1" in avail_keys_d2

        # Stan /api/state zwraca licznik i efektywne limity
        st = client.get("/api/state").json()
        assert st["sims_needing_replacement_count"] == 0
        assert st["effective_sim_limits"]["2_1"] == 80
        assert st["sim_warmup_days"]["2_1"] == 0


def test_timeout_cancel_409_no_requeue_offline_filter_and_orphan_sweep(
    isolated_samograj,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    app = isolated_samograj
    now_ts = time.time()
    app.state["sim_fail_threshold"] = 2
    app.state["sent_today_total"] = 5
    app.state["sent_today_per_sim"] = {"1_1": 3}

    # 1. Timeout + auto-pause NIE oznacza karty do wymiany SIM (needs_replacement=False)
    app.state["csv_queue"] = ""
    app.sent_numbers_set.update({"+48600400001", "+48600400002", "+48600400003", "+48600400004"})
    app.state["pending_deliveries"] = [
        {
            "msg_id": "m-to-1",
            "device_id": 1,
            "slot": 1,
            "sim_key": "1_1",
            "sim_label": "Tel 1 – SIM 1",
            "phone": "+48600400001",
            "raw_line": "Obiekt TO1,Sopot,+48600400001",
            "queued_at": now_ts - 250.0,
        },
        {
            "msg_id": "m-to-2",
            "device_id": 1,
            "slot": 1,
            "sim_key": "1_1",
            "sim_label": "Tel 1 – SIM 1",
            "phone": "+48600400002",
            "raw_line": "Obiekt TO2,Sopot,+48600400002",
            "queued_at": now_ts - 250.0,
        },
        {
            "msg_id": "m-409",
            "device_id": 2,
            "slot": 1,
            "sim_key": "2_1",
            "sim_label": "Tel 2 – SIM 1",
            "phone": "+48600400003",
            "raw_line": "Obiekt 409,Gdynia,+48600400003",
            "queued_at": now_ts - 250.0,
        },
        {
            "msg_id": "m-cancelled",
            "device_id": 2,
            "slot": 2,
            "sim_key": "2_2",
            "sim_label": "Tel 2 – SIM 2",
            "phone": "+48600400004",
            "raw_line": "Obiekt Canc,Hel,+48600400004",
            "queued_at": now_ts - 40.0,
        },
    ]

    mock_msgs = {
        "m-to-1": {"id": "m-to-1", "state": "Pending"},
        "m-to-2": {"id": "m-to-2", "state": "Pending"},
        "m-409": {"id": "m-409", "state": "Pending"},
        "m-cancelled": {"id": "m-cancelled", "state": "Cancelled"},
    }
    delete_calls: list[str] = []

    def fake_get(url: str, params=None, auth=None, timeout=None):
        if url.endswith("/device"):
            return FakeResponse(200, [{"name": "DevMock", "lastSeen": "2026-12-08T10:00:00Z", "simCards": []}])
        if url.endswith("/messages"):
            stale_iso = (app.now_pl() - timedelta(seconds=300)).isoformat()
            return FakeResponse(
                200,
                [
                    {
                        "id": "m-orphan-1",
                        "state": "Pending",
                        "states": {"Pending": stale_iso},
                        "recipients": [{"phoneNumber": "+48600500999"}],
                    }
                ],
            )
        mid = url.rsplit("/", 1)[-1]
        if mid in mock_msgs:
            return FakeResponse(200, mock_msgs[mid])
        return FakeResponse(404, {})

    def fake_delete(url: str, auth=None, timeout=None):
        mid = url.rsplit("/", 1)[-1]
        delete_calls.append(mid)
        if mid == "m-409":
            return FakeResponse(409, {"message": "already processed"})
        return FakeResponse(200, {"id": mid, "state": "Cancelling"})

    monkeypatch.setattr(app.requests, "get", fake_get)
    monkeypatch.setattr(app.requests, "delete", fake_delete)

    res = app.process_pending_deliveries_once(now_ts=now_ts)
    assert res["timed_out"] == 2
    assert res["cancelled_in_smsgate"] == 3  # m-to-1, m-to-2, m-cancelled
    assert "m-409" in delete_calls
    # 409 zostaje w pending_deliveries (do czasu Sent/Failed lub 2x timeout) i NIE wraca do csv_queue!
    assert res["remaining"] == 1
    assert app.state["pending_deliveries"][0]["msg_id"] == "m-409"
    assert "+48600400001" in app.state["csv_queue"]
    assert "+48600400002" in app.state["csv_queue"]
    assert "+48600400004" in app.state["csv_queue"]
    assert "+48600400003" not in app.state["csv_queue"]
    assert app.state["sim_health"]["1_1"]["auto_disabled"] is True
    assert bool(app.state["sim_health"]["1_1"].get("needs_replacement")) is False

    # 2. filter_responsive_sims: NIE blokuje po samym offline/lastSeen, ale pomija telefon w przerwie po timeoucie ORAZ telefon z >=2 wiszącymi pending_deliveries
    app.state["devices"][0]["sims"][0]["enabled"] = True  # włącz z powrotem 1_1
    app.state["device_health"] = {
        "1": {"online": False, "checked_at": now_ts - 30.0},
        "2": {"online": True, "checked_at": now_ts - 30.0},
    }
    app.state["pending_deliveries"] = []
    app.device_timeout_cooldown_until.clear()
    all_sims, _ = app.get_interleaved_sims(app.state["devices"], check_daily_limit=False)
    # Samo online: False nie robi deadlocka dla Tel 1!
    resp_no_deadlock, _ = app.filter_responsive_sims(all_sims, now_ts=now_ts)
    assert any(s["device_id"] == 1 for s in resp_no_deadlock)

    # Cooldown po realnym timeoucie blokuje Tel 1 do wygaśnięcia, a >=2 pendingi blokują Tel 2
    app.device_timeout_cooldown_until[1] = now_ts + 300.0
    app.state["pending_deliveries"] = [
        {"msg_id": "p1", "device_id": 2, "queued_at": now_ts - 45.0},
        {"msg_id": "p2", "device_id": 2, "queued_at": now_ts - 50.0},
    ]
    resp_sims, skip_reasons = app.filter_responsive_sims(all_sims, now_ts=now_ts)
    assert resp_sims == []
    assert any("Tel 1 w 10-min przerwie po timeoucie" in r for r in skip_reasons)
    assert any("Tel 2 ma 2 nieodebranych SMS" in r for r in skip_reasons)

    # Po upływie cooldownu Tel 1 sam się odblokowuje bez konieczności ręcznej interwencji
    resp_after_cooldown, _ = app.filter_responsive_sims(all_sims, now_ts=now_ts + 301.0)
    assert any(s["device_id"] == 1 for s in resp_after_cooldown)
    assert not any(s["device_id"] == 2 for s in resp_after_cooldown)

    # Gdy Tel 2 zejdzie poniżej 2 zaległych pendingów -> również wraca
    app.state["pending_deliveries"] = [{"msg_id": "p1", "device_id": 2, "queued_at": now_ts - 45.0}]
    resp_sims2, _ = app.filter_responsive_sims(all_sims, now_ts=now_ts)
    assert all(s["device_id"] == 2 for s in resp_sims2)
    assert len(resp_sims2) > 0

    # 3. check_all_devices_health sprząta osierocony stary Pending w SMSGate i cofa numer do kolejki
    app.state["csv_queue"] = ""
    app.sent_numbers_set.add("+48600500999")
    app.check_all_devices_health()
    assert "m-orphan-1" in delete_calls
    assert "+48600500999" in app.state["csv_queue"]
    assert "+48600500999" not in app.sent_numbers_set


def test_canary_pending_timeout_does_not_trigger_false_shadow_ban(
    isolated_samograj,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = isolated_samograj
    now_ts = time.time()
    app.state["canary_timeout_sec"] = 75.0
    app.state["canary_history"] = []
    app.state["pending_canaries"] = [
        {
            "canary_id": "PEND1",
            "msg_id": "m-can-pend",
            "device_id": 1,
            "slot": 2,
            "sim_key": "1_2",
            "sim_label": "Tel 1 – SIM 2",
            "api_state": "Pending",
            "queued_at": now_ts - 90.0,
        },
        {
            "canary_id": "SENT1",
            "msg_id": "m-can-sent",
            "device_id": 2,
            "slot": 1,
            "sim_key": "2_1",
            "sim_label": "Tel 2 – SIM 1",
            "api_state": "Sent",
            "queued_at": now_ts - 90.0,
        },
    ]

    deleted_ids: list[str] = []

    def fake_get(url: str, auth=None, timeout=None):
        if url.endswith("/m-can-pend"):
            return FakeResponse(200, {"id": "m-can-pend", "state": "Pending"})
        if url.endswith("/m-can-sent"):
            return FakeResponse(200, {"id": "m-can-sent", "state": "Sent"})
        return FakeResponse(404, {})

    def fake_delete(url: str, auth=None, timeout=None):
        deleted_ids.append(url.rsplit("/", 1)[-1])
        return FakeResponse(200, {"state": "Cancelling"})

    monkeypatch.setattr(app.requests, "get", fake_get)
    monkeypatch.setattr(app.requests, "delete", fake_delete)

    res = app.process_pending_canaries_once(now_ts=now_ts)
    assert res["shadow_banned"] == 1
    assert "m-can-pend" in deleted_ids
    assert "m-can-sent" not in deleted_ids

    # Tel 1 SIM 2 (API=Pending): NIE wyłączony, NIE oznaczony do wymiany, tylko 10-min cooldown telefonu
    assert app.state["devices"][0]["sims"][1]["enabled"] is True
    assert app.state["sim_health"]["1_2"]["canary_status"] == "DEVICE_TIMEOUT"
    assert bool(app.state["sim_health"]["1_2"].get("needs_replacement")) is False
    assert app.device_timeout_cooldown_until.get(1, 0) > now_ts

    # Tel 2 SIM 1 (API=Sent): prawdziwy SHADOW_BANNED -> wyłączony i oznaczony do wymiany
    assert app.state["devices"][1]["sims"][0]["enabled"] is False
    assert app.state["sim_health"]["2_1"]["canary_status"] == "SHADOW_BANNED"
    assert app.state["sim_health"]["2_1"]["needs_replacement"] is True


def test_pick_canary_receiver_skips_no_service_and_disabled_dead_sims(isolated_samograj) -> None:
    app = isolated_samograj
    now_ts = time.time()
    app.state["device_health"] = {
        "1": {"online": True, "checked_at": now_ts},
        "2": {"online": True, "checked_at": now_ts},
    }
    app.state["sim_phone_numbers"] = {
        "1_1": "+48736295496",
        "2_1": "+48603764788",
        "2_2": "+48889564268",
    }
    app.state["devices"][1]["sims"][0]["enabled"] = False
    app.state["devices"][1]["sims"][1]["enabled"] = True
    app.state["sim_health"] = {
        "2_1": {
            "canary_status": "HARD_FAIL",
            "needs_replacement": True,
            "last_error": "Kanarek HARD_FAIL: RESULT_ERROR_NO_SERVICE",
        },
        "2_2": {
            "canary_status": "VERIFIED_OK",
            "needs_replacement": False,
            "last_error": "",
        },
    }
    rec = app.pick_canary_receiver(1)
    assert rec is not None
    assert rec["sim_key"] == "2_2"
    assert rec["phone"] == "+48889564268"

    # Jeśli wszystkie karty na Tel 2 są martwe (NO_SERVICE) -> NIE zwraca martwego numeru!
    app.state["devices"][1]["sims"][1]["enabled"] = False
    app.state["sim_health"]["2_2"] = {
        "canary_status": "HARD_FAIL",
        "needs_replacement": True,
        "last_error": "RESULT_ERROR_NO_SERVICE",
    }
    app.state["canary_receiver_fallback"] = "+48736295496"
    assert app.pick_canary_receiver(1) is None


def test_canary_human_conversation_and_tagless_matching(
    isolated_samograj,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = isolated_samograj
    app.state["canary_secret"] = "test-secret"
    app.state["canary_timeout_sec"] = 120.0
    app.state["canary_auto_reply_enabled"] = False
    app.state["canary_threads"] = {}
    app.state["pending_canaries"] = []
    app.state["canary_history"] = []
    app.state["canary_bridge_version"] = ""
    app.state["canary_omit_tag"] = False
    app.state["sim_phone_numbers"] = {
        "1_1": "+48736295496",
        "2_1": "+48889564268",
    }
    now_ts = time.time()
    app.state["device_health"] = {
        "1": {"online": True, "checked_at": now_ts},
        "2": {"online": True, "checked_at": now_ts},
    }
    app.state["devices"][0]["sims"][0]["enabled"] = True
    app.state["devices"][1]["sims"][0]["enabled"] = True

    sent_payloads: list[dict] = []

    def fake_send(phone, text, sim_info, skip_blacklist=False):
        sent_payloads.append({"phone": phone, "text": text, "sim": sim_info["key"]})
        return True, 202, "OK", f"mid-{len(sent_payloads)}"

    monkeypatch.setattr(app, "send_sms_request", fake_send)

    # 1. Dopóki sms-bridge nie zgłosi >= 2.2, treść jest krótka i ludzka, ale zachowuje [CHK-XXXX]
    res_old = app.send_canary_for_sim(1, 1, target_phone="+48889564268")
    assert res_old["status"] == "ok"
    txt_old = res_old["canary"]["text"]
    assert "[CHK-" in txt_old
    assert "rezerwacj" not in txt_old.lower()
    assert len(txt_old) < 70

    # 2. Po zgłoszeniu sms-bridge 2.2 przez GET /api/canary/status?bridge=2.2-human-canary tag znika!
    with TestClient(app.app) as client:
        st_res = client.get("/api/canary/status?bridge=2.2-human-canary")
        assert st_res.status_code == 200
        assert st_res.json()["canary_tagless_active"] is True

        app.state["pending_canaries"] = []
        res_new = app.send_canary_for_sim(2, 1, target_phone="+48736295496")
        assert res_new["status"] == "ok"
        txt_new = res_new["canary"]["text"]
        assert "[CHK-" not in txt_new
        assert txt_new != txt_old.split(" [CHK-")[0]  # kolejna tura tej samej rozmowy!

        # 3. Odbiór bez tagu [CHK-...] od własnego numeru -> VERIFIED_OK
        r_in = client.post("/api/canary/inbound", json={
            "secret": "test-secret",
            "bridge_version": "2.2-human-canary",
            "from_phone": "+48889564268",
            "to_device_id": 1,
            "to_sim": 1,
            "text": txt_new,
        })
        assert r_in.status_code == 200
        j_in = r_in.json()
        assert j_in["is_canary"] is True
        assert j_in["matched"] is True
        assert app.state["sim_health"]["2_1"]["canary_status"] == "VERIFIED_OK"

        # 4. Kolejna luźna odpowiedź od własnego SIM (bez pending) -> is_canary=True, is_reply=True (nie leci do Chatwoot)
        r_rep = client.post("/api/canary/inbound", json={
            "secret": "test-secret",
            "from_phone": "+48736295496",
            "to_device_id": 2,
            "to_sim": 1,
            "text": "Spoko, dzieki",
        })
        assert r_rep.status_code == 200
        assert r_rep.json()["is_canary"] is True
        assert r_rep.json()["is_reply"] is True

        # 5. Zwykły klient (obcy numer) -> is_canary=False (leci do Chatwoot)
        r_ext = client.post("/api/canary/inbound", json={
            "secret": "test-secret",
            "from_phone": "+48501000111",
            "to_device_id": 1,
            "to_sim": 1,
            "text": "Spoko, dzieki",
        })
        assert r_ext.status_code == 200
        assert r_ext.json()["is_canary"] is False

    # 6. Auto-odpowiedź wysyła 1 krótką ludzką kwestię zwrotną bez dodawania do pending_canaries
    app.state["pending_canaries"] = []
    before_count = len(sent_payloads)
    ok_sched = app._schedule_canary_human_reply(
        reply_device_id=1,
        reply_slot=1,
        to_phone="+48889564268",
        sender_sim_key="2_1",
        delay_sec=0.0,
    )
    assert ok_sched is True
    deadline = time.time() + 2.0
    while len(sent_payloads) == before_count and time.time() < deadline:
        time.sleep(0.05)
    assert len(sent_payloads) == before_count + 1
    assert "[CHK-" not in sent_payloads[-1]["text"]
    assert sent_payloads[-1]["phone"] == "+48889564268"
    assert app.state["pending_canaries"] == []
