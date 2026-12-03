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
DELIVERY_TIMEOUT_SEC = 300.0
DEVICE_HEALTH_INTERVAL_SEC = 180.0
MAX_REQUEUE_PER_PHONE = 2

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
TEMPLATES_VERSION = 7

DEFAULT_DAILY_TEMPLATES = {
    # 0 = PONIEDZIAŁEK
    "0": """{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony | Z tej strony Krzysztof}. {Czy myśleliście u siebie o | Czy jest u Państwa temat} własnego kalendarza rezerwacji na telefon z płatnością BLIK, żeby {nie oddawać kilkunastu procent portalom | uniezależnić się od prowizji pośredników | nie tracić prowizji na Booking}? Mam gotowe demo takiego kalendarza dopasowane pod Wasz obiekt – podesłać {krótki podgląd na 2 minuty | link do rzucenia okiem | podgląd bez żadnych zobowiązań}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Czy myśleliście o tym, żeby {goście sami sprawdzali grafik i płacili zadatki z telefonu | turyści mogli rezerwować wolne terminy online 24/7 | zautomatyzować rezerwacje i zadatki BLIKiem} zamiast ciągle {odbierać telefony o wolne pokoje | odpisywać na wiadomości czy wolne | wisieć na telefonie}? Mam gotowe demo takiego modułu rezerwacji przygotowane pod Wasz obiekt – podesłać {do rzucenia okiem | krótki podgląd | link do wglądu}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Dopytam wprost: {planujecie u siebie wdrożyć bezpośrednie rezerwacje z telefonu | myślicie o uruchomieniu własnego kalendarza online | jest u Państwa w planach kalendarz z BLIKiem}, czy {zostajecie tylko przy telefonach i portalach | wolicie tradycyjny kontakt | na razie zostaje tak jak jest}? Złożyłem gotowe demo takiego systemu pod Waszą ofertę – podesłać {krótki podgląd | link do wglądu | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Z tej strony Krzysztof}. {Turyści coraz częściej chcą od razu kliknąć termin i zapłacić zadatek BLIKiem | Klienci wolą zarezerwować pobyt w 30 sekund z telefonu niż dzwonić | Większość gości woli szybką rezerwację online na smartfonie}. Czy myśleliście o takim rozwiązaniu bez pośredników? Przygotowałem gotowe demo kalendarza na telefon pod Wasz profil – podesłać {do wglądu | krótki link | podgląd na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Czy myśleliście o kalendarzu na smartfon, który {sam przyjmuje zadatki BLIKiem i pilnuje grafiku | zdejmuje z głowy ręczne podawanie numeru konta i sprawdzanie kajetu | pozwala gościom rezerwować 24/7 bez prowizji portali}? Mam gotowe demo pokazujące jak to działa pod Waszym obiektem – podesłać {krótki podgląd | link do sprawdzenia | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Krótka sprawa: czy myśleliście o bezpośrednich rezerwacjach na telefonie z BLIKiem, bez oddawania prowizji portalom? Mam gotowe demo wizualne takiego kalendarza przygotowane pod Wasz obiekt – podesłać {podgląd na 2 minuty | krótki link | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Z tej strony Krzysztof | Tu Krzysztof}. Czy jest u Państwa temat wdrożenia własnego kalendarza rezerwacji z BLIKiem na telefon? Złożyłem gotowe demo takiego modułu pod Wasz profil – podesłać {krótki podgląd bez żadnych zobowiązań | link do wglądu | do rzucenia okiem na 2 minuty}?""",

    # 1 = WTOREK
    "1": """{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Czy myśleliście o tym, żeby {goście sami sprawdzali grafik i płacili zadatki z telefonu | turyści mogli rezerwować wolne terminy online 24/7 | zautomatyzować rezerwacje i zadatki BLIKiem} zamiast ciągle {odbierać telefony o wolne pokoje | odpisywać na wiadomości czy wolne | wisieć na telefonie}? Mam gotowe demo takiego modułu rezerwacji przygotowane pod Wasz obiekt – podesłać {do rzucenia okiem | krótki podgląd | link do wglądu}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Dopytam wprost: {planujecie u siebie wdrożyć bezpośrednie rezerwacje z telefonu | myślicie o uruchomieniu własnego kalendarza online | jest u Państwa w planach kalendarz z BLIKiem}, czy {zostajecie tylko przy telefonach i portalach | wolicie tradycyjny kontakt | na razie zostaje tak jak jest}? Złożyłem gotowe demo takiego systemu pod Waszą ofertę – podesłać {krótki podgląd | link do wglądu | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Z tej strony Krzysztof}. {Turyści coraz częściej chcą od razu kliknąć termin i zapłacić zadatek BLIKiem | Klienci wolą zarezerwować pobyt w 30 sekund z telefonu niż dzwonić | Większość gości woli szybką rezerwację online na smartfonie}. Czy myśleliście o takim rozwiązaniu bez pośredników? Przygotowałem gotowe demo kalendarza na telefon pod Wasz profil – podesłać {do wglądu | krótki link | podgląd na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Czy myśleliście o kalendarzu na smartfon, który {sam przyjmuje zadatki BLIKiem i pilnuje grafiku | zdejmuje z głowy ręczne podawanie numeru konta i sprawdzanie kajetu | pozwala gościom rezerwować 24/7 bez prowizji portali}? Mam gotowe demo pokazujące jak to działa pod Waszym obiektem – podesłać {krótki podgląd | link do sprawdzenia | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Krótka sprawa: czy myśleliście o bezpośrednich rezerwacjach na telefonie z BLIKiem, bez oddawania prowizji portalom? Mam gotowe demo wizualne takiego kalendarza przygotowane pod Wasz obiekt – podesłać {podgląd na 2 minuty | krótki link | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Z tej strony Krzysztof | Tu Krzysztof}. Czy jest u Państwa temat wdrożenia własnego kalendarza rezerwacji z BLIKiem na telefon? Złożyłem gotowe demo takiego modułu pod Wasz profil – podesłać {krótki podgląd bez żadnych zobowiązań | link do wglądu | do rzucenia okiem na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony | Z tej strony Krzysztof}. {Czy myśleliście u siebie o | Czy jest u Państwa temat} własnego kalendarza rezerwacji na telefon z płatnością BLIK, żeby {nie oddawać kilkunastu procent portalom | uniezależnić się od prowizji pośredników | nie tracić prowizji na Booking}? Mam gotowe demo takiego kalendarza dopasowane pod Wasz obiekt – podesłać {krótki podgląd na 2 minuty | link do rzucenia okiem | podgląd bez żadnych zobowiązań}?""",

    # 2 = ŚRODA
    "2": """{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Dopytam wprost: {planujecie u siebie wdrożyć bezpośrednie rezerwacje z telefonu | myślicie o uruchomieniu własnego kalendarza online | jest u Państwa w planach kalendarz z BLIKiem}, czy {zostajecie tylko przy telefonach i portalach | wolicie tradycyjny kontakt | na razie zostaje tak jak jest}? Złożyłem gotowe demo takiego systemu pod Waszą ofertę – podesłać {krótki podgląd | link do wglądu | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Z tej strony Krzysztof}. {Turyści coraz częściej chcą od razu kliknąć termin i zapłacić zadatek BLIKiem | Klienci wolą zarezerwować pobyt w 30 sekund z telefonu niż dzwonić | Większość gości woli szybką rezerwację online na smartfonie}. Czy myśleliście o takim rozwiązaniu bez pośredników? Przygotowałem gotowe demo kalendarza na telefon pod Wasz profil – podesłać {do wglądu | krótki link | podgląd na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Czy myśleliście o kalendarzu na smartfon, który {sam przyjmuje zadatki BLIKiem i pilnuje grafiku | zdejmuje z głowy ręczne podawanie numeru konta i sprawdzanie kajetu | pozwala gościom rezerwować 24/7 bez prowizji portali}? Mam gotowe demo pokazujące jak to działa pod Waszym obiektem – podesłać {krótki podgląd | link do sprawdzenia | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Krótka sprawa: czy myśleliście o bezpośrednich rezerwacjach na telefonie z BLIKiem, bez oddawania prowizji portalom? Mam gotowe demo wizualne takiego kalendarza przygotowane pod Wasz obiekt – podesłać {podgląd na 2 minuty | krótki link | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Z tej strony Krzysztof | Tu Krzysztof}. Czy jest u Państwa temat wdrożenia własnego kalendarza rezerwacji z BLIKiem na telefon? Złożyłem gotowe demo takiego modułu pod Wasz profil – podesłać {krótki podgląd bez żadnych zobowiązań | link do wglądu | do rzucenia okiem na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony | Z tej strony Krzysztof}. {Czy myśleliście u siebie o | Czy jest u Państwa temat} własnego kalendarza rezerwacji na telefon z płatnością BLIK, żeby {nie oddawać kilkunastu procent portalom | uniezależnić się od prowizji pośredników | nie tracić prowizji na Booking}? Mam gotowe demo takiego kalendarza dopasowane pod Wasz obiekt – podesłać {krótki podgląd na 2 minuty | link do rzucenia okiem | podgląd bez żadnych zobowiązań}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Czy myśleliście o tym, żeby {goście sami sprawdzali grafik i płacili zadatki z telefonu | turyści mogli rezerwować wolne terminy online 24/7 | zautomatyzować rezerwacje i zadatki BLIKiem} zamiast ciągle {odbierać telefony o wolne pokoje | odpisywać na wiadomości czy wolne | wisieć na telefonie}? Mam gotowe demo takiego modułu rezerwacji przygotowane pod Wasz obiekt – podesłać {do rzucenia okiem | krótki podgląd | link do wglądu}?""",

    # 3 = CZWARTEK
    "3": """{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Z tej strony Krzysztof}. {Turyści coraz częściej chcą od razu kliknąć termin i zapłacić zadatek BLIKiem | Klienci wolą zarezerwować pobyt w 30 sekund z telefonu niż dzwonić | Większość gości woli szybką rezerwację online na smartfonie}. Czy myśleliście o takim rozwiązaniu bez pośredników? Przygotowałem gotowe demo kalendarza na telefon pod Wasz profil – podesłać {do wglądu | krótki link | podgląd na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Czy myśleliście o kalendarzu na smartfon, który {sam przyjmuje zadatki BLIKiem i pilnuje grafiku | zdejmuje z głowy ręczne podawanie numeru konta i sprawdzanie kajetu | pozwala gościom rezerwować 24/7 bez prowizji portali}? Mam gotowe demo pokazujące jak to działa pod Waszym obiektem – podesłać {krótki podgląd | link do sprawdzenia | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Krótka sprawa: czy myśleliście o bezpośrednich rezerwacjach na telefonie z BLIKiem, bez oddawania prowizji portalom? Mam gotowe demo wizualne takiego kalendarza przygotowane pod Wasz obiekt – podesłać {podgląd na 2 minuty | krótki link | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Z tej strony Krzysztof | Tu Krzysztof}. Czy jest u Państwa temat wdrożenia własnego kalendarza rezerwacji z BLIKiem na telefon? Złożyłem gotowe demo takiego modułu pod Wasz profil – podesłać {krótki podgląd bez żadnych zobowiązań | link do wglądu | do rzucenia okiem na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony | Z tej strony Krzysztof}. {Czy myśleliście u siebie o | Czy jest u Państwa temat} własnego kalendarza rezerwacji na telefon z płatnością BLIK, żeby {nie oddawać kilkunastu procent portalom | uniezależnić się od prowizji pośredników | nie tracić prowizji na Booking}? Mam gotowe demo takiego kalendarza dopasowane pod Wasz obiekt – podesłać {krótki podgląd na 2 minuty | link do rzucenia okiem | podgląd bez żadnych zobowiązań}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Czy myśleliście o tym, żeby {goście sami sprawdzali grafik i płacili zadatki z telefonu | turyści mogli rezerwować wolne terminy online 24/7 | zautomatyzować rezerwacje i zadatki BLIKiem} zamiast ciągle {odbierać telefony o wolne pokoje | odpisywać na wiadomości czy wolne | wisieć na telefonie}? Mam gotowe demo takiego modułu rezerwacji przygotowane pod Wasz obiekt – podesłać {do rzucenia okiem | krótki podgląd | link do wglądu}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Dopytam wprost: {planujecie u siebie wdrożyć bezpośrednie rezerwacje z telefonu | myślicie o uruchomieniu własnego kalendarza online | jest u Państwa w planach kalendarz z BLIKiem}, czy {zostajecie tylko przy telefonach i portalach | wolicie tradycyjny kontakt | na razie zostaje tak jak jest}? Złożyłem gotowe demo takiego systemu pod Waszą ofertę – podesłać {krótki podgląd | link do wglądu | do rzucenia okiem}?""",

    # 4 = PIĄTEK
    "4": """{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Czy myśleliście o kalendarzu na smartfon, który {sam przyjmuje zadatki BLIKiem i pilnuje grafiku | zdejmuje z głowy ręczne podawanie numeru konta i sprawdzanie kajetu | pozwala gościom rezerwować 24/7 bez prowizji portali}? Mam gotowe demo pokazujące jak to działa pod Waszym obiektem – podesłać {krótki podgląd | link do sprawdzenia | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Krótka sprawa: czy myśleliście o bezpośrednich rezerwacjach na telefonie z BLIKiem, bez oddawania prowizji portalom? Mam gotowe demo wizualne takiego kalendarza przygotowane pod Wasz obiekt – podesłać {podgląd na 2 minuty | krótki link | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Z tej strony Krzysztof | Tu Krzysztof}. Czy jest u Państwa temat wdrożenia własnego kalendarza rezerwacji z BLIKiem na telefon? Złożyłem gotowe demo takiego modułu pod Wasz profil – podesłać {krótki podgląd bez żadnych zobowiązań | link do wglądu | do rzucenia okiem na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony | Z tej strony Krzysztof}. {Czy myśleliście u siebie o | Czy jest u Państwa temat} własnego kalendarza rezerwacji na telefon z płatnością BLIK, żeby {nie oddawać kilkunastu procent portalom | uniezależnić się od prowizji pośredników | nie tracić prowizji na Booking}? Mam gotowe demo takiego kalendarza dopasowane pod Wasz obiekt – podesłać {krótki podgląd na 2 minuty | link do rzucenia okiem | podgląd bez żadnych zobowiązań}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Czy myśleliście o tym, żeby {goście sami sprawdzali grafik i płacili zadatki z telefonu | turyści mogli rezerwować wolne terminy online 24/7 | zautomatyzować rezerwacje i zadatki BLIKiem} zamiast ciągle {odbierać telefony o wolne pokoje | odpisywać na wiadomości czy wolne | wisieć na telefonie}? Mam gotowe demo takiego modułu rezerwacji przygotowane pod Wasz obiekt – podesłać {do rzucenia okiem | krótki podgląd | link do wglądu}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Dopytam wprost: {planujecie u siebie wdrożyć bezpośrednie rezerwacje z telefonu | myślicie o uruchomieniu własnego kalendarza online | jest u Państwa w planach kalendarz z BLIKiem}, czy {zostajecie tylko przy telefonach i portalach | wolicie tradycyjny kontakt | na razie zostaje tak jak jest}? Złożyłem gotowe demo takiego systemu pod Waszą ofertę – podesłać {krótki podgląd | link do wglądu | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Z tej strony Krzysztof}. {Turyści coraz częściej chcą od razu kliknąć termin i zapłacić zadatek BLIKiem | Klienci wolą zarezerwować pobyt w 30 sekund z telefonu niż dzwonić | Większość gości woli szybką rezerwację online na smartfonie}. Czy myśleliście o takim rozwiązaniu bez pośredników? Przygotowałem gotowe demo kalendarza na telefon pod Wasz profil – podesłać {do wglądu | krótki link | podgląd na 2 minuty}?""",

    # 5 = SOBOTA
    "5": """{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Krótka sprawa: czy myśleliście o bezpośrednich rezerwacjach na telefonie z BLIKiem, bez oddawania prowizji portalom? Mam gotowe demo wizualne takiego kalendarza przygotowane pod Wasz obiekt – podesłać {podgląd na 2 minuty | krótki link | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Z tej strony Krzysztof | Tu Krzysztof}. Czy jest u Państwa temat wdrożenia własnego kalendarza rezerwacji z BLIKiem na telefon? Złożyłem gotowe demo takiego modułu pod Wasz profil – podesłać {krótki podgląd bez żadnych zobowiązań | link do wglądu | do rzucenia okiem na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony | Z tej strony Krzysztof}. {Czy myśleliście u siebie o | Czy jest u Państwa temat} własnego kalendarza rezerwacji na telefon z płatnością BLIK, żeby {nie oddawać kilkunastu procent portalom | uniezależnić się od prowizji pośredników | nie tracić prowizji na Booking}? Mam gotowe demo takiego kalendarza dopasowane pod Wasz obiekt – podesłać {krótki podgląd na 2 minuty | link do rzucenia okiem | podgląd bez żadnych zobowiązań}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Czy myśleliście o tym, żeby {goście sami sprawdzali grafik i płacili zadatki z telefonu | turyści mogli rezerwować wolne terminy online 24/7 | zautomatyzować rezerwacje i zadatki BLIKiem} zamiast ciągle {odbierać telefony o wolne pokoje | odpisywać na wiadomości czy wolne | wisieć na telefonie}? Mam gotowe demo takiego modułu rezerwacji przygotowane pod Wasz obiekt – podesłać {do rzucenia okiem | krótki podgląd | link do wglądu}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Dopytam wprost: {planujecie u siebie wdrożyć bezpośrednie rezerwacje z telefonu | myślicie o uruchomieniu własnego kalendarza online | jest u Państwa w planach kalendarz z BLIKiem}, czy {zostajecie tylko przy telefonach i portalach | wolicie tradycyjny kontakt | na razie zostaje tak jak jest}? Złożyłem gotowe demo takiego systemu pod Waszą ofertę – podesłać {krótki podgląd | link do wglądu | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Z tej strony Krzysztof}. {Turyści coraz częściej chcą od razu kliknąć termin i zapłacić zadatek BLIKiem | Klienci wolą zarezerwować pobyt w 30 sekund z telefonu niż dzwonić | Większość gości woli szybką rezerwację online na smartfonie}. Czy myśleliście o takim rozwiązaniu bez pośredników? Przygotowałem gotowe demo kalendarza na telefon pod Wasz profil – podesłać {do wglądu | krótki link | podgląd na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Czy myśleliście o kalendarzu na smartfon, który {sam przyjmuje zadatki BLIKiem i pilnuje grafiku | zdejmuje z głowy ręczne podawanie numeru konta i sprawdzanie kajetu | pozwala gościom rezerwować 24/7 bez prowizji portali}? Mam gotowe demo pokazujące jak to działa pod Waszym obiektem – podesłać {krótki podgląd | link do sprawdzenia | do rzucenia okiem}?""",

    # 6 = NIEDZIELA
    "6": """{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Z tej strony Krzysztof | Tu Krzysztof}. Czy jest u Państwa temat wdrożenia własnego kalendarza rezerwacji z BLIKiem na telefon? Złożyłem gotowe demo takiego modułu pod Wasz profil – podesłać {krótki podgląd bez żadnych zobowiązań | link do wglądu | do rzucenia okiem na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony | Z tej strony Krzysztof}. {Czy myśleliście u siebie o | Czy jest u Państwa temat} własnego kalendarza rezerwacji na telefon z płatnością BLIK, żeby {nie oddawać kilkunastu procent portalom | uniezależnić się od prowizji pośredników | nie tracić prowizji na Booking}? Mam gotowe demo takiego kalendarza dopasowane pod Wasz obiekt – podesłać {krótki podgląd na 2 minuty | link do rzucenia okiem | podgląd bez żadnych zobowiązań}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Czy myśleliście o tym, żeby {goście sami sprawdzali grafik i płacili zadatki z telefonu | turyści mogli rezerwować wolne terminy online 24/7 | zautomatyzować rezerwacje i zadatki BLIKiem} zamiast ciągle {odbierać telefony o wolne pokoje | odpisywać na wiadomości czy wolne | wisieć na telefonie}? Mam gotowe demo takiego modułu rezerwacji przygotowane pod Wasz obiekt – podesłać {do rzucenia okiem | krótki podgląd | link do wglądu}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Dopytam wprost: {planujecie u siebie wdrożyć bezpośrednie rezerwacje z telefonu | myślicie o uruchomieniu własnego kalendarza online | jest u Państwa w planach kalendarz z BLIKiem}, czy {zostajecie tylko przy telefonach i portalach | wolicie tradycyjny kontakt | na razie zostaje tak jak jest}? Złożyłem gotowe demo takiego systemu pod Waszą ofertę – podesłać {krótki podgląd | link do wglądu | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Z tej strony Krzysztof}. {Turyści coraz częściej chcą od razu kliknąć termin i zapłacić zadatek BLIKiem | Klienci wolą zarezerwować pobyt w 30 sekund z telefonu niż dzwonić | Większość gości woli szybką rezerwację online na smartfonie}. Czy myśleliście o takim rozwiązaniu bez pośredników? Przygotowałem gotowe demo kalendarza na telefon pod Wasz profil – podesłać {do wglądu | krótki link | podgląd na 2 minuty}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Krzysztof z tej strony | Tu Krzysztof}. Czy myśleliście o kalendarzu na smartfon, który {sam przyjmuje zadatki BLIKiem i pilnuje grafiku | zdejmuje z głowy ręczne podawanie numeru konta i sprawdzanie kajetu | pozwala gościom rezerwować 24/7 bez prowizji portali}? Mam gotowe demo pokazujące jak to działa pod Waszym obiektem – podesłać {krótki podgląd | link do sprawdzenia | do rzucenia okiem}?
---
{PORA: Dzień dobry | Dzień dobry | Dobry wieczór}! {Tu Krzysztof | Krzysztof z tej strony}. Krótka sprawa: czy myśleliście o bezpośrednich rezerwacjach na telefonie z BLIKiem, bez oddawania prowizji portalom? Mam gotowe demo wizualne takiego kalendarza przygotowane pod Wasz obiekt – podesłać {podgląd na 2 minuty | krótki link | do rzucenia okiem}?""",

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
    "daily_limit_per_sim": 50,      # 0 = brak limitu
    # Harmonogram dobowy i tygodniowy
    "schedule_enabled": True,
    "workdays_start": "09:00",
    "workdays_end": "17:30",
    "weekend_start": "10:00",
    "weekend_end": "16:00",
    "active_days": [0, 1, 2, 3, 4, 5, 6],
    # Opcje anty-spam i duplikaty
    "obfuscation_enabled": True,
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
            s["logs"] = s["logs"][-120:]
            s["pending_deliveries"] = list(s.get("pending_deliveries") or [])[-200:]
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

            if "interval_min" not in s and "delay_min" in s:
                # Jeśli ktoś miał stare ustawienia, ale przechodzi na samograj, zachowajmy sensowne minimum lub domyślne 180-420
                pass

            for k, v in s.items():
                if k in state:
                    state[k] = v

            # Upewnij się, że wszystkie 7 dni tygodnia mają szablony oraz aktualną wersję bez oksymoronów
            raw_tpl_ver = s.get("templates_version")
            try:
                saved_tpl_ver = int(raw_tpl_ver) if raw_tpl_ver is not None else 0
            except (ValueError, TypeError):
                saved_tpl_ver = 0

            if not isinstance(state.get("daily_templates"), dict) or saved_tpl_ver < TEMPLATES_VERSION:
                state["daily_templates"] = DEFAULT_DAILY_TEMPLATES.copy()
                state["templates_version"] = TEMPLATES_VERSION
                _log("✨ Zaktualizowano szablony 7 dni do wersji v7 (Badanie intencji + gotowe demo kalendarza z BLIKiem pod obiekt).")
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


def apply_obfuscation(text: str) -> str:
    url_pattern = re.compile(r"https?://[^\s]+")
    urls = []

    def save_url(m):
        urls.append(m.group(0))
        return f"__URL_{len(urls)-1}__"

    text_safe = url_pattern.sub(save_url, text)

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
def get_interleaved_sims(devices: list[dict], check_daily_limit: bool = True) -> tuple[list[dict], bool]:
    """
    Zwraca przeplecioną listę aktywnych kart SIM:
    najpierw slot 1 każdego telefonu, potem slot 2 każdego telefonu.
    Drugi element krotki oznacza, czy są włączone karty, ale wszystkie zablokowane przez limit dzienny.
    """
    enabled_sims = []
    for dev in devices:
        for sim in dev.get("sims", []):
            if sim.get("enabled"):
                enabled_sims.append({
                    "device_id": int(dev["id"]),
                    "device_name": dev.get("name", f"Tel {dev['id']}"),
                    "username": dev["username"],
                    "password": dev["password"],
                    "slot": int(sim["slot"]),
                    "label": sim.get("label", f"Tel {dev['id']} – SIM {sim['slot']}"),
                    "key": f"{dev['id']}_{sim['slot']}",
                })

    if not enabled_sims:
        return [], False

    slot1 = sorted([s for s in enabled_sims if s["slot"] == 1], key=lambda x: x["device_id"])
    slot2 = sorted([s for s in enabled_sims if s["slot"] == 2], key=lambda x: x["device_id"])
    other = sorted([s for s in enabled_sims if s["slot"] not in (1, 2)], key=lambda x: (x["slot"], x["device_id"]))
    interleaved = slot1 + slot2 + other

    if not check_daily_limit:
        return interleaved, False

    limit = int(state.get("daily_limit_per_sim", 0) or 0)
    if limit <= 0:
        return interleaved, False

    sent_per_sim = state.get("sent_today_per_sim", {})
    available = [s for s in interleaved if int(sent_per_sim.get(s["key"], 0)) < limit]
    if not available and interleaved:
        return [], True
    return available, False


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
def send_sms_request(phone: str, text: str, sim_info: dict) -> tuple[bool, bool, str, str]:
    norm_p = normalize_blacklist_phone(phone) or str(phone or "").strip()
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
        "withDeliveryReport": False,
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
        }
        health_map[sim_key] = entry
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
            entry["consecutive_failures"] = 0
            entry["sent_ok_today"] = int(entry.get("sent_ok_today", 0) or 0) + 1
            entry["last_error"] = ""
            entry["auto_disabled"] = False
            entry["auto_disabled_reason"] = ""
            save_state()
            return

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

        save_state()

    if need_save_sent:
        save_sent_numbers()

    req_note = " ♻️ Wrócono numer na koniec kolejki." if requeued else ""
    _log(f"❌ Telefon odrzucił SMS do {phone} ({sim_label}): {clean_err}.{req_note}")
    if auto_paused_reason:
        _log(f"🚨 AUTO-PAUZA KARTY {sim_label}! {auto_paused_reason} — karta została automatycznie wyłączona.")


def process_pending_deliveries_once(now_ts: float | None = None, timeout: float = 8.0) -> dict:
    now_val = float(now_ts if now_ts is not None else time.time())
    with state_lock:
        snapshot = list(state.get("pending_deliveries") or [])

    if not snapshot:
        return {"checked": 0, "confirmed_ok": 0, "confirmed_failed": 0, "timed_out": 0, "remaining": 0}

    checked = 0
    confirmed_ok = 0
    confirmed_failed = 0
    timed_out = 0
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
            elif age >= DELIVERY_TIMEOUT_SEC:
                if mstate == "Pending":
                    _handle_confirmed_delivery_result(
                        item,
                        "Timeout",
                        f"Telefon nie pobrał SMS przez {int(DELIVERY_TIMEOUT_SEC)}s",
                        now_ts=now_val,
                    )
                    timed_out += 1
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
        "remaining": remaining,
    }


def check_all_devices_health(timeout: float = 8.0) -> dict:
    with state_lock:
        devs = list(state.get("devices") or [])

    today_str = now_pl().strftime("%Y-%m-%d")
    now_ts = time.time()
    result: dict[str, dict] = {}

    for dev in devs:
        did = str(dev.get("id"))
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
                            online = (now_ref - dt_ls).total_seconds() <= 600.0
                            dt_pl = dt_ls.astimezone(PL_TZ) if (dt_ls.tzinfo and PL_TZ) else dt_ls
                            last_seen_disp = dt_pl.strftime("%d.%m %H:%M")
                        except ValueError:
                            last_seen_disp = raw_ls[:16]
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
                        if not pend.startswith(today_str):
                            continue
                        st = str(m.get("state") or "")
                        if st in ("Sent", "Delivered"):
                            recent_sent += 1
                        elif st == "Failed":
                            recent_failed += 1
                            if not last_error:
                                last_error = _extract_smsgate_error(m)
        except Exception:
            pass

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

    with state_lock:
        state["device_health"] = result
        save_state()

    return result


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
        text_spun = resolve_spintax(base_tpl, {"name": parsed["name"], "city": parsed["city"], "dt": dt_now})
        final_text = apply_obfuscation(text_spun) if obfuscate else text_spun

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
            "daily_limit_per_sim": state.get("daily_limit_per_sim", 50),
            "schedule_enabled": state.get("schedule_enabled", True),
            "workdays_start": state.get("workdays_start", "09:00"),
            "workdays_end": state.get("workdays_end", "17:30"),
            "weekend_start": state.get("weekend_start", "10:00"),
            "weekend_end": state.get("weekend_end", "16:00"),
            "active_days": state.get("active_days", [0, 1, 2, 3, 4, 5, 6]),
            "obfuscation_enabled": state.get("obfuscation_enabled", True),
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
            "device_health": state.get("device_health", {}),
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
                entry = _ensure_sim_health_entry_locked(f"{dev_id}_{slot}")
                entry["consecutive_failures"] = 0
                entry["auto_disabled"] = False
                entry["auto_disabled_at"] = ""
                entry["auto_disabled_reason"] = ""
                entry["last_error"] = ""
        icon = "🟢 Włączono" if new_state else "⚪ Wyłączono"
        _log(f"{icon} w locie kartę: {changed_label}")
        save_state()
        return {"status": "ok", "enabled": new_state}
    return {"status": "error", "message": "Nie znaleziono karty SIM."}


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
    sample_context = {
        "name": data.get("name", "Willa Panorama"),
        "city": data.get("city", "Zakopane"),
        "dt": test_dt,
        "smart_greeting": bool(data.get("smart_greeting", state.get("smart_greeting_enabled", True))),
    }
    spun = resolve_spintax(tpl, sample_context)
    obfuscated = apply_obfuscation(spun) if state.get("obfuscation_enabled", True) else spun
    return {
        "status": "ok",
        "variants_count": len(templates_list),
        "raw_template": tpl,
        "spun": spun,
        "final": obfuscated,
        "char_count": len(obfuscated),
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