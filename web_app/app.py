#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SMS Sender PRO – SAMOGRAJ 24/7 (Autopilot 7 Dni w Tygodniu)
Wersja Webowa (FastAPI + Coolify Docker)

Funkcje Samograja:
- Praca ciągła 7 dni w tygodniu (Always-On) z automatycznym startem po restarcie kontenera
- Osobne, kontekstowe zestawy szablonów SMS (ze spintaxem) na każdy dzień tygodnia (Poniedziałek – Niedziela)
- Harmonogram godzinowy (czas polski Europe/Warsaw) z automatyczną przerwą nocną i wznowieniem rano
- Płynna wysyłka pojedynczych SMS-ów z dużymi, bezpiecznymi odstępami oraz dziennymi limitami na kartę SIM
- Zarządzanie telefonami i kartami SIM w czasie rzeczywistym (włącz/wyłącz SIM 1 kliknięciem, dodawanie/edycja/usuwanie telefonów w locie)
- Kolejka leadów z dorzucaniem w locie ("Dorzuć do kolejki") i trwałą bazą wysłanych numerów (ochrona przed duplikatami)
- Wszystkie parametry zmieniane na żywo w trakcie działania maszyny bez konieczności restartu
"""

import asyncio
import csv
import io
import json
import os
import random
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from requests.auth import HTTPBasicAuth

# ──────────────────────────────────────────────
# STali I KONFIGURACJA PODSTAWOWA
# ──────────────────────────────────────────────
API_URL = os.environ.get("SMSGATE_API_URL", "https://hcaved3nfubzkldp1bhla2xd.51.68.130.22.sslip.io/api/3rdparty/v1/messages")
SMSGATE_BASE_URL = API_URL.rsplit("/messages", 1)[0]

DELIVERY_POLL_INTERVAL_SEC = 6.0
DELIVERY_MIN_AGE_SEC = 6.0
DELIVERY_TIMEOUT_SEC = 180.0
SMSGATE_MESSAGE_TTL_SEC = 240
MAX_PENDING_PER_DEVICE = 2
PENDING_STALE_GUARD_SEC = 30.0
DEVICE_TIMEOUT_COOLDOWN_SEC = 600.0
DEVICE_HEALTH_INTERVAL_SEC = 180.0
MAX_REQUEUE_PER_PHONE = 2

device_timeout_cooldown_until: dict[int, float] = {}

CANARY_DEFAULT_INTERVAL_SMS = 20
CANARY_DEFAULT_TIMEOUT_SEC = 75.0
SIM_WARMUP_RAMP = (40,)
EVOLUTION_API_URL = os.environ.get("EVOLUTION_API_URL", "https://wa-evo-bro.51.68.130.22.sslip.io").rstrip("/")
EVOLUTION_API_KEY = os.environ.get("EVOLUTION_API_KEY", "bro-wa-evo-2026-x9k4m2p7")
CANARY_SECRET = os.environ.get("CANARY_SECRET", "bro-canary-2026")

try:
    PL_TZ = ZoneInfo("Europe/Warsaw")
except Exception:
    PL_TZ = None

DAY_NAMES_PL = {
    0: "Poniedziałek",
    1: "Wtorek",
    2: "Środa",
    3: "Czwartek",
    4: "Piątek",
    5: "Sobota",
    6: "Niedziela",
}

DEFAULT_DEVICES = [
    {
        "id": 1,
        "name": "Telefon 1 (Dual SIM)",
        "username": "MYVTZQ",
        "password": "eyjzqerafikelw",
        "sims": [
            {"slot": 1, "enabled": True, "label": "Tel 1 – SIM 1"},
            {"slot": 2, "enabled": True, "label": "Tel 1 – SIM 2"},
        ],
    },
    {
        "id": 2,
        "name": "Telefon 2 (Dual SIM)",
        "username": "JTGQYJ",
        "password": "9z9mmyzswkfdxm",
        "sims": [
            {"slot": 1, "enabled": True, "label": "Tel 2 – SIM 1"},
            {"slot": 2, "enabled": True, "label": "Tel 2 – SIM 2"},
        ],
    },
    {
        "id": 3,
        "name": "Telefon 3 (Dual SIM)",
        "username": "DQZDJ-",
        "password": "-xdgjpzxmurnns",
        "sims": [
            {"slot": 1, "enabled": True, "label": "Tel 3 – SIM 1"},
            {"slot": 2, "enabled": True, "label": "Tel 3 – SIM 2"},
        ],
    },
    {
        "id": 4,
        "name": "Telefon 4 (Dual SIM)",
        "username": "69VQFK",
        "password": "a33g_l_ml7vkw_",
        "sims": [
            {"slot": 1, "enabled": True, "label": "Tel 4 – SIM 1"},
            {"slot": 2, "enabled": True, "label": "Tel 4 – SIM 2"},
        ],
    },
    {
        "id": 5,
        "name": "Telefon 5 (Single SIM)",
        "username": "7V_QA7",
        "password": "ulat1p8gnj27lb",
        "sims": [
            {"slot": 1, "enabled": True, "label": "Tel 5 – SIM 1"},
            {"slot": 2, "enabled": False, "label": "Tel 5 – SIM 2"},
        ],
    },
]

# ──────────────────────────────────────────────
# GOTOWE SZABLONY NA 7 DNI TYGODNIA (PON – NIEDZ)
# Składnia {PORA: rano (do 12:00) | popołudnie (12:00-17:00) | wieczór (od 17:00)}
# gwarantuje brak oksymoronów (np. brak "wieczornej kawy" czy "poranka" wieczorem).
# ──────────────────────────────────────────────
TEMPLATES_VERSION = 10

_V10_SMS_VARIANTS = [
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Robie strony z kalendarzem rezerwacji dla noclegow. Zlozylem krotkie demo dla Was - podeslac link?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Zrobilem przykladowa strone z rezerwacjami online pod Was - wrzucic link do obejrzenia?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Pomagam miejscom noclegowym robic wlasne strony z rezerwacjami bez portali. Wyslac krotkie demo?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Tworze proste strony z wlasnym kalendarzem pokoi. Moge podeslac krotki przyklad albo oferte na maila?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Zajmuje sie stronami z rezerwacjami online dla noclegow. Mysleliscie o takim rozwiazaniu u siebie?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Przygotowalem wstepny projekt strony z kalendarzem noclegow pod Was - rzucicie okiem w wolnej chwili?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Skladam strony noclegowe z bezposrednia rezerwacja online. Moge Wam wyslac krotkie demo do sprawdzenia?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Mam gotowy przyklad nowej strony z kalendarzem rezerwacji pod Was - podeslac link na minutke?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Robie wlasne systemy rezerwacji na strony noclegowe, bez posrednikow. Czy to u Was aktualny temat?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Zlozylem probna wersje strony rezerwacyjnej pod Was. Podeslac link albo krotka oferte na maila?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Buduje proste strony z kalendarzem rezerwacji dla wlascicieli noclegow. Zerkniecie na krotkie demo?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Chcecie zobaczyc gotowy przyklad strony z wlasna rezerwacja pokoi pod Was? Moge od razu podeslac link.",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Pomagam przejsc z samych telefonow i portali na wlasna strone z kalendarzem. Wyslac krotki przyklad?",
    "{PORA: Dzien dobry | Dzien dobry | Dobry wieczor}, {tu Krzysztof | Krzysztof z tej strony}. Stworzylem krotkie demo strony noclegowej z rezerwacja online pod Was - moge Wam podeslac do wgladu?",
]

DEFAULT_DAILY_TEMPLATES = {
    str(day_idx): "\n---\n".join(
        _V10_SMS_VARIANTS[(day_idx + offset) % len(_V10_SMS_VARIANTS)]
        for offset in range(len(_V10_SMS_VARIANTS))
    )
    for day_idx in range(7)
}


# ──────────────────────────────────────────────
# ŚCIEŻKI DANYCH (TRWAŁY WOLUMEN COOLIFY)
# ──────────────────────────────────────────────
DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "sms_state.json"
SENT_NUMBERS_FILE = DATA_DIR / "sent_numbers.json"
BLACKLIST_FILE = DATA_DIR / "blacklist.json"
OUTBOUND_SMS_LOG_FILE = DATA_DIR / "outbound_cold_sms.jsonl"
AUTOMATION_BACKEND_URL = os.environ.get(
    "AUTOMATION_BACKEND_URL",
    "http://brosystems-automation-backend:8000",
).rstrip("/")
BLACKLIST_SYNC_INTERVAL_SEC = 120.0


def record_outbound_cold_sms_context(
    phone: str,
    clean_text: str,
    sim_label: str,
    name: str = "",
    city: str = "",
) -> None:
    """
    Zapisuje dokładną treść pierwszego wysłanego SMS-a dla Agenta AI w Chatwoocie:
    1. Trwale do lokalnego pliku JSONL na wolumenie,
    2. Nieblokująco (w osobnym wątku, timeout 2.5s) do automation-backend (/api/outbound-sms).
    """
    entry = {
        "phone": phone,
        "message_text": clean_text,
        "sim_label": sim_label,
        "name": name,
        "city": city,
        "sent_at": time.time(),
    }
    try:
        with OUTBOUND_SMS_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"Ostrzeżenie zapisu outbound_cold_sms.jsonl: {exc}")

    def _notify_backend() -> None:
        for base_u in (
            AUTOMATION_BACKEND_URL,
            "https://demo.brosystems.pl",
            "https://x034m4d12xe0ew1maz754kld.51.68.130.22.sslip.io",
            "http://51.68.130.22:3080",
            "http://127.0.0.1:8000",
        ):
            if not base_u:
                continue
            try:
                r = requests.post(f"{base_u}/api/outbound-sms", json=entry, timeout=2.5)
                if r.status_code < 300:
                    break
            except Exception:
                continue

    threading.Thread(target=_notify_backend, daemon=True).start()

BASE_DIR = Path(__file__).resolve().parent


def now_pl() -> datetime:
    if PL_TZ is not None:
        return datetime.now(PL_TZ)
    return datetime.now()


# ──────────────────────────────────────────────
# STAN APLIKACJI I BAZA WYSŁANYCH NUMERÓW
# ──────────────────────────────────────────────
DEFAULT_WA_TEMPLATES = [
    "{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}, tu Krzysztof. Robię strony z kalendarzem rezerwacji online dla noclegów. Złożyłem krótkie demo pod Was — mogę podesłać link do obejrzenia?",
    "{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}, Krzysztof z tej strony. Pomagam miejscom noclegowym uruchomić własną stronę z rezerwacjami bez portali — mogę wysłać krótki przykład albo ofertę na maila?",
    "{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}, tu Krzysztof. Przygotowałem wstępny projekt strony noclegowej z kalendarzem rezerwacji pod Was — rzucicie okiem w wolnej chwili?",
]

state = {
    "status": "IDLE",               # IDLE, RUNNING, PAUSED
    "worker_phase": "IDLE",         # IDLE, SENDING, WAITING_INTERVAL, NIGHT_SLEEP, WAITING_FOR_LEADS, DAILY_LIMIT_REACHED, NO_ACTIVE_SIM
    "worker_phase_detail": "Gotowy do pracy",
    "next_send_at": 0.0,            # Timestamp kolejnej wysyłki (do odliczania na żywo)
    "csv_queue": "",                # Kolejka oczekujących wierszy CSV (linia 1 = następny do wysyłki)
    "templates_version": TEMPLATES_VERSION,
    "daily_templates": DEFAULT_DAILY_TEMPLATES.copy(),
    "devices": json.loads(json.dumps(DEFAULT_DEVICES)),
    "sim_step": 0,
    # Odstępy czasowe (domyślnie duże odstępy dla samograja: 180s - 420s = 3 - 7 minut między SMS)
    "interval_min": 180.0,
    "interval_max": 420.0,
    "same_phone_cooldown": 45.0,
    "daily_limit_per_sim": 40,      # 0 = brak limitu (bezpieczne 40 1-segmentowych SMS/SIM)
    # Harmonogram dobowy i tygodniowy
    "schedule_enabled": True,
    "workdays_start": "09:00",
    "workdays_end": "17:30",
    "weekend_start": "10:00",
    "weekend_end": "16:00",
    "active_days": [0, 1, 2, 3, 4, 5, 6],
    # Opcje anty-spam i duplikaty
    "obfuscation_enabled": True,
    "gsm7_strict_enabled": True,    # Wymusza czyste GSM-7 (brak polskich znakow / 160 znakow na segment)
    "skip_duplicates": True,
    "smart_greeting_enabled": True,  # Automatyczny dobór: Dzień dobry (w dzień) / Dobry wieczór (od 17:00)
    # Statystyki dzienne i całkowite
    "stats_date": "",
    "sent_today_total": 0,
    "sent_today_per_sim": {},       # np. {"1_1": 12, "1_2": 11}
    "sent_total_all_time": 0,
    "failed_today": 0,
    "requeued_today": 0,
    "requeued_phones_today": {},
    "sim_auto_pause_enabled": True,
    "sim_fail_threshold": 5,
    "auto_requeue_failed": True,
    "sim_health": {},               # np. {"1_1": {"consecutive_failures": 0, "failed_today": 0, ...}}
    "device_health": {},            # np. {"1": {"online": True, "recent_fail_pct": 0.0, ...}}
    "pending_deliveries": [],       # Wysłane do bramki, oczekujące na status Sent / Failed z telefonu
    # Sprawdzarka między telefonami (Canary Shadow-Ban Detector)
    "canary_enabled": True,
    "canary_interval_sms": CANARY_DEFAULT_INTERVAL_SMS,
    "canary_timeout_sec": CANARY_DEFAULT_TIMEOUT_SEC,
    "canary_auto_pause_shadowban": True,
    "canary_secret": CANARY_SECRET,
    "canary_receiver_fallback": "",
    "canary_threads": {},           # np. {"1_1__2_1": {"thread_idx": 0, "turn": 1, "updated_at": ...}}
    "canary_bridge_version": "",    # np. "2.2-human-canary" (wykrywane automatycznie z sms-bridge)
    "canary_omit_tag": False,       # wymusza brak [CHK-XXXX] (automatycznie włączone gdy bridge >= 2.2)
    "canary_auto_reply_enabled": True,  # 1 opóźniona ludzka odpowiedź zwrotna po odbiorze kanarka
    "sim_phone_numbers": {},        # np. {"1_1": "+48500111222"}
    "sim_smsgate_hints": {},        # np. {"1_1": {"masked_phone": "********5496", "carrier": "*******e.pl"}}
    "pending_canaries": [],
    "canary_history": [],
    # Moduł WhatsApp (Evolution API + Chatwoot) - domyślnie PAUSED!
    "wa_status": "PAUSED",
    "wa_worker_phase": "PAUSED",
    "wa_worker_phase_detail": "Wstrzymano (zeskanuj QR telefonów przed startem)",
    "wa_next_send_at": 0.0,
    "wa_instances": ["tel1", "tel2", "tel3", "tel4"],
    "wa_instance_step": 0,
    "wa_daily_limit_per_instance": 20,
    "wa_interval_min": 120.0,
    "wa_interval_max": 300.0,
    "wa_sent_today_total": 0,
    "wa_sent_today_per_instance": {},
    "wa_sent_numbers": [],
    "wa_queue": "",
    "wa_templates": list(DEFAULT_WA_TEMPLATES),
    "wa_logs": [],
    "last_sent_info": None,         # {"time": ..., "phone": ..., "name": ..., "sim": ...}
    "logs": [],
}

sent_numbers_set: set[str] = set()
blacklist_set: set[str] = set()
blacklist_meta: dict[str, dict] = {}

worker_thread: threading.Thread | None = None
stop_event = threading.Event()
skip_wait_event = threading.Event()
state_lock = threading.RLock()


def _log(msg: str):
    ts = now_pl().strftime("%H:%M:%S")
    entry = f"[{ts}] {msg}"
    with state_lock:
        state["logs"].append(entry)
        if len(state["logs"]) > 400:
            state["logs"] = state["logs"][-400:]


def load_sent_numbers():
    global sent_numbers_set
    if not SENT_NUMBERS_FILE.exists():
        sent_numbers_set = set()
        return
    try:
        data = json.loads(SENT_NUMBERS_FILE.read_text(encoding="utf-8"))
        raw_list = (
            data
            if isinstance(data, list)
            else (data.get("numbers", []) if isinstance(data, dict) else [])
        )
        loaded: set[str] = set()
        for x in raw_list:
            s = str(x).strip()
            norm = normalize_blacklist_phone(s) or s
            if norm:
                loaded.add(norm)
        sent_numbers_set = loaded
    except Exception as e:
        print(f"Błąd odczytu sent_numbers.json: {e}")


def save_sent_numbers():
    try:
        with state_lock:
            nums = sorted(sent_numbers_set)
        SENT_NUMBERS_FILE.write_text(
            json.dumps({"count": len(nums), "numbers": nums}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        print(f"Błąd zapisu sent_numbers.json: {e}")


def check_and_roll_daily_stats():
    today_str = now_pl().strftime("%Y-%m-%d")
    with state_lock:
        if state.get("stats_date") != today_str:
            old_date = state.get("stats_date")
            state["stats_date"] = today_str
            state["sent_today_total"] = 0
            state["sent_today_per_sim"] = {}
            state["failed_today"] = 0
            state["requeued_today"] = 0
            state["requeued_phones_today"] = {}
            state["wa_sent_today_total"] = 0
            state["wa_sent_today_per_instance"] = {}
            for entry in (state.get("sim_health") or {}).values():
                if isinstance(entry, dict):
                    entry["sent_ok_today"] = 0
                    entry["failed_today"] = 0
            if old_date:
                _log(f"📅 Nowy dzień ({today_str} – {DAY_NAMES_PL[now_pl().weekday()]})! Zresetowano dzienne liczniki kart SIM.")
                save_state()


def save_state():
    with state_lock:
        try:
            s = state.copy()
            s["logs"] = (s.get("logs") or [])[-120:]
            s["wa_logs"] = (s.get("wa_logs") or [])[-80:]
            s["pending_deliveries"] = list(s.get("pending_deliveries") or [])[-200:]
            s["pending_canaries"] = list(s.get("pending_canaries") or [])[-50:]
            s["canary_history"] = list(s.get("canary_history") or [])[-50:]
            s["wa_sent_numbers"] = list(s.get("wa_sent_numbers") or [])[-5000:]
            STATE_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"Błąd zapisu stanu: {e}")


def load_state():
    load_sent_numbers()
    load_blacklist()
    if not STATE_FILE.exists():
        state["stats_date"] = now_pl().strftime("%Y-%m-%d")
        scrub_blacklisted_from_queue()
        return
    try:
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        with state_lock:
            # Migracja ze starszej wersji sms_state.json (jeśli istniała)
            if "csv_queue" not in s and "csv" in s:
                old_lines = [l for l in s.get("csv", "").splitlines() if l.strip()]
                old_idx = int(s.get("current_index", 0))
                s["csv_queue"] = "\n".join(old_lines[old_idx:])

            for k, v in s.items():
                if k in state:
                    state[k] = v

            # Zawsze pilnuj bezpiecznego domyślnego secretu kanarka jeśli w pliku był pusty
            if not state.get("canary_secret"):
                state["canary_secret"] = CANARY_SECRET

            # Upewnij się, że wszystkie 7 dni tygodnia mają aktualne szablony v8 (1-segment GSM-7)
            raw_tpl_ver = s.get("templates_version")
            try:
                saved_tpl_ver = int(raw_tpl_ver) if raw_tpl_ver is not None else 0
            except (ValueError, TypeError):
                saved_tpl_ver = 0

            if not isinstance(state.get("daily_templates"), dict) or saved_tpl_ver < TEMPLATES_VERSION:
                state["daily_templates"] = DEFAULT_DAILY_TEMPLATES.copy()
                state["wa_templates"] = list(DEFAULT_WA_TEMPLATES)
                state["templates_version"] = TEMPLATES_VERSION
                if int(state.get("daily_limit_per_sim", 40) or 0) > 50:
                    state["daily_limit_per_sim"] = 40
                _log("✨ Zaktualizowano szablony 7 dni do v10 (14 naturalnych wariantów B2B bez dwuznaczności, 1-segment GSM-7 ≤155 zn.).")
                save_state()
            else:
                for day_idx in range(7):
                    dk = str(day_idx)
                    if not state["daily_templates"].get(dk, "").strip():
                        state["daily_templates"][dk] = DEFAULT_DAILY_TEMPLATES[dk]

            # Migracja / walidacja listy urządzeń
            if not state.get("devices") or not isinstance(state["devices"], list):
                state["devices"] = json.loads(json.dumps(DEFAULT_DEVICES))
                if "selected_sims" in s and isinstance(s["selected_sims"], list):
                    sel = set(s["selected_sims"])
                    for dev in state["devices"]:
                        for sim in dev["sims"]:
                            sim["enabled"] = f"{dev['id']}_{sim['slot']}" in sel

            check_and_roll_daily_stats()
            if state["sent_total_all_time"] < len(sent_numbers_set):
                state["sent_total_all_time"] = len(sent_numbers_set)

            scrub_blacklisted_from_queue()
            q_len = len([l for l in state["csv_queue"].splitlines() if l.strip()])
            _log(f"🔄 Wczytano stan systemu (W kolejce: {q_len} leadów | Blacklista: {len(blacklist_set)} | Status: {state['status']})")
            if saved_tpl_ver < TEMPLATES_VERSION:
                save_state()
    except Exception as e:
        print(f"Błąd odczytu stanu: {e}")


# ──────────────────────────────────────────────
# PARSOWANIE CSV I NUMERÓW TELEFONU
# ──────────────────────────────────────────────
def extract_phone(row_text: str) -> str | None:
    text = re.sub(r"\.0\b", "", row_text)
    matches = re.finditer(r"\+?[\d\s\-]{9,20}", text)
    for match in matches:
        digits = re.sub(r"[\s\-]", "", match.group())
        if re.match(r"^\+?\d+$", digits):
            if digits.startswith("+48") and len(digits) == 12:
                return digits
            elif digits.startswith("48") and len(digits) == 11:
                return f"+{digits}"
            elif len(digits) == 9:
                return f"+48{digits}"
    return None


def normalize_blacklist_phone(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    pl = extract_phone(s)
    if pl:
        return pl
    compact = re.sub(r"[\s\-()]+", "", s)
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    if re.match(r"^\+\d{9,15}$", compact):
        return compact
    if re.match(r"^48\d{9}$", compact):
        return f"+{compact}"
    if re.match(r"^\d{9}$", compact):
        return f"+48{compact}"
    return ""


def load_blacklist():
    global blacklist_set, blacklist_meta
    if not BLACKLIST_FILE.exists():
        blacklist_set = set()
        blacklist_meta = {}
        return
    try:
        data = json.loads(BLACKLIST_FILE.read_text(encoding="utf-8"))
        loaded_set: set[str] = set()
        loaded_meta: dict[str, dict] = {}
        raw_items = []
        if isinstance(data, dict):
            if isinstance(data.get("items"), list):
                raw_items = data["items"]
            elif isinstance(data.get("numbers"), list):
                raw_items = [{"phone": p} for p in data["numbers"]]
        elif isinstance(data, list):
            raw_items = data

        for item in raw_items:
            if isinstance(item, dict):
                norm = normalize_blacklist_phone(str(item.get("phone") or ""))
                if not norm:
                    continue
                loaded_set.add(norm)
                loaded_meta[norm] = {
                    "phone": norm,
                    "reason": str(item.get("reason") or "Blacklista").strip(),
                    "source": str(item.get("source") or "saved").strip(),
                    "last_message": str(item.get("last_message") or "").strip(),
                    "added_at": str(item.get("added_at") or "").strip(),
                }
            else:
                norm = normalize_blacklist_phone(str(item or ""))
                if norm:
                    loaded_set.add(norm)
                    loaded_meta[norm] = {
                        "phone": norm,
                        "reason": "Blacklista",
                        "source": "saved",
                        "last_message": "",
                        "added_at": "",
                    }
        blacklist_set = loaded_set
        blacklist_meta = loaded_meta
    except Exception as e:
        print(f"Błąd odczytu blacklist.json: {e}")


def save_blacklist():
    try:
        with state_lock:
            nums = sorted(blacklist_set)
            items = [
                blacklist_meta.get(
                    p,
                    {"phone": p, "reason": "Blacklista", "source": "manual", "last_message": "", "added_at": ""},
                )
                for p in nums
            ]
        BLACKLIST_FILE.write_text(
            json.dumps({"count": len(nums), "numbers": nums, "items": items}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        print(f"Błąd zapisu blacklist.json: {e}")


def _filter_queue_lines_against_blacklist(lines: list[str]) -> tuple[list[str], int]:
    kept: list[str] = []
    removed = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        parsed = parse_csv_line(s)
        ph = (parsed or {}).get("phone") or extract_phone(s) or ""
        norm = normalize_blacklist_phone(ph) or ph
        if norm and (norm in blacklist_set or ph in blacklist_set):
            removed += 1
            continue
        kept.append(line)
    return kept, removed


def scrub_blacklisted_from_queue() -> int:
    with state_lock:
        raw_lines = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]
        if not raw_lines or not blacklist_set:
            return 0
        kept, removed = _filter_queue_lines_against_blacklist(raw_lines)
        if removed > 0:
            state["csv_queue"] = "\n".join(kept)
            save_state()
    if removed > 0:
        _log(f"🚫 Usunięto {removed} zakazanych numerów z kolejki oczekujących (Blacklista).")
    return removed


def add_phones_to_blacklist(
    entries,
    *,
    reason: str = "",
    source: str = "manual",
    sync_queue: bool = True,
) -> dict:
    global blacklist_set, blacklist_meta
    if isinstance(entries, str):
        items_list = [{"phone": p} for p in re.split(r"[\s,;]+", entries) if p.strip()]
    elif isinstance(entries, dict):
        items_list = [entries]
    else:
        items_list = list(entries or [])

    now_iso = now_pl().strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    touched_phones: list[str] = []

    with state_lock:
        for entry in items_list:
            if isinstance(entry, dict):
                raw_p = str(entry.get("phone") or "").strip()
                item_reason = str(entry.get("reason") or reason or "Dodano do blacklisty").strip()
                item_source = str(entry.get("source") or source or "manual").strip()
                last_msg = str(entry.get("last_message") or "").strip()
                added_at = str(entry.get("added_at") or now_iso)
            else:
                raw_p = str(entry or "").strip()
                item_reason = reason or "Dodano do blacklisty"
                item_source = source or "manual"
                last_msg = ""
                added_at = now_iso

            norm = normalize_blacklist_phone(raw_p)
            if not norm:
                continue
            touched_phones.append(norm)
            is_new = norm not in blacklist_set
            blacklist_set.add(norm)
            prev_meta = blacklist_meta.get(norm, {})
            blacklist_meta[norm] = {
                "phone": norm,
                "reason": item_reason or prev_meta.get("reason", "Dodano do blacklisty"),
                "source": item_source or prev_meta.get("source", "manual"),
                "last_message": last_msg or prev_meta.get("last_message", ""),
                "added_at": prev_meta.get("added_at") or added_at,
            }
            if is_new:
                added += 1

        save_blacklist()
        removed = scrub_blacklisted_from_queue() if sync_queue else 0

    if added:
        _log(f"🚫 Dopisano {added} nowych numerów do stałej blacklisty (łącznie: {len(blacklist_set)}).")
    return {
        "added": added,
        "total": len(blacklist_set),
        "queue_removed": removed,
        "phones": touched_phones,
    }


def remove_phone_from_blacklist(phone: str) -> tuple[bool, str]:
    global blacklist_set, blacklist_meta
    norm = normalize_blacklist_phone(phone) or str(phone or "").strip()
    if not norm:
        return False, ""
    with state_lock:
        existed = norm in blacklist_set
        blacklist_set.discard(norm)
        blacklist_meta.pop(norm, None)
        save_blacklist()
    if existed:
        _log(f"🔓 Usunięto numer {norm} z blacklisty Samograja.")
    return existed, norm


def _kombajn_base_urls() -> tuple[str, ...]:
    env_url = os.environ.get("AUTOMATION_BACKEND_URL", AUTOMATION_BACKEND_URL).rstrip("/")
    candidates = [
        env_url,
        "https://demo.brosystems.pl",
        "https://x034m4d12xe0ew1maz754kld.51.68.130.22.sslip.io",
        "http://51.68.130.22:3080",
        "http://127.0.0.1:8000",
    ]
    seen: list[str] = []
    for u in candidates:
        if u and u not in seen:
            seen.append(u)
    return tuple(seen)


def sync_blacklist_from_kombajn(timeout: float = 4.0) -> dict:
    for base_u in _kombajn_base_urls():
        try:
            r = requests.get(f"{base_u}/api/blacklist?limit=20000", timeout=timeout)
            if r.status_code != 200:
                continue
            payload = r.json()
            entries = payload.get("items") or [{"phone": p} for p in (payload.get("phones") or [])]
            res = add_phones_to_blacklist(entries, reason="Synchronizacja z Kombajnu", source="kombajn_sync")
            return {"ok": True, "url": base_u, **res}
        except Exception:
            continue
    return {"ok": False, "added": 0, "total": len(blacklist_set), "queue_removed": 0}


def blacklist_sync_loop():
    if stop_event.wait(1.0):
        return
    sync_blacklist_from_kombajn()
    while not stop_event.wait(BLACKLIST_SYNC_INTERVAL_SEC):
        sync_blacklist_from_kombajn()


def parse_csv_line(line: str) -> dict | None:
    raw = line.strip()
    if not raw:
        return None
    try:
        reader = csv.reader(io.StringIO(raw))
        parts = next(reader)
    except StopIteration:
        return None
    except Exception:
        parts = [p.strip() for p in raw.split(",")]

    if not parts:
        return None

    # Obsługa sytuacji, gdy ktoś wklei sam numer telefonu w linii
    if len(parts) == 1:
        phone = extract_phone(parts[0])
        if phone:
            return {"name": "", "city": "", "phone": phone}
        return None

    name = parts[0].strip()
    city = (
        parts[1].strip()
        if len(parts) > 1 and parts[1].strip()
        else (parts[2].strip() if len(parts) > 2 else "")
    )

    phone = None
    for part in parts:
        text = re.sub(r"\.0$", "", part.strip())
        digits = re.sub(r"[\s\-]", "", text)
        if re.match(r"^\+?\d+$", digits):
            if digits.startswith("+48") and len(digits) == 12:
                phone = digits
                break
            elif digits.startswith("48") and len(digits) == 11:
                phone = f"+{digits}"
                break
            elif len(digits) == 9:
                phone = f"+48{digits}"
                break

    if not phone:
        phone = extract_phone(raw)

    # Jeśli w polu city przypadkiem złapał się sam numer telefonu, wyczyść city
    if city and extract_phone(city) == phone and re.sub(r"[\s\-\+]", "", city).isdigit():
        city = ""

    return {"name": name, "city": city, "phone": phone}


# ──────────────────────────────────────────────
# INTELIGENTNE POWITANIA I STRAŻNIK ANTY-OKSYMORONOWY
# ──────────────────────────────────────────────
DAYS_STEMS = {
    "poniedziałek": ("poniedziałkowy", "poniedziałkowe", "poniedziałkowego", "poniedziałkowym"),
    "wtorek": ("wtorkowy", "wtorkowe", "wtorkowego", "wtorkowym"),
    "środa": ("środowy", "środowe", "środowego", "środowym"),
    "czwartek": ("czwartkowy", "czwartkowe", "czwartkowego", "czwartkowym"),
    "piątek": ("piątkowy", "piątkowe", "piątkowego", "piątkowym"),
    "sobota": ("sobotni", "sobotnie", "sobotniego", "sobotnim"),
    "niedziela": ("niedzielny", "niedzielne", "niedzielnego", "niedzielnym"),
}


def get_time_of_day_context(dt: datetime | None = None) -> dict:
    if dt is None:
        dt = now_pl()
    hour = dt.hour
    minute = dt.minute
    total_min = hour * 60 + minute

    # Rano: do 12:00, Popołudnie: 12:00 - 17:00, Wieczór: od 17:00
    if total_min < 12 * 60:
        greetings = ["Dzień dobry", "Witam serdecznie", "Witam", "Cześć"]
        pora_dnia = "przedpołudnie"
        pora_opis = "poranek"
        slot_index = 0
    elif total_min < 17 * 60:
        greetings = ["Dzień dobry", "Witam serdecznie", "Witam", "Cześć"]
        pora_dnia = "popołudnie"
        pora_opis = "popołudnie"
        slot_index = 1
    else:
        # Od 17:00 (wieczór)
        greetings = ["Dobry wieczór", "Witam serdecznie", "Witam"]
        pora_dnia = "wieczór"
        pora_opis = "wieczór"
        slot_index = 2

    return {
        "dt": dt,
        "hour": hour,
        "total_min": total_min,
        "slot_index": slot_index,       # 0 = rano, 1 = popołudnie, 2 = wieczór
        "is_morning": slot_index == 0,
        "is_afternoon": slot_index == 1,
        "is_evening": slot_index == 2,
        "is_late_for_coffee": total_min >= 14 * 60 + 30,  # Od 14:30 zero wzmianek o kawie!
        "greetings": greetings,
        "greeting": random.choice(greetings),
        "pora_dnia": pora_dnia,
        "pora_opis": pora_opis,
    }


def adapt_time_of_day(text: str, dt: datetime | None = None) -> str:
    """
    Twardy Strażnik Anty-Oksymoronowy:
    1. Od 14:30 wycina wszelkie wzmianki o kawie ('spokojna kawa', 'przy kawie' itp.) zamieniając na 'chwilę oddechu' / 'w wolnej chwili'.
    2. Od 17:00 (wieczór) zamienia 'Dzień dobry' na 'Dobry wieczór' oraz wszystkie przypadki słów
       'poranek', 'przedpołudnie', 'koło południa', 'popołudnie' na naturalne odpowiedniki wieczorne.
    3. W popołudnie (12:00-17:00) zamienia zwroty poranne/przedpołudniowe (we wszystkich przypadkach) na popołudniowe.
    4. Rano (przed 12:00) pilnuje, by nie pojawił się 'Dobry wieczór', 'popołudnie' lub 'wieczór'.
    """
    tod = get_time_of_day_context(dt)
    is_morning = tod["is_morning"]
    is_afternoon = tod["is_afternoon"]
    is_evening = tod["is_evening"]
    no_coffee = tod["is_late_for_coffee"]

    def _replace_keep_case(pattern: str, replacement: str, string: str) -> str:
        def _cb(m):
            matched = m.group(0)
            rep = replacement
            if matched and matched[0].isupper():
                rep = rep[0].upper() + rep[1:]
            return rep
        return re.sub(pattern, _cb, string, flags=re.IGNORECASE)

    # ── 1. CAŁKOWITA ELIMINACJA "KAWY" PO GODZINIE 14:30 (POPOŁUDNIE I WIECZÓR) ──
    if no_coffee:
        text = _replace_keep_case(r"\bna\s+spokojniejszą\s+kawę\b", "na chwilę wytchnienia", text)
        text = _replace_keep_case(r"\bna\s+spokojną\s+kawę\s+i\s+podsumowanie\b", "na chwilę oddechu i podsumowanie", text)
        text = _replace_keep_case(r"\bna\s+(spokojną|poranną|szybką|małą|krótką)?\s*kawę\b", "na chwilę wytchnienia", text)
        text = _replace_keep_case(r"\bchwila\s+na\s+(spokojną\s+)?kawę\b", "chwila wytchnienia", text)
        text = _replace_keep_case(r"\bmoment\s+na\s+(spokojniejszą\s+|spokojną\s+)?kawę\b", "moment na chwilę spokoju", text)
        text = _replace_keep_case(
            r"\bprzy\s+(poniedziałkowej|wtorkowej|środowej|czwartkowej|piątkowej|sobotniej|niedzielnej|weekendowej|porannej|popołudniowej|spokojnej)?\s*kawie\b",
            "w wolnej chwili",
            text,
        )
        text = _replace_keep_case(r"\bkaw(a|y|ie|ę|ą)\b", "odpoczynek", text)

    # ── 2. ADAPTACJA POWITAŃ ──
    if is_evening:
        text = _replace_keep_case(r"\b[Dd]zień dobry\b", "Dobry wieczór", text)
    else:
        text = _replace_keep_case(r"\b[Dd]obry wieczór\b", "Dzień dobry", text)

    # ── 3. ADAPTACJA PÓR DNIA WE WSZYSTKICH PRZYPADKACH GRAMATYCZNYCH ──
    for day_noun, (masc, neut, gen, _) in DAYS_STEMS.items():
        prep_w = "we" if masc.startswith("wtork") else "w"
        if is_evening:
            # Mianownik / Biernik (np. wtorkowy poranek, wtorkowe przedpołudnie, wtorkowe popołudnie -> wtorkowy wieczór)
            text = _replace_keep_case(rf"\bwe?\s+{neut}\s+(przedpołudnie|popołudnie)\b", f"{prep_w} {masc} wieczór", text)
            text = _replace_keep_case(rf"\b{masc}\s+poranek\b", f"{masc} wieczór", text)
            text = _replace_keep_case(rf"\b{neut}\s+(przedpołudnie|popołudnie)\b", f"{masc} wieczór", text)
            # Dopełniacz (np. luźniejszego wtorkowego przedpołudnia -> spokojniejszego wtorkowego wieczoru)
            text = _replace_keep_case(rf"\b{gen}\s+(poranka|przedpołudnia|popołudnia)\b", f"{gen} wieczoru", text)
            text = _replace_keep_case(rf"\b{day_noun}\s+(o|około|koło|przed)\s+południa\b", f"{masc} wieczór", text)
        elif is_afternoon:
            # Mianownik / Biernik (np. wtorkowy poranek, wtorkowe przedpołudnie -> wtorkowe popołudnie)
            text = _replace_keep_case(rf"\bwe?\s+{neut}\s+przedpołudnie\b", f"{prep_w} {neut} popołudnie", text)
            text = _replace_keep_case(rf"\b{masc}\s+(poranek|wieczór)\b", f"{neut} popołudnie", text)
            text = _replace_keep_case(rf"\b{neut}\s+przedpołudnie\b", f"{neut} popołudnie", text)
            # Dopełniacz (np. wtorkowego przedpołudnia -> wtorkowego popołudnia)
            text = _replace_keep_case(rf"\b{gen}\s+(poranka|przedpołudnia|wieczoru)\b", f"{gen} popołudnia", text)
        elif is_morning:
            # Rano pilnuj, by nie wyszło "niedzielne popołudnie" czy "wtorkowy wieczór"
            text = _replace_keep_case(rf"\b{neut}\s+popołudnie\b", f"{neut} przedpołudnie", text)
            text = _replace_keep_case(rf"\b{masc}\s+wieczór\b", f"{masc} poranek", text)
            text = _replace_keep_case(rf"\b{gen}\s+(popołudnia|wieczoru)\b", f"{gen} przedpołudnia", text)

    # ── 4. OGÓLNE ZWROTY PORY DNIA BEZ PRZYMIOTNIKA DNIA ──
    if is_evening:
        text = _replace_keep_case(r"\bpora\s+(o|około|koło)\s+południa\b", "wieczorna pora", text)
        text = _replace_keep_case(r"\b(o|około|koło)\s+południa\b", "wieczorem", text)
        text = _replace_keep_case(r"\bprzed\s+południem\b", "wieczorem", text)
        text = _replace_keep_case(r"\bpo\s+południu\b", "wieczorem", text)
        text = _replace_keep_case(r"\bwe?\s+przedpołudnie\b", "wieczorem", text)
        text = _replace_keep_case(r"\bprzedpołudnia\b", "wieczoru", text)
        text = _replace_keep_case(r"\bprzedpołudnie\b", "wieczór", text)
        text = _replace_keep_case(r"\bpopołudnia\b", "wieczoru", text)
        text = _replace_keep_case(r"\bpopołudnie\b", "wieczór", text)
        text = _replace_keep_case(r"\bporanek\b", "wieczór", text)
        text = _replace_keep_case(r"\bporann(e|ych)\s+sprawy\b", "dzisiejsze sprawy", text)
    elif is_afternoon:
        text = _replace_keep_case(r"\bpora\s+(o|około|koło)\s+południa\b", "popołudniowa pora", text)
        text = _replace_keep_case(r"\bprzed\s+południem\b", "po południu", text)
        text = _replace_keep_case(r"\bwe?\s+przedpołudnie\b", "po południu", text)
        text = _replace_keep_case(r"\bprzedpołudnia\b", "popołudnia", text)
        text = _replace_keep_case(r"\bprzedpołudnie\b", "popołudnie", text)
        text = _replace_keep_case(r"\bporanek\b", "popołudnie", text)
        text = _replace_keep_case(r"\bporann(e|ych)\s+sprawy\b", "bieżące sprawy", text)

    return text


# ──────────────────────────────────────────────
# ZAAWANSOWANY SPINTAX I BEZPIECZNA OBFUSKACJA
# ──────────────────────────────────────────────
def resolve_spintax(text: str, context: dict | None = None) -> str:
    if context is None:
        context = {}

    name = context.get("name", "").strip()
    city = context.get("city", "").strip()
    dt = context.get("dt") or now_pl()
    tod = get_time_of_day_context(dt)
    smart_greeting = context.get("smart_greeting", state.get("smart_greeting_enabled", True))

    def replace_var(m):
        var_name = m.group(1).lower()
        fallback = m.group(2) if m.group(2) is not None else ""
        if var_name == "name":
            return name if name else fallback
        elif var_name == "city":
            return city if city else fallback
        return m.group(0)

    text = re.sub(r"\{(Name|City)(?::([^}]*))?\}", replace_var, text, flags=re.IGNORECASE)

    # 1. Warunkowe bloki pory dnia: {PORA: rano | popołudnie | wieczór}
    def replace_pora_block(m):
        parts = [p.strip() for p in m.group(1).split("|")]
        if not parts:
            return ""
        if not smart_greeting:
            return parts[0]
        idx = min(tod["slot_index"], len(parts) - 1)
        return parts[idx]

    text = re.sub(r"\{PORA:([^{}]+)\}", replace_pora_block, text, flags=re.IGNORECASE)

    # 2. Dynamiczne tagi pory dnia i powitania: {Powitanie}, {Greeting}, {Pora_dnia}, {Pora_opis}
    text = re.sub(r"\{(Powitanie|Greeting)\}", lambda m: tod["greeting"], text, flags=re.IGNORECASE)
    text = re.sub(r"\{(Pora_dnia|Time_of_day)\}", lambda m: tod["pora_dnia"], text, flags=re.IGNORECASE)
    text = re.sub(r"\{(Pora_opis)\}", lambda m: tod["pora_opis"], text, flags=re.IGNORECASE)

    def replace_rand_num(m):
        try:
            return str(random.randint(int(m.group(1)), int(m.group(2))))
        except Exception:
            return m.group(0)

    text = re.sub(r"\{rand_num:(\d+):(\d+)\}", replace_rand_num, text, flags=re.IGNORECASE)

    def replace_rand_code(m):
        try:
            length = int(m.group(1))
            chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            return "".join(random.choice(chars) for _ in range(length))
        except Exception:
            return m.group(0)

    text = re.sub(r"\{rand_code:(\d+)\}", replace_rand_code, text, flags=re.IGNORECASE)

    bracket_pattern = re.compile(r"\[([^\[\]]+)\]")
    while True:
        match = bracket_pattern.search(text)
        if not match:
            break
        options = match.group(1).split("|")
        choice = (
            (options[0] if random.random() < 0.5 else "")
            if len(options) == 1
            else random.choice(options)
        )
        text = text[: match.start()] + choice + text[match.end() :]

    pattern = re.compile(r"\{([^{}]+)\}")
    loops = 0
    while loops < 100:
        match = pattern.search(text)
        if not match:
            break
        options = [opt.strip() for opt in match.group(1).split("|")]
        choice = random.choice(options)
        text = text[: match.start()] + choice + text[match.end() :]
        loops += 1

    lines = [re.sub(r"[ \t]{2,}", " ", l).strip() for l in text.splitlines()]
    result = "\n".join(lines)

    # 3. Strażnik anty-oksymoronowy (eliminuje "wieczorną kawę", "poranek" wieczorem itp.)
    if smart_greeting:
        result = adapt_time_of_day(result, dt)

    return result


_GSM7_BASIC_CHARS = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ ÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXT_CHARS = set("^{}\\[~]|€")
_GSM7_TRANSLIT_MAP = str.maketrans({
    "ą": "a", "ć": "c", "ę": "e", "ł": "l", "ń": "n", "ó": "o", "ś": "s", "ź": "z", "ż": "z",
    "Ą": "A", "Ć": "C", "Ę": "E", "Ł": "L", "Ń": "N", "Ó": "O", "Ś": "S", "Ź": "Z", "Ż": "Z",
    "á": "a", "à": "a", "â": "a", "ã": "a", "Á": "A", "À": "A", "Â": "A", "Ã": "A",
    "é": "e", "ê": "e", "ë": "e", "É": "E", "Ê": "E", "Ë": "E",
    "í": "i", "ì": "i", "î": "i", "ï": "i", "Í": "I", "Ì": "I", "Î": "I", "Ï": "I",
    "ú": "u", "ù": "u", "û": "u", "Ú": "U", "Ù": "U", "Û": "U",
    "ý": "y", "ÿ": "y", "Ý": "Y", "č": "c", "Č": "C", "ř": "r", "Ř": "R",
    "š": "s", "Š": "S", "ž": "z", "Ž": "Z", "ň": "n", "Ň": "N", "ť": "t", "Ť": "T",
    "ď": "d", "Ď": "D", "ě": "e", "Ě": "E", "ů": "u", "Ů": "U",
    "–": "-", "—": "-", "−": "-", "„": "\"", "”": "\"", "“": "\"", "»": "\"", "«": "\"",
    "’": "'", "‘": "'", "`": "'", "\u00a0": " ", "\u202f": " ",
})


def sanitize_gsm7(text: str) -> str:
    """Konwertuje tekst na czysty alfabet GSM-7 (zero polskich znaków, brak myślników UCS-2)."""
    if not text:
        return ""
    s = str(text).replace("…", "...").translate(_GSM7_TRANSLIT_MAP)
    cleaned: list[str] = []
    for ch in s:
        if ch in ("\u200b", "\u200c", "\u200d", "\ufeff"):
            continue
        if ch in _GSM7_BASIC_CHARS or ch in _GSM7_EXT_CHARS:
            cleaned.append(ch)
        else:
            cleaned.append(" ")
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in "".join(cleaned).splitlines()]
    return "\n".join(lines)


def count_sms_segments(text: str) -> dict:
    """Liczy znaki, kodowanie (GSM-7 vs UCS-2) oraz liczbę segmentów SMS."""
    s = str(text or "")
    septets = 0
    is_ucs2 = False
    for ch in s:
        if ch in _GSM7_BASIC_CHARS:
            septets += 1
        elif ch in _GSM7_EXT_CHARS:
            septets += 2
        else:
            is_ucs2 = True
            break
    if is_ucs2:
        chars = len(s)
        segments = 1 if chars <= 70 else ((chars + 66) // 67)
        return {"chars": chars, "septets": chars, "encoding": "UCS-2", "segments": segments, "max_single": 70}
    segments = 1 if septets <= 160 else ((septets + 152) // 153)
    return {"chars": len(s), "septets": septets, "encoding": "GSM-7", "segments": segments, "max_single": 160}


def _clean_lead_name_for_sms(raw_name: str, max_len: int = 22) -> str:
    """
    Oczyszcza nazwę obiektu z CSV pod 1-segmentowy SMS.
    Zwraca pusty string (co uruchamia fallback w szablonie), jeśli nazwa jest pusta,
    zbyt długa (>22 zn.) lub wygląda jak spółka / reklama.
    """
    s = sanitize_gsm7(str(raw_name or "")).strip(" -|,.;:\"'")
    if not s:
        return ""
    if re.search(r"(https?://|www\.|@|\+?\d{6,})", s, re.I):
        return ""
    s = re.sub(r"\b(sp\.?\s*z\s*o\.?\s*o\.?|s\.?\s*a\.?|sp\.?\s*k\.?|s\.?\s*c\.?)\b", "", s, flags=re.I).strip(" -|,.")
    for sep in (" | ", " - ", " – "):
        if sep in s and len(s) > max_len:
            s = s.split(sep, 1)[0].strip()
    s = re.sub(r"\s{2,}", " ", s).strip()
    if len(s) < 3 or len(s) > max_len:
        return ""
    if s.lower() in {"sanatorium", "hotel", "osrodek", "dom wypoczynkowy", "obiekt", "brak nazwy"}:
        return ""
    return s


def apply_obfuscation(text: str, *, strict_gsm7: bool | None = None) -> str:
    url_pattern = re.compile(r"https?://[^\s]+")
    urls = []

    def save_url(m):
        urls.append(m.group(0))
        return f"__URL_{len(urls)-1}__"

    text_safe = url_pattern.sub(save_url, text)
    use_strict = state.get("gsm7_strict_enabled", True) if strict_gsm7 is None else bool(strict_gsm7)

    if use_strict:
        chars = list(text_safe)
        for i in range(len(chars)):
            if chars[i] == "," and random.random() < 0.20:
                chars[i] = ""
        result = sanitize_gsm7("".join(chars))
    else:
        pl_chars = {
            "ą": "a", "ć": "c", "ę": "e", "ł": "l", "ń": "n", "ó": "o", "ś": "s", "ż": "z", "ź": "z",
            "Ą": "A", "Ć": "C", "Ę": "E", "Ł": "L", "Ń": "N", "Ó": "O", "Ś": "S", "Ż": "Z", "Ź": "Z",
        }
        chars = list(text_safe)
        for i in range(len(chars)):
            char = chars[i]
            if char in pl_chars and random.random() < 0.60:
                chars[i] = pl_chars[char]
            elif char in [",", "."] and random.random() < 0.30:
                chars[i] = ""
            elif char == " " and random.random() < 0.05:
                chars[i] = "  "
        result = "".join(chars)

    for i, url in enumerate(urls):
        result = result.replace(f"__URL_{i}__", url)
    return result


# ──────────────────────────────────────────────
# ROTACJA KART SIM I HARMONOGRAM
# ──────────────────────────────────────────────
def get_effective_sim_daily_limit(sim_key: str) -> tuple[int, int]:
    """
    Zwraca (efektywny_limit_dzienny, dzien_rozgrzewki_1_do_1_lub_0).
    Nowa/wymieniona karta SIM ma 1-dniową rozgrzewkę: 40 SMS dziś -> pełny limit od jutra.
    """
    base_limit = int(state.get("daily_limit_per_sim", 0) or 0)
    sh = (state.get("sim_health") or {}).get(sim_key) or {}
    raw_start = str(sh.get("warmup_start_date") or "").strip()
    if not raw_start:
        return base_limit, 0
    try:
        start_d = datetime.strptime(raw_start, "%Y-%m-%d").date()
        days_elapsed = (now_pl().date() - start_d).days
    except ValueError:
        return base_limit, 0

    if 0 <= days_elapsed < len(SIM_WARMUP_RAMP):
        ramp_val = SIM_WARMUP_RAMP[days_elapsed]
        eff = min(base_limit, ramp_val) if base_limit > 0 else ramp_val
        return eff, days_elapsed + 1
    return base_limit, 0


def get_interleaved_sims(devices: list[dict], check_daily_limit: bool = True) -> tuple[list[dict], bool]:
    """
    Zwraca przeplecioną listę aktywnych kart SIM:
    najpierw slot 1 każdego telefonu, potem slot 2 każdego telefonu.
    Drugi element krotki oznacza, czy są włączone karty, ale wszystkie zablokowane przez limit dzienny.
    """
    sim_health = state.get("sim_health") or {}
    enabled_sims = []
    for dev in devices:
        for sim in dev.get("sims", []):
            key = f"{dev['id']}_{sim['slot']}"
            if (sim_health.get(key) or {}).get("needs_replacement"):
                continue
            if sim.get("enabled"):
                enabled_sims.append({
                    "device_id": int(dev["id"]),
                    "device_name": dev.get("name", f"Tel {dev['id']}"),
                    "username": dev["username"],
                    "password": dev["password"],
                    "slot": int(sim["slot"]),
                    "label": sim.get("label", f"Tel {dev['id']} – SIM {sim['slot']}"),
                    "key": key,
                })

    if not enabled_sims:
        return [], False

    slot1 = sorted([s for s in enabled_sims if s["slot"] == 1], key=lambda x: x["device_id"])
    slot2 = sorted([s for s in enabled_sims if s["slot"] == 2], key=lambda x: x["device_id"])
    other = sorted([s for s in enabled_sims if s["slot"] not in (1, 2)], key=lambda x: (x["slot"], x["device_id"]))
    interleaved = slot1 + slot2 + other

    if not check_daily_limit:
        return interleaved, False

    sent_per_sim = state.get("sent_today_per_sim", {})
    available = []
    has_unlimited = False
    for s in interleaved:
        eff_limit, _ = get_effective_sim_daily_limit(s["key"])
        if eff_limit <= 0:
            has_unlimited = True
            available.append(s)
        elif int(sent_per_sim.get(s["key"], 0)) < eff_limit:
            available.append(s)

    if not available and interleaved and not has_unlimited:
        return [], True
    return available, False


def filter_responsive_sims(sims: list[dict], now_ts: float | None = None) -> tuple[list[dict], list[str]]:
    """
    Odfiltrowuje karty z telefonów w 10-min przerwie po realnym timeoucie SMSGate lub z zatkaną
    kolejką nieodebranych SMS, żeby nie blokować bezczynnych telefonów na stałe (brak deadlocka przy stale lastSeen).
    Wywoływać pod state_lock (lub jednowątkowo w testach).
    """
    now_val = float(now_ts if now_ts is not None else time.time())
    pending = state.get("pending_deliveries") or []

    stale_counts: dict[int, int] = {}
    for item in pending:
        if not isinstance(item, dict):
            continue
        age = now_val - float(item.get("queued_at") or now_val)
        if age >= PENDING_STALE_GUARD_SEC:
            did_item = int(item.get("device_id") or 0)
            stale_counts[did_item] = stale_counts.get(did_item, 0) + 1

    responsive: list[dict] = []
    skip_reasons: list[str] = []
    seen_skipped_devs: set[int] = set()

    for sim in sims:
        did = int(sim["device_id"])
        cooldown_until = float(device_timeout_cooldown_until.get(did, 0.0) or 0.0)
        if cooldown_until > now_val:
            if did not in seen_skipped_devs:
                rem_sec = int(max(1.0, cooldown_until - now_val))
                skip_reasons.append(f"Tel {did} w 10-min przerwie po timeoucie ({rem_sec}s)")
                seen_skipped_devs.add(did)
            continue

        stale_n = stale_counts.get(did, 0)
        if stale_n >= MAX_PENDING_PER_DEVICE:
            if did not in seen_skipped_devs:
                skip_reasons.append(f"Tel {did} ma {stale_n} nieodebranych SMS w SMSGate")
                seen_skipped_devs.add(did)
            continue

        responsive.append(sim)

    return responsive, skip_reasons


def parse_hhmm(val: str, default_mins: int) -> int:
    try:
        parts = val.strip().split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return default_mins


def check_schedule_window() -> tuple[bool, str]:
    """
    Sprawdza czy aktualny czas w Polsce (Europe/Warsaw) mieści się w oknie wysyłki.
    Zwraca (czy_otwarte, komunikat_statusu).
    """
    with state_lock:
        if not state.get("schedule_enabled", True):
            return True, "Harmonogram 24/7 (bez przerwy nocnej)"
        active_days = state.get("active_days", [0, 1, 2, 3, 4, 5, 6])
        w_start = state.get("workdays_start", "09:00")
        w_end = state.get("workdays_end", "17:30")
        wk_start = state.get("weekend_start", "10:00")
        wk_end = state.get("weekend_end", "16:00")

    dt = now_pl()
    weekday = dt.weekday()
    day_name = DAY_NAMES_PL.get(weekday, "")

    if weekday not in active_days:
        return False, f"Dzisiejszy dzień ({day_name}) jest wyłączony w harmonogramie"

    is_weekend = weekday in (5, 6)
    start_str = wk_start if is_weekend else w_start
    end_str = wk_end if is_weekend else w_end

    start_mins = parse_hhmm(start_str, 9 * 60)
    end_mins = parse_hhmm(end_str, 17 * 60 + 30)
    curr_mins = dt.hour * 60 + dt.minute

    if start_mins <= curr_mins < end_mins:
        return True, f"W oknie godzinowym ({start_str} – {end_str})"
    else:
        return False, f"Przerwa nocna / poza oknem ({start_str} – {end_str}, teraz {dt.strftime('%H:%M')})"


# ──────────────────────────────────────────────
# WYSYŁKA SMS PRZEZ API SMS-GATE.APP + MONITORING DOSTARCZEŃ
# ──────────────────────────────────────────────
def send_sms_request(
    phone: str,
    text: str,
    sim_info: dict,
    *,
    skip_blacklist: bool = False,
) -> tuple[bool, bool, str, str]:
    norm_p = normalize_blacklist_phone(phone) or str(phone or "").strip()
    if not skip_blacklist:
        with state_lock:
            is_blocked = (norm_p in blacklist_set) or (str(phone or "").strip() in blacklist_set)
        if is_blocked:
            msg = f"ZABLOKOWANO (Blacklista): numer {norm_p} jest zakazany"
            _log(f"🚫 {msg} – pominięto wysyłkę HTTP.")
            return False, True, msg, ""

    payload = {
        "textMessage": {"text": text},
        "phoneNumbers": [phone],
        "simNumber": sim_info["slot"],
        "withDeliveryReport": True,
        "ttl": int(SMSGATE_MESSAGE_TTL_SEC),
    }
    try:
        resp = requests.post(
            API_URL,
            json=payload,
            auth=HTTPBasicAuth(sim_info["username"], sim_info["password"]),
            timeout=25,
        )
        if resp.status_code in (200, 201, 202):
            msg_id = ""
            try:
                body = resp.json()
                if isinstance(body, dict):
                    msg_id = str(body.get("id") or "").strip()
            except Exception:
                msg_id = ""
            return True, False, "OK", msg_id
        else:
            err_msg = f"HTTP {resp.status_code}: {resp.text[:150]}"
            _log(f"    ⚠ {err_msg}")
            skip_wait = resp.status_code == 400
            return False, skip_wait, err_msg, ""
    except requests.RequestException as e:
        err_msg = f"Wyjątek sieciowy: {e}"
        _log(f"    ⚠ {err_msg}")
        return False, False, err_msg, ""


def _extract_smsgate_error(msg_data: dict) -> str:
    if not isinstance(msg_data, dict):
        return ""
    for rc in msg_data.get("recipients") or []:
        if not isinstance(rc, dict):
            continue
        raw_err = str(rc.get("error") or "").strip()
        if not raw_err:
            continue
        m = re.search(r"(RESULT_ERROR_[A-Z0-9_]+)", raw_err)
        if m:
            return m.group(1)
        return raw_err[:140]
    return ""


def _ensure_sim_health_entry_locked(sim_key: str) -> dict:
    health_map = state.setdefault("sim_health", {})
    if not isinstance(health_map, dict):
        health_map = {}
        state["sim_health"] = health_map
    entry = health_map.get(sim_key)
    if not isinstance(entry, dict):
        entry = {
            "consecutive_failures": 0,
            "sent_ok_today": 0,
            "failed_today": 0,
            "last_state": "",
            "last_error": "",
            "last_checked_at": 0.0,
            "auto_disabled": False,
            "auto_disabled_at": "",
            "auto_disabled_reason": "",
            "canary_status": "",
            "canary_last_checked_at": 0.0,
            "canary_last_ok_at": "",
            "canary_last_latency": 0.0,
            "canary_last_error": "",
            "needs_replacement": False,
            "replacement_reason": "",
            "replacement_marked_at": "",
            "replaced_count": 0,
            "last_replaced_at": "",
            "warmup_start_date": "",
        }
        health_map[sim_key] = entry
    else:
        entry.setdefault("canary_status", "")
        entry.setdefault("canary_last_checked_at", 0.0)
        entry.setdefault("canary_last_ok_at", "")
        entry.setdefault("canary_last_latency", 0.0)
        entry.setdefault("canary_last_error", "")
        entry.setdefault("needs_replacement", False)
        entry.setdefault("replacement_reason", "")
        entry.setdefault("replacement_marked_at", "")
        entry.setdefault("replaced_count", 0)
        entry.setdefault("last_replaced_at", "")
        entry.setdefault("warmup_start_date", "")
    return entry


def _find_device_auth(device_id: int) -> tuple[str, str] | None:
    with state_lock:
        for dev in state.get("devices") or []:
            if int(dev.get("id", -1)) == int(device_id):
                return str(dev.get("username") or ""), str(dev.get("password") or "")
    return None


def _requeue_failed_lead_locked(phone: str, raw_line: str) -> bool:
    norm = normalize_blacklist_phone(phone) or str(phone or "").strip()
    sent_numbers_set.discard(phone)
    sent_numbers_set.discard(norm)

    if not state.get("auto_requeue_failed", True):
        return False
    if norm in blacklist_set or phone in blacklist_set:
        return False

    retry_map = state.setdefault("requeued_phones_today", {})
    if not isinstance(retry_map, dict):
        retry_map = {}
        state["requeued_phones_today"] = retry_map

    retries = int(retry_map.get(norm, 0) or 0)
    if retries >= MAX_REQUEUE_PER_PHONE:
        return False

    clean_line = str(raw_line or "").strip() or norm
    curr_q = [l.strip() for l in str(state.get("csv_queue") or "").splitlines() if l.strip()]
    for existing in curr_q:
        ep = parse_csv_line(existing)
        ex_ph = (ep or {}).get("phone") or ""
        ex_norm = normalize_blacklist_phone(ex_ph) or ex_ph
        if ex_ph == phone or (norm and ex_norm == norm):
            return False

    curr_q.append(clean_line)
    state["csv_queue"] = "\n".join(curr_q)
    retry_map[norm] = retries + 1
    state["requeued_today"] = int(state.get("requeued_today", 0) or 0) + 1
    return True


def _handle_confirmed_delivery_result(
    item: dict,
    final_state: str,
    err_msg: str = "",
    *,
    now_ts: float | None = None,
) -> None:
    now_val = float(now_ts if now_ts is not None else time.time())
    sim_key = str(item.get("sim_key") or f"{item.get('device_id')}_{item.get('slot')}")
    sim_label = str(item.get("sim_label") or sim_key)
    phone = str(item.get("phone") or "").strip()
    raw_line = str(item.get("raw_line") or phone).strip()
    device_id = int(item.get("device_id") or 0)
    slot = int(item.get("slot") or 1)

    need_save_sent = False
    auto_paused_reason = ""

    with state_lock:
        entry = _ensure_sim_health_entry_locked(sim_key)
        entry["last_state"] = final_state
        entry["last_checked_at"] = now_val

        if final_state in ("Sent", "Delivered"):
            device_timeout_cooldown_until.pop(device_id, None)
            entry["consecutive_failures"] = 0
            entry["sent_ok_today"] = int(entry.get("sent_ok_today", 0) or 0) + 1
            entry["last_error"] = ""
            entry["auto_disabled"] = False
            entry["auto_disabled_reason"] = ""
            save_state()
            return

        if final_state == "Timeout" and device_id > 0:
            device_timeout_cooldown_until[device_id] = now_val + DEVICE_TIMEOUT_COOLDOWN_SEC

        # Failed lub Timeout po stronie telefonu/operatora
        clean_err = (err_msg or final_state).strip() or "Failed"
        state["failed_today"] = int(state.get("failed_today", 0) or 0) + 1
        state["sent_today_total"] = max(0, int(state.get("sent_today_total", 0) or 0) - 1)
        per_sim = state.setdefault("sent_today_per_sim", {})
        if isinstance(per_sim, dict) and sim_key in per_sim:
            per_sim[sim_key] = max(0, int(per_sim.get(sim_key, 0) or 0) - 1)

        entry["consecutive_failures"] = int(entry.get("consecutive_failures", 0) or 0) + 1
        entry["failed_today"] = int(entry.get("failed_today", 0) or 0) + 1
        entry["last_error"] = clean_err

        requeued = _requeue_failed_lead_locked(phone, raw_line)
        need_save_sent = True

        threshold = max(2, int(state.get("sim_fail_threshold", 5) or 5))
        if state.get("sim_auto_pause_enabled", True) and entry["consecutive_failures"] >= threshold:
            for dev in state.get("devices") or []:
                if int(dev.get("id", -1)) != device_id:
                    continue
                for sim in dev.get("sims") or []:
                    if int(sim.get("slot", -1)) == slot:
                        sim["enabled"] = False
                        break
            entry["auto_disabled"] = True
            entry["auto_disabled_at"] = now_pl().strftime("%H:%M:%S")
            auto_paused_reason = f"{entry['consecutive_failures']} błędów z rzędu ({clean_err})"
            entry["auto_disabled_reason"] = auto_paused_reason
            # Oznacz do wymiany SIM wyłącznie przy błędach operatora/SIM, nie przy offline/timeout telefonu
            if final_state == "Failed":
                entry["needs_replacement"] = True
                entry["replacement_reason"] = auto_paused_reason
                entry["replacement_marked_at"] = now_pl().strftime("%d.%m %H:%M")

        save_state()

    if need_save_sent:
        save_sent_numbers()

    req_note = " ♻️ Wrócono numer na koniec kolejki." if requeued else ""
    if final_state in ("Timeout", "Cancelled"):
        _log(f"⏳ Anulowano w SMSGate nieodebrany SMS do {phone} ({sim_label}): {clean_err}.{req_note}")
    else:
        _log(f"❌ Telefon odrzucił SMS do {phone} ({sim_label}): {clean_err}.{req_note}")
    if auto_paused_reason:
        _log(f"🚨 AUTO-PAUZA KARTY {sim_label}! {auto_paused_reason} — karta została automatycznie wyłączona.")


def _cancel_smsgate_message(msg_id: str, auth: tuple[str, str], timeout: float = 8.0) -> str:
    """
    Anuluje oczekujący SMS w bramce SMSGate (`DELETE /messages/{id}`).
    Zwraca:
      - "cancelled" przy HTTP 200/202/204 lub 404 (już usunięty/wygasły),
      - "already_processed" przy HTTP 409 (telefon już pobrał/wysyła — NIE cofać do kolejki!),
      - "error" przy innym kodzie lub błędzie sieci.
    """
    clean_id = str(msg_id or "").strip()
    if not clean_id or not auth or not auth[0]:
        return "error"
    try:
        resp = requests.delete(
            f"{API_URL}/{clean_id}",
            auth=HTTPBasicAuth(auth[0], auth[1]),
            timeout=timeout,
        )
        if resp.status_code in (200, 202, 204, 404):
            return "cancelled"
        if resp.status_code == 409:
            return "already_processed"
        return "error"
    except Exception:
        return "error"


def process_pending_deliveries_once(now_ts: float | None = None, timeout: float = 8.0) -> dict:
    now_val = float(now_ts if now_ts is not None else time.time())
    with state_lock:
        snapshot = list(state.get("pending_deliveries") or [])

    if not snapshot:
        return {
            "checked": 0,
            "confirmed_ok": 0,
            "confirmed_failed": 0,
            "timed_out": 0,
            "cancelled_in_smsgate": 0,
            "remaining": 0,
        }

    checked = 0
    confirmed_ok = 0
    confirmed_failed = 0
    timed_out = 0
    cancelled_in_smsgate = 0
    resolved_ids: set[str] = set()

    for item in snapshot:
        msg_id = str(item.get("msg_id") or "").strip()
        if not msg_id:
            continue
        age = now_val - float(item.get("queued_at") or now_val)
        if age < DELIVERY_MIN_AGE_SEC:
            continue

        auth = _find_device_auth(int(item.get("device_id") or 0))
        if not auth or not auth[0]:
            if age >= DELIVERY_TIMEOUT_SEC:
                resolved_ids.add(msg_id)
            continue

        checked += 1
        try:
            resp = requests.get(
                f"{API_URL}/{msg_id}",
                auth=HTTPBasicAuth(auth[0], auth[1]),
                timeout=timeout,
            )
            if resp.status_code == 404:
                if age >= DELIVERY_TIMEOUT_SEC:
                    resolved_ids.add(msg_id)
                continue
            if resp.status_code != 200:
                if age >= DELIVERY_TIMEOUT_SEC * 2:
                    resolved_ids.add(msg_id)
                continue

            mdata = resp.json()
            mstate = str(mdata.get("state") or "")
            if mstate in ("Sent", "Delivered"):
                _handle_confirmed_delivery_result(item, mstate, "", now_ts=now_val)
                resolved_ids.add(msg_id)
                confirmed_ok += 1
            elif mstate == "Failed":
                err = _extract_smsgate_error(mdata) or "Failed"
                _handle_confirmed_delivery_result(item, "Failed", err, now_ts=now_val)
                resolved_ids.add(msg_id)
                confirmed_failed += 1
            elif mstate in ("Cancelled", "Cancelling"):
                _handle_confirmed_delivery_result(item, "Cancelled", "Anulowano w kolejce SMSGate", now_ts=now_val)
                resolved_ids.add(msg_id)
                cancelled_in_smsgate += 1
            elif age >= DELIVERY_TIMEOUT_SEC:
                if mstate == "Pending":
                    cancel_res = _cancel_smsgate_message(msg_id, auth, timeout=timeout)
                    if cancel_res == "already_processed":
                        _log(
                            f"ℹ️ Telefon ({item.get('sim_label') or item.get('device_id')}) już pobrał SMS {msg_id} "
                            "(HTTP 409) — nie cofam do kolejki, aby uniknąć duplikatu."
                        )
                        if age >= DELIVERY_TIMEOUT_SEC * 2:
                            resolved_ids.add(msg_id)
                    elif cancel_res == "cancelled" or age >= float(SMSGATE_MESSAGE_TTL_SEC) + 30.0:
                        _handle_confirmed_delivery_result(
                            item,
                            "Timeout",
                            f"Telefon nie pobrał SMS przez {int(DELIVERY_TIMEOUT_SEC)}s (anulowano w SMSGate)",
                            now_ts=now_val,
                        )
                        resolved_ids.add(msg_id)
                        timed_out += 1
                        if cancel_res == "cancelled":
                            cancelled_in_smsgate += 1
                    # W razie przejściowego błędu DELETE przed wygaśnięciem TTL zostawiamy w pending_deliveries do ponowienia.
                else:
                    resolved_ids.add(msg_id)
        except Exception:
            if age >= DELIVERY_TIMEOUT_SEC * 2:
                resolved_ids.add(msg_id)

    with state_lock:
        if resolved_ids:
            state["pending_deliveries"] = [
                it for it in (state.get("pending_deliveries") or [])
                if str(it.get("msg_id") or "").strip() not in resolved_ids
            ]
            save_state()
        remaining = len(state.get("pending_deliveries") or [])

    return {
        "checked": checked,
        "confirmed_ok": confirmed_ok,
        "confirmed_failed": confirmed_failed,
        "timed_out": timed_out,
        "cancelled_in_smsgate": cancelled_in_smsgate,
        "remaining": remaining,
    }


def _normalize_carrier_hint(raw_carrier: str) -> str:
    c = str(raw_carrier or "").strip()
    low = c.lower()
    if "wifi" in low:
        return "Orange WiFi"
    if "e.pl" in low or "ange" in low or "orange" in low:
        return "Orange"
    if "play" in low:
        return "Play"
    if "plus" in low or "polkomtel" in low:
        return "Plus"
    if "bile" in low or "t-mobile" in low:
        return "T-Mobile"
    return c.lstrip("*") or "Nieznany"


def check_all_devices_health(timeout: float = 8.0) -> dict:
    with state_lock:
        devs = list(state.get("devices") or [])
        tracked_pending_ids = {
            str(it.get("msg_id") or "").strip()
            for it in (state.get("pending_deliveries") or [])
            if isinstance(it, dict) and str(it.get("msg_id") or "").strip()
        }

    today_str = now_pl().strftime("%Y-%m-%d")
    now_ts = time.time()
    result: dict[str, dict] = {}
    hints_collected: dict[str, dict] = {}
    swept_requeue: list[tuple[str, str, str]] = []

    for dev in devs:
        did = str(dev.get("id"))
        dev_name = str(dev.get("name") or f"Tel {did}")
        user = str(dev.get("username") or "").strip()
        pwd = str(dev.get("password") or "").strip()
        if not user or not pwd:
            continue

        online = False
        last_seen_disp = ""
        model_name = ""
        recent_sent = 0
        recent_failed = 0
        last_error = ""
        orphaned_pending: list[tuple[str, list]] = []

        try:
            r_dev = requests.get(
                f"{SMSGATE_BASE_URL}/device",
                auth=HTTPBasicAuth(user, pwd),
                timeout=timeout,
            )
            if r_dev.status_code == 200:
                dlist = r_dev.json()
                if isinstance(dlist, list) and dlist:
                    d0 = dlist[0]
                    model_name = str(d0.get("name") or "")
                    raw_ls = str(d0.get("lastSeen") or "").strip()
                    if raw_ls:
                        try:
                            dt_ls = datetime.fromisoformat(raw_ls.replace("Z", "+00:00"))
                            now_ref = datetime.now(dt_ls.tzinfo) if dt_ls.tzinfo else datetime.now()
                            seen_ago = (now_ref - dt_ls).total_seconds()
                            online = seen_ago <= 600.0
                            if online and seen_ago <= 180.0:
                                device_timeout_cooldown_until.pop(int(did), None)
                            dt_pl = dt_ls.astimezone(PL_TZ) if (dt_ls.tzinfo and PL_TZ) else dt_ls
                            last_seen_disp = dt_pl.strftime("%d.%m %H:%M")
                        except ValueError:
                            last_seen_disp = raw_ls[:16]
                    for sc in d0.get("simCards") or []:
                        if not isinstance(sc, dict):
                            continue
                        slot_num = int(sc.get("simNumber") or (int(sc.get("slotIndex", 0)) + 1))
                        s_key = f"{did}_{slot_num}"
                        hints_collected[s_key] = {
                            "masked_phone": str(sc.get("phoneNumber") or ""),
                            "carrier": _normalize_carrier_hint(sc.get("carrierName") or ""),
                            "iccid_tail": str(sc.get("iccid") or "")[-4:],
                        }
        except Exception as exc:
            last_error = str(exc)[:100]

        try:
            r_msg = requests.get(
                f"{SMSGATE_BASE_URL}/messages",
                params={"limit": 30},
                auth=HTTPBasicAuth(user, pwd),
                timeout=timeout,
            )
            if r_msg.status_code == 200:
                msgs = r_msg.json()
                if isinstance(msgs, list):
                    for m in msgs:
                        if not isinstance(m, dict):
                            continue
                        pend = str((m.get("states") or {}).get("Pending") or m.get("createdAt") or "")
                        st = str(m.get("state") or "")
                        mid = str(m.get("id") or "").strip()
                        if st == "Pending" and mid and mid not in tracked_pending_ids and pend:
                            try:
                                dt_pend = datetime.fromisoformat(pend.replace("Z", "+00:00"))
                                now_pend_ref = datetime.now(dt_pend.tzinfo) if dt_pend.tzinfo else datetime.now()
                                if (now_pend_ref - dt_pend).total_seconds() >= DELIVERY_TIMEOUT_SEC:
                                    orphaned_pending.append((mid, m.get("recipients") or []))
                            except ValueError:
                                pass
                        if not pend.startswith(today_str):
                            continue
                        if st in ("Sent", "Delivered"):
                            recent_sent += 1
                        elif st == "Failed":
                            recent_failed += 1
                            if not last_error:
                                last_error = _extract_smsgate_error(m)
        except Exception:
            pass

        for omid, recips in orphaned_pending:
            if _cancel_smsgate_message(omid, (user, pwd), timeout=timeout) == "cancelled":
                for rec in recips:
                    if isinstance(rec, dict) and rec.get("phoneNumber"):
                        swept_requeue.append((dev_name, omid, str(rec["phoneNumber"])))

        tot = recent_sent + recent_failed
        fail_pct = round((recent_failed * 100.0 / tot), 1) if tot > 0 else 0.0
        result[did] = {
            "online": online,
            "last_seen": last_seen_disp,
            "model": model_name,
            "recent_sent": recent_sent,
            "recent_failed": recent_failed,
            "recent_fail_pct": fail_pct,
            "last_error": last_error,
            "checked_at": now_ts,
        }

    need_save_sent = False
    requeued_logs: list[str] = []
    with state_lock:
        state["device_health"] = result
        if hints_collected:
            existing_hints = state.setdefault("sim_smsgate_hints", {})
            if isinstance(existing_hints, dict):
                existing_hints.update(hints_collected)
        for dev_name, omid, r_phone in swept_requeue:
            norm_r = normalize_blacklist_phone(r_phone) or r_phone.strip()
            was_sent = (r_phone in sent_numbers_set) or (norm_r in sent_numbers_set)
            if was_sent:
                state["sent_today_total"] = max(0, int(state.get("sent_today_total", 0) or 0) - 1)
                need_save_sent = True
            req_ok = _requeue_failed_lead_locked(r_phone, r_phone)
            if was_sent:
                need_save_sent = True
            suffix = " ♻️ Cofnięto numer do kolejki." if req_ok else ""
            requeued_logs.append(f"🧹 Anulowano zaległy SMS {omid} w SMSGate ({dev_name}) do {r_phone}.{suffix}")
        save_state()

    if need_save_sent:
        save_sent_numbers()
    for log_msg in requeued_logs:
        _log(log_msg)

    return result


# ──────────────────────────────────────────────
# SPRAWDZARKA MIĘDZY TELEFONAMI (CANARY SHADOW-BAN DETECTOR)
# ──────────────────────────────────────────────
# Krótkie, naturalne konwersacje GSM-7 (bez polskich znaków i bez słów sprzedażowych).
# Kolejne kanarki między tą samą parą SIM idą po następnych turach wątku.
CANARY_CONVERSATIONS: list[tuple[str, ...]] = [
    ("Hej, jestes juz na miejscu?", "Tak, wlasnie dojechalem", "Super, odezwij sie pozniej", "Jasne, dzieki"),
    ("Mozesz dzis podjechac?", "Po 17 bede wolny", "Ok, to pasuje", "Do zobaczenia"),
    ("Kupiles to co pisalem?", "Tak, mam w aucie", "Dzieki wielkie", "Spoko, nie ma sprawy"),
    ("O ktorej sie widzimy?", "Mysle ze kolo 18", "Dobra, bede czekac", "Oki"),
    ("Jak tam u Ciebie?", "W porzadku, troche roboty", "U mnie to samo", "Trzymaj sie"),
    ("Dotarlo wszystko?", "Tak, wszystko ok", "Git, dzieki za info"),
    ("Zadzwon jak bedziesz mogl", "Zaraz koncze spotkanie", "Spoko, nie pali sie"),
    ("Widziales wiadomosc?", "Tak, zaraz odpisze", "Ok dzieki"),
    ("Pamietasz o jutrze?", "Tak, mam zapisane", "Swietnie, to rano"),
    ("Gdzie jestes teraz?", "Juz wracam do domu", "Dobra, jedz ostroznie"),
    ("Masz chwile pogadac?", "Za 15 minut oddzwonie", "Pasuje, czekam"),
    ("Wszystko zalatwione?", "Prawie, jeszcze jedna rzecz", "Ok, daj znac jak skonczysz"),
    ("Bedziesz jutro w miescie?", "Chyba tak, po poludniu", "To mozemy wpasc na kawe", "Chetnie"),
    ("Dzieki za wczoraj", "Nie ma za co, bylo fajnie", "Trzeba powtorzyc"),
    ("Zostawiles klucze na stole?", "Tak, kolo wejscia", "Mam, dzieki"),
    ("Idziemy cos zjesc?", "Za godzine moge", "Ok, to dam znac"),
    ("Jak pogoda u Was?", "Troche pada ale ok", "U nas tez szaro"),
    ("Wyslales juz te zdjecia?", "Zaraz siade do kompa i wysle", "Super, dzieki"),
    ("Sprawdzisz to pozniej?", "Jasne, wieczorem zerkne", "Dzieki"),
    ("O ktorej jutro startujesz?", "Kolo 8 rano", "Ok, powodzenia"),
    ("Wrociles juz ze sklepu?", "Jeszcze jestem w kolejce", "Spoko, bez pospiechu"),
    ("Pasuje Ci piatek?", "Piatek idealnie", "No to umowieni"),
    ("Daj znac jak bedziesz gotowy", "Juz wychodze", "Ok, jestem przed domem"),
    ("Hej, wszystko gra?", "Tak, dzieki ze pytasz", "To super"),
]


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(raw or ""))
    return tuple(int(n) for n in nums[:3]) if nums else (0,)


def _canary_bridge_supports_tagless() -> bool:
    if state.get("canary_omit_tag"):
        return True
    ver = _parse_version_tuple(str(state.get("canary_bridge_version") or ""))
    return ver >= (2, 2)


def _canary_pair_key(sim_key_a: str, sim_key_b: str) -> str:
    a, b = str(sim_key_a or "").strip(), str(sim_key_b or "").strip()
    return "__".join(sorted([a, b]))


def _next_canary_phrase_locked(sender_key: str = "", receiver_key: str = "", now_val: float | None = None) -> tuple[str, str]:
    """Wybiera następną krótką, ludzką kwestię dla pary kart SIM i przesuwa wątek o 1 turę."""
    if sender_key and receiver_key and receiver_key not in ("manual", "fallback"):
        ts = float(now_val if now_val is not None else time.time())
        pair_key = _canary_pair_key(sender_key, receiver_key)
        threads = state.setdefault("canary_threads", {})
        info = threads.get(pair_key) if isinstance(threads, dict) else None
        prev_idx = -1
        if isinstance(info, dict):
            prev_idx = int(info.get("thread_idx", -1))
            turn = int(info.get("turn", 0))
            age = ts - float(info.get("updated_at") or 0.0)
            if 0 <= prev_idx < len(CANARY_CONVERSATIONS) and 0 <= turn < len(CANARY_CONVERSATIONS[prev_idx]) and age <= 6 * 3600:
                phrase = CANARY_CONVERSATIONS[prev_idx][turn]
                next_turn = turn + 1
                if next_turn >= len(CANARY_CONVERSATIONS[prev_idx]):
                    threads.pop(pair_key, None)
                else:
                    threads[pair_key] = {"thread_idx": prev_idx, "turn": next_turn, "updated_at": ts}
                return phrase, pair_key
        choices = [i for i in range(len(CANARY_CONVERSATIONS)) if i != prev_idx] or [0]
        new_idx = random.choice(choices)
        phrase = CANARY_CONVERSATIONS[new_idx][0]
        if isinstance(threads, dict):
            if len(CANARY_CONVERSATIONS[new_idx]) > 1:
                threads[pair_key] = {"thread_idx": new_idx, "turn": 1, "updated_at": ts}
            else:
                threads.pop(pair_key, None)
            if len(threads) > 80:
                oldest = sorted(threads.items(), key=lambda kv: float((kv[1] or {}).get("updated_at") or 0.0))[: len(threads) - 80]
                for ok_key, _ in oldest:
                    threads.pop(ok_key, None)
        return phrase, pair_key

    return random.choice(CANARY_CONVERSATIONS)[0], ""


def build_canary_text(
    token: str,
    *,
    include_tag: bool = True,
    sender_key: str = "",
    receiver_key: str = "",
    phrase_override: str = "",
) -> str:
    clean_tok = re.sub(r"[^A-Z0-9]", "", str(token or "").upper())[:8] or "TEST"
    phrase = phrase_override.strip()
    if not phrase:
        with state_lock:
            phrase, _ = _next_canary_phrase_locked(sender_key, receiver_key)
    raw = f"{phrase} [CHK-{clean_tok}]" if include_tag else phrase
    return sanitize_gsm7(raw)


def _find_sim_info(device_id: int, slot: int) -> dict | None:
    with state_lock:
        for dev in state.get("devices") or []:
            if int(dev.get("id", -1)) != int(device_id):
                continue
            for sim in dev.get("sims") or []:
                if int(sim.get("slot", -1)) == int(slot):
                    return {
                        "device_id": int(dev["id"]),
                        "device_name": dev.get("name", f"Tel {dev['id']}"),
                        "username": dev["username"],
                        "password": dev["password"],
                        "slot": int(sim["slot"]),
                        "label": sim.get("label", f"Tel {dev['id']} – SIM {sim['slot']}"),
                        "key": f"{dev['id']}_{sim['slot']}",
                    }
    return None


def _disable_sim_with_canary_reason_locked(device_id: int, slot: int, status_code: str, reason: str, now_val: float) -> str:
    sim_key = f"{device_id}_{slot}"
    entry = _ensure_sim_health_entry_locked(sim_key)
    entry["canary_status"] = status_code
    entry["canary_last_checked_at"] = now_val
    entry["canary_last_error"] = reason
    entry["last_checked_at"] = now_val
    entry["last_error"] = reason

    sim_label = f"Tel {device_id} – SIM {slot}"
    if state.get("canary_auto_pause_shadowban", True):
        for dev in state.get("devices") or []:
            if int(dev.get("id", -1)) != int(device_id):
                continue
            for sim in dev.get("sims") or []:
                if int(sim.get("slot", -1)) == int(slot):
                    sim["enabled"] = False
                    sim_label = sim.get("label", sim_label)
                    break
        entry["auto_disabled"] = True
        entry["auto_disabled_at"] = now_pl().strftime("%H:%M:%S")
        entry["auto_disabled_reason"] = reason
    if status_code in ("SHADOW_BANNED", "HARD_FAIL"):
        entry["needs_replacement"] = True
        entry["replacement_reason"] = reason
        entry["replacement_marked_at"] = now_pl().strftime("%d.%m %H:%M")
    return sim_label


def pick_canary_receiver(sender_device_id: int) -> dict | None:
    with state_lock:
        phone_map = dict(state.get("sim_phone_numbers") or {})
        sim_health = dict(state.get("sim_health") or {})
        dh = dict(state.get("device_health") or {})
        devs = list(state.get("devices") or [])
        fallback = normalize_blacklist_phone(str(state.get("canary_receiver_fallback") or ""))

    sender_phones: set[str] = set()
    offline_phones: set[str] = set()
    candidates: list[tuple[int, dict]] = []
    for dev in devs:
        did = int(dev.get("id", 0))
        d_info = dh.get(did) or dh.get(str(did))
        is_dev_offline = bool(isinstance(d_info, dict) and d_info.get("checked_at") and d_info.get("online") is False)
        is_dev_online = bool(isinstance(d_info, dict) and d_info.get("online") is True)
        for sim in dev.get("sims") or []:
            slot = int(sim.get("slot", 1))
            s_key = f"{did}_{slot}"
            num = normalize_blacklist_phone(str(phone_map.get(s_key) or ""))
            if not num:
                continue
            if did == int(sender_device_id):
                sender_phones.add(num)
                continue
            if is_dev_offline:
                offline_phones.add(num)
                continue
            sh = sim_health.get(s_key) or {}
            err_blob = " ".join([
                str(sh.get("last_error") or ""),
                str(sh.get("auto_disabled_reason") or ""),
                str(sh.get("replacement_reason") or ""),
                str(sh.get("canary_last_error") or ""),
            ]).upper()
            # Nigdy nie wybieraj jako odbiorcy kanarka martwej karty bez sieci (NO_SERVICE) ani wyłączonej do wymiany / HARD_FAIL!
            if "NO_SERVICE" in err_blob:
                offline_phones.add(num)
                continue
            if not sim.get("enabled") and (sh.get("needs_replacement") or sh.get("canary_status") == "HARD_FAIL"):
                offline_phones.add(num)
                continue
            score = 0
            if is_dev_online:
                score += 10
            if sim.get("enabled"):
                score += 6
            if sh.get("canary_status") == "VERIFIED_OK":
                score += 4
            if sh.get("canary_status") in ("SHADOW_BANNED", "HARD_FAIL"):
                score -= 8
            candidates.append((score, {"phone": num, "sim_key": s_key, "device_id": did, "slot": slot}))

    if candidates:
        max_score = max(x[0] for x in candidates)
        top_candidates = [x[1] for x in candidates if x[0] == max_score]
        return random.choice(top_candidates)

    if fallback and fallback not in sender_phones and fallback not in offline_phones:
        return {"phone": fallback, "sim_key": "fallback", "device_id": 0, "slot": 0}
    return None


def send_canary_for_sim(device_id: int, slot: int, target_phone: str = "") -> dict:
    sim_info = _find_sim_info(device_id, slot)
    if not sim_info:
        return {"status": "error", "message": f"Nie znaleziono Tel {device_id} SIM {slot}."}

    receiver = None
    explicit = normalize_blacklist_phone(target_phone) if target_phone else ""
    if explicit:
        receiver = {"phone": explicit, "sim_key": "manual", "device_id": 0, "slot": 0}
        with state_lock:
            for k_sim, k_num in (state.get("sim_phone_numbers") or {}).items():
                if normalize_blacklist_phone(str(k_num or "")) == explicit and "_" in str(k_sim):
                    parts = str(k_sim).split("_", 1)
                    if parts[0].isdigit() and parts[1].isdigit():
                        receiver = {
                            "phone": explicit,
                            "sim_key": str(k_sim),
                            "device_id": int(parts[0]),
                            "slot": int(parts[1]),
                        }
                    break
    else:
        receiver = pick_canary_receiver(device_id)

    if not receiver or not receiver.get("phone"):
        return {
            "status": "error",
            "message": f"Brak numeru odbiornika na innym telefonie dla {sim_info['label']}. Wpisz min. 1 numer telefonu w sekcji Sprawdzarki.",
        }

    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    token = "".join(random.choice(chars) for _ in range(4))
    receiver_key = str(receiver.get("sim_key") or "")
    now_val = time.time()
    with state_lock:
        sender_phone = normalize_blacklist_phone(str((state.get("sim_phone_numbers") or {}).get(sim_info["key"]) or ""))
        is_known_pair = bool(sender_phone) and receiver_key not in ("", "manual", "fallback")
        include_tag = not (is_known_pair and _canary_bridge_supports_tagless())
        phrase, pair_key = _next_canary_phrase_locked(sim_info["key"], receiver_key, now_val=now_val)
    text = build_canary_text(token, include_tag=include_tag, phrase_override=phrase)
    ok, _, detail, msg_id = send_sms_request(receiver["phone"], text, sim_info, skip_blacklist=True)
    now_val = time.time()

    if not ok:
        with state_lock:
            sim_label = _disable_sim_with_canary_reason_locked(
                device_id, slot, "HARD_FAIL", f"Kanarek HTTP error: {detail}", now_val
            )
            hist = state.setdefault("canary_history", [])
            hist.append({
                "canary_id": token,
                "sim_key": sim_info["key"],
                "sim_label": sim_label,
                "to_phone": receiver["phone"],
                "status": "HARD_FAIL",
                "api_state": "HTTP_ERROR",
                "error": detail,
                "latency_sec": 0.0,
                "checked_at_str": now_pl().strftime("%H:%M:%S"),
            })
            if len(hist) > 50:
                state["canary_history"] = hist[-50:]
            save_state()
        _log(f"🚨 Kanarek {sim_label} -> {receiver['phone']} BŁĄD HTTP: {detail}")
        return {"status": "error", "message": f"Błąd wysyłki kanarka z {sim_label}: {detail}"}

    record = {
        "canary_id": token,
        "msg_id": msg_id or f"local-{token}",
        "device_id": int(device_id),
        "slot": int(slot),
        "sim_key": sim_info["key"],
        "sim_label": sim_info["label"],
        "sender_phone": sender_phone,
        "to_phone": receiver["phone"],
        "to_sim_key": receiver.get("sim_key", ""),
        "pair_key": pair_key,
        "include_tag": include_tag,
        "text": text,
        "queued_at": now_val,
        "api_state": "Pending",
        "api_error": "",
        "status": "WAITING",
        "latency_sec": 0.0,
        "checked_at": now_val,
    }
    with state_lock:
        pend = state.setdefault("pending_canaries", [])
        if isinstance(pend, list):
            pend.append(record)
            if len(pend) > 50:
                state["pending_canaries"] = pend[-50:]
        entry = _ensure_sim_health_entry_locked(sim_info["key"])
        entry["canary_status"] = "WAITING"
        entry["canary_last_checked_at"] = now_val
        save_state()

    tag_note = f"[CHK-{token}]" if include_tag else f"[{token}]"
    _log(f"🐤 Wysłano kanarka {tag_note} z {sim_info['label']} -> {receiver['phone']}: \"{text}\" (czekam na odbiór...)")
    return {"status": "ok", "canary": record}


def _schedule_canary_human_reply(
    *,
    reply_device_id: int,
    reply_slot: int,
    to_phone: str,
    sender_sim_key: str,
    delay_sec: float | None = None,
) -> bool:
    """Wysyła 1 naturalną, krótką odpowiedź zwrotną od odbiorcy kanarka (bez dodawania do pending_canaries — zero pętli)."""
    if reply_device_id <= 0 or reply_slot <= 0 or not to_phone or not sender_sim_key:
        return False
    reply_sim = _find_sim_info(reply_device_id, reply_slot)
    if not reply_sim:
        return False
    with state_lock:
        phrase, _ = _next_canary_phrase_locked(reply_sim["key"], sender_sim_key)
        save_state()
    reply_text = sanitize_gsm7(phrase)
    wait_s = float(delay_sec if delay_sec is not None else random.uniform(15.0, 42.0))

    def _worker():
        if wait_s > 0 and stop_event.wait(wait_s):
            return
        ok, _, detail, _ = send_sms_request(to_phone, reply_text, reply_sim, skip_blacklist=True)
        if ok:
            _log(f"💬 Kanarek-odpowiedź z {reply_sim['label']} -> {to_phone}: \"{reply_text}\"")
        else:
            _log(f"⚠️ Nie udało się wysłać odpowiedzi kanarka z {reply_sim['label']}: {detail}")

    threading.Thread(target=_worker, daemon=True).start()
    return True


def _normalize_canary_text(raw: str) -> str:
    cleaned = re.sub(r"\[CHK-[A-Z0-9]{3,12}\]", "", str(raw or ""), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def handle_canary_inbound(
    *,
    from_phone: str = "",
    to_device_id: int | str = 0,
    to_sim: int | str = 1,
    text: str = "",
    secret: str = "",
    msg_id: str = "",
    bridge_version: str = "",
) -> dict:
    raw_text = str(text or "")
    bv = str(bridge_version or "").strip()
    if bv:
        with state_lock:
            if state.get("canary_bridge_version") != bv:
                state["canary_bridge_version"] = bv
                save_state()

    m = re.search(r"\[CHK-([A-Z0-9]{3,12})\]", raw_text, re.IGNORECASE)
    clean_from = normalize_blacklist_phone(from_phone) or str(from_phone or "").strip()
    norm_from = normalize_blacklist_phone(from_phone)
    try:
        to_dev_int = int(to_device_id)
    except (ValueError, TypeError):
        to_dev_int = 0
    try:
        to_sim_int = int(to_sim)
    except (ValueError, TypeError):
        to_sim_int = 1
    to_key = f"{to_dev_int}_{to_sim_int}" if to_dev_int > 0 else ""

    sender_sim_key = ""
    with state_lock:
        if norm_from:
            for k_sim, k_num in (state.get("sim_phone_numbers") or {}).items():
                if normalize_blacklist_phone(str(k_num or "")) == norm_from:
                    sender_sim_key = str(k_sim)
                    break

    if not m and not sender_sim_key:
        return {"status": "ok", "is_canary": False, "matched": False}

    expected_secret = str(state.get("canary_secret") or CANARY_SECRET or "").strip()
    if expected_secret and secret and str(secret).strip() != expected_secret:
        return {"status": "error", "is_canary": True, "matched": False, "message": "Invalid canary secret"}

    token = m.group(1).upper() if m else ""
    norm_in_text = _normalize_canary_text(raw_text)
    now_val = time.time()
    matched_item = None
    matched_late = False
    should_schedule_reply = False

    with state_lock:
        pend = list(state.get("pending_canaries") or [])
        match_idx = -1
        if token:
            for idx, it in enumerate(pend):
                if str(it.get("canary_id") or "").upper() == token:
                    match_idx = idx
                    break
        elif sender_sim_key:
            # Najpierw szukaj dokładnego dopasowania treści + nadawcy (i ewentualnie odbiorcy)
            fallback_idx = -1
            for idx, it in enumerate(pend):
                it_sim = str(it.get("sim_key") or "")
                it_sender = normalize_blacklist_phone(str(it.get("sender_phone") or ""))
                if it_sim != sender_sim_key and (not norm_from or it_sender != norm_from):
                    continue
                it_to = str(it.get("to_sim_key") or "")
                if to_key and it_to not in ("", "manual", "fallback", to_key):
                    continue
                if _normalize_canary_text(str(it.get("text") or "")) == norm_in_text:
                    match_idx = idx
                    break
                if fallback_idx == -1:
                    fallback_idx = idx
            if match_idx == -1:
                match_idx = fallback_idx

        if match_idx >= 0:
            matched_item = dict(pend.pop(match_idx))
            state["pending_canaries"] = pend
            if not token:
                token = str(matched_item.get("canary_id") or "HUMAN")
            latency = round(max(0.1, now_val - float(matched_item.get("queued_at") or now_val)), 1)
            sim_key = str(matched_item.get("sim_key") or "")
            matched_item["status"] = "VERIFIED_OK"
            matched_item["latency_sec"] = latency
            matched_item["checked_at"] = now_val
            matched_item["checked_at_str"] = now_pl().strftime("%H:%M:%S")
            matched_item["received_on"] = f"Tel {to_device_id} SIM {to_sim}"
            matched_item["from_phone"] = clean_from

            hist = state.setdefault("canary_history", [])
            hist.append(matched_item)
            if len(hist) > 50:
                state["canary_history"] = hist[-50:]

            if sim_key:
                entry = _ensure_sim_health_entry_locked(sim_key)
                entry["canary_status"] = "VERIFIED_OK"
                entry["canary_last_checked_at"] = now_val
                entry["canary_last_ok_at"] = matched_item["checked_at_str"]
                entry["canary_last_latency"] = latency
                entry["canary_last_error"] = ""
                entry["auto_disabled"] = False
                entry["auto_disabled_reason"] = ""
                if clean_from:
                    nums = state.setdefault("sim_phone_numbers", {})
                    if isinstance(nums, dict):
                        nums[sim_key] = clean_from

            if (
                state.get("canary_auto_reply_enabled", True)
                and _canary_bridge_supports_tagless()
                and to_dev_int > 0
                and norm_from
                and sim_key
                and str(to_dev_int) != sim_key.split("_", 1)[0]
                and not matched_item.get("is_reply")
            ):
                should_schedule_reply = True
            save_state()
        else:
            # Jeśli kanarek przyszedł po timeoutcie, zaktualizuj historię jeśli istnieje
            hist = state.get("canary_history") or []
            for h in reversed(hist):
                by_tok = bool(token) and str(h.get("canary_id") or "").upper() == token
                by_human = (
                    not token
                    and bool(sender_sim_key)
                    and str(h.get("sim_key") or "") == sender_sim_key
                    and str(h.get("status") or "") in ("SHADOW_BANNED", "DEVICE_TIMEOUT", "WAITING")
                    and (now_val - float(h.get("queued_at") or 0.0)) <= 15 * 60
                    and _normalize_canary_text(str(h.get("text") or "")) == norm_in_text
                )
                if by_tok or by_human:
                    if not token:
                        token = str(h.get("canary_id") or "HUMAN")
                    h["status"] = "VERIFIED_LATE"
                    h["latency_sec"] = round(max(0.1, now_val - float(h.get("queued_at") or now_val)), 1)
                    s_key = str(h.get("sim_key") or "")
                    if s_key:
                        entry = _ensure_sim_health_entry_locked(s_key)
                        entry["canary_status"] = "VERIFIED_OK"
                        entry["canary_last_ok_at"] = now_pl().strftime("%H:%M:%S")
                        entry["canary_last_latency"] = h["latency_sec"]
                        entry["canary_last_error"] = ""
                        if clean_from:
                            state.setdefault("sim_phone_numbers", {})[s_key] = clean_from
                    save_state()
                    matched_item = h
                    matched_late = True
                    break

    if matched_item is not None:
        if should_schedule_reply and not matched_late:
            _schedule_canary_human_reply(
                reply_device_id=to_dev_int,
                reply_slot=to_sim_int,
                to_phone=clean_from,
                sender_sim_key=str(matched_item.get("sim_key") or ""),
            )
        _log(
            f"✅ KANAREK OK [{token}]: {matched_item.get('sim_label')} ({clean_from or '?'}) "
            f"fizycznie dotarł na Tel {to_device_id} SIM {to_sim} w {matched_item.get('latency_sec')}s!"
        )
        return {
            "status": "ok",
            "is_canary": True,
            "matched": True,
            "canary_id": token,
            "discovered_phone": clean_from,
        }

    if sender_sim_key:
        _log(f"💬 Odebrano wewnętrzną odpowiedź kanarka od {sender_sim_key} ({clean_from}) na Tel {to_device_id} SIM {to_sim} (pominięto w Chatwoot).")
        return {
            "status": "ok",
            "is_canary": True,
            "matched": False,
            "is_reply": True,
            "from_sim_key": sender_sim_key,
        }

    return {"status": "ok", "is_canary": True, "matched": False, "canary_id": token}


def process_pending_canaries_once(now_ts: float | None = None, timeout: float = 8.0) -> dict:
    now_val = float(now_ts if now_ts is not None else time.time())
    with state_lock:
        snapshot = list(state.get("pending_canaries") or [])
        timeout_sec = max(15.0, float(state.get("canary_timeout_sec", CANARY_DEFAULT_TIMEOUT_SEC) or CANARY_DEFAULT_TIMEOUT_SEC))

    if not snapshot:
        return {"checked": 0, "failed": 0, "shadow_banned": 0, "remaining": 0}

    checked = 0
    failed = 0
    shadow_banned = 0
    resolved_tokens: set[str] = set()
    new_history: list[dict] = []

    for item in snapshot:
        token = str(item.get("canary_id") or "")
        msg_id = str(item.get("msg_id") or "")
        age = now_val - float(item.get("queued_at") or now_val)

        if msg_id and not msg_id.startswith("local-") and str(item.get("api_state") or "") not in ("Delivered", "Failed"):
            auth = _find_device_auth(int(item.get("device_id") or 0))
            if auth and auth[0]:
                checked += 1
                try:
                    resp = requests.get(
                        f"{API_URL}/{msg_id}",
                        auth=HTTPBasicAuth(auth[0], auth[1]),
                        timeout=timeout,
                    )
                    if resp.status_code == 200:
                        mdata = resp.json()
                        mstate = str(mdata.get("state") or item.get("api_state") or "")
                        item["api_state"] = mstate
                        if mstate == "Failed":
                            err = _extract_smsgate_error(mdata) or "Failed"
                            item["status"] = "HARD_FAIL"
                            item["api_error"] = err
                            item["checked_at"] = now_val
                            item["checked_at_str"] = now_pl().strftime("%H:%M:%S")
                            resolved_tokens.add(token)
                            new_history.append(item)
                            failed += 1
                            with state_lock:
                                sim_label = _disable_sim_with_canary_reason_locked(
                                    int(item.get("device_id") or 0),
                                    int(item.get("slot") or 1),
                                    "HARD_FAIL",
                                    f"Kanarek HARD_FAIL: {err}",
                                    now_val,
                                )
                            _log(f"❌ KANAREK HARD FAIL [CHK-{token}] na {sim_label}: {err}")
                            continue
                except Exception:
                    pass

        if age >= timeout_sec:
            api_st = str(item.get("api_state") or "Pending")
            dev_id_i = int(item.get("device_id") or 0)
            slot_i = int(item.get("slot") or 1)
            sim_key_i = f"{dev_id_i}_{slot_i}"
            sim_label_i = str(item.get("sim_label") or f"Tel {dev_id_i} – SIM {slot_i}")

            if api_st in ("Pending", "Cancelled"):
                if api_st == "Pending" and msg_id and not msg_id.startswith("local-"):
                    auth_can = _find_device_auth(dev_id_i)
                    if auth_can and auth_can[0]:
                        _cancel_smsgate_message(msg_id, auth_can, timeout=timeout)
                item["status"] = "DEVICE_TIMEOUT"
                item["checked_at"] = now_val
                item["checked_at_str"] = now_pl().strftime("%H:%M:%S")
                reason = f"Telefon nie pobrał kanarka przez {int(timeout_sec)}s (API={api_st}) — brak dowodu shadow-bana"
                item["api_error"] = reason
                resolved_tokens.add(token)
                new_history.append(item)
                with state_lock:
                    device_timeout_cooldown_until[dev_id_i] = now_val + DEVICE_TIMEOUT_COOLDOWN_SEC
                    entry = _ensure_sim_health_entry_locked(sim_key_i)
                    entry["canary_status"] = "DEVICE_TIMEOUT"
                    entry["canary_last_checked_at"] = now_val
                    entry["canary_last_error"] = reason
                _log(f"⏳ KANAREK TIMEOUT [CHK-{token}] na {sim_label_i}: {reason} (10-min cooldown telefonu, karta NIE wyłączona).")
                continue

            item["status"] = "SHADOW_BANNED"
            item["checked_at"] = now_val
            item["checked_at_str"] = now_pl().strftime("%H:%M:%S")
            reason = f"SHADOW-BAN (API={api_st}, brak fizycznego odbioru przez {int(timeout_sec)}s)"
            item["api_error"] = reason
            resolved_tokens.add(token)
            new_history.append(item)
            shadow_banned += 1
            with state_lock:
                sim_label = _disable_sim_with_canary_reason_locked(
                    dev_id_i,
                    slot_i,
                    "SHADOW_BANNED",
                    reason,
                    now_val,
                )
            _log(f"🚨 ALARM SHADOW-BAN [CHK-{token}] na {sim_label}! {reason}")

    with state_lock:
        if resolved_tokens or checked > 0:
            updated_pend: list[dict] = []
            snap_by_tok = {str(it.get("canary_id") or ""): it for it in snapshot}
            for cur in state.get("pending_canaries") or []:
                tok = str(cur.get("canary_id") or "")
                if tok in resolved_tokens:
                    continue
                if tok in snap_by_tok:
                    cur["api_state"] = snap_by_tok[tok].get("api_state", cur.get("api_state"))
                updated_pend.append(cur)
            state["pending_canaries"] = updated_pend
            if new_history:
                hist = state.setdefault("canary_history", [])
                hist.extend(new_history)
                state["canary_history"] = hist[-50:]
            save_state()
        remaining = len(state.get("pending_canaries") or [])

    return {"checked": checked, "failed": failed, "shadow_banned": shadow_banned, "remaining": remaining}


# ──────────────────────────────────────────────
# MODUŁ WHATSAPP (EVOLUTION API + CHATWOOT)
# ──────────────────────────────────────────────
def _wa_log(msg: str) -> None:
    ts = now_pl().strftime("%H:%M:%S")
    entry = f"[{ts}] {msg}"
    with state_lock:
        logs = state.setdefault("wa_logs", [])
        logs.append(entry)
        if len(logs) > 80:
            state["wa_logs"] = logs[-80:]


def _evo_headers() -> dict:
    return {"apikey": EVOLUTION_API_KEY, "Content-Type": "application/json"}


def _evo_normalize_phone(raw_phone: str) -> str:
    norm = normalize_blacklist_phone(raw_phone)
    digits = re.sub(r"\D", "", norm or raw_phone or "")
    if len(digits) == 9:
        digits = "48" + digits
    return digits


def evo_fetch_instances(timeout: float = 6.0) -> list[dict]:
    if not EVOLUTION_API_URL:
        return []
    try:
        r = requests.get(f"{EVOLUTION_API_URL}/instance/fetchInstances", headers=_evo_headers(), timeout=timeout)
        if r.status_code != 200:
            return []
        raw = r.json()
        if not isinstance(raw, list):
            return []
        out: list[dict] = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            inst = row.get("instance") if isinstance(row.get("instance"), dict) else row
            name = str(row.get("name") or inst.get("instanceName") or inst.get("name") or "").strip()
            conn = str(
                row.get("connectionStatus")
                or inst.get("connectionStatus")
                or inst.get("status")
                or "close"
            ).lower()
            owner = str(row.get("ownerJid") or inst.get("owner") or inst.get("ownerJid") or "").split("@")[0]
            profile = str(row.get("profileName") or inst.get("profileName") or "")
            if name:
                out.append({
                    "name": name,
                    "connection_status": conn,
                    "connected": conn == "open",
                    "owner_phone": owner,
                    "profile_name": profile,
                })
        return out
    except Exception:
        return []


def evo_check_number_exists(instance_name: str, phone: str, timeout: float = 10.0) -> tuple[bool, str]:
    if not EVOLUTION_API_URL:
        return False, "Brak EVOLUTION_API_URL"
    digits = _evo_normalize_phone(phone)
    if not digits:
        return False, "Niepoprawny numer"
    try:
        r = requests.post(
            f"{EVOLUTION_API_URL}/chat/whatsappNumbers/{instance_name}",
            headers=_evo_headers(),
            json={"numbers": [digits]},
            timeout=timeout,
        )
        if r.status_code not in (200, 201):
            return False, f"HTTP {r.status_code}"
        data = r.json()
        if isinstance(data, list) and data:
            return bool(data[0].get("exists")), str(data[0].get("jid") or digits)
        return False, "Brak danych"
    except Exception as exc:
        return False, str(exc)[:100]


def evo_send_text(instance_name: str, phone: str, text: str, delay_ms: int = 3500, timeout: float = 20.0) -> tuple[bool, str]:
    if not EVOLUTION_API_URL:
        return False, "Brak EVOLUTION_API_URL"
    digits = _evo_normalize_phone(phone)
    if not digits:
        return False, "Niepoprawny numer"
    try:
        r = requests.post(
            f"{EVOLUTION_API_URL}/message/sendText/{instance_name}",
            headers=_evo_headers(),
            json={"number": digits, "text": text, "delay": delay_ms},
            timeout=timeout,
        )
        if r.status_code in (200, 201):
            return True, "OK"
        return False, f"HTTP {r.status_code}: {r.text[:150]}"
    except Exception as exc:
        return False, str(exc)[:120]


def whatsapp_worker_loop():
    _wa_log("💬 Moduł WhatsApp gotowy (domyślnie PAUSED – czeka na QR i ręczne uruchomienie).")
    while not stop_event.is_set():
        check_and_roll_daily_stats()
        with state_lock:
            w_status = state.get("wa_status", "PAUSED")
        if w_status != "RUNNING":
            with state_lock:
                state["wa_worker_phase"] = "PAUSED"
                state["wa_next_send_at"] = 0.0
            time.sleep(1.0)
            continue

        in_window, sched_reason = check_schedule_window()
        if not in_window:
            with state_lock:
                state["wa_worker_phase"] = "NIGHT_SLEEP"
                state["wa_worker_phase_detail"] = f"🌙 {sched_reason}"
                state["wa_next_send_at"] = 0.0
            time.sleep(2.0)
            continue

        with state_lock:
            q_lines = [l for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]
            wa_limit = int(state.get("wa_daily_limit_per_instance", 20) or 20)
            wa_per_inst = dict(state.get("wa_sent_today_per_instance") or {})
            wa_step = int(state.get("wa_instance_step", 0) or 0)
            configured_instances = list(state.get("wa_instances") or [])

        if not q_lines:
            with state_lock:
                state["wa_worker_phase"] = "WAITING_FOR_LEADS"
                state["wa_worker_phase_detail"] = "📭 Kolejka WhatsApp pusta"
            time.sleep(2.0)
            continue

        live_instances = {it["name"]: it for it in evo_fetch_instances() if it.get("connected")}
        avail = [
            name for name in configured_instances
            if name in live_instances and (wa_limit <= 0 or int(wa_per_inst.get(name, 0)) < wa_limit)
        ]
        if not avail:
            with state_lock:
                state["wa_worker_phase"] = "NO_CONNECTED_INSTANCE"
                state["wa_worker_phase_detail"] = "⚠️ Brak połączonych telefonów WhatsApp (lub osiągnięty limit)"
            time.sleep(3.0)
            continue

        inst_name = avail[wa_step % len(avail)]
        first_line = q_lines[0].strip()
        parsed = parse_csv_line(first_line)
        if not parsed or not parsed.get("phone"):
            with state_lock:
                cur = [l for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]
                if cur and cur[0].strip() == first_line:
                    cur.pop(0)
                    state["wa_queue"] = "\n".join(cur)
                    save_state()
            continue

        phone = parsed["phone"]
        norm = normalize_blacklist_phone(phone) or phone
        with state_lock:
            wa_sent = set(state.get("wa_sent_numbers") or [])
            is_blocked = (norm in blacklist_set) or (phone in blacklist_set)
            is_dup = (norm in wa_sent) or (phone in wa_sent)
            tpls = list(state.get("wa_templates") or DEFAULT_WA_TEMPLATES)

        if is_blocked or is_dup:
            reason = "Blacklista" if is_blocked else "Już wysłano na WhatsApp"
            _wa_log(f"⏭ Pominięto {phone}: {reason}")
            with state_lock:
                cur = [l for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]
                if cur and cur[0].strip() == first_line:
                    cur.pop(0)
                    state["wa_queue"] = "\n".join(cur)
                    save_state()
            continue

        has_wa, _ = evo_check_number_exists(inst_name, phone)
        if not has_wa:
            _wa_log(f"🚫 {phone} nie ma konta WhatsApp – pominięto.")
            with state_lock:
                cur = [l for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]
                if cur and cur[0].strip() == first_line:
                    cur.pop(0)
                    state["wa_queue"] = "\n".join(cur)
                    save_state()
            continue

        dt_now = now_pl()
        clean_name = _clean_lead_name_for_sms(parsed.get("name", ""))
        wa_text = resolve_spintax(random.choice(tpls), {"name": clean_name, "city": parsed.get("city", ""), "dt": dt_now})
        ok, detail = evo_send_text(inst_name, phone, wa_text)

        with state_lock:
            cur = [l for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]
            if cur and cur[0].strip() == first_line:
                cur.pop(0)
                state["wa_queue"] = "\n".join(cur)
            state["wa_instance_step"] = wa_step + 1
            if ok:
                sent_list = state.setdefault("wa_sent_numbers", [])
                sent_list.append(norm)
                state["wa_sent_today_total"] = int(state.get("wa_sent_today_total", 0) or 0) + 1
                per = state.setdefault("wa_sent_today_per_instance", {})
                per[inst_name] = int(per.get(inst_name, 0) or 0) + 1
                _wa_log(f"✅ WhatsApp wysłany do {phone} ({parsed.get('name') or '-'}) przez {inst_name}")
            else:
                _wa_log(f"❌ Błąd WhatsApp do {phone} ({inst_name}): {detail}")
            save_state()

        with state_lock:
            imin = max(15.0, float(state.get("wa_interval_min", 120.0) or 120.0))
            imax = max(imin, float(state.get("wa_interval_max", 300.0) or 300.0))
        delay = random.uniform(imin, imax)
        end_ts = time.time() + delay
        while time.time() < end_ts and not stop_event.is_set():
            if state.get("wa_status") != "RUNNING":
                break
            rem = max(0, int(end_ts - time.time()))
            with state_lock:
                state["wa_worker_phase"] = "WAITING_INTERVAL"
                state["wa_worker_phase_detail"] = f"⏳ Kolejny WhatsApp za {rem // 60}m {rem % 60:02d}s ({inst_name})"
                state["wa_next_send_at"] = end_ts
            time.sleep(0.5)


def delivery_monitor_loop():
    if stop_event.wait(3.0):
        return
    try:
        check_all_devices_health()
    except Exception:
        pass
    last_dev_check = time.time()

    while not stop_event.wait(DELIVERY_POLL_INTERVAL_SEC):
        try:
            process_pending_deliveries_once()
        except Exception:
            pass
        try:
            process_pending_canaries_once()
        except Exception:
            pass
        if time.time() - last_dev_check >= DEVICE_HEALTH_INTERVAL_SEC:
            try:
                check_all_devices_health()
            except Exception:
                pass
            last_dev_check = time.time()


# ──────────────────────────────────────────────
# GŁÓWNA PĘTLA SAMOGRAJA 24/7 (BACKGROUND WORKER)
# ──────────────────────────────────────────────
def worker_loop():
    _log("🤖 Samograj 24/7 uruchomiony – czuwam nad kolejką i harmonogramem.")
    last_device_send_time: dict[int, float] = {}
    last_phase_logged = ""

    while not stop_event.is_set():
        check_and_roll_daily_stats()

        with state_lock:
            current_status = state.get("status", "IDLE")

        if current_status != "RUNNING":
            with state_lock:
                state["worker_phase"] = "PAUSED" if current_status == "PAUSED" else "IDLE"
                state["worker_phase_detail"] = "Wstrzymano ręcznie (PAUZA)" if current_status == "PAUSED" else "Wyłączony"
                state["next_send_at"] = 0.0
            time.sleep(0.5)
            continue

        # 1. Sprawdź okno godzinowe i dzień tygodnia
        in_window, sched_reason = check_schedule_window()
        if not in_window:
            with state_lock:
                state["worker_phase"] = "NIGHT_SLEEP"
                state["worker_phase_detail"] = f"🌙 {sched_reason}"
                state["next_send_at"] = 0.0
            if last_phase_logged != "NIGHT_SLEEP":
                _log(f"🌙 Samograj przechodzi w tryb czuwania: {sched_reason}. Wznowię automatycznie.")
                last_phase_logged = "NIGHT_SLEEP"
            time.sleep(2.0)
            continue

        # 2. Sprawdź, czy są leady w kolejce
        with state_lock:
            raw_lines = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]

        if not raw_lines:
            with state_lock:
                state["worker_phase"] = "WAITING_FOR_LEADS"
                state["worker_phase_detail"] = "📭 Kolejka pusta – dorzuć leady, a samograj od razu ruszy"
                state["next_send_at"] = 0.0
            if last_phase_logged != "WAITING_FOR_LEADS":
                _log("📭 Kolejka leadów jest pusta. Samograj czuwa – dorzuć nowe leady w dowolnym momencie.")
                last_phase_logged = "WAITING_FOR_LEADS"
            time.sleep(1.5)
            continue

        # 3. Sprawdź aktywne karty SIM i limity dzienne (na żywo w każdej iteracji!)
        with state_lock:
            active_sims, all_hit_daily_limit = get_interleaved_sims(state["devices"], check_daily_limit=True)
            skip_reasons: list[str] = []
            responsive_sims = active_sims
            if active_sims:
                responsive_sims, skip_reasons = filter_responsive_sims(active_sims)

        if active_sims and not responsive_sims:
            detail_reasons = "; ".join(skip_reasons[:3])
            with state_lock:
                state["worker_phase"] = "WAITING_OFFLINE_PHONES"
                state["worker_phase_detail"] = (
                    f"⏳ Włączone telefony czekają w przerwie po timeoucie lub mają nieodebrane SMS w SMSGate ({detail_reasons or 'czekam'})..."
                )
                state["next_send_at"] = 0.0
            if last_phase_logged != "WAITING_OFFLINE_PHONES":
                _log(f"⏳ Wstrzymano tymczasowo wysyłkę — {detail_reasons or 'przerwa po timeoucie / kolejka SMSGate'}.")
                last_phase_logged = "WAITING_OFFLINE_PHONES"
            time.sleep(3.0)
            continue

        active_sims = responsive_sims

        if not active_sims:
            if all_hit_daily_limit:
                with state_lock:
                    state["worker_phase"] = "DAILY_LIMIT_REACHED"
                    state["worker_phase_detail"] = "🛑 Wszystkie aktywne karty SIM osiągnęły dzienny limit. Wznowienie o północy."
                    state["next_send_at"] = 0.0
                if last_phase_logged != "DAILY_LIMIT_REACHED":
                    _log("🛑 Wszystkie włączone karty SIM osiągnęły dzisiejszy limit SMS. Czekam do północy (lub zwiększ limit / włącz kolejną kartę SIM).")
                    last_phase_logged = "DAILY_LIMIT_REACHED"
                time.sleep(2.0)
                continue
            else:
                with state_lock:
                    state["worker_phase"] = "NO_ACTIVE_SIM"
                    state["worker_phase_detail"] = "⚠️ Brak włączonej karty SIM – kliknij kartę SIM, aby włączyć"
                    state["next_send_at"] = 0.0
                if last_phase_logged != "NO_ACTIVE_SIM":
                    _log("⚠️ Żadna karta SIM nie jest aktywna! Włącz co najmniej jedną kartę SIM w panelu.")
                    last_phase_logged = "NO_ACTIVE_SIM"
                time.sleep(1.5)
                continue

        # 4. Pobierz pierwszy lead z góry kolejki
        first_line = raw_lines[0].strip()
        parsed = parse_csv_line(first_line)

        if parsed is None or not parsed["phone"]:
            reason = "brak poprawnego numeru" if parsed else "nieprawidłowy format wiersza"
            _log(f"  ⏭ Pominięto wiersz ({first_line[:45]}...) – {reason}")
            with state_lock:
                curr_q = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]
                if curr_q and curr_q[0].strip() == first_line:
                    curr_q.pop(0)
                    state["csv_queue"] = "\n".join(curr_q)
                    save_state()
            continue

        phone = parsed["phone"]
        norm_phone = normalize_blacklist_phone(phone) or phone

        # Sprawdź duplikat w historii wysłanych LUB obecność na stałej blackliście (blacklista działa ZAWSZE)
        with state_lock:
            skip_dups = state.get("skip_duplicates", True)
            already_sent = norm_phone in sent_numbers_set or phone in sent_numbers_set
            is_blacklisted = norm_phone in blacklist_set or phone in blacklist_set

        if is_blacklisted:
            _log(f"  🚫 ZABLOKOWANO (Blacklista): {norm_phone} ({parsed.get('name') or 'brak nazwy'}) – usunięto z kolejki")
            with state_lock:
                curr_q = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]
                if curr_q and curr_q[0].strip() == first_line:
                    curr_q.pop(0)
                    state["csv_queue"] = "\n".join(curr_q)
                    save_state()
            continue

        if skip_dups and already_sent:
            _log(f"  ⏭ Pominięto duplikat: {phone} ({parsed.get('name') or 'brak nazwy'}) – był już wysłany wcześniej")
            with state_lock:
                curr_q = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]
                if curr_q and curr_q[0].strip() == first_line:
                    curr_q.pop(0)
                    state["csv_queue"] = "\n".join(curr_q)
                    save_state()
            continue

        # 5. Wybierz szablon na dzisiejszy dzień tygodnia (0=Pon ... 6=Niedz)
        dt_now = now_pl()
        weekday_key = str(dt_now.weekday())
        day_label = DAY_NAMES_PL.get(dt_now.weekday(), "Dzisiaj")

        with state_lock:
            day_raw_tpl = state.get("daily_templates", {}).get(weekday_key, "")
            if not day_raw_tpl.strip():
                day_raw_tpl = DEFAULT_DAILY_TEMPLATES.get(weekday_key, DEFAULT_DAILY_TEMPLATES["1"])
            templates_list = [t.strip() for t in day_raw_tpl.split("---") if t.strip()]
            obfuscate = state.get("obfuscation_enabled", True)
            sim_step = int(state.get("sim_step", 0))

        base_tpl = random.choice(templates_list)
        clean_lead_name = _clean_lead_name_for_sms(parsed.get("name", ""))
        text_spun = resolve_spintax(base_tpl, {"name": clean_lead_name, "city": parsed["city"], "dt": dt_now})
        with state_lock:
            use_strict_gsm7 = bool(state.get("gsm7_strict_enabled", True))
        if obfuscate:
            final_text = apply_obfuscation(text_spun, strict_gsm7=use_strict_gsm7)
        else:
            final_text = sanitize_gsm7(text_spun) if use_strict_gsm7 else text_spun

        sim_info = active_sims[sim_step % len(active_sims)]
        current_dev = sim_info["device_id"]

        # 6. Bezpieczny cooldown tego samego modemu Dual SIM (jeśli ten sam telefon wysyłał przed chwilą)
        if current_dev in last_device_send_time:
            elapsed = time.time() - last_device_send_time[current_dev]
            with state_lock:
                cooldown_req = float(state.get("same_phone_cooldown", 45.0))
            if elapsed < cooldown_req:
                wait_needed = cooldown_req - elapsed
                _log(f"  ⏳ {sim_info['device_name']}: odpoczynek modemu Dual SIM ({wait_needed:.0f}s)...")
                end_cd = time.time() + wait_needed
                while time.time() < end_cd and not stop_event.is_set():
                    if state.get("status") != "RUNNING" or skip_wait_event.is_set():
                        break
                    with state_lock:
                        state["worker_phase"] = "WAITING_INTERVAL"
                        state["worker_phase_detail"] = f"Odpoczynek modemu {sim_info['device_name']} ({max(0, int(end_cd - time.time()))}s)"
                        state["next_send_at"] = end_cd
                    time.sleep(0.3)

        if stop_event.is_set() or state.get("status") != "RUNNING":
            continue

        # 7. Wysyłka wiadomości SMS
        last_phase_logged = "SENDING"
        lead_desc = f"{phone}" + (f" ({parsed['name']})" if parsed.get("name") else "")
        with state_lock:
            state["worker_phase"] = "SENDING"
            state["worker_phase_detail"] = f"📤 Wysyłanie do {lead_desc} przez {sim_info['label']}..."
            state["next_send_at"] = 0.0

        _log(f"📤 [{day_label}] Wysyłam do {lead_desc} -> {sim_info['label']}...")
        success, skip_wait, err_detail, msg_id = send_sms_request(phone, final_text, sim_info)
        last_device_send_time[current_dev] = time.time()

        with state_lock:
            # Usuń przetworzony wiersz z początku kolejki
            curr_q = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]
            if curr_q and curr_q[0].strip() == first_line:
                curr_q.pop(0)
                state["csv_queue"] = "\n".join(curr_q)
            elif first_line in curr_q:
                curr_q.remove(first_line)
                state["csv_queue"] = "\n".join(curr_q)

            state["sim_step"] = sim_step + 1

            if success:
                sent_numbers_set.add(phone)
                state["sent_today_total"] = int(state.get("sent_today_total", 0)) + 1
                state["sent_total_all_time"] = max(int(state.get("sent_total_all_time", 0)) + 1, len(sent_numbers_set))
                sim_key = sim_info["key"]
                per_sim = state.get("sent_today_per_sim", {})
                per_sim[sim_key] = int(per_sim.get(sim_key, 0)) + 1
                state["sent_today_per_sim"] = per_sim
                if msg_id:
                    pending = state.setdefault("pending_deliveries", [])
                    if isinstance(pending, list):
                        pending.append({
                            "msg_id": msg_id,
                            "device_id": int(sim_info["device_id"]),
                            "slot": int(sim_info["slot"]),
                            "sim_key": sim_key,
                            "sim_label": sim_info["label"],
                            "phone": phone,
                            "raw_line": first_line,
                            "lead_name": parsed.get("name", ""),
                            "queued_at": time.time(),
                        })
                        if len(pending) > 200:
                            state["pending_deliveries"] = pending[-200:]
                state["last_sent_info"] = {
                    "time": now_pl().strftime("%H:%M:%S"),
                    "phone": phone,
                    "name": parsed.get("name", ""),
                    "city": parsed.get("city", ""),
                    "sim_label": sim_info["label"],
                    "day_name": day_label,
                    "message_text": text_spun,
                }
                record_outbound_cold_sms_context(
                    phone=phone,
                    clean_text=text_spun,
                    sim_label=sim_info["label"],
                    name=parsed.get("name", ""),
                    city=parsed.get("city", ""),
                )
                remaining_count = len(curr_q)
                _log(f"✅ Wysłano do {phone} ({sim_info['label']} – dziś z tej karty: {per_sim[sim_key]}). Pozostało w kolejce: {remaining_count}")
            else:
                state["failed_today"] = int(state.get("failed_today", 0)) + 1
                entry = _ensure_sim_health_entry_locked(sim_info["key"])
                entry["consecutive_failures"] = int(entry.get("consecutive_failures", 0) or 0) + 1
                entry["failed_today"] = int(entry.get("failed_today", 0) or 0) + 1
                entry["last_state"] = "HTTP_ERROR"
                entry["last_error"] = str(err_detail or "HTTP Error")[:140]
                entry["last_checked_at"] = time.time()
                _log(f"❌ Błąd wysyłki do {phone} ({sim_info['label']}): {err_detail}")

            save_state()

        if success:
            save_sent_numbers()
            with state_lock:
                do_canary = bool(state.get("canary_enabled", True))
                c_int = max(5, int(state.get("canary_interval_sms", CANARY_DEFAULT_INTERVAL_SMS) or CANARY_DEFAULT_INTERVAL_SMS))
                sim_sent_now = int((state.get("sent_today_per_sim") or {}).get(sim_info["key"], 0) or 0)
            if do_canary and sim_sent_now > 0 and (sim_sent_now % c_int == 0):
                if pick_canary_receiver(int(sim_info["device_id"])):
                    threading.Thread(
                        target=send_canary_for_sim,
                        args=(int(sim_info["device_id"]), int(sim_info["slot"])),
                        daemon=True,
                    ).start()

        # 8. Odczekaj duży, bezpieczny odstęp przed kolejnym SMS-em (z dynamiczną reakcją na zmiany w UI!)
        with state_lock:
            remaining_q = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]

        if not remaining_q or skip_wait:
            if skip_wait:
                _log("⚡ Omijam przerwę po odrzuconym numerze.")
            time.sleep(0.5)
            continue

        with state_lock:
            imin = max(1.0, float(state.get("interval_min", 180.0)))
            imax = max(imin, float(state.get("interval_max", 420.0)))

        delay = random.uniform(imin, imax)
        start_wait = time.time()
        target_end = start_wait + delay
        skip_wait_event.clear()

        with state_lock:
            next_sims, _ = get_interleaved_sims(state["devices"], check_daily_limit=True)
            next_sim_label = next_sims[state["sim_step"] % len(next_sims)]["label"] if next_sims else "kolejna karta"

        mins_fmt = f"{delay/60:.1f} min ({delay:.0f}s)" if delay >= 60 else f"{delay:.0f}s"
        _log(f"⏳ Odstęp przed kolejnym SMS: {mins_fmt} (Następnie: {next_sim_label})...")

        while time.time() < target_end and not stop_event.is_set():
            if skip_wait_event.is_set():
                skip_wait_event.clear()
                _log("⚡ Ręcznie pominięto odliczanie – wysyłam następny SMS teraz!")
                break

            with state_lock:
                if state.get("status") != "RUNNING":
                    break
                # Jeśli użytkownik w locie zmniejszył maksymalny odstęp w UI, skróć bieżące czekanie!
                live_max = max(1.0, float(state.get("interval_max", 420.0)))
                if (target_end - time.time()) > live_max:
                    target_end = time.time() + live_max

                rem_sec = max(0, int(target_end - time.time()))
                if rem_sec >= 60:
                    rem_str = f"{rem_sec // 60}m {rem_sec % 60:02d}s"
                else:
                    rem_str = f"{rem_sec}s"
                state["worker_phase"] = "WAITING_INTERVAL"
                state["worker_phase_detail"] = f"⏳ Następny SMS za {rem_str} (przez {next_sim_label})"
                state["next_send_at"] = target_end

            # Jeśli w trakcie czekania wybiła godzina nocnej przerwy, przerwij odliczanie i przejdź w tryb nocny
            in_win_now, _ = check_schedule_window()
            if not in_win_now:
                break

            time.sleep(0.4)


def ensure_worker_running():
    global worker_thread
    if worker_thread is None or not worker_thread.is_alive():
        stop_event.clear()
        worker_thread = threading.Thread(target=worker_loop, daemon=True)
        worker_thread.start()


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_state()
    ensure_worker_running()
    threading.Thread(target=blacklist_sync_loop, daemon=True).start()
    threading.Thread(target=delivery_monitor_loop, daemon=True).start()
    threading.Thread(target=whatsapp_worker_loop, daemon=True).start()
    yield
    stop_event.set()


app = FastAPI(title="SMS Sender PRO – Samograj 24/7", lifespan=lifespan)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


# ──────────────────────────────────────────────
# ENDPOINTY API (WSZYSTKO ZMIENIANE W LOCIE)
# ──────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={"request": request})


@app.get("/api/state")
async def get_state():
    check_and_roll_daily_stats()
    dt = now_pl()
    weekday = dt.weekday()
    in_window, sched_reason = check_schedule_window()

    with state_lock:
        q_lines = [l for l in state.get("csv_queue", "").splitlines() if l.strip()]
        next_lead_preview = None
        if q_lines:
            p = parse_csv_line(q_lines[0])
            if p:
                next_lead_preview = p
            else:
                next_lead_preview = {"name": q_lines[0][:30], "city": "", "phone": "Błędny wiersz"}

        active_sims, all_hit_limit = get_interleaved_sims(state["devices"], check_daily_limit=True)
        rem_sec = max(0, int(state.get("next_send_at", 0) - time.time())) if state.get("next_send_at", 0) > 0 else 0
        eff_limits: dict[str, int] = {}
        warmup_days: dict[str, int] = {}
        needing_repl = 0
        sim_health_map = state.get("sim_health", {}) or {}
        for dev in state.get("devices") or []:
            for sim in dev.get("sims") or []:
                s_key = f"{dev['id']}_{sim['slot']}"
                eff_lim, w_day = get_effective_sim_daily_limit(s_key)
                eff_limits[s_key] = eff_lim
                warmup_days[s_key] = w_day
                if (sim_health_map.get(s_key) or {}).get("needs_replacement"):
                    needing_repl += 1

        return JSONResponse({
            "status": state["status"],
            "worker_phase": state.get("worker_phase", "IDLE"),
            "worker_phase_detail": state.get("worker_phase_detail", ""),
            "countdown_sec": rem_sec,
            "server_time": dt.strftime("%H:%M:%S"),
            "server_date": dt.strftime("%Y-%m-%d"),
            "current_weekday": weekday,
            "current_weekday_name": DAY_NAMES_PL.get(weekday, ""),
            "in_schedule_window": in_window,
            "schedule_status_text": sched_reason,
            "queue_count": len(q_lines),
            "next_lead": next_lead_preview,
            "csv_queue": state.get("csv_queue", ""),
            "templates_version": state.get("templates_version", TEMPLATES_VERSION),
            "daily_templates": state.get("daily_templates", DEFAULT_DAILY_TEMPLATES),
            "devices": state.get("devices", DEFAULT_DEVICES),
            "active_sequence_labels": [s["label"] for s in active_sims],
            "all_sims_hit_daily_limit": all_hit_limit,
            "interval_min": state.get("interval_min", 180.0),
            "interval_max": state.get("interval_max", 420.0),
            "same_phone_cooldown": state.get("same_phone_cooldown", 45.0),
            "daily_limit_per_sim": state.get("daily_limit_per_sim", 40),
            "schedule_enabled": state.get("schedule_enabled", True),
            "workdays_start": state.get("workdays_start", "09:00"),
            "workdays_end": state.get("workdays_end", "17:30"),
            "weekend_start": state.get("weekend_start", "10:00"),
            "weekend_end": state.get("weekend_end", "16:00"),
            "active_days": state.get("active_days", [0, 1, 2, 3, 4, 5, 6]),
            "obfuscation_enabled": state.get("obfuscation_enabled", True),
            "gsm7_strict_enabled": state.get("gsm7_strict_enabled", True),
            "skip_duplicates": state.get("skip_duplicates", True),
            "smart_greeting_enabled": state.get("smart_greeting_enabled", True),
            "sent_today_total": state.get("sent_today_total", 0),
            "sent_today_per_sim": state.get("sent_today_per_sim", {}),
            "sent_total_all_time": state.get("sent_total_all_time", len(sent_numbers_set)),
            "sent_history_unique_count": len(sent_numbers_set),
            "blacklist_count": len(blacklist_set),
            "failed_today": state.get("failed_today", 0),
            "requeued_today": state.get("requeued_today", 0),
            "pending_deliveries_count": len(state.get("pending_deliveries") or []),
            "sim_auto_pause_enabled": state.get("sim_auto_pause_enabled", True),
            "sim_fail_threshold": state.get("sim_fail_threshold", 5),
            "auto_requeue_failed": state.get("auto_requeue_failed", True),
            "sim_health": state.get("sim_health", {}),
            "effective_sim_limits": eff_limits,
            "sim_warmup_days": warmup_days,
            "sims_needing_replacement_count": needing_repl,
            "device_health": state.get("device_health", {}),
            "canary_enabled": state.get("canary_enabled", True),
            "canary_interval_sms": state.get("canary_interval_sms", CANARY_DEFAULT_INTERVAL_SMS),
            "canary_timeout_sec": state.get("canary_timeout_sec", CANARY_DEFAULT_TIMEOUT_SEC),
            "canary_auto_pause_shadowban": state.get("canary_auto_pause_shadowban", True),
            "canary_receiver_fallback": state.get("canary_receiver_fallback", ""),
            "sim_phone_numbers": state.get("sim_phone_numbers", {}),
            "sim_smsgate_hints": state.get("sim_smsgate_hints", {}),
            "pending_canaries": state.get("pending_canaries", []),
            "canary_history": list(reversed((state.get("canary_history") or [])[-20:])),
            "wa_configured": bool(EVOLUTION_API_URL),
            "wa_status": state.get("wa_status", "PAUSED"),
            "wa_worker_phase": state.get("wa_worker_phase", "PAUSED"),
            "wa_worker_phase_detail": state.get("wa_worker_phase_detail", ""),
            "wa_instances": state.get("wa_instances", ["tel1", "tel2", "tel3", "tel4"]),
            "wa_daily_limit_per_instance": state.get("wa_daily_limit_per_instance", 20),
            "wa_interval_min": state.get("wa_interval_min", 120.0),
            "wa_interval_max": state.get("wa_interval_max", 300.0),
            "wa_sent_today_total": state.get("wa_sent_today_total", 0),
            "wa_sent_today_per_instance": state.get("wa_sent_today_per_instance", {}),
            "wa_queue_count": len([l for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]),
            "wa_queue": state.get("wa_queue", ""),
            "wa_templates": state.get("wa_templates", DEFAULT_WA_TEMPLATES),
            "wa_logs": state.get("wa_logs", []),
            "last_sent_info": state.get("last_sent_info"),
            "logs": state.get("logs", []),
        })


@app.post("/api/save_config")
async def save_config(request: Request):
    """Zapisuje zmiany konfiguracji w czasie rzeczywistym (w trakcie działania samograja)."""
    data = await request.json()
    with state_lock:
        if "csv_queue" in data:
            raw_q = str(data["csv_queue"] or "")
            q_lines = [l for l in raw_q.splitlines() if l.strip()]
            kept_q, bl_dropped = _filter_queue_lines_against_blacklist(q_lines)
            state["csv_queue"] = "\n".join(kept_q)
            if bl_dropped:
                _log(f"🚫 Blacklista: automatycznie usunięto {bl_dropped} zakazanych numerów podczas zapisu kolejki.")
        if "daily_templates" in data and isinstance(data["daily_templates"], dict):
            for k, v in data["daily_templates"].items():
                state["daily_templates"][str(k)] = str(v)
        if "interval_min" in data:
            try:
                state["interval_min"] = max(1.0, float(data["interval_min"]))
            except ValueError:
                pass
        if "interval_max" in data:
            try:
                state["interval_max"] = max(state["interval_min"], float(data["interval_max"]))
            except ValueError:
                pass
        if "same_phone_cooldown" in data:
            try:
                state["same_phone_cooldown"] = max(0.0, float(data["same_phone_cooldown"]))
            except ValueError:
                pass
        if "daily_limit_per_sim" in data:
            try:
                state["daily_limit_per_sim"] = max(0, int(float(data["daily_limit_per_sim"])))
            except ValueError:
                pass
        if "schedule_enabled" in data:
            state["schedule_enabled"] = bool(data["schedule_enabled"])
        if "workdays_start" in data:
            state["workdays_start"] = str(data["workdays_start"])
        if "workdays_end" in data:
            state["workdays_end"] = str(data["workdays_end"])
        if "weekend_start" in data:
            state["weekend_start"] = str(data["weekend_start"])
        if "weekend_end" in data:
            state["weekend_end"] = str(data["weekend_end"])
        if "active_days" in data and isinstance(data["active_days"], list):
            state["active_days"] = [int(d) for d in data["active_days"] if str(d).isdigit()]
        if "obfuscation_enabled" in data:
            state["obfuscation_enabled"] = bool(data["obfuscation_enabled"])
        if "gsm7_strict_enabled" in data:
            state["gsm7_strict_enabled"] = bool(data["gsm7_strict_enabled"])
        if "skip_duplicates" in data:
            state["skip_duplicates"] = bool(data["skip_duplicates"])
        if "smart_greeting_enabled" in data:
            state["smart_greeting_enabled"] = bool(data["smart_greeting_enabled"])
        if "sim_auto_pause_enabled" in data:
            state["sim_auto_pause_enabled"] = bool(data["sim_auto_pause_enabled"])
        if "sim_fail_threshold" in data:
            try:
                state["sim_fail_threshold"] = max(2, min(50, int(float(data["sim_fail_threshold"]))))
            except (ValueError, TypeError):
                pass
        if "auto_requeue_failed" in data:
            state["auto_requeue_failed"] = bool(data["auto_requeue_failed"])
        if "canary_enabled" in data:
            state["canary_enabled"] = bool(data["canary_enabled"])
        if "canary_auto_pause_shadowban" in data:
            state["canary_auto_pause_shadowban"] = bool(data["canary_auto_pause_shadowban"])
        if "canary_interval_sms" in data:
            try:
                state["canary_interval_sms"] = max(5, min(200, int(float(data["canary_interval_sms"]))))
            except (ValueError, TypeError):
                pass
        if "canary_timeout_sec" in data:
            try:
                state["canary_timeout_sec"] = max(20.0, min(300.0, float(data["canary_timeout_sec"])))
            except (ValueError, TypeError):
                pass
        if "canary_receiver_fallback" in data:
            raw_fb = str(data["canary_receiver_fallback"] or "").strip()
            state["canary_receiver_fallback"] = (normalize_blacklist_phone(raw_fb) or raw_fb) if raw_fb else ""
        if "canary_omit_tag" in data:
            state["canary_omit_tag"] = bool(data["canary_omit_tag"])
        if "canary_auto_reply_enabled" in data:
            state["canary_auto_reply_enabled"] = bool(data["canary_auto_reply_enabled"])

    save_state()
    return {"status": "ok"}


@app.post("/api/leads/append")
async def append_leads(request: Request):
    """
    Dorzuca nowe leady na koniec kolejki w trakcie działania samograja,
    automatycznie odfiltrowując błędne wiersze oraz duplikaty!
    """
    data = await request.json()
    raw_new = data.get("csv", "").strip()
    if not raw_new:
        return {"status": "error", "message": "Wklej wiersze CSV do dodania."}

    new_lines = [l.strip() for l in raw_new.splitlines() if l.strip()]
    added = []
    skipped_dups = 0
    skipped_blacklisted = 0
    skipped_invalid = 0

    with state_lock:
        existing_lines = [l.strip() for l in state.get("csv_queue", "").splitlines() if l.strip()]
        existing_phones = set()
        for el in existing_lines:
            p = parse_csv_line(el)
            if p and p.get("phone"):
                norm_ep = normalize_blacklist_phone(p["phone"]) or p["phone"]
                existing_phones.add(p["phone"])
                existing_phones.add(norm_ep)

        skip_dups = state.get("skip_duplicates", True)

        for line in new_lines:
            # Pomiń nagłówek CSV jeśli występuje
            if line.lower().startswith(("nazwa,", "name,", "firma,", "obiekt,")) and not extract_phone(line):
                continue
            parsed = parse_csv_line(line)
            if not parsed or not parsed.get("phone"):
                skipped_invalid += 1
                continue
            ph = parsed["phone"]
            norm_ph = normalize_blacklist_phone(ph) or ph
            if norm_ph in blacklist_set or ph in blacklist_set:
                skipped_blacklisted += 1
                continue
            if ph in existing_phones or norm_ph in existing_phones or (skip_dups and (ph in sent_numbers_set or norm_ph in sent_numbers_set)):
                skipped_dups += 1
                continue
            existing_phones.add(ph)
            existing_phones.add(norm_ph)
            added.append(line)

        if added:
            all_q = existing_lines + added
            state["csv_queue"] = "\n".join(all_q)
            save_state()

    msg = f"➕ Dorzucono {len(added)} nowych leadów do kolejki"
    parts = []
    if skipped_blacklisted:
        parts.append(f"{skipped_blacklisted} na blackliście")
    if skipped_dups:
        parts.append(f"{skipped_dups} duplikatów")
    if skipped_invalid:
        parts.append(f"{skipped_invalid} bez numeru")
    if parts:
        msg += f" (pominięto: {', '.join(parts)})"
    _log(msg)

    return {
        "status": "ok",
        "added": len(added),
        "skipped_blacklisted": skipped_blacklisted,
        "skipped_duplicates": skipped_dups,
        "skipped_invalid": skipped_invalid,
        "message": msg,
    }


@app.post("/api/sim/toggle")
async def toggle_sim(request: Request):
    """Włącza lub wyłącza wybraną kartę SIM w czasie rzeczywistym."""
    data = await request.json()
    dev_id = int(data.get("device_id", 0))
    slot = int(data.get("slot", 1))
    enabled = data.get("enabled")

    changed_label = None
    new_state = False
    with state_lock:
        for dev in state["devices"]:
            if int(dev["id"]) == dev_id:
                for sim in dev.get("sims", []):
                    if int(sim["slot"]) == slot:
                        sim["enabled"] = bool(enabled) if enabled is not None else not sim.get("enabled", False)
                        new_state = sim["enabled"]
                        changed_label = sim.get("label", f"Tel {dev_id} – SIM {slot}")
                        break

    if changed_label:
        if new_state:
            with state_lock:
                device_timeout_cooldown_until.pop(int(dev_id), None)
                entry = _ensure_sim_health_entry_locked(f"{dev_id}_{slot}")
                entry["consecutive_failures"] = 0
                entry["auto_disabled"] = False
                entry["auto_disabled_at"] = ""
                entry["auto_disabled_reason"] = ""
                entry["last_error"] = ""
                entry["needs_replacement"] = False
                entry["replacement_reason"] = ""
                entry["replacement_marked_at"] = ""
        icon = "🟢 Włączono" if new_state else "⚪ Wyłączono"
        _log(f"{icon} w locie kartę: {changed_label}")
        save_state()
        return {"status": "ok", "enabled": new_state}
    return {"status": "error", "message": "Nie znaleziono karty SIM."}


@app.post("/api/sim/mark-replacement")
async def api_sim_mark_replacement(request: Request):
    """Oznacza kartę SIM jako 'DO WYMIANY' (lub cofa oznaczenie)."""
    data = await request.json()
    dev_id = int(data.get("device_id", 0))
    slot = int(data.get("slot", 1))
    needs_repl = bool(data.get("needs_replacement", True))
    reason = str(data.get("reason") or "").strip()

    sim_key = f"{dev_id}_{slot}"
    sim_label = f"Tel {dev_id} – SIM {slot}"
    found = False

    with state_lock:
        for dev in state.get("devices") or []:
            if int(dev.get("id", -1)) == dev_id:
                for sim in dev.get("sims") or []:
                    if int(sim.get("slot", -1)) == slot:
                        found = True
                        sim_label = sim.get("label", sim_label)
                        if needs_repl:
                            sim["enabled"] = False
                        break
        if not found:
            return {"status": "error", "message": "Nie znaleziono karty SIM."}

        entry = _ensure_sim_health_entry_locked(sim_key)
        if needs_repl:
            entry["needs_replacement"] = True
            entry["replacement_reason"] = reason or "Oznaczono ręcznie do wymiany"
            entry["replacement_marked_at"] = now_pl().strftime("%d.%m %H:%M")
        else:
            entry["needs_replacement"] = False
            entry["replacement_reason"] = ""
            entry["replacement_marked_at"] = ""
        save_state()

    if needs_repl:
        _log(f"🔁 Oznaczono kartę {sim_label} DO WYMIANY ({entry['replacement_reason']}).")
    else:
        _log(f"↩️ Cofnięto oznaczenie wymiany dla karty {sim_label}.")
    return {"status": "ok", "sim_key": sim_key, "needs_replacement": needs_repl}


@app.post("/api/sim/replaced")
async def api_sim_replaced(request: Request):
    """Potwierdza włożenie nowej karty SIM: czyści historię awarii i opcjonalnie uruchamia 1-dniową rozgrzewkę (40 SMS dziś)."""
    data = await request.json()
    dev_id = int(data.get("device_id", 0))
    slot = int(data.get("slot", 1))
    new_phone_raw = str(data.get("new_phone_number") or "").strip()
    enable_now = bool(data.get("enable_now", True))
    start_warmup = bool(data.get("start_warmup", True))

    sim_key = f"{dev_id}_{slot}"
    sim_label = f"Tel {dev_id} – SIM {slot}"
    norm_new = (normalize_blacklist_phone(new_phone_raw) or new_phone_raw) if new_phone_raw else ""

    with state_lock:
        found = False
        for dev in state.get("devices") or []:
            if int(dev.get("id", -1)) == dev_id:
                for sim in dev.get("sims") or []:
                    if int(sim.get("slot", -1)) == slot:
                        found = True
                        sim_label = sim.get("label", sim_label)
                        if enable_now:
                            sim["enabled"] = True
                        break
        if not found:
            return {"status": "error", "message": "Nie znaleziono karty SIM."}

        entry = _ensure_sim_health_entry_locked(sim_key)
        entry["needs_replacement"] = False
        entry["replacement_reason"] = ""
        entry["replacement_marked_at"] = ""
        entry["auto_disabled"] = False
        entry["auto_disabled_at"] = ""
        entry["auto_disabled_reason"] = ""
        entry["consecutive_failures"] = 0
        entry["failed_today"] = 0
        entry["sent_ok_today"] = 0
        entry["last_state"] = ""
        entry["last_error"] = ""
        entry["canary_status"] = ""
        entry["canary_last_error"] = ""
        entry["replaced_count"] = int(entry.get("replaced_count", 0) or 0) + 1
        entry["last_replaced_at"] = now_pl().strftime("%d.%m %H:%M")
        entry["warmup_start_date"] = now_pl().strftime("%Y-%m-%d") if start_warmup else ""

        per_sim = state.setdefault("sent_today_per_sim", {})
        if isinstance(per_sim, dict):
            per_sim[sim_key] = 0

        nums = state.setdefault("sim_phone_numbers", {})
        if isinstance(nums, dict):
            if norm_new:
                nums[sim_key] = norm_new
            else:
                nums.pop(sim_key, None)

        save_state()

    warmup_note = " + start 1-dniowej rozgrzewki (40 SMS dziś)" if start_warmup else ""
    _log(f"✅ Wymieniono kartę {sim_label} (wymiana #{entry['replaced_count']}){warmup_note}.")
    eff_limit, w_day = get_effective_sim_daily_limit(sim_key)
    return {
        "status": "ok",
        "sim_key": sim_key,
        "replaced_count": entry["replaced_count"],
        "warmup_day": w_day,
        "effective_limit": eff_limit,
    }


@app.post("/api/sim/health-check")
async def api_sim_health_check():
    """Ręczne sprawdzenie oczekujących statusów SMS oraz zdrowia wszystkich telefonów z SMS-Gate."""
    pending_res = await asyncio.to_thread(process_pending_deliveries_once)
    dev_health = await asyncio.to_thread(check_all_devices_health)
    _log(
        f"🩺 Kontrola zdrowia kart SIM: sprawdzone={pending_res['checked']}, "
        f"OK={pending_res['confirmed_ok']}, fail={pending_res['confirmed_failed']}, "
        f"urządzeń={len(dev_health)}"
    )
    return {"status": "ok", "pending_check": pending_res, "device_health": dev_health}


@app.post("/api/sim/reset-alert")
async def api_sim_reset_alert(request: Request):
    """Zeruje licznik kolejnych błędów i alert auto-pauzy dla wybranej (lub wszystkich) kart SIM."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    dev_id = data.get("device_id")
    slot = data.get("slot")

    with state_lock:
        if dev_id is not None and slot is not None:
            entry = _ensure_sim_health_entry_locked(f"{int(dev_id)}_{int(slot)}")
            entry["consecutive_failures"] = 0
            entry["auto_disabled"] = False
            entry["auto_disabled_at"] = ""
            entry["auto_disabled_reason"] = ""
            entry["last_error"] = ""
        else:
            for entry in (state.get("sim_health") or {}).values():
                if isinstance(entry, dict):
                    entry["consecutive_failures"] = 0
                    entry["auto_disabled"] = False
                    entry["auto_disabled_at"] = ""
                    entry["auto_disabled_reason"] = ""
                    entry["last_error"] = ""
        save_state()
    return {"status": "ok"}


@app.post("/api/device/save")
async def save_device(request: Request):
    """Dodaje nowy telefon lub aktualizuje istniejący w czasie rzeczywistym."""
    data = await request.json()
    dev_id = data.get("id")
    name = str(data.get("name", "")).strip()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()
    sim1_enabled = bool(data.get("sim1_enabled", True))
    sim2_enabled = bool(data.get("sim2_enabled", False))

    if not username or not password:
        return {"status": "error", "message": "Podaj login i hasło z aplikacji SMS-Gate na telefonie."}

    with state_lock:
        if dev_id is not None and str(dev_id).isdigit():
            dev_id = int(dev_id)
            for dev in state["devices"]:
                if int(dev["id"]) == dev_id:
                    dev["name"] = name or f"Telefon {dev_id}"
                    dev["username"] = username
                    dev["password"] = password
                    dev["sims"] = [
                        {"slot": 1, "enabled": sim1_enabled, "label": f"Tel {dev_id} – SIM 1"},
                        {"slot": 2, "enabled": sim2_enabled, "label": f"Tel {dev_id} – SIM 2"},
                    ]
                    _log(f"📱 Zaktualizowano dane urządzenia: {dev['name']} (ID {dev_id})")
                    save_state()
                    return {"status": "ok", "device": dev}

        existing_ids = [int(d["id"]) for d in state["devices"]] if state["devices"] else [0]
        new_id = max(existing_ids) + 1
        new_dev = {
            "id": new_id,
            "name": name or f"Telefon {new_id}",
            "username": username,
            "password": password,
            "sims": [
                {"slot": 1, "enabled": sim1_enabled, "label": f"Tel {new_id} – SIM 1"},
                {"slot": 2, "enabled": sim2_enabled, "label": f"Tel {new_id} – SIM 2"},
            ],
        }
        state["devices"].append(new_dev)
        _log(f"➕ Dodano nowy telefon w locie: {new_dev['name']} (Login: {username})")
        save_state()
        return {"status": "ok", "device": new_dev}


@app.post("/api/device/delete")
async def delete_device(request: Request):
    """Usuwa telefon z listy urządzeń w czasie rzeczywistym."""
    data = await request.json()
    dev_id = int(data.get("device_id", 0))
    with state_lock:
        before = len(state["devices"])
        state["devices"] = [d for d in state["devices"] if int(d["id"]) != dev_id]
        if len(state["devices"]) < before:
            _log(f"🗑 Usunięto telefon ID {dev_id} z rotacji.")
            save_state()
            return {"status": "ok"}
    return {"status": "error", "message": "Nie znaleziono telefonu."}


@app.post("/api/device/test")
async def test_device_sms(request: Request):
    """Wysyła pojedynczy SMS testowy z wybranego telefonu i slotu SIM."""
    data = await request.json()
    dev_id = int(data.get("device_id", 1))
    slot = int(data.get("slot", 1))
    raw_phone = str(data.get("phone", "")).strip()
    phone = extract_phone(raw_phone)
    if not phone:
        return {"status": "error", "message": "Podaj poprawny 9-cyfrowy numer telefonu do testu."}

    target_sim = None
    with state_lock:
        for dev in state["devices"]:
            if int(dev["id"]) == dev_id:
                target_sim = {
                    "device_id": dev_id,
                    "device_name": dev["name"],
                    "username": dev["username"],
                    "password": dev["password"],
                    "slot": slot,
                    "label": f"Tel {dev_id} – SIM {slot}",
                }
                break

    if not target_sim:
        return {"status": "error", "message": "Nie znaleziono wybranego telefonu."}

    test_text = data.get("text") or f"Test polaczenia SMS Sender PRO ({target_sim['label']}) - godz. {now_pl().strftime('%H:%M:%S')}"
    _log(f"🧪 Wysyłam SMS testowy do {phone} przez {target_sim['label']}...")
    ok, _, detail, msg_id = await asyncio.to_thread(send_sms_request, phone, test_text, target_sim)
    if not ok:
        return {"status": "error", "message": f"Błąd wysyłki testowej: {detail}"}

    if msg_id:
        last_st = "Pending"
        for _ in range(10):
            await asyncio.sleep(1.5)
            try:
                r_chk = await asyncio.to_thread(
                    requests.get,
                    f"{API_URL}/{msg_id}",
                    auth=HTTPBasicAuth(target_sim["username"], target_sim["password"]),
                    timeout=6,
                )
                if r_chk.status_code != 200:
                    continue
                mdata = r_chk.json()
                last_st = str(mdata.get("state") or last_st)
                if last_st in ("Sent", "Delivered"):
                    with state_lock:
                        entry = _ensure_sim_health_entry_locked(f"{dev_id}_{slot}")
                        entry["consecutive_failures"] = 0
                        entry["last_state"] = last_st
                        entry["last_error"] = ""
                        entry["last_checked_at"] = time.time()
                        save_state()
                    _log(f"✅ SMS testowy na {phone} ({target_sim['label']}) potwierdzony przez telefon ({last_st})!")
                    return {
                        "status": "ok",
                        "delivery_state": last_st,
                        "message": f"✅ Telefon potwierdził wysyłkę SMS testowego z {target_sim['label']} na {phone} ({last_st})!",
                    }
                if last_st == "Failed":
                    err_txt = _extract_smsgate_error(mdata) or "Failed"
                    with state_lock:
                        entry = _ensure_sim_health_entry_locked(f"{dev_id}_{slot}")
                        entry["last_state"] = "Failed"
                        entry["last_error"] = err_txt
                        entry["last_checked_at"] = time.time()
                        save_state()
                    _log(f"❌ SMS testowy z {target_sim['label']} ODRZUCONY przez telefon: {err_txt}")
                    return {
                        "status": "error",
                        "delivery_state": "Failed",
                        "message": f"❌ Telefon ODRZUCIŁ SMS testowy z {target_sim['label']}: {err_txt}",
                    }
            except Exception:
                continue
        _log(f"⏳ SMS testowy z {target_sim['label']} przekazany ({last_st}), brak końcowego raportu po 15s.")
        return {
            "status": "ok",
            "delivery_state": last_st,
            "message": f"⏳ Bramka przyjęła SMS ({last_st}), ale telefon jeszcze nie potwierdził wysłania po 15s.",
        }

    _log(f"✅ SMS testowy na {phone} ({target_sim['label']}) wysłany pomyślnie!")
    return {"status": "ok", "message": f"Wysłano SMS testowy z {target_sim['label']} na {phone}!"}


@app.post("/api/start")
async def start_autopilot():
    ensure_worker_running()
    with state_lock:
        active_sims, _ = get_interleaved_sims(state["devices"], check_daily_limit=False)
        if not active_sims:
            return {"status": "error", "message": "Włącz co najmniej jedną kartę SIM przed uruchomieniem samograja."}
        state["status"] = "RUNNING"
        save_state()
    _log("▶ SAMOGRAJ WŁĄCZONY (tryb pracy ciągłej 7 dni w tygodniu).")
    return {"status": "ok"}


@app.post("/api/pause")
async def pause_autopilot():
    with state_lock:
        state["status"] = "PAUSED"
        state["worker_phase"] = "PAUSED"
        state["worker_phase_detail"] = "Wstrzymano ręcznie (PAUZA)"
        state["next_send_at"] = 0.0
        save_state()
    _log("⏸ Samograj wstrzymany (PAUZA).")
    return {"status": "ok"}


@app.post("/api/skip_wait")
async def skip_current_wait():
    """Natychmiast przerywa odliczanie między SMS-ami i wysyła kolejną wiadomość."""
    skip_wait_event.set()
    return {"status": "ok"}


@app.post("/api/reset_daily_counters")
async def reset_daily_counters():
    with state_lock:
        state["sent_today_total"] = 0
        state["sent_today_per_sim"] = {}
        state["failed_today"] = 0
        state["requeued_today"] = 0
        state["requeued_phones_today"] = {}
        for entry in (state.get("sim_health") or {}).values():
            if isinstance(entry, dict):
                entry["sent_ok_today"] = 0
                entry["failed_today"] = 0
        save_state()
    _log("🔄 Zresetowano dzisiejsze liczniki wysłanych SMS-ów dla wszystkich kart SIM.")
    return {"status": "ok"}


@app.post("/api/clear_queue")
async def clear_queue():
    with state_lock:
        state["csv_queue"] = ""
        save_state()
    _log("🗑 Wyczyszczono kolejkę oczekujących leadów.")
    return {"status": "ok"}


@app.post("/api/clear_sent_history")
async def clear_sent_history():
    global sent_numbers_set
    with state_lock:
        sent_numbers_set.clear()
        save_sent_numbers()
    _log("🗑 Wyczyszczono bazę historii wysłanych numerów (ochrona przed duplikatami zresetowana).")
    return {"status": "ok"}


@app.post("/api/restore_default_templates")
async def restore_default_templates(request: Request):
    data = await request.json()
    day_key = str(data.get("day", "all"))
    with state_lock:
        if day_key == "all":
            state["daily_templates"] = DEFAULT_DAILY_TEMPLATES.copy()
            state["templates_version"] = TEMPLATES_VERSION
            _log("🔄 Przywrócono domyślne szablony SMS dla wszystkich 7 dni tygodnia.")
        elif day_key in DEFAULT_DAILY_TEMPLATES:
            state["daily_templates"][day_key] = DEFAULT_DAILY_TEMPLATES[day_key]
            state["templates_version"] = TEMPLATES_VERSION
            _log(f"🔄 Przywrócono domyślne szablony SMS na {DAY_NAMES_PL.get(int(day_key), 'wybrany dzień')}.")
        save_state()
    return {"status": "ok", "daily_templates": state["daily_templates"]}


@app.post("/api/test_spintax")
async def test_spintax(request: Request):
    data = await request.json()
    day_key = str(data.get("day", now_pl().weekday()))
    template_raw = data.get("template")
    if template_raw is None:
        template_raw = state.get("daily_templates", {}).get(day_key, DEFAULT_DAILY_TEMPLATES.get(day_key, ""))

    templates_list = [t.strip() for t in str(template_raw).split("---") if t.strip()]
    if not templates_list:
        return {"status": "error", "message": "Brak szablonów SMS w tym dniu."}

    tpl = random.choice(templates_list)
    test_dt = now_pl()
    if "hour" in data and str(data["hour"]).isdigit():
        try:
            test_dt = test_dt.replace(hour=int(data["hour"]), minute=int(data.get("minute", 0)))
        except ValueError:
            pass

    tod = get_time_of_day_context(test_dt)
    clean_name = _clean_lead_name_for_sms(str(data.get("name", "Willa Panorama")))
    sample_context = {
        "name": clean_name,
        "city": data.get("city", "Zakopane"),
        "dt": test_dt,
        "smart_greeting": bool(data.get("smart_greeting", state.get("smart_greeting_enabled", True))),
    }
    spun = resolve_spintax(tpl, sample_context)
    strict_gsm7 = bool(state.get("gsm7_strict_enabled", True))
    if state.get("obfuscation_enabled", True):
        obfuscated = apply_obfuscation(spun, strict_gsm7=strict_gsm7)
    else:
        obfuscated = sanitize_gsm7(spun) if strict_gsm7 else spun
    seg_info = count_sms_segments(obfuscated)
    return {
        "status": "ok",
        "variants_count": len(templates_list),
        "raw_template": tpl,
        "spun": spun,
        "final": obfuscated,
        "char_count": seg_info["chars"],
        "encoding": seg_info["encoding"],
        "segments": seg_info["segments"],
        "max_single": seg_info["max_single"],
        "simulated_time": test_dt.strftime("%H:%M"),
        "is_evening": tod["is_evening"],
        "pora_dnia": tod["pora_dnia"],
    }


# ──────────────────────────────────────────────
# BLACKLISTA NUMERÓW ZAKAZANYCH (TRWAŁA OCHRONA)
# ──────────────────────────────────────────────
@app.get("/api/blacklist")
async def api_get_blacklist():
    with state_lock:
        nums = sorted(blacklist_set)
        items = [
            blacklist_meta.get(
                p,
                {"phone": p, "reason": "Blacklista", "source": "manual", "last_message": "", "added_at": ""},
            )
            for p in reversed(nums)
        ]
    return {
        "status": "ok",
        "count": len(nums),
        "phones": nums,
        "items": items,
    }


@app.post("/api/blacklist/add")
async def api_blacklist_add(request: Request):
    data = await request.json()
    reason = str(data.get("reason") or "Dodano do blacklisty").strip()
    source = str(data.get("source") or "manual").strip()
    entries = []
    if isinstance(data.get("items"), list):
        entries.extend(data["items"])
    if isinstance(data.get("phones"), list):
        entries.extend(data["phones"])
    if data.get("phone"):
        entries.append(str(data["phone"]))
    if data.get("phones_text"):
        entries.extend(re.split(r"[\s,;]+", str(data["phones_text"])))

    res = add_phones_to_blacklist(entries, reason=reason, source=source, sync_queue=True)
    return {"status": "ok", **res}


@app.post("/api/blacklist/remove")
async def api_blacklist_remove(request: Request):
    data = await request.json()
    raw_phone = str(data.get("phone") or "").strip()
    removed, norm = remove_phone_from_blacklist(raw_phone)
    return {"status": "ok", "removed": removed, "phone": norm}


@app.post("/api/blacklist/sync")
async def api_blacklist_sync():
    res = await asyncio.to_thread(sync_blacklist_from_kombajn, 6.0)
    return {"status": "ok", **res}


# ──────────────────────────────────────────────
# API SPRAWDZARKI MIĘDZY TELEFONAMI (CANARY) I NUMERÓW SIM
# ──────────────────────────────────────────────
@app.post("/api/sim/phone-number")
async def api_save_sim_phone_number(request: Request):
    data = await request.json()
    if "canary_receiver_fallback" in data:
        raw_fb = str(data.get("canary_receiver_fallback") or "").strip()
        norm_fb = (normalize_blacklist_phone(raw_fb) or raw_fb) if raw_fb else ""
        with state_lock:
            state["canary_receiver_fallback"] = norm_fb
            save_state()
        return {"status": "ok", "canary_receiver_fallback": norm_fb}

    dev_id = int(data.get("device_id", 0))
    slot = int(data.get("slot", 1))
    raw_ph = str(data.get("phone_number") or "").strip()
    norm_ph = (normalize_blacklist_phone(raw_ph) or raw_ph) if raw_ph else ""
    s_key = f"{dev_id}_{slot}"
    with state_lock:
        nums = state.setdefault("sim_phone_numbers", {})
        if norm_ph:
            nums[s_key] = norm_ph
        else:
            nums.pop(s_key, None)
        save_state()
    return {"status": "ok", "sim_key": s_key, "phone_number": norm_ph}


@app.post("/api/canary/inbound")
async def api_canary_inbound(request: Request):
    data = await request.json()
    res = handle_canary_inbound(
        from_phone=str(data.get("from_phone") or ""),
        to_device_id=data.get("to_device_id", 0),
        to_sim=data.get("to_sim", 1),
        text=str(data.get("text") or ""),
        secret=str(data.get("secret") or ""),
        msg_id=str(data.get("msg_id") or ""),
        bridge_version=str(data.get("bridge_version") or ""),
    )
    return res


@app.get("/api/canary/status")
async def api_canary_status(request: Request):
    bridge_q = str(request.query_params.get("bridge") or "").strip()
    changed = False
    with state_lock:
        if bridge_q and state.get("canary_bridge_version") != bridge_q:
            state["canary_bridge_version"] = bridge_q
            changed = True
        payload = {
            "status": "ok",
            "canary_enabled": state.get("canary_enabled", True),
            "canary_interval_sms": state.get("canary_interval_sms", CANARY_DEFAULT_INTERVAL_SMS),
            "canary_timeout_sec": state.get("canary_timeout_sec", CANARY_DEFAULT_TIMEOUT_SEC),
            "canary_auto_pause_shadowban": state.get("canary_auto_pause_shadowban", True),
            "canary_receiver_fallback": state.get("canary_receiver_fallback", ""),
            "canary_bridge_version": state.get("canary_bridge_version", ""),
            "canary_tagless_active": _canary_bridge_supports_tagless(),
            "canary_auto_reply_enabled": state.get("canary_auto_reply_enabled", True),
            "sim_phone_numbers": state.get("sim_phone_numbers", {}),
            "sim_smsgate_hints": state.get("sim_smsgate_hints", {}),
            "sim_health": state.get("sim_health", {}),
            "pending_canaries": state.get("pending_canaries", []),
            "canary_history": list(reversed((state.get("canary_history") or [])[-30:])),
        }
    if changed:
        save_state()
    return payload


@app.post("/api/canary/run")
async def api_canary_run(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    mode = str(data.get("mode") or "single").strip().lower()
    target_phone = str(data.get("target_phone") or "").strip()

    if mode == "audit_all":
        include_disabled = bool(data.get("include_disabled", False))
        with state_lock:
            sims_to_test: list[tuple[int, int]] = []
            for dev in state.get("devices") or []:
                did = int(dev.get("id", 0))
                dh = (state.get("device_health") or {}).get(str(did)) or {}
                if dh.get("checked_at") and dh.get("online") is False:
                    continue
                for sim in dev.get("sims") or []:
                    if sim.get("enabled") or include_disabled:
                        sims_to_test.append((did, int(sim.get("slot", 1))))

        started: list[dict] = []
        deferred: list[tuple[int, int]] = []
        errors: list[str] = []

        def _run_batch():
            nonlocal deferred
            for did, slot in sims_to_test:
                rec = pick_canary_receiver(did) if not target_phone else {"phone": target_phone}
                if not rec or not rec.get("phone"):
                    deferred.append((did, slot))
                    continue
                res = send_canary_for_sim(did, slot, target_phone=target_phone)
                if res.get("status") == "ok":
                    started.append(res["canary"])
                else:
                    errors.append(res.get("message") or f"Tel {did} SIM {slot}")
                time.sleep(1.5)

            if deferred:
                def _phase2_deferred():
                    deadline = time.time() + 35.0
                    pending_def = list(deferred)
                    while pending_def and time.time() < deadline and not stop_event.is_set():
                        time.sleep(3.0)
                        next_pending: list[tuple[int, int]] = []
                        for d_id, sl in pending_def:
                            rec = pick_canary_receiver(d_id)
                            if rec and rec.get("phone"):
                                send_canary_for_sim(d_id, sl)
                                time.sleep(1.5)
                            else:
                                next_pending.append((d_id, sl))
                        pending_def = next_pending

                threading.Thread(target=_phase2_deferred, daemon=True).start()

        await asyncio.to_thread(_run_batch)
        return {
            "status": "ok" if (started or deferred) else "error",
            "started_count": len(started),
            "deferred_count": len(deferred),
            "errors": errors,
            "message": f"Uruchomiono kanarka dla {len(started)} kart SIM" + (f" ({len(deferred)} oczekuje na wykrycie numeru zwrotnego)" if deferred else ""),
        }

    dev_id = int(data.get("device_id", 1))
    slot = int(data.get("slot", 1))
    res = await asyncio.to_thread(send_canary_for_sim, dev_id, slot, target_phone)
    return res


# ──────────────────────────────────────────────
# API MODUŁU WHATSAPP (EVOLUTION API + CHATWOOT)
# ──────────────────────────────────────────────
@app.get("/api/whatsapp/status")
async def api_whatsapp_status():
    instances = await asyncio.to_thread(evo_fetch_instances) if EVOLUTION_API_URL else []
    with state_lock:
        return {
            "status": "ok",
            "wa_configured": bool(EVOLUTION_API_URL),
            "evolution_url": EVOLUTION_API_URL,
            "wa_status": state.get("wa_status", "PAUSED"),
            "wa_worker_phase": state.get("wa_worker_phase", "PAUSED"),
            "wa_worker_phase_detail": state.get("wa_worker_phase_detail", ""),
            "wa_instances": state.get("wa_instances", ["tel1", "tel2", "tel3", "tel4"]),
            "wa_daily_limit_per_instance": state.get("wa_daily_limit_per_instance", 20),
            "wa_interval_min": state.get("wa_interval_min", 120.0),
            "wa_interval_max": state.get("wa_interval_max", 300.0),
            "wa_sent_today_total": state.get("wa_sent_today_total", 0),
            "wa_sent_today_per_instance": state.get("wa_sent_today_per_instance", {}),
            "wa_queue_count": len([l for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]),
            "wa_queue": state.get("wa_queue", ""),
            "wa_logs": state.get("wa_logs", []),
            "live_instances": instances,
        }


@app.get("/api/whatsapp/qr/{instance_name}")
async def api_whatsapp_qr(instance_name: str):
    if not EVOLUTION_API_URL:
        return {"status": "error", "message": "Evolution API URL nie jest skonfigurowany."}
    try:
        r = await asyncio.to_thread(
            requests.get,
            f"{EVOLUTION_API_URL}/instance/connect/{instance_name}",
            headers=_evo_headers(),
            timeout=15,
        )
        if r.status_code not in (200, 201):
            return {"status": "error", "message": f"Evolution API HTTP {r.status_code}: {r.text[:150]}"}
        body = r.json() if r.text else {}
        b64 = str(body.get("base64") or "")
        if b64 and not b64.startswith("data:image"):
            b64 = f"data:image/png;base64,{b64}"
        return {
            "status": "ok",
            "instance": instance_name,
            "base64": b64,
            "code": body.get("code") or "",
            "pairingCode": body.get("pairingCode") or "",
            "raw": body,
        }
    except Exception as exc:
        return {"status": "error", "message": f"Błąd pobierania QR: {exc}"}


@app.post("/api/whatsapp/config")
async def api_whatsapp_config(request: Request):
    data = await request.json()
    with state_lock:
        if "wa_queue" in data:
            raw_q = str(data["wa_queue"] or "")
            q_lines = [l for l in raw_q.splitlines() if l.strip()]
            kept_q, _ = _filter_queue_lines_against_blacklist(q_lines)
            state["wa_queue"] = "\n".join(kept_q)
        if "wa_daily_limit_per_instance" in data:
            try:
                state["wa_daily_limit_per_instance"] = max(0, int(float(data["wa_daily_limit_per_instance"])))
            except (ValueError, TypeError):
                pass
        if "wa_interval_min" in data:
            try:
                state["wa_interval_min"] = max(15.0, float(data["wa_interval_min"]))
            except (ValueError, TypeError):
                pass
        if "wa_interval_max" in data:
            try:
                state["wa_interval_max"] = max(state.get("wa_interval_min", 120.0), float(data["wa_interval_max"]))
            except (ValueError, TypeError):
                pass
        save_state()
    return {"status": "ok"}


@app.post("/api/whatsapp/queue/append")
async def api_whatsapp_queue_append(request: Request):
    data = await request.json()
    raw_new = str(data.get("csv") or "").strip()
    if not raw_new:
        return {"status": "error", "message": "Wklej wiersze CSV lub numery."}
    added = []
    with state_lock:
        existing = [l.strip() for l in str(state.get("wa_queue") or "").splitlines() if l.strip()]
        seen_nums = set(state.get("wa_sent_numbers") or [])
        for el in existing:
            p = parse_csv_line(el)
            if p and p.get("phone"):
                seen_nums.add(normalize_blacklist_phone(p["phone"]) or p["phone"])
        for line in raw_new.splitlines():
            s = line.strip()
            if not s:
                continue
            p = parse_csv_line(s)
            if not p or not p.get("phone"):
                continue
            norm = normalize_blacklist_phone(p["phone"]) or p["phone"]
            if norm in blacklist_set or norm in seen_nums:
                continue
            seen_nums.add(norm)
            added.append(s)
        if added:
            state["wa_queue"] = "\n".join(existing + added)
            save_state()
    _wa_log(f"➕ Dodano {len(added)} leadów do kolejki WhatsApp.")
    return {"status": "ok", "added": len(added), "message": f"Dodano {len(added)} leadów do kolejki WhatsApp."}


@app.post("/api/whatsapp/check-number")
async def api_whatsapp_check_number(request: Request):
    data = await request.json()
    inst = str(data.get("instance") or "tel1")
    phone = str(data.get("phone") or "").strip()
    exists, info = await asyncio.to_thread(evo_check_number_exists, inst, phone)
    return {"status": "ok", "exists": exists, "info": info}


@app.post("/api/whatsapp/test")
async def api_whatsapp_test(request: Request):
    data = await request.json()
    inst = str(data.get("instance") or "tel1")
    phone = str(data.get("phone") or "").strip()
    text = str(data.get("text") or "Test polaczenia WhatsApp -> Chatwoot (BroSystems)").strip()
    ok, detail = await asyncio.to_thread(evo_send_text, inst, phone, text, 1500)
    if ok:
        _wa_log(f"🧪 Wysłano test WhatsApp z {inst} na {phone}")
        return {"status": "ok", "message": f"✅ Wysłano test WhatsApp z {inst} na {phone}!"}
    return {"status": "error", "message": f"❌ Błąd WhatsApp ({inst}): {detail}"}


@app.post("/api/whatsapp/start")
async def api_whatsapp_start():
    with state_lock:
        state["wa_status"] = "RUNNING"
        state["wa_worker_phase"] = "RUNNING"
        state["wa_worker_phase_detail"] = "Aktywny – sprawdza kolejkę i połączone telefony"
        save_state()
    _wa_log("▶ Moduł WhatsApp WŁĄCZONY.")
    return {"status": "ok"}


@app.post("/api/whatsapp/pause")
async def api_whatsapp_pause():
    with state_lock:
        state["wa_status"] = "PAUSED"
        state["wa_worker_phase"] = "PAUSED"
        state["wa_worker_phase_detail"] = "Wstrzymano ręcznie (PAUZA)"
        state["wa_next_send_at"] = 0.0
        save_state()
    _wa_log("⏸ Moduł WhatsApp wstrzymany (PAUZA).")
    return {"status": "ok"}