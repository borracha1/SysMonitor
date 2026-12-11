"""Per-disk process I/O via Windows Kernel ETW (EVENT_TRACE_FLAG_DISK_IO) over a local
loopback helper (127.0.0.1:18573).

Architecture:
- The helper runs elevated (started by the installer's "SysMonitor DiskIO" logon task,
  or on demand via UAC when the user clicks "Ativar por disco"), keeping the main
  SysMonitor widget completely unprivileged and HVCI-compatible.
- The helper keeps ETW STOPPED (0% CPU) while idle and starts the kernel trace only when
  /disk-io is queried, automatically stopping ETW again after `idle_stop_s` seconds idle.
- Pure aggregation and payload parsing have no Win32 dependencies and are unit-tested.
"""
from collections import deque
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
import secrets
import struct
import subprocess
import sys
import threading
import time
import urllib.request

DEFAULT_PORT = 18573
DEFAULT_URL = f'http://127.0.0.1:{DEFAULT_PORT}/disk-io'
SESSION_NAME = 'SysMonitorDiskIO'
HELPER_MUTEX = 'Global\\SysMonitor_DiskEtwHelper'
TASK_NAME = 'SysMonitor DiskIO'

# ETW constants (Windows 8/10/11 SDK)
WNODE_FLAG_TRACED_GUID = 0x00020000
EVENT_TRACE_REAL_TIME_MODE = 0x00000100
EVENT_TRACE_SYSTEM_LOGGER_MODE = 0x02000000
EVENT_TRACE_FLAG_DISK_IO = 0x00000100
EVENT_TRACE_CONTROL_STOP = 1
PROCESS_TRACE_MODE_REAL_TIME = 0x00000100
PROCESS_TRACE_MODE_EVENT_RECORD = 0x10000000
INVALID_PROCESSTRACE_HANDLE = 0xFFFFFFFFFFFFFFFF
ERROR_ALREADY_EXISTS = 183
EVENT_TRACE_TYPE_IO_READ = 10
EVENT_TRACE_TYPE_IO_WRITE = 11

# DiskIoGuid = {3D6FA8D4-FE05-11D0-9DDA-00C04FD7BA7C}
DISK_IO_GUID_BYTES = struct.pack(
    '<IHH8B', 0x3D6FA8D4, 0xFE05, 0x11D0,
    0x9D, 0xDA, 0x00, 0xC0, 0x4F, 0xD7, 0xBA, 0x7C,
)


# -- Win32 x64 ETW structures (exact SDK layout) ------------------------------
class GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', wintypes.DWORD),
        ('Data2', wintypes.WORD),
        ('Data3', wintypes.WORD),
        ('Data4', ctypes.c_ubyte * 8),
    ]


class WNODE_HEADER(ctypes.Structure):
    _fields_ = [
        ('BufferSize', wintypes.ULONG),
        ('ProviderId', wintypes.ULONG),
        ('HistoricalContext', ctypes.c_uint64),
        ('TimeStamp', ctypes.c_int64),
        ('Guid', GUID),
        ('ClientContext', wintypes.ULONG),
        ('Flags', wintypes.ULONG),
    ]


class EVENT_TRACE_PROPERTIES(ctypes.Structure):
    _fields_ = [
        ('Wnode', WNODE_HEADER),
        ('BufferSize', wintypes.ULONG),
        ('MinimumBuffers', wintypes.ULONG),
        ('MaximumBuffers', wintypes.ULONG),
        ('MaximumFileSize', wintypes.ULONG),
        ('LogFileMode', wintypes.ULONG),
        ('FlushTimer', wintypes.ULONG),
        ('EnableFlags', wintypes.ULONG),
        ('AgeLimit', wintypes.LONG),
        ('NumberOfBuffers', wintypes.ULONG),
        ('FreeBuffers', wintypes.ULONG),
        ('EventsLost', wintypes.ULONG),
        ('BuffersWritten', wintypes.ULONG),
        ('LogBuffersLost', wintypes.ULONG),
        ('RealTimeBuffersLost', wintypes.ULONG),
        ('LoggerThreadId', wintypes.HANDLE),
        ('LogFileNameOffset', wintypes.ULONG),
        ('LoggerNameOffset', wintypes.ULONG),
    ]


class EVENT_DESCRIPTOR(ctypes.Structure):
    _fields_ = [
        ('Id', wintypes.USHORT),
        ('Version', ctypes.c_ubyte),
        ('Channel', ctypes.c_ubyte),
        ('Level', ctypes.c_ubyte),
        ('Opcode', ctypes.c_ubyte),
        ('Task', wintypes.USHORT),
        ('Keyword', ctypes.c_uint64),
    ]


class EVENT_HEADER(ctypes.Structure):
    _fields_ = [
        ('Size', wintypes.USHORT),
        ('HeaderType', wintypes.USHORT),
        ('Flags', wintypes.USHORT),
        ('EventProperty', wintypes.USHORT),
        ('ThreadId', wintypes.ULONG),
        ('ProcessId', wintypes.ULONG),
        ('TimeStamp', ctypes.c_int64),
        ('ProviderId', GUID),
        ('EventDescriptor', EVENT_DESCRIPTOR),
        ('KernelTime', wintypes.ULONG),
        ('UserTime', wintypes.ULONG),
        ('ActivityId', GUID),
    ]


class ETW_BUFFER_CONTEXT(ctypes.Structure):
    _fields_ = [
        ('ProcessorNumber', ctypes.c_ubyte),
        ('Alignment', ctypes.c_ubyte),
        ('LoggerId', wintypes.USHORT),
    ]


class EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ('EventHeader', EVENT_HEADER),
        ('BufferContext', ETW_BUFFER_CONTEXT),
        ('ExtendedDataCount', wintypes.USHORT),
        ('UserDataLength', wintypes.USHORT),
        ('ExtendedData', ctypes.c_void_p),
        ('UserData', ctypes.c_void_p),
        ('UserContext', ctypes.c_void_p),
    ]


class EVENT_TRACE_HEADER(ctypes.Structure):
    _fields_ = [
        ('Size', wintypes.USHORT),
        ('HeaderType', ctypes.c_ubyte),
        ('MarkerFlags', ctypes.c_ubyte),
        ('Class', wintypes.ULONG),
        ('ThreadId', wintypes.ULONG),
        ('ProcessId', wintypes.ULONG),
        ('TimeStamp', ctypes.c_int64),
        ('Guid', GUID),
        ('KernelTime', wintypes.ULONG),
        ('UserTime', wintypes.ULONG),
    ]


class EVENT_TRACE(ctypes.Structure):
    _fields_ = [
        ('Header', EVENT_TRACE_HEADER),
        ('InstanceId', wintypes.ULONG),
        ('ParentInstanceId', wintypes.ULONG),
        ('ParentGuid', GUID),
        ('MofData', ctypes.c_void_p),
        ('MofLength', wintypes.ULONG),
        ('BufferContext', ETW_BUFFER_CONTEXT),
    ]


class SYSTEMTIME(ctypes.Structure):
    _fields_ = [
        ('wYear', wintypes.WORD),
        ('wMonth', wintypes.WORD),
        ('wDayOfWeek', wintypes.WORD),
        ('wDay', wintypes.WORD),
        ('wHour', wintypes.WORD),
        ('wMinute', wintypes.WORD),
        ('wSecond', wintypes.WORD),
        ('wMilliseconds', wintypes.WORD),
    ]


class TIME_ZONE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('Bias', wintypes.LONG),
        ('StandardName', wintypes.WCHAR * 32),
        ('StandardDate', SYSTEMTIME),
        ('StandardBias', wintypes.LONG),
        ('DaylightName', wintypes.WCHAR * 32),
        ('DaylightDate', SYSTEMTIME),
        ('DaylightBias', wintypes.LONG),
    ]


class TRACE_LOGFILE_HEADER(ctypes.Structure):
    _fields_ = [
        ('BufferSize', wintypes.ULONG),
        ('Version', wintypes.ULONG),
        ('ProviderVersion', wintypes.ULONG),
        ('NumberOfProcessors', wintypes.ULONG),
        ('EndTime', ctypes.c_int64),
        ('TimerResolution', wintypes.ULONG),
        ('MaximumFileSize', wintypes.ULONG),
        ('LogFileMode', wintypes.ULONG),
        ('BuffersWritten', wintypes.ULONG),
        ('LogInstanceGuid', GUID),
        ('LoggerName', wintypes.LPWSTR),
        ('LogFileName', wintypes.LPWSTR),
        ('TimeZone', TIME_ZONE_INFORMATION),
        ('BootTime', ctypes.c_int64),
        ('PerfFreq', ctypes.c_int64),
        ('StartTime', ctypes.c_int64),
        ('ReservedFlags', wintypes.ULONG),
        ('BuffersLost', wintypes.ULONG),
    ]


EVENT_RECORD_CALLBACK = ctypes.WINFUNCTYPE(None, ctypes.POINTER(EVENT_RECORD))
BUFFER_CALLBACK = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)


class EVENT_TRACE_LOGFILEW(ctypes.Structure):
    _fields_ = [
        ('LogFileName', wintypes.LPWSTR),
        ('LoggerName', wintypes.LPWSTR),
        ('CurrentTime', ctypes.c_int64),
        ('BuffersRead', wintypes.ULONG),
        ('ProcessTraceMode', wintypes.ULONG),
        ('CurrentEvent', EVENT_TRACE),
        ('LogfileHeader', TRACE_LOGFILE_HEADER),
        ('BufferCallback', BUFFER_CALLBACK),
        ('BufferSize', wintypes.ULONG),
        ('Filled', wintypes.ULONG),
        ('EventsLost', wintypes.ULONG),
        ('EventRecordCallback', EVENT_RECORD_CALLBACK),
        ('IsKernelTrace', wintypes.ULONG),
        ('Context', ctypes.c_void_p),
    ]


# -- Pure payload parsing and sliding-window aggregation ----------------------
def parse_disk_io_payload(opcode, header_pid, payload, resolve_tid=None):
    """Parse a DiskIo_TypeGroup1 (Read=10 / Write=11) payload into
    (disk_number, pid, is_write, transfer_size), or None if not a valid DiskIO event."""
    if opcode not in (EVENT_TRACE_TYPE_IO_READ, EVENT_TRACE_TYPE_IO_WRITE):
        return None
    if not payload or len(payload) < 12:
        return None
    disk_number, _irp_flags, transfer_size = struct.unpack_from('<III', payload, 0)
    if transfer_size <= 0:
        return None
    pid = header_pid
    if (pid in (0, 0xFFFFFFFF) or pid < 0) and len(payload) >= 52 and resolve_tid is not None:
        tid = struct.unpack_from('<I', payload, 48)[0]
        if tid:
            resolved = resolve_tid(tid)
            if resolved:
                pid = resolved
    if pid in (0, 0xFFFFFFFF) or pid < 0:
        pid = 4  # Kernel / System DPC I/O without an attributable user thread.
    return disk_number, int(pid), opcode == EVENT_TRACE_TYPE_IO_WRITE, int(transfer_size)


class DiskIoAggregator:
    """Thread-safe sliding window of per-disk and global process Disk I/O rates (B/s)."""

    def __init__(self, window_s=2.0, name_resolver=None, top_per_disk=3, top_global=5,
                 clock=time.monotonic):
        self.window_s = max(0.5, float(window_s))
        self.name_resolver = name_resolver or (lambda pid: 'System' if pid in (0, 4) else f'PID {pid}')
        self.top_per_disk = top_per_disk
        self.top_global = top_global
        self.clock = clock
        self._lock = threading.Lock()
        self._events = deque()  # (ts, disk_number, pid, is_write, size)

    def record(self, disk_number, pid, is_write, transfer_size, now=None):
        ts = self.clock() if now is None else now
        with self._lock:
            self._events.append((ts, disk_number, pid, is_write, transfer_size))
            cutoff = ts - self.window_s * 1.5
            while self._events and self._events[0][0] < cutoff:
                self._events.popleft()

    def clear(self):
        with self._lock:
            self._events.clear()

    def snapshot(self, now=None):
        ts = self.clock() if now is None else now
        cutoff = ts - self.window_s
        with self._lock:
            while self._events and self._events[0][0] < cutoff:
                self._events.popleft()
            recent = list(self._events)

        # Resolve names outside the event lock.
        pids = {ev[2] for ev in recent}
        names = {pid: self.name_resolver(pid) for pid in pids}

        per_disk = {}   # disk -> lower_name -> [display, read_b, write_b]
        global_map = {}  # lower_name -> [display, read_b, write_b, {disk: total_b}]

        for _ev_ts, disk, pid, is_write, size in recent:
            name = names.get(pid) or f'PID {pid}'
            key = name.lower()
            g_item = global_map.get(key)
            if g_item is None:
                g_item = [name, 0, 0, {}]
                global_map[key] = g_item
            d_bucket = per_disk.setdefault(disk, {})
            d_item = d_bucket.get(key)
            if d_item is None:
                d_item = [g_item[0], 0, 0]
                d_bucket[key] = d_item
            if is_write:
                d_item[2] += size
                g_item[2] += size
            else:
                d_item[1] += size
                g_item[1] += size
            g_item[3][disk] = g_item[3].get(disk, 0) + size

        w = self.window_s
        by_disk = {}
        for disk, bucket in sorted(per_disk.items()):
            rows = []
            for display, r_b, w_b in bucket.values():
                tot = (r_b + w_b) / w
                if tot > 0:
                    rows.append({'name': display, 'read': r_b / w, 'write': w_b / w, 'total': tot})
            rows.sort(key=lambda r: (-r['total'], r['name'].lower()))
            if rows:
                by_disk[str(disk)] = rows[:self.top_per_disk]

        top_rows = []
        for display, r_b, w_b, disk_bytes in global_map.values():
            tot = (r_b + w_b) / w
            if tot > 0:
                disks_sorted = [d for d, _ in sorted(disk_bytes.items(), key=lambda kv: (-kv[1], kv[0]))]
                top_rows.append({
                    'name': display, 'read': r_b / w, 'write': w_b / w, 'total': tot,
                    'disks': disks_sorted,
                })
        top_rows.sort(key=lambda r: (-r['total'], r['name'].lower()))
        return {'by_disk': by_disk, 'top': top_rows[:self.top_global]}


# -- Win32 PID/TID resolution & real-time ETW collector -----------------------
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
THREAD_QUERY_LIMITED_INFORMATION = 0x0800


class ProcessNameCache:
    """Fast cached PID -> exe basename and TID -> PID lookups (elevated helper)."""

    def __init__(self, ttl_s=10.0, clock=time.monotonic):
        self.ttl_s = ttl_s
        self.clock = clock
        self._pids = {}  # pid -> (ts, name)
        self._tids = {}  # tid -> (ts, pid)
        self._k32 = None

    def _kernel32(self):
        if self._k32 is None:
            k = ctypes.WinDLL('kernel32', use_last_error=True)
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
            ]
            k.QueryFullProcessImageNameW.restype = wintypes.BOOL
            k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenThread.restype = wintypes.HANDLE
            k.GetProcessIdOfThread.argtypes = [wintypes.HANDLE]
            k.GetProcessIdOfThread.restype = wintypes.DWORD
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            k.CloseHandle.restype = wintypes.BOOL
            self._k32 = k
        return self._k32

    def resolve_tid(self, tid):
        now = self.clock()
        cached = self._tids.get(tid)
        if cached is not None and now - cached[0] < 5.0:
            return cached[1]
        pid = 0
        try:
            k = self._kernel32()
            h = k.OpenThread(THREAD_QUERY_LIMITED_INFORMATION, False, int(tid))
            if h:
                try:
                    pid = int(k.GetProcessIdOfThread(h) or 0)
                finally:
                    k.CloseHandle(h)
        except Exception:
            pid = 0
        self._tids[tid] = (now, pid)
        if len(self._tids) > 4096:
            self._tids.clear()
        return pid

    def resolve_pid(self, pid):
        if pid in (0, 4):
            return 'System'
        now = self.clock()
        cached = self._pids.get(pid)
        if cached is not None and now - cached[0] < self.ttl_s:
            return cached[1]
        name = None
        try:
            k = self._kernel32()
            h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if h:
                try:
                    buf = ctypes.create_unicode_buffer(512)
                    size = wintypes.DWORD(512)
                    if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                        name = os.path.basename(buf.value)
                finally:
                    k.CloseHandle(h)
        except Exception:
            name = None
        if not name:
            name = f'PID {pid}'
        self._pids[pid] = (now, name)
        if len(self._pids) > 2048:
            self._pids.clear()
        return name


class Win32DiskEtwCollector:
    """Real-time Windows Kernel ETW Disk I/O collector (requires Administrator)."""

    def __init__(self, session_name=SESSION_NAME, window_s=2.0):
        self.session_name = session_name
        self._cache = ProcessNameCache()
        self._agg = DiskIoAggregator(window_s=window_s, name_resolver=self._cache.resolve_pid)
        self._lock = threading.Lock()
        self._running = False
        self._session_handle = ctypes.c_uint64(0)
        self._trace_handle = ctypes.c_uint64(INVALID_PROCESSTRACE_HANDLE)
        self._thread = None
        self._cb_ref = None
        self._buf_cb_ref = None
        self._advapi = None
        self.last_error = None

    def _advapi32(self):
        if self._advapi is None:
            a = ctypes.WinDLL('advapi32', use_last_error=True)
            a.StartTraceW.argtypes = [ctypes.POINTER(ctypes.c_uint64), wintypes.LPCWSTR, ctypes.c_void_p]
            a.StartTraceW.restype = wintypes.ULONG
            a.ControlTraceW.argtypes = [ctypes.c_uint64, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG]
            a.ControlTraceW.restype = wintypes.ULONG
            a.OpenTraceW.argtypes = [ctypes.POINTER(EVENT_TRACE_LOGFILEW)]
            a.OpenTraceW.restype = ctypes.c_uint64
            a.ProcessTrace.argtypes = [ctypes.POINTER(ctypes.c_uint64), wintypes.ULONG, ctypes.c_void_p, ctypes.c_void_p]
            a.ProcessTrace.restype = wintypes.ULONG
            a.CloseTrace.argtypes = [ctypes.c_uint64]
            a.CloseTrace.restype = wintypes.ULONG
            self._advapi = a
        return self._advapi

    def _make_properties(self):
        name_bytes = (self.session_name + '\0').encode('utf-16-le')
        prop_size = ctypes.sizeof(EVENT_TRACE_PROPERTIES)
        total_size = prop_size + len(name_bytes) + 64
        buf = ctypes.create_string_buffer(total_size)
        props = EVENT_TRACE_PROPERTIES.from_buffer(buf)
        props.Wnode.BufferSize = total_size
        props.Wnode.Flags = WNODE_FLAG_TRACED_GUID
        props.Wnode.ClientContext = 1
        props.BufferSize = 64
        props.MinimumBuffers = 4
        props.MaximumBuffers = 32
        props.LogFileMode = EVENT_TRACE_REAL_TIME_MODE | EVENT_TRACE_SYSTEM_LOGGER_MODE
        props.FlushTimer = 1
        props.EnableFlags = EVENT_TRACE_FLAG_DISK_IO
        props.LoggerNameOffset = prop_size
        ctypes.memmove(ctypes.addressof(buf) + prop_size, name_bytes, len(name_bytes))
        return buf

    def start(self):
        with self._lock:
            if self._running:
                return True
            advapi = self._advapi32()
            buf = self._make_properties()
            handle = ctypes.c_uint64(0)
            rc = advapi.StartTraceW(ctypes.byref(handle), self.session_name, buf)
            if rc == ERROR_ALREADY_EXISTS:
                stop_buf = self._make_properties()
                advapi.ControlTraceW(0, self.session_name, stop_buf, EVENT_TRACE_CONTROL_STOP)
                buf = self._make_properties()
                rc = advapi.StartTraceW(ctypes.byref(handle), self.session_name, buf)
            if rc != 0:
                self.last_error = f'StartTraceW failed: {rc}'
                return False
            self._session_handle = handle

            def _on_event(rec_ptr):
                try:
                    rec = rec_ptr.contents
                    guid_bytes = bytes(rec.EventHeader.ProviderId)
                    if guid_bytes != DISK_IO_GUID_BYTES:
                        return
                    opcode = rec.EventHeader.EventDescriptor.Opcode
                    if opcode not in (EVENT_TRACE_TYPE_IO_READ, EVENT_TRACE_TYPE_IO_WRITE):
                        return
                    length = rec.UserDataLength
                    if not rec.UserData or length < 12:
                        return
                    payload = ctypes.string_at(rec.UserData, min(length, 64))
                    parsed = parse_disk_io_payload(
                        opcode, rec.EventHeader.ProcessId, payload, resolve_tid=self._cache.resolve_tid,
                    )
                    if parsed is not None:
                        self._agg.record(*parsed)
                except Exception:
                    pass

            def _on_buffer(_logfile):
                return 1 if self._running else 0

            self._cb_ref = EVENT_RECORD_CALLBACK(_on_event)
            self._buf_cb_ref = BUFFER_CALLBACK(_on_buffer)

            logfile = EVENT_TRACE_LOGFILEW()
            logfile.LoggerName = self.session_name
            logfile.ProcessTraceMode = PROCESS_TRACE_MODE_REAL_TIME | PROCESS_TRACE_MODE_EVENT_RECORD
            logfile.EventRecordCallback = self._cb_ref
            logfile.BufferCallback = self._buf_cb_ref

            trace_handle = advapi.OpenTraceW(ctypes.byref(logfile))
            if trace_handle == INVALID_PROCESSTRACE_HANDLE:
                advapi.ControlTraceW(handle.value, self.session_name, self._make_properties(), EVENT_TRACE_CONTROL_STOP)
                self._session_handle = ctypes.c_uint64(0)
                self.last_error = 'OpenTraceW failed'
                return False

            self._trace_handle = ctypes.c_uint64(trace_handle)
            self._running = True
            self.last_error = None
            self._agg.clear()
            self._thread = threading.Thread(target=self._process_loop, args=(trace_handle,),
                                            daemon=True, name='DiskEtwConsumer')
            self._thread.start()
            return True

    def _process_loop(self, trace_handle):
        try:
            h = ctypes.c_uint64(trace_handle)
            self._advapi32().ProcessTrace(ctypes.byref(h), 1, None, None)
        except Exception:
            pass

    def stop(self):
        with self._lock:
            was_running = self._running
            self._running = False
            sess = self._session_handle.value
            trace = self._trace_handle.value
            self._session_handle = ctypes.c_uint64(0)
            self._trace_handle = ctypes.c_uint64(INVALID_PROCESSTRACE_HANDLE)
            thread = self._thread
            self._thread = None
        if not was_running and not sess and trace == INVALID_PROCESSTRACE_HANDLE:
            return
        try:
            advapi = self._advapi32()
            if sess:
                advapi.ControlTraceW(sess, self.session_name, self._make_properties(), EVENT_TRACE_CONTROL_STOP)
            else:
                advapi.ControlTraceW(0, self.session_name, self._make_properties(), EVENT_TRACE_CONTROL_STOP)
            if trace != INVALID_PROCESSTRACE_HANDLE:
                advapi.CloseTrace(trace)
        except Exception:
            pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._agg.clear()

    def snapshot(self):
        return self._agg.snapshot()


# -- Localhost-only HTTP server with on-demand ETW activation -----------------
class DiskEtwServer:
    """Serves GET /disk-io, GET /net-ip, and authenticated POST /firewall on 127.0.0.1 only;
    starts each ETW session on demand and stops it independently when idle."""

    def __init__(self, collector=None, host='127.0.0.1', port=DEFAULT_PORT, idle_stop_s=12.0,
                 clock=time.monotonic, net_collector=None, net_idle_stop_s=20.0,
                 fw_executor=None, fw_token_path=None):
        self.collector = collector or Win32DiskEtwCollector()
        if net_collector is None:
            try:
                from net_etw import Win32NetEtwCollector
                shared_cache = getattr(self.collector, '_cache', None)
                net_collector = Win32NetEtwCollector(process_cache=shared_cache)
            except Exception:
                net_collector = None
        self.net_collector = net_collector
        self.fw_executor = fw_executor
        self.fw_token_path = fw_token_path
        self._fw_token = ''
        self._wrote_token_path = None
        self.host = host
        self.port = port
        self.idle_stop_s = float(idle_stop_s)
        self.net_idle_stop_s = float(net_idle_stop_s)
        self.clock = clock
        self._lock = threading.Lock()
        self._active = False
        self._last_hit = 0.0
        self._net_active = False
        self._net_last_hit = 0.0
        self._stop_evt = threading.Event()
        self._httpd = None
        self._server_thread = None
        self._idle_thread = None

    def _run_firewall_op(self, op, payload):
        if self.fw_executor is not None:
            return self.fw_executor(op, payload)
        from firewall_manager import execute_firewall_op_elevated
        return execute_firewall_op_elevated(op, payload)

    def _init_fw_token(self):
        self._fw_token = secrets.token_hex(32)
        target = self.fw_token_path
        if target is None and self.port == DEFAULT_PORT:
            try:
                from firewall_manager import firewall_token_path
                target = firewall_token_path()
            except Exception:
                target = None
        if target is not None:
            try:
                target_str = str(target)
                parent = os.path.dirname(target_str)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                tmp = f'{target_str}.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    fh.write(self._fw_token)
                os.replace(tmp, target_str)
                self._wrote_token_path = target_str
            except OSError:
                self._wrote_token_path = None

    def _cleanup_fw_token(self):
        if self._wrote_token_path:
            try:
                os.unlink(self._wrote_token_path)
            except OSError:
                pass
            self._wrote_token_path = None

    def _touch_and_snapshot(self):
        with self._lock:
            self._last_hit = self.clock()
            if not self._active:
                ok = self.collector.start()
                self._active = bool(ok) if ok is not None else True
            active = self._active
        if not active:
            return {'ok': False, 'error': getattr(self.collector, 'last_error', 'ETW unavailable'),
                    'by_disk': {}, 'top': []}
        data = self.collector.snapshot()
        return {'ok': True, 'ts': time.time(), 'by_disk': data['by_disk'], 'top': data['top']}

    def _touch_and_net_snapshot(self):
        if self.net_collector is None:
            return {'ok': False, 'error': 'Net ETW unavailable', 'boot_id': '', 'entries': []}
        with self._lock:
            self._net_last_hit = self.clock()
            if not self._net_active:
                ok = self.net_collector.start()
                self._net_active = bool(ok) if ok is not None else True
            active = self._net_active
        if not active:
            return {'ok': False, 'error': getattr(self.net_collector, 'last_error', 'Net ETW unavailable'),
                    'boot_id': '', 'entries': []}
        data = self.net_collector.snapshot()
        return {
            'ok': True,
            'ts': time.time(),
            'boot_id': data.get('boot_id', ''),
            'entries': data.get('entries', []),
        }

    def _idle_watchdog(self):
        while not self._stop_evt.wait(1.0):
            stop_disk = False
            stop_net = False
            now = self.clock()
            with self._lock:
                if self._active and now - self._last_hit >= self.idle_stop_s:
                    self._active = False
                    stop_disk = True
                if self._net_active and now - self._net_last_hit >= self.net_idle_stop_s:
                    self._net_active = False
                    stop_net = True
            if stop_disk:
                try:
                    self.collector.stop()
                except Exception:
                    pass
            if stop_net and self.net_collector is not None:
                try:
                    self.net_collector.stop()
                except Exception:
                    pass

    def start(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, status, payload):
                body = json.dumps(payload).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == '/disk-io':
                    payload = owner._touch_and_snapshot()
                elif self.path == '/net-ip':
                    payload = owner._touch_and_net_snapshot()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self._send_json(200, payload)

            def do_POST(self):
                if self.path != '/firewall':
                    self.send_response(404)
                    self.end_headers()
                    return
                try:
                    length = int(self.headers.get('Content-Length') or '0')
                except ValueError:
                    self._send_json(400, {'ok': False, 'error': 'Content-Length inválido.'})
                    return
                raw = b''
                if 0 < length <= 8192:
                    raw = self.rfile.read(length)
                # Block browser CSRF and DNS rebinding attacks strictly.
                if self.headers.get('Origin') is not None:
                    self._send_json(403, {'ok': False, 'error': 'Origin não permitido.'})
                    return
                host_hdr = (self.headers.get('Host') or '').strip().lower()
                allowed_hosts = {f'127.0.0.1:{owner.port}', f'localhost:{owner.port}'}
                if host_hdr not in allowed_hosts:
                    self._send_json(403, {'ok': False, 'error': 'Host inválido.'})
                    return
                req_tok = (self.headers.get('X-SysMonitor-Token') or '').strip()
                if not owner._fw_token or not hmac.compare_digest(req_tok, owner._fw_token):
                    self._send_json(401, {'ok': False, 'error': 'Token inválido.'})
                    return
                if length <= 0 or length > 8192:
                    self._send_json(400, {'ok': False, 'error': 'Tamanho da requisição inválido.'})
                    return
                try:
                    data = json.loads(raw.decode('utf-8'))
                except Exception:
                    self._send_json(400, {'ok': False, 'error': 'JSON inválido.'})
                    return
                if not isinstance(data, dict):
                    self._send_json(400, {'ok': False, 'error': 'Payload inválido.'})
                    return
                res = owner._run_firewall_op(data.get('op'), data.get('payload'))
                self._send_json(200, res)

            def log_message(self, format, *args):
                return  # Silent daemon.

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self._httpd.server_address[1]
        self._init_fw_token()
        self._stop_evt.clear()
        self._server_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True,
                                               name='DiskEtwHttp')
        self._server_thread.start()
        self._idle_thread = threading.Thread(target=self._idle_watchdog, daemon=True,
                                             name='DiskEtwWatchdog')
        self._idle_thread.start()

    def stop(self):
        self._stop_evt.set()
        self._cleanup_fw_token()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        with self._lock:
            self._active = False
            self._net_active = False
        try:
            self.collector.stop()
        except Exception:
            pass
        if self.net_collector is not None:
            try:
                self.net_collector.stop()
            except Exception:
                pass


# -- Unprivileged client (runs in main SysMonitor widget) ---------------------
def fetch_disk_etw(url=DEFAULT_URL, timeout=0.5):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            data = json.load(resp)
        if isinstance(data, dict) and data.get('ok'):
            return data
    except Exception:
        pass
    return None


class DiskEtwClient(threading.Thread):
    """Background poller of the local ETW helper; active only while DiskWindow is open."""

    def __init__(self, url=DEFAULT_URL, interval_s=1.0, fetcher=fetch_disk_etw):
        super().__init__(daemon=True, name='DiskEtwClient')
        self.url = url
        self.interval_s = interval_s
        self.fetcher = fetcher
        self._lock = threading.Lock()
        self._owners = set()
        self._active = threading.Event()
        self._stop_evt = threading.Event()
        self._snapshot = None

    def set_active(self, owner, active):
        with self._lock:
            if active:
                self._owners.add(owner)
            else:
                self._owners.discard(owner)
            if self._owners:
                self._active.set()
            else:
                self._active.clear()
                self._snapshot = None

    def snapshot(self):
        with self._lock:
            return self._snapshot

    def stop(self):
        self._stop_evt.set()
        self._active.set()

    def run(self):
        while not self._stop_evt.is_set():
            if not self._active.wait(timeout=1.0):
                continue
            if self._stop_evt.is_set():
                break
            data = self.fetcher(self.url)
            with self._lock:
                self._snapshot = data if self._owners else None
            self._stop_evt.wait(self.interval_s)


def launch_etw_helper():
    """Start the elevated ETW helper: tries scheduled task first, then UAC runas."""
    try:
        flags = 0x08000000 if os.name == 'nt' else 0
        res = subprocess.run(
            ['schtasks.exe', '/run', '/tn', TASK_NAME],
            capture_output=True, timeout=5, creationflags=flags,
        )
        if res.returncode == 0:
            return True
    except Exception:
        pass
    try:
        shell32 = ctypes.WinDLL('shell32', use_last_error=True)
        shell32.ShellExecuteW.argtypes = [
            wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        if getattr(sys, 'frozen', False):
            app_dir = os.path.dirname(sys.executable)
            sibling = os.path.join(app_dir, 'SysMonitor-DiskIO.exe')
            if os.path.isfile(sibling):
                exe = sibling
                params = ''
            else:
                exe = sys.executable
                params = '--disk-etw-helper'
            cwd = app_dir
        else:
            exe = sys.executable
            script = os.path.abspath(os.path.join(os.path.dirname(__file__), 'disk_etw_main.py'))
            params = f'"{script}"'
            cwd = os.path.dirname(script)
        rc = shell32.ShellExecuteW(None, 'runas', exe, params, cwd, 0)
        return bool(rc and rc > 32)
    except Exception:
        return False


def run_etw_helper_main():
    """Entry point for `SysMonitor.exe --disk-etw-helper` (elevated silent background helper)."""
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    mutex = k32.CreateMutexW(None, False, HELPER_MUTEX)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return 0
    server = DiskEtwServer()
    try:
        server.start()
        while True:
            time.sleep(1.0)
    except (KeyboardInterrupt, OSError):
        return 0
    finally:
        server.stop()
        if mutex:
            k32.CloseHandle(mutex)
