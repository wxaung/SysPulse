#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SysPulse 系统监控台 - 桌面版后端

仅依赖标准库 + psutil，在本机采集 CPU / 内存 / 磁盘 / 网络 / 电池 / 进程等数据，
通过本地 HTTP 接口提供给界面。默认以独立桌面窗口（WebView2）启动；
也可用 --browser 在系统浏览器中打开，或用 --serve 仅运行后台服务。

用法:
    python monitor.py                      # 独立窗口（桌面版）
    python monitor.py --browser            # 在默认浏览器中打开
    python monitor.py --serve --port 8765  # 仅启动服务，不打开界面
"""
from __future__ import annotations

import argparse
import getpass
import json
import mimetypes
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

try:
    import psutil
except ImportError:  # pragma: no cover
    print("缺少依赖 psutil，请先执行: python -m pip install psutil")
    raise SystemExit(1)

APP_NAME = "SysPulse"
APP_TITLE = "系统监控台"
WINDOW_TITLE = f"{APP_NAME} · {APP_TITLE}"
VERSION = "1.2.0"


def _resource_dir() -> Path:
    """源码运行时为脚本所在目录；PyInstaller 打包后为临时解包目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent


FROZEN = bool(getattr(sys, "frozen", False))
BASE_DIR = _resource_dir()
STATIC_DIR = BASE_DIR / "static"
ASSETS_DIR = BASE_DIR / "assets"

IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0

# 由 main() 填充，供请求处理函数读取
SAMPLER: "Sampler | None" = None
SYSTEM_INFO: dict = {}
SERVE_PORT = 0

GPU_BOX: dict = {"names": [], "ready": threading.Event()}

EDITION_ZH = {
    "Professional": "专业版",
    "Core": "家庭版",
    "CoreSingleLanguage": "家庭中文版",
    "CoreCountrySpecific": "家庭版",
    "Enterprise": "企业版",
    "Education": "教育版",
    "IoTEnterprise": "IoT 企业版",
    "ProfessionalEducation": "专业教育版",
    "ProfessionalWorkstation": "专业工作站版",
    "Server": "服务器版",
}

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}


# ---------------------------------------------------------------------------
# 静态系统信息
# ---------------------------------------------------------------------------
def _cpu_name() -> str:
    if IS_WIN:
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            ) as key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except Exception:
            pass
    return platform.processor() or "未知处理器"


def _os_label() -> str:
    name, release, version = platform.system(), platform.release(), platform.version()
    if IS_WIN:
        try:
            edition = platform.win32_edition() or ""
        except Exception:
            edition = ""
        base = name if release in name else f"{name} {release}"
        edition = EDITION_ZH.get(edition, edition)
        return " ".join(part for part in (base, edition, f"({version})") if part)
    return f"{name} {release} ({version})"


def _gpu_names() -> list[str]:
    try:
        if IS_WIN:
            out = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join \"`n\"",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            names = [line.strip() for line in out.stdout.splitlines() if line.strip()]
            virtual_keys = ("virtual display", "iddriver", "idddriver", "idd driver", "indirect display", "remote display", "parsec virtual", "mirage driver")
            return [n for n in names if not any(k in n.lower() for k in virtual_keys)]
        out = subprocess.run(
            ["sh", "-c", "lspci 2>/dev/null | grep -Ei 'vga|3d|display' | cut -d: -f3-"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return [line.strip() for line in out.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def _probe_gpu() -> None:
    try:
        GPU_BOX["names"] = _gpu_names()
    except Exception:
        GPU_BOX["names"] = []
    finally:
        GPU_BOX["ready"].set()


def _partitions() -> list[dict]:
    """固定磁盘分区及容量；跳过光驱等无介质设备。"""
    parts: list[dict] = []
    system_root = os.environ.get("SystemDrive", "C:").upper() + os.sep if IS_WIN else "/"
    for p in psutil.disk_partitions(all=False):
        opts = p.opts.lower()
        if IS_WIN and ("cdrom" in opts or not p.fstype):
            continue
        if not p.fstype:
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except Exception:
            continue
        parts.append(
            {
                "device": p.device,
                "mount": p.mountpoint,
                "fstype": p.fstype,
                "total": u.total,
                "used": u.used,
                "free": u.free,
                "percent": round(u.percent, 1),
                "primary": p.mountpoint.upper().rstrip("\\/") == system_root.upper().rstrip("\\/"),
            }
        )
    # 系统盘优先，其余按盘符排序
    parts.sort(key=lambda d: (not d["primary"], d["device"]))
    if parts and not any(d["primary"] for d in parts):
        parts[0]["primary"] = True
    return parts


def _interfaces() -> list[dict]:
    out: list[dict] = []
    try:
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
    except Exception:
        return out
    for name, addr_list in addrs.items():
        st = stats.get(name)
        ipv4 = next((a.address for a in addr_list if a.family == socket.AF_INET), None)
        mac = next((a.address for a in addr_list if a.family == getattr(psutil, "AF_LINK", -1)), None)
        up = bool(st and st.isup)
        if ipv4 and ipv4.startswith("127."):
            continue
        # 未连接且只有自动私有地址（169.254.x）的虚拟适配器不展示
        if not up and (not ipv4 or ipv4.startswith("169.254.")):
            continue
        out.append(
            {
                "name": name,
                "ipv4": ipv4,
                "mac": mac,
                "up": up,
                "speed_mbps": getattr(st, "speed", 0) if st else 0,
            }
        )
    out.sort(key=lambda x: (not x["up"], not bool(x["ipv4"]), x["name"]))
    return out


def _primary_ip() -> str | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


def collect_system_info() -> dict:
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    freq = None
    try:
        freq = psutil.cpu_freq()
    except Exception:
        pass
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    info = {
        "app": {"name": APP_NAME, "version": VERSION},
        "hostname": socket.gethostname(),
        "user": user,
        "os": {
            "name": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "arch": platform.machine(),
        },
        "os_label": _os_label(),
        "cpu": {
            "name": _cpu_name(),
            "physical": psutil.cpu_count(logical=False) or 0,
            "logical": psutil.cpu_count(logical=True) or 0,
            "freq_base_mhz": round(freq.max, 0) if freq and freq.max else None,
            "freq_now_mhz": round(freq.current, 0) if freq and freq.current else None,
        },
        "memory_total": mem.total,
        "swap_total": swap.total,
        "boot_time": psutil.boot_time(),
        "python": platform.python_version(),
        "primary_ip": _primary_ip(),
        "partitions": _partitions(),
        "interfaces": _interfaces(),
    }
    return info


# ---------------------------------------------------------------------------
# 动态指标采集
# ---------------------------------------------------------------------------
def _safe_disk_io():
    try:
        return psutil.disk_io_counters(perdisk=False)
    except Exception:
        return None


def _net_counters() -> dict[str, tuple[int, int]]:
    """{网卡名: (累计发送, 累计接收)}；排除回环、未启用网卡与 Hyper-V/WSL 虚拟网卡。"""
    out: dict[str, tuple[int, int]] = {}
    try:
        stats = psutil.net_if_stats()
        for name, io in psutil.net_io_counters(pernic=True).items():
            low = name.lower()
            if "loopback" in low or "vethernet" in low or "wsl" in low or "hyper-v" in low:
                continue
            st = stats.get(name)
            if st is not None and not st.isup:
                continue
            out[name] = (io.bytes_sent, io.bytes_recv)
    except Exception:
        pass
    return out


def _net_rates(prev: dict, now: dict, dt: float):
    up = down = 0.0
    sent_total = recv_total = 0
    active, best = None, -1.0
    for name, (sent, recv) in now.items():
        sent_total += sent
        recv_total += recv
        p_sent, p_recv = prev.get(name, (sent, recv))
        d_sent = max(0, sent - p_sent)
        d_recv = max(0, recv - p_recv)
        up += d_sent
        down += d_recv
        if d_sent + d_recv > best:
            best = d_sent + d_recv
            active = name
    return up / dt, down / dt, active, sent_total, recv_total


def _battery() -> dict:
    try:
        if not hasattr(psutil, "sensors_battery"):
            return {"present": False}
        b = psutil.sensors_battery()
        if b is None:
            return {"present": False}
        secs = b.secsleft
        try:
            secs = int(secs)
        except Exception:
            secs = -1
        if secs < 0 or secs > 7 * 24 * 3600:
            secs = None
        return {
            "present": True,
            "percent": round(float(b.percent), 1),
            "plugged": bool(b.power_plugged),
            "secsleft": secs,
        }
    except Exception:
        return {"present": False}


# ---------------------------------------------------------------------------
# 温度采集
# ---------------------------------------------------------------------------
# 分级阈值（摄氏度）：ACPI 热区 / Linux 传感器与显卡分别取值
# 现代笔记本 CPU 轻载即可到 70~80 °C，故偏高阈值取 80 °C；显卡一般在 83 °C 左右开始降频
TEMP_WARN_C = 80.0
TEMP_HOT_C = 92.0
TEMP_GPU_WARN_C = 80.0
TEMP_GPU_HOT_C = 88.0
_TEMP_RANK = {"normal": 0, "warm": 1, "hot": 2}


def _temp_level(temp: float, group: str) -> str:
    """按传感器类型把温度分为 normal / warm / hot 三档。"""
    warn, hot = (TEMP_GPU_WARN_C, TEMP_GPU_HOT_C) if group == "gpu" else (TEMP_WARN_C, TEMP_HOT_C)
    if temp >= hot:
        return "hot"
    if temp >= warn:
        return "warm"
    return "normal"


def _zone_label(instance: str) -> tuple[str, str]:
    """ACPI 热区实例名 → (显示名, 说明)。如 '\\_TZ.TZ01' → ('系统热区 TZ01', 'ACPI 热区 \\_TZ.TZ01')。"""
    raw = (instance or "").strip()
    low = raw.lower()
    tail = raw.rsplit(".", 1)[-1].upper() if raw else ""
    if "ectz" in low:
        name = "EC 热区"
    elif low.startswith("\\_tz") or "tz" in tail:
        name = f"系统热区 {tail}".strip()
    else:
        name = f"ACPI 热区 {tail}".strip()
    return name, f"ACPI 热区 {raw}".strip()


class _PdhThermal:
    """Windows：通过 PDH 性能计数器读取 ACPI 热区温度（普通用户权限即可，无需管理员）。

    计数器集 "Thermal Zone Information" 以开尔文返回温度；优先使用
    "High Precision Temperature"（0.1 K 精度，原始值 = K × 10），
    旧系统没有该计数器时退回 "Temperature"（1 K 精度）。
    """

    PDH_FMT_DOUBLE = 0x00000200
    PDH_FMT_NOCAP100 = 0x00008000
    PDH_MORE_DATA = 0x800007D2

    def __init__(self):
        self.available = False
        self._pdh = None
        self._query = None
        self._counter = None
        self._item_type = None
        self._scale = 10.0  # High Precision 为 0.1 K
        if not IS_WIN:
            return
        try:
            import ctypes
            from ctypes import wintypes

            class PDH_FMT_COUNTERVALUE(ctypes.Structure):
                class _U(ctypes.Union):
                    _fields_ = [
                        ("longValue", wintypes.LONG),
                        ("doubleValue", ctypes.c_double),
                        ("largeValue", ctypes.c_longlong),
                        ("AnsiStringValue", ctypes.c_char_p),
                        ("WideStringValue", wintypes.LPCWSTR),
                    ]

                _anonymous_ = ("u",)
                _fields_ = [("CStatus", wintypes.DWORD), ("u", _U)]

            class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
                _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", PDH_FMT_COUNTERVALUE)]

            pdh = ctypes.WinDLL("pdh", use_last_error=True)
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wintypes.HANDLE)]
            pdh.PdhOpenQueryW.restype = wintypes.LONG
            pdh.PdhAddEnglishCounterW.argtypes = [
                wintypes.HANDLE,
                wintypes.LPCWSTR,
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.HANDLE),
            ]
            pdh.PdhAddEnglishCounterW.restype = wintypes.LONG
            pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
            pdh.PdhCollectQueryData.restype = wintypes.LONG
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                ctypes.c_void_p,
            ]
            pdh.PdhGetFormattedCounterArrayW.restype = wintypes.LONG
            pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
            pdh.PdhCloseQuery.restype = wintypes.LONG

            query = wintypes.HANDLE()
            if (pdh.PdhOpenQueryW(None, None, ctypes.byref(query)) & 0xFFFFFFFF) != 0:
                return

            counter = wintypes.HANDLE()
            for path, scale in (
                (r"\Thermal Zone Information(*)\High Precision Temperature", 10.0),
                (r"\Thermal Zone Information(*)\Temperature", 1.0),
            ):
                candidate = wintypes.HANDLE()
                status = pdh.PdhAddEnglishCounterW(query, path, None, ctypes.byref(candidate)) & 0xFFFFFFFF
                if status == 0:
                    counter = candidate
                    self._scale = scale
                    break
            else:
                pdh.PdhCloseQuery(query)
                return

            self._pdh = pdh
            self._query = query
            self._counter = counter
            self._item_type = PDH_FMT_COUNTERVALUE_ITEM_W
            self.available = True
            self.read()  # 预热：首次采集建立计数器基线
        except Exception:
            self.available = False

    def read(self) -> list[tuple[str, float]]:
        """返回 [(热区实例名, 摄氏度)]；读取失败返回空列表。"""
        if not self.available:
            return []
        try:
            import ctypes
            from ctypes import wintypes

            pdh = self._pdh
            if (pdh.PdhCollectQueryData(self._query) & 0xFFFFFFFF) != 0:
                return []
            size = wintypes.DWORD(0)
            count = wintypes.DWORD(0)
            fmt = self.PDH_FMT_DOUBLE | self.PDH_FMT_NOCAP100
            status = pdh.PdhGetFormattedCounterArrayW(
                self._counter, fmt, ctypes.byref(size), ctypes.byref(count), None
            ) & 0xFFFFFFFF
            if status != self.PDH_MORE_DATA or not size.value:
                return []
            buf = ctypes.create_string_buffer(size.value)
            status = pdh.PdhGetFormattedCounterArrayW(
                self._counter, fmt, ctypes.byref(size), ctypes.byref(count), ctypes.cast(buf, ctypes.c_void_p)
            ) & 0xFFFFFFFF
            if status != 0:
                return []
            items = ctypes.cast(buf, ctypes.POINTER(self._item_type))
            out: list[tuple[str, float]] = []
            for i in range(count.value):
                item = items[i]
                # CStatus: 0 = VALID_DATA，1 = NEW_DATA
                if (item.FmtValue.CStatus & 0xFFFFFFFF) not in (0, 1):
                    continue
                raw = float(item.FmtValue.doubleValue)
                celsius = raw / self._scale - 273.15
                # 个别固件会给出明显不合理的读数（如 0 K 或数百摄氏度），直接丢弃
                if raw <= 0 or not (-40.0 <= celsius <= 150.0):
                    continue
                out.append((item.szName or "", round(celsius, 1)))
            return out
        except Exception:
            return []


class _NvidiaTemp(threading.Thread):
    """后台线程：每 3 秒调用一次 nvidia-smi 读取 NVIDIA 独显温度。

    nvidia-smi 每次启动约 100~200 毫秒，放在独立线程里避免阻塞主采样节奏；
    未检测到 nvidia-smi 时线程直接结束，不产生任何开销。
    """

    INTERVAL = 3.0

    def __init__(self):
        super().__init__(name="syspulse-gpu-temp", daemon=True)
        self._lock = threading.Lock()
        self._exe: str | None = None
        self._rows: list[dict] = []
        self._fails = 0
        self._stop_evt = threading.Event()

    def stop(self) -> None:
        self._stop_evt.set()

    def _find_exe(self) -> str | None:
        exe = shutil.which("nvidia-smi")
        if exe:
            return exe
        if IS_WIN:
            root = os.environ.get("SystemRoot", r"C:\Windows")
            for path in (
                os.path.join(root, "System32", "nvidia-smi.exe"),
                r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
            ):
                if os.path.isfile(path):
                    return path
        return None

    def run(self) -> None:
        self._exe = self._find_exe()
        if not self._exe:
            return
        while not self._stop_evt.is_set():
            rows = self._poll()
            with self._lock:
                if rows is None:
                    self._fails += 1
                    if self._fails >= 3:  # 连续失败（驱动重置 / 独显被禁用）时清空，避免展示过期读数
                        self._rows = []
                else:
                    self._rows = rows
                    self._fails = 0
            self._stop_evt.wait(self.INTERVAL)

    def _poll(self) -> list[dict] | None:
        try:
            proc = subprocess.run(
                [self._exe, "--query-gpu=index,name,temperature.gpu", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        rows: list[dict] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                index = int(parts[0])
                temp = float(parts[-1])
            except ValueError:
                continue  # 不支持温度查询的显卡会返回 [N/A]
            name = ",".join(parts[1:-1]).strip()
            if name.upper().startswith("NVIDIA "):
                name = name[7:].strip()
            if not (-40.0 <= temp <= 150.0):
                continue
            rows.append({"index": index, "name": name or "NVIDIA 显卡", "temp": round(temp, 1)})
        return rows

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._rows]


class TemperatureReader:
    """汇总各温度来源：Windows ACPI 热区（PDH）+ NVIDIA 显卡（后台轮询）；类 Unix 系统走 psutil。"""

    def __init__(self):
        self._pdh = _PdhThermal()
        self._nvidia = _NvidiaTemp()
        self._nvidia.start()
        self._linux = (not IS_WIN) and hasattr(psutil, "sensors_temperatures")

    def stop(self) -> None:
        self._nvidia.stop()

    def _linux_sensors(self) -> list[dict]:
        out: list[dict] = []
        try:
            chips = psutil.sensors_temperatures() or {}
        except Exception:
            return out
        for chip, entries in chips.items():
            for i, entry in enumerate(entries or []):
                cur = getattr(entry, "current", None)
                if cur is None or not (-40.0 <= cur <= 150.0):
                    continue
                label = (getattr(entry, "label", "") or "").strip()
                name = label or chip
                detail = chip if not label or label == chip else f"{chip} · {label}"
                out.append(
                    {
                        "id": f"{chip}:{label}:{i}",
                        "name": name,
                        "detail": detail,
                        "group": "cpu",
                        "temp": round(float(cur), 1),
                        "level": _temp_level(float(cur), "cpu"),
                    }
                )
                if len(out) >= 8:
                    return out
        return out

    def read(self) -> list[dict]:
        sensors: list[dict] = []
        for instance, temp in self._pdh.read():
            label, detail = _zone_label(instance)
            sensors.append(
                {
                    "id": f"acpi:{instance}",
                    "name": label,
                    "detail": detail,
                    "group": "acpi",
                    "temp": temp,
                    "level": _temp_level(temp, "acpi"),
                }
            )
        if self._linux:
            seen = {s["id"] for s in sensors}
            for item in self._linux_sensors():
                if item["id"] not in seen:
                    seen.add(item["id"])
                    sensors.append(item)
        for row in self._nvidia.snapshot():
            sensors.append(
                {
                    "id": f"gpu:{row['index']}",
                    "name": row["name"],
                    "detail": "显卡核心温度",
                    "group": "gpu",
                    "temp": row["temp"],
                    "level": _temp_level(row["temp"], "gpu"),
                }
            )
        return sensors


def _temps_payload(sensors: list[dict], ts_ms: int) -> dict:
    """把传感器列表整理为快照字段：整体状态取最高档，peak 为最热的传感器。"""
    if not sensors:
        return {"available": False, "ts": ts_ms, "sensors": [], "peak": None, "level": "none"}
    peak = max(sensors, key=lambda s: s["temp"])
    level = max((s["level"] for s in sensors), key=lambda lv: _TEMP_RANK.get(lv, 0))
    return {
        "available": True,
        "ts": ts_ms,
        "sensors": sensors,
        "peak": {"id": peak["id"], "name": peak["name"], "temp": peak["temp"], "level": peak["level"]},
        "level": level,
    }


class _WinProc:
    """基于 Toolhelp32 快照 + GetProcessTimes 的轻量进程采样器。

    psutil.process_iter 在 Windows 上逐个打开进程读取 CPU/内存，约 400 个进程需要 2~3 秒；
    这里直接用原生 API，一次全量采样约 10 毫秒，可放心按 1 秒节奏运行。
    """

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def __init__(self):
        self.available = False
        if not IS_WIN:
            return
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            class FILETIME(ctypes.Structure):
                _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

            class PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
            k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(FILETIME),
                ctypes.POINTER(FILETIME),
                ctypes.POINTER(FILETIME),
                ctypes.POINTER(FILETIME),
            ]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]

            self._ct = ctypes
            self._k32 = k32
            self._ENTRY = PROCESSENTRY32W
            self._FILETIME = FILETIME
            self._PMC = PMC
            self._entry_size = ctypes.sizeof(PROCESSENTRY32W)
            self._pmc_size = ctypes.sizeof(PMC)
            self._invalid_handle = ctypes.c_void_p(-1).value
            self.available = True
        except Exception:
            self.available = False

    def _snapshot(self):
        ct, k32 = self._ct, self._k32
        handle = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if not handle or handle == self._invalid_handle:
            return []
        try:
            rows = []
            entry = self._ENTRY()
            entry.dwSize = self._entry_size
            ok = k32.Process32FirstW(handle, ct.byref(entry))
            while ok:
                rows.append((int(entry.th32ProcessID), entry.szExeFile, int(entry.cntThreads)))
                ok = k32.Process32NextW(handle, ct.byref(entry))
            return rows
        finally:
            k32.CloseHandle(handle)

    def collect(self, cores: int, prev: dict, dt: float, mem_total: int, limit: int = 8):
        ct, k32 = self._ct, self._k32
        created, exited, kern, usr = self._FILETIME(), self._FILETIME(), self._FILETIME(), self._FILETIME()
        pmc = self._PMC()
        pmc.cb = self._pmc_size
        rows: list[dict] = []
        now_cpu: dict[int, float] = {}

        for pid, name, threads in self._snapshot():
            if pid == 0:  # System Idle Process 的“CPU 时间”其实是空闲时间，必须排除
                continue
            cpu = 0.0
            rss = 0
            hp = k32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if hp:
                try:
                    if k32.GetProcessTimes(hp, ct.byref(created), ct.byref(exited), ct.byref(kern), ct.byref(usr)):
                        secs = (((kern.hi << 32) | kern.lo) + ((usr.hi << 32) | usr.lo)) / 1e7
                        now_cpu[pid] = secs
                        last = prev.get(pid)
                        if last is not None and dt > 0:
                            cpu = max(0.0, min(100.0, (secs - last) / dt / cores * 100.0))
                    if k32.K32GetProcessMemoryInfo(hp, ct.byref(pmc), pmc.cb):
                        rss = int(pmc.WorkingSetSize)
                finally:
                    k32.CloseHandle(hp)
            rows.append(
                {
                    "pid": pid,
                    "name": name or "未知进程",
                    "cpu": round(cpu, 1),
                    "mem": rss,
                    "mem_pct": round(rss / mem_total * 100.0, 2) if mem_total else 0.0,
                    "threads": threads,
                }
            )

        count = len(rows)
        top_cpu = sorted(rows, key=lambda r: (r["cpu"], r["mem"]), reverse=True)[:limit]
        top_mem = sorted(rows, key=lambda r: (r["mem"], r["cpu"]), reverse=True)[:limit]
        return top_cpu, top_mem, count, now_cpu


_WIN_PROC = _WinProc()


def _processes_psutil(cores: int, limit: int = 8):
    """跨平台后备实现（Linux / macOS 或原生采样不可用时）。"""
    rows: list[dict] = []
    attrs = ["pid", "name", "cpu_percent", "memory_info", "memory_percent", "num_threads"]
    for p in psutil.process_iter(attrs, ad_value=None):
        info = p.info
        try:
            if info["pid"] == 0:
                continue
            mi = info.get("memory_info")
            rss = int(mi.rss) if mi is not None else 0
            raw = info.get("cpu_percent") or 0.0
            # psutil 的进程 CPU 以单核为 100%，换算为整机占比，便于与总占用对比
            cpu = round(min(100.0, raw / cores), 1)
            rows.append(
                {
                    "pid": info["pid"],
                    "name": info.get("name") or "未知进程",
                    "cpu": cpu,
                    "mem": rss,
                    "mem_pct": round(info.get("memory_percent") or 0.0, 2),
                    "threads": int(info.get("num_threads") or 0),
                }
            )
        except Exception:
            continue
    count = len(rows)
    top_cpu = sorted(rows, key=lambda r: (r["cpu"], r["mem"]), reverse=True)[:limit]
    top_mem = sorted(rows, key=lambda r: (r["mem"], r["cpu"]), reverse=True)[:limit]
    return top_cpu, top_mem, count, {}


def _collect_processes(cores: int, prev: dict, dt: float, mem_total: int, limit: int = 8):
    """返回 (top_cpu, top_mem, count, prev)。"""
    if _WIN_PROC.available:
        try:
            return _WIN_PROC.collect(cores, prev, dt, mem_total, limit)
        except Exception:
            pass
    return _processes_psutil(cores, limit)


class Sampler(threading.Thread):
    """后台采样线程：固定节奏采集指标，维护最新快照与历史趋势。"""

    def __init__(self, interval: float = 1.0, history: int = 180):
        super().__init__(name="syspulse-sampler", daemon=True)
        self.interval = max(0.2, float(interval))
        self._lock = threading.Lock()
        self._history: deque = deque(maxlen=history)
        self._temp_hist: deque = deque(maxlen=history)
        self._latest: dict = {"ready": False}
        self._stop_evt = threading.Event()
        self._cores = psutil.cpu_count(logical=True) or 1
        self._prev_proc: dict = {}
        self._temps = TemperatureReader()
        self.last_client = time.time()

    # ---------- 对外接口 ----------
    def stop(self) -> None:
        self._stop_evt.set()
        self._temps.stop()

    def touch(self) -> None:
        """页面在轮询时调用，用于判断是否有客户端在线。"""
        self.last_client = time.time()

    def snapshot(self) -> dict:
        with self._lock:
            data = dict(self._latest)
            data["history"] = list(self._history)
            temps = dict(data.get("temps") or {})
            temps["history"] = list(self._temp_hist)
            data["temps"] = temps
            return data

    # ---------- 采样循环 ----------
    def run(self) -> None:
        try:
            psutil.cpu_percent(percpu=True)  # 预热：首次调用恒为 0
        except Exception:
            pass
        prev_t = time.time()
        prev_net = _net_counters()
        prev_disk = _safe_disk_io()
        self._stop_evt.wait(min(0.25, self.interval))

        while not self._stop_evt.is_set():
            started = time.time()
            try:
                snap, point, net_now, disk_now = self._collect(prev_t, started, prev_net, prev_disk)
                prev_t, prev_net, prev_disk = started, net_now, disk_now
                with self._lock:
                    self._latest = snap
                    self._history.append(point)
                    peak = (snap.get("temps") or {}).get("peak")
                    if peak:
                        self._temp_hist.append([point[0], peak["temp"]])
            except Exception as exc:  # 单次采样失败不应中断服务
                print(f"[warn] 采样异常: {exc}")
            # 无客户端访问时降低采集频率，减少自身开销
            idle = (time.time() - self.last_client) > 20
            step = 3.0 if idle else self.interval
            self._stop_evt.wait(max(0.05, step - (time.time() - started)))

    def _collect(self, prev_t: float, now: float, prev_net: dict, prev_disk):
        dt = max(now - prev_t, 0.05)

        # CPU
        try:
            percpu = [round(float(v), 1) for v in psutil.cpu_percent(percpu=True)]
        except Exception:
            percpu = [0.0] * self._cores
        if not percpu:
            percpu = [0.0]
        cores = len(percpu)
        cpu_total = round(sum(percpu) / cores, 1)
        freq = None
        try:
            freq = psutil.cpu_freq()
        except Exception:
            pass

        # 内存
        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()

        # 磁盘容量与吞吐
        disks = _partitions()
        disk_now = _safe_disk_io()
        rd_bps = wr_bps = 0.0
        if disk_now is not None and prev_disk is not None:
            rd_bps = max(0.0, disk_now.read_bytes - prev_disk.read_bytes) / dt
            wr_bps = max(0.0, disk_now.write_bytes - prev_disk.write_bytes) / dt

        # 网络吞吐
        net_now = _net_counters()
        up_bps, down_bps, iface, sent_total, recv_total = _net_rates(prev_net, net_now, dt)

        # 进程（CPU 为两次采样之间的增量占比）
        top_cpu, top_mem, proc_count, self._prev_proc = _collect_processes(cores, self._prev_proc, dt, mem.total)

        ts_ms = round(now * 1000)
        # 温度（Windows ACPI 热区 + NVIDIA 显卡；类 Unix 走 psutil）
        try:
            temps = _temps_payload(self._temps.read(), ts_ms)
        except Exception:
            temps = _temps_payload([], ts_ms)
        snap = {
            "ready": True,
            "ts": ts_ms,
            "uptime": max(0.0, time.time() - psutil.boot_time()),
            "cpu": {
                "percent": cpu_total,
                "per_core": percpu,
                "logical": cores,
                "freq_now_mhz": round(freq.current, 0) if freq and freq.current else None,
                "freq_max_mhz": round(freq.max, 0) if freq and freq.max else None,
            },
            "memory": {
                "percent": round(mem.percent, 1),
                "used": mem.used,
                "available": mem.available,
                "total": mem.total,
                "swap_percent": round(swap.percent, 1),
                "swap_used": swap.used,
                "swap_total": swap.total,
            },
            "disks": disks,
            "disk_io": {"read_bps": round(rd_bps), "write_bps": round(wr_bps)},
            "net": {
                "up_bps": round(up_bps),
                "down_bps": round(down_bps),
                "iface": iface,
                "sent_total": sent_total,
                "recv_total": recv_total,
            },
            "battery": _battery(),
            "temps": temps,
            "processes": {"count": proc_count, "top_cpu": top_cpu, "top_mem": top_mem},
        }
        point = [
            ts_ms,
            cpu_total,
            round(mem.percent, 1),
            round(up_bps),
            round(down_bps),
            round(rd_bps),
            round(wr_bps),
        ]
        return snap, point, net_now, disk_now


def _process_detail(pid: int) -> dict | None:
    """单个进程的详细信息（点击进程行时按需查询）。"""
    try:
        p = psutil.Process(pid)
    except Exception:
        return None

    def safe(fn, default=None):
        try:
            return fn()
        except Exception:
            return default

    cores = psutil.cpu_count(logical=True) or 1
    mem = psutil.virtual_memory()
    raw_cpu = safe(lambda: p.cpu_percent(interval=0.15), 0.0) or 0.0
    cpu = round(min(100.0, raw_cpu / cores), 1)

    mi = safe(lambda: p.memory_info())
    rss = int(mi.rss) if mi is not None else 0
    vms = int(mi.vms) if mi is not None else 0

    ppid = safe(lambda: p.ppid())
    parent_name = None
    if ppid:
        parent_name = safe(lambda: psutil.Process(ppid).name())

    io = safe(lambda: p.io_counters())
    username = safe(lambda: p.username())
    cmdline = safe(lambda: p.cmdline(), []) or []
    status = safe(lambda: p.status(), "")
    create_time = safe(lambda: p.create_time())
    threads = safe(lambda: p.num_threads(), 0) or 0
    exe = safe(lambda: p.exe())
    cwd = safe(lambda: p.cwd())

    return {
        "pid": p.pid,
        "name": safe(lambda: p.name(), "未知进程") or "未知进程",
        "status": status,
        "cpu": cpu,
        "mem": rss,
        "vms": vms,
        "mem_pct": round(rss / mem.total * 100.0, 2) if mem.total else 0.0,
        "threads": threads,
        "username": username,
        "exe": exe,
        "cmdline": cmdline,
        "cwd": cwd,
        "create_time": create_time,
        "ppid": ppid,
        "parent_name": parent_name,
        "nice": safe(lambda: p.nice()),
        "io_read": int(io.read_bytes) if io is not None else None,
        "io_write": int(io.write_bytes) if io is not None else None,
    }


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------
def _system_payload() -> dict:
    if not GPU_BOX["ready"].is_set():
        GPU_BOX["ready"].wait(timeout=2.0)
    info = dict(SYSTEM_INFO)
    ready = GPU_BOX["ready"].is_set()
    info["gpus"] = list(GPU_BOX["names"]) if ready else []
    info["gpu_ready"] = ready
    info["port"] = SERVE_PORT
    return info


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    # ---------- 响应工具 ----------
    def _send(self, status: int, body: bytes = b"", ctype: str = "application/json; charset=utf-8", cache: str = "no-store"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (ConnectionError, OSError):
                pass

    def _json(self, obj, status: int = 200):
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, payload)

    def _serve_static(self, rel: str):
        rel = unquote(rel)
        target = (STATIC_DIR / rel).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            return self._json({"error": "forbidden"}, 403)
        if not target.is_file():
            return self._json({"error": "not found"}, 404)
        data = target.read_bytes()
        suffix = target.suffix.lower()
        ctype = MIME.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        cache = "no-store" if suffix == ".html" else "no-cache"
        self._send(200, data, ctype, cache)

    # ---------- 路由 ----------
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._serve_static("index.html")
        if path.startswith("/static/"):
            return self._serve_static(path[len("/static/"):])
        if path == "/api/health":
            return self._json({"ok": True, "app": APP_NAME, "version": VERSION, "ts": round(time.time() * 1000)})
        if path == "/api/system":
            return self._json(_system_payload())
        if path == "/api/stats":
            if SAMPLER is None:
                return self._json({"ready": False}, 503)
            SAMPLER.touch()
            return self._json(SAMPLER.snapshot())
        if path.startswith("/api/process/"):
            raw_pid = path[len("/api/process/"):].strip("/")
            if not raw_pid.isdigit():
                return self._json({"error": "无效的进程号"}, 400)
            detail = _process_detail(int(raw_pid))
            if detail is None:
                return self._json({"error": "进程不存在或已退出"}, 404)
            return self._json(detail)
        return self._json({"error": "not found", "path": path}, 404)

    do_HEAD = do_GET


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = not IS_WIN

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _bind(host: str, port: int):
    last: Exception | None = None
    for p in range(port, port + 30):
        try:
            return MonitorServer((host, p), Handler), p
        except OSError as exc:
            last = exc
    raise last  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 桌面窗口（基于 WebView2，由 pywebview 驱动）
# ---------------------------------------------------------------------------
DEFAULT_WINDOW = (1380, 900)
MIN_WINDOW = (430, 620)
# 原生标题栏底色（与页面深/浅主题的 --bg 一致）
TITLEBAR_COLORS = {"dark": (0x05, 0x08, 0x10), "light": (0xE6, 0xED, 0xF9)}

_SINGLE_HANDLE = None


def user_data_dir() -> Path:
    """桌面版的本地数据目录（WebView2 缓存、窗口位置、日志）。"""
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    target = root / APP_NAME
    try:
        target.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return target


def _setup_streams() -> None:
    """窗口模式下没有控制台（sys.stdout 为 None），把输出重定向到日志文件。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        stream = open(user_data_dir() / "app.log", "w", encoding="utf-8", buffering=1)
    except Exception:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _message_box(text: str, error: bool = False) -> None:
    if IS_WIN:
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, text, WINDOW_TITLE, 0x10 if error else 0x40)
            return
        except Exception:
            pass
    print(text)


def _acquire_single_instance() -> bool:
    """命名互斥量：桌面版只允许运行一个实例。"""
    global _SINGLE_HANDLE
    if not IS_WIN:
        return True
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.CreateMutexW(None, False, f"Local\\{APP_NAME}.Desktop")
        if not handle:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _SINGLE_HANDLE = handle
        return True
    except Exception:
        return True


def _find_window():
    """查找本应用的主窗口句柄。

    不能直接用 FindWindowW(标题)：资源管理器会为任务栏缩略图创建同名的
    TabProxyWindow，且排在 Z 序更前。这里按 WinForms 窗口类 + 标题精确匹配。
    """
    if not IS_WIN:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int

        found: list = []
        cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0 or n > 200:
                return True
            buf = ctypes.create_unicode_buffer(n + 2)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value != WINDOW_TITLE:
                return True
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, 128)
            if cls.value.startswith("WindowsForms10.Window"):
                found.append(hwnd)
            return True

        user32.EnumWindows(cb_type(_cb), 0)
        return found[0] if found else None
    except Exception:
        return None


def _focus_existing_window() -> bool:
    hwnd = _find_window()
    if not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _set_titlebar_theme(theme: str) -> None:
    """让原生标题栏跟随页面主题：Win11 直接指定底色，Win10 切换深/浅色标题栏。"""
    hwnd = _find_window()
    if not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes

        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        dark = ctypes.c_int(1 if theme != "light" else 0)
        # 先切换沉浸式深/浅色标题栏（决定标题文字与按钮的明暗），20 为新版属性、19 为 Win10 1809 旧属性
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark)) == 0:
                break
        # Win11 22000+ 支持直接指定标题栏底色；不支持的版本忽略（沿用系统深/浅标题栏配色）
        r, g, b = TITLEBAR_COLORS["light" if theme == "light" else "dark"]
        color = ctypes.c_uint(r | (g << 8) | (b << 16))
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(color), ctypes.sizeof(color))
    except Exception:
        pass


class _DesktopApi:
    """暴露给页面的桥接对象：页面切换主题时同步原生标题栏。"""

    def set_theme(self, theme: str) -> bool:
        _set_titlebar_theme("light" if theme == "light" else "dark")
        return True


def _on_screen(x: int, y: int, w: int, h: int) -> bool:
    """窗口至少要有 120×80 逻辑像素落在可见桌面范围内，避免换显示器后窗口“丢失”。"""
    if not IS_WIN:
        return True
    try:
        import ctypes

        scale = _aware_scale()
        px, py, pw, ph = x * scale, y * scale, w * scale, h * scale
        gsm = ctypes.windll.user32.GetSystemMetrics
        vx, vy, vw, vh = gsm(76), gsm(77), gsm(78), gsm(79)  # SM_*VIRTUALSCREEN（与当前进程 DPI 感知一致）
        ix = min(px + pw, vx + vw) - max(px, vx)
        iy = min(py + ph, vy + vh) - max(py, vy)
        return ix >= 120 * scale and iy >= 80 * scale
    except Exception:
        return True


def _aware_scale() -> float:
    """进程本身已是 DPI 感知时返回系统缩放比（如 1.5），否则返回 1.0。

    源码直跑时 Python 默认不感知 DPI，系统坐标已按缩放虚拟化；
    打包后的 exe 带 DPI 感知清单，拿到的是物理像素，需要换算到逻辑像素
    才能与 pywebview 的窗口坐标一致。
    """
    if not IS_WIN:
        return 1.0
    try:
        import ctypes

        awareness = ctypes.c_int(0)
        ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(awareness))
        if not awareness.value:
            return 1.0
        dpi = int(ctypes.windll.user32.GetDpiForSystem()) or 96
        return dpi / 96.0
    except Exception:
        return 1.0


def _work_area_rect() -> tuple[int, int, int, int] | None:
    """主屏可用工作区（逻辑像素）：(left, top, width, height)，已扣除任务栏。"""
    if not IS_WIN:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        rect = RECT()
        if not ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
            return None
        left, top = float(rect.left), float(rect.top)
        width, height = float(rect.right - rect.left), float(rect.bottom - rect.top)
        scale = _aware_scale()
        if scale != 1.0:
            left, top = left / scale, top / scale
            width, height = width / scale, height / scale
        return int(round(left)), int(round(top)), int(round(width)), int(round(height))
    except Exception:
        return None


def _work_area() -> tuple[int, int] | None:
    rect = _work_area_rect()
    return (rect[2], rect[3]) if rect else None


def _default_window_size() -> tuple[int, int]:
    """默认窗口尺寸：尽量舒展，但在小屏上自动收缩以完整落在桌面内。"""
    size = _work_area()
    if not size:
        return DEFAULT_WINDOW
    w = max(MIN_WINDOW[0], min(DEFAULT_WINDOW[0], size[0] - 80))
    h = max(MIN_WINDOW[1], min(DEFAULT_WINDOW[1], size[1] - 80))
    return w, h


def _load_window_state() -> dict:
    """读取上次关闭时的窗口位置与大小（逻辑像素）；无效则返回空字典（居中默认尺寸）。"""
    path = user_data_dir() / "window.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        dw, dh = _default_window_size()
        work = _work_area() or (20000, 20000)
        w = max(MIN_WINDOW[0], min(int(raw.get("width", dw)), min(20000, work[0])))
        h = max(MIN_WINDOW[1], min(int(raw.get("height", dh)), min(20000, work[1])))
        state = {"width": w, "height": h, "maximized": bool(raw.get("maximized"))}
        x, y = int(raw["x"]), int(raw["y"])
        if _on_screen(x, y, w, h):
            state.update({"x": x, "y": y})
        return state
    except Exception:
        return {}


def _save_window_state(fallback: dict) -> None:
    """关闭窗口时记录位置、大小与最大化状态（统一换算为逻辑像素，避免高 DPI 下重复缩放）。"""
    state = dict(fallback)
    if IS_WIN:
        try:
            import ctypes
            from ctypes import wintypes

            class WINDOWPLACEMENT(ctypes.Structure):
                _fields_ = [
                    ("length", wintypes.UINT),
                    ("flags", wintypes.UINT),
                    ("showCmd", wintypes.UINT),
                    ("ptMinPosition", wintypes.POINT),
                    ("ptMaxPosition", wintypes.POINT),
                    ("rcNormalPosition", wintypes.RECT),
                ]

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
            user32.GetDpiForWindow.argtypes = [wintypes.HWND]
            user32.GetDpiForWindow.restype = ctypes.c_uint
            hwnd = _find_window()
            if hwnd:
                scale = 1.0
                try:
                    dpi = user32.GetDpiForWindow(hwnd)
                    if dpi:
                        scale = dpi / 96.0
                except Exception:
                    scale = 1.0
                wp = WINDOWPLACEMENT()
                wp.length = ctypes.sizeof(WINDOWPLACEMENT)
                if user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
                    r = wp.rcNormalPosition
                    state = {
                        "x": int(round(r.left / scale)),
                        "y": int(round(r.top / scale)),
                        "width": max(MIN_WINDOW[0], int(round((r.right - r.left) / scale))),
                        "height": max(MIN_WINDOW[1], int(round((r.bottom - r.top) / scale))),
                        "maximized": int(wp.showCmd) == 3,  # SW_SHOWMAXIMIZED
                    }
        except Exception:
            pass
    try:
        (user_data_dir() / "window.json").write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass


def _run_desktop(url: str) -> bool:
    """在独立原生窗口中打开监控台。返回 False 表示窗口未能启动（调用方回退到浏览器）。"""
    try:
        import webview
    except Exception as exc:
        print(f"[warn] 桌面窗口组件不可用: {exc}")
        return False

    data_dir = user_data_dir()
    storage = data_dir / "webview"
    try:
        storage.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    icon = ASSETS_DIR / "app.ico"
    win = _load_window_state()
    dw, dh = _default_window_size()
    w = int(win.get("width", dw))
    h = int(win.get("height", dh))
    x, y = win.get("x"), win.get("y")
    if x is None or y is None:
        # 首次启动（或上次位置已失效）：在工作区内居中，避免被任务栏遮挡
        area = _work_area_rect()
        if area:
            ax, ay, aw, ah = area
            x = ax + max(0, (aw - w) // 2)
            y = ay + max(0, (ah - h) // 2)

    window = webview.create_window(
        WINDOW_TITLE,
        url=url + "?app=1",
        width=w,
        height=h,
        x=x,
        y=y,
        min_size=MIN_WINDOW,
        resizable=True,
        maximized=win.get("maximized", False),
        background_color="#050810",
        text_select=True,
        zoomable=False,
        js_api=_DesktopApi(),
    )

    def on_shown() -> None:
        # 窗口出现后先套用深色标题栏，页面加载完成后再按实际主题校正
        _set_titlebar_theme("dark")

    def on_loaded() -> None:
        theme = "dark"
        try:
            value = window.evaluate_js("document.documentElement.dataset.theme")
            if value in ("dark", "light"):
                theme = value
        except Exception:
            pass
        _set_titlebar_theme(theme)

    def on_closing() -> None:
        _save_window_state(
            {
                "x": window.x,
                "y": window.y,
                "width": window.width,
                "height": window.height,
            }
        )

    window.events.shown += on_shown
    window.events.loaded += on_loaded
    window.events.closing += on_closing

    try:
        webview.start(
            gui="edgechromium" if IS_WIN else None,
            icon=str(icon) if icon.is_file() else None,
            private_mode=False,
            storage_path=str(storage),
        )
    except Exception as exc:
        print(f"[错误] 桌面窗口启动失败: {exc}")
        return False
    return True


def _wait_forever() -> None:
    while True:
        time.sleep(3600)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    global SAMPLER, SYSTEM_INFO, SERVE_PORT

    _setup_streams()

    parser = argparse.ArgumentParser(description=f"{APP_NAME} {APP_TITLE} - 本机系统实时监控")
    parser.add_argument("--host", default=os.environ.get("SYSPULSE_HOST", "127.0.0.1"), help="监听地址（默认仅本机 127.0.0.1）")
    parser.add_argument("--port", type=int, default=int(os.environ.get("SYSPULSE_PORT", "8765")), help="监听端口（默认 8765，被占用时自动顺延）")
    parser.add_argument("--interval", type=float, default=1.0, help="采样间隔秒数（默认 1.0）")
    parser.add_argument("--browser", action="store_true", help="在系统默认浏览器中打开，而不是独立窗口")
    parser.add_argument("--serve", action="store_true", help="只启动本地服务，不开窗口也不开浏览器")
    parser.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)  # 旧参数兼容
    args = parser.parse_args(argv)

    if args.serve or args.no_browser:
        mode = "serve"
    elif args.browser:
        mode = "browser"
    else:
        mode = "desktop"

    if mode == "desktop" and not _acquire_single_instance():
        if not _focus_existing_window():
            _message_box(f"{APP_NAME} 已经在运行中。\n请切换到已打开的监控台窗口。")
        return 0

    index = STATIC_DIR / "index.html"
    if not index.is_file():
        msg = f"未找到页面文件: {index}"
        print(f"[错误] {msg}")
        if mode == "desktop" and FROZEN:
            _message_box(msg + "\n\n请重新下载或重新解压程序后再试。", error=True)
        return 1

    SYSTEM_INFO = collect_system_info()
    threading.Thread(target=_probe_gpu, name="gpu-probe", daemon=True).start()

    SAMPLER = Sampler(interval=args.interval)
    SAMPLER.start()

    try:
        server, port = _bind(args.host, args.port)
    except OSError as exc:
        msg = f"无法监听端口: {exc}"
        print(f"[错误] {msg}")
        if mode == "desktop" and FROZEN:
            _message_box(msg, error=True)
        return 1
    SERVE_PORT = port
    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{display_host}:{port}/"

    print("=" * 60)
    print(f"  {APP_NAME} {APP_TITLE}  v{VERSION}")
    print("-" * 60)
    print(f"  访问地址 : {url}")
    print(f"  主机     : {SYSTEM_INFO['hostname']}  |  {SYSTEM_INFO['os_label']}")
    print(f"  采样间隔 : {SAMPLER.interval:g} 秒")
    if mode == "desktop":
        print("  运行模式 : 桌面窗口（关闭窗口即退出）")
    elif mode == "browser":
        print("  运行模式 : 浏览器页面（在本窗口按 Ctrl+C 停止服务）")
    else:
        print("  运行模式 : 仅本地服务（按 Ctrl+C 停止）")
    print("=" * 60)

    server_thread = None
    try:
        if mode == "serve":
            try:
                server.serve_forever(poll_interval=0.4)
            except KeyboardInterrupt:
                print("\n正在停止监控服务...")
            return 0

        # 界面模式：HTTP 服务放到后台线程，主线程负责窗口或等待退出
        server_thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.4},
            name="http-server",
            daemon=True,
        )
        server_thread.start()

        if mode == "desktop":
            ok = _run_desktop(url)
            if not ok:
                print("[warn] 独立窗口不可用，改用默认浏览器打开")
                _message_box(
                    "未能启动独立窗口（可能缺少 Microsoft Edge WebView2 运行时，"
                    "或桌面窗口组件加载失败）。\n\n将改用默认浏览器打开监控台。",
                    error=True,
                )
                webbrowser.open(url)
                _wait_forever()
        else:
            webbrowser.open(url)
            _wait_forever()
    except KeyboardInterrupt:
        print("\n正在停止监控服务...")
    finally:
        SAMPLER.stop()
        try:
            server.shutdown()
        except Exception:
            pass
        server.server_close()
        if server_thread is not None:
            server_thread.join(timeout=2.0)
        print("监控服务已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
