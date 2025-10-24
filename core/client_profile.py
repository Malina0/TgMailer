# bot/utils/client_profile.py
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class Profile:
    device_model: str
    system_version: str
    app_version: str
    lang_code: str
    system_lang_code: str

    def as_kwargs(self) -> Dict[str, str]:
        return dict(
            device_model=self.device_model,
            system_version=self.system_version,
            app_version=self.app_version,
            lang_code=self.lang_code,
            system_lang_code=self.system_lang_code,
        )


# --- Пулы реалистичных устройств/ОС/клиентов (не официальный Telegram) ---

_ANDROID_DEVICES = [
    "Samsung Galaxy S23", "Samsung Galaxy A54", "Xiaomi 13T Pro",
    "POCO X6 Pro", "Google Pixel 7a", "OnePlus 11", "realme C55",
    "Huawei P60", "vivo V27", "OPPO Reno10",
]

def _android_os() -> str:
    # Android 11..14 с минорными
    major = random.choice(["13 (33)", "14 (34)", "15 (35)"])
    # minor = random.choice([0, 0, 1, 1, 2, 3])
    return f"Android {major}"#.{minor}

# популярные неоф. клиенты Android
_ANDROID_APPS: list[Tuple[str, list[str]]] = [
    ("Plus Messenger", ["10.0.4", "10.1.0", "10.1.2"]),
    ("Nekogram X",     ["9.6.5", "9.7.2", "9.8.0"]),
    ("iMe Messenger",  ["10.0.3", "10.1.1"]),
    ("Graph Messenger",["9.7.1", "9.8.4"]),
]

_IOS_DEVICES = [
    "iPhone 13 Pro", "iPhone 14", "iPhone 14 Pro Max", "iPhone 15",
    "iPhone SE (3rd gen)", "iPad Pro 11\" (4th gen)", "iPad Air (5th gen)",
]

def _ios_version() -> str:
    major = random.choice([16, 17, 18])
    minor = random.choice([0, 1, 2, 3, 4])
    patch = random.choice([0, 1, 2])
    return f"iOS {major}.{minor}.{patch}"

# неоф. iOS/macOS (форки, альтернативные сборки)
_IOS_APPS: list[Tuple[str, list[str]]] = [
    ("Nicegram", ["9.6", "9.7", "9.8", "9.9"]),
    ("DeltaChat Bridge", ["1.36", "1.37"]),   # ок, «рядом с мессенджерами»
]

# Desktop Windows
_WINDOWS_MACHINES = [
    "Lenovo Legion 5", "ASUS ROG Strix G15", "Dell XPS 15",
    "HP Pavilion 15", "Acer Aspire 7", "Microsoft Surface Laptop 5",
]

def _win_ver() -> str:
    build = random.choice([
        "22631.3880", "22631.4037", "22631.4120", "22631.4169"
    ])
    return f"Windows 11 {build}"

_WIN_APPS: list[Tuple[str, list[str]]] = [
    ("Unigram", ["9.4", "9.5", "9.6"]),
    ("Kotatogram Desktop", ["1.4.9", "1.4.10"]),
]

# Desktop macOS
_MACS = [
    "MacBook Pro M1 Pro", "MacBook Air M2", "iMac (M3)",
    "Mac mini (M2)", "MacBook Pro 14\" (M3)",
]

def _mac_ver() -> str:
    major = random.choice([13, 14, 15])    # Ventura / Sonoma / Sequoia
    minor = random.choice([0,1,2,3,4,5])
    patch = random.choice([0,1,2,3])
    names = {13: "Ventura", 14: "Sonoma", 15: "Sequoia"}
    return f"macOS {names.get(major,'')} {major}.{minor}.{patch}".strip()

_MAC_APPS: list[Tuple[str, list[str]]] = [
    ("Nicegram Desktop", ["1.7.0", "1.7.2"]),
    ("Kotatogram Desktop", ["1.4.9", "1.4.10"]),
]

# Linux Desktop
_LINUX_HOSTS = [
    "Ubuntu 22.04 LTS", "Ubuntu 24.04 LTS", "Arch Linux",
    "Fedora 40", "Debian 12 Bookworm", "Manjaro 24",
]

def _linux_ver() -> str:
    host = random.choice(_LINUX_HOSTS)
    kernel = random.choice(["6.6.32", "6.8.12", "6.9.7"])
    return f"{host} (Kernel {kernel})"

_LINUX_APPS: list[Tuple[str, list[str]]] = [
    ("Kotatogram Desktop", ["1.4.9", "1.4.10"]),
    ("Ferdi (bridge)", ["5.8.1", "5.9.0"]),
]


# --- Сборка профиля ---

def _pick_app(apps: list[Tuple[str, list[str]]]) -> str:
    name, versions = random.choice(apps)
    ver = random.choice(versions)
    return f"{name} {ver}"

def gen_profile(prefer_platform: Optional[str] = None, lang: str = "ru") -> Profile:
    """
    prefer_platform: one of {"android","ios","windows","mac","linux"} or None (random).
    """
    # platform = (prefer_platform or random.choice(
    #     ["android","ios","windows","mac","linux"]
    # )).lower()

    platform = "android"

    if platform == "android":
        device = random.choice(_ANDROID_DEVICES)
        system = _android_os()
        appver = _pick_app(_ANDROID_APPS)
        return Profile(device, system, appver, lang, lang)

    if platform == "ios":
        device = random.choice(_IOS_DEVICES)
        system = _ios_version()
        appver = _pick_app(_IOS_APPS)
        return Profile(device, system, appver, lang, lang)

    if platform == "windows":
        device = random.choice(_WINDOWS_MACHINES)
        system = _win_ver()
        appver = _pick_app(_WIN_APPS)
        return Profile(device, system, appver, lang, lang)

    if platform == "mac":
        device = random.choice(_MACS)
        system = _mac_ver()
        appver = _pick_app(_MAC_APPS)
        return Profile(device, system, appver, lang, lang)

    # linux
    device = "PC"
    system = _linux_ver()
    appver = _pick_app(_LINUX_APPS)
    return Profile(device, system, appver, lang, lang)