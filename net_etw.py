"""Per-IP network traffic (TCP & UDP, IPv4 & IPv6) via Windows Kernel ETW
(EVENT_TRACE_FLAG_NETWORK_TCPIP), served by the elevated loopback helper on
127.0.0.1:18573/net-ip.

Pure parsing, IP normalization, and aggregation have no Win32 dependencies and
are unit-tested. Uses stdlib only so it bundles cleanly into SysMonitor-DiskIO.exe.
"""
from collections import deque
import ctypes
from ctypes import wintypes
import ipaddress
import json
import socket
import struct
import threading
import time
import urllib.request
import uuid

DEFAULT_NET_PORT = 18573
DEFAULT_NET_URL = f'http://127.0.0.1:{DEFAULT_NET_PORT}/net-ip'
NET_SESSION_NAME = 'SysMonitorNetIO'

# ETW Kernel network trace flag (Windows Vista/10/11 SDK)
EVENT_TRACE_FLAG_NETWORK_TCPIP = 0x00010000

# TcpIpGuid = {9A280AC0-C8E0-11D1-84E2-00C04FB998A2}
TCPIP_GUID_BYTES = struct.pack(
    '<IHH8B', 0x9A280AC0, 0xC8E0, 0x11D1,
    0x84, 0xE2, 0x00, 0xC0, 0x4F, 0xB9, 0x98, 0xA2,
)
# UdpIpGuid = {BF3A50C5-A9C9-4988-A005-2DF0B7C80F80}
UDPIP_GUID_BYTES = struct.pack(
    '<IHH8B', 0xBF3A50C5, 0xA9C9, 0x4988,
    0xA0, 0x05, 0x2D, 0xF0, 0xB7, 0xC8, 0x0F, 0x80,
)

# Kernel ETW TcpIp / UdpIp opcodes
OPCODE_SEND_V4 = 10
OPCODE_RECV_V4 = 11
OPCODE_CONNECT_V4 = 12
OPCODE_DISCONNECT_V4 = 13
OPCODE_ACCEPT_V4 = 15
OPCODE_SEND_V6 = 26
OPCODE_RECV_V6 = 27
OPCODE_CONNECT_V6 = 28
OPCODE_DISCONNECT_V6 = 29
OPCODE_ACCEPT_V6 = 31

_V4_DATA_OPCODES = {OPCODE_SEND_V4: 'tx', OPCODE_RECV_V4: 'rx'}
_V6_DATA_OPCODES = {OPCODE_SEND_V6: 'tx', OPCODE_RECV_V6: 'rx'}
_V4_TCP_LIFE_OPCODES = {
    OPCODE_CONNECT_V4: 'connect',
    OPCODE_ACCEPT_V4: 'connect',
    OPCODE_DISCONNECT_V4: 'disconnect',
}
_V6_TCP_LIFE_OPCODES = {
    OPCODE_CONNECT_V6: 'connect',
    OPCODE_ACCEPT_V6: 'connect',
    OPCODE_DISCONNECT_V6: 'disconnect',
}


def normalize_ip(raw):
    """Return (canonical_ip, 'ipv4'|'ipv6') or (None, None) for invalid/unspecified IPs.

    Unwraps IPv4-mapped IPv6 addresses (e.g. ::ffff:8.8.8.8 -> ('8.8.8.8', 'ipv4'))
    and strips IPv6 scope suffixes (e.g. fe80::1%12 -> ('fe80::1', 'ipv6')).
    """
    if not raw or not isinstance(raw, str):
        return None, None
    text = raw.strip()
    if '%' in text:
        text = text.split('%', 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None, None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_unspecified:
        return None, None
    family = 'ipv4' if addr.version == 4 else 'ipv6'
    return str(addr), family


def is_loopback_ip(ip_str):
    try:
        return ipaddress.ip_address(ip_str).is_loopback
    except ValueError:
        return False


def parse_net_etw_payload(guid_bytes, opcode, header_pid, payload, local_ips=None):
    """Parse a Windows Kernel TcpIp / UdpIp ETW payload into a dict:
    {ip, family, proto, direction, size, pid, remote_port, event} or None.

    In Windows Kernel ETW TcpIp/UdpIp TypeGroup1..4 layouts, daddr/dport hold the
    remote endpoint and saddr/sport hold the local endpoint. If `local_ips` is
    provided and daddr matches a local interface while saddr does not, saddr/sport
    is selected defensively as the remote endpoint.
    """
    if guid_bytes == TCPIP_GUID_BYTES:
        proto = 'tcp'
    elif guid_bytes == UDPIP_GUID_BYTES:
        proto = 'udp'
    else:
        return None

    is_v4 = False
    direction = None
    event = 'data'

    if opcode in _V4_DATA_OPCODES:
        is_v4 = True
        direction = _V4_DATA_OPCODES[opcode]
    elif opcode in _V6_DATA_OPCODES:
        is_v4 = False
        direction = _V6_DATA_OPCODES[opcode]
    elif proto == 'tcp' and opcode in _V4_TCP_LIFE_OPCODES:
        is_v4 = True
        event = _V4_TCP_LIFE_OPCODES[opcode]
    elif proto == 'tcp' and opcode in _V6_TCP_LIFE_OPCODES:
        is_v4 = False
        event = _V6_TCP_LIFE_OPCODES[opcode]
    else:
        return None

    if not payload:
        return None

    if is_v4:
        if len(payload) < 20:
            return None
        pid, size = struct.unpack_from('<II', payload, 0)
        daddr_raw = socket.inet_ntop(socket.AF_INET, payload[8:12])
        saddr_raw = socket.inet_ntop(socket.AF_INET, payload[12:16])
        dport, sport = struct.unpack_from('>HH', payload, 16)
    else:
        if len(payload) < 44:
            return None
        pid, size = struct.unpack_from('<II', payload, 0)
        daddr_raw = socket.inet_ntop(socket.AF_INET6, payload[8:24])
        saddr_raw = socket.inet_ntop(socket.AF_INET6, payload[24:40])
        dport, sport = struct.unpack_from('>HH', payload, 40)

    if event == 'data' and size <= 0:
        return None

    d_ip, d_fam = normalize_ip(daddr_raw)
    s_ip, s_fam = normalize_ip(saddr_raw)

    remote_ip, remote_fam, remote_port = d_ip, d_fam, int(dport)
    if local_ips:
        if (remote_ip is None or remote_ip in local_ips) and s_ip is not None and s_ip not in local_ips:
            remote_ip, remote_fam, remote_port = s_ip, s_fam, int(sport)

    if remote_ip is None:
        return None

    if pid in (0, 0xFFFFFFFF):
        pid = header_pid if header_pid not in (0, 0xFFFFFFFF) else 4
    if pid < 0:
        pid = 4

    return {
        'ip': remote_ip,
        'family': remote_fam,
        'proto': proto,
        'direction': direction,
        'size': int(size) if event == 'data' else 0,
        'pid': int(pid),
        'remote_port': remote_port,
        'event': event,
    }


class NetIpAggregator:
    """Thread-safe per-(ip, proto) cumulative byte counters and sliding-window rates."""

    def __init__(self, window_s=2.0, name_resolver=None, idle_evict_s=180.0,
                 max_entries=8192, clock=time.monotonic, wall_clock=time.time):
        self.window_s = max(0.5, float(window_s))
        self.name_resolver = name_resolver or (lambda pid: 'System' if pid in (0, 4) else f'PID {pid}')
        self.idle_evict_s = float(idle_evict_s)
        self.max_entries = int(max_entries)
        self.clock = clock
        self.wall_clock = wall_clock
        self.boot_id = uuid.uuid4().hex[:12]
        self._lock = threading.Lock()
        # key=(ip, proto) -> dict(family, rx_total, tx_total, pids:set, ports:set,
        #                         last_mono, last_wall, rate_events:deque[(mono, is_tx, size)])
        self._entries = {}

    def record(self, ip, family, proto, direction, size, pid, remote_port=0,
               event='data', now=None, wall_now=None):
        mono = self.clock() if now is None else now
        wall = self.wall_clock() if wall_now is None else wall_now
        key = (ip, proto)
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                if len(self._entries) >= self.max_entries:
                    self._evict_locked(mono)
                item = {
                    'ip': ip,
                    'family': family,
                    'proto': proto,
                    'rx_total': 0,
                    'tx_total': 0,
                    'pids': set(),
                    'ports': set(),
                    'last_mono': mono,
                    'last_wall': wall,
                    'events': deque(),
                }
                self._entries[key] = item
            item['last_mono'] = mono
            item['last_wall'] = wall
            if pid:
                if len(item['pids']) >= 16:
                    item['pids'].clear()
                item['pids'].add(int(pid))
            if remote_port:
                if len(item['ports']) >= 32:
                    item['ports'].clear()
                item['ports'].add(int(remote_port))
            if event == 'data' and size > 0:
                is_tx = (direction == 'tx')
                if is_tx:
                    item['tx_total'] += int(size)
                else:
                    item['rx_total'] += int(size)
                evq = item['events']
                evq.append((mono, is_tx, int(size)))
                cutoff = mono - self.window_s * 1.5
                while evq and evq[0][0] < cutoff:
                    evq.popleft()

    def _evict_locked(self, mono):
        cutoff = mono - self.idle_evict_s
        stale = [k for k, v in self._entries.items() if v['last_mono'] < cutoff]
        for k in stale:
            del self._entries[k]
        if len(self._entries) >= self.max_entries:
            # Drop oldest 25% if still over cap.
            oldest = sorted(self._entries.items(), key=lambda kv: kv[1]['last_mono'])
            for k, _ in oldest[: max(1, len(oldest) // 4)]:
                del self._entries[k]

    def clear(self):
        with self._lock:
            self._entries.clear()
            self.boot_id = uuid.uuid4().hex[:12]

    def snapshot(self, now=None):
        mono = self.clock() if now is None else now
        cutoff = mono - self.window_s
        evict_cutoff = mono - self.idle_evict_s
        raw_items = []
        pids_needed = set()
        with self._lock:
            stale = []
            for key, item in self._entries.items():
                if item['last_mono'] < evict_cutoff:
                    stale.append(key)
                    continue
                evq = item['events']
                while evq and evq[0][0] < cutoff:
                    evq.popleft()
                rx_w = 0
                tx_w = 0
                for _ts, is_tx, sz in evq:
                    if is_tx:
                        tx_w += sz
                    else:
                        rx_w += sz
                pids = tuple(item['pids'])
                pids_needed.update(pids)
                raw_items.append((
                    item['ip'], item['family'], item['proto'],
                    item['rx_total'], item['tx_total'],
                    rx_w / self.window_s, tx_w / self.window_s,
                    pids, sorted(item['ports'])[:12], item['last_wall'],
                ))
            for key in stale:
                del self._entries[key]

        # Resolve process names outside the lock.
        names = {pid: self.name_resolver(pid) for pid in pids_needed}
        entries = []
        for (ip, fam, proto, rx_tot, tx_tot, rx_bps, tx_bps, pids, ports, last_wall) in raw_items:
            proc_names = sorted({names.get(pid) or f'PID {pid}' for pid in pids}, key=str.lower)
            entries.append({
                'ip': ip,
                'family': fam,
                'proto': proto,
                'rx_total': rx_tot,
                'tx_total': tx_tot,
                'rx_bps': round(rx_bps, 1),
                'tx_bps': round(tx_bps, 1),
                'procs': proc_names[:8],
                'ports': ports,
                'last_ts': last_wall,
            })
        return {'boot_id': self.boot_id, 'entries': entries}


def discover_local_ips():
    """Return a set of normalized local IPv4/IPv6 addresses (stdlib only)."""
    ips = {'127.0.0.1', '::1'}
    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None):
            ip_norm, _fam = normalize_ip(info[4][0])
            if ip_norm:
                ips.add(ip_norm)
    except OSError:
        pass
    return ips


class Win32NetEtwCollector:
    """Real-time Windows Kernel ETW Network TCPIP collector (requires Administrator).

    Reuses the Win32 ETW structs and advapi32 wrapper from disk_etw so there is
    only one definition of EVENT_TRACE_PROPERTIES / EVENT_RECORD in the codebase.
    """

    def __init__(self, session_name=NET_SESSION_NAME, window_s=2.0, process_cache=None):
        from disk_etw import INVALID_PROCESSTRACE_HANDLE, ProcessNameCache
        self.session_name = session_name
        self._cache = process_cache or ProcessNameCache()
        self._agg = NetIpAggregator(window_s=window_s, name_resolver=self._cache.resolve_pid)
        self._lock = threading.Lock()
        self._running = False
        self._session_handle = ctypes.c_uint64(0)
        self._trace_handle = ctypes.c_uint64(INVALID_PROCESSTRACE_HANDLE)
        self._thread = None
        self._cb_ref = None
        self._buf_cb_ref = None
        self._advapi = None
        self._local_ips = discover_local_ips()
        self._local_ips_ts = time.monotonic()
        self.last_error = None

    def _advapi32(self):
        if self._advapi is None:
            from disk_etw import EVENT_TRACE_LOGFILEW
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
        from disk_etw import (
            EVENT_TRACE_PROPERTIES,
            EVENT_TRACE_REAL_TIME_MODE,
            EVENT_TRACE_SYSTEM_LOGGER_MODE,
            WNODE_FLAG_TRACED_GUID,
        )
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
        props.MaximumBuffers = 64
        props.LogFileMode = EVENT_TRACE_REAL_TIME_MODE | EVENT_TRACE_SYSTEM_LOGGER_MODE
        props.FlushTimer = 1
        props.EnableFlags = EVENT_TRACE_FLAG_NETWORK_TCPIP
        props.LoggerNameOffset = prop_size
        ctypes.memmove(ctypes.addressof(buf) + prop_size, name_bytes, len(name_bytes))
        return buf

    def start(self):
        from disk_etw import (
            BUFFER_CALLBACK,
            ERROR_ALREADY_EXISTS,
            EVENT_RECORD_CALLBACK,
            EVENT_TRACE_CONTROL_STOP,
            EVENT_TRACE_LOGFILEW,
            INVALID_PROCESSTRACE_HANDLE,
            PROCESS_TRACE_MODE_EVENT_RECORD,
            PROCESS_TRACE_MODE_REAL_TIME,
        )
        with self._lock:
            if self._running:
                return True
            advapi = self._advapi32()
            buf = self._make_properties()
            handle = ctypes.c_uint64(0)
            rc = advapi.StartTraceW(ctypes.byref(handle), self.session_name, buf)
            if rc == ERROR_ALREADY_EXISTS:
                advapi.ControlTraceW(0, self.session_name, self._make_properties(), EVENT_TRACE_CONTROL_STOP)
                buf = self._make_properties()
                rc = advapi.StartTraceW(ctypes.byref(handle), self.session_name, buf)
            if rc != 0:
                self.last_error = f'StartTraceW(NetIO) failed: {rc}'
                return False
            self._session_handle = handle
            self._local_ips = discover_local_ips()
            self._local_ips_ts = time.monotonic()

            def _on_event(rec_ptr):
                try:
                    rec = rec_ptr.contents
                    guid_bytes = bytes(rec.EventHeader.ProviderId)
                    if guid_bytes != TCPIP_GUID_BYTES and guid_bytes != UDPIP_GUID_BYTES:
                        return
                    length = rec.UserDataLength
                    if not rec.UserData or length < 20:
                        return
                    now_m = time.monotonic()
                    if now_m - self._local_ips_ts > 30.0:
                        self._local_ips_ts = now_m
                        self._local_ips = discover_local_ips()
                    payload = ctypes.string_at(rec.UserData, min(length, 64))
                    parsed = parse_net_etw_payload(
                        guid_bytes,
                        rec.EventHeader.EventDescriptor.Opcode,
                        rec.EventHeader.ProcessId,
                        payload,
                        local_ips=self._local_ips,
                    )
                    if parsed is not None:
                        self._agg.record(**parsed, now=now_m)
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
                self.last_error = 'OpenTraceW(NetIO) failed'
                return False

            self._trace_handle = ctypes.c_uint64(trace_handle)
            self._running = True
            self.last_error = None
            self._agg.clear()
            self._thread = threading.Thread(target=self._process_loop, args=(trace_handle,),
                                            daemon=True, name='NetEtwConsumer')
            self._thread.start()
            return True

    def _process_loop(self, trace_handle):
        try:
            h = ctypes.c_uint64(trace_handle)
            self._advapi32().ProcessTrace(ctypes.byref(h), 1, None, None)
        except Exception:
            pass

    def stop(self):
        from disk_etw import EVENT_TRACE_CONTROL_STOP, INVALID_PROCESSTRACE_HANDLE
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


def fetch_net_etw(url=DEFAULT_NET_URL, timeout=0.6):
    """Fetch per-IP ETW snapshot from the local elevated helper, or return None."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            data = json.load(resp)
        if isinstance(data, dict) and data.get('ok'):
            return data
    except Exception:
        pass
    return None
