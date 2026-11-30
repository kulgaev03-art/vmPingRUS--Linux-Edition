#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vmPingRUS v6.1 — Universal Web NOC Edition (Python 3.5+ Compatible)
"""

import os
import sys
import re
import csv
import json
import math
import time
import html
import socket
import shutil
import atexit
import ipaddress
import threading
import subprocess
import webbrowser
from pathlib import Path
from datetime import datetime
from typing import List, Tuple, Optional, Dict, Any, Set
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse

# =====================================================================
# 1. СИСТЕМНАЯ ИНТЕГРАЦИЯ (ASTRA LINUX / X11 / NOTIFY / TERMINAL)
# =====================================================================
session_type = os.environ.get("XDG_SESSION_TYPE", "")
inhibition_active = False

def disable_screen_timeout():
    global inhibition_active
    if session_type == "x11":
        subprocess.run(["xset", "s", "noblank"], check=False)
        res = subprocess.run(["xset", "dpms", "0", "0", "0"], check=False)
        if res.returncode == 0:
            inhibition_active = True

def restore_screen_timeout():
    if not inhibition_active:
        return
    subprocess.run(["xset", "s", "default"], check=False)
    subprocess.run(["xset", "dpms", "default"], check=False)

disable_screen_timeout()
atexit.register(restore_screen_timeout)

BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
if not LOGS_DIR.exists():
    LOGS_DIR.mkdir(parents=True)

CONFIG_PATH = BASE_DIR / "vmping_config.json"
DEFAULT_WORKSPACE_PATH = BASE_DIR / "default_workspace.json"

AUTO_SAVE_PATH = str(LOGS_DIR / "vmping_auto_save.csv")
INCIDENTS_PATH = LOGS_DIR / "incidents.csv"
OUTAGES_PATH = LOGS_DIR / "outages_summary.csv"

# =====================================================================
# 2. КОНФИГУРАЦИЯ
# =====================================================================
DEFAULT_CONFIG = {
    "theme": "catppuccin",
    "ping_timeout_sec": 2,
    "round_interval_sec": 0.8,
    "packet_size": 56,
    "worker_threads": 6,
    "down_threshold": 3,
    "yellow_threshold": 1,
    "high_rtt_ms": 150.0,
    "history_size": 40,
    "sound_enabled": True,
    "sound_method": "auto",
    "sound_cooldown_sec": 15,
    "custom_wav_path": "/usr/share/sounds/freedesktop/stereo/dialog-error.oga",
    "os_notifications": True,
    "show_graphs": True,
    "show_stats_bar": True,
    "full_card_tint": True,
    "compact_mode": False,
    "auto_detect_device": True,
    "detect_mac_spoof": True,
    "snmp_enabled": True,
    "snmp_community": "public",
    "auto_float_alerts": True,
    "cols": 3,
    "log_retention_days": 7,
    "auto_save_min": 30,
    "auto_load_workspace": True
}

class ConfigManager:
    def __init__(self):
        self.data = DEFAULT_CONFIG.copy()
        self.load()

    def load(self):
        if CONFIG_PATH.exists():
            try:
                with open(str(CONFIG_PATH), "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    self.data.update(loaded)
            except Exception as e:
                print("[Config] Ошибка чтения конфига:", e)

    def save(self):
        try:
            with open(str(CONFIG_PATH), "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=4, ensure_ascii=False)
        except Exception as e:
            print("[Config] Ошибка сохранения конфига:", e)

    def get(self, key: str):
        return self.data.get(key, DEFAULT_CONFIG.get(key))

    def set(self, key: str, value: Any):
        self.data[key] = value

cfg = ConfigManager()

def cleanup_old_logs():
    now = time.time()
    retention_sec = cfg.get("log_retention_days") * 24 * 3600
    if LOGS_DIR.exists():
        for f in LOGS_DIR.iterdir():
            if f.is_file() and (now - f.stat().st_mtime > retention_sec):
                try:
                    f.unlink()
                except Exception:
                    pass

cleanup_old_logs()

# =====================================================================
# 3. УТИЛИТЫ ОС, ЗВУКА, СЕТИ, OUI И SNMP
# =====================================================================
def send_os_notification(title: str, message: str, urgency: str = "critical"):
    if not cfg.get("os_notifications"):
        return
    def _notify():
        try:
            subprocess.run(
                ["notify-send", "-u", urgency, "-i", "network-error", title, message],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0
            )
        except Exception:
            pass
    threading.Thread(target=_notify, daemon=True).start()

def play_alert_sound():
    if not cfg.get("sound_enabled"):
        return
    method = cfg.get("sound_method")
    def _play():
        if method in ("auto", "canberra"):
            try:
                res = subprocess.run(
                    ["canberra-gtk-play", "-i", "dialog-error"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5
                )
                if res.returncode == 0 and method == "auto":
                    return
            except Exception:
                pass
        if method in ("auto", "aplay"):
            wav_candidates = [
                cfg.get("custom_wav_path"),
                "/usr/share/sounds/freedesktop/stereo/bell.wav",
                "/usr/share/sounds/freedesktop/stereo/complete.wav",
                "/usr/share/sounds/alsa/Front_Center.wav"
            ]
            for path in wav_candidates:
                if path and os.path.exists(path):
                    try:
                        subprocess.run(
                            ["aplay", "-q", path],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5
                        )
                        if method == "auto":
                            return
                    except Exception:
                        pass
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:
            pass
    threading.Thread(target=_play, daemon=True).start()

def launch_terminal_command(cmd_str: str) -> bool:
    full_sh = "{}; echo ''; read -p 'Нажмите Enter для закрытия...'".format(cmd_str)
    terminals = [
        ("fly-term", ["-e", "bash", "-c", full_sh]),
        ("x-terminal-emulator", ["-e", "bash", "-c", full_sh]),
        ("mate-terminal", ["-e", 'bash -c "{}"'.format(full_sh)]),
        ("xfce4-terminal", ["-e", 'bash -c "{}"'.format(full_sh)]),
        ("xterm", ["-e", "bash", "-c", full_sh])
    ]
    for term_bin, args in terminals:
        if shutil.which(term_bin):
            try:
                subprocess.Popen([term_bin] + args)
                return True
            except Exception:
                continue
    return False

def parse_target(target_str: str) -> Tuple[str, Optional[int]]:
    s = target_str.strip()
    if ":" in s and s.count(":") == 1:
        host_part, port_part = s.split(":", 1)
        if port_part.isdigit():
            port_num = int(port_part)
            if 1 <= port_num <= 65535:
                return host_part.strip(), port_num
    return s, None

OUI_VENDORS = {
    "00:0C:29": "VMware", "00:50:56": "VMware", "08:00:27": "VirtualBox",
    "52:54:00": "QEMU/KVM", "00:15:5D": "Hyper-V",
    "E0:D9:E3": "Eltex", "A8:F9:4B": "Eltex", "C0:25:E9": "TP-Link",
    "50:C7:BF": "TP-Link", "B0:BE:76": "TP-Link", "14:CC:20": "TP-Link",
    "00:18:E7": "D-Link", "1C:7E:E5": "D-Link", "28:10:7B": "D-Link",
    "4C:5E:0C": "MikroTik", "D4:CA:6D": "MikroTik", "64:D1:54": "MikroTik",
    "B8:69:F4": "MikroTik", "2C:C8:1B": "MikroTik", "00:0C:42": "MikroTik",
    "00:1B:17": "Cisco", "00:26:0B": "Cisco", "58:AC:78": "Cisco",
    "00:E0:FC": "Huawei", "48:46:FB": "Huawei", "70:72:3C": "Huawei",
    "00:1E:10": "Huawei", "24:09:95": "Huawei",
    "00:80:48": "Телта / Спектр", "00:1F:C1": "Yealink", "80:5E:C0": "Yealink",
    "00:04:F2": "Polycom", "00:0B:82": "Grandstream", "C0:74:AD": "Grandstream",
    "00:12:34": "Snom", "00:04:13": "Snom",
    "28:57:BE": "Hikvision", "C0:56:E3": "Hikvision", "44:19:B6": "Hikvision",
    "3C:EF:8C": "Dahua", "90:02:A9": "Dahua", "A0:BD:1D": "Dahua",
    "00:1B:21": "Intel", "3C:97:0E": "Intel", "A4:BF:01": "Intel",
    "D8:CB:8A": "MSI", "18:31:BF": "ASUS", "04:D4:C4": "ASUS",
    "B8:27:EB": "Raspberry Pi", "DC:A6:32": "Raspberry Pi", "E4:5F:01": "Raspberry Pi",
    "00:1A:6B": "Aquarius", "00:25:90": "Supermicro", "AC:1F:6B": "Supermicro",
    "00:11:32": "Synology", "24:5E:BE": "QNAP"
}

def get_mac_from_system(ip: str) -> Optional[str]:
    try:
        res = subprocess.run(
            ["ip", "neigh", "show", ip],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            universal_newlines=True, timeout=1.0
        )
        for line in res.stdout.splitlines():
            m = re.search(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})", line)
            if m:
                return m.group(1).upper()
    except Exception:
        pass
    try:
        arp_path = "/proc/net/arp"
        if os.path.exists(arp_path):
            with open(arp_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()[1:]
            for line in lines:
                parts = line.split()
                if len(parts) >= 4 and parts[0] == ip and parts[3] != "00:00:00:00:00:00":
                    return parts[3].upper()
    except Exception:
        pass
    return None

def lookup_vendor(mac: Optional[str]) -> str:
    if not mac:
        return ""
    return OUI_VENDORS.get(mac[:8].upper(), "")

def query_snmp_uptime(ip: str, community: str = "public") -> Tuple[Optional[int], str]:
    if not shutil.which("snmpget"):
        return None, ""
    try:
        res = subprocess.run(
            ["snmpget", "-v2c", "-c", community, "-t", "1", "-r", "0", "-Ovt", ip, "1.3.6.1.2.1.1.3.0"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            universal_newlines=True, timeout=2.0
        )
        if res.returncode == 0 and res.stdout.strip():
            out = res.stdout.strip()
            m_ticks = re.search(r"\((\d+)\)", out)
            ticks = int(m_ticks.group(1)) if m_ticks else (int(out) if out.isdigit() else None)
            if ticks is not None:
                sec = ticks // 100
                days = sec // 86400
                hrs = (sec % 86400) // 3600
                mins = (sec % 3600) // 60
                human = "{}д {}ч {}м".format(days, hrs, mins) if days > 0 else "{}ч {}м".format(hrs, mins)
                return ticks, human
    except Exception:
        pass
    return None, ""

def detect_device_info(target_str: str) -> Dict[str, str]:
    host, port = parse_target(target_str)
    info = {
        "ip": host,
        "hostname": "",
        "mac": "",
        "vendor": "",
        "device_type": "Узел сети",
        "category": "other",
        "icon": "🖥"
    }
    try:
        ip_addr = socket.gethostbyname(host)
        info["ip"] = ip_addr
    except Exception:
        ip_addr = host

    try:
        rdns, _, _ = socket.gethostbyaddr(ip_addr)
        if rdns and rdns != ip_addr:
            info["hostname"] = rdns
    except Exception:
        pass

    ttl = None
    try:
        res = subprocess.run(
            ["ping", "-c1", "-W1", ip_addr],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            universal_newlines=True, timeout=2.0
        )
        m = re.search(r"ttl=(\d+)", res.stdout, re.IGNORECASE)
        if m:
            ttl = int(m.group(1))
    except Exception:
        pass

    mac = get_mac_from_system(ip_addr)
    if mac:
        info["mac"] = mac
        info["vendor"] = lookup_vendor(mac)

    open_ports = set()
    if port:
        open_ports.add(port)
    probe_ports = [22, 23, 53, 80, 443, 445, 554, 3389, 5060, 8080, 9100]
    for p in probe_ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.22)
        if s.connect_ex((ip_addr, p)) == 0:
            open_ports.add(p)
        s.close()

    v_low = info["vendor"].lower()
    if 5060 in open_ports or any(k in v_low for k in ("телта", "yealink", "grandstream", "polycom", "snom")):
        info["device_type"] = "IP-телефон (VoIP)"
        info["category"] = "voip"
        info["icon"] = "☎"
    elif 554 in open_ports or any(k in v_low for k in ("hikvision", "dahua")):
        info["device_type"] = "IP-камера / NVR"
        info["category"] = "camera"
        info["icon"] = "📹"
    elif 9100 in open_ports:
        info["device_type"] = "Сетевой принтер"
        info["category"] = "other"
        info["icon"] = "🖨"
    elif any(k in v_low for k in ("eltex", "cisco", "mikrotik", "huawei", "d-link", "tp-link")) or (ttl and ttl >= 240):
        info["device_type"] = "Сетевое оборудование"
        info["category"] = "network"
        info["icon"] = "🔀"
    elif 3389 in open_ports or 445 in open_ports or (ttl and 65 <= ttl <= 128):
        info["device_type"] = "Windows ПК / Сервер"
        info["category"] = "server"
        info["icon"] = "🪟"
    elif any(k in v_low for k in ("vmware", "virtualbox", "qemu", "hyper-v")):
        info["device_type"] = "Виртуальная машина"
        info["category"] = "server"
        info["icon"] = "☁"
    elif 22 in open_ports or (ttl and ttl <= 64):
        info["device_type"] = "Linux / Unix хост"
        info["category"] = "server"
        info["icon"] = "🐧"

    return info

def check_target_once(target_str: str, timeout_override: Optional[int] = None) -> Tuple[bool, Optional[float], str]:
    host, port = parse_target(target_str)
    timeout_sec = timeout_override if timeout_override is not None else max(1, int(cfg.get("ping_timeout_sec")))

    if port is not None:
        t0 = time.perf_counter()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(float(timeout_sec))
        try:
            res = s.connect_ex((host, port))
            rtt_ms = (time.perf_counter() - t0) * 1000.0
            if res == 0:
                return True, rtt_ms, "TCP/{} OPEN".format(port)
            return False, None, "TCP/{} Closed".format(port)
        except socket.gaierror:
            return False, None, "DNS Error: Host unknown"
        except socket.timeout:
            return False, None, "TCP/{} Timeout".format(port)
        except Exception as e:
            return False, None, str(e)
        finally:
            s.close()

    pkt_size = max(16, int(cfg.get("packet_size")))
    try:
        res = subprocess.run(
            ["ping", "-c1", "-W{}".format(timeout_sec), "-s{}".format(pkt_size), host],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout_sec + 2,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if "time=" in line:
                    t_str = line.split("time=")[1].split()[0].replace("ms", "")
                    return True, float(t_str), ""
            return True, 0.1, ""
        else:
            err_msg = res.stderr.strip() or "Host unreachable"
            if "Name or service not known" in err_msg or "Temporary failure" in err_msg:
                return False, None, "DNS Error: Host unknown"
            return False, None, "Timeout / Unreachable"
    except subprocess.TimeoutExpired:
        return False, None, "Ping command timeout"
    except Exception as e:
        return False, None, str(e)

def format_duration(seconds: float) -> str:
    sec = int(max(0, round(seconds)))
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    if h > 0:
        return "{}ч {:02d}м {:02d}с".format(h, m, s)
    if m > 0:
        return "{}м {:02d}с".format(m, s)
    return "{} сек".format(s)

# =====================================================================
# 4. МОДЕЛЬ УЗЛА И ДВИЖОК МОНИТОРИНГА (THREAD-SAFE STATE)
# =====================================================================
class HostNode:
    def __init__(
        self, host: str, manager,
        display_name: Optional[str] = None,
        muted: bool = False,
        group_tag: str = "Общая",
        baseline_mac: str = "",
        ssh_user: str = "root",
        parent_host: str = "",
        notes: str = "",
        map_x: float = 0.0,
        map_y: float = 0.0
    ):
        self.target_host = host
        self.clean_host, self.target_port = parse_target(host)
        self.display_name = display_name if display_name else host
        self.manager = manager
        self.paused = False
        self.muted = muted
        self.group_tag = group_tag
        self.baseline_mac = baseline_mac
        self.mac_spoof_alert = False
        self.ssh_user = ssh_user
        self.parent_host = parent_host
        self.notes = notes
        self.map_x = map_x
        self.map_y = map_y

        self.check_counter = 0
        self.last_snmp_ticks = None
        self.snmp_uptime_str = ""
        self.reboot_detected = False

        self.device_info = {
            "ip": self.clean_host,
            "hostname": "",
            "mac": "",
            "vendor": "",
            "device_type": "Определение...",
            "category": "other",
            "icon": "🖥"
        }
        self.history = []
        self.rtts = []
        self.logs = []
        self.total_sent = 0
        self.total_ok = 0
        self.previous_state = "ok"
        self.last_alert_time = 0.0

        self.init_host_log_file()
        if cfg.get("auto_detect_device"):
            self.run_device_detection()
        else:
            self.device_info["device_type"] = "TCP:{}".format(self.target_port) if self.target_port else "Узел сети"

    def init_host_log_file(self):
        host_safe = self.target_host.replace("/", "_").replace(":", "_")
        path = LOGS_DIR / "host_{}.csv".format(host_safe)
        if not path.exists():
            try:
                with open(str(path), "w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow(["timestamp", "host", "display_name", "status", "loss_count", "avg_rtt"])
            except Exception:
                pass

    def run_device_detection(self, reset_mac: bool = False):
        if reset_mac:
            self.baseline_mac = ""
            self.mac_spoof_alert = False
        def _worker():
            info = detect_device_info(self.target_host)
            self.device_info = info
            if info.get("mac") and not self.baseline_mac:
                self.baseline_mac = info["mac"]
        threading.Thread(target=_worker, daemon=True).start()

    def _poll_snmp_and_mac_bg(self):
        ip = self.device_info.get("ip") or self.clean_host
        def _bg():
            if cfg.get("detect_mac_spoof") and self.baseline_mac:
                cur_mac = get_mac_from_system(ip)
                if cur_mac and cur_mac != self.baseline_mac and not self.mac_spoof_alert:
                    self.mac_spoof_alert = True
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    msg = "Смена MAC: {} -> {}".format(self.baseline_mac, cur_mac)
                    self.manager.add_event(now_str, self.target_host, self.display_name, "⚠ СМЕНА MAC-АДРЕСА", msg)
                    if not self.muted:
                        send_os_notification("Смена MAC: {}".format(self.display_name), "IP {}: {}".format(ip, msg), urgency="normal")

            if cfg.get("snmp_enabled"):
                ticks, human_str = query_snmp_uptime(ip, str(cfg.get("snmp_community")))
                if ticks is not None:
                    if self.last_snmp_ticks is not None and ticks < self.last_snmp_ticks:
                        self.reboot_detected = True
                        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        self.manager.add_event(now_str, self.target_host, self.display_name, "🔄 ПЕРЕЗАГРУЗКА (SNMP)", "Uptime сброшен ({})".format(human_str))
                        if not self.muted:
                            send_os_notification("🔄 Перезагрузка: {}".format(self.display_name), "Узел {} перезагрузился (Uptime: {})".format(ip, human_str), urgency="normal")
                    self.last_snmp_ticks = ticks
                    self.snmp_uptime_str = human_str
        threading.Thread(target=_bg, daemon=True).start()

    def get_raw_state(self) -> str:
        if self.paused:
            return "paused"
        if not self.history:
            return "ok"
        consecutive_failures = 0
        for item in reversed(self.history):
            if not item["ok"]:
                consecutive_failures += 1
            else:
                break
        down_th = int(cfg.get("down_threshold"))
        warn_th = int(cfg.get("yellow_threshold"))
        if consecutive_failures >= down_th:
            return "down"
        if consecutive_failures >= warn_th:
            return "warn"
        recent = self.history[-20:]
        if any(not x["ok"] for x in recent):
            return "loss_green"
        return "ok"

    def get_effective_state(self) -> str:
        raw = self.get_raw_state()
        if raw in ("down", "warn") and self.parent_host:
            parent_node = self.manager.nodes.get(self.parent_host)
            if parent_node and parent_node.get_effective_state() in ("down", "dep_down"):
                return "dep_down"
        return raw

    def update_status(self, ok: bool, rtt: Optional[float], err: str):
        if self.paused:
            return
        self.check_counter += 1
        if ok and self.check_counter % 20 == 1:
            self._poll_snmp_and_mac_bg()

        ts_str = time.strftime("%H:%M:%S")
        full_ts_str = time.strftime("%Y-%m-%d %H:%M:%S")

        self.total_sent += 1
        if ok:
            self.total_ok += 1
            if rtt is not None:
                self.rtts.append(rtt)
                if len(self.rtts) > 100:
                    self.rtts.pop(0)

        max_hist = max(15, int(cfg.get("history_size")))
        self.history.append({"ok": ok, "rtt": rtt})
        if len(self.history) > max_hist:
            self.history.pop(0)

        line = "[{}] {}".format(ts_str, "OK" if ok else "FAIL")
        if rtt is not None:
            line += "  RTT={:.1f} ms".format(rtt)
        if err:
            line += "  | {}".format(err)
        self.logs.append(line)
        if len(self.logs) > 250:
            self.logs.pop(0)

        loss_count = 0
        for x in reversed(self.history):
            if not x["ok"]:
                loss_count += 1
            else:
                break

        cur_state = self.get_effective_state()
        if cur_state != self.previous_state:
            self._record_transition(self.previous_state, cur_state)

        alert_triggered = False
        if not self.muted and cur_state == "down" and self.previous_state != "down":
            now = time.time()
            cooldown = float(cfg.get("sound_cooldown_sec"))
            if now - self.last_alert_time >= cooldown:
                self.last_alert_time = now
                alert_triggered = True
                play_alert_sound()
                send_os_notification(
                    "🔴 Авария узла: {}".format(self.display_name),
                    "Адрес {} перестал отвечать ({})".format(self.target_host, ts_str)
                )

        if alert_triggered:
            self.manager.sound_seq += 1

        self.previous_state = cur_state

        status_label = {
            "ok": "up", "loss_green": "up_loss",
            "warn": "warning", "down": "down", "dep_down": "dep_down"
        }.get(cur_state, "error")
        avg_rtt = rtt if rtt is not None else 0.0
        self.manager.record_ping(full_ts_str, self.target_host, self.display_name, status_label, loss_count, avg_rtt, err)

    def _record_transition(self, old_state: str, new_state: str):
        now_ts = time.time()
        now_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
        if new_state == "down" and old_state != "down":
            self.manager.add_event(now_str, self.target_host, self.display_name, "🔴 ПАДЕНИЕ (DOWN)", "Переход из {}".format(old_state))
            self.manager.start_outage(self.target_host, self.display_name, now_ts, now_str)
        elif new_state == "dep_down" and old_state != "dep_down":
            self.manager.add_event(now_str, self.target_host, self.display_name, "🟣 НЕДОСТУПЕН (ЗАВИСИМОСТЬ)", "Упал родительский узел {}".format(self.parent_host))
        elif old_state in ("down", "dep_down") and new_state in ("ok", "loss_green", "warn"):
            self.manager.add_event(now_str, self.target_host, self.display_name, "🟢 ВОССТАНОВЛЕНИЕ (UP)", "Переход в {}".format(new_state))
            dur = self.manager.end_outage(self.target_host, now_ts, now_str)
            if dur is not None and not self.muted:
                send_os_notification(
                    "🟢 Связь восстановлена: {}".format(self.display_name),
                    "{} снова в сети. Простой: {}".format(self.target_host, format_duration(dur)),
                    urgency="normal"
                )
        elif new_state == "warn" and old_state in ("ok", "loss_green"):
            self.manager.add_event(now_str, self.target_host, self.display_name, "🟡 ПОТЕРИ (WARN)", "Начались потери пакетов")

    def clear_stats(self):
        self.history.clear()
        self.rtts.clear()
        self.logs.clear()
        self.total_sent = 0
        self.total_ok = 0
        self.mac_spoof_alert = False
        self.reboot_detected = False
        self.previous_state = "ok"

    def to_dict(self) -> Dict[str, Any]:
        sla = (self.total_ok / self.total_sent * 100.0) if self.total_sent > 0 else 100.0
        avg_rtt = (sum(self.rtts) / len(self.rtts)) if self.rtts else None
        jitter = (sum(abs(self.rtts[i] - self.rtts[i - 1]) for i in range(1, len(self.rtts))) / max(1, len(self.rtts) - 1)) if len(self.rtts) > 1 else 0.0
        return {
            "host": self.target_host,
            "clean_host": self.clean_host,
            "target_port": self.target_port,
            "display_name": self.display_name,
            "paused": self.paused,
            "muted": self.muted,
            "group_tag": self.group_tag,
            "parent_host": self.parent_host,
            "notes": self.notes,
            "ssh_user": self.ssh_user,
            "baseline_mac": self.baseline_mac,
            "mac_spoof_alert": self.mac_spoof_alert,
            "snmp_uptime_str": self.snmp_uptime_str,
            "reboot_detected": self.reboot_detected,
            "map_x": self.map_x,
            "map_y": self.map_y,
            "state": self.get_effective_state(),
            "sla": round(sla, 1),
            "avg_rtt": round(avg_rtt, 1) if avg_rtt is not None else None,
            "jitter": round(jitter, 1) if avg_rtt is not None else None,
            "device_info": self.device_info,
            "history": self.history,
            "logs": self.logs[-60:]
        }


class NocManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.nodes = {}
        self.order = []
        self.running = False
        self.threads = []
        self.sound_seq = 0

        self.global_ping_log = []
        self.state_transitions_log = []
        self.outage_records = []
        self.active_outages = {}

        if cfg.get("auto_load_workspace") and DEFAULT_WORKSPACE_PATH.exists():
            self.load_workspace(DEFAULT_WORKSPACE_PATH)

    def add_host(self, host: str, **kwargs) -> bool:
        h = host.strip()
        if not h:
            return False
        with self.lock:
            if h in self.nodes:
                return False
            node = HostNode(h, self, **kwargs)
            self.nodes[h] = node
            self.order.append(h)
        if self.running:
            self.restart_workers()
        return True

    def remove_host(self, host: str):
        with self.lock:
            if host in self.nodes:
                del self.nodes[host]
            if host in self.order:
                self.order.remove(host)
        if self.running:
            self.restart_workers()

    def remove_all(self):
        self.stop()
        with self.lock:
            self.nodes.clear()
            self.order.clear()

    def clear_all_stats(self):
        with self.lock:
            for n in self.nodes.values():
                n.clear_stats()

    def start(self):
        if self.running:
            return
        self.running = True
        self.restart_workers()

    def stop(self):
        self.running = False
        for t in self.threads:
            t.join(timeout=1.2)
        self.threads.clear()

    def restart_workers(self):
        self.running = False
        for t in self.threads:
            t.join(timeout=1.0)
        self.threads.clear()
        with self.lock:
            hosts = list(self.order)
        if not hosts:
            return
        self.running = True
        workers = max(1, int(cfg.get("worker_threads")))
        chunk_size = max(1, math.ceil(len(hosts) / workers))
        chunks = [hosts[i:i + chunk_size] for i in range(0, len(hosts), chunk_size)]
        for chunk in chunks:
            t = threading.Thread(target=self._worker, args=(chunk,), daemon=True)
            t.start()
            self.threads.append(t)

    def _worker(self, hosts_chunk: List[str]):
        while self.running:
            interval = max(0.1, float(cfg.get("round_interval_sec")))
            for h in hosts_chunk:
                if not self.running:
                    break
                with self.lock:
                    node = self.nodes.get(h)
                if not node or node.paused:
                    time.sleep(0.1)
                    continue
                ok, rtt, err = check_target_once(h)
                with self.lock:
                    if h in self.nodes:
                        self.nodes[h].update_status(ok, rtt, err)
                time.sleep(interval)

    def add_event(self, ts: str, host: str, name: str, ev_type: str, details: str):
        self.state_transitions_log.append((ts, host, name, ev_type, details))
        if len(self.state_transitions_log) > 2000:
            self.state_transitions_log.pop(0)

    def start_outage(self, host: str, name: str, start_ts: float, start_str: str):
        if host not in self.active_outages:
            rec = {
                "host": host,
                "display_name": name,
                "start_ts": start_ts,
                "start_str": start_str,
                "end_str": "В процессе...",
                "duration_sec": 0.0,
                "status": "🔴 Активен"
            }
            self.active_outages[host] = rec
            self.outage_records.insert(0, rec)

    def end_outage(self, host: str, end_ts: float, end_str: str) -> Optional[float]:
        if host in self.active_outages:
            rec = self.active_outages.pop(host)
            dur = end_ts - rec["start_ts"]
            rec["end_str"] = end_str
            rec["duration_sec"] = dur
            rec["status"] = "🟢 Восстановлен"
            try:
                exists = OUTAGES_PATH.exists()
                with open(str(OUTAGES_PATH), "a", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    if not exists:
                        w.writerow(["host", "display_name", "start_time", "end_time", "duration_sec", "duration_human"])
                    w.writerow([rec["host"], rec["display_name"], rec["start_str"], rec["end_str"], "{:.1f}".format(dur), format_duration(dur)])
            except Exception:
                pass
            return dur
        return None

    def record_ping(self, full_ts: str, host: str, name: str, status_label: str, loss_count: int, avg_rtt: float, err: str):
        self.global_ping_log.append((full_ts, host, status_label, loss_count, avg_rtt))
        if len(self.global_ping_log) > 10000:
            self.global_ping_log.pop(0)

        host_safe = host.replace("/", "_").replace(":", "_")
        host_log_path = LOGS_DIR / "host_{}.csv".format(host_safe)
        try:
            file_exists = host_log_path.exists()
            with open(str(host_log_path), "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if not file_exists:
                    w.writerow(["timestamp", "host", "display_name", "status", "loss_count", "avg_rtt"])
                w.writerow([full_ts, host, name, status_label, loss_count, avg_rtt])
        except Exception:
            pass

        if status_label == "down":
            try:
                inc_exists = INCIDENTS_PATH.exists()
                with open(str(INCIDENTS_PATH), "a", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    if not inc_exists:
                        w.writerow(["timestamp", "host", "display_name", "status", "loss_count", "avg_rtt", "error"])
                    w.writerow([full_ts, host, name, status_label, loss_count, avg_rtt, err])
            except Exception:
                pass

    def get_workspace_dict(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "cols": int(cfg.get("cols")),
                "hosts": [
                    {
                        "host": self.nodes[h].target_host,
                        "name": self.nodes[h].display_name,
                        "muted": self.nodes[h].muted,
                        "group": self.nodes[h].group_tag,
                        "baseline_mac": self.nodes[h].baseline_mac,
                        "ssh_user": self.nodes[h].ssh_user,
                        "parent_host": self.nodes[h].parent_host,
                        "notes": self.nodes[h].notes,
                        "map_x": self.nodes[h].map_x,
                        "map_y": self.nodes[h].map_y
                    }
                    for h in self.order if h in self.nodes
                ]
            }

    def save_workspace(self, path: Path):
        data = self.get_workspace_dict()
        with open(str(path), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)

    def load_workspace(self, path: Path):
        try:
            with open(str(path), "r", encoding="utf-8") as f:
                data = json.load(f)
            self.load_workspace_data(data)
        except Exception as e:
            print("[Workspace] Ошибка загрузки:", e)

    def load_workspace_data(self, data: Dict[str, Any]):
        was_running = self.running
        self.remove_all()
        if "cols" in data:
            cfg.set("cols", int(data["cols"]))
        for item in data.get("hosts", []):
            h = item.get("host")
            if h:
                self.add_host(
                    h,
                    display_name=item.get("name", h),
                    muted=bool(item.get("muted", False)),
                    group_tag=item.get("group", "Общая"),
                    baseline_mac=item.get("baseline_mac", ""),
                    ssh_user=item.get("ssh_user", "root"),
                    parent_host=item.get("parent_host", ""),
                    notes=item.get("notes", ""),
                    map_x=float(item.get("map_x", 0.0)),
                    map_y=float(item.get("map_y", 0.0))
                )
        if was_running:
            self.start()

    def get_state_payload(self) -> Dict[str, Any]:
        with self.lock:
            nodes_list = [self.nodes[h].to_dict() for h in self.order if h in self.nodes]
        now_ts = time.time()
        outages_view = []
        for rec in self.outage_records[:200]:
            dur = (now_ts - rec["start_ts"]) if rec["status"].startswith("🔴") else rec["duration_sec"]
            outages_view.append({
                "status": rec["status"],
                "host": rec["host"],
                "display_name": rec["display_name"],
                "start_str": rec["start_str"],
                "end_str": rec["end_str"],
                "duration": format_duration(dur)
            })
        return {
            "running": self.running,
            "sound_seq": self.sound_seq,
            "config": cfg.data,
            "nodes": nodes_list,
            "outages": outages_view,
            "events": list(reversed(self.state_transitions_log[-300:])),
            "raw_logs": list(reversed(self.global_ping_log[-500:]))
        }

    def generate_shift_html(self) -> str:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.lock:
            nodes = [self.nodes[h] for h in self.order if h in self.nodes]
        total = len(nodes)
        up_c = sum(1 for n in nodes if n.get_effective_state() in ("ok", "loss_green"))
        down_c = sum(1 for n in nodes if n.get_effective_state() == "down")

        rows = []
        for n in nodes:
            sla = (n.total_ok / n.total_sent * 100.0) if n.total_sent > 0 else 100.0
            avg_rtt = (sum(n.rtts) / len(n.rtts)) if n.rtts else 0.0
            st = n.get_effective_state()
            cls = "ok" if st in ("ok", "loss_green") else ("warn" if st == "warn" else "down")
            rows.append("<tr><td><span class='b {}'>{}</span></td><td><b>{}</b></td><td><code>{}</code></td><td>{} {}</td><td>{:.2f}%</td><td>{:.1f} мс</td><td>{}</td><td>{}</td></tr>".format(
                cls, html.escape(st.upper()), html.escape(n.display_name), html.escape(n.target_host),
                html.escape(n.device_info.get("device_type", "")), html.escape(n.device_info.get("vendor", "")),
                sla, avg_rtt, html.escape(n.snmp_uptime_str or "-"), html.escape(n.notes or "-")
            ))

        out_rows = []
        now_ts = time.time()
        for rec in self.outage_records:
            dur = (now_ts - rec["start_ts"]) if rec["status"].startswith("🔴") else rec["duration_sec"]
            out_rows.append("<tr><td>{}</td><td><b>{}</b> ({})</td><td>{}</td><td>{}</td><td><b>{}</b></td></tr>".format(
                html.escape(rec["status"]), html.escape(rec["display_name"]), html.escape(rec["host"]),
                html.escape(rec["start_str"]), html.escape(rec["end_str"]), html.escape(format_duration(dur))
            ))

        report_html = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<title>Отчёт за смену vmPingRUS — {now}</title>
<style>
body {{ font-family: 'DejaVu Sans', sans-serif; background: #0f172a; color: #e2e8f0; margin: 24px; }}
h1, h2 {{ color: #38bdf8; }}
.sum {{ display: flex; gap: 16px; margin-bottom: 20px; }}
.box {{ background: #1e293b; padding: 12px 18px; border-radius: 8px; border: 1px solid #334155; }}
table {{ width: 100%; border-collapse: collapse; margin-bottom: 24px; background: #1e293b; }}
th, td {{ padding: 9px 12px; border: 1px solid #334155; text-align: left; font-size: 13px; }}
th {{ background: #0f172a; color: #94a3b8; }}
.b {{ padding: 3px 8px; border-radius: 4px; font-weight: bold; font-size: 11px; }}
.ok {{ background: #14532d; color: #86efac; }} .warn {{ background: #713f12; color: #fde047; }} .down {{ background: #7f1d1d; color: #fca5a5; }}
</style></head><body>
<h1>📊 Дежурный акт доступности сети (vmPingRUS)</h1><p>Время формирования: <b>{now}</b></p>
<div class="sum"><div class="box">Всего узлов: <b>{tot}</b></div><div class="box">В сети: <b style="color:#86efac">{up}</b></div>
<div class="box">Авария: <b style="color:#fca5a5">{dn}</b></div><div class="box">Сбоев за смену: <b>{cnt}</b></div></div>
<h2>⚡ Журнал простоев (Упал → Восстановился)</h2>
<table><thead><tr><th>Статус</th><th>Узел</th><th>Начало сбоя</th><th>Восстановление</th><th>Длительность</th></tr></thead>
<tbody>{orows}</tbody></table>
<h2>🖥 Состояние всех узлов</h2>
<table><thead><tr><th>Статус</th><th>Имя</th><th>Адрес</th><th>Оборудование</th><th>SLA</th><th>Ср. RTT</th><th>SNMP Uptime</th><th>Паспорт / Заметки</th></tr></thead>
<tbody>{nrows}</tbody></table></body></html>""".format(
            now=now_str, tot=total, up=up_c, dn=down_c, cnt=len(self.outage_records),
            orows="".join(out_rows) if out_rows else "<tr><td colspan='5'>Аварий не зафиксировано.</td></tr>",
            nrows="".join(rows)
        )
        fname = LOGS_DIR / "shift_report_{}.html".format(datetime.now().strftime("%Y%m%d_%H%M%S"))
        try:
            with open(str(fname), "w", encoding="utf-8") as f:
                f.write(report_html)
        except Exception:
            pass
        return report_html

noc = NocManager()

# =====================================================================
# 5. СКАНЕР ПОДСЕТИ (/24) В ФОНЕ
# =====================================================================
subnet_scan_state = {
    "running": False,
    "done": 0,
    "total": 0,
    "results": []
}

def run_subnet_scan_bg(prefix: str, start_idx: int, end_idx: int):
    if subnet_scan_state["running"]:
        return
    ips = ["{}.{}".format(prefix, i) for i in range(start_idx, end_idx + 1)]
    subnet_scan_state["running"] = True
    subnet_scan_state["done"] = 0
    subnet_scan_state["total"] = len(ips)
    subnet_scan_state["results"] = []

    lock = threading.Lock()
    idx_holder = {"idx": 0}

    def _worker():
        while True:
            with lock:
                if idx_holder["idx"] >= len(ips):
                    break
                ip = ips[idx_holder["idx"]]
                idx_holder["idx"] += 1
            ok, rtt, _ = check_target_once(ip, timeout_override=1)
            if ok:
                mac = get_mac_from_system(ip) or ""
                vendor = lookup_vendor(mac)
                try:
                    hname, _, _ = socket.gethostbyaddr(ip)
                except Exception:
                    hname = ""
                with lock:
                    subnet_scan_state["results"].append({
                        "ip": ip,
                        "rtt": round(rtt, 1) if rtt is not None else 0.1,
                        "hostname": hname,
                        "mac": mac,
                        "vendor": vendor
                    })
            with lock:
                subnet_scan_state["done"] += 1

    def _coord():
        threads = [threading.Thread(target=_worker, daemon=True) for _ in range(45)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        subnet_scan_state["results"].sort(key=lambda x: [int(p) for p in x["ip"].split(".")])
        subnet_scan_state["running"] = False

    threading.Thread(target=_coord, daemon=True).start()
# =====================================================================
# 6. ВСТРОЕННЫЙ WEB-ИНТЕРФЕЙС (HTML + CSS + JS)
# =====================================================================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>vmPingRUS v6.1 — Enterprise Web NOC</title>
<style>
:root {
  --bg-main: #11111b;
  --bg-panel: #1e1e2e;
  --bg-card: #181825;
  --bg-input: #313244;
  --border: #313244;
  --fg-main: #cdd6f4;
  --fg-dim: #a6adc8;
  --accent: #89b4fa;
  --ok: #a6e3a1;
  --ok-bg: #193326;
  --warn: #f9e2af;
  --warn-bg: #3b3319;
  --down: #f38ba8;
  --down-bg: #451a26;
  --dep: #cba6f7;
  --dep-bg: #2b213d;
}
body.theme-cyberpunk {
  --bg-main: #090a0f; --bg-panel: #121420; --bg-card: #0d0f18; --bg-input: #1b1f33;
  --border: #2b3252; --fg-main: #e0e6ff; --fg-dim: #7f8bb3; --accent: #00f0ff;
  --ok: #00ff9f; --ok-bg: #082e20; --warn: #ffd300; --warn-bg: #383006;
  --down: #ff0055; --down-bg: #40071b; --dep: #b829ff; --dep-bg: #280a38;
}
body.theme-matrix {
  --bg-main: #000000; --bg-panel: #0a0f0a; --bg-card: #050805; --bg-input: #111f11;
  --border: #1b3b1b; --fg-main: #00ff41; --fg-dim: #008f11; --accent: #00ff41;
  --ok: #00ff41; --ok-bg: #072907; --warn: #ccff00; --warn-bg: #242e04;
  --down: #ff2a2a; --down-bg: #360505; --dep: #00ccaa; --dep-bg: #052620;
}
body.theme-light {
  --bg-main: #eef2f6; --bg-panel: #ffffff; --bg-card: #ffffff; --bg-input: #e2e8f0;
  --border: #cbd5e1; --fg-main: #0f172a; --fg-dim: #475569; --accent: #2563eb;
  --ok: #16a34a; --ok-bg: #dcfce7; --warn: #d97706; --warn-bg: #fef08a;
  --down: #dc2626; --down-bg: #fecaca; --dep: #7c3aed; --dep-bg: #ede9fe;
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 0;
  background: var(--bg-main); color: var(--fg-main);
  font-family: 'DejaVu Sans', system-ui, -apple-system, sans-serif;
  user-select: none;
}
.toolbar {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
  background: var(--bg-panel); padding: 10px 14px;
  border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 50;
}
.toolbar input[type="text"] {
  background: var(--bg-input); color: var(--fg-main); border: 1px solid var(--border);
  padding: 6px 10px; border-radius: 5px; font-size: 13px; width: 210px; outline: none;
}
.toolbar input[type="text"]:focus { border-color: var(--accent); }
button {
  background: var(--bg-input); color: var(--fg-main); border: none;
  padding: 6px 11px; border-radius: 5px; font-size: 12px; font-weight: bold;
  cursor: pointer; transition: opacity 0.15s;
}
button:hover { opacity: 0.85; }
button.accent { background: var(--accent); color: var(--bg-main); }
button.ok { background: var(--ok); color: var(--bg-main); }
button.down { background: var(--down); color: var(--bg-main); }
button.warn { background: var(--warn); color: var(--bg-main); }

.subbar {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  background: var(--bg-card); margin: 8px 12px 0 12px; padding: 7px 12px;
  border-radius: 6px; border: 1px solid var(--border); gap: 10px; font-size: 12px;
}
.counters span { margin-right: 12px; font-weight: bold; }
.filters { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
.filters button.active { background: var(--accent); color: var(--bg-main); }
select, input[type="number"] {
  background: var(--bg-input); color: var(--fg-main); border: 1px solid var(--border);
  padding: 4px 8px; border-radius: 4px; font-size: 12px;
}

.grid {
  display: grid; gap: 10px; padding: 10px 12px 40px 12px;
  grid-template-columns: repeat(3, minmax(0, 1fr));
}
.card {
  background: var(--bg-card); border: 1px solid var(--border); border-radius: 7px;
  display: flex; flex-direction: column; overflow: hidden; transition: border-color 0.15s;
}
.card.selected { border: 2px solid var(--accent); }
.card.tint-loss_green { background: var(--ok-bg); }
.card.tint-warn { background: var(--warn-bg); }
.card.tint-down { background: var(--down-bg); }
.card.tint-dep_down { background: var(--dep-bg); }

.card-hdr {
  display: flex; align-items: center; justify-content: space-between;
  padding: 6px 10px; background: var(--bg-panel); font-weight: bold; font-size: 13px;
}
.card.state-loss_green .card-hdr { background: var(--ok-bg); color: var(--ok); }
.card.state-warn .card-hdr { background: var(--warn-bg); color: var(--warn); }
.card.state-down .card-hdr { background: var(--down-bg); color: var(--down); }
.card.state-dep_down .card-hdr { background: var(--dep-bg); color: var(--dep); }

.hdr-left { display: flex; align-items: center; gap: 6px; overflow: hidden; white-space: nowrap; }
.dot { font-size: 14px; color: var(--ok); }
.state-warn .dot { color: var(--warn); }
.state-down .dot { color: var(--down); }
.state-dep_down .dot { color: var(--dep); }
.state-paused .dot { color: var(--fg-dim); }
.ip-sub { font-family: monospace; font-size: 11px; color: var(--fg-dim); font-weight: normal; }
.hdr-actions { display: flex; align-items: center; gap: 6px; }
.icon-btn { cursor: pointer; padding: 2px 4px; border-radius: 3px; font-size: 13px; }
.icon-btn:hover { background: rgba(255,255,255,0.1); }

.card-dev {
  display: flex; justify-content: space-between; align-items: center;
  padding: 4px 10px 0 10px; font-size: 11px; color: var(--fg-dim);
}
.grp-badge { color: var(--accent); font-weight: bold; font-size: 10px; }
.card-meta { padding: 2px 10px 0 10px; font-size: 10px; font-family: monospace; color: var(--warn); }
.card-stats {
  display: flex; justify-content: space-between; padding: 4px 10px;
  font-family: monospace; font-size: 11px;
}
.spark-wrap { padding: 0 10px 4px 10px; }
.spark-wrap svg { width: 100%; height: 38px; background: rgba(0,0,0,0.22); border-radius: 4px; display: block; }
.card-log {
  margin: 0 10px 8px 10px; padding: 6px; height: 92px; overflow-y: auto;
  background: var(--bg-main); border-radius: 4px; font-family: monospace;
  font-size: 11px; line-height: 1.35; color: var(--fg-dim); user-select: text;
}
.card-log div.fail { color: var(--down); }
.card-log div.ok { color: var(--ok); }

.ctx-menu {
  position: fixed; z-index: 999; background: var(--bg-panel); border: 1px solid var(--border);
  border-radius: 6px; box-shadow: 0 8px 24px rgba(0,0,0,0.5); padding: 5px 0; min-width: 240px;
  display: none; font-size: 12px;
}
.ctx-item { padding: 7px 14px; cursor: pointer; display: flex; align-items: center; gap: 8px; }
.ctx-item:hover { background: var(--accent); color: var(--bg-main); }
.ctx-sep { height: 1px; background: var(--border); margin: 4px 0; }

.modal-bg {
  position: fixed; inset: 0; background: rgba(0,0,0,0.65); z-index: 200;
  display: none; align-items: center; justify-content: center;
}
.modal {
  background: var(--bg-panel); border: 1px solid var(--border); border-radius: 8px;
  width: 92%; max-width: 960px; max-height: 88vh; display: flex; flex-direction: column;
  box-shadow: 0 12px 32px rgba(0,0,0,0.6);
}
.modal-hdr {
  padding: 12px 16px; border-bottom: 1px solid var(--border);
  display: flex; justify-content: space-between; align-items: center; font-weight: bold;
}
.modal-body { padding: 14px 16px; overflow-y: auto; flex: 1; font-size: 13px; }
.modal-ftr { padding: 10px 16px; border-top: 1px solid var(--border); display: flex; justify-content: flex-end; gap: 8px; }

table.tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
table.tbl th, table.tbl td { padding: 7px 10px; border-bottom: 1px solid var(--border); text-align: left; }
table.tbl th { background: var(--bg-card); position: sticky; top: 0; }
table.tbl tr:hover { background: rgba(255,255,255,0.04); }

.tabs { display: flex; gap: 6px; margin-bottom: 12px; }
.tabs button.active { background: var(--accent); color: var(--bg-main); }
pre.term-out {
  background: var(--bg-main); padding: 12px; border-radius: 6px;
  font-family: monospace; font-size: 12px; white-space: pre-wrap; max-height: 360px; overflow-y: auto;
  user-select: text;
}
.form-row { display: flex; justify-content: space-between; align-items: center; padding: 6px 0; border-bottom: 1px solid rgba(255,255,255,0.05); }
#topoCanvas { background: var(--bg-main); border-radius: 6px; border: 1px solid var(--border); cursor: grab; display: block; width: 100%; height: 500px; }
</style>
</head>
<body>

<div class="toolbar">
  <b>Host / IP[:Port]:</b>
  <input type="text" id="inpHost" placeholder="10.21.89.19 или 10.21.89.19:80" onkeydown="if(event.key==='Enter') addHosts()">
  <button class="accent" onclick="addHosts()">+ Добавить</button>
  <button onclick="document.getElementById('fileImport').click()">📂 Импорт</button>
  <input type="file" id="fileImport" style="display:none" accept=".txt" onchange="importTxt(this)">
  <button class="ok" onclick="api('start')">▶ Старт</button>
  <button class="down" onclick="api('stop')">⏹ Стоп</button>
  <button class="accent" onclick="openTopology()">🗺 Карта</button>
  <button class="warn" onclick="openLogs()">📊 Логи</button>
  <button class="ok" onclick="window.open('/api/shift_report', '_blank')">📋 Отчёт за смену</button>
  <button class="accent" onclick="openSettings()">⚙ Настройки</button>
  <button onclick="saveWorkspaceFile()">💾 Скачать профиль</button>
  <button onclick="document.getElementById('fileWs').click()">📂 Загрузить профиль</button>
  <input type="file" id="fileWs" style="display:none" accept=".json" onchange="loadWorkspaceFile(this)">
  <button onclick="api('clear_all')">🧹 Очистить</button>
  <button onclick="if(confirm('Удалить все карточки?')) api('remove_all')">🗑 Удалить всё</button>
  <button onclick="window.open('/api/export_csv', '_blank')">📥 CSV</button>
</div>

<div class="subbar">
  <div class="counters">
    <span id="cntTotal">Всего: 0</span>
    <span id="cntUp" style="color:var(--ok)">🟢 В сети: 0</span>
    <span id="cntWarn" style="color:var(--warn)">🟡 Потери: 0</span>
    <span id="cntDown" style="color:var(--down)">🔴 Авария: 0</span>
    <label style="margin-left:10px; cursor:pointer"><input type="checkbox" id="chkFloat" onchange="toggleQuickCfg('auto_float_alerts', this.checked)"> ⬆ Аварии наверх</label>
    <label style="margin-left:10px; cursor:pointer"><input type="checkbox" id="chkCompact" onchange="toggleQuickCfg('compact_mode', this.checked)"> ⊞ Компактная плитка</label>
  </div>
  <div class="filters">
    <button id="flt-all" class="active" onclick="setFilter('all')">🌐 Все</button>
    <button id="flt-problems" onclick="setFilter('problems')">🚨 Проблемные</button>
    <button id="flt-voip" onclick="setFilter('voip')">☎ Телефония</button>
    <button id="flt-network" onclick="setFilter('network')">🔀 Сеть</button>
    <button id="flt-server" onclick="setFilter('server')">🖥 Серверы/ПК</button>
    <select id="grpSelect" onchange="renderGrid()"><option value="__all__">Все группы</option></select>
    <span>Колонок: <input type="number" id="inpCols" min="1" max="8" value="3" style="width:48px" onchange="changeCols(this.value)"></span>
  </div>
</div>

<div id="grid" class="grid" onclick="if(event.target===this){selectedHosts.clear(); renderGrid();}"></div>

<div id="ctxMenu" class="ctx-menu"></div>

<div id="modalBg" class="modal-bg" onclick="if(event.target===this) closeModal()">
  <div class="modal">
    <div class="modal-hdr">
      <span id="modalTitle">Окно</span>
      <button onclick="closeModal()">✖</button>
    </div>
    <div id="modalBody" class="modal-body"></div>
    <div id="modalFtr" class="modal-ftr"></div>
  </div>
</div>

<script>
let appState = { nodes: [], outages: [], events: [], raw_logs: [], config: {}, running: false, sound_seq: 0 };
let selectedHosts = new Set();
let activeFilter = 'all';
let lastSoundSeq = -1;
let ctxTargetHost = null;

function playBrowserBeep() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'sawtooth';
    osc.frequency.setValueAtTime(520, ctx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(280, ctx.currentTime + 0.35);
    gain.gain.setValueAtTime(0.18, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.36);
    osc.connect(gain); gain.connect(ctx.destination);
    osc.start(); osc.stop(ctx.currentTime + 0.37);
  } catch (e) {}
}

async function api(action, payload = {}) {
  const res = await fetch('/api/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  const data = await res.json();
  await fetchState();
  return data;
}

async function fetchState() {
  try {
    const res = await fetch('/api/state');
    appState = await res.json();
    if (lastSoundSeq === -1) lastSoundSeq = appState.sound_seq;
    if (appState.sound_seq > lastSoundSeq) {
      lastSoundSeq = appState.sound_seq;
      if (appState.config.sound_enabled) playBrowserBeep();
    }
    applyThemeAndControls();
    renderGrid();
  } catch (e) {}
}

function applyThemeAndControls() {
  const c = appState.config;
  document.body.className = '';
  if (c.theme === 'cyberpunk') document.body.classList.add('theme-cyberpunk');
  else if (c.theme === 'matrix') document.body.classList.add('theme-matrix');
  else if (c.theme === 'light') document.body.classList.add('theme-light');

  document.getElementById('chkFloat').checked = !!c.auto_float_alerts;
  document.getElementById('chkCompact').checked = !!c.compact_mode;
  document.getElementById('inpCols').value = c.cols || 3;
  document.getElementById('grid').style.gridTemplateColumns = `repeat(${c.cols || 3}, minmax(0, 1fr))`;

  const sel = document.getElementById('grpSelect');
  const curVal = sel.value;
  const groups = [...new Set(appState.nodes.map(n => n.group_tag).filter(Boolean))].sort();
  sel.innerHTML = '<option value="__all__">Все группы</option>' + groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join('');
  if ([...sel.options].some(o => o.value === curVal)) sel.value = curVal;
}

function esc(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function buildSparklineSVG(history, highMs) {
  if (!history || history.length === 0) {
    return `<svg viewBox="0 0 300 38"><text x="150" y="22" fill="#888" font-size="10" text-anchor="middle">Ожидание данных...</text></svg>`;
  }
  const rtts = history.filter(p => p.ok && p.rtt !== null).map(p => p.rtt);
  const maxRtt = Math.max((rtts.length ? Math.max(...rtts) : 50) * 1.2, 10);
  const maxSlots = Math.max(15, appState.config.history_size || 40);
  const stepX = 300 / Math.max(1, maxSlots - 1);
  const startX = 300 - (history.length - 1) * stepX;

  let lines = '';
  let pts = [];
  history.forEach((p, idx) => {
    const x = startX + idx * stepX;
    if (p.ok && p.rtt !== null) {
      const y = 34 - Math.min(1, p.rtt / maxRtt) * 28;
      pts.push({ x, y, ok: true, rtt: p.rtt });
    } else {
      lines += `<line x1="${x.toFixed(1)}" y1="2" x2="${x.toFixed(1)}" y2="36" stroke="#f38ba8" stroke-width="2"/>`;
      pts.push({ x, y: 35, ok: false, rtt: null });
    }
  });

  for (let i = 0; i < pts.length - 1; i++) {
    if (pts[i].ok && pts[i+1].ok) {
      const col = (pts[i].rtt > highMs || pts[i+1].rtt > highMs) ? '#f9e2af' : '#a6e3a1';
      lines += `<line x1="${pts[i].x.toFixed(1)}" y1="${pts[i].y.toFixed(1)}" x2="${pts[i+1].x.toFixed(1)}" y2="${pts[i+1].y.toFixed(1)}" stroke="${col}" stroke-width="2"/>`;
    }
  }
  lines += `<text x="4" y="10" fill="#999" font-size="8" font-family="monospace">max:${Math.round(maxRtt)}ms</text>`;
  return `<svg viewBox="0 0 300 38" preserveAspectRatio="none">${lines}</svg>`;
}

function renderGrid() {
  const nodes = appState.nodes;
  const total = nodes.length;
  const upC = nodes.filter(n => n.state === 'ok' || n.state === 'loss_green').length;
  const warnC = nodes.filter(n => n.state === 'warn').length;
  const downC = nodes.filter(n => n.state === 'down').length;

  document.getElementById('cntTotal').textContent = `Всего: ${total}`;
  document.getElementById('cntUp').textContent = `🟢 В сети: ${upC}`;
  document.getElementById('cntWarn').textContent = `🟡 Потери: ${warnC}`;
  document.getElementById('cntDown').textContent = `🔴 Авария: ${downC}`;

  const grpFilter = document.getElementById('grpSelect').value;
  let visible = nodes.filter(n => {
    if (grpFilter !== '__all__' && n.group_tag !== grpFilter) return false;
    if (activeFilter === 'all') return true;
    if (activeFilter === 'problems') return ['down', 'dep_down', 'warn', 'loss_green'].includes(n.state);
    return (n.device_info && n.device_info.category === activeFilter);
  });

  if (appState.config.auto_float_alerts) {
    const prio = { down: 0, dep_down: 1, warn: 2, loss_green: 3 };
    visible = [...visible].sort((a, b) => (prio[a.state] ?? 4) - (prio[b.state] ?? 4));
  }

  const grid = document.getElementById('grid');
  const fullTint = !!appState.config.full_card_tint;
  const showGraphs = !!appState.config.show_graphs;
  const showStats = !!appState.config.show_stats_bar;
  const compact = !!appState.config.compact_mode;

  grid.innerHTML = visible.map(n => {
    const isSel = selectedHosts.has(n.host) ? 'selected' : '';
    const tintCls = fullTint ? `tint-${n.state}` : '';
    const dev = n.device_info || {};
    const portTag = n.target_port ? `[TCP:${n.target_port}] ` : '';
    const devParts = [`${portTag}${dev.icon || '🖥'} ${dev.device_type || ''}`];
    if (dev.vendor) devParts.push(dev.vendor);
    if (dev.mac) devParts.push(dev.mac);
    else if (dev.hostname) devParts.push(dev.hostname);

    let metaParts = [];
    if (n.parent_host) metaParts.push(`🔗 Зависит от: ${n.parent_host}`);
    if (n.snmp_uptime_str) metaParts.push(`${n.reboot_detected ? '🔄 РЕБУТ! Uptime:' : '⏱ Uptime:'} ${n.snmp_uptime_str}`);
    if (n.mac_spoof_alert) metaParts.push(`⚠ СМЕНА MAC!`);

    const slaCol = n.sla >= 98 ? 'var(--ok)' : (n.sla >= 90 ? 'var(--warn)' : 'var(--down)');
    const rttTxt = n.avg_rtt !== null ? `Avg: ${n.avg_rtt}ms | Jit: ${n.jitter}ms` : 'Avg: - | Jit: -';

    const logLines = (n.logs || []).slice(-25).map(l => {
      const cls = l.includes('FAIL') ? 'fail' : 'ok';
      return `<div class="${cls}">${esc(l)}</div>`;
    }).join('');

    return `
      <div class="card state-${n.state} ${tintCls} ${isSel}"
           onclick="onCardClick(event, '${esc(n.host)}')"
           oncontextmenu="openCtxMenu(event, '${esc(n.host)}')">
        <div class="card-hdr">
          <div class="hdr-left">
            <span class="dot">●</span>
            <span>${esc(n.display_name)}${n.muted ? ' [MUTE]' : ''}${n.paused ? ' (ПАУЗА)' : ''}</span>
            ${n.display_name !== n.host ? `<span class="ip-sub">[${esc(n.host)}]</span>` : ''}
          </div>
          <div class="hdr-actions">
            <span class="icon-btn" title="Паспорт / Заметки" style="color:${n.notes ? 'var(--accent)' : 'inherit'}" onclick="event.stopPropagation(); openNotes('${esc(n.host)}')">📝</span>
            <span class="icon-btn" title="Звук (M)" onclick="event.stopPropagation(); api('toggle_mute', {host:'${esc(n.host)}'})">${n.muted ? '🔇' : '🔊'}</span>
            <span class="icon-btn" title="Меню" onclick="event.stopPropagation(); openCtxMenu(event, '${esc(n.host)}')">⋮</span>
          </div>
        </div>
        <div class="card-dev">
          <span>${esc(devParts.join(' | '))}</span>
          <span class="grp-badge">[${esc(n.group_tag)}]</span>
        </div>
        ${metaParts.length ? `<div class="card-meta">${esc(metaParts.join(' | '))}</div>` : ''}
        ${showStats ? `<div class="card-stats"><b style="color:${slaCol}">SLA: ${n.sla}%</b><span>${rttTxt}</span></div>` : ''}
        ${showGraphs ? `<div class="spark-wrap">${buildSparklineSVG(n.history, appState.config.high_rtt_ms || 150)}</div>` : ''}
        ${!compact ? `<div class="card-log" id="log-${esc(n.host)}">${logLines}</div>` : ''}
      </div>
    `;
  }).join('');

  visible.forEach(n => {
    const el = document.getElementById('log-' + n.host);
    if (el) el.scrollTop = el.scrollHeight;
  });
}

function onCardClick(ev, host) {
  ev.stopPropagation();
  if (ev.ctrlKey || ev.metaKey) {
    if (selectedHosts.has(host)) selectedHosts.delete(host);
    else selectedHosts.add(host);
  } else {
    selectedHosts.clear();
    selectedHosts.add(host);
  }
  renderGrid();
}

function setFilter(f) {
  activeFilter = f;
  ['all', 'problems', 'voip', 'network', 'server'].forEach(k => {
    document.getElementById('flt-' + k).classList.toggle('active', k === f);
  });
  renderGrid();
}

function addHosts() {
  const inp = document.getElementById('inpHost');
  const val = inp.value.trim();
  if (!val) return;
  inp.value = '';
  api('add_hosts', { raw: val });
}

function toggleQuickCfg(key, val) {
  api('update_config', { [key]: val });
}

function changeCols(val) {
  api('update_config', { cols: parseInt(val, 10) || 3 });
}

document.addEventListener('keydown', (e) => {
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;
  const k = e.key.toLowerCase();
  if (k === 'm' || k === 'ь') {
    if (selectedHosts.size > 0) api('bulk_mute', { hosts: [...selectedHosts] });
  } else if (e.code === 'Space') {
    if (selectedHosts.size > 0) {
      e.preventDefault();
      api('bulk_pause', { hosts: [...selectedHosts] });
    }
  } else if (e.key === 'Delete') {
    if (selectedHosts.size > 0) {
      api('bulk_remove', { hosts: [...selectedHosts] });
      selectedHosts.clear();
    }
  } else if ((e.ctrlKey || e.metaKey) && (k === 'a' || k === 'ф')) {
    e.preventDefault();
    appState.nodes.forEach(n => selectedHosts.add(n.host));
    renderGrid();
  } else if (e.key === 'Escape') {
    selectedHosts.clear();
    closeCtxMenu();
    closeModal();
    renderGrid();
  }
});

function openCtxMenu(ev, host) {
  ev.preventDefault();
  ev.stopPropagation();
  ctxTargetHost = host;
  const n = appState.nodes.find(x => x.host === host);
  if (!n) return;

  const menu = document.getElementById('ctxMenu');
  menu.innerHTML = `
    <div class="ctx-item" onclick="renameHost('${esc(host)}')">✏ Переименовать (только имя)</div>
    <div class="ctx-item" onclick="openNotes('${esc(host)}')">📝 Паспорт / Заметки (Runbook)</div>
    <div class="ctx-item" onclick="setGroup('${esc(host)}')">🏷 Задать группу / тег</div>
    <div class="ctx-item" onclick="openParentModal('${esc(host)}')">🔗 Указать родительский узел</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="api('toggle_mute', {host:'${esc(host)}'}); closeCtxMenu()">🔇 Вкл / Выкл звук (M)</div>
    <div class="ctx-item" onclick="api('toggle_pause', {host:'${esc(host)}'}); closeCtxMenu()">⏸ Пауза / Продолжить (Space)</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="connectSsh('${esc(host)}')">💻 Подключиться по SSH (с логином)</div>
    <div class="ctx-item" onclick="api('telnet', {host:'${esc(host)}'}); closeCtxMenu()">🔌 Подключиться по Telnet</div>
    <div class="ctx-item" onclick="window.open('http://${esc(n.clean_host)}', '_blank'); closeCtxMenu()">🌐 Открыть Web (HTTP)</div>
    <div class="ctx-item" onclick="window.open('https://${esc(n.clean_host)}', '_blank'); closeCtxMenu()">🔒 Открыть Web (HTTPS)</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="openSubnetScanner('${esc(n.device_info?.ip || n.clean_host)}')">📡 Сканировать подсеть (.1 - .254)</div>
    <div class="ctx-item" onclick="openNetTool('mtr', '${esc(n.clean_host)}', '${esc(n.display_name)}')">📈 Диагностика трассы (MTR)</div>
    <div class="ctx-item" onclick="openPortScanner('${esc(n.clean_host)}', '${esc(n.display_name)}')">🔍 Сканер портов (TCP)</div>
    <div class="ctx-item" onclick="openNetTool('traceroute', '${esc(n.clean_host)}', '${esc(n.display_name)}')">🛤 Трассировка (Traceroute)</div>
    <div class="ctx-item" onclick="api('redetect', {host:'${esc(host)}'}); closeCtxMenu()">🔄 Переопределить устройство / MAC</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="api('clear_card', {host:'${esc(host)}'}); closeCtxMenu()">🧹 Очистить окно и статистику</div>
    <div class="ctx-item" style="color:var(--down)" onclick="api('remove_host', {host:'${esc(host)}'}); closeCtxMenu()">🗑 Удалить карточку</div>
  `;
  menu.style.display = 'block';
  menu.style.left = Math.min(ev.clientX, window.innerWidth - 260) + 'px';
  menu.style.top = Math.min(ev.clientY, window.innerHeight - 420) + 'px';
}

function closeCtxMenu() {
  document.getElementById('ctxMenu').style.display = 'none';
}
document.addEventListener('click', closeCtxMenu);

function renameHost(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const val = prompt(`Отображаемое имя для ${host}:`, n ? n.display_name : host);
  if (val && val.trim()) api('update_node', { host, display_name: val.trim() });
}

function setGroup(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const val = prompt(`Группа / тег для ${host}:`, n ? n.group_tag : 'Общая');
  if (val && val.trim()) api('update_node', { host, group_tag: val.trim() });
}

function connectSsh(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const user = prompt(`Введите имя пользователя для SSH (${n ? n.clean_host : host}):`, n ? n.ssh_user : 'root');
  if (user && user.trim()) {
    api('ssh', { host, user: user.trim() });
  }
}

function showModal(title, bodyHtml, ftrHtml = '') {
  document.getElementById('modalTitle').textContent = title;
  document.getElementById('modalBody').innerHTML = bodyHtml;
  document.getElementById('modalFtr').innerHTML = ftrHtml;
  document.getElementById('modalBg').style.display = 'flex';
}
function closeModal() {
  document.getElementById('modalBg').style.display = 'none';
}

function openNotes(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  showModal(
    `📝 Паспорт / Заметки — ${n.display_name} (${host})`,
    `<p>Стойка, этаж, порт коммутатора, контакты ответственного, инструкции при сбое:</p>
     <textarea id="txtNotes" style="width:100%; height:180px; background:var(--bg-main); color:var(--fg-main); border:1px solid var(--border); border-radius:6px; padding:10px; font-family:inherit;">${esc(n.notes)}</textarea>`,
    `<button onclick="closeModal()">Отмена</button>
     <button class="ok" onclick="api('update_node', {host:'${esc(host)}', notes: document.getElementById('txtNotes').value}); closeModal()">✔ Сохранить</button>`
  );
}

function openParentModal(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const opts = appState.nodes.filter(x => x.host !== host).map(x =>
    `<option value="${esc(x.host)}" ${n.parent_host === x.host ? 'selected' : ''}>${esc(x.host)} — ${esc(x.display_name)}</option>`
  ).join('');
  showModal(
    `🔗 Родительский узел (Шлюз) для ${n.display_name}`,
    `<p>При падении вышестоящего узла эта карточка получит статус зависимости и не будет поднимать ложную тревогу:</p>
     <select id="selParent" style="width:100%; padding:8px; font-size:13px;">
       <option value="">(Нет зависимости)</option>${opts}
     </select>`,
    `<button onclick="closeModal()">Отмена</button>
     <button class="ok" onclick="api('update_node', {host:'${esc(host)}', parent_host: document.getElementById('selParent').value}); closeModal()">✔ Применить</button>`
  );
}

let scanPollTimer = null;
function openSubnetScanner(baseIp) {
  closeCtxMenu();
  const parts = baseIp.split('.');
  const prefix = parts.length === 4 ? `${parts[0]}.${parts[1]}.${parts[2]}` : '192.168.1';
  showModal(
    `📡 Сканер диапазона подсети (/24)`,
    `<div style="display:flex; gap:8px; align-items:center; margin-bottom:12px;">
       Подсеть: <input type="text" id="scanPrefix" value="${esc(prefix)}" style="width:130px; padding:5px; background:var(--bg-input); color:var(--fg-main); border:1px solid var(--border);">
       от <input type="number" id="scanStart" value="1" min="1" max="254" style="width:55px">
       до <input type="number" id="scanEnd" value="254" min="1" max="254" style="width:55px">
       <button class="accent" onclick="triggerSubnetScan()">▶ Сканировать</button>
       <span id="scanStatus" style="margin-left:auto; color:var(--fg-dim)"></span>
     </div>
     <div style="max-height:340px; overflow-y:auto;">
       <table class="tbl">
         <thead><tr><th><input type="checkbox" id="scanChkAll" onclick="document.querySelectorAll('.scan-chk').forEach(c=>c.checked=this.checked)"></th><th>IP-адрес</th><th>RTT</th><th>Hostname</th><th>MAC</th><th>Вендор</th></tr></thead>
         <tbody id="scanTbody"></tbody>
       </table>
     </div>`,
    `<button class="ok" onclick="addScannedSelected()">➕ Добавить отмеченные</button>
     <button class="accent" onclick="addScannedAll()">📥 Добавить ВСЕ найденные</button>
     <button onclick="closeModal()">Закрыть</button>`
  );
  triggerSubnetScan();
}

async function triggerSubnetScan() {
  const prefix = document.getElementById('scanPrefix').value.trim();
  const s = parseInt(document.getElementById('scanStart').value, 10) || 1;
  const e = parseInt(document.getElementById('scanEnd').value, 10) || 254;
  await fetch('/api/subnet_scan_start', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ prefix, start: s, end: e })
  });
  if (scanPollTimer) clearInterval(scanPollTimer);
  scanPollTimer = setInterval(pollSubnetScan, 600);
}

async function pollSubnetScan() {
  const tbody = document.getElementById('scanTbody');
  if (!tbody) { clearInterval(scanPollTimer); return; }
  const res = await fetch('/api/subnet_scan_status');
  const st = await res.json();
  document.getElementById('scanStatus').textContent = st.running
    ? `Проверка: ${st.done}/${st.total} | Найдено: ${st.results.length}`
    : `Готово! Активных узлов: ${st.results.length}`;
  tbody.innerHTML = st.results.map(r => `
    <tr>
      <td><input type="checkbox" class="scan-chk" data-ip="${esc(r.ip)}" data-name="${esc(r.hostname || r.vendor || r.ip)}"></td>
      <td><b>${esc(r.ip)}</b></td>
      <td>${r.rtt} мс</td>
      <td>${esc(r.hostname)}</td>
      <td><code>${esc(r.mac)}</code></td>
      <td>${esc(r.vendor)}</td>
    </tr>
  `).join('');
  if (!st.running) clearInterval(scanPollTimer);
}

function addScannedSelected() {
  const items = [...document.querySelectorAll('.scan-chk:checked')].map(c => ({ host: c.dataset.ip, name: c.dataset.name }));
  if (!items.length) return alert('Отметьте нужные IP галочками.');
  api('add_bulk_named', { items });
  closeModal();
}

function addScannedAll() {
  const items = [...document.querySelectorAll('.scan-chk')].map(c => ({ host: c.dataset.ip, name: c.dataset.name }));
  if (!items.length) return;
  api('add_bulk_named', { items });
  closeModal();
}

function openPortScanner(host, name) {
  closeCtxMenu();
  showModal(
    `🔍 Сканер TCP портов — ${name} (${host})`,
    `<div style="display:flex; gap:8px; margin-bottom:10px;">
       <input type="text" id="portsList" value="21, 22, 23, 25, 53, 80, 110, 143, 161, 443, 445, 554, 3306, 3389, 5060, 5432, 8080, 8443, 9100" style="flex:1; padding:6px; background:var(--bg-input); color:var(--fg-main); border:1px solid var(--border);">
       <button class="accent" onclick="runPortScan('${esc(host)}')">▶ Сканировать</button>
     </div>
     <pre id="toolOut" class="term-out">Нажмите «Сканировать»...</pre>`,
    `<button onclick="closeModal()">Закрыть</button>`
  );
  runPortScan(host);
}

async function runPortScan(host) {
  const ports = document.getElementById('portsList').value;
  document.getElementById('toolOut').textContent = `Сканирование ${host}...\n`;
  const res = await fetch('/api/port_scan', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ host, ports })
  });
  const data = await res.json();
  document.getElementById('toolOut').textContent = data.output;
}

async function openNetTool(tool, host, name) {
  closeCtxMenu();
  showModal(
    `${tool === 'mtr' ? '📈 MTR диагностика' : '🛤 Traceroute'} — ${name} (${host})`,
    `<pre id="toolOut" class="term-out">Выполнение ${tool} до ${host}, подождите 5–10 секунд...</pre>`,
    `<button onclick="closeModal()">Закрыть</button>`
  );
  const res = await fetch('/api/net_tool', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ tool, host })
  });
  const data = await res.json();
  const outEl = document.getElementById('toolOut');
  if (outEl) outEl.textContent = data.output;
}

let activeLogTab = 'outages';
function openLogs() {
  showModal(
    `📊 Журнал доступности, простоев и событий`,
    `<div style="display:flex; gap:10px; align-items:center; margin-bottom:10px;">
       <input type="text" id="logFilterHost" placeholder="Фильтр по хосту / IP..." oninput="renderLogsTab()" style="padding:5px 8px; background:var(--bg-input); color:var(--fg-main); border:1px solid var(--border);">
       <div class="tabs" style="margin:0;">
         <button id="ltab-outages" class="active" onclick="switchLogTab('outages')">⚡ Сводка сбоев (Упал → Восстановился)</button>
         <button id="ltab-events" onclick="switchLogTab('events')">🔔 События (Статусы / MAC / Ребуты)</button>
         <button id="ltab-raw" onclick="switchLogTab('raw')">📜 Сырой поток</button>
       </div>
     </div>
     <div id="logTabContent" style="max-height:420px; overflow-y:auto;"></div>`,
    `<button onclick="closeModal()">Закрыть</button>`
  );
  renderLogsTab();
}

function switchLogTab(t) {
  activeLogTab = t;
  ['outages', 'events', 'raw'].forEach(k => document.getElementById('ltab-' + k).classList.toggle('active', k === t));
  renderLogsTab();
}

function renderLogsTab() {
  const f = (document.getElementById('logFilterHost')?.value || '').toLowerCase();
  const box = document.getElementById('logTabContent');
  if (!box) return;

  if (activeLogTab === 'outages') {
    const rows = appState.outages.filter(r => !f || r.host.toLowerCase().includes(f) || r.display_name.toLowerCase().includes(f));
    box.innerHTML = `<table class="tbl"><thead><tr><th>Состояние</th><th>IP / Хост</th><th>Имя</th><th>Время падения</th><th>Восстановление</th><th>Длительность простоя</th></tr></thead><tbody>` +
      (rows.length ? rows.map(r => `<tr><td>${esc(r.status)}</td><td><code>${esc(r.host)}</code></td><td><b>${esc(r.display_name)}</b></td><td>${esc(r.start_str)}</td><td>${esc(r.end_str)}</td><td><b>${esc(r.duration)}</b></td></tr>`).join('')
      : `<tr><td colspan="6">Сбоев за текущую сессию не зафиксировано.</td></tr>`) + `</tbody></table>`;
  } else if (activeLogTab === 'events') {
    const rows = appState.events.filter(e => !f || e[1].toLowerCase().includes(f) || e[2].toLowerCase().includes(f));
    box.innerHTML = `<table class="tbl"><thead><tr><th>Время</th><th>Событие</th><th>Хост</th><th>Имя</th><th>Детали</th></tr></thead><tbody>` +
      rows.map(e => `<tr><td>${esc(e[0])}</td><td><b>${esc(e[3])}</b></td><td><code>${esc(e[1])}</code></td><td>${esc(e[2])}</td><td>${esc(e[4])}</td></tr>`).join('') + `</tbody></table>`;
  } else {
    const rows = appState.raw_logs.filter(r => !f || r[1].toLowerCase().includes(f));
    box.innerHTML = `<table class="tbl"><thead><tr><th>Время</th><th>Хост</th><th>Статус</th><th>Потери</th><th>RTT (ms)</th></tr></thead><tbody>` +
      rows.map(r => `<tr><td>${esc(r[0])}</td><td><code>${esc(r[1])}</code></td><td>${esc(r[2])}</td><td>${esc(r[3])}</td><td>${Number(r[4]).toFixed(1)}</td></tr>`).join('') + `</tbody></table>`;
  }
}

function openTopology() {
  showModal(
    `🗺 Интерактивная карта топологии (перетаскивайте узлы мышкой)`,
    `<canvas id="topoCanvas" width="900" height="500"></canvas>`,
    `<button class="accent" onclick="autoLayoutTopo()">🔄 Авто-расстановка</button>
     <button onclick="closeModal()">Закрыть</button>`
  );
  initTopoCanvas();
}

function autoLayoutTopo() {
  const n = appState.nodes.length;
  if (!n) return;
  const cols = Math.max(2, Math.ceil(Math.sqrt(n)));
  const updates = appState.nodes.map((node, idx) => ({
    host: node.host,
    map_x: 110 + (idx % cols) * 190,
    map_y: 80 + Math.floor(idx / cols) * 115
  }));
  api('bulk_coords', { updates }).then(drawTopo);
}

let dragNode = null;
function initTopoCanvas() {
  const cvs = document.getElementById('topoCanvas');
  if (!cvs) return;
  if (appState.nodes.some(n => !n.map_x && !n.map_y)) autoLayoutTopo();
  else drawTopo();

  cvs.onmousedown = (e) => {
    const rect = cvs.getBoundingClientRect();
    const x = (e.clientX - rect.left) * (cvs.width / rect.width);
    const y = (e.clientY - rect.top) * (cvs.height / rect.height);
    for (let i = appState.nodes.length - 1; i >= 0; i--) {
      const n = appState.nodes[i];
      if (Math.abs(x - n.map_x) <= 75 && Math.abs(y - n.map_y) <= 25) {
        dragNode = n;
        break;
      }
    }
  };
  cvs.onmousemove = (e) => {
    if (!dragNode) return;
    const rect = cvs.getBoundingClientRect();
    dragNode.map_x = Math.max(80, Math.min(cvs.width - 80, (e.clientX - rect.left) * (cvs.width / rect.width)));
    dragNode.map_y = Math.max(30, Math.min(cvs.height - 30, (e.clientY - rect.top) * (cvs.height / rect.height)));
    drawTopo();
  };
  cvs.onmouseup = () => {
    if (dragNode) {
      api('update_node', { host: dragNode.host, map_x: dragNode.map_x, map_y: dragNode.map_y });
      dragNode = null;
    }
  };
}

function drawTopo() {
  const cvs = document.getElementById('topoCanvas');
  if (!cvs) return;
  const ctx = cvs.getContext('2d');
  ctx.clearRect(0, 0, cvs.width, cvs.height);

  const byHost = {};
  appState.nodes.forEach(n => byHost[n.host] = n);

  appState.nodes.forEach(n => {
    if (n.parent_host && byHost[n.parent_host]) {
      const p = byHost[n.parent_host];
      ctx.beginPath();
      ctx.moveTo(p.map_x, p.map_y);
      ctx.lineTo(n.map_x, n.map_y);
      ctx.strokeStyle = (n.state === 'down' || n.state === 'dep_down') ? '#f38ba8' : '#89b4fa';
      ctx.lineWidth = 2;
      ctx.stroke();
    }
  });

  const colors = {
    ok: ['#193326', '#a6e3a1'], loss_green: ['#193326', '#a6e3a1'],
    warn: ['#3b3319', '#f9e2af'], down: ['#451a26', '#f38ba8'],
    dep_down: ['#2b213d', '#cba6f7'], paused: ['#1e1e2e', '#a6adc8']
  };
  appState.nodes.forEach(n => {
    const [bg, brd] = colors[n.state] || ['#181825', '#89b4fa'];
    ctx.fillStyle = bg;
    ctx.strokeStyle = brd;
    ctx.lineWidth = 2;
    ctx.fillRect(n.map_x - 75, n.map_y - 25, 150, 50);
    ctx.strokeRect(n.map_x - 75, n.map_y - 25, 150, 50);

    ctx.fillStyle = '#ffffff';
    ctx.font = 'bold 11px sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText(`${n.device_info?.icon || '🖥'} ${n.display_name.slice(0, 18)}`, n.map_x, n.map_y - 5);

    ctx.fillStyle = brd;
    ctx.font = '10px monospace';
    ctx.fillText(`${n.host} [${n.state.toUpperCase()}]`, n.map_x, n.map_y + 13);
  });
}

function openSettings() {
  const c = appState.config;
  showModal(
    `⚙ Центр настроек vmPingRUS v6.1`,
    `<div class="form-row"><span>Цветовая тема:</span><select id="cfgTheme">
       <option value="catppuccin" ${c.theme==='catppuccin'?'selected':''}>Catppuccin Dark (NOC)</option>
       <option value="cyberpunk" ${c.theme==='cyberpunk'?'selected':''}>Cyberpunk Neon</option>
       <option value="matrix" ${c.theme==='matrix'?'selected':''}>Matrix Terminal</option>
       <option value="light" ${c.theme==='light'?'selected':''}>Astra Light Pro</option>
     </select></div>
     <div class="form-row"><span>Таймаут пинга (сек):</span><input type="number" id="cfgTimeout" value="${c.ping_timeout_sec}"></div>
     <div class="form-row"><span>Интервал опроса (сек):</span><input type="number" step="0.1" id="cfgInterval" value="${c.round_interval_sec}"></div>
     <div class="form-row"><span>Потерь подряд для ЖЁЛТОГО:</span><input type="number" id="cfgWarn" value="${c.yellow_threshold}"></div>
     <div class="form-row"><span>Потерь подряд для КРАСНОГО:</span><input type="number" id="cfgDown" value="${c.down_threshold}"></div>
     <div class="form-row"><span>Порог высокого пинга (мс):</span><input type="number" id="cfgRtt" value="${c.high_rtt_ms}"></div>
     <div class="form-row"><span>Заливать фон всей карточки при потерях:</span><input type="checkbox" id="cfgTint" ${c.full_card_tint?'checked':''}></div>
     <div class="form-row"><span>Показывать графики (Sparklines):</span><input type="checkbox" id="cfgGraphs" ${c.show_graphs?'checked':''}></div>
     <div class="form-row"><span>Звуковое оповещение:</span><input type="checkbox" id="cfgSound" ${c.sound_enabled?'checked':''}></div>
     <div class="form-row"><span>Push-уведомления ОС (notify-send):</span><input type="checkbox" id="cfgNotify" ${c.os_notifications?'checked':''}></div>
     <div class="form-row"><span>Автоопределение устройств (MAC/OUI):</span><input type="checkbox" id="cfgDetect" ${c.auto_detect_device?'checked':''}></div>
     <div class="form-row"><span>SNMP опрос Uptime (snmpget):</span><input type="checkbox" id="cfgSnmp" ${c.snmp_enabled?'checked':''}></div>
     <div class="form-row"><span>SNMP Community:</span><input type="text" id="cfgComm" value="${esc(c.snmp_community)}"></div>`,
    `<button onclick="closeModal()">Отмена</button>
     <button class="ok" onclick="saveSettings()">✔ Сохранить</button>`
  );
}

function saveSettings() {
  api('update_config', {
    theme: document.getElementById('cfgTheme').value,
    ping_timeout_sec: parseInt(document.getElementById('cfgTimeout').value, 10) || 2,
    round_interval_sec: parseFloat(document.getElementById('cfgInterval').value) || 0.8,
    yellow_threshold: parseInt(document.getElementById('cfgWarn').value, 10) || 1,
    down_threshold: parseInt(document.getElementById('cfgDown').value, 10) || 3,
    high_rtt_ms: parseFloat(document.getElementById('cfgRtt').value) || 150,
    full_card_tint: document.getElementById('cfgTint').checked,
    show_graphs: document.getElementById('cfgGraphs').checked,
    sound_enabled: document.getElementById('cfgSound').checked,
    os_notifications: document.getElementById('cfgNotify').checked,
    auto_detect_device: document.getElementById('cfgDetect').checked,
    snmp_enabled: document.getElementById('cfgSnmp').checked,
    snmp_community: document.getElementById('cfgComm').value.trim() || 'public'
  });
  closeModal();
}

function importTxt(inp) {
  const f = inp.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = () => api('import_txt', { content: r.result });
  r.readAsText(f);
  inp.value = '';
}

async function saveWorkspaceFile() {
  const res = await fetch('/api/workspace_export');
  const blob = await res.blob();
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'vmping_workspace.json';
  a.click();
}

function loadWorkspaceFile(inp) {
  const f = inp.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = () => {
    try {
      const data = JSON.parse(r.result);
      api('workspace_import', data);
    } catch (e) { alert('Некорректный JSON-файл профиля'); }
  };
  r.readAsText(f);
  inp.value = '';
}

setInterval(fetchState, 900);
fetchState();
</script>
</body>
</html>
"""

# =====================================================================
# 7. МНОГОПОТОЧНЫЙ HTTP-СЕРВЕР (СОВМЕСТИМ С PYTHON 3.5+)
# =====================================================================
class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

class NocHttpHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj: Any, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_str: str):
        body = html_str.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            self._send_html(INDEX_HTML)
        elif path == "/api/state":
            self._send_json(noc.get_state_payload())
        elif path == "/api/subnet_scan_status":
            self._send_json(subnet_scan_state)
        elif path == "/api/shift_report":
            self._send_html(noc.generate_shift_html())
        elif path == "/api/workspace_export":
            data = json.dumps(noc.get_workspace_dict(), indent=4, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="vmping_workspace.json"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/api/export_csv":
            lines = ["timestamp,host,status,loss_count,avg_rtt"]
            for r in noc.global_ping_log:
                lines.append("{},{},{},{},{:.1f}".format(r[0], r[1], r[2], r[3], r[4]))
            body = "\n".join(lines).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="vmping_log.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}

        path = urlparse(self.path).path

        if path == "/api/add_hosts":
            items = [x.strip() for x in data.get("raw", "").replace(",", " ").split() if x.strip()]
            for h in items:
                noc.add_host(h)
            self._send_json({"ok": True})

        elif path == "/api/add_bulk_named":
            for it in data.get("items", []):
                noc.add_host(it.get("host", ""), display_name=it.get("name"))
            self._send_json({"ok": True})

        elif path == "/api/import_txt":
            for line in data.get("content", "").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(maxsplit=1)
                noc.add_host(parts[0], display_name=parts[1] if len(parts) > 1 else parts[0])
            self._send_json({"ok": True})

        elif path == "/api/start":
            noc.start()
            self._send_json({"ok": True})

        elif path == "/api/stop":
            noc.stop()
            self._send_json({"ok": True})

        elif path == "/api/clear_all":
            noc.clear_all_stats()
            self._send_json({"ok": True})

        elif path == "/api/remove_all":
            noc.remove_all()
            self._send_json({"ok": True})

        elif path == "/api/remove_host":
            noc.remove_host(data.get("host", ""))
            self._send_json({"ok": True})

        elif path == "/api/clear_card":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
                if n:
                    n.clear_stats()
            self._send_json({"ok": True})

        elif path == "/api/toggle_mute":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
                if n:
                    n.muted = not n.muted
            self._send_json({"ok": True})

        elif path == "/api/toggle_pause":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
                if n:
                    n.paused = not n.paused
            self._send_json({"ok": True})

        elif path == "/api/bulk_mute":
            hosts = data.get("hosts", [])
            with noc.lock:
                targets = [noc.nodes[h] for h in hosts if h in noc.nodes]
                any_unmuted = any(not t.muted for t in targets)
                for t in targets:
                    t.muted = any_unmuted
            self._send_json({"ok": True})

        elif path == "/api/bulk_pause":
            for h in data.get("hosts", []):
                with noc.lock:
                    if h in noc.nodes:
                        noc.nodes[h].paused = not noc.nodes[h].paused
            self._send_json({"ok": True})

        elif path == "/api/bulk_remove":
            for h in data.get("hosts", []):
                noc.remove_host(h)
            self._send_json({"ok": True})

        elif path == "/api/update_node":
            h = data.get("host", "")
            with noc.lock:
                n = noc.nodes.get(h)
                if n:
                    for fld in ("display_name", "group_tag", "parent_host", "notes", "ssh_user", "map_x", "map_y"):
                        if fld in data:
                            setattr(n, fld, data[fld])
            self._send_json({"ok": True})

        elif path == "/api/bulk_coords":
            with noc.lock:
                for u in data.get("updates", []):
                    n = noc.nodes.get(u.get("host", ""))
                    if n:
                        n.map_x = float(u.get("map_x", 0))
                        n.map_y = float(u.get("map_y", 0))
            self._send_json({"ok": True})

        elif path == "/api/redetect":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
            if n:
                n.run_device_detection(reset_mac=True)
            self._send_json({"ok": True})

        elif path == "/api/ssh":
            h = data.get("host", "")
            user = data.get("user", "root")
            with noc.lock:
                n = noc.nodes.get(h)
                if n:
                    n.ssh_user = user
                    clean = n.clean_host
                else:
                    clean, _ = parse_target(h)
            launch_terminal_command("ssh {}@{}".format(user, clean))
            self._send_json({"ok": True})

        elif path == "/api/telnet":
            h = data.get("host", "")
            clean, _ = parse_target(h)
            launch_terminal_command("telnet {}".format(clean))
            self._send_json({"ok": True})

        elif path == "/api/update_config":
            for k, v in data.items():
                cfg.set(k, v)
            cfg.save()
            self._send_json({"ok": True})

        elif path == "/api/workspace_import":
            noc.load_workspace_data(data)
            self._send_json({"ok": True})

        elif path == "/api/subnet_scan_start":
            prefix = data.get("prefix", "192.168.1").strip().rstrip(".")
            s = max(1, min(254, int(data.get("start", 1))))
            e = max(1, min(254, int(data.get("end", 254))))
            if s > e:
                s, e = e, s
            run_subnet_scan_bg(prefix, s, e)
            self._send_json({"ok": True})

        elif path == "/api/port_scan":
            host = data.get("host", "")
            raw_ports = data.get("ports", "")
            ports = []
            for part in raw_ports.split(","):
                part = part.strip()
                if "-" in part:
                    try:
                        a, b = map(int, part.split("-"))
                        ports.extend(range(a, min(b + 1, a + 200)))
                    except ValueError:
                        pass
                elif part.isdigit():
                    ports.append(int(part))
            out_lines = ["Сканирование {} ({} портов)...\n".format(host, len(ports))]
            for p in ports:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.5)
                if s.connect_ex((host, p)) == 0:
                    out_lines.append("[OPEN]   TCP/{}".format(p))
                s.close()
            out_lines.append("\nСканирование завершено.")
            self._send_json({"output": "\n".join(out_lines)})

        elif path == "/api/net_tool":
            tool = data.get("tool", "traceroute")
            host = data.get("host", "")
            if tool == "mtr":
                if not shutil.which("mtr"):
                    self._send_json({"output": "Утилита 'mtr' не установлена в системе."})
                    return
                try:
                    res = subprocess.run(
                        ["mtr", "-r", "-c", "10", "-n", host],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        universal_newlines=True, timeout=25
                    )
                    self._send_json({"output": res.stdout})
                except Exception as e:
                    self._send_json({"output": str(e)})
            else:
                cmd = ["traceroute", "-n", "-w", "2", host] if shutil.which("traceroute") else ["tracepath", "-n", host]
                try:
                    res = subprocess.run(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        universal_newlines=True, timeout=25
                    )
                    self._send_json({"output": res.stdout})
                except Exception as e:
                    self._send_json({"output": str(e)})
        else:
            self.send_error(404)

# =====================================================================
# 8. ТОЧКА ВХОДА И ЗАПУСК БРАУЗЕРА В РЕЖИМЕ ПРИЛОЖЕНИЯ
# =====================================================================
def open_app_browser(url: str):
    for browser in ("chromium", "chromium-browser", "yandex-browser", "google-chrome"):
        if shutil.which(browser):
            try:
                subprocess.Popen([browser, "--app={}".format(url)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except Exception:
                pass
    webbrowser.open(url)

def auto_save_loop():
    while True:
        interval = max(1, int(cfg.get("auto_save_min"))) * 60
        time.sleep(interval)
        try:
            with open(AUTO_SAVE_PATH, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["timestamp", "host", "status", "loss_count", "avg_rtt"])
                for r in noc.global_ping_log:
                    w.writerow(r)
        except Exception:
            pass

def on_exit():
    cfg.save()
    if cfg.get("auto_load_workspace"):
        try:
            noc.save_workspace(DEFAULT_WORKSPACE_PATH)
        except Exception:
            pass
    noc.stop()

atexit.register(on_exit)

if __name__ == "__main__":
    server = ThreadedHTTPServer(("127.0.0.1", 0), NocHttpHandler)
    port = server.server_address[1]
    url = "http://127.0.0.1:{}".format(port)

    threading.Thread(target=auto_save_loop, daemon=True).start()
    print("vmPingRUS v6.1 запущен на {}".format(url))
    print("Для остановки нажмите Ctrl+C или закройте окно.")

    threading.Timer(0.6, lambda: open_app_browser(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nЗавершение работы vmPingRUS...")
        server.shutdown()
# =====================================================================
# 6. ВСТРОЕННЫЙ WEB-ИНТЕРФЕЙС (HTML + CSS + JS)
# =====================================================================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>vmPingRUS v6.1 — Enterprise Web NOC</title>
<style>
:root {
  --bg-main: #11111b;
  --bg-panel: #1e1e2e;
  --bg-card: #181825;
  --bg-input: #313244;
  --border: #313244;
  --fg-main: #cdd6f4;
  --fg-dim: #a6adc8;
  --accent: #89b4fa;
  --ok: #a6e3a1;
  --ok-bg: #193326;
  --warn: #f9e2af;
  --warn-bg: #3b3319;
  --down: #f38ba8;
  --down-bg: #451a26;
  --dep: #cba6f7;
  --dep-bg: #2b213d;
}
body.theme-cyberpunk {
  --bg-main: #090a0f; --bg-panel: #121420; --bg-card: #0d0f18; --bg-input: #1b1f33;
  --border: #2b3252; --fg-main: #e0e6ff; --fg-dim: #7f8bb3; --accent: #00f0ff;
  --ok: #00ff9f; --ok-bg: #082e20; --warn: #ffd300; --warn-bg: #383006;
  --down: #ff0055; --down-bg: #40071b; --dep: #b829ff; --dep-bg: #280a38;
}
body.theme-matrix {
  --bg-main: #000000; --bg-panel: #0a0f0a; --bg-card: #050805; --bg-input: #111f11;
  --border: #1b3b1b; --fg-main: #00ff41; --fg-dim: #008f11; --accent: #00ff41;
  --ok: #00ff41; --ok-bg: #072907; --warn: #ccff00; --warn-bg: #242e04;
  --down: #ff2a2a; --down-bg: #360505; --dep: #00ccaa; --dep-bg: #052620;
}
body.theme-light {
  --bg-main: #eef2f6; --bg-panel: #ffffff; --bg-card: #ffffff; --bg-input: #e2e8f0;
  --border: #cbd5e1; --fg-main: #0f172a; --fg-dim: #475569; --accent: #2563eb;
  --ok: #16a34a; --ok-bg: #dcfce7; --warn: #d97706; --warn-bg: #fef08a;
  --down: #dc2626; --down-bg: #fecaca; --dep: #7c3aed; --dep-bg: #ede9fe;
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 0;
  background: var(--bg-main); color: var(--fg-main);
  font-family: 'DejaVu Sans', system-ui, -apple-system, sans-serif;
  user-select: none;
}
.toolbar {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
  background: var(--bg-panel); padding: 10px 14px;
  border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 50;
}
.toolbar input[type="text"] {
  background: var(--bg-input); color: var(--fg-main); border: 1px solid var(--border);
  padding: 6px 10px; border-radius: 5px; font-size: 13px; width: 210px; outline: none;
}
.toolbar input[type="text"]:focus { border-color: var(--accent); }
button {
  background: var(--bg-input); color: var(--fg-main); border: none;
  padding: 6px 11px; border-radius: 5px; font-size: 12px; font-weight: bold;
  cursor: pointer; transition: opacity 0.15s;
}
button:hover { opacity: 0.85; }
button.accent { background: var(--accent); color: var(--bg-main); }
button.ok { background: var(--ok); color: var(--bg-main); }
button.down { background: var(--down); color: var(--bg-main); }
button.warn { background: var(--warn); color: var(--bg-main); }

.subbar {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  background: var(--bg-card); margin: 8px 12px 0 12px; padding: 7px 12px;
  border-radius: 6px; border: 1px solid var(--border); gap: 10px; font-size: 12px;
}
.counters span { margin-right: 12px; font-weight: bold; }
.filters { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
.filters button.active { background: var(--accent); color: var(--bg-main); }
select, input[type="number"] {
  background: var(--bg-input); color: var(--fg-main); border: 1px solid var(--border);
  padding: 4px 8px; border-radius: 4px; font-size: 12px;
}

.grid {
  display: grid; gap: 10px; padding: 10px 12px 40px 12px;
  grid-template-columns: repeat(3, minmax(0, 1fr));
}
.card {
  background: var(--bg-card); border: 1px solid var(--border); border-radius: 7px;
  display: flex; flex-direction: column; overflow: hidden; transition: border-color 0.15s;
}
.card.selected { border: 2px solid var(--accent); }
.card.tint-loss_green { background: var(--ok-bg); }
.card.tint-warn { background: var(--warn-bg); }
.card.tint-down { background: var(--down-bg); }
.card.tint-dep_down { background: var(--dep-bg); }

.card-hdr {
  display: flex; align-items: center; justify-content: space-between;
  padding: 6px 10px; background: var(--bg-panel); font-weight: bold; font-size: 13px;
}
.card.state-loss_green .card-hdr { background: var(--ok-bg); color: var(--ok); }
.card.state-warn .card-hdr { background: var(--warn-bg); color: var(--warn); }
.card.state-down .card-hdr { background: var(--down-bg); color: var(--down); }
.card.state-dep_down .card-hdr { background: var(--dep-bg); color: var(--dep); }

.hdr-left { display: flex; align-items: center; gap: 6px; overflow: hidden; white-space: nowrap; }
.dot { font-size: 14px; color: var(--ok); }
.state-warn .dot { color: var(--warn); }
.state-down .dot { color: var(--down); }
.state-dep_down .dot { color: var(--dep); }
.state-paused .dot { color: var(--fg-dim); }
.ip-sub { font-family: monospace; font-size: 11px; color: var(--fg-dim); font-weight: normal; }
.hdr-actions { display: flex; align-items: center; gap: 6px; }
.icon-btn { cursor: pointer; padding: 2px 4px; border-radius: 3px; font-size: 13px; }
.icon-btn:hover { background: rgba(255,255,255,0.1); }

.card-dev {
  display: flex; justify-content: space-between; align-items: center;
  padding: 4px 10px 0 10px; font-size: 11px; color: var(--fg-dim);
}
.grp-badge { color: var(--accent); font-weight: bold; font-size: 10px; }
.card-meta { padding: 2px 10px 0 10px; font-size: 10px; font-family: monospace; color: var(--warn); }
.card-stats {
  display: flex; justify-content: space-between; padding: 4px 10px;
  font-family: monospace; font-size: 11px;
}
.spark-wrap { padding: 0 10px 4px 10px; }
.spark-wrap svg { width: 100%; height: 38px; background: rgba(0,0,0,0.22); border-radius: 4px; display: block; }
.card-log {
  margin: 0 10px 8px 10px; padding: 6px; height: 92px; overflow-y: auto;
  background: var(--bg-main); border-radius: 4px; font-family: monospace;
  font-size: 11px; line-height: 1.35; color: var(--fg-dim); user-select: text;
}
.card-log div.fail { color: var(--down); }
.card-log div.ok { color: var(--ok); }

.ctx-menu {
  position: fixed; z-index: 999; background: var(--bg-panel); border: 1px solid var(--border);
  border-radius: 6px; box-shadow: 0 8px 24px rgba(0,0,0,0.5); padding: 5px 0; min-width: 240px;
  display: none; font-size: 12px;
}
.ctx-item { padding: 7px 14px; cursor: pointer; display: flex; align-items: center; gap: 8px; }
.ctx-item:hover { background: var(--accent); color: var(--bg-main); }
.ctx-sep { height: 1px; background: var(--border); margin: 4px 0; }

.modal-bg {
  position: fixed; inset: 0; background: rgba(0,0,0,0.65); z-index: 200;
  display: none; align-items: center; justify-content: center;
}
.modal {
  background: var(--bg-panel); border: 1px solid var(--border); border-radius: 8px;
  width: 92%; max-width: 960px; max-height: 88vh; display: flex; flex-direction: column;
  box-shadow: 0 12px 32px rgba(0,0,0,0.6);
}
.modal-hdr {
  padding: 12px 16px; border-bottom: 1px solid var(--border);
  display: flex; justify-content: space-between; align-items: center; font-weight: bold;
}
.modal-body { padding: 14px 16px; overflow-y: auto; flex: 1; font-size: 13px; }
.modal-ftr { padding: 10px 16px; border-top: 1px solid var(--border); display: flex; justify-content: flex-end; gap: 8px; }

table.tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
table.tbl th, table.tbl td { padding: 7px 10px; border-bottom: 1px solid var(--border); text-align: left; }
table.tbl th { background: var(--bg-card); position: sticky; top: 0; }
table.tbl tr:hover { background: rgba(255,255,255,0.04); }

.tabs { display: flex; gap: 6px; margin-bottom: 12px; }
.tabs button.active { background: var(--accent); color: var(--bg-main); }
pre.term-out {
  background: var(--bg-main); padding: 12px; border-radius: 6px;
  font-family: monospace; font-size: 12px; white-space: pre-wrap; max-height: 360px; overflow-y: auto;
  user-select: text;
}
.form-row { display: flex; justify-content: space-between; align-items: center; padding: 6px 0; border-bottom: 1px solid rgba(255,255,255,0.05); }
#topoCanvas { background: var(--bg-main); border-radius: 6px; border: 1px solid var(--border); cursor: grab; display: block; width: 100%; height: 500px; }
</style>
</head>
<body>

<div class="toolbar">
  <b>Host / IP[:Port]:</b>
  <input type="text" id="inpHost" placeholder="10.21.89.19 или 10.21.89.19:80" onkeydown="if(event.key==='Enter') addHosts()">
  <button class="accent" onclick="addHosts()">+ Добавить</button>
  <button onclick="document.getElementById('fileImport').click()">📂 Импорт</button>
  <input type="file" id="fileImport" style="display:none" accept=".txt" onchange="importTxt(this)">
  <button class="ok" onclick="api('start')">▶ Старт</button>
  <button class="down" onclick="api('stop')">⏹ Стоп</button>
  <button class="accent" onclick="openTopology()">🗺 Карта</button>
  <button class="warn" onclick="openLogs()">📊 Логи</button>
  <button class="ok" onclick="window.open('/api/shift_report', '_blank')">📋 Отчёт за смену</button>
  <button class="accent" onclick="openSettings()">⚙ Настройки</button>
  <button onclick="saveWorkspaceFile()">💾 Скачать профиль</button>
  <button onclick="document.getElementById('fileWs').click()">📂 Загрузить профиль</button>
  <input type="file" id="fileWs" style="display:none" accept=".json" onchange="loadWorkspaceFile(this)">
  <button onclick="api('clear_all')">🧹 Очистить</button>
  <button onclick="if(confirm('Удалить все карточки?')) api('remove_all')">🗑 Удалить всё</button>
  <button onclick="window.open('/api/export_csv', '_blank')">📥 CSV</button>
</div>

<div class="subbar">
  <div class="counters">
    <span id="cntTotal">Всего: 0</span>
    <span id="cntUp" style="color:var(--ok)">🟢 В сети: 0</span>
    <span id="cntWarn" style="color:var(--warn)">🟡 Потери: 0</span>
    <span id="cntDown" style="color:var(--down)">🔴 Авария: 0</span>
    <label style="margin-left:10px; cursor:pointer"><input type="checkbox" id="chkFloat" onchange="toggleQuickCfg('auto_float_alerts', this.checked)"> ⬆ Аварии наверх</label>
    <label style="margin-left:10px; cursor:pointer"><input type="checkbox" id="chkCompact" onchange="toggleQuickCfg('compact_mode', this.checked)"> ⊞ Компактная плитка</label>
  </div>
  <div class="filters">
    <button id="flt-all" class="active" onclick="setFilter('all')">🌐 Все</button>
    <button id="flt-problems" onclick="setFilter('problems')">🚨 Проблемные</button>
    <button id="flt-voip" onclick="setFilter('voip')">☎ Телефония</button>
    <button id="flt-network" onclick="setFilter('network')">🔀 Сеть</button>
    <button id="flt-server" onclick="setFilter('server')">🖥 Серверы/ПК</button>
    <select id="grpSelect" onchange="renderGrid()"><option value="__all__">Все группы</option></select>
    <span>Колонок: <input type="number" id="inpCols" min="1" max="8" value="3" style="width:48px" onchange="changeCols(this.value)"></span>
  </div>
</div>

<div id="grid" class="grid" onclick="if(event.target===this){selectedHosts.clear(); renderGrid();}"></div>

<div id="ctxMenu" class="ctx-menu"></div>

<div id="modalBg" class="modal-bg" onclick="if(event.target===this) closeModal()">
  <div class="modal">
    <div class="modal-hdr">
      <span id="modalTitle">Окно</span>
      <button onclick="closeModal()">✖</button>
    </div>
    <div id="modalBody" class="modal-body"></div>
    <div id="modalFtr" class="modal-ftr"></div>
  </div>
</div>

<script>
let appState = { nodes: [], outages: [], events: [], raw_logs: [], config: {}, running: false, sound_seq: 0 };
let selectedHosts = new Set();
let activeFilter = 'all';
let lastSoundSeq = -1;
let ctxTargetHost = null;

function playBrowserBeep() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'sawtooth';
    osc.frequency.setValueAtTime(520, ctx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(280, ctx.currentTime + 0.35);
    gain.gain.setValueAtTime(0.18, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.36);
    osc.connect(gain); gain.connect(ctx.destination);
    osc.start(); osc.stop(ctx.currentTime + 0.37);
  } catch (e) {}
}

async function api(action, payload = {}) {
  const res = await fetch('/api/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  const data = await res.json();
  await fetchState();
  return data;
}

async function fetchState() {
  try {
    const res = await fetch('/api/state');
    appState = await res.json();
    if (lastSoundSeq === -1) lastSoundSeq = appState.sound_seq;
    if (appState.sound_seq > lastSoundSeq) {
      lastSoundSeq = appState.sound_seq;
      if (appState.config.sound_enabled) playBrowserBeep();
    }
    applyThemeAndControls();
    renderGrid();
  } catch (e) {}
}

function applyThemeAndControls() {
  const c = appState.config;
  document.body.className = '';
  if (c.theme === 'cyberpunk') document.body.classList.add('theme-cyberpunk');
  else if (c.theme === 'matrix') document.body.classList.add('theme-matrix');
  else if (c.theme === 'light') document.body.classList.add('theme-light');

  document.getElementById('chkFloat').checked = !!c.auto_float_alerts;
  document.getElementById('chkCompact').checked = !!c.compact_mode;
  document.getElementById('inpCols').value = c.cols || 3;
  document.getElementById('grid').style.gridTemplateColumns = `repeat(${c.cols || 3}, minmax(0, 1fr))`;

  const sel = document.getElementById('grpSelect');
  const curVal = sel.value;
  const groups = [...new Set(appState.nodes.map(n => n.group_tag).filter(Boolean))].sort();
  sel.innerHTML = '<option value="__all__">Все группы</option>' + groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join('');
  if ([...sel.options].some(o => o.value === curVal)) sel.value = curVal;
}

function esc(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function buildSparklineSVG(history, highMs) {
  if (!history || history.length === 0) {
    return `<svg viewBox="0 0 300 38"><text x="150" y="22" fill="#888" font-size="10" text-anchor="middle">Ожидание данных...</text></svg>`;
  }
  const rtts = history.filter(p => p.ok && p.rtt !== null).map(p => p.rtt);
  const maxRtt = Math.max((rtts.length ? Math.max(...rtts) : 50) * 1.2, 10);
  const maxSlots = Math.max(15, appState.config.history_size || 40);
  const stepX = 300 / Math.max(1, maxSlots - 1);
  const startX = 300 - (history.length - 1) * stepX;

  let lines = '';
  let pts = [];
  history.forEach((p, idx) => {
    const x = startX + idx * stepX;
    if (p.ok && p.rtt !== null) {
      const y = 34 - Math.min(1, p.rtt / maxRtt) * 28;
      pts.push({ x, y, ok: true, rtt: p.rtt });
    } else {
      lines += `<line x1="${x.toFixed(1)}" y1="2" x2="${x.toFixed(1)}" y2="36" stroke="#f38ba8" stroke-width="2"/>`;
      pts.push({ x, y: 35, ok: false, rtt: null });
    }
  });

  for (let i = 0; i < pts.length - 1; i++) {
    if (pts[i].ok && pts[i+1].ok) {
      const col = (pts[i].rtt > highMs || pts[i+1].rtt > highMs) ? '#f9e2af' : '#a6e3a1';
      lines += `<line x1="${pts[i].x.toFixed(1)}" y1="${pts[i].y.toFixed(1)}" x2="${pts[i+1].x.toFixed(1)}" y2="${pts[i+1].y.toFixed(1)}" stroke="${col}" stroke-width="2"/>`;
    }
  }
  lines += `<text x="4" y="10" fill="#999" font-size="8" font-family="monospace">max:${Math.round(maxRtt)}ms</text>`;
  return `<svg viewBox="0 0 300 38" preserveAspectRatio="none">${lines}</svg>`;
}

function renderGrid() {
  const nodes = appState.nodes;
  const total = nodes.length;
  const upC = nodes.filter(n => n.state === 'ok' || n.state === 'loss_green').length;
  const warnC = nodes.filter(n => n.state === 'warn').length;
  const downC = nodes.filter(n => n.state === 'down').length;

  document.getElementById('cntTotal').textContent = `Всего: ${total}`;
  document.getElementById('cntUp').textContent = `🟢 В сети: ${upC}`;
  document.getElementById('cntWarn').textContent = `🟡 Потери: ${warnC}`;
  document.getElementById('cntDown').textContent = `🔴 Авария: ${downC}`;

  const grpFilter = document.getElementById('grpSelect').value;
  let visible = nodes.filter(n => {
    if (grpFilter !== '__all__' && n.group_tag !== grpFilter) return false;
    if (activeFilter === 'all') return true;
    if (activeFilter === 'problems') return ['down', 'dep_down', 'warn', 'loss_green'].includes(n.state);
    return (n.device_info && n.device_info.category === activeFilter);
  });

  if (appState.config.auto_float_alerts) {
    const prio = { down: 0, dep_down: 1, warn: 2, loss_green: 3 };
    visible = [...visible].sort((a, b) => (prio[a.state] ?? 4) - (prio[b.state] ?? 4));
  }

  const grid = document.getElementById('grid');
  const fullTint = !!appState.config.full_card_tint;
  const showGraphs = !!appState.config.show_graphs;
  const showStats = !!appState.config.show_stats_bar;
  const compact = !!appState.config.compact_mode;

  grid.innerHTML = visible.map(n => {
    const isSel = selectedHosts.has(n.host) ? 'selected' : '';
    const tintCls = fullTint ? `tint-${n.state}` : '';
    const dev = n.device_info || {};
    const portTag = n.target_port ? `[TCP:${n.target_port}] ` : '';
    const devParts = [`${portTag}${dev.icon || '🖥'} ${dev.device_type || ''}`];
    if (dev.vendor) devParts.push(dev.vendor);
    if (dev.mac) devParts.push(dev.mac);
    else if (dev.hostname) devParts.push(dev.hostname);

    let metaParts = [];
    if (n.parent_host) metaParts.push(`🔗 Зависит от: ${n.parent_host}`);
    if (n.snmp_uptime_str) metaParts.push(`${n.reboot_detected ? '🔄 РЕБУТ! Uptime:' : '⏱ Uptime:'} ${n.snmp_uptime_str}`);
    if (n.mac_spoof_alert) metaParts.push(`⚠ СМЕНА MAC!`);

    const slaCol = n.sla >= 98 ? 'var(--ok)' : (n.sla >= 90 ? 'var(--warn)' : 'var(--down)');
    const rttTxt = n.avg_rtt !== null ? `Avg: ${n.avg_rtt}ms | Jit: ${n.jitter}ms` : 'Avg: - | Jit: -';

    const logLines = (n.logs || []).slice(-25).map(l => {
      const cls = l.includes('FAIL') ? 'fail' : 'ok';
      return `<div class="${cls}">${esc(l)}</div>`;
    }).join('');

    return `
      <div class="card state-${n.state} ${tintCls} ${isSel}"
           onclick="onCardClick(event, '${esc(n.host)}')"
           oncontextmenu="openCtxMenu(event, '${esc(n.host)}')">
        <div class="card-hdr">
          <div class="hdr-left">
            <span class="dot">●</span>
            <span>${esc(n.display_name)}${n.muted ? ' [MUTE]' : ''}${n.paused ? ' (ПАУЗА)' : ''}</span>
            ${n.display_name !== n.host ? `<span class="ip-sub">[${esc(n.host)}]</span>` : ''}
          </div>
          <div class="hdr-actions">
            <span class="icon-btn" title="Паспорт / Заметки" style="color:${n.notes ? 'var(--accent)' : 'inherit'}" onclick="event.stopPropagation(); openNotes('${esc(n.host)}')">📝</span>
            <span class="icon-btn" title="Звук (M)" onclick="event.stopPropagation(); api('toggle_mute', {host:'${esc(n.host)}'})">${n.muted ? '🔇' : '🔊'}</span>
            <span class="icon-btn" title="Меню" onclick="event.stopPropagation(); openCtxMenu(event, '${esc(n.host)}')">⋮</span>
          </div>
        </div>
        <div class="card-dev">
          <span>${esc(devParts.join(' | '))}</span>
          <span class="grp-badge">[${esc(n.group_tag)}]</span>
        </div>
        ${metaParts.length ? `<div class="card-meta">${esc(metaParts.join(' | '))}</div>` : ''}
        ${showStats ? `<div class="card-stats"><b style="color:${slaCol}">SLA: ${n.sla}%</b><span>${rttTxt}</span></div>` : ''}
        ${showGraphs ? `<div class="spark-wrap">${buildSparklineSVG(n.history, appState.config.high_rtt_ms || 150)}</div>` : ''}
        ${!compact ? `<div class="card-log" id="log-${esc(n.host)}">${logLines}</div>` : ''}
      </div>
    `;
  }).join('');

  visible.forEach(n => {
    const el = document.getElementById('log-' + n.host);
    if (el) el.scrollTop = el.scrollHeight;
  });
}

function onCardClick(ev, host) {
  ev.stopPropagation();
  if (ev.ctrlKey || ev.metaKey) {
    if (selectedHosts.has(host)) selectedHosts.delete(host);
    else selectedHosts.add(host);
  } else {
    selectedHosts.clear();
    selectedHosts.add(host);
  }
  renderGrid();
}

function setFilter(f) {
  activeFilter = f;
  ['all', 'problems', 'voip', 'network', 'server'].forEach(k => {
    document.getElementById('flt-' + k).classList.toggle('active', k === f);
  });
  renderGrid();
}

function addHosts() {
  const inp = document.getElementById('inpHost');
  const val = inp.value.trim();
  if (!val) return;
  inp.value = '';
  api('add_hosts', { raw: val });
}

function toggleQuickCfg(key, val) {
  api('update_config', { [key]: val });
}

function changeCols(val) {
  api('update_config', { cols: parseInt(val, 10) || 3 });
}

document.addEventListener('keydown', (e) => {
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;
  const k = e.key.toLowerCase();
  if (k === 'm' || k === 'ь') {
    if (selectedHosts.size > 0) api('bulk_mute', { hosts: [...selectedHosts] });
  } else if (e.code === 'Space') {
    if (selectedHosts.size > 0) {
      e.preventDefault();
      api('bulk_pause', { hosts: [...selectedHosts] });
    }
  } else if (e.key === 'Delete') {
    if (selectedHosts.size > 0) {
      api('bulk_remove', { hosts: [...selectedHosts] });
      selectedHosts.clear();
    }
  } else if ((e.ctrlKey || e.metaKey) && (k === 'a' || k === 'ф')) {
    e.preventDefault();
    appState.nodes.forEach(n => selectedHosts.add(n.host));
    renderGrid();
  } else if (e.key === 'Escape') {
    selectedHosts.clear();
    closeCtxMenu();
    closeModal();
    renderGrid();
  }
});

function openCtxMenu(ev, host) {
  ev.preventDefault();
  ev.stopPropagation();
  ctxTargetHost = host;
  const n = appState.nodes.find(x => x.host === host);
  if (!n) return;

  const menu = document.getElementById('ctxMenu');
  menu.innerHTML = `
    <div class="ctx-item" onclick="renameHost('${esc(host)}')">✏ Переименовать (только имя)</div>
    <div class="ctx-item" onclick="openNotes('${esc(host)}')">📝 Паспорт / Заметки (Runbook)</div>
    <div class="ctx-item" onclick="setGroup('${esc(host)}')">🏷 Задать группу / тег</div>
    <div class="ctx-item" onclick="openParentModal('${esc(host)}')">🔗 Указать родительский узел</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="api('toggle_mute', {host:'${esc(host)}'}); closeCtxMenu()">🔇 Вкл / Выкл звук (M)</div>
    <div class="ctx-item" onclick="api('toggle_pause', {host:'${esc(host)}'}); closeCtxMenu()">⏸ Пауза / Продолжить (Space)</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="connectSsh('${esc(host)}')">💻 Подключиться по SSH (с логином)</div>
    <div class="ctx-item" onclick="api('telnet', {host:'${esc(host)}'}); closeCtxMenu()">🔌 Подключиться по Telnet</div>
    <div class="ctx-item" onclick="window.open('http://${esc(n.clean_host)}', '_blank'); closeCtxMenu()">🌐 Открыть Web (HTTP)</div>
    <div class="ctx-item" onclick="window.open('https://${esc(n.clean_host)}', '_blank'); closeCtxMenu()">🔒 Открыть Web (HTTPS)</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="openSubnetScanner('${esc(n.device_info?.ip || n.clean_host)}')">📡 Сканировать подсеть (.1 - .254)</div>
    <div class="ctx-item" onclick="openNetTool('mtr', '${esc(n.clean_host)}', '${esc(n.display_name)}')">📈 Диагностика трассы (MTR)</div>
    <div class="ctx-item" onclick="openPortScanner('${esc(n.clean_host)}', '${esc(n.display_name)}')">🔍 Сканер портов (TCP)</div>
    <div class="ctx-item" onclick="openNetTool('traceroute', '${esc(n.clean_host)}', '${esc(n.display_name)}')">🛤 Трассировка (Traceroute)</div>
    <div class="ctx-item" onclick="api('redetect', {host:'${esc(host)}'}); closeCtxMenu()">🔄 Переопределить устройство / MAC</div>
    <div class="ctx-sep"></div>
    <div class="ctx-item" onclick="api('clear_card', {host:'${esc(host)}'}); closeCtxMenu()">🧹 Очистить окно и статистику</div>
    <div class="ctx-item" style="color:var(--down)" onclick="api('remove_host', {host:'${esc(host)}'}); closeCtxMenu()">🗑 Удалить карточку</div>
  `;
  menu.style.display = 'block';
  menu.style.left = Math.min(ev.clientX, window.innerWidth - 260) + 'px';
  menu.style.top = Math.min(ev.clientY, window.innerHeight - 420) + 'px';
}

function closeCtxMenu() {
  document.getElementById('ctxMenu').style.display = 'none';
}
document.addEventListener('click', closeCtxMenu);

function renameHost(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const val = prompt(`Отображаемое имя для ${host}:`, n ? n.display_name : host);
  if (val && val.trim()) api('update_node', { host, display_name: val.trim() });
}

function setGroup(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const val = prompt(`Группа / тег для ${host}:`, n ? n.group_tag : 'Общая');
  if (val && val.trim()) api('update_node', { host, group_tag: val.trim() });
}

function connectSsh(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const user = prompt(`Введите имя пользователя для SSH (${n ? n.clean_host : host}):`, n ? n.ssh_user : 'root');
  if (user && user.trim()) {
    api('ssh', { host, user: user.trim() });
  }
}

function showModal(title, bodyHtml, ftrHtml = '') {
  document.getElementById('modalTitle').textContent = title;
  document.getElementById('modalBody').innerHTML = bodyHtml;
  document.getElementById('modalFtr').innerHTML = ftrHtml;
  document.getElementById('modalBg').style.display = 'flex';
}
function closeModal() {
  document.getElementById('modalBg').style.display = 'none';
}

function openNotes(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  showModal(
    `📝 Паспорт / Заметки — ${n.display_name} (${host})`,
    `<p>Стойка, этаж, порт коммутатора, контакты ответственного, инструкции при сбое:</p>
     <textarea id="txtNotes" style="width:100%; height:180px; background:var(--bg-main); color:var(--fg-main); border:1px solid var(--border); border-radius:6px; padding:10px; font-family:inherit;">${esc(n.notes)}</textarea>`,
    `<button onclick="closeModal()">Отмена</button>
     <button class="ok" onclick="api('update_node', {host:'${esc(host)}', notes: document.getElementById('txtNotes').value}); closeModal()">✔ Сохранить</button>`
  );
}

function openParentModal(host) {
  closeCtxMenu();
  const n = appState.nodes.find(x => x.host === host);
  const opts = appState.nodes.filter(x => x.host !== host).map(x =>
    `<option value="${esc(x.host)}" ${n.parent_host === x.host ? 'selected' : ''}>${esc(x.host)} — ${esc(x.display_name)}</option>`
  ).join('');
  showModal(
    `🔗 Родительский узел (Шлюз) для ${n.display_name}`,
    `<p>При падении вышестоящего узла эта карточка получит статус зависимости и не будет поднимать ложную тревогу:</p>
     <select id="selParent" style="width:100%; padding:8px; font-size:13px;">
       <option value="">(Нет зависимости)</option>${opts}
     </select>`,
    `<button onclick="closeModal()">Отмена</button>
     <button class="ok" onclick="api('update_node', {host:'${esc(host)}', parent_host: document.getElementById('selParent').value}); closeModal()">✔ Применить</button>`
  );
}

let scanPollTimer = null;
function openSubnetScanner(baseIp) {
  closeCtxMenu();
  const parts = baseIp.split('.');
  const prefix = parts.length === 4 ? `${parts[0]}.${parts[1]}.${parts[2]}` : '192.168.1';
  showModal(
    `📡 Сканер диапазона подсети (/24)`,
    `<div style="display:flex; gap:8px; align-items:center; margin-bottom:12px;">
       Подсеть: <input type="text" id="scanPrefix" value="${esc(prefix)}" style="width:130px; padding:5px; background:var(--bg-input); color:var(--fg-main); border:1px solid var(--border);">
       от <input type="number" id="scanStart" value="1" min="1" max="254" style="width:55px">
       до <input type="number" id="scanEnd" value="254" min="1" max="254" style="width:55px">
       <button class="accent" onclick="triggerSubnetScan()">▶ Сканировать</button>
       <span id="scanStatus" style="margin-left:auto; color:var(--fg-dim)"></span>
     </div>
     <div style="max-height:340px; overflow-y:auto;">
       <table class="tbl">
         <thead><tr><th><input type="checkbox" id="scanChkAll" onclick="document.querySelectorAll('.scan-chk').forEach(c=>c.checked=this.checked)"></th><th>IP-адрес</th><th>RTT</th><th>Hostname</th><th>MAC</th><th>Вендор</th></tr></thead>
         <tbody id="scanTbody"></tbody>
       </table>
     </div>`,
    `<button class="ok" onclick="addScannedSelected()">➕ Добавить отмеченные</button>
     <button class="accent" onclick="addScannedAll()">📥 Добавить ВСЕ найденные</button>
     <button onclick="closeModal()">Закрыть</button>`
  );
  triggerSubnetScan();
}

async function triggerSubnetScan() {
  const prefix = document.getElementById('scanPrefix').value.trim();
  const s = parseInt(document.getElementById('scanStart').value, 10) || 1;
  const e = parseInt(document.getElementById('scanEnd').value, 10) || 254;
  await fetch('/api/subnet_scan_start', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ prefix, start: s, end: e })
  });
  if (scanPollTimer) clearInterval(scanPollTimer);
  scanPollTimer = setInterval(pollSubnetScan, 600);
}

async function pollSubnetScan() {
  const tbody = document.getElementById('scanTbody');
  if (!tbody) { clearInterval(scanPollTimer); return; }
  const res = await fetch('/api/subnet_scan_status');
  const st = await res.json();
  document.getElementById('scanStatus').textContent = st.running
    ? `Проверка: ${st.done}/${st.total} | Найдено: ${st.results.length}`
    : `Готово! Активных узлов: ${st.results.length}`;
  tbody.innerHTML = st.results.map(r => `
    <tr>
      <td><input type="checkbox" class="scan-chk" data-ip="${esc(r.ip)}" data-name="${esc(r.hostname || r.vendor || r.ip)}"></td>
      <td><b>${esc(r.ip)}</b></td>
      <td>${r.rtt} мс</td>
      <td>${esc(r.hostname)}</td>
      <td><code>${esc(r.mac)}</code></td>
      <td>${esc(r.vendor)}</td>
    </tr>
  `).join('');
  if (!st.running) clearInterval(scanPollTimer);
}

function addScannedSelected() {
  const items = [...document.querySelectorAll('.scan-chk:checked')].map(c => ({ host: c.dataset.ip, name: c.dataset.name }));
  if (!items.length) return alert('Отметьте нужные IP галочками.');
  api('add_bulk_named', { items });
  closeModal();
}

function addScannedAll() {
  const items = [...document.querySelectorAll('.scan-chk')].map(c => ({ host: c.dataset.ip, name: c.dataset.name }));
  if (!items.length) return;
  api('add_bulk_named', { items });
  closeModal();
}

function openPortScanner(host, name) {
  closeCtxMenu();
  showModal(
    `🔍 Сканер TCP портов — ${name} (${host})`,
    `<div style="display:flex; gap:8px; margin-bottom:10px;">
       <input type="text" id="portsList" value="21, 22, 23, 25, 53, 80, 110, 143, 161, 443, 445, 554, 3306, 3389, 5060, 5432, 8080, 8443, 9100" style="flex:1; padding:6px; background:var(--bg-input); color:var(--fg-main); border:1px solid var(--border);">
       <button class="accent" onclick="runPortScan('${esc(host)}')">▶ Сканировать</button>
     </div>
     <pre id="toolOut" class="term-out">Нажмите «Сканировать»...</pre>`,
    `<button onclick="closeModal()">Закрыть</button>`
  );
  runPortScan(host);
}

async function runPortScan(host) {
  const ports = document.getElementById('portsList').value;
  document.getElementById('toolOut').textContent = `Сканирование ${host}...\n`;
  const res = await fetch('/api/port_scan', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ host, ports })
  });
  const data = await res.json();
  document.getElementById('toolOut').textContent = data.output;
}

async function openNetTool(tool, host, name) {
  closeCtxMenu();
  showModal(
    `${tool === 'mtr' ? '📈 MTR диагностика' : '🛤 Traceroute'} — ${name} (${host})`,
    `<pre id="toolOut" class="term-out">Выполнение ${tool} до ${host}, подождите 5–10 секунд...</pre>`,
    `<button onclick="closeModal()">Закрыть</button>`
  );
  const res = await fetch('/api/net_tool', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ tool, host })
  });
  const data = await res.json();
  const outEl = document.getElementById('toolOut');
  if (outEl) outEl.textContent = data.output;
}

let activeLogTab = 'outages';
function openLogs() {
  showModal(
    `📊 Журнал доступности, простоев и событий`,
    `<div style="display:flex; gap:10px; align-items:center; margin-bottom:10px;">
       <input type="text" id="logFilterHost" placeholder="Фильтр по хосту / IP..." oninput="renderLogsTab()" style="padding:5px 8px; background:var(--bg-input); color:var(--fg-main); border:1px solid var(--border);">
       <div class="tabs" style="margin:0;">
         <button id="ltab-outages" class="active" onclick="switchLogTab('outages')">⚡ Сводка сбоев (Упал → Восстановился)</button>
         <button id="ltab-events" onclick="switchLogTab('events')">🔔 События (Статусы / MAC / Ребуты)</button>
         <button id="ltab-raw" onclick="switchLogTab('raw')">📜 Сырой поток</button>
       </div>
     </div>
     <div id="logTabContent" style="max-height:420px; overflow-y:auto;"></div>`,
    `<button onclick="closeModal()">Закрыть</button>`
  );
  renderLogsTab();
}

function switchLogTab(t) {
  activeLogTab = t;
  ['outages', 'events', 'raw'].forEach(k => document.getElementById('ltab-' + k).classList.toggle('active', k === t));
  renderLogsTab();
}

function renderLogsTab() {
  const f = (document.getElementById('logFilterHost')?.value || '').toLowerCase();
  const box = document.getElementById('logTabContent');
  if (!box) return;

  if (activeLogTab === 'outages') {
    const rows = appState.outages.filter(r => !f || r.host.toLowerCase().includes(f) || r.display_name.toLowerCase().includes(f));
    box.innerHTML = `<table class="tbl"><thead><tr><th>Состояние</th><th>IP / Хост</th><th>Имя</th><th>Время падения</th><th>Восстановление</th><th>Длительность простоя</th></tr></thead><tbody>` +
      (rows.length ? rows.map(r => `<tr><td>${esc(r.status)}</td><td><code>${esc(r.host)}</code></td><td><b>${esc(r.display_name)}</b></td><td>${esc(r.start_str)}</td><td>${esc(r.end_str)}</td><td><b>${esc(r.duration)}</b></td></tr>`).join('')
      : `<tr><td colspan="6">Сбоев за текущую сессию не зафиксировано.</td></tr>`) + `</tbody></table>`;
  } else if (activeLogTab === 'events') {
    const rows = appState.events.filter(e => !f || e[1].toLowerCase().includes(f) || e[2].toLowerCase().includes(f));
    box.innerHTML = `<table class="tbl"><thead><tr><th>Время</th><th>Событие</th><th>Хост</th><th>Имя</th><th>Детали</th></tr></thead><tbody>` +
      rows.map(e => `<tr><td>${esc(e[0])}</td><td><b>${esc(e[3])}</b></td><td><code>${esc(e[1])}</code></td><td>${esc(e[2])}</td><td>${esc(e[4])}</td></tr>`).join('') + `</tbody></table>`;
  } else {
    const rows = appState.raw_logs.filter(r => !f || r[1].toLowerCase().includes(f));
    box.innerHTML = `<table class="tbl"><thead><tr><th>Время</th><th>Хост</th><th>Статус</th><th>Потери</th><th>RTT (ms)</th></tr></thead><tbody>` +
      rows.map(r => `<tr><td>${esc(r[0])}</td><td><code>${esc(r[1])}</code></td><td>${esc(r[2])}</td><td>${esc(r[3])}</td><td>${Number(r[4]).toFixed(1)}</td></tr>`).join('') + `</tbody></table>`;
  }
}

function openTopology() {
  showModal(
    `🗺 Интерактивная карта топологии (перетаскивайте узлы мышкой)`,
    `<canvas id="topoCanvas" width="900" height="500"></canvas>`,
    `<button class="accent" onclick="autoLayoutTopo()">🔄 Авто-расстановка</button>
     <button onclick="closeModal()">Закрыть</button>`
  );
  initTopoCanvas();
}

function autoLayoutTopo() {
  const n = appState.nodes.length;
  if (!n) return;
  const cols = Math.max(2, Math.ceil(Math.sqrt(n)));
  const updates = appState.nodes.map((node, idx) => ({
    host: node.host,
    map_x: 110 + (idx % cols) * 190,
    map_y: 80 + Math.floor(idx / cols) * 115
  }));
  api('bulk_coords', { updates }).then(drawTopo);
}

let dragNode = null;
function initTopoCanvas() {
  const cvs = document.getElementById('topoCanvas');
  if (!cvs) return;
  if (appState.nodes.some(n => !n.map_x && !n.map_y)) autoLayoutTopo();
  else drawTopo();

  cvs.onmousedown = (e) => {
    const rect = cvs.getBoundingClientRect();
    const x = (e.clientX - rect.left) * (cvs.width / rect.width);
    const y = (e.clientY - rect.top) * (cvs.height / rect.height);
    for (let i = appState.nodes.length - 1; i >= 0; i--) {
      const n = appState.nodes[i];
      if (Math.abs(x - n.map_x) <= 75 && Math.abs(y - n.map_y) <= 25) {
        dragNode = n;
        break;
      }
    }
  };
  cvs.onmousemove = (e) => {
    if (!dragNode) return;
    const rect = cvs.getBoundingClientRect();
    dragNode.map_x = Math.max(80, Math.min(cvs.width - 80, (e.clientX - rect.left) * (cvs.width / rect.width)));
    dragNode.map_y = Math.max(30, Math.min(cvs.height - 30, (e.clientY - rect.top) * (cvs.height / rect.height)));
    drawTopo();
  };
  cvs.onmouseup = () => {
    if (dragNode) {
      api('update_node', { host: dragNode.host, map_x: dragNode.map_x, map_y: dragNode.map_y });
      dragNode = null;
    }
  };
}

function drawTopo() {
  const cvs = document.getElementById('topoCanvas');
  if (!cvs) return;
  const ctx = cvs.getContext('2d');
  ctx.clearRect(0, 0, cvs.width, cvs.height);

  const byHost = {};
  appState.nodes.forEach(n => byHost[n.host] = n);

  appState.nodes.forEach(n => {
    if (n.parent_host && byHost[n.parent_host]) {
      const p = byHost[n.parent_host];
      ctx.beginPath();
      ctx.moveTo(p.map_x, p.map_y);
      ctx.lineTo(n.map_x, n.map_y);
      ctx.strokeStyle = (n.state === 'down' || n.state === 'dep_down') ? '#f38ba8' : '#89b4fa';
      ctx.lineWidth = 2;
      ctx.stroke();
    }
  });

  const colors = {
    ok: ['#193326', '#a6e3a1'], loss_green: ['#193326', '#a6e3a1'],
    warn: ['#3b3319', '#f9e2af'], down: ['#451a26', '#f38ba8'],
    dep_down: ['#2b213d', '#cba6f7'], paused: ['#1e1e2e', '#a6adc8']
  };
  appState.nodes.forEach(n => {
    const [bg, brd] = colors[n.state] || ['#181825', '#89b4fa'];
    ctx.fillStyle = bg;
    ctx.strokeStyle = brd;
    ctx.lineWidth = 2;
    ctx.fillRect(n.map_x - 75, n.map_y - 25, 150, 50);
    ctx.strokeRect(n.map_x - 75, n.map_y - 25, 150, 50);

    ctx.fillStyle = '#ffffff';
    ctx.font = 'bold 11px sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText(`${n.device_info?.icon || '🖥'} ${n.display_name.slice(0, 18)}`, n.map_x, n.map_y - 5);

    ctx.fillStyle = brd;
    ctx.font = '10px monospace';
    ctx.fillText(`${n.host} [${n.state.toUpperCase()}]`, n.map_x, n.map_y + 13);
  });
}

function openSettings() {
  const c = appState.config;
  showModal(
    `⚙ Центр настроек vmPingRUS v6.1`,
    `<div class="form-row"><span>Цветовая тема:</span><select id="cfgTheme">
       <option value="catppuccin" ${c.theme==='catppuccin'?'selected':''}>Catppuccin Dark (NOC)</option>
       <option value="cyberpunk" ${c.theme==='cyberpunk'?'selected':''}>Cyberpunk Neon</option>
       <option value="matrix" ${c.theme==='matrix'?'selected':''}>Matrix Terminal</option>
       <option value="light" ${c.theme==='light'?'selected':''}>Astra Light Pro</option>
     </select></div>
     <div class="form-row"><span>Таймаут пинга (сек):</span><input type="number" id="cfgTimeout" value="${c.ping_timeout_sec}"></div>
     <div class="form-row"><span>Интервал опроса (сек):</span><input type="number" step="0.1" id="cfgInterval" value="${c.round_interval_sec}"></div>
     <div class="form-row"><span>Потерь подряд для ЖЁЛТОГО:</span><input type="number" id="cfgWarn" value="${c.yellow_threshold}"></div>
     <div class="form-row"><span>Потерь подряд для КРАСНОГО:</span><input type="number" id="cfgDown" value="${c.down_threshold}"></div>
     <div class="form-row"><span>Порог высокого пинга (мс):</span><input type="number" id="cfgRtt" value="${c.high_rtt_ms}"></div>
     <div class="form-row"><span>Заливать фон всей карточки при потерях:</span><input type="checkbox" id="cfgTint" ${c.full_card_tint?'checked':''}></div>
     <div class="form-row"><span>Показывать графики (Sparklines):</span><input type="checkbox" id="cfgGraphs" ${c.show_graphs?'checked':''}></div>
     <div class="form-row"><span>Звуковое оповещение:</span><input type="checkbox" id="cfgSound" ${c.sound_enabled?'checked':''}></div>
     <div class="form-row"><span>Push-уведомления ОС (notify-send):</span><input type="checkbox" id="cfgNotify" ${c.os_notifications?'checked':''}></div>
     <div class="form-row"><span>Автоопределение устройств (MAC/OUI):</span><input type="checkbox" id="cfgDetect" ${c.auto_detect_device?'checked':''}></div>
     <div class="form-row"><span>SNMP опрос Uptime (snmpget):</span><input type="checkbox" id="cfgSnmp" ${c.snmp_enabled?'checked':''}></div>
     <div class="form-row"><span>SNMP Community:</span><input type="text" id="cfgComm" value="${esc(c.snmp_community)}"></div>`,
    `<button onclick="closeModal()">Отмена</button>
     <button class="ok" onclick="saveSettings()">✔ Сохранить</button>`
  );
}

function saveSettings() {
  api('update_config', {
    theme: document.getElementById('cfgTheme').value,
    ping_timeout_sec: parseInt(document.getElementById('cfgTimeout').value, 10) || 2,
    round_interval_sec: parseFloat(document.getElementById('cfgInterval').value) || 0.8,
    yellow_threshold: parseInt(document.getElementById('cfgWarn').value, 10) || 1,
    down_threshold: parseInt(document.getElementById('cfgDown').value, 10) || 3,
    high_rtt_ms: parseFloat(document.getElementById('cfgRtt').value) || 150,
    full_card_tint: document.getElementById('cfgTint').checked,
    show_graphs: document.getElementById('cfgGraphs').checked,
    sound_enabled: document.getElementById('cfgSound').checked,
    os_notifications: document.getElementById('cfgNotify').checked,
    auto_detect_device: document.getElementById('cfgDetect').checked,
    snmp_enabled: document.getElementById('cfgSnmp').checked,
    snmp_community: document.getElementById('cfgComm').value.trim() || 'public'
  });
  closeModal();
}

function importTxt(inp) {
  const f = inp.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = () => api('import_txt', { content: r.result });
  r.readAsText(f);
  inp.value = '';
}

async function saveWorkspaceFile() {
  const res = await fetch('/api/workspace_export');
  const blob = await res.blob();
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'vmping_workspace.json';
  a.click();
}

function loadWorkspaceFile(inp) {
  const f = inp.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = () => {
    try {
      const data = JSON.parse(r.result);
      api('workspace_import', data);
    } catch (e) { alert('Некорректный JSON-файл профиля'); }
  };
  r.readAsText(f);
  inp.value = '';
}

setInterval(fetchState, 900);
fetchState();
</script>
</body>
</html>
"""

# =====================================================================
# 7. МНОГОПОТОЧНЫЙ HTTP-СЕРВЕР (СОВМЕСТИМ С PYTHON 3.5+)
# =====================================================================
class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

class NocHttpHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj: Any, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_str: str):
        body = html_str.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            self._send_html(INDEX_HTML)
        elif path == "/api/state":
            self._send_json(noc.get_state_payload())
        elif path == "/api/subnet_scan_status":
            self._send_json(subnet_scan_state)
        elif path == "/api/shift_report":
            self._send_html(noc.generate_shift_html())
        elif path == "/api/workspace_export":
            data = json.dumps(noc.get_workspace_dict(), indent=4, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="vmping_workspace.json"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/api/export_csv":
            lines = ["timestamp,host,status,loss_count,avg_rtt"]
            for r in noc.global_ping_log:
                lines.append("{},{},{},{},{:.1f}".format(r[0], r[1], r[2], r[3], r[4]))
            body = "\n".join(lines).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="vmping_log.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}

        path = urlparse(self.path).path

        if path == "/api/add_hosts":
            items = [x.strip() for x in data.get("raw", "").replace(",", " ").split() if x.strip()]
            for h in items:
                noc.add_host(h)
            self._send_json({"ok": True})

        elif path == "/api/add_bulk_named":
            for it in data.get("items", []):
                noc.add_host(it.get("host", ""), display_name=it.get("name"))
            self._send_json({"ok": True})

        elif path == "/api/import_txt":
            for line in data.get("content", "").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(maxsplit=1)
                noc.add_host(parts[0], display_name=parts[1] if len(parts) > 1 else parts[0])
            self._send_json({"ok": True})

        elif path == "/api/start":
            noc.start()
            self._send_json({"ok": True})

        elif path == "/api/stop":
            noc.stop()
            self._send_json({"ok": True})

        elif path == "/api/clear_all":
            noc.clear_all_stats()
            self._send_json({"ok": True})

        elif path == "/api/remove_all":
            noc.remove_all()
            self._send_json({"ok": True})

        elif path == "/api/remove_host":
            noc.remove_host(data.get("host", ""))
            self._send_json({"ok": True})

        elif path == "/api/clear_card":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
                if n:
                    n.clear_stats()
            self._send_json({"ok": True})

        elif path == "/api/toggle_mute":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
                if n:
                    n.muted = not n.muted
            self._send_json({"ok": True})

        elif path == "/api/toggle_pause":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
                if n:
                    n.paused = not n.paused
            self._send_json({"ok": True})

        elif path == "/api/bulk_mute":
            hosts = data.get("hosts", [])
            with noc.lock:
                targets = [noc.nodes[h] for h in hosts if h in noc.nodes]
                any_unmuted = any(not t.muted for t in targets)
                for t in targets:
                    t.muted = any_unmuted
            self._send_json({"ok": True})

        elif path == "/api/bulk_pause":
            for h in data.get("hosts", []):
                with noc.lock:
                    if h in noc.nodes:
                        noc.nodes[h].paused = not noc.nodes[h].paused
            self._send_json({"ok": True})

        elif path == "/api/bulk_remove":
            for h in data.get("hosts", []):
                noc.remove_host(h)
            self._send_json({"ok": True})

        elif path == "/api/update_node":
            h = data.get("host", "")
            with noc.lock:
                n = noc.nodes.get(h)
                if n:
                    for fld in ("display_name", "group_tag", "parent_host", "notes", "ssh_user", "map_x", "map_y"):
                        if fld in data:
                            setattr(n, fld, data[fld])
            self._send_json({"ok": True})

        elif path == "/api/bulk_coords":
            with noc.lock:
                for u in data.get("updates", []):
                    n = noc.nodes.get(u.get("host", ""))
                    if n:
                        n.map_x = float(u.get("map_x", 0))
                        n.map_y = float(u.get("map_y", 0))
            self._send_json({"ok": True})

        elif path == "/api/redetect":
            with noc.lock:
                n = noc.nodes.get(data.get("host", ""))
            if n:
                n.run_device_detection(reset_mac=True)
            self._send_json({"ok": True})

        elif path == "/api/ssh":
            h = data.get("host", "")
            user = data.get("user", "root")
            with noc.lock:
                n = noc.nodes.get(h)
                if n:
                    n.ssh_user = user
                    clean = n.clean_host
                else:
                    clean, _ = parse_target(h)
            launch_terminal_command("ssh {}@{}".format(user, clean))
            self._send_json({"ok": True})

        elif path == "/api/telnet":
            h = data.get("host", "")
            clean, _ = parse_target(h)
            launch_terminal_command("telnet {}".format(clean))
            self._send_json({"ok": True})

        elif path == "/api/update_config":
            for k, v in data.items():
                cfg.set(k, v)
            cfg.save()
            self._send_json({"ok": True})

        elif path == "/api/workspace_import":
            noc.load_workspace_data(data)
            self._send_json({"ok": True})

        elif path == "/api/subnet_scan_start":
            prefix = data.get("prefix", "192.168.1").strip().rstrip(".")
            s = max(1, min(254, int(data.get("start", 1))))
            e = max(1, min(254, int(data.get("end", 254))))
            if s > e:
                s, e = e, s
            run_subnet_scan_bg(prefix, s, e)
            self._send_json({"ok": True})

        elif path == "/api/port_scan":
            host = data.get("host", "")
            raw_ports = data.get("ports", "")
            ports = []
            for part in raw_ports.split(","):
                part = part.strip()
                if "-" in part:
                    try:
                        a, b = map(int, part.split("-"))
                        ports.extend(range(a, min(b + 1, a + 200)))
                    except ValueError:
                        pass
                elif part.isdigit():
                    ports.append(int(part))
            out_lines = ["Сканирование {} ({} портов)...\n".format(host, len(ports))]
            for p in ports:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.5)
                if s.connect_ex((host, p)) == 0:
                    out_lines.append("[OPEN]   TCP/{}".format(p))
                s.close()
            out_lines.append("\nСканирование завершено.")
            self._send_json({"output": "\n".join(out_lines)})

        elif path == "/api/net_tool":
            tool = data.get("tool", "traceroute")
            host = data.get("host", "")
            if tool == "mtr":
                if not shutil.which("mtr"):
                    self._send_json({"output": "Утилита 'mtr' не установлена в системе."})
                    return
                try:
                    res = subprocess.run(
                        ["mtr", "-r", "-c", "10", "-n", host],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        universal_newlines=True, timeout=25
                    )
                    self._send_json({"output": res.stdout})
                except Exception as e:
                    self._send_json({"output": str(e)})
            else:
                cmd = ["traceroute", "-n", "-w", "2", host] if shutil.which("traceroute") else ["tracepath", "-n", host]
                try:
                    res = subprocess.run(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        universal_newlines=True, timeout=25
                    )
                    self._send_json({"output": res.stdout})
                except Exception as e:
                    self._send_json({"output": str(e)})
        else:
            self.send_error(404)

# =====================================================================
# 8. ТОЧКА ВХОДА И ЗАПУСК БРАУЗЕРА В РЕЖИМЕ ПРИЛОЖЕНИЯ
# =====================================================================
def open_app_browser(url: str):
    for browser in ("chromium", "chromium-browser", "yandex-browser", "google-chrome"):
        if shutil.which(browser):
            try:
                subprocess.Popen([browser, "--app={}".format(url)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except Exception:
                pass
    webbrowser.open(url)

def auto_save_loop():
    while True:
        interval = max(1, int(cfg.get("auto_save_min"))) * 60
        time.sleep(interval)
        try:
            with open(AUTO_SAVE_PATH, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["timestamp", "host", "status", "loss_count", "avg_rtt"])
                for r in noc.global_ping_log:
                    w.writerow(r)
        except Exception:
            pass

def on_exit():
    cfg.save()
    if cfg.get("auto_load_workspace"):
        try:
            noc.save_workspace(DEFAULT_WORKSPACE_PATH)
        except Exception:
            pass
    noc.stop()

atexit.register(on_exit)

if __name__ == "__main__":
    server = ThreadedHTTPServer(("127.0.0.1", 0), NocHttpHandler)
    port = server.server_address[1]
    url = "http://127.0.0.1:{}".format(port)

    threading.Thread(target=auto_save_loop, daemon=True).start()
    print("vmPingRUS v6.1 запущен на {}".format(url))
    print("Для остановки нажмите Ctrl+C или закройте окно.")

    threading.Timer(0.6, lambda: open_app_browser(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nЗавершение работы vmPingRUS...")
        server.shutdown()
