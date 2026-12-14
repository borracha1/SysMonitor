"""
sys_monitor.py — Lightweight system monitor widget (TrafficMonitor replacement).

Shows, embedded in the Windows taskbar just left of the tray (default mode):
  - Network upload/download speed (psutil, no driver needed)
  - CPU usage % (psutil)
  - CPU temperature (LibreHardwareMonitor's local web server — needs LHM
    running; it reads the sensor via the signed PawnIO driver, HVCI-safe)
  - GPU usage % and temperature (NVIDIA's NVML — signed driver, works with
    Memory Integrity/HVCI ON)
  - Memory usage %

Display modes (config.ini -> [window] display_mode):
  - "taskbar"  : embedded INSIDE the taskbar, left of the tray chevron,
                 TrafficMonitor-style (child window of Shell_TrayWnd).
                 Falls back to "docked" for the session if embedding fails.
  - "docked"   : thin strip just ABOVE the taskbar.
  - "floating" : draggable box.

Design choices:
  - Pure stdlib GUI (tkinter) + psutil: no heavy GUI framework to install.
  - Sensor reading is best-effort (sensors.py): if LHM/NVML fail, CPU/GPU temps
    show "--" instead of crashing (mirrors the failure mode we fixed in
    TrafficMonitor, but gracefully instead of an unhandled exception).
  - Single instance enforced via a named mutex so you can't accidentally
    start it twice.
"""
import sys
import time
import ctypes
import ctypes.wintypes as wintypes
import threading
import traceback
import configparser
from app_paths import data_dir
from self_check import is_self_check, run_self_check
from datetime import datetime
from typing import Any

import psutil
import tkinter as tk
import tkinter.font as tkfont

from sensors import SensorReader
from ping_monitor import (PingMonitor, ping_settings, parse_ping_groups, fmt_ping_line,
                          ping_has_problem, ping_marker, ping_column_width, initial_ping_family,
                          show_toast)
from ping_config import save_ping_settings, save_window_settings
from net_split import PacketCounters, split_rates, net_column_width, net_family_at, is_click
from traffic_history import TrafficHistory, TrafficRecorder
from traffic_history_ui import LatencyHistoryWindow, TrafficHistoryWindow
from top_processes import TopProcessesMonitor
from disk_monitor import DiskMonitor, DiskSpaceNotifier, alert_disk, alert_disks
from disk_etw import DiskEtwClient
from disk_ui import DiskWindow
from ip_history import IpHistoryStore, IpConnectionsMonitor
from ip_enrichment import IpEnricher
from ip_reputation import IpReputationChecker
from ip_report_ui import IpReportWindow
from hover_tooltip import HoverTooltip
from taskbar_space import TaskbarSpaceMonitor, choose_layout
from taskbar_session import TaskbarSession
from screen_side import screen_key, load_side, save_side, monitor_device
from usage_limits import load_preferences, usage_color
from ui_scale import load_text_sizes, shrunk_icon_size

APP_NAME = "SysMonitor"
CONFIG_PATH = data_dir() / "config.ini"
CRASH_LOG_PATH = data_dir() / "crash.log"
EVENT_LOG_PATH = data_dir() / "sysmon.log"


# ---------------------------------------------------------------------------
# Diagnostic crash logging — DEBUG-9f3a
#
# The process was observed dying silently a few seconds after Windows boot
# (window flashes then disappears), with NO Windows Error Reporting APPCRASH
# entry for python.exe — meaning it's a normal Python process exit from an
# uncaught exception (interpreter prints traceback + exits), not an OS-level
# crash. Since the console window is hidden right after startup, that
# traceback is invisible. This logs it to crash.log instead, on both the
# main thread and any background thread (e.g. the Collector).
# ---------------------------------------------------------------------------
def _log_crash(kind: str, exc_type, exc_value, exc_tb):
    try:
        with open(CRASH_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"\n--- {kind} crash at {datetime.now().isoformat()} ---\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=f)
    except Exception:
        pass  # logging itself must never raise


def _install_crash_logging():
    def excepthook(exc_type, exc_value, exc_tb):
        _log_crash("main-thread", exc_type, exc_value, exc_tb)
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    def thread_excepthook(args):
        _log_crash(f"thread({args.thread.name})", args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook


_install_crash_logging()


def _log_event(msg: str):
    """Non-crash lifecycle events (embedding, Explorer restarts, fallbacks)."""
    try:
        if EVENT_LOG_PATH.exists() and EVENT_LOG_PATH.stat().st_size > 256_000:
            EVENT_LOG_PATH.unlink()
        with open(EVENT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Hide the console window (if any) as soon as we start.
#
# We intentionally run under regular python.exe (not pythonw.exe): on this
# machine, pythonw.exe's layered/alpha-blended Tkinter window silently fails
# to paint (a known Tcl/Tk-on-Windows quirk when no console is attached to
# the process). Using python.exe renders correctly, so instead we just hide
# the console window it creates, right after startup.
# ---------------------------------------------------------------------------
def hide_console_window():
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            SW_HIDE = 0
            user32.ShowWindow(hwnd, SW_HIDE)
    except Exception:
        pass  # non-fatal: worst case the console stays visible


if not is_self_check(sys.argv[1:]):
    hide_console_window()


# ---------------------------------------------------------------------------
# Single instance guard
# ---------------------------------------------------------------------------
def ensure_single_instance():
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, False, f"Global\\{APP_NAME}_SingleInstance")
    last_error = ctypes.GetLastError()
    ERROR_ALREADY_EXISTS = 183
    if last_error == ERROR_ALREADY_EXISTS:
        _log_crash("single-instance-exit", SystemExit, SystemExit(0),
                   None)
        print(f"{APP_NAME} already running. Exiting.")
        sys.exit(0)
    return mutex  # keep a reference alive for the process lifetime


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DEFAULTS = {
    "window": {
        # "taskbar" = embedded inside the taskbar (TrafficMonitor-style),
        # "docked" = strip just above the taskbar, "floating" = draggable box
        "display_mode": "taskbar",
        "net_split": "false",
        "x": "auto",       # "auto" = bottom-right near tray; else integer (floating mode only)
        "y": "auto",
        "opacity": "0.95",       # docked/floating only
        "always_on_top": "true",  # docked/floating only
        "font_size": "8",
        "icon_size": "8",
        "details_scale": "100",
        "bg_color": "#000000",   # docked/floating only (taskbar mode is transparent)
        "fg_color": "#e6e6e6",
        "accent_up": "#5fb0ff",
        "accent_down": "#ff9d5f",
        "update_interval_ms": "1000",
        "taskbar_width": "220",  # docked mode only (taskbar mode sizes itself from the font)
        "docked_height": "36",   # docked mode only
    },
    # Internet packet-loss monitor (ICMP, see ping_monitor.py)
    "ping": {
        "enabled": "true",
        "targets_v4": "8.8.8.8,1.1.1.1",
        "targets_v6": "2001:4860:4860::8888,2606:4700:4700::1111",
        "mode": "auto",
        "preferred": "ipv4",
        "return_clean_cycles": "60",
        "interval_ms": "1000",
        "timeout_ms": "1000",
        "window": "60",         # cycles in the sliding loss window (~1 min at 1 s)
        "notify": "true",       # Windows toast on loss / recovery
        "notify_ipv4": "true",
        "notify_ipv6": "true",
        "alert_after": "1",     # consecutive lost cycles before alerting
        "cooldown_s": "60",     # min seconds between loss toasts
        "mute_after_alerts": "5",  # 0 disables per-IP unstable notification muting
        "mute_window_s": "120",
        "unmute_after_s": "1800",
    },
    "disk": {
        "notify_low_space": "true",
    },
}


def load_config() -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    if CONFIG_PATH.exists():
        cfg.read(CONFIG_PATH, encoding="utf-8")
        # Resolve legacy keys before applying new defaults, or migration is masked.
        if not cfg.has_section("ping"):
            cfg.add_section("ping")
        settings = ping_settings(cfg["ping"])
        for key in ("targets_v4", "targets_v6"):
            cfg["ping"][key] = ",".join(settings[key])
        for section, values in DEFAULTS.items():
            if not cfg.has_section(section):
                cfg.add_section(section)
            for key, value in values.items():
                if key not in cfg[section]:
                    cfg[section][key] = value
    else:
        cfg.read_dict(DEFAULTS)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            cfg.write(f)
    return cfg


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def fmt_speed(bytes_per_sec: float) -> str:
    """Format a byte/s rate as Mbps (megabits/s, decimal — matches how
    ISPs and routers report speed: 1 Mbps = 1,000,000 bits/s)."""
    mbps = (bytes_per_sec * 8) / 1_000_000
    if mbps < 1:
        kbps = (bytes_per_sec * 8) / 1_000
        return f"{kbps:.0f} Kbps"
    return f"{mbps:.1f} Mbps"


PING_LOSS_COLOR = "#ff6b6b"


def fmt_temp(value) -> str:
    if value is None:
        return "--"
    return f"{value:.0f}"


# ---------------------------------------------------------------------------
# Taskbar geometry (Win32) — used by "docked" display mode
# ---------------------------------------------------------------------------
_user32 = ctypes.windll.user32


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


# HWND_TOPMOST re-assertion — DEBUG-9f3a follow-up (docked/floating modes)
#
# Windows keeps its own z-order *within* the topmost band. Explorer/the
# taskbar periodically re-asserts itself topmost, which silently pushes a
# top-level window behind it even though its WS_EX_TOPMOST flag never
# changes. tkinter's `-topmost` is "set once", so we re-assert every tick.
# Not needed in "taskbar" mode: there the widget is a child of the taskbar.
_HWND_TOPMOST = ctypes.wintypes.HWND(-1)
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010


def _reassert_topmost(hwnd: int):
    try:
        _user32.SetWindowPos(
            hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
        )
    except Exception:
        pass  # best-effort; a missed re-assert just means we retry next tick


def get_taskbar_rect():
    """
    Returns the main taskbar rect (Shell_TrayWnd) plus the left edge of the
    tray notification area. Returns None if the taskbar window can't be
    found (e.g. Explorer restarting).
    """
    tray = _user32.FindWindowW("Shell_TrayWnd", None)
    if not tray:
        return None
    rect = _RECT()
    if not _user32.GetWindowRect(tray, ctypes.byref(rect)):
        return None
    notify = _user32.FindWindowExW(tray, None, "TrayNotifyWnd", None)
    notify_left = rect.right
    if notify:
        nrect = _RECT()
        if _user32.GetWindowRect(notify, ctypes.byref(nrect)):
            notify_left = nrect.left
    return {
        "left": rect.left, "top": rect.top,
        "right": rect.right, "bottom": rect.bottom,
        "height": rect.bottom - rect.top,
        "notify_left": notify_left,
    }


# ---------------------------------------------------------------------------
# Taskbar embedding — display_mode = "taskbar" (TrafficMonitor technique)
#
# TrafficMonitor's Win11 taskbar window (Win11TaskbarDlg.cpp/TaskBarDlg.cpp)
# is an ordinary window made a *child* of Shell_TrayWnd via SetParent and
# placed left of TrayNotifyWnd, with a colour-keyed transparent background.
# Being part of the taskbar's own window tree, Explorer composites it with
# the taskbar: no z-order fight, it stays visible with the Start menu open.
#
# Two details are required for it to paint (found with isolated PoCs):
#  1. After SetParent, window coordinates are relative to the taskbar, so
#     y must be 0. Using the screen y (e.g. 1392) puts the window far below
#     the 48px-tall parent, i.e. invisible — this is why the first SetParent
#     attempt looked like a failure.
#  2. WS_EX_LAYERED must be applied AFTER SetParent. A non-layered child is
#     covered by the taskbar's XAML content bridge; layered + LWA_COLORKEY
#     applied post-reparent paints on top, with the key colour transparent.
#     So no Tk "-alpha"/"-topmost" in this mode (-alpha makes the window
#     layered before the reparent).
# Colour-keyed text pixels remain click-through; an alpha=1 sibling underneath
# catches background clicks across the entire widget without an opaque panel.
#
# Caveat: a cross-process parent/child attaches input queues, so the Tk
# thread must never block (all slow I/O lives in the Collector thread).
# ---------------------------------------------------------------------------
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_u32.FindWindowW.restype = wintypes.HWND
_u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
_u32.FindWindowExW.restype = wintypes.HWND
_u32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
_u32.GetParent.restype = wintypes.HWND
_u32.GetParent.argtypes = [wintypes.HWND]
_u32.SetParent.restype = wintypes.HWND
_u32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
_u32.GetWindow.restype = wintypes.HWND
_u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
_u32.IsWindow.restype = wintypes.BOOL
_u32.IsWindow.argtypes = [wintypes.HWND]
_u32.GetWindowRect.restype = wintypes.BOOL
_u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
_u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
_u32.SetWindowPos.restype = wintypes.BOOL
_u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT]
_u32.GetCursorPos.restype = wintypes.BOOL
_u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_u32.ShowWindow.restype = wintypes.BOOL
_u32.IsWindowVisible.argtypes = [wintypes.HWND]
_u32.IsWindowVisible.restype = wintypes.BOOL

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CHILD = 0x40000000
WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
LWA_COLORKEY = 0x1
LWA_ALPHA = 0x2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
GW_CHILD = 5

# Not pure black: TrafficMonitor notes pure-black keys break the right-click
# menu in Win11 dark mode. COLORREF is 0x00BBGGRR.
EMBED_KEY_COLOR = "#010101"
EMBED_KEY_COLORREF = 0x00010101


def _enable_dpi_awareness():
    """Per-monitor DPI awareness, so our coordinates match Explorer's
    (which is per-monitor aware) once we live inside its window tree."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _win_rect(hwnd):
    if not hwnd:
        return None
    r = wintypes.RECT()
    if not _u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return r


TRAFFIC_HISTORY_UI = None  # One process-wide window per history kind; set by main().
LATENCY_HISTORY_UI = None
TOP_PROCESSES = None  # One process-wide sampler of the top 3 programs; set by main().
DISK_MONITOR = None  # One process-wide disk collector and its window; set by main().
DISK_UI = None
IP_STORE = None  # Process-wide SQLite IP history, monitor, enricher, reputation and report window; set by main().
IP_MONITOR = None
IP_ENRICHER = None
IP_REPUTATION = None
IP_REPORT_UI = None
DISK_ICON_FALLBACK = ("Segoe UI Symbol", "\U0001F5B4")


def disk_icon_choice(families):
    """(font family, glyph) of the storage icon: Fluent's HardDrive if installed, else the 🖴 symbol."""
    return ("Segoe Fluent Icons", "\uEDA2") if "Segoe Fluent Icons" in families else DISK_ICON_FALLBACK


def _cursor_pos():
    point = wintypes.POINT()
    _u32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def find_taskbar():
    """Returns (Shell_TrayWnd, TrayNotifyWnd) handles; either may be None."""
    tray = _u32.FindWindowW("Shell_TrayWnd", None)
    if not tray:
        return None, None
    return tray, _u32.FindWindowExW(tray, None, "TrayNotifyWnd", None)


def wait_for_taskbar(timeout_s: float, wait=None, should_stop=None) -> bool:
    """At logon (or right after an Explorer restart) the taskbar may not
    exist yet; wait for it instead of falling back immediately."""
    deadline = time.monotonic() + timeout_s
    while True:
        if should_stop is not None and should_stop():
            return False
        tray, notify = find_taskbar()
        if tray and notify:
            return True
        if time.monotonic() >= deadline:
            return False
        if wait is not None:
            wait()
        else:
            time.sleep(1)


def enumerate_secondary_taskbars():
    """Enumerate top-level secondary bars, without assuming monitor count/order."""
    result = []
    previous = None
    while True:
        hwnd = _u32.FindWindowExW(None, previous, 'Shell_SecondaryTrayWnd', None)
        if not hwnd:
            return result
        result.append(hwnd)
        previous = hwnd


class TaskbarEmbedder:
    """Keeps one top-level HWND embedded in Shell_TrayWnd, docked just left
    of TrayNotifyWnd, and re-docks it when the tray width / taskbar height
    changes or Explorer is restarted."""

    def __init__(self, hwnd: int, width: int, on_height_change=None, catcher_hwnd=None,
                 target_tray=None, managed_targets=False):
        self.target_tray = target_tray
        self.managed_targets = managed_targets
        self._hidden = False
        self.catcher_hwnd = catcher_hwnd
        self.hwnd = hwnd
        self.width = width
        self.on_height_change = on_height_change
        self.tray = None
        self._height = None
        self.space_monitor = None
        self.widths = None
        self.width_provider = None
        self.shrink_provider = None
        self.side_provider = None
        self.on_layout_change = None
        self.on_font_change = None
        self._layout_key = None
        self._overflow_situations = set()
        self._positioning = False
        self.failure = None  # short reason of the last embed() failure

    def embed(self) -> bool:
        tray = self.target_tray if self.target_tray is not None else find_taskbar()[0]
        if not tray:
            self.failure = "taskbar window (Shell_TrayWnd) not found"
            return False
        if self.catcher_hwnd and not self._embed_catcher(tray):
            return False
        h = self.hwnd
        # Layered must be (re)applied only after the reparent (see header).
        ex = _u32.GetWindowLongPtrW(h, GWL_EXSTYLE)
        _u32.SetWindowLongPtrW(h, GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
        style = _u32.GetWindowLongPtrW(h, GWL_STYLE)
        _u32.SetWindowLongPtrW(h, GWL_STYLE, (style & ~WS_POPUP) | WS_CHILD)
        ctypes.set_last_error(0)
        _u32.SetParent(h, tray)
        if _u32.GetParent(h) != tray:
            err = ctypes.get_last_error()
            self.failure = f"widget SetParent refused (err={err})"
            _log_event(f"embed: SetParent refused (err={err})")
            _u32.SetWindowLongPtrW(h, GWL_STYLE, style)
            return False
        ex = _u32.GetWindowLongPtrW(h, GWL_EXSTYLE)
        _u32.SetWindowLongPtrW(h, GWL_EXSTYLE, ex | WS_EX_LAYERED)
        if not _u32.SetLayeredWindowAttributes(h, EMBED_KEY_COLORREF, 0, LWA_COLORKEY):
            _log_event(f"embed: SetLayeredWindowAttributes failed (err={ctypes.get_last_error()})")
        self.tray = tray
        self._height = None
        self.reposition()
        _log_event(f"embedded into taskbar (tray hwnd={tray}, width={self.width})")
        return True

    def _embed_catcher(self, tray):
        h = self.catcher_hwnd
        if not _u32.IsWindow(h):
            self.failure = f"catcher hwnd {h} is not a window"
            return False
        ex = _u32.GetWindowLongPtrW(h, GWL_EXSTYLE)
        _u32.SetWindowLongPtrW(h, GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
        style = _u32.GetWindowLongPtrW(h, GWL_STYLE)
        _u32.SetWindowLongPtrW(h, GWL_STYLE, (style & ~WS_POPUP) | WS_CHILD)
        ctypes.set_last_error(0)
        _u32.SetParent(h, tray)
        if _u32.GetParent(h) != tray:
            self.failure = f"catcher SetParent refused (err={ctypes.get_last_error()})"
            return False
        _u32.SetWindowLongPtrW(h, GWL_EXSTYLE, ex | WS_EX_LAYERED)
        if not _u32.SetLayeredWindowAttributes(h, 0, 1, LWA_ALPHA):
            self.failure = f"catcher SetLayeredWindowAttributes failed (err={ctypes.get_last_error()})"
            return False
        return True

    def healthy(self) -> bool:
        if not self.tray or not _u32.IsWindow(self.hwnd):
            return False
        tray = self.target_tray if self.target_tray is not None else find_taskbar()[0]
        return (tray == self.tray and _u32.IsWindow(tray) and _u32.GetParent(self.hwnd) == self.tray
                and (not self.catcher_hwnd or (_u32.IsWindow(self.catcher_hwnd)
                     and _u32.GetParent(self.catcher_hwnd) == self.tray)))

    def _set_visible(self, visible):
        if self._hidden == (not visible):
            return
        self._hidden = not visible
        for hwnd in (self.hwnd, self.catcher_hwnd):
            if hwnd:
                _u32.ShowWindow(hwnd, 4 if visible else 0)  # SW_SHOWNOACTIVATE / SW_HIDE

    def reposition(self):
        if self._positioning:
            return
        self._positioning = True
        try:
            self._reposition()
        finally:
            self._positioning = False

    def _reposition(self):
        tray = self.tray
        tr = _win_rect(tray)
        if tr is None:
            return
        nr = _win_rect(_u32.FindWindowExW(tray, None, "TrayNotifyWnd", None))
        right = nr.left if (nr and nr.right > nr.left) else tr.right
        height = tr.bottom - tr.top
        x = right - tr.left - self.width  # relative to the taskbar
        snapshot = None
        if self.space_monitor is not None:
            if self.managed_targets:
                snapshot = self.space_monitor.snapshot(tray)
            else:
                self.space_monitor.set_target(tray)
                snapshot = self.space_monitor.snapshot()
            bounds = (tr.left, tr.top, tr.right, tr.bottom)
            if snapshot is not None and (snapshot.hwnd != tray or snapshot.bounds != bounds):
                snapshot = None
            if self.target_tray is not None and snapshot is None:
                self._set_visible(False)
                return
            if self.target_tray is not None:
                right = snapshot.right[1]  # No TrayNotifyWnd on secondary bars.
            widths = self.width_provider() if self.width_provider else self.widths
            if widths is not None:
                side = self.side_provider() if self.side_provider else 'auto'
                shrink = self.shrink_provider() if self.shrink_provider else ()
                layout = choose_layout(snapshot, widths, right, side=side, shrink=shrink)
                key = (layout.side, layout.level, layout.font_size)
                self.width = layout.width
                x = layout.x - tr.left
                if key != self._layout_key:
                    previous = self._layout_key
                    self._layout_key = key
                    regions = (snapshot.left, snapshot.right) if snapshot is not None else None
                    _log_event(f'taskbar layout: side={side} regions={regions} widths={widths} '
                               f'shrink={shrink} layout={layout}')
                    if self.on_font_change and (previous is None or previous[2] != layout.font_size):
                        self.on_font_change(layout.font_size)
                    if self.on_layout_change:
                        self.on_layout_change(layout.level)
                if layout.overflow and snapshot is not None:
                    situation = (tray, bounds, snapshot.left, snapshot.right, widths)
                    if situation not in self._overflow_situations:
                        self._overflow_situations.add(situation)
                        _log_event(f'taskbar: no layout fits; using right level 2: {situation}')
        if self.target_tray is not None and snapshot is None:
            self._set_visible(False)
            return
        self._set_visible(True)
        if height != self._height:
            self._height = height
            if self.on_height_change:
                self.on_height_change(height)
        cur = _win_rect(self.hwnd)
        want = (tr.left + x, tr.top, tr.left + x + self.width, tr.top + height)
        if cur is None or (cur.left, cur.top, cur.right, cur.bottom) != want:
            _u32.SetWindowPos(self.hwnd, None, x, 0, self.width, height,
                              SWP_NOZORDER | SWP_NOACTIVATE)
        if self.catcher_hwnd:
            # First raise text; then insert the catcher immediately below it.
            _u32.SetWindowPos(self.hwnd, None, 0, 0, 0, 0,
                              SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            _u32.SetWindowPos(self.catcher_hwnd, self.hwnd, x, 0, self.width, height,
                              SWP_NOACTIVATE)
        # Stay above the taskbar's own XAML content-bridge sibling.
        if _u32.GetWindow(tray, GW_CHILD) != self.hwnd:
            _u32.SetWindowPos(self.hwnd, None, 0, 0, 0, 0,
                              SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


# ---------------------------------------------------------------------------
# Data collector (runs in a background thread; GUI never blocks on I/O)
# ---------------------------------------------------------------------------
class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.up_speed = 0.0
        self.down_speed = 0.0
        self.net_rates = None
        self.cpu_percent = 0.0
        self.mem_percent = 0.0
        self.cpu_temp = None
        self.gpu_temp = None
        self.gpu_usage = None
        self.cpu_temp_error = None
        self.lhm_reachable = None
        self.gpu_error = None
        self.ping: tuple[tuple[str, float, float | None, bool], ...] | None = None
        self.ping_family = "ipv4"
        self.ping_auto = True
        self.ping_other = ()

    def snapshot(self):
        with self.lock:
            return dict(
                up_speed=self.up_speed,
                down_speed=self.down_speed,
                net_rates=self.net_rates,
                cpu_percent=self.cpu_percent,
                mem_percent=self.mem_percent,
                cpu_temp=self.cpu_temp,
                gpu_temp=self.gpu_temp,
                gpu_usage=self.gpu_usage,
                cpu_temp_error=self.cpu_temp_error,
                lhm_reachable=self.lhm_reachable,
                gpu_error=self.gpu_error,
                ping=self.ping,
                ping_family=self.ping_family,
                ping_auto=self.ping_auto,
                ping_other=self.ping_other,
            )


class Collector(threading.Thread):
    def __init__(self, metrics: Metrics, interval_s: float = 1.0):
        super().__init__(daemon=True)
        self.metrics = metrics
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._sensors = SensorReader()
        self._last_net = psutil.net_io_counters()
        self._last_net_time = time.time()
        self._packets = PacketCounters(_log_event)
        self._last_packets = None

    def stop(self):
        self._stop.set()

    def run(self):
        # Prime psutil's internal CPU counter (first call after interval=None is always 0.0)
        psutil.cpu_percent(interval=None)
        while not self._stop.is_set():
            self._collect_once()
            self._stop.wait(self.interval_s)

    def _collect_once(self):
        now = time.time()
        net = psutil.net_io_counters()
        dt = max(now - self._last_net_time, 1e-6)
        up = (net.bytes_sent - self._last_net.bytes_sent) / dt
        down = (net.bytes_recv - self._last_net.bytes_recv) / dt
        self._last_net = net
        self._last_net_time = now

        cpu_percent = psutil.cpu_percent(interval=None)
        mem_percent = psutil.virtual_memory().percent

        packets = self._packets.read()
        rates = split_rates(up, down, self._last_packets, packets)
        self._last_packets = packets
        sensors = self._sensors.read()

        with self.metrics.lock:
            self.metrics.up_speed = up
            self.metrics.down_speed = down
            self.metrics.net_rates = rates
            self.metrics.cpu_percent = cpu_percent
            self.metrics.mem_percent = mem_percent
            for key, value in sensors.items():
                setattr(self.metrics, key, value)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
class MonitorWindow:
    """One visible widget. Lives in a Toplevel of the process-wide hidden
    Tk root (`master`); rebuilt (new Toplevel, same Tk) after Explorer
    restarts.

    Why not a fresh tk.Tk() per rebuild: the old Tk ends up in a reference
    cycle, so Python's *cyclic GC* frees it — and GC can run on the
    Collector thread. Freeing a Tcl interpreter from a thread other than
    its creator makes Tcl abort the whole process ("Tcl_AsyncDelete: async
    handler deleted by the wrong thread", exit 3). Reproduced in isolation;
    a single long-lived Tk + per-window Toplevel does not crash."""

    def __init__(self, master: tk.Tk, cfg: configparser.ConfigParser, metrics: Metrics, mode: str, ping_monitor=None,
                 space_monitor=None, taskbar_hwnd=None, session=None, taskbar_retry=False):
        self.session = session
        self.taskbar_hwnd = taskbar_hwnd
        self.space_monitor = space_monitor
        self._space_level = 0
        self.master = master
        self.ping_monitor = ping_monitor
        self.reconfigure_requested = False
        self._ping_editor = None
        self.full_cfg = cfg
        self.cfg = cfg["window"]
        self.metrics = metrics
        self.mode = mode
        self.exit_requested = False  # True only when the user chose "Fechar"
        self.embed_failed = False
        self.embed_failure = None
        self.retry_taskbar_requested = False
        self._retry_after_id = None
        self.click_catcher = None
        self.embedder = None
        self._closing = False
        self._after_id = None
        self._redock_counter = 0

        self.root = tk.Toplevel(master)
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)  # borderless
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        if self.mode == "taskbar":
            self.root.configure(bg=EMBED_KEY_COLOR)
        else:
            self.root.attributes("-topmost", self.cfg.getboolean("always_on_top"))
            self.root.attributes("-alpha", self.cfg.getfloat("opacity"))
            self.root.configure(bg=self.cfg["bg_color"])

        self._drag = {"x": 0, "y": 0}
        self.ping_enabled = cfg.getboolean("ping", "enabled", fallback=True)
        settings = ping_settings(cfg["ping"])
        self.ping_groups = {"ipv4": settings["targets_v4"], "ipv6": settings["targets_v6"]}
        self._ping_layout_family = initial_ping_family(settings["mode"], settings["preferred"], self.ping_groups)
        self.ping_timeout_ms = cfg.getint("ping", "timeout_ms", fallback=1000)
        self.ping_labels = []
        self._fg = self.cfg["fg_color"]
        self.net_split = self.cfg.getboolean("net_split", fallback=False)
        self._net_active = False
        self._net_cells = []
        self.disk_enabled = globals().get("DISK_MONITOR") is not None
        try:
            self._build_ui()
            self._place_window()
            self._bind_drag()
            self._bind_menu()
            self._bind_traffic_click()
            self._bind_hover()
        except Exception:
            if self.taskbar_hwnd is not None:
                self._destroy()
            raise

        self._after_id = self.root.after(200, self._tick)
        if taskbar_retry and self.mode == "docked":
            self._retry_after_id = self.root.after(60000, self._retry_taskbar)

    # -- layout ---------------------------------------------------------
    def _build_ui(self):
        if self.mode == "taskbar":
            self._build_embedded_ui()
            return

        bg = self.cfg["bg_color"]
        fg = self.cfg["fg_color"]
        sizes = self._text_sizes()
        self.font = tkfont.Font(root=self.root, family="Segoe UI", size=sizes["font_size"])
        self._status_icon_font = tkfont.Font(root=self.root, family="Segoe UI", size=sizes["icon_size"])
        font = self.font

        frame = tk.Frame(self.root, bg=bg)
        frame.pack(fill="both", expand=True)

        if self.mode == "docked":
            # Compact horizontal layout: two columns (net / cpu+gpu) + mem
            col1 = tk.Frame(frame, bg=bg)
            col2 = tk.Frame(frame, bg=bg)
            col1.pack(side="left", fill="y", padx=(8, 4))
            col2.pack(side="left", fill="y", padx=(4, 8))

            self.lbl_up = tk.Label(col1, text="↑ --", fg=self.cfg["accent_up"], bg=bg, font=font, anchor="w")
            self.lbl_down = tk.Label(col1, text="↓ --", fg=self.cfg["accent_down"], bg=bg, font=font, anchor="w")
            self.lbl_up.pack(anchor="w")
            self.lbl_down.pack(anchor="w")

            if self.ping_enabled:
                colp = self._build_ping_panel(frame, bg, font)
                colp.pack(side="left", fill="y", padx=(4, 4), before=col2)

            self.cpu_row = self._build_hardware_row(col2, 'cpu', bg, fg, font)
            self.gpu_row = self._build_hardware_row(col2, 'gpu', bg, fg, font)
            self.cpu_row.pack(anchor="w")
            self.gpu_row.pack(anchor="w")

            col_mem = tk.Frame(frame, bg=bg)
            col_mem.pack(side="left", fill="y", padx=(0, 8))
            self.lbl_mem_title = tk.Label(col_mem, text="MEM", fg=fg, bg=bg, font=font, anchor="center", bd=0, padx=0, pady=0)
            self.lbl_mem = tk.Label(col_mem, text="--%", fg=fg, bg=bg, font=font, anchor="center", bd=0, padx=0, pady=0)
            self.lbl_mem_title.pack(anchor="center")
            self.lbl_mem.pack(anchor="center")
            if getattr(self, "disk_enabled", False):
                self._build_disk_row(frame, bg, fg, font).pack(side="left", padx=(0, 8))
            self.lbl_status = tk.Label(frame, text="", fg="#ff6b6b", bg=bg, font=self._status_icon_font)
            self.lbl_status.pack(side="left")
        else:
            pad = dict(padx=6, pady=1)
            self.lbl_up = tk.Label(frame, text="↑ -- KB/s", fg=self.cfg["accent_up"], bg=bg, font=font, anchor="w")
            self.lbl_down = tk.Label(frame, text="↓ -- KB/s", fg=self.cfg["accent_down"], bg=bg, font=font, anchor="w")
            if self.ping_enabled:
                self.ping_panel = self._build_ping_panel(frame, bg, font)
            self.cpu_row = self._build_hardware_row(frame, 'cpu', bg, fg, font)
            self.gpu_row = self._build_hardware_row(frame, 'gpu', bg, fg, font)
            self.lbl_mem_title = None
            self.lbl_mem = tk.Label(frame, text="MEM: --%", fg=fg, bg=bg, font=font, anchor="w")
            self.lbl_status = tk.Label(frame, text="", fg="#ff6b6b", bg=bg, font=self._status_icon_font, anchor="w")

            widgets = (self.lbl_up, self.lbl_down) + ((self.ping_panel,) if self.ping_enabled else ()) \
                + (self.cpu_row, self.gpu_row, self.lbl_mem)
            if getattr(self, "disk_enabled", False):
                widgets += (self._build_disk_row(frame, bg, fg, font),)
            for w in widgets:
                w.pack(fill="x", **pad)
            self.lbl_status.pack(fill="x", padx=6)

            close_btn = tk.Label(frame, text="✕", fg=fg, bg=bg, font=("Segoe UI", 8), cursor="hand2")
            close_btn.place(relx=1.0, y=2, anchor="ne")
            close_btn.bind("<Button-1>", lambda e: self.quit())

    def _build_hardware_row(self, parent, metric, bg, fg, font):
        row = tk.Frame(parent, bg=bg, padx=2, pady=1)
        common: dict[str, Any] = dict(fg=fg, bg=bg, font=font, anchor="w", bd=0, padx=0, pady=0,
                      highlightthickness=0)
        prefix = metric.upper() + (': --%  ' if self.mode == 'floating' else ' --% ')
        usage = tk.Label(row, text=prefix, **common)
        temp = tk.Label(row, text='--°C' if self.mode == 'floating' else '--°', **common)
        usage.pack(side='left')
        temp.pack(side='left')
        setattr(self, 'lbl_' + metric, usage)
        setattr(self, 'lbl_' + metric + '_temp', temp)
        return row

    def _text_sizes(self):
        from ui_scale import load_text_sizes
        return load_text_sizes(self.full_cfg if hasattr(self, "full_cfg") else self.cfg)

    def _make_disk_fonts(self, size):
        family, self._disk_glyph = disk_icon_choice(set(tkfont.families(self.root)))
        self._disk_icon_font = tkfont.Font(root=self.root, family=family, size=size)

    def _build_disk_row(self, parent, bg, fg, font):
        """Docked: 2-line Option B slots (icon+letter / pct) + extra disks; floating: inline row."""
        self._make_disk_fonts(self._text_sizes()["icon_size"])
        self._disk_alert_count = 0
        self.disk_row = tk.Frame(parent, bg=bg)
        if self.mode == "docked":
            first = tk.Frame(self.disk_row, bg=bg)
            first.pack(side="left", fill="y")
            top = tk.Frame(first, bg=bg)
            top.pack(anchor="center")
            self.lbl_disk_icon = tk.Label(top, text=self._disk_glyph, fg=fg, bg=bg, font=self._disk_icon_font,
                                          bd=0, padx=0, pady=0)
            self.lbl_disk_letter = tk.Label(top, text="", fg=fg, bg=bg, font=font, anchor="w", bd=0, padx=0, pady=0)
            self.lbl_disk_icon.pack(side="left")
            self.lbl_disk_letter.pack(side="left")
            self.lbl_disk = tk.Label(first, text="", fg=fg, bg=bg, font=font, anchor="center", bd=0, padx=0, pady=0)
            self.lbl_disk.pack(anchor="center")
            self._disk_extra_frames = []
            self._disk_extra_slots = []
            for _ in range(5):
                slot = tk.Frame(self.disk_row, bg=bg)
                lbl_l = tk.Label(slot, text="", fg=fg, bg=bg, font=font, anchor="center", bd=0, padx=0, pady=0)
                lbl_p = tk.Label(slot, text="", fg=fg, bg=bg, font=font, anchor="center", bd=0, padx=0, pady=0)
                lbl_l.pack(anchor="center")
                lbl_p.pack(anchor="center")
                self._disk_extra_frames.append(slot)
                self._disk_extra_slots.append((lbl_l, lbl_p))
        else:
            self.lbl_disk_icon = tk.Label(self.disk_row, text=self._disk_glyph, fg=fg, bg=bg, font=self._disk_icon_font,
                                          bd=0, padx=0, pady=0)
            self.lbl_disk_letter = None
            self.lbl_disk = tk.Label(self.disk_row, text="", fg=fg, bg=bg, font=font, anchor="w", bd=0, padx=0, pady=0)
            self.lbl_disk_icon.pack(side="left")
            self.lbl_disk.pack(side="left")
            self._disk_extra_frames = []
            self._disk_extra_slots = []
        return self.disk_row

    def _compact_visibility(self, level=None):
        from compact_mode import load_compact_mode, visible_for_level
        if level is None:
            level = getattr(self, '_space_level', 0)
        cfg = self.full_cfg if hasattr(self, 'full_cfg') else configparser.ConfigParser()
        compact = load_compact_mode(cfg)
        net_available = getattr(self, '_net_available', getattr(self, '_net_active', False))
        return visible_for_level(
            level, compact,
            net_available=net_available,
            ping_enabled=getattr(self, 'ping_enabled', False),
            disk_enabled=getattr(self, 'disk_enabled', False),
        )

    def _position_hardware_parts(self):
        if self.mode != 'taskbar' or not hasattr(self, 'lbl_cpu_temp'):
            return
        if not self._compact_visibility()['hw']:
            self.lbl_cpu.place_forget()
            self.lbl_gpu.place_forget()
            self.lbl_cpu_temp.place_forget()
            self.lbl_gpu_temp.place_forget()
            return
        x, width = self._cols['hw']
        for metric in ('cpu', 'gpu'):
            usage = getattr(self, 'lbl_' + metric)
            temp = getattr(self, 'lbl_' + metric + '_temp')
            used = min(width, self.font.measure(usage.cget('text')))
            y = int(usage.place_info().get('y', 0))
            usage.place(x=x, y=y, width=used, height=self._line_h)
            temp.place(x=x + used, y=y, width=max(0, width - used), height=self._line_h)

    def _build_ping_panel(self, parent, bg, font):
        measured = tkfont.Font(root=self.root, font=font)
        width = ping_column_width(measured.measure, self.ping_groups[self._ping_layout_family], self.ping_timeout_ms)
        marker_width = measured.measure("v6·A ")
        height = measured.metrics("linespace")
        panel = tk.Frame(parent, bg=bg, width=width, height=2 * height)
        self.ping_panel = panel
        self._ping_font = measured
        panel.pack_propagate(False)
        common = dict(bg=bg, fg=self._fg, font=font, anchor="w", bd=0, padx=0, pady=0)
        self.ping_marker_label = tk.Label(panel, text="", **common)
        self.ping_marker_label.place(x=0, y=0, width=marker_width, height=height)
        self.ping_labels = [tk.Label(panel, text="", **common) for _ in range(2)]
        for index, label in enumerate(self.ping_labels):
            label.place(x=marker_width, y=index * height, width=width-marker_width, height=height)
        return panel

    def _build_embedded_ui(self):
        """Same content/format as the docked strip, laid out with fixed,
        font-measured columns on a transparent (colour-keyed) background."""
        key = EMBED_KEY_COLOR
        fg = self.cfg["fg_color"]
        sizes = self._text_sizes()
        self.font = tkfont.Font(root=self.root, family="Segoe UI", size=sizes["font_size"])
        self._status_icon_font = tkfont.Font(root=self.root, family="Segoe UI", size=sizes["icon_size"])
        self._line_h = self.font.metrics("linespace")
        if getattr(self, "disk_enabled", False):
            self._make_disk_fonts(sizes["icon_size"])  # Before the columns: they measure the glyph.
        self._calculate_embedded_columns()

        common: dict[str, Any] = dict(bg=key, font=self.font, anchor="w", bd=0, padx=0, pady=0, highlightthickness=0)
        self.lbl_up = tk.Label(self.root, text="↑ --", fg=self.cfg["accent_up"], **common)
        self.lbl_down = tk.Label(self.root, text="↓ --", fg=self.cfg["accent_down"], **common)
        if self.ping_enabled:
            self.ping_marker_label = tk.Label(self.root, text="", fg=fg, **common)
            self.ping_labels = [tk.Label(self.root, text="", fg=fg, **common) for _ in range(2)]
        self.lbl_cpu = tk.Label(self.root, text="CPU --% ", fg=fg, **common)
        self.lbl_gpu = tk.Label(self.root, text="GPU --% ", fg=fg, **common)
        self.lbl_cpu_temp = tk.Label(self.root, text="--°", fg=fg, **common)
        self.lbl_gpu_temp = tk.Label(self.root, text="--°", fg=fg, **common)
        centered: dict[str, Any] = {**common, "anchor": "center"}
        self.lbl_mem_title = tk.Label(self.root, text="MEM", fg=fg, **centered)
        self.lbl_mem = tk.Label(self.root, text="--%", fg=fg, **centered)
        if getattr(self, "disk_enabled", False):
            self._disk_alert_count = 0
            icon_common = {k: v for k, v in common.items() if k != "font"}
            self.lbl_disk_icon = tk.Label(self.root, text=self._disk_glyph, fg=fg, font=self._disk_icon_font,
                                          **icon_common)
            self.lbl_disk_letter = tk.Label(self.root, text="", fg=fg, **common)
            self.lbl_disk = tk.Label(self.root, text="", fg=fg, **centered)
            self._disk_extra_slots = [
                (tk.Label(self.root, text="", fg=fg, **centered),
                 tk.Label(self.root, text="", fg=fg, **centered))
                for _ in range(5)
            ]
        status_common = {k: v for k, v in common.items() if k != "font"}
        self.lbl_status = tk.Label(self.root, text="", fg="#ff6b6b", font=self._status_icon_font, **status_common)

    def _embedded_columns(self, level, measure=None, icon_measure=None, status_measure=None):
        default_measure = measure is None
        if default_measure:
            measure = self.font.measure
        pad, gap = 4, 5
        vis = self._compact_visibility(level)
        w_net = net_column_width(measure, vis['net_split'])
        w_ping = ping_column_width(
            measure, self.ping_groups[self._ping_layout_family], self.ping_timeout_ms
        ) if self.ping_enabled else 0
        w_hw = max(measure("CPU 100% 100°"), measure("GPU 100% 100°"))
        w_mem = max(measure("MEM"), measure("100%"))
        w_disk = 0
        if getattr(self, 'disk_enabled', False):
            icon_measure = icon_measure or self._disk_icon_font.measure
            w_first = max(icon_measure(self._disk_glyph) + measure(" Z:"), measure("100%"))
            extra_count = max(0, getattr(self, '_disk_alert_count', 0) - 1)
            if extra_count > 0:
                w_extra = max(measure("Z:"), measure("100%"))
                w_disk = w_first + extra_count * (4 + w_extra)
            else:
                w_disk = w_first
        if status_measure is None:
            status_font = getattr(self, '_status_icon_font', None) if default_measure else None
            status_measure = status_font.measure if status_font is not None else measure
        w_st = status_measure("⚠") + 2
        widths = {"net": w_net, "ping": w_ping, "hw": w_hw, "mem": w_mem}
        if w_disk:
            widths["disk"] = w_disk
        cols = {}
        x = pad
        placed_any = False
        for name in ("net", "ping", "hw", "mem", "disk"):
            if name not in widths:
                continue
            w = widths[name]
            if vis[name]:
                if placed_any:
                    x += gap
                cols[name] = (x, w)
                x += w
                placed_any = True
            else:
                cols[name] = (x + gap if placed_any else x, w)
        x_st = (x + 2) if placed_any else pad
        cols["st"] = (x_st, w_st)
        return cols, x_st + w_st + pad

    def _calculate_embedded_columns(self):
        self._cols, self.embed_width = self._embedded_columns(getattr(self, '_space_level', 0))
        self._ping_marker_width = self.font.measure("v6·A ")

    def _taskbar_measure_font(self, size):
        # Never measure candidates with the live font: it may already be shrunk.
        if not hasattr(self, '_taskbar_measure_fonts'):
            self._taskbar_measure_fonts = {}
        if size not in self._taskbar_measure_fonts:
            self._taskbar_measure_fonts[size] = tkfont.Font(
                root=self.root, family="Segoe UI", size=size)
        return self._taskbar_measure_fonts[size]

    def _taskbar_icon_font(self, size):
        """Measurement-only copy of the disk icon font at `size` (cached like the text one)."""
        if not hasattr(self, '_taskbar_icon_fonts'):
            self._taskbar_icon_fonts = {}
        if size not in self._taskbar_icon_fonts:
            self._taskbar_icon_fonts[size] = tkfont.Font(
                root=self.root, family=self._disk_icon_font.cget("family"), size=size)
        return self._taskbar_icon_fonts[size]

    def _taskbar_columns_at(self, level, size, icon_size=None):
        icon_size = size if icon_size is None else icon_size
        icon = self._taskbar_icon_font(icon_size).measure if getattr(self, 'disk_enabled', False) else None
        status = self._taskbar_measure_font(icon_size).measure
        return self._embedded_columns(level, self._taskbar_measure_font(size).measure, icon, status)

    def _taskbar_widths(self):
        sizes = self._text_sizes()
        return tuple(self._taskbar_columns_at(level, sizes["font_size"], sizes["icon_size"])[1] for level in range(3))

    def _taskbar_shrink(self):
        from taskbar_space import MIN_TASKBAR_FONT
        from ui_scale import shrunk_icon_size
        sizes = self._text_sizes()
        base_f, base_i = sizes["font_size"], sizes["icon_size"]
        return tuple(
            (size, tuple(self._taskbar_columns_at(level, size, shrunk_icon_size(base_f, base_i, size, MIN_TASKBAR_FONT))[1]
                         for level in range(3)))
            for size in range(base_f - 1, MIN_TASKBAR_FONT - 1, -1)
        )

    def _apply_taskbar_font(self, size, force=False):
        sizes = self._text_sizes()
        base_f, base_i = sizes["font_size"], sizes["icon_size"]
        if size is None:
            font_sz, icon_sz = base_f, base_i
        else:
            from taskbar_space import MIN_TASKBAR_FONT
            from ui_scale import shrunk_icon_size
            font_sz = size
            icon_sz = shrunk_icon_size(base_f, base_i, size, MIN_TASKBAR_FONT)
        cur_icon = self._disk_icon_font.cget('size') if getattr(self, 'disk_enabled', False) else (
            self._status_icon_font.cget('size') if hasattr(self, '_status_icon_font') else self.font.cget('size'))
        if not force and self.font.cget('size') == font_sz and cur_icon == icon_sz:
            return
        self.font.configure(size=font_sz)
        self._line_h = self.font.metrics("linespace")
        if hasattr(self, '_net_font'):
            self._net_font.configure(size=font_sz)
        if getattr(self, 'disk_enabled', False):
            self._disk_icon_font.configure(size=icon_sz)
        if hasattr(self, '_status_icon_font'):
            self._status_icon_font.configure(size=icon_sz)
        self._calculate_embedded_columns()
        self._layout_embedded(self.root.winfo_height())
        if hasattr(self, '_last_metrics'):
            self._update_net_split(self._last_metrics)

    def apply_text_sizes(self):
        """Apply current [window] font_size and icon_size live without rebuilding."""
        sizes = self._text_sizes()
        if self.mode == 'taskbar':
            if self.embedder is not None:
                self.embedder._layout_key = None
            self._apply_taskbar_font(None, force=True)
            self._refresh_taskbar_layout()
            return
        if hasattr(self, 'font'):
            self.font.configure(size=sizes["font_size"])
        if hasattr(self, '_net_font'):
            self._net_font.configure(size=sizes["font_size"])
        if getattr(self, 'disk_enabled', False) and hasattr(self, '_disk_icon_font'):
            self._disk_icon_font.configure(size=sizes["icon_size"])
        if hasattr(self, '_status_icon_font'):
            self._status_icon_font.configure(size=sizes["icon_size"])
        if self.ping_enabled and hasattr(self, '_ping_font'):
            self._ping_font.configure(size=sizes["font_size"])
            height = self._ping_font.metrics("linespace")
            marker_width = self._ping_font.measure("v6·A ")
            width = ping_column_width(self._ping_font.measure,
                                      self.ping_groups[self._ping_layout_family], self.ping_timeout_ms)
            self.ping_panel.config(width=width, height=2 * height)
            self.ping_marker_label.place_configure(x=0, y=0, width=marker_width, height=height)
            for index, label in enumerate(self.ping_labels):
                label.place_configure(x=marker_width, y=index * height, width=width - marker_width, height=height)
        if hasattr(self, '_last_metrics'):
            self._update_labels(self._last_metrics)
        if self.mode == 'docked':
            self._dock_to_taskbar()
        else:
            self.root.update_idletasks()
            self.root.geometry(f"{max(150, self.root.winfo_reqwidth())}x"
                               f"{max(130, self.root.winfo_reqheight())}")

    def _apply_space_level(self, level):
        if level == self._space_level:
            return
        self._space_level = level
        # Use the metrics already measured/rendered this tick. A second collector
        # snapshot here could change ping family after widths were chosen.
        if hasattr(self, '_last_metrics'):
            self._update_labels(self._last_metrics)
        self._calculate_embedded_columns()
        self._layout_embedded(self.root.winfo_height())

    def _relayout_ping(self, family):
        """Resize existing controls on the Tk thread, never rebuild/re-embed."""
        self._ping_layout_family = family
        if self.mode == "taskbar":
            self._calculate_embedded_columns()
            if self.embedder is not None:
                self.embedder.width = self.embed_width
            self._layout_embedded(self.root.winfo_height())
            if self.embedder is not None:
                self.embedder.reposition()
        else:
            width = ping_column_width(
                self._ping_font.measure, self.ping_groups[family], self.ping_timeout_ms)
            self.ping_panel.config(width=width)
            marker_width = self._ping_font.measure("v6·A ")
            for label in self.ping_labels:
                label.place_configure(width=width - marker_width)
            if self.mode == "docked":
                self._dock_to_taskbar()
            else:
                self.root.update_idletasks()
                self.root.geometry(f"{max(150, self.root.winfo_reqwidth())}x"
                                   f"{max(130, self.root.winfo_reqheight())}")

    def _layout_embedded(self, height: int):
        ls = self._line_h
        y0 = max(0, (height - 2 * ls) // 2)
        y1 = y0 + ls
        ym = max(0, (height - ls) // 2)
        vis = self._compact_visibility()
        placements = (
            (self.lbl_up, "net", y0), (self.lbl_down, "net", y1),
            *((label, "ping", y0 + i * ls) for i, label in enumerate(self.ping_labels)),
            (self.lbl_cpu, "hw", y0), (self.lbl_gpu, "hw", y1),
            (self.lbl_mem_title, "mem", y0), (self.lbl_mem, "mem", y1),
            (self.lbl_status, "st", ym),
        )
        for lbl, col, y in placements:
            if col != "st" and not vis[col]:
                lbl.place_forget()
                continue
            x, w = self._cols[col]
            if col == "ping":
                x += self._ping_marker_width
                w -= self._ping_marker_width
            if col == "st" and hasattr(self, "_status_icon_font"):
                st_h = self._status_icon_font.metrics("linespace")
                y_st = max(0, (height - st_h) // 2)
                lbl.place(x=x, y=y_st, width=w, height=min(height, st_h))
            else:
                lbl.place(x=x, y=y, width=w, height=ls)
        self._position_hardware_parts()
        if getattr(self, 'disk_enabled', False):
            extras = getattr(self, '_disk_extra_slots', ())
            if not vis['disk']:
                self.lbl_disk_icon.place_forget()
                if getattr(self, 'lbl_disk_letter', None) is not None:
                    self.lbl_disk_letter.place_forget()
                self.lbl_disk.place_forget()
                for lbl_l, lbl_p in extras:
                    lbl_l.place_forget()
                    lbl_p.place_forget()
            else:
                x, w = self._cols["disk"]
                w_icon = self._disk_icon_font.measure(self._disk_glyph)
                icon_h = self._disk_icon_font.metrics("linespace")
                w_first = max(w_icon + self.font.measure(" Z:"), self.font.measure("100%"))
                n = getattr(self, '_disk_alert_count', 0)
                if n <= 0:
                    y_icon = max(0, (height - icon_h) // 2)
                    x_icon = x + max(0, (w_first - w_icon) // 2)
                    self.lbl_disk_icon.place(x=x_icon, y=y_icon, width=w_icon, height=min(height, icon_h))
                    if getattr(self, 'lbl_disk_letter', None) is not None:
                        self.lbl_disk_letter.place_forget()
                    self.lbl_disk.place_forget()
                    for lbl_l, lbl_p in extras:
                        lbl_l.place_forget()
                        lbl_p.place_forget()
                else:
                    h_icon = min(height, icon_h)
                    y_icon = max(0, min(height - h_icon, y0 + (ls - h_icon) // 2))
                    self.lbl_disk_icon.place(x=x, y=y_icon, width=w_icon, height=h_icon)
                    if getattr(self, 'lbl_disk_letter', None) is not None:
                        self.lbl_disk_letter.place(x=x + w_icon, y=y0, width=max(0, w_first - w_icon), height=ls)
                    self.lbl_disk.place(x=x, y=y1, width=w_first, height=ls)
                    w_extra = max(self.font.measure("Z:"), self.font.measure("100%"))
                    for idx, (lbl_l, lbl_p) in enumerate(extras):
                        if idx < n - 1:
                            xi = x + w_first + 4 + idx * (4 + w_extra)
                            lbl_l.place(x=xi, y=y0, width=w_extra, height=ls)
                            lbl_p.place(x=xi, y=y1, width=w_extra, height=ls)
                        else:
                            lbl_l.place_forget()
                            lbl_p.place_forget()
        if self.ping_enabled:
            if not vis['ping']:
                self.ping_marker_label.place_forget()
            else:
                self.ping_marker_label.place(x=self._cols["ping"][0], y=y0,
                                             width=self._ping_marker_width, height=ls)

    def _place_window(self):
        self.root.update_idletasks()
        if self.mode == "taskbar":
            self._embed_in_taskbar()
        elif self.mode == "docked":
            self._dock_to_taskbar()
        else:
            w = max(150, self.root.winfo_reqwidth())
            h = max(130, self.root.winfo_reqheight())
            cfg_x, cfg_y = self.cfg["x"], self.cfg["y"]
            if cfg_x == "auto" or cfg_y == "auto":
                sw = self.root.winfo_screenwidth()
                sh = self.root.winfo_screenheight()
                x = sw - w - 20
                y = sh - h - 60
            else:
                x, y = int(cfg_x), int(cfg_y)
            self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _embed_in_taskbar(self):
        target = getattr(self, 'taskbar_hwnd', None)
        tray = target if target is not None else find_taskbar()[0]
        tr = _win_rect(tray)
        if tr is None:
            self._fail_embed(f"taskbar rect unavailable (hwnd={tray})")
            return
        height = tr.bottom - tr.top
        self._layout_embedded(height)
        # Map off-screen first so the not-yet-embedded window never flashes.
        self.root.geometry(f"{self.embed_width}x{height}+-32000+-32000")
        self.root.update_idletasks()
        self.root.update()
        wrapper = _u32.GetParent(self.root.winfo_id())  # Tk's real top-level HWND
        if not wrapper:
            self._fail_embed("Tk wrapper hwnd is 0")
            return
        self.click_catcher = tk.Toplevel(self.master)
        self.click_catcher.overrideredirect(True)
        self.click_catcher.configure(bg=EMBED_KEY_COLOR)
        self.click_catcher.geometry(f"{self.embed_width}x{height}+-32000+-32000")
        self.click_catcher.update_idletasks()
        catcher_hwnd = _u32.GetParent(self.click_catcher.winfo_id())
        if not catcher_hwnd:
            self._fail_embed("catcher hwnd is 0")
            return
        self.embedder = TaskbarEmbedder(wrapper, self.embed_width,
                                       on_height_change=self._layout_embedded,
                                       catcher_hwnd=catcher_hwnd, target_tray=target,
                                       managed_targets=getattr(self, 'session', None) is not None)
        self.embedder.side_provider = self._taskbar_side
        self.embedder.space_monitor = getattr(self, 'space_monitor', None)
        self.embedder.width_provider = self._taskbar_widths
        self.embedder.shrink_provider = self._taskbar_shrink
        self.embedder.on_font_change = self._apply_taskbar_font
        self.embedder.on_layout_change = self._apply_space_level
        if not self.embedder.embed():
            self._fail_embed(self.embedder.failure or "embed() failed (no reason recorded)")

    def _fail_embed(self, reason: str):
        self.embed_failed = True
        self.embed_failure = reason

    def _retry_taskbar(self):
        """Docked fallback: every 60 s check whether the taskbar is back; if so
        ask main() to rebuild in taskbar mode (same exit path as reconfigure)."""
        self._retry_after_id = None
        if self._closing:
            return
        tray, notify = find_taskbar()
        if tray and notify:
            self.retry_taskbar_requested = True
            self._destroy()
        else:
            self._retry_after_id = self.root.after(60000, self._retry_taskbar)

    def _dock_to_taskbar(self):
        """Docked mode: a thin strip directly ABOVE the taskbar. A top-level
        window overlapping the taskbar rect loses to Shell_TrayWnd in
        composition on Win11 even when TOPMOST; the in-taskbar look is the
        "taskbar" mode, which embeds as a child window instead."""
        rect = get_taskbar_rect()
        ping_width = 0
        if self.ping_enabled:
            font = tkfont.Font(root=self.root, family="Segoe UI", size=self.cfg.getint("font_size"))
            ping_width = ping_column_width(font.measure, self.ping_groups[self._ping_layout_family], self.ping_timeout_ms) + 12
        extra_net = 0
        if getattr(self, "_net_active", False):
            measure = self._net_font.measure
            extra_net = net_column_width(measure, True) - net_column_width(measure, False)
        w = self.cfg.getint("taskbar_width") + ping_width + extra_net
        if getattr(self, "_net_active", False) or getattr(self, "_disk_alert_count", 0) > 1:
            self.root.update_idletasks()
            w = max(w, self.root.winfo_reqwidth())
        h = self.cfg.getint("docked_height", fallback=36)
        if rect is None:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            self.root.geometry(f"{w}x{h}+{sw - w - 160}+{sh - h - 40}")
            return
        x = rect["notify_left"] - w
        y = rect["top"] - h
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _bind_drag(self):
        if self.mode != "floating":
            return  # taskbar/docked: position derives from the taskbar

        def start(e):
            self._drag["x"], self._drag["y"] = e.x, e.y
            self._drag_press = (e.x_root, e.y_root)

        def move(e):
            x = self.root.winfo_pointerx() - self._drag["x"]
            y = self.root.winfo_pointery() - self._drag["y"]
            self.root.geometry(f"+{x}+{y}")

        def release(e):
            self.cfg["x"] = str(self.root.winfo_x())
            self.cfg["y"] = str(self.root.winfo_y())
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                self.full_cfg.write(f)
            if is_click(getattr(self, "_drag_press", None), (e.x_root, e.y_root)):
                self._on_net_click()

        self.root.bind("<ButtonPress-1>", start)
        self.root.bind("<B1-Motion>", move)
        self.root.bind("<ButtonRelease-1>", release)

    def _taskbar_screen_key(self):
        embedder = getattr(self, 'embedder', None)
        tray = embedder.tray if embedder is not None else None
        if not tray:
            return None
        cached = getattr(self, '_taskbar_screen_cache', None)
        if cached is None or cached[0] != tray:
            cached = (tray, screen_key(monitor_device(tray)))
            self._taskbar_screen_cache = cached
        return cached[1]

    def _taskbar_side(self):
        key = self._taskbar_screen_key()
        return load_side(self.full_cfg, key) if key is not None else 'auto'

    def _select_taskbar_side(self, side):
        key = self._taskbar_screen_key()
        if key is None:
            self._taskbar_side_var.set('auto')
            return
        previous = load_side(self.full_cfg, key)
        try:
            save_side(CONFIG_PATH, self.full_cfg, key, side)
        except (OSError, configparser.Error) as exc:
            self._taskbar_side_var.set(previous)
            _log_event(f'taskbar side: save failed: {exc}')
            return
        self._taskbar_side_var.set(side)
        self.embedder.reposition()

    def _bind_menu(self):
        # Right-click menu, scoped to this widget incarnation.
        menu = tk.Menu(self.root, tearoff=0)
        self._net_mode_var = tk.BooleanVar(master=self.master, value=getattr(self, "net_split", False))
        menu.add_checkbutton(label="Separar IPv4/IPv6 (estimado)", variable=self._net_mode_var,
                             command=self._select_net_split)
        menu.add_separator()
        if self.ping_enabled and self.ping_monitor is not None:
            self._ping_mode_var = tk.StringVar(master=self.master, value=self.ping_monitor.mode)
            for title, value in (("Automático", "auto"), ("Só IPv4", "ipv4"), ("Só IPv6", "ipv6")):
                available = value == "auto" or bool(self.ping_monitor.groups[value])
                menu.add_radiobutton(label=title, value=value, variable=self._ping_mode_var,
                                     state="normal" if available else "disabled",
                                     command=lambda mode=value: self._select_ping_mode(mode))
            menu.add_command(label="Configurar destinos…", command=self._edit_ping_targets)
            for family, title in (("ipv4", "Notificar IPv4"), ("ipv6", "Notificar IPv6")):
                variable = tk.BooleanVar(master=self.master,
                                         value=getattr(self.ping_monitor, "notify_" + family))
                setattr(self, "_notify_" + family + "_var", variable)
                menu.add_checkbutton(label=title, variable=variable,
                                     state="normal" if self.ping_monitor.groups[family] else "disabled",
                                     command=lambda value=family: self._select_ping_notify(value))
            menu.add_separator()
        if self.mode == 'taskbar':
            self._taskbar_side_var = tk.StringVar(master=self.master, value='auto')
            for title, side in (('Lado: Automático', 'auto'), ('Lado: Esquerda', 'left'),
                                ('Lado: Direita', 'right')):
                menu.add_radiobutton(label=title, value=side, variable=self._taskbar_side_var,
                                     command=lambda value=side: self._select_taskbar_side(value))
            menu.add_command(label="Modo compacto…", command=self._edit_compact_mode)
            menu.add_command(label="Tamanho do texto e ícones…", command=self._edit_text_sizes)
            menu.add_separator()
        else:
            menu.add_command(label="Tamanho do texto e ícones…", command=self._edit_text_sizes)
        menu.add_command(label="Histórico de tráfego…", command=self._open_traffic_history)
        if self.ping_enabled and self.ping_monitor is not None:
            menu.add_command(label="Latência e perda…", command=self._open_latency_history)
        if getattr(self, 'disk_enabled', False):
            menu.add_command(label="Discos…", command=self._open_disks)
        if globals().get('IP_REPORT_UI') is not None:
            menu.add_command(label="Conexões e IPs…", command=self._open_ip_report)
        menu.add_command(label="Configurar limites de uso…", command=self._edit_usage_limits)
        menu.add_separator()
        menu.add_command(label="Fechar", command=self.quit)
        self._menu = menu
        self._lhm_menu_shown = 0

        def show_menu(e):
            if self.mode == "taskbar":
                # Tk's idea of root coords is unreliable for a child of
                # another process's window; ask Windows directly.
                pt = wintypes.POINT()
                _u32.GetCursorPos(ctypes.byref(pt))
                x, y = pt.x, pt.y
            else:
                x, y = e.x_root, e.y_root
            from lhm_launcher import sync_menu
            self._lhm_menu_shown = sync_menu(menu, self.metrics.snapshot().get("lhm_reachable"),
                                             self._lhm_menu_shown, self._open_lhm)
            if self.mode == 'taskbar':
                self._taskbar_side_var.set(self._taskbar_side())
                state = 'normal' if self._taskbar_screen_key() is not None else 'disabled'
                for title in ('Lado: Automático', 'Lado: Esquerda', 'Lado: Direita'):
                    menu.entryconfigure(title, state=state)
            menu.tk_popup(x, y)

        # Bound on the Toplevel (every child widget's bindtags include it),
        # not bind_all: the "all" tag is shared by the process-wide Tk and
        # would keep pointing at this window's command after a rebuild.
        self.root.bind("<Button-3>", show_menu)
        if getattr(self, "click_catcher", None) is not None:
            self.click_catcher.bind("<Button-3>", show_menu)

    def _open_lhm(self):
        from lhm_launcher import open_lhm
        if not open_lhm(_log_event):
            from tkinter import messagebox
            messagebox.showwarning(APP_NAME, "Não consegui abrir o LibreHardwareMonitor.",
                                   parent=self.master)

    def _edit_usage_limits(self):
        from usage_limits_ui import open_limits_editor
        return open_limits_editor(self.master, self.full_cfg, CONFIG_PATH)

    def _edit_compact_mode(self):
        from compact_mode_ui import open_compact_editor
        return open_compact_editor(self.master, self.full_cfg, CONFIG_PATH,
                                   on_saved=lambda _: self._on_compact_mode_saved())

    def _edit_text_sizes(self):
        from ui_scale_ui import open_text_size_editor
        return open_text_size_editor(
            self.master, self.full_cfg, CONFIG_PATH,
            on_preview=lambda _: self._on_text_sizes_changed(),
            on_saved=lambda _: self._on_text_sizes_changed(),
        )

    def _on_text_sizes_changed(self):
        if getattr(self, 'session', None) is not None:
            self.session.sync_settings()
        else:
            self.apply_text_sizes()
        for name in ('TRAFFIC_HISTORY_UI', 'LATENCY_HISTORY_UI', 'DISK_UI', 'IP_REPORT_UI'):
            ui = globals().get(name)
            if ui is not None and hasattr(ui, 'apply_scale'):
                try:
                    ui.apply_scale()
                except Exception:
                    pass

    def _on_compact_mode_saved(self):
        if getattr(self, 'session', None) is not None:
            self.session.sync_settings()
        else:
            self._refresh_taskbar_layout()

    def _refresh_taskbar_layout(self):
        if self.mode != 'taskbar':
            return
        if hasattr(self, '_last_metrics'):
            self._update_labels(self._last_metrics)
        self._calculate_embedded_columns()
        self._layout_embedded(self.root.winfo_height())
        if self.embedder is not None:
            self.embedder.width = self.embed_width
            self.embedder.reposition()

    def _select_net_split(self):
        selected = bool(self._net_mode_var.get())
        try:
            save_window_settings(CONFIG_PATH, net_split=str(selected).lower())
        except (OSError, configparser.Error) as exc:
            self._net_mode_var.set(self.net_split)
            _log_event(f"net split: save failed: {exc}")
            return
        self.cfg["net_split"] = str(selected).lower()
        self.net_split = selected
        if getattr(self, 'session', None) is not None:
            self.session.sync_settings()
        else:
            self._update_labels()

    def _create_net_cells(self, bg):
        assert self._net_font is not None
        cells = []
        for host, accent in ((self.lbl_up, "accent_up"), (self.lbl_down, "accent_down")):
            for _ in range(4):
                cell = tk.Label(host, bg=bg, fg=self.cfg[accent],
                                font=self._net_font, anchor="w", bd=0, padx=0, pady=0)
                cells.append(cell)
                # Tk silently accepts a refused CreateWindowEx with HWND 0.
                if not cell.winfo_id():
                    for created in cells:
                        created.destroy()
                    if not getattr(self, '_net_cell_refused', False):
                        _log_event("net split: cell window creation refused; showing totals")
                    self._net_cell_refused = True
                    return False
        self._net_cells = cells
        self._net_cell_refused = False
        return True

    def _update_net_split(self, metrics):
        self._net_available = bool(getattr(self, "net_split", False) and metrics.get("net_rates") is not None)
        active = self._net_available and (self.mode != 'taskbar' or self._compact_visibility()['net_split'])
        if not active and not getattr(self, '_net_active', False):
            return
        bg = EMBED_KEY_COLOR if self.mode == "taskbar" else self.cfg["bg_color"]
        if active and not getattr(self, '_net_active', False):
            if not hasattr(self, "_net_font"):
                self._net_font = tkfont.Font(root=self.root, font=self.lbl_up.cget("font"))
            active = self._create_net_cells(bg)
        changed = active != getattr(self, "_net_active", False)
        self._net_active = active
        if not active and not changed:
            return
        measure = self._net_font.measure
        if changed:
            if not active:
                for cell in self._net_cells:
                    cell.destroy()
                self._net_cells = []
            for host, accent in ((self.lbl_up, "accent_up"), (self.lbl_down, "accent_down")):
                host.config(fg=bg if active else self.cfg[accent])
                if active:
                    # Only opaque modes reserve requested width using placeholder text.
                    host.config(text="" if self.mode == "taskbar" else "↓ v4 1000.0 Mbps v6 1000.0 Mbps")
            if self.mode == "taskbar":
                self._relayout_ping(self._ping_layout_family)
            elif self.mode == "docked":
                self._dock_to_taskbar()
            else:
                self.root.update_idletasks()
                self.root.geometry(f"{max(150, self.root.winfo_reqwidth())}x"
                                   f"{max(130, self.root.winfo_reqheight())}")
        # Relayout can reenter this method and replace/destroy the cells.
        if active != self._net_active:
            return
        if active:
            widths = self._net_cell_widths()
            for row, arrow in enumerate(("↑", "↓")):
                host = (self.lbl_up, self.lbl_down)[row]
                host.config(text="" if self.mode == "taskbar" else "↓ v4 1000.0 Mbps v6 1000.0 Mbps", fg=bg)
                values = metrics["net_rates"][row]
                texts = (f"{arrow} v4 ", fmt_speed(values[0]), " v6 ", fmt_speed(values[1]))
                x = 0
                for col, (text, width) in enumerate(zip(texts, widths)):
                    cell = self._net_cells[row*4+col]
                    cell.config(text=text)
                    cell.place(x=x, y=0, width=width, relheight=1)
                    x += width

    def _net_cell_widths(self):
        measure = self._net_font.measure
        return (max(measure("↑ v4 "), measure("↓ v4 ")), measure("1000.0 Mbps"),
                measure(" v6 "), measure("1000.0 Mbps"))

    def _bind_traffic_click(self):
        if self.mode == "floating":
            return  # The left button drags here; _bind_drag detects a plain click.
        self._click_armed = False

        def press(event):
            self._click_armed = True

        def release(event):
            if not self._click_armed:
                return
            self._click_armed = False
            self._on_net_click()

        # Bound on the Toplevel for the same reason as the right-click menu.
        # Opening on release avoids Shell_TrayWnd stealing focus on WM_LBUTTONUP.
        for target in (self.root, getattr(self, "click_catcher", None)):
            if target is not None:
                target.bind("<ButtonPress-1>", press)
                target.bind("<ButtonRelease-1>", release)

    def _bind_hover(self):
        """Tooltip with the top 3 programs over the CPU and MEM labels. Like the menu and the
        click, bound on the Toplevel and on the taskbar click catcher (the colour-keyed text
        only gets events on its strokes); the label under the cursor comes from Windows."""
        self._hover = None
        monitor = globals().get("TOP_PROCESSES")
        if monitor is None:
            return
        self._hover = HoverTooltip(self.master, monitor, self, self._hover_hit,
                                   self.cfg["bg_color"], self.cfg["fg_color"],
                                   ("Segoe UI", self.cfg.getint("font_size")))
        for target in (self.root, getattr(self, "click_catcher", None)):
            if target is not None:
                for sequence in ("<Motion>", "<Enter>", "<Leave>"):
                    target.bind(sequence, self._hover_event, add="+")

    def _hover_event(self, event):
        if not getattr(self, "_closing", False) and getattr(self, "_hover", None) is not None:
            self._hover.pointer_moved()

    def _disk_labels(self):
        labels = [self.lbl_disk_icon]
        if getattr(self, 'lbl_disk_letter', None) is not None:
            labels.append(self.lbl_disk_letter)
        labels.append(self.lbl_disk)
        for lbl_l, lbl_p in getattr(self, '_disk_extra_slots', ()):
            labels.append(lbl_l)
            labels.append(lbl_p)
        return tuple(labels)

    def _hover_hit(self):
        """(kind, screen rect) of the CPU, MEM or Disk labels under the Windows cursor, or None."""
        if getattr(self, "_closing", False):
            return None
        x, y = _cursor_pos()
        mem_labels = tuple(l for l in (getattr(self, 'lbl_mem_title', None), self.lbl_mem) if l is not None)
        targets = [("cpu", (self.lbl_cpu, self.lbl_cpu_temp)), ("mem", mem_labels)]
        if getattr(self, 'disk_enabled', False):
            targets.append(("disk", self._disk_labels()))
        for kind, labels in targets:
            rects = [_win_rect(label.winfo_id()) for label in labels if label.winfo_ismapped()]
            rects = [rect for rect in rects if rect is not None]
            if not rects:
                continue
            left, top = min(r.left for r in rects), min(r.top for r in rects)
            right, bottom = max(r.right for r in rects), max(r.bottom for r in rects)
            if left <= x < right and top <= y < bottom:
                return kind, (left, top, right, bottom)
        return None

    def _close_hover(self):
        hover, self._hover = getattr(self, "_hover", None), None
        if hover is not None:
            hover.close()

    @staticmethod
    def _union_rect(labels):
        """Screen rect (left, top, right, bottom) around the labels, or None if Windows refuses one."""
        rects = [_win_rect(label.winfo_id()) for label in labels]
        if not rects or None in rects:
            return None
        return (min(r.left for r in rects), min(r.top for r in rects),
                max(r.right for r in rects), max(r.bottom for r in rects))

    @staticmethod
    def _inside(rect, x, y):
        return rect is not None and rect[0] <= x < rect[2] and rect[1] <= y < rect[3]

    def _on_net_click(self):
        """The one left-click handler: a traffic cell opens the traffic window on that family,
        the ping column opens the latency window on the family shown there, elsewhere nothing."""
        if getattr(self, "_closing", False):
            return
        # Windows coordinates in every mode: Tk's are unreliable for a child
        # of another process's window (same reason as show_menu).
        x, y = _cursor_pos()
        traffic = self._union_rect((self.lbl_up, self.lbl_down)) if self.lbl_up.winfo_ismapped() else None
        if self._inside(traffic, x, y):
            self._hide_hover()
            family = net_family_at(x, traffic[0], self._net_cell_widths()) if self._net_active else None
            self._open_traffic_history(family)
        elif self.ping_enabled and self.ping_marker_label.winfo_ismapped() and self._inside(
                self._union_rect((self.ping_marker_label, *self.ping_labels)), x, y):
            self._hide_hover()
            self._open_latency_history(self._ping_layout_family)
        elif getattr(self, 'disk_enabled', False) and self.lbl_disk_icon.winfo_ismapped() and self._inside(
                self._union_rect(tuple(l for l in self._disk_labels() if l.winfo_ismapped())), x, y):
            self._hide_hover()
            self._open_disks()

    def _hide_hover(self):
        hover = getattr(self, "_hover", None)
        if hover is not None:
            hover.hide()

    def _open_disks(self):
        ui = globals().get("DISK_UI")
        if ui is not None:
            ui.show()

    def _open_ip_report(self):
        ui = globals().get("IP_REPORT_UI")
        if ui is not None:
            ui.show()

    def _open_traffic_history(self, family=None):
        if TRAFFIC_HISTORY_UI is not None:
            TRAFFIC_HISTORY_UI.show(family)

    def _open_latency_history(self, family="auto"):
        if LATENCY_HISTORY_UI is not None:
            LATENCY_HISTORY_UI.show(self._ping_layout_family if family == "auto" else family)

    def _ping_settings_with_groups(self, **settings):
        # The selective writer removes targets; preserve migrated destinations first.
        if "targets" in self.full_cfg["ping"]:
            settings.update(targets_v4=",".join(self.ping_monitor.groups["ipv4"]),
                            targets_v6=",".join(self.ping_monitor.groups["ipv6"]))
        return settings

    def _select_ping_notify(self, family):
        variable = getattr(self, "_notify_" + family + "_var")
        previous = getattr(self.ping_monitor, "notify_" + family)
        selected = bool(variable.get())
        try:
            settings = self._ping_settings_with_groups(**{"notify_" + family: str(selected).lower()})
            save_ping_settings(CONFIG_PATH, **settings)
        except (OSError, configparser.Error) as exc:
            variable.set(previous)
            _log_event(f"ping: {family} notification save failed: {exc}")
            return
        self.full_cfg["ping"].pop("targets", None)
        self.full_cfg["ping"].update(settings)
        self.ping_monitor.set_family_notify(family, selected)
        if getattr(self, "session", None) is not None:
            self.session.sync_settings()
        _log_event(f"ping: {family} notifications changed to {selected}")

    def _select_ping_mode(self, mode):
        previous = self.ping_monitor.mode
        try:
            settings = self._ping_settings_with_groups(mode=mode)
            save_ping_settings(CONFIG_PATH, **settings)
        except (OSError, configparser.Error) as exc:
            self._ping_mode_var.set(previous)
            _log_event(f"ping: mode save failed: {exc}")
            return
        self.full_cfg["ping"].pop("targets", None)
        self.full_cfg["ping"].update(settings)
        self.ping_monitor.set_mode(mode)
        self._ping_mode_var.set(mode)
        if getattr(self, 'session', None) is not None:
            self.session.sync_settings()
        else:
            self._update_labels()
        _log_event(f"ping: mode changed to {mode}")

    def _close_ping_editor(self):
        if getattr(self, 'session', None) is not None:
            self.session.release_editor(self)
        editor, self._ping_editor = self._ping_editor, None
        if editor is not None:
            try:
                editor.destroy()
            except tk.TclError:
                pass

    def _save_ping_targets(self, values, preferred, error_label):
        try:
            v4, v6 = parse_ping_groups(values, preferred)
            settings = dict(targets_v4=",".join(v4), targets_v6=",".join(v6), preferred=preferred)
            mode = self.ping_monitor.mode
            if mode in ("ipv4", "ipv6") and not (v4 if mode == "ipv4" else v6):
                settings["mode"] = "ipv6" if mode == "ipv4" else "ipv4"
            save_ping_settings(CONFIG_PATH, **settings)
        except (ValueError, OSError, configparser.Error) as exc:
            error_label.config(text=f"Não foi possível salvar: {exc}")
            return
        # Close before touching the monitor or rebuilding its embedded window.
        self._close_ping_editor()
        self.full_cfg["ping"].pop("targets", None)
        self.full_cfg["ping"].update(settings)
        self.ping_monitor.set_groups(v4, v6, preferred)
        _log_event(f"ping: groups changed: IPv4={','.join(v4)} IPv6={','.join(v6)} preferred={preferred}")
        if getattr(self, 'session', None) is not None:
            self.session.reconfigure()
        else:
            self.reconfigure_requested = True
            self._destroy()

    def _edit_ping_targets(self):
        if self._closing or self.ping_monitor is None:
            return
        if getattr(self, 'session', None) is not None and not self.session.claim_editor(self):
            return
        if self._ping_editor is not None and self._ping_editor.winfo_exists():
            self._ping_editor.lift()
            self._ping_editor.focus_force()
            return
        # Never parent this dialog to the widget reparented into Explorer.
        editor = tk.Toplevel(self.master)
        self._ping_editor = editor
        editor.withdraw()
        editor.title("SysMonitor · destinos de ping")
        editor.attributes("-topmost", True)
        editor.resizable(False, False)
        editor.protocol("WM_DELETE_WINDOW", self._close_ping_editor)
        frame = tk.Frame(editor, padx=16, pady=12)
        frame.pack(fill="both", expand=True)
        entries = []
        groups = self.ping_monitor.groups
        targets = [*groups["ipv4"], *([""] * (2 - len(groups["ipv4"]))),
                   *groups["ipv6"], *([""] * (2 - len(groups["ipv6"])))]
        for index, title in enumerate(("IPv4 1", "IPv4 2", "IPv6 1", "IPv6 2")):
            tk.Label(frame, text=title, anchor="w").pack(fill="x")
            entry = tk.Entry(frame, width=48)
            entry.pack(fill="x", pady=(2, 8))
            if index < len(targets):
                entry.insert(0, targets[index])
            entries.append(entry)
        tk.Label(frame, text="Preferido no automático:", anchor="w").pack(fill="x")
        preferred = tk.StringVar(master=editor, value=self.ping_monitor.preferred)
        for title, value in (("IPv4", "ipv4"), ("IPv6", "ipv6")):
            tk.Radiobutton(frame, text=title, value=value, variable=preferred).pack(anchor="w")
        error = tk.Label(frame, text="", fg="red", wraplength=420, justify="left")
        error.pack(fill="x", pady=(6, 0))
        buttons = tk.Frame(frame)
        buttons.pack(anchor="e", pady=(8, 0))
        def save(event=None):
            self._save_ping_targets([entry.get() for entry in entries], preferred.get(), error)
        tk.Button(buttons, text="Salvar", command=save).pack(side="left", padx=4)
        tk.Button(buttons, text="Cancelar", command=self._close_ping_editor).pack(side="left")
        editor.bind("<Return>", save)
        editor.bind("<Escape>", lambda event: self._close_ping_editor())
        editor.update_idletasks()
        width, height = editor.winfo_reqwidth(), editor.winfo_reqheight()
        x = (editor.winfo_screenwidth() - width) // 2
        y = (editor.winfo_screenheight() - height) // 2
        editor.geometry(f"{width}x{height}+{x}+{y}")
        editor.deiconify()
        editor.lift()
        entries[0].focus_force()

    # -- lifecycle --------------------------------------------------------
    def quit(self):
        if getattr(self, 'session', None) is not None:
            self.session.quit()
            return
        self.exit_requested = True
        self._destroy()

    def _request_rebuild(self, reason: str):
        _log_event(f"window rebuild requested: {reason}")
        self._destroy()

    def _destroy(self):
        if self._closing:
            return
        self._closing = True
        self._close_hover()
        self._close_ping_editor()
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        if self._retry_after_id is not None:
            try:
                self.root.after_cancel(self._retry_after_id)
            except tk.TclError:
                pass
            self._retry_after_id = None
        if self.click_catcher is not None:
            try:
                self.click_catcher.destroy()
            except tk.TclError:
                pass
            self.click_catcher = None
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        # Break the MonitorWindow <-> TaskbarEmbedder cycle and drop the
        # Font now, so they're freed here on the Tk thread by refcount
        # rather than later by the GC on some other thread.
        self.embedder = None
        self.font = None
        self._ping_font = None
        self._net_font = None
        self._taskbar_measure_fonts = {}
        self._net_cells = []
        if hasattr(self, "_net_mode_var"):
            del self._net_mode_var
        if hasattr(self, "_ping_mode_var"):
            del self._ping_mode_var
        for name in ("_notify_ipv4_var", "_notify_ipv6_var"):
            if hasattr(self, name):
                delattr(self, name)
        # Secondary disposal must never interrupt the primary mainloop.
        if getattr(self, 'taskbar_hwnd', None) is None:
            self.master.quit()

    # -- update loop ------------------------------------------------------
    def _tick(self):
        if self._closing:
            return
        try:
            self._update_labels()
            self._maintain_position()
        except Exception as exc:
            if getattr(self, 'taskbar_hwnd', None) is None:
                raise
            self._request_rebuild(f'secondary update failed: {exc}')
        finally:
            if not self._closing:
                self._after_id = self.root.after(int(self.cfg["update_interval_ms"]), self._tick)

    def _update_labels(self, metrics=None):
        m = self.metrics.snapshot() if metrics is None else metrics
        self._last_metrics = m
        cpu_t = fmt_temp(m["cpu_temp"])
        gpu_t = fmt_temp(m["gpu_temp"])
        gpu_u = f"{m['gpu_usage']:.0f}" if m["gpu_usage"] is not None else "--"

        if self.mode in ("taskbar", "docked"):
            self.lbl_up.config(text=f"↑{fmt_speed(m['up_speed'])}")
            self.lbl_down.config(text=f"↓{fmt_speed(m['down_speed'])}")
            self.lbl_cpu.config(text=f"CPU {m['cpu_percent']:.0f}% ")
            self.lbl_gpu.config(text=f"GPU {gpu_u}% ")
            self.lbl_mem.config(text=f"{m['mem_percent']:.0f}%")
        else:
            self.lbl_up.config(text=f"↑ {fmt_speed(m['up_speed'])}")
            self.lbl_down.config(text=f"↓ {fmt_speed(m['down_speed'])}")
            self.lbl_cpu.config(text=f"CPU: {m['cpu_percent']:.0f}%  ")
            self.lbl_gpu.config(text=f"GPU: {gpu_u}%  ")
            self.lbl_mem.config(text=f"MEM: {m['mem_percent']:.0f}%")

        cfg = self.full_cfg if hasattr(self, 'full_cfg') else configparser.ConfigParser()
        limits = load_preferences(cfg)
        for metric, text in (('cpu', cpu_t), ('gpu', gpu_t)):
            label = getattr(self, 'lbl_' + metric + '_temp', None)
            if label is not None:
                label.config(text=text + ('°C' if self.mode == 'floating' else '°'),
                             fg=usage_color(m[metric + '_temp'], limits[metric + '_temp'], self._fg, limits['colors']))
        self._position_hardware_parts()
        for label, metric, value in ((self.lbl_cpu, 'cpu', m['cpu_percent']),
                                     (self.lbl_gpu, 'gpu', m['gpu_usage']),
                                     (self.lbl_mem, 'mem', m['mem_percent'])):
            label.config(fg=usage_color(value, limits[metric], self._fg, limits['colors']))
        if getattr(self, 'lbl_mem_title', None) is not None:
            self.lbl_mem_title.config(fg=usage_color(m['mem_percent'], limits['mem'], self._fg, limits['colors']))

        self._update_disk(limits)
        self._update_net_split(m)

        if self.ping_enabled:
            if m["ping_family"] != self._ping_layout_family:
                self._relayout_ping(m["ping_family"])
            results = m["ping"] or ()
            self.ping_marker_label.config(text=ping_marker(m["ping_family"], m["ping_auto"]))
            for index, label in enumerate(self.ping_labels):
                if index < len(results):
                    ip, loss, rtt, ok = results[index]
                    label.config(text=fmt_ping_line(ip, loss, rtt, ok),
                                 fg=PING_LOSS_COLOR if ping_has_problem(loss, ok) else self._fg)
                else:
                    label.config(text="", fg=self._fg)

        self.lbl_status.config(text="⚠" if (m["cpu_temp_error"] or m["gpu_error"]) else "")

    def _update_disk(self, prefs):
        """Icon only at rest; Option B 2-line slots for every disk at or above Low."""
        if not getattr(self, 'disk_enabled', False):
            return
        monitor = globals().get("DISK_MONITOR")
        snap = monitor.snapshot() if monitor is not None else None
        alerts_fn = globals().get("alert_disks")
        if alerts_fn is None:
            from disk_monitor import alert_disks as alerts_fn
        alerts = alerts_fn(snap, prefs['disk'])[:6]
        prev_count = getattr(self, '_disk_alert_count', 0)
        new_count = len(alerts)

        if self.mode == "floating":
            if not alerts:
                self.lbl_disk.config(text="", fg=self._fg)
                self.lbl_disk_icon.config(fg=self._fg)
            else:
                top_color = usage_color(alerts[0][1], prefs['disk'], self._fg, prefs['colors'])
                text = "  ".join(f"{letter}: {pct:.0f}%" for letter, pct in alerts)
                self.lbl_disk.config(text=f" {text}", fg=top_color)
                self.lbl_disk_icon.config(fg=top_color)
            self._disk_alert_count = new_count
            return

        extras = getattr(self, '_disk_extra_slots', ())
        extra_frames = getattr(self, '_disk_extra_frames', ())
        if not alerts:
            self.lbl_disk_icon.config(fg=self._fg)
            if getattr(self, 'lbl_disk_letter', None) is not None:
                self.lbl_disk_letter.config(text="", fg=self._fg)
            self.lbl_disk.config(text="", fg=self._fg)
            for idx, (lbl_l, lbl_p) in enumerate(extras):
                lbl_l.config(text="", fg=self._fg)
                lbl_p.config(text="", fg=self._fg)
                if idx < len(extra_frames) and extra_frames[idx].winfo_manager():
                    extra_frames[idx].pack_forget()
        else:
            l0, pct0 = alerts[0]
            c0 = usage_color(pct0, prefs['disk'], self._fg, prefs['colors'])
            self.lbl_disk_icon.config(fg=c0)
            if getattr(self, 'lbl_disk_letter', None) is not None:
                self.lbl_disk_letter.config(text=f" {l0}:", fg=c0)
            self.lbl_disk.config(text=f"{pct0:.0f}%", fg=c0)
            for idx, (lbl_l, lbl_p) in enumerate(extras):
                if idx + 1 < new_count:
                    li, pcti = alerts[idx + 1]
                    ci = usage_color(pcti, prefs['disk'], self._fg, prefs['colors'])
                    lbl_l.config(text=f"{li}:", fg=ci)
                    lbl_p.config(text=f"{pcti:.0f}%", fg=ci)
                    if idx < len(extra_frames) and not extra_frames[idx].winfo_manager():
                        extra_frames[idx].pack(side="left", fill="y", padx=(4, 0))
                else:
                    lbl_l.config(text="", fg=self._fg)
                    lbl_p.config(text="", fg=self._fg)
                    if idx < len(extra_frames) and extra_frames[idx].winfo_manager():
                        extra_frames[idx].pack_forget()

        if new_count != prev_count:
            self._disk_alert_count = new_count
            if self.mode == "taskbar":
                width_changed = max(1, new_count) != max(1, prev_count)
                if width_changed:
                    self._calculate_embedded_columns()
                    if self.embedder is not None:
                        self.embedder.width = self.embed_width
                        self.embedder._layout_key = None
                self._layout_embedded(self.root.winfo_height())
                if width_changed and self.embedder is not None:
                    self.embedder.reposition()
            elif self.mode == "docked":
                self._dock_to_taskbar()

    def _maintain_position(self):
        if self.mode == "taskbar":
            emb = self.embedder
            if emb is None:
                return
            if emb.healthy():
                emb.reposition()  # tracks tray width / taskbar height changes
                return
            if (not _u32.IsWindow(emb.hwnd) or
                    (emb.catcher_hwnd and not _u32.IsWindow(emb.catcher_hwnd))):
                self._request_rebuild("window handle gone")
                return
            if getattr(self, 'taskbar_hwnd', None) is not None:
                self._request_rebuild('secondary embedding lost')
                return
            tray, notify = find_taskbar()
            if tray and notify and not emb.embed():  # Explorer restarted: re-embed
                self._request_rebuild("re-embed failed")
            return  # taskbar not back yet: retry next tick

        # docked/floating: every ~5s re-check taskbar geometry (survives
        # Explorer restarts, DPI changes, monitor changes)
        self._redock_counter += 1
        if self.mode == "docked" and self._redock_counter % 5 == 0:
            self._dock_to_taskbar()
        if self.cfg.getboolean("always_on_top"):
            hwnd = self.root.winfo_id()
            parent = _user32.GetParent(hwnd)
            _reassert_topmost(parent if parent else hwnd)

    def run(self):
        # Returns when _destroy() calls master.quit() (user "Fechar", or the
        # window was lost and must be rebuilt).
        self.master.mainloop()

    @staticmethod
    def _log_tk_callback_exception(exc_type, exc_value, exc_tb):
        _log_crash("tk-callback", exc_type, exc_value, exc_tb)


def main():
    mutex = ensure_single_instance()  # noqa: F841 (keep alive)
    cfg = load_config()
    mode = cfg["window"].get("display_mode", "taskbar")
    if mode == "taskbar":
        _enable_dpi_awareness()  # must happen before any window exists
    metrics = Metrics()
    collector = Collector(metrics, interval_s=int(cfg["window"]["update_interval_ms"]) / 1000.0)
    collector.start()
    ping = PingMonitor.from_config(cfg["ping"], metrics, on_event=_log_event)
    if ping:
        ping.start()

    traffic_history = TrafficHistory(data_dir() / "trafego-historico.csv", _log_event)
    recorder = TrafficRecorder(traffic_history, metrics, ping, _log_event)
    recorder.start()

    # ONE Tk interpreter for the whole process, created and (never) freed on
    # this thread; each widget incarnation is a Toplevel of it. See the
    # MonitorWindow docstring for the crash this prevents.
    app_root = tk.Tk()
    app_root.withdraw()
    app_root.report_callback_exception = MonitorWindow._log_tk_callback_exception

    details_scale = lambda: load_text_sizes(cfg)["details_scale"]

    global IP_STORE, IP_ENRICHER, IP_REPUTATION, IP_MONITOR, IP_REPORT_UI
    ip_store_cls = globals().get("IpHistoryStore")
    ip_enricher_cls = globals().get("IpEnricher")
    ip_rep_cls = globals().get("IpReputationChecker")
    ip_monitor_cls = globals().get("IpConnectionsMonitor")
    ip_ui_cls = globals().get("IpReportWindow")
    if ip_store_cls is not None and ip_monitor_cls is not None:
        IP_STORE = ip_store_cls(data_dir() / "ip-historico.db", log=_log_event)
        IP_ENRICHER = ip_enricher_cls(IP_STORE, log=_log_event) if ip_enricher_cls is not None else None
        if IP_ENRICHER is not None:
            IP_ENRICHER.start()
        IP_REPUTATION = (
            ip_rep_cls(cache_path=data_dir() / "ip-reputation-cache.json", log=_log_event)
            if ip_rep_cls is not None else None
        )
        IP_MONITOR = ip_monitor_cls(
            IP_STORE,
            on_new_ip=IP_ENRICHER.enqueue if IP_ENRICHER is not None else None,
            log=_log_event,
        )
        IP_MONITOR.start()
        IP_REPORT_UI = (
            ip_ui_cls(
                app_root, IP_MONITOR, enricher=IP_ENRICHER, scale_fn=details_scale,
                config=cfg, config_path=CONFIG_PATH, reputation=IP_REPUTATION,
            )
            if ip_ui_cls is not None else None
        )
    else:
        IP_STORE = IP_ENRICHER = IP_REPUTATION = IP_MONITOR = IP_REPORT_UI = None

    global TRAFFIC_HISTORY_UI, LATENCY_HISTORY_UI
    open_ips_cb = IP_REPORT_UI.show if IP_REPORT_UI is not None else None
    try:
        TRAFFIC_HISTORY_UI = TrafficHistoryWindow(app_root, traffic_history, fmt_speed,
                                                  cfg["window"]["accent_up"], cfg["window"]["accent_down"],
                                                  scale_fn=details_scale, on_open_ips=open_ips_cb)
    except TypeError:
        TRAFFIC_HISTORY_UI = TrafficHistoryWindow(app_root, traffic_history, fmt_speed,
                                                  cfg["window"]["accent_up"], cfg["window"]["accent_down"],
                                                  scale_fn=details_scale)
    LATENCY_HISTORY_UI = LatencyHistoryWindow(app_root, traffic_history, fmt_speed,
                                              cfg["window"]["accent_up"], cfg["window"]["accent_down"],
                                              ping_targets=lambda: dict(ping.groups) if ping else {},
                                              scale_fn=details_scale)

    global TOP_PROCESSES
    TOP_PROCESSES = TopProcessesMonitor(log=_log_event)
    TOP_PROCESSES.start()

    global DISK_MONITOR, DISK_UI, DISK_ETW
    etw_cls = globals().get("DiskEtwClient")
    DISK_ETW = etw_cls() if etw_cls is not None else None
    if DISK_ETW is not None:
        DISK_ETW.start()
    notifier_cls = globals().get("DiskSpaceNotifier")
    toast_fn = globals().get("show_toast")
    on_disk_snap = None
    if notifier_cls is not None and toast_fn is not None:
        on_disk_snap = notifier_cls(
            toast_fn,
            lambda: load_preferences(cfg),
            enabled=cfg.getboolean("disk", "notify_low_space", fallback=True),
            log=_log_event,
        ).check
    if on_disk_snap is not None:
        DISK_MONITOR = DiskMonitor(log=_log_event, on_snapshot=on_disk_snap)
    else:
        DISK_MONITOR = DiskMonitor(log=_log_event)
    DISK_MONITOR.start()
    try:
        DISK_UI = DiskWindow(app_root, DISK_MONITOR, lambda: load_preferences(cfg),
                             top_processes=TOP_PROCESSES, scale_fn=details_scale,
                             etw_client=DISK_ETW)
    except TypeError:
        DISK_UI = DiskWindow(app_root, DISK_MONITOR, lambda: load_preferences(cfg))

    space_monitor = TaskbarSpaceMonitor(_log_event) if mode == 'taskbar' else None
    if space_monitor is not None:
        space_monitor.start()
    def make_session():
        new_session = TaskbarSession(app_root, cfg, metrics, ping, space_monitor, MonitorWindow,
                                     enumerate_secondary_taskbars, lambda: find_taskbar()[0], _log_event)
        new_session.start()
        return new_session

    session = make_session() if mode == 'taskbar' else None
    quick_losses = 0
    embed_failures = 0
    auto_docked = False   # docked is an automatic fallback (not display_mode=docked)
    returning = False     # this attempt is the single return trip to the taskbar
    last_return_failure = None  # log each distinct return-trip failure once, not every 60 s
    window = None
    try:
        while True:
            if session is not None and session.exit_requested:
                break
            if mode == "taskbar" and not wait_for_taskbar(
                    timeout_s=60, wait=(lambda: session.wait(1000)) if session is not None else None,
                    should_stop=lambda: session is not None and session.exit_requested):
                if session is not None and session.exit_requested:
                    break
                _log_event("taskbar not found after 60s; falling back to docked mode")
                mode = "docked"
                auto_docked = True
            if mode != 'taskbar' and session is not None:
                session.close()
                session = None
            started = time.monotonic()
            window = None
            return_trip, returning = returning, False
            window = MonitorWindow(app_root, cfg, metrics, mode, ping_monitor=ping,
                                   space_monitor=space_monitor if mode == 'taskbar' else None,
                                   session=session, taskbar_retry=(mode == "docked" and auto_docked))
            if session is not None:
                session.attach_primary(window)
            if window.embed_failed:
                reason = window.embed_failure or "unknown reason"
                embed_failures += 1
                window._destroy()
                if return_trip:
                    if reason != last_return_failure:
                        _log_event(f"embedding failed on return to taskbar ({reason}); staying docked"
                                   " (same failure again will not be logged)")
                        last_return_failure = reason
                elif embed_failures >= 5:
                    _log_event(f"embedding failed 5x ({reason}); docked mode, retrying taskbar every 60s")
                else:
                    _log_event(f"embedding failed ({reason}); attempt {embed_failures}/5")
                    if session is not None:
                        session.wait(2000)
                    else:
                        time.sleep(2)
                    continue
                mode = "docked"
                auto_docked = True
                continue
            if mode == "taskbar":
                embed_failures = 0
                last_return_failure = None
            window.run()
            if window.exit_requested:
                break
            if window.reconfigure_requested:
                continue
            if window.retry_taskbar_requested:
                if last_return_failure is None:
                    _log_event("taskbar is back; returning to taskbar mode")
                mode = "taskbar"
                auto_docked = False
                returning = True
                if session is None:
                    session = make_session()
                continue
            # The window went away without the user closing it: in taskbar
            # mode that means Explorer restarted and destroyed our parent.
            lived = time.monotonic() - started
            quick_losses = quick_losses + 1 if lived < 15 else 0
            _log_event(f"window lost after {lived:.0f}s (mode={mode}); rebuilding")
            if quick_losses >= 5 and mode == "taskbar":
                _log_event("window lost 5x in a row quickly; falling back to docked mode")
                mode = "docked"
                auto_docked = True
            if session is not None:
                session.wait(2000)
            else:
                time.sleep(2)
    finally:
        if session is not None:
            session.close()
        if space_monitor is not None:
            space_monitor.stop()  # Never join a potentially blocked UIA provider from Tk.
        TRAFFIC_HISTORY_UI.close()
        LATENCY_HISTORY_UI.close()
        DISK_UI.close()
        if IP_REPORT_UI is not None:
            IP_REPORT_UI.close()
        if IP_MONITOR is not None:
            IP_MONITOR.stop()
            IP_MONITOR.join(timeout=2)
        if IP_ENRICHER is not None:
            IP_ENRICHER.stop()
        if IP_STORE is not None:
            IP_STORE.close()
        recorder.stop()
        recorder.join(timeout=2)  # Final write; never hold the exit on a blocked disk.
        collector.stop()
        TOP_PROCESSES.stop()
        DISK_MONITOR.stop()
        if DISK_ETW is not None:
            DISK_ETW.stop()
        if ping:
            ping.stop()


if __name__ == "__main__":
    if is_self_check(sys.argv[1:]):
        sys.exit(run_self_check("widget", ("usage_limits_ui", "lhm_launcher", "tkinter.messagebox", "disk_ui",
                                           "disk_etw", "net_etw", "ip_history", "ip_enrichment", "ip_reputation",
                                           "ip_report_ui", "country_flags", "firewall_manager",
                                           "compact_mode", "compact_mode_ui",
                                           "ui_scale", "ui_scale_ui"), uia=True))
    if len(sys.argv) >= 4 and sys.argv[1] == "--firewall-apply":
        from firewall_manager import run_firewall_cli_apply
        sys.exit(run_firewall_cli_apply(sys.argv[2], sys.argv[3]))
    if "--disk-etw-helper" in sys.argv[1:]:
        from disk_etw import run_etw_helper_main
        sys.exit(run_etw_helper_main())
    main()
