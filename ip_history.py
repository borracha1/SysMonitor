"""Persistent per-IP connection history (SQLite WAL), live connection monitor,
period aggregation, and CSV/HTML report export for SysMonitor.

Tracks:
- Active TCP ESTABLISHED connections (IPv4 & IPv6) via psutil without elevation.
- Real-time & historical per-IP bytes (TCP + UDP/QUIC, IPv4 & IPv6) via the
  elevated loopback ETW helper (/net-ip), with automatic graceful fallback when
  the helper is unavailable.
- Exact connection duration and session counts across arbitrary user-defined
  time windows (merging overlapping TCP/UDP intervals so wall-clock duration is
  never double-counted).
"""
import csv
from datetime import datetime
import html as html_lib
import ipaddress
import os
from pathlib import Path
import sqlite3
import threading
import time

from net_etw import fetch_net_etw, is_loopback_ip, normalize_ip

BUCKET_S = 60
DEFAULT_RETAIN_DAYS = 90
DEFAULT_POLL_S = 2.0
DEFAULT_FLUSH_S = 10.0
TCP_GRACE_S = 4.0
UDP_ACTIVE_GRACE_S = 15.0

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ip_buckets (
    bucket_ts INTEGER NOT NULL,
    ip        TEXT NOT NULL,
    family    TEXT NOT NULL,
    proto     TEXT NOT NULL,
    rx_bytes  INTEGER NOT NULL DEFAULT 0,
    tx_bytes  INTEGER NOT NULL DEFAULT 0,
    procs     TEXT NOT NULL DEFAULT '',
    ports     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (bucket_ts, ip, proto)
);
CREATE INDEX IF NOT EXISTS idx_ip_buckets_ip ON ip_buckets(ip, bucket_ts);
CREATE INDEX IF NOT EXISTS idx_ip_buckets_ts ON ip_buckets(bucket_ts);

CREATE TABLE IF NOT EXISTS ip_sessions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ip        TEXT NOT NULL,
    family    TEXT NOT NULL,
    proto     TEXT NOT NULL,
    start_ts  REAL NOT NULL,
    end_ts    REAL NOT NULL,
    active    INTEGER NOT NULL DEFAULT 1,
    procs     TEXT NOT NULL DEFAULT '',
    ports     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ip_sessions_range ON ip_sessions(end_ts, start_ts);
CREATE INDEX IF NOT EXISTS idx_ip_sessions_ip ON ip_sessions(ip, end_ts);

CREATE TABLE IF NOT EXISTS ip_info (
    ip              TEXT PRIMARY KEY,
    family          TEXT NOT NULL,
    scope           TEXT NOT NULL DEFAULT 'public',
    scope_label     TEXT NOT NULL DEFAULT '',
    ptr             TEXT NOT NULL DEFAULT '',
    country         TEXT NOT NULL DEFAULT '',
    country_code    TEXT NOT NULL DEFAULT '',
    continent       TEXT NOT NULL DEFAULT '',
    region          TEXT NOT NULL DEFAULT '',
    city            TEXT NOT NULL DEFAULT '',
    postal          TEXT NOT NULL DEFAULT '',
    latitude        REAL,
    longitude       REAL,
    timezone        TEXT NOT NULL DEFAULT '',
    asn             TEXT NOT NULL DEFAULT '',
    isp             TEXT NOT NULL DEFAULT '',
    org             TEXT NOT NULL DEFAULT '',
    domain          TEXT NOT NULL DEFAULT '',
    conn_type       TEXT NOT NULL DEFAULT '',
    cidr            TEXT NOT NULL DEFAULT '',
    net_name        TEXT NOT NULL DEFAULT '',
    rir             TEXT NOT NULL DEFAULT '',
    abuse_email     TEXT NOT NULL DEFAULT '',
    rdap_country    TEXT NOT NULL DEFAULT '',
    rdap_registered TEXT NOT NULL DEFAULT '',
    rdap_changed    TEXT NOT NULL DEFAULT '',
    rdap_remarks    TEXT NOT NULL DEFAULT '',
    sources         TEXT NOT NULL DEFAULT '',
    updated_ts      REAL NOT NULL DEFAULT 0,
    rdap_updated_ts REAL NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS proc_paths (
    name       TEXT PRIMARY KEY,
    exe_path   TEXT NOT NULL,
    updated_ts REAL NOT NULL DEFAULT 0
);
"""

IP_INFO_COLUMNS = (
    'ip', 'family', 'scope', 'scope_label', 'ptr',
    'country', 'country_code', 'continent', 'region', 'city', 'postal',
    'latitude', 'longitude', 'timezone',
    'asn', 'isp', 'org', 'domain', 'conn_type',
    'cidr', 'net_name', 'rir', 'abuse_email',
    'rdap_country', 'rdap_registered', 'rdap_changed', 'rdap_remarks',
    'sources', 'updated_ts', 'rdap_updated_ts', 'status',
)


# -- Pure helpers (formatting, classification, interval math, parsing) --------
def classify_ip_scope(ip_str):
    """Return (scope, pt_br_label) for a canonical IPv4/IPv6 string."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return 'reserved', 'Inválido'
    if addr.is_loopback:
        return 'loopback', 'Loopback (este PC)'
    if addr.is_multicast:
        return 'multicast', 'Multicast'
    if addr.is_link_local:
        return 'link_local', 'Link-Local (rede local)'
    if isinstance(addr, ipaddress.IPv4Address):
        if addr in ipaddress.IPv4Network('100.64.0.0/10'):
            return 'cgnat', 'CGNAT (provedor / VPN)'
        if addr.is_private:
            return 'private', 'Rede local (LAN)'
    else:
        if addr.is_private:
            return 'private', 'Rede local IPv6 (ULA)'
    if addr.is_reserved or addr.is_unspecified:
        return 'reserved', 'Reservado'
    if addr.is_global:
        return 'public', 'Público (Internet)'
    return 'reserved', 'Reservado / Especial'


def merge_intervals(intervals):
    """Merge overlapping (start, end) intervals and return (total_seconds, merged_list)."""
    valid = [(float(s), float(e)) for s, e in intervals if e >= s]
    if not valid:
        return 0.0, []
    valid.sort(key=lambda pair: (pair[0], pair[1]))
    merged = [valid[0]]
    for start, end in valid[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e + 1.0:  # Join adjacent/1s-boundary intervals seamlessly
            if end > prev_e:
                merged[-1] = (prev_s, end)
        else:
            merged.append((start, end))
    total = sum(max(0.0, e - s) for s, e in merged)
    return total, merged


def _merge_csv_tokens(existing, new_items, limit=12, numeric=False):
    tokens = set()
    if existing:
        for tok in existing.split(','):
            tok = tok.strip()
            if tok:
                tokens.add(tok)
    for item in new_items:
        tok = str(item).strip()
        if tok and tok != '0':
            tokens.add(tok)
    if numeric:
        def _k(x):
            try:
                return (0, int(x))
            except ValueError:
                return (1, x)
        ordered = sorted(tokens, key=_k)
    else:
        ordered = sorted(tokens, key=str.lower)
    return ','.join(ordered[:limit])


def format_bytes(num_bytes):
    if num_bytes is None:
        return '--'
    v = max(0.0, float(num_bytes))
    if v < 1024:
        return f'{int(round(v))} B'
    if v < 1024 ** 2:
        return f'{v / 1024:.1f} KB'
    if v < 1024 ** 3:
        return f'{v / (1024 ** 2):.2f} MB'
    if v < 1024 ** 4:
        return f'{v / (1024 ** 3):.2f} GB'
    return f'{v / (1024 ** 4):.2f} TB'


RATE_UNITS = ('B/s', 'bps')
DEFAULT_RATE_UNIT = 'B/s'


def normalize_rate_unit(unit):
    """Normalize user/config speed unit token to either 'B/s' (bytes/s) or 'bps' (bits/s)."""
    if isinstance(unit, str) and unit.strip().lower() in ('bps', 'bit/s', 'bits/s', 'bits', 'bit'):
        return 'bps'
    return DEFAULT_RATE_UNIT


def format_rate_bps(bytes_per_sec, unit=DEFAULT_RATE_UNIT):
    """Format a byte/s rate either in Bytes/s ('B/s', base 1024) or bits/s ('bps', decimal 1000)."""
    if bytes_per_sec is None:
        return '--'
    v = max(0.0, float(bytes_per_sec))
    if normalize_rate_unit(unit) == 'bps':
        bits = v * 8.0
        if bits < 1:
            return '0 bps'
        rb = int(round(bits))
        if rb < 1_000:
            return f'{rb} bps'
        if round(bits / 1_000, 1) < 1_000:
            return f'{bits / 1_000:.1f} Kbps'
        if round(bits / 1_000_000, 2) < 1_000:
            return f'{bits / 1_000_000:.2f} Mbps'
        return f'{bits / 1_000_000_000:.2f} Gbps'
    if v < 1:
        return '0 B/s'
    rv = int(round(v))
    if rv < 1024:
        return f'{rv} B/s'
    if round(v / 1024, 1) < 1024:
        return f'{v / 1024:.1f} KB/s'
    if round(v / (1024 ** 2), 2) < 1024:
        return f'{v / (1024 ** 2):.2f} MB/s'
    return f'{v / (1024 ** 3):.2f} GB/s'


def format_duration(seconds):
    if seconds is None or seconds < 0:
        return '--'
    s = int(round(seconds))
    if s < 60:
        return f'{s}s'
    m, sec = divmod(s, 60)
    if m < 60:
        return f'{m}m {sec:02d}s'
    h, m = divmod(m, 60)
    if h < 24:
        return f'{h}h {m:02d}m'
    d, h = divmod(h, 24)
    return f'{d}d {h}h {m:02d}m'


def format_timestamp(ts):
    if not ts:
        return '--'
    try:
        return datetime.fromtimestamp(float(ts)).strftime('%d/%m/%Y %H:%M:%S')
    except (OSError, OverflowError, ValueError):
        return '--'


def parse_period_input(text, ref_now=None, end_of_day=False):
    """Parse user-entered date/time strings in pt-BR or ISO formats to local epoch seconds.

    Supported formats:
    - 'dd/mm/yyyy HH:MM:SS', 'dd/mm/yyyy HH:MM', 'dd/mm/yyyy'
    - 'dd/mm HH:MM:SS', 'dd/mm HH:MM' (uses current year)
    - 'HH:MM:SS', 'HH:MM' (uses current date)
    - 'yyyy-mm-dd HH:MM:SS', 'yyyy-mm-dd HH:MM', 'yyyy-mm-dd'
    When end_of_day=True and a date-only format is provided (no time component),
    expands the timestamp to 23:59:59 of that local day.
    Returns float epoch or raises ValueError.
    """
    if not text or not isinstance(text, str):
        raise ValueError('Data/hora vazia')
    cleaned = ' '.join(text.strip().split())
    now_dt = datetime.fromtimestamp(time.time() if ref_now is None else ref_now)

    full_formats = (
        ('%d/%m/%Y %H:%M:%S', False),
        ('%d/%m/%Y %H:%M', False),
        ('%d/%m/%Y', True),
        ('%Y-%m-%d %H:%M:%S', False),
        ('%Y-%m-%d %H:%M', False),
        ('%Y-%m-%d', True),
    )
    for fmt, is_date_only in full_formats:
        try:
            dt = datetime.strptime(cleaned, fmt)
            if is_date_only and end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt.timestamp()
        except ValueError:
            pass

    for fmt in ('%Y-%d/%m %H:%M:%S', '%Y-%d/%m %H:%M'):
        try:
            dt = datetime.strptime(f'{now_dt.year}-{cleaned}', fmt)
            return dt.timestamp()
        except ValueError:
            pass

    for fmt in ('%H:%M:%S', '%H:%M'):
        try:
            t = datetime.strptime(cleaned, fmt)
            dt = now_dt.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
            return dt.timestamp()
        except ValueError:
            pass

    raise ValueError(f'Formato inválido: {text!r}. Use dd/mm/aaaa HH:MM (ex.: 09/12/2026 18:30)')


def recompute_report_summary(rows):
    """Compute summary KPI dict directly from a final list of report rows."""
    active_count = 0
    v4_count = 0
    v6_count = 0
    total_rx = 0
    total_tx = 0
    total_live_rx = 0.0
    total_live_tx = 0.0
    suspicious_count = 0
    for r in (rows or ()):
        if r.get('active'):
            active_count += 1
        if r.get('family') == 'ipv4':
            v4_count += 1
        else:
            v6_count += 1
        total_rx += int(r.get('rx_bytes') or 0)
        total_tx += int(r.get('tx_bytes') or 0)
        total_live_rx += float(r.get('live_rx_bps') or 0.0)
        total_live_tx += float(r.get('live_tx_bps') or 0.0)
        if r.get('rep_suspicious'):
            suspicious_count += 1
    return {
        'total_ips': len(rows or ()),
        'active_ips': active_count,
        'ipv4_count': v4_count,
        'ipv6_count': v6_count,
        'rx_bytes': total_rx,
        'tx_bytes': total_tx,
        'total_bytes': total_rx + total_tx,
        'live_rx_bps': total_live_rx,
        'live_tx_bps': total_live_tx,
        'suspicious_ips': suspicious_count,
    }


def format_origin_short(info):
    """Build a concise one-line origin description for the main table."""
    if not info:
        return 'Consultando…'
    scope = info.get('scope', 'public')
    if scope != 'public':
        label = info.get('scope_label') or scope
        ptr = info.get('ptr') or ''
        return f'{label} ({ptr})' if ptr else label

    org = info.get('org') or info.get('isp') or info.get('net_name') or ''
    city = info.get('city') or ''
    region = info.get('region') or ''
    cc = info.get('country_code') or info.get('rdap_country') or ''
    country = info.get('country') or ''

    loc_parts = []
    if city:
        loc_parts.append(city)
    if region and region.lower() != city.lower():
        loc_parts.append(region)
    if cc:
        loc_parts.append(cc)
    elif country:
        loc_parts.append(country)
    loc = ', '.join(loc_parts)

    asn = info.get('asn') or ''
    if org and loc:
        return f'{org} · {loc}'
    if org:
        return f'{org} ({asn})' if asn else org
    if loc:
        return f'{loc} ({asn})' if asn else loc
    ptr = info.get('ptr') or ''
    if ptr:
        return ptr
    if info.get('status') == 'error':
        return 'Sem detalhes (erro na consulta)'
    return 'Consultando…'


# -- SQLite Store -------------------------------------------------------------
class IpHistoryStore:
    """Thread-safe SQLite WAL store for per-IP traffic buckets, sessions, and info cache."""

    def __init__(self, db_path, retain_days=DEFAULT_RETAIN_DAYS, log=None):
        self.db_path = str(db_path)
        self.retain_days = max(1, int(retain_days))
        self.log = log
        self._lock = threading.RLock()
        self._conn = None
        self._open()

    def _open(self):
        parent = os.path.dirname(self.db_path)
        if parent and self.db_path != ':memory:':
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL;')
        conn.execute('PRAGMA synchronous=NORMAL;')
        conn.execute('PRAGMA busy_timeout=5000;')
        conn.executescript(SCHEMA_SQL)
        # Close any sessions left active from an abrupt shutdown so downtime is never counted.
        conn.execute('UPDATE ip_sessions SET active = 0 WHERE active = 1;')
        conn.commit()
        self._conn = conn

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.commit()
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def upsert_buckets(self, bucket_rows):
        """Merge a list of (bucket_ts, ip, family, proto, rx_delta, tx_delta, procs_set, ports_set)."""
        if not bucket_rows:
            return
        with self._lock:
            if self._conn is None:
                return
            cur = self._conn.cursor()
            for bucket_ts, ip, family, proto, rx_d, tx_d, procs, ports in bucket_rows:
                row = cur.execute(
                    'SELECT rx_bytes, tx_bytes, procs, ports FROM ip_buckets '
                    'WHERE bucket_ts = ? AND ip = ? AND proto = ?',
                    (int(bucket_ts), ip, proto),
                ).fetchone()
                if row is None:
                    procs_s = _merge_csv_tokens('', procs, limit=12, numeric=False)
                    ports_s = _merge_csv_tokens('', ports, limit=16, numeric=True)
                    cur.execute(
                        'INSERT INTO ip_buckets (bucket_ts, ip, family, proto, rx_bytes, tx_bytes, procs, ports) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (int(bucket_ts), ip, family, proto, int(rx_d), int(tx_d), procs_s, ports_s),
                    )
                else:
                    procs_s = _merge_csv_tokens(row['procs'], procs, limit=12, numeric=False)
                    ports_s = _merge_csv_tokens(row['ports'], ports, limit=16, numeric=True)
                    cur.execute(
                        'UPDATE ip_buckets SET rx_bytes = rx_bytes + ?, tx_bytes = tx_bytes + ?, '
                        'procs = ?, ports = ? WHERE bucket_ts = ? AND ip = ? AND proto = ?',
                        (int(rx_d), int(tx_d), procs_s, ports_s, int(bucket_ts), ip, proto),
                    )
            self._conn.commit()

    def start_session(self, ip, family, proto, start_ts, procs=(), ports=()):
        with self._lock:
            if self._conn is None:
                return None
            procs_s = _merge_csv_tokens('', procs, limit=12, numeric=False)
            ports_s = _merge_csv_tokens('', ports, limit=16, numeric=True)
            cur = self._conn.execute(
                'INSERT INTO ip_sessions (ip, family, proto, start_ts, end_ts, active, procs, ports) '
                'VALUES (?, ?, ?, ?, ?, 1, ?, ?)',
                (ip, family, proto, float(start_ts), float(start_ts), procs_s, ports_s),
            )
            self._conn.commit()
            return cur.lastrowid

    def update_sessions(self, updates):
        """Batch update sessions: list of (session_id, end_ts, active_int, procs_set, ports_set)."""
        if not updates:
            return
        with self._lock:
            if self._conn is None:
                return
            cur = self._conn.cursor()
            for sid, end_ts, active, procs, ports in updates:
                row = cur.execute('SELECT procs, ports FROM ip_sessions WHERE id = ?', (sid,)).fetchone()
                if row is None:
                    continue
                procs_s = _merge_csv_tokens(row['procs'], procs, limit=12, numeric=False)
                ports_s = _merge_csv_tokens(row['ports'], ports, limit=16, numeric=True)
                cur.execute(
                    'UPDATE ip_sessions SET end_ts = ?, active = ?, procs = ?, ports = ? WHERE id = ?',
                    (float(end_ts), int(active), procs_s, ports_s, int(sid)),
                )
            self._conn.commit()

    def prune_old(self, now=None):
        cutoff = (time.time() if now is None else float(now)) - self.retain_days * 86400.0
        bucket_cutoff = int(cutoff // BUCKET_S) * BUCKET_S
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute('DELETE FROM ip_buckets WHERE bucket_ts < ?', (bucket_cutoff,))
            self._conn.execute('DELETE FROM ip_sessions WHERE active = 0 AND end_ts < ?', (cutoff,))
            self._conn.commit()

    # -- IP info cache access -------------------------------------------------
    def get_ip_info(self, ip):
        with self._lock:
            if self._conn is None:
                return None
            row = self._conn.execute('SELECT * FROM ip_info WHERE ip = ?', (ip,)).fetchone()
            return dict(row) if row is not None else None

    def get_ip_infos(self, ips):
        if not ips:
            return {}
        ips_list = list(ips)
        result = {}
        with self._lock:
            if self._conn is None:
                return result
            # Chunk queries to stay well below SQLite's variable limit.
            for i in range(0, len(ips_list), 400):
                chunk = ips_list[i:i + 400]
                placeholders = ','.join('?' for _ in chunk)
                rows = self._conn.execute(
                    f'SELECT * FROM ip_info WHERE ip IN ({placeholders})', chunk,
                ).fetchall()
                for row in rows:
                    result[row['ip']] = dict(row)
        return result

    def upsert_ip_info(self, info_dict):
        if not info_dict or not info_dict.get('ip'):
            return
        with self._lock:
            if self._conn is None:
                return
            existing = self.get_ip_info(info_dict['ip']) or {}
            merged = dict(existing)
            for key, val in info_dict.items():
                if key in IP_INFO_COLUMNS and val is not None:
                    merged[key] = val
            if not merged.get('family'):
                _norm, fam = normalize_ip(info_dict['ip'])
                merged['family'] = fam or 'ipv4'
            cols = [c for c in IP_INFO_COLUMNS if c in merged]
            placeholders = ','.join('?' for _ in cols)
            updates = ','.join(f'{c} = excluded.{c}' for c in cols if c != 'ip')
            values = [merged[c] for c in cols]
            self._conn.execute(
                f'INSERT INTO ip_info ({",".join(cols)}) VALUES ({placeholders}) '
                f'ON CONFLICT(ip) DO UPDATE SET {updates}',
                values,
            )
            self._conn.commit()

    def upsert_proc_paths(self, name_to_path, now=None):
        """Remember known process basename -> full .exe path mappings for firewall rules."""
        if not name_to_path:
            return
        ts = time.time() if now is None else float(now)
        rows = []
        for name, exe in name_to_path.items():
            n = str(name or '').strip()
            p = str(exe or '').strip()
            if n and p:
                rows.append((n.lower(), p, ts))
        if not rows:
            return
        with self._lock:
            if self._conn is None:
                return
            self._conn.executemany(
                'INSERT INTO proc_paths (name, exe_path, updated_ts) VALUES (?, ?, ?) '
                'ON CONFLICT(name) DO UPDATE SET exe_path = excluded.exe_path, updated_ts = excluded.updated_ts',
                rows,
            )
            self._conn.commit()

    def get_proc_paths(self, names=None):
        """Return dict mapping lower_name -> full .exe path."""
        with self._lock:
            if self._conn is None:
                return {}
            if names is None:
                rows = self._conn.execute('SELECT name, exe_path FROM proc_paths').fetchall()
                return {r['name']: r['exe_path'] for r in rows}
            cleaned = sorted({str(n).strip().lower() for n in names if n})
            if not cleaned:
                return {}
            result = {}
            for i in range(0, len(cleaned), 400):
                chunk = cleaned[i:i + 400]
                placeholders = ','.join('?' for _ in chunk)
                rows = self._conn.execute(
                    f'SELECT name, exe_path FROM proc_paths WHERE name IN ({placeholders})',
                    chunk,
                ).fetchall()
                for r in rows:
                    result[r['name']] = r['exe_path']
            return result

    def clear_history(self):
        """Delete traffic buckets and closed sessions while keeping cached IP info."""
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute('DELETE FROM ip_buckets;')
            self._conn.execute('DELETE FROM ip_sessions WHERE active = 0;')
            self._conn.commit()

    # -- Period query ---------------------------------------------------------
    def query_period_raw(self, start_ts=None, end_ts=None, proto='all'):
        """Return (traffic_by_ip, sessions_by_ip) for the window [start_ts, end_ts]."""
        with self._lock:
            if self._conn is None:
                return {}, {}
            b_where = []
            b_params = []
            if start_ts is not None:
                b_where.append('bucket_ts >= ?')
                b_params.append(int(start_ts // BUCKET_S) * BUCKET_S)
            if end_ts is not None:
                b_where.append('bucket_ts <= ?')
                b_params.append(int(end_ts))
            if proto in ('tcp', 'udp'):
                b_where.append('proto = ?')
                b_params.append(proto)
            b_sql = 'SELECT ip, family, proto, rx_bytes, tx_bytes, procs, ports FROM ip_buckets'
            if b_where:
                b_sql += ' WHERE ' + ' AND '.join(b_where)
            b_rows = self._conn.execute(b_sql, b_params).fetchall()

            s_where = []
            s_params = []
            if start_ts is not None:
                s_where.append('end_ts >= ?')
                s_params.append(float(start_ts))
            if end_ts is not None:
                s_where.append('start_ts <= ?')
                s_params.append(float(end_ts))
            if proto in ('tcp', 'udp'):
                s_where.append('proto = ?')
                s_params.append(proto)
            s_sql = 'SELECT ip, family, proto, start_ts, end_ts, active, procs, ports FROM ip_sessions'
            if s_where:
                s_sql += ' WHERE ' + ' AND '.join(s_where)
            s_rows = self._conn.execute(s_sql, s_params).fetchall()

        traffic = {}
        for row in b_rows:
            ip = row['ip']
            item = traffic.get(ip)
            if item is None:
                item = {
                    'family': row['family'],
                    'rx_bytes': 0,
                    'tx_bytes': 0,
                    'protos': set(),
                    'procs': set(),
                    'ports': set(),
                }
                traffic[ip] = item
            item['rx_bytes'] += int(row['rx_bytes'])
            item['tx_bytes'] += int(row['tx_bytes'])
            item['protos'].add(row['proto'])
            if row['procs']:
                for p in row['procs'].split(','):
                    if p:
                        item['procs'].add(p)
            if row['ports']:
                for pt in row['ports'].split(','):
                    if pt:
                        item['ports'].add(pt)

        sessions = {}
        for row in s_rows:
            ip = row['ip']
            item = sessions.get(ip)
            if item is None:
                item = {
                    'family': row['family'],
                    'intervals': [],
                    'protos': set(),
                    'procs': set(),
                    'ports': set(),
                }
                sessions[ip] = item
            s0 = float(row['start_ts'])
            e0 = float(row['end_ts'])
            if start_ts is not None:
                s0 = max(s0, float(start_ts))
            if end_ts is not None:
                e0 = min(e0, float(end_ts))
            if e0 >= s0:
                item['intervals'].append((s0, e0))
            item['protos'].add(row['proto'])
            if row['procs']:
                for p in row['procs'].split(','):
                    if p:
                        item['procs'].add(p)
            if row['ports']:
                for pt in row['ports'].split(','):
                    if pt:
                        item['ports'].add(pt)

        return traffic, sessions


# -- Active TCP table reader (unprivileged, psutil) ---------------------------
def read_established_tcp(proc_name_fn=None):
    """Read current TCP ESTABLISHED connections (IPv4 & IPv6) without admin privileges.

    Returns dict: ip -> {'family', 'conn_count', 'ports': set[int], 'local_ports': set[int],
                         'procs': set[str], 'proc_paths': dict[str, str]}.
    """
    try:
        import psutil
    except ImportError:
        return {}

    try:
        from firewall_manager import resolve_pid_exe_path
    except Exception:
        resolve_pid_exe_path = None

    pid_cache = {}  # pid -> (name, exe_path)

    def _resolve(pid):
        if not pid:
            return 'System', ''
        if proc_name_fn is not None:
            return proc_name_fn(pid), ''
        if pid in pid_cache:
            return pid_cache[pid]
        exe = ''
        try:
            proc = psutil.Process(pid)
            name = proc.name()
            try:
                exe = proc.exe() or ''
            except Exception:
                exe = ''
        except Exception:
            name = f'PID {pid}'
        if not exe and resolve_pid_exe_path is not None:
            exe = resolve_pid_exe_path(pid)
        if exe:
            exe = os.path.normpath(exe)
        pid_cache[pid] = (name, exe)
        return name, exe

    result = {}
    try:
        conns = psutil.net_connections(kind='tcp')
    except Exception:
        return {}

    for conn in conns:
        if conn.status != 'ESTABLISHED' or not conn.raddr:
            continue
        r_ip_raw = getattr(conn.raddr, 'ip', None)
        r_port = getattr(conn.raddr, 'port', 0) or 0
        l_port = getattr(conn.laddr, 'port', 0) if conn.laddr else 0
        ip, family = normalize_ip(r_ip_raw)
        if not ip:
            continue
        entry = result.get(ip)
        if entry is None:
            entry = {
                'family': family,
                'conn_count': 0,
                'ports': set(),
                'local_ports': set(),
                'procs': set(),
                'proc_paths': {},
            }
            result[ip] = entry
        entry['conn_count'] += 1
        if r_port:
            entry['ports'].add(int(r_port))
        if l_port:
            entry['local_ports'].add(int(l_port))
        if conn.pid is not None:
            pname, pexe = _resolve(conn.pid)
            entry['procs'].add(pname)
            if pexe:
                entry['proc_paths'][pname] = pexe
    return result


# -- Background continuous monitor & recorder ---------------------------------
class IpConnectionsMonitor(threading.Thread):
    """Continuously tracks established TCP connections, ETW per-IP bytes (TCP + UDP),
    active session durations, and persists minute buckets & sessions to SQLite."""

    def __init__(self, store, poll_s=DEFAULT_POLL_S, flush_s=DEFAULT_FLUSH_S,
                 tcp_reader=read_established_tcp, etw_fetcher=fetch_net_etw,
                 on_new_ip=None, log=None, wall_clock=time.time, mono_clock=time.monotonic):
        super().__init__(daemon=True, name='IpConnectionsMonitor')
        self.store = store
        self.poll_s = max(0.5, float(poll_s))
        self.flush_s = max(2.0, float(flush_s))
        self.tcp_reader = tcp_reader
        self.etw_fetcher = etw_fetcher
        self.on_new_ip = on_new_ip
        self.log = log
        self.wall_clock = wall_clock
        self.mono_clock = mono_clock

        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._etw_available = False
        self._etw_boot_id = None
        self._prev_etw_totals = {}  # (ip, proto) -> (rx_total, tx_total)
        # Active sessions in memory: (ip, proto) -> {id, family, start_ts, end_ts, last_mono, procs, ports, dirty}
        self._active_sessions = {}
        # Pending bucket deltas not yet written to SQLite: (bucket_ts, ip, proto) -> [family, rx, tx, procs, ports]
        self._pending_buckets = {}
        # Live per-IP view for instant UI refresh: ip -> dict(...)
        self._live = {}
        self._known_proc_paths = {}  # lower_name -> exe_path
        self._pending_proc_paths = {}  # lower_name -> exe_path (to flush)
        self._seen_ips = set()
        self._last_flush_mono = self.mono_clock()
        self._last_prune_mono = self.mono_clock()
        self._logged_error = False

    @property
    def etw_available(self):
        with self._lock:
            return self._etw_available

    def stop(self):
        self._stop_evt.set()

    def run(self):
        try:
            self.store.prune_old(self.wall_clock())
        except Exception:
            pass
        while not self._stop_evt.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                if not self._logged_error and self.log:
                    self._logged_error = True
                    self.log(f'ip monitor error: {exc}')
            self._stop_evt.wait(self.poll_s)
        self._shutdown_flush()

    def poll_once(self):
        """Perform a single collection tick (also callable directly in tests)."""
        wall = self.wall_clock()
        mono = self.mono_clock()
        bucket_ts = int(wall // BUCKET_S) * BUCKET_S

        tcp_map = {}
        try:
            tcp_map = self.tcp_reader() or {}
        except Exception:
            tcp_map = {}

        etw_data = None
        try:
            etw_data = self.etw_fetcher() if self.etw_fetcher is not None else None
        except Exception:
            etw_data = None

        new_ips_to_notify = []
        session_starts = []  # list of (key, ip, family, proto, wall, procs, ports)
        session_updates = []  # list of (sid, end_ts, active_int, procs, ports)

        with self._lock:
            etw_ok = bool(etw_data and etw_data.get('ok'))
            self._etw_available = etw_ok
            etw_by_key = {}
            if etw_ok:
                boot_id = etw_data.get('boot_id', '')
                if boot_id != self._etw_boot_id:
                    self._etw_boot_id = boot_id
                    self._prev_etw_totals.clear()
                for entry in etw_data.get('entries', ()):
                    ip, fam = normalize_ip(entry.get('ip'))
                    proto = entry.get('proto')
                    if not ip or proto not in ('tcp', 'udp'):
                        continue
                    key = (ip, proto)
                    rx_tot = int(entry.get('rx_total', 0) or 0)
                    tx_tot = int(entry.get('tx_total', 0) or 0)
                    prev_rx, prev_tx = self._prev_etw_totals.get(key, (0, 0))
                    d_rx = rx_tot - prev_rx if rx_tot >= prev_rx else rx_tot
                    d_tx = tx_tot - prev_tx if tx_tot >= prev_tx else tx_tot
                    self._prev_etw_totals[key] = (rx_tot, tx_tot)
                    procs = set(entry.get('procs') or ())
                    ports = {int(p) for p in (entry.get('ports') or ()) if p}
                    rx_bps = float(entry.get('rx_bps', 0.0) or 0.0)
                    tx_bps = float(entry.get('tx_bps', 0.0) or 0.0)
                    last_ts = float(entry.get('last_ts', wall) or wall)
                    etw_by_key[key] = {
                        'ip': ip, 'family': fam, 'proto': proto,
                        'd_rx': d_rx, 'd_tx': d_tx,
                        'rx_bps': rx_bps, 'tx_bps': tx_bps,
                        'procs': procs, 'ports': ports, 'last_ts': last_ts,
                    }
                    if d_rx > 0 or d_tx > 0:
                        bkey = (bucket_ts, ip, proto)
                        b = self._pending_buckets.get(bkey)
                        if b is None:
                            self._pending_buckets[bkey] = [fam, d_rx, d_tx, set(procs), set(ports)]
                        else:
                            b[1] += d_rx
                            b[2] += d_tx
                            b[3].update(procs)
                            b[4].update(ports)

            # Determine active (ip, proto) keys on this tick.
            active_now = {}  # (ip, proto) -> {family, procs, ports, tcp_conns, rx_bps, tx_bps}
            for ip, tinfo in tcp_map.items():
                key = (ip, 'tcp')
                etw_item = etw_by_key.get(key)
                procs = set(tinfo.get('procs') or ())
                ports = set(tinfo.get('ports') or ())
                ppaths = dict(tinfo.get('proc_paths') or {})
                for pname, pexe in ppaths.items():
                    if pname and pexe:
                        low = pname.lower()
                        if self._known_proc_paths.get(low) != pexe:
                            self._known_proc_paths[low] = pexe
                            self._pending_proc_paths[low] = pexe
                rx_bps = 0.0
                tx_bps = 0.0
                if etw_item is not None:
                    procs.update(etw_item['procs'])
                    ports.update(etw_item['ports'])
                    rx_bps = etw_item['rx_bps']
                    tx_bps = etw_item['tx_bps']
                active_now[key] = {
                    'family': tinfo['family'],
                    'procs': procs,
                    'proc_paths': ppaths,
                    'ports': ports,
                    'local_ports': set(tinfo.get('local_ports') or ()),
                    'tcp_conns': int(tinfo.get('conn_count', 1)),
                    'rx_bps': rx_bps,
                    'tx_bps': tx_bps,
                }

            for key, etw_item in etw_by_key.items():
                ip, proto = key
                if key in active_now:
                    continue
                if proto == 'udp':
                    if (etw_item['d_rx'] > 0 or etw_item['d_tx'] > 0
                            or etw_item['rx_bps'] > 0 or etw_item['tx_bps'] > 0
                            or (wall - etw_item['last_ts']) <= UDP_ACTIVE_GRACE_S):
                        active_now[key] = {
                            'family': etw_item['family'],
                            'procs': set(etw_item['procs']),
                            'ports': set(etw_item['ports']),
                            'local_ports': set(),
                            'tcp_conns': 0,
                            'rx_bps': etw_item['rx_bps'],
                            'tx_bps': etw_item['tx_bps'],
                        }
                elif proto == 'tcp' and (etw_item['d_rx'] > 0 or etw_item['d_tx'] > 0):
                    # Short-lived TCP transfer captured by ETW between psutil polls.
                    active_now[key] = {
                        'family': etw_item['family'],
                        'procs': set(etw_item['procs']),
                        'ports': set(etw_item['ports']),
                        'local_ports': set(),
                        'tcp_conns': 0,
                        'rx_bps': etw_item['rx_bps'],
                        'tx_bps': etw_item['tx_bps'],
                    }

            # Update / open active sessions.
            for key, info in active_now.items():
                ip, proto = key
                sess = self._active_sessions.get(key)
                if sess is None:
                    sess = {
                        'id': None,
                        'family': info['family'],
                        'start_ts': wall,
                        'end_ts': wall,
                        'last_mono': mono,
                        'procs': set(info['procs']),
                        'ports': set(info['ports']),
                        'dirty': True,
                    }
                    self._active_sessions[key] = sess
                    session_starts.append((key, ip, info['family'], proto, wall, set(info['procs']), set(info['ports'])))
                else:
                    sess['end_ts'] = wall
                    sess['last_mono'] = mono
                    sess['procs'].update(info['procs'])
                    sess['ports'].update(info['ports'])
                    sess['dirty'] = True
                if ip not in self._seen_ips:
                    self._seen_ips.add(ip)
                    new_ips_to_notify.append((ip, info['family']))

            # Close sessions that disappeared past their grace period.
            to_close = []
            for key, sess in self._active_sessions.items():
                if key in active_now:
                    continue
                grace = TCP_GRACE_S if key[1] == 'tcp' else UDP_ACTIVE_GRACE_S
                if mono - sess['last_mono'] >= grace:
                    to_close.append(key)
            for key in to_close:
                sess = self._active_sessions.pop(key)
                if sess['id'] is not None:
                    session_updates.append((sess['id'], sess['end_ts'], 0, set(sess['procs']), set(sess['ports'])))

            # Rebuild live per-IP snapshot.
            live = {}
            for (ip, proto), info in active_now.items():
                sess = self._active_sessions.get((ip, proto))
                sess_s = max(0.0, wall - sess['start_ts']) if sess else 0.0
                item = live.get(ip)
                if item is None:
                    item = {
                        'ip': ip,
                        'family': info['family'],
                        'active': True,
                        'tcp_conns': info['tcp_conns'],
                        'protos': {proto},
                        'procs': set(info['procs']),
                        'proc_paths': dict(info.get('proc_paths') or {}),
                        'ports': set(info['ports']),
                        'local_ports': set(info['local_ports']),
                        'rx_bps': info['rx_bps'],
                        'tx_bps': info['tx_bps'],
                        'rx_bps_by_proto': {proto: info['rx_bps']},
                        'tx_bps_by_proto': {proto: info['tx_bps']},
                        'current_session_s': sess_s,
                    }
                    live[ip] = item
                else:
                    item['tcp_conns'] += info['tcp_conns']
                    item['protos'].add(proto)
                    item['procs'].update(info['procs'])
                    item['proc_paths'].update(info.get('proc_paths') or {})
                    item['ports'].update(info['ports'])
                    item['local_ports'].update(info['local_ports'])
                    item['rx_bps'] += info['rx_bps']
                    item['tx_bps'] += info['tx_bps']
                    item['rx_bps_by_proto'][proto] = info['rx_bps']
                    item['tx_bps_by_proto'][proto] = info['tx_bps']
                    item['current_session_s'] = max(item['current_session_s'], sess_s)
            self._live = live

            should_flush = (mono - self._last_flush_mono) >= self.flush_s
            should_prune = (mono - self._last_prune_mono) >= 3600.0

        # Persist session opens/closes immediately so session IDs exist.
        for key, ip, fam, proto, start_ts, procs, ports in session_starts:
            sid = self.store.start_session(ip, fam, proto, start_ts, procs, ports)
            with self._lock:
                sess = self._active_sessions.get(key)
                if sess is not None and sess['id'] is None:
                    sess['id'] = sid
        if session_updates:
            self.store.update_sessions(session_updates)

        if should_flush:
            self.flush()
        if should_prune:
            with self._lock:
                self._last_prune_mono = mono
            try:
                self.store.prune_old(wall)
            except Exception:
                pass

        if self.on_new_ip is not None:
            for ip, fam in new_ips_to_notify:
                try:
                    self.on_new_ip(ip, fam)
                except Exception:
                    pass

    def flush(self):
        """Flush pending minute buckets and active session end timestamps to SQLite."""
        mono = self.mono_clock()
        bucket_rows = []
        sess_updates = []
        proc_paths_to_save = {}
        with self._lock:
            self._last_flush_mono = mono
            for (b_ts, ip, proto), (fam, rx, tx, procs, ports) in self._pending_buckets.items():
                if rx > 0 or tx > 0:
                    bucket_rows.append((b_ts, ip, fam, proto, rx, tx, procs, ports))
            self._pending_buckets.clear()
            for sess in self._active_sessions.values():
                if sess['id'] is not None and sess['dirty']:
                    sess_updates.append((sess['id'], sess['end_ts'], 1, set(sess['procs']), set(sess['ports'])))
                    sess['dirty'] = False
            if self._pending_proc_paths:
                proc_paths_to_save = dict(self._pending_proc_paths)
                self._pending_proc_paths.clear()
        if bucket_rows:
            self.store.upsert_buckets(bucket_rows)
        if sess_updates:
            self.store.update_sessions(sess_updates)
        if proc_paths_to_save:
            try:
                self.store.upsert_proc_paths(proc_paths_to_save, now=self.wall_clock())
            except Exception:
                pass

    def _shutdown_flush(self):
        """Flush everything and mark all active sessions closed on clean exit."""
        self.flush()
        close_updates = []
        with self._lock:
            for sess in self._active_sessions.values():
                if sess['id'] is not None:
                    close_updates.append((sess['id'], sess['end_ts'], 0, set(sess['procs']), set(sess['ports'])))
            self._active_sessions.clear()
        if close_updates:
            try:
                self.store.update_sessions(close_updates)
            except Exception:
                pass

    def live_snapshot(self):
        with self._lock:
            return {
                ip: {
                    **item,
                    'protos': sorted(item['protos']),
                    'procs': sorted(item['procs'], key=str.lower),
                    'ports': sorted(item['ports']),
                    'local_ports': sorted(item['local_ports']),
                }
                for ip, item in self._live.items()
            }

    def query_report(self, start_ts=None, end_ts=None, live_only=False, family='all',
                     proto='all', scope='no_loopback', search='', sort_by='total_bytes',
                     descending=True, now=None):
        """Build the full structured IP report for a chosen time period and filters."""
        self.flush()
        wall = self.wall_clock() if now is None else float(now)
        eff_end = wall if end_ts is None else float(end_ts)

        traffic_map, sessions_map = self.store.query_period_raw(start_ts, eff_end, proto=proto)
        live_map = self.live_snapshot()

        if live_only:
            candidate_ips = set()
            for ip, linfo in live_map.items():
                if proto == 'all' or proto in linfo['protos']:
                    candidate_ips.add(ip)
        else:
            candidate_ips = set(traffic_map.keys()) | set(sessions_map.keys())
            if end_ts is None or eff_end >= wall - 5.0:
                for ip, linfo in live_map.items():
                    if proto == 'all' or proto in linfo['protos']:
                        candidate_ips.add(ip)

        infos = self.store.get_ip_infos(candidate_ips)
        stored_proc_paths = self.store.get_proc_paths()
        with self._lock:
            known_proc_paths = dict(stored_proc_paths)
            known_proc_paths.update(self._known_proc_paths)
        search_q = (search or '').strip().lower()

        rows = []
        total_rx = 0
        total_tx = 0
        total_live_rx = 0.0
        total_live_tx = 0.0
        active_count = 0
        v4_count = 0
        v6_count = 0

        for ip in candidate_ips:
            t = traffic_map.get(ip)
            s = sessions_map.get(ip)
            l = live_map.get(ip)
            info = infos.get(ip)

            ip_fam = (
                (l['family'] if l else None)
                or (t['family'] if t else None)
                or (s['family'] if s else None)
                or (info['family'] if info else None)
                or normalize_ip(ip)[1]
                or 'ipv4'
            )
            if family in ('ipv4', 'ipv6') and ip_fam != family:
                continue

            ip_scope, ip_scope_label = (
                (info['scope'], info['scope_label'])
                if info and info.get('scope')
                else classify_ip_scope(ip)
            )
            if scope == 'no_loopback' and ip_scope == 'loopback':
                continue
            elif scope == 'public' and ip_scope != 'public':
                continue
            elif scope == 'local' and ip_scope == 'public':
                continue

            rx_bytes = t['rx_bytes'] if t else 0
            tx_bytes = t['tx_bytes'] if t else 0
            tot_bytes = rx_bytes + tx_bytes

            intervals = list(s['intervals']) if s else []
            connected_s, merged = merge_intervals(intervals)
            session_count = len(merged)
            first_seen = merged[0][0] if merged else None
            last_seen = merged[-1][1] if merged else None

            is_active = bool(l and (proto == 'all' or proto in l['protos']))
            if is_active:
                if proto in ('tcp', 'udp'):
                    live_rx = l['rx_bps_by_proto'].get(proto, 0.0)
                    live_tx = l['tx_bps_by_proto'].get(proto, 0.0)
                else:
                    live_rx = l['rx_bps']
                    live_tx = l['tx_bps']
                tcp_conns = l['tcp_conns'] if proto != 'udp' else 0
                current_sess_s = l['current_session_s']
            else:
                live_rx = 0.0
                live_tx = 0.0
                tcp_conns = 0
                current_sess_s = 0.0

            protos = set()
            if t:
                protos.update(t['protos'])
            if s:
                protos.update(s['protos'])
            if is_active:
                protos.update(l['protos'])
            if proto in ('tcp', 'udp'):
                protos = {p for p in protos if p == proto}

            procs = set()
            ports = set()
            for src in (t, s):
                if src:
                    procs.update(src['procs'])
                    ports.update(str(p) for p in src['ports'])
            if is_active:
                procs.update(l['procs'])
                ports.update(str(p) for p in l['ports'])
            procs_sorted = sorted(procs, key=str.lower)
            ports_sorted = sorted(ports, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))
            row_proc_paths = {}
            live_pp = (l.get('proc_paths') if l else None) or {}
            for pname in procs_sorted:
                pexe = live_pp.get(pname) or known_proc_paths.get(pname.lower())
                if pexe:
                    row_proc_paths[pname] = pexe

            info_view = dict(info) if info else {
                'ip': ip, 'family': ip_fam, 'scope': ip_scope, 'scope_label': ip_scope_label,
                'status': 'local' if ip_scope != 'public' else 'pending',
            }
            origin_short = format_origin_short(info_view)
            eff_cc = (info_view.get('country_code') or info_view.get('rdap_country') or '').strip().upper()

            if search_q:
                haystack = ' '.join([
                    ip, origin_short,
                    info_view.get('ptr', ''),
                    info_view.get('org', ''),
                    info_view.get('isp', ''),
                    info_view.get('asn', ''),
                    info_view.get('country', ''),
                    info_view.get('region', ''),
                    info_view.get('city', ''),
                    info_view.get('domain', ''),
                    info_view.get('cidr', ''),
                    info_view.get('net_name', ''),
                    info_view.get('rir', ''),
                    ' '.join(procs_sorted),
                    ' '.join(ports_sorted),
                ]).lower()
                if search_q not in haystack:
                    continue

            total_rx += rx_bytes
            total_tx += tx_bytes
            total_live_rx += live_rx
            total_live_tx += live_tx
            if is_active:
                active_count += 1
            if ip_fam == 'ipv4':
                v4_count += 1
            else:
                v6_count += 1

            rows.append({
                'ip': ip,
                'family': ip_fam,
                'scope': ip_scope,
                'scope_label': ip_scope_label,
                'country_code': eff_cc,
                'active': is_active,
                'tcp_conns': tcp_conns,
                'protos': sorted(protos),
                'procs': procs_sorted,
                'proc_paths': row_proc_paths,
                'ports': ports_sorted,
                'local_ports': l['local_ports'] if is_active else [],
                'live_rx_bps': live_rx,
                'live_tx_bps': live_tx,
                'live_total_bps': live_rx + live_tx,
                'rx_bytes': rx_bytes,
                'tx_bytes': tx_bytes,
                'total_bytes': tot_bytes,
                'connected_s': connected_s,
                'current_session_s': current_sess_s,
                'session_count': session_count,
                'first_seen': first_seen,
                'last_seen': last_seen,
                'origin': origin_short,
                'info': info_view,
            })

        sort_keys = {
            'country': lambda r: ((r.get('country_code') or ('~' if r.get('scope') == 'public' else f"_{r.get('scope')}")).lower(), r['ip']),
            'ip': lambda r: r['ip'],
            'family': lambda r: (r['family'], r['ip']),
            'active': lambda r: (1 if r['active'] else 0, r['live_total_bps'], r['total_bytes']),
            'origin': lambda r: r['origin'].lower(),
            'procs': lambda r: ','.join(r['procs']).lower(),
            'ports': lambda r: ','.join(r['ports']),
            'asn': lambda r: (r.get('info') or {}).get('asn', '').lower(),
            'ptr': lambda r: (r.get('info') or {}).get('ptr', '').lower(),
            'live_rate': lambda r: (r['live_total_bps'], 1 if r['active'] else 0, r['total_bytes']),
            'rx_bytes': lambda r: (r['rx_bytes'], r['live_rx_bps']),
            'tx_bytes': lambda r: (r['tx_bytes'], r['live_tx_bps']),
            'total_bytes': lambda r: (r['total_bytes'], r['live_total_bps'], 1 if r['active'] else 0, r['connected_s']),
            'connected_s': lambda r: (r['connected_s'], 1 if r['active'] else 0, r['total_bytes']),
            'sessions': lambda r: (r['session_count'], r['connected_s']),
            'last_seen': lambda r: (r['last_seen'] or 0.0, 1 if r['active'] else 0),
        }
        key_fn = sort_keys.get(sort_by, sort_keys['total_bytes'])
        rows.sort(key=key_fn, reverse=bool(descending))

        return {
            'generated_ts': wall,
            'start_ts': start_ts,
            'end_ts': eff_end,
            'etw_available': self.etw_available,
            'summary': {
                'total_ips': len(rows),
                'active_ips': active_count,
                'ipv4_count': v4_count,
                'ipv6_count': v6_count,
                'rx_bytes': total_rx,
                'tx_bytes': total_tx,
                'total_bytes': total_rx + total_tx,
                'live_rx_bps': total_live_rx,
                'live_tx_bps': total_live_tx,
            },
            'rows': rows,
        }


# -- Export helpers (CSV & HTML) ----------------------------------------------
CSV_HEADERS = (
    'IP', 'Familia', 'Escopo', 'Estado', 'Protocolos', 'Conexoes_TCP_Ativas',
    'Processos', 'Portas_Remotas',
    'Taxa_Atual_Down_Bps', 'Taxa_Atual_Up_Bps',
    'Recebido_Bytes', 'Enviado_Bytes', 'Total_Bytes',
    'Recebido_Fmt', 'Enviado_Fmt', 'Total_Fmt',
    'Tempo_Conectado_Seg', 'Tempo_Conectado_Fmt', 'Sessoes',
    'Primeira_Conexao', 'Ultima_Conexao',
    'PTR_rDNS', 'Pais', 'Codigo_Pais', 'Continente', 'Estado_Regiao', 'Cidade', 'CEP',
    'Latitude', 'Longitude', 'Fuso_Horario',
    'ASN', 'Provedor_ISP', 'Organizacao', 'Dominio', 'Tipo_Conexao',
    'Bloco_CIDR', 'NetName', 'RIR', 'Abuse_Email',
    'RDAP_Pais', 'RDAP_Registrado', 'RDAP_Alterado', 'RDAP_Observacoes',
    'Risco_Reputacao', 'Score_Risco', 'Motivos_Risco',
)


def export_report_csv(path, report):
    """Export the IP report to UTF-8-BOM CSV (Excel friendly)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8-sig', newline='') as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_HEADERS)
        for row in report.get('rows', ()):
            info = row.get('info') or {}
            writer.writerow([
                row['ip'],
                row['family'].upper(),
                row.get('scope_label') or row.get('scope', ''),
                'Estabelecida' if row['active'] else 'Encerrada',
                '+'.join(p.upper() for p in row.get('protos', ())),
                row.get('tcp_conns', 0),
                ', '.join(row.get('procs', ())),
                ', '.join(row.get('ports', ())),
                round(row.get('live_rx_bps', 0.0), 1),
                round(row.get('live_tx_bps', 0.0), 1),
                row.get('rx_bytes', 0),
                row.get('tx_bytes', 0),
                row.get('total_bytes', 0),
                format_bytes(row.get('rx_bytes', 0)),
                format_bytes(row.get('tx_bytes', 0)),
                format_bytes(row.get('total_bytes', 0)),
                round(row.get('connected_s', 0.0), 1),
                format_duration(row.get('connected_s', 0.0)),
                row.get('session_count', 0),
                format_timestamp(row.get('first_seen')),
                format_timestamp(row.get('last_seen')),
                info.get('ptr', ''),
                info.get('country', ''),
                info.get('country_code', ''),
                info.get('continent', ''),
                info.get('region', ''),
                info.get('city', ''),
                info.get('postal', ''),
                '' if info.get('latitude') is None else info.get('latitude'),
                '' if info.get('longitude') is None else info.get('longitude'),
                info.get('timezone', ''),
                info.get('asn', ''),
                info.get('isp', ''),
                info.get('org', ''),
                info.get('domain', ''),
                info.get('conn_type', ''),
                info.get('cidr', ''),
                info.get('net_name', ''),
                info.get('rir', ''),
                info.get('abuse_email', ''),
                info.get('rdap_country', ''),
                info.get('rdap_registered', ''),
                info.get('rdap_changed', ''),
                info.get('rdap_remarks', ''),
                row.get('rep_label', '--'),
                row.get('rep_score', 0),
                ' | '.join(row.get('rep_reasons') or ()),
            ])
    return str(path)


def export_report_html(path, report, period_label='', rate_unit=DEFAULT_RATE_UNIT):
    """Export a self-contained dark-theme HTML report with full per-IP origin details."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    esc = html_lib.escape
    unit = normalize_rate_unit(rate_unit)
    s = report.get('summary') or {}
    period_str = period_label or (
        f"{format_timestamp(report.get('start_ts'))} até {format_timestamp(report.get('end_ts'))}"
        if report.get('start_ts')
        else f"Todo o histórico até {format_timestamp(report.get('end_ts'))}"
    )

    tr_blocks = []
    flag_uri_cache = {}
    try:
        from country_flags import flag_data_uri, resolve_flag_key
    except Exception:
        flag_data_uri = None
        resolve_flag_key = None

    for r in report.get('rows', ()):
        info = r.get('info') or {}
        flag_html = ''
        if flag_data_uri is not None and resolve_flag_key is not None:
            fkey, flbl = resolve_flag_key(r)
            uri = flag_uri_cache.get(fkey)
            if uri is None:
                uri = flag_data_uri(fkey)
                flag_uri_cache[fkey] = uri
            flag_html = (
                f'<img src="{uri}" width="18" height="12" alt="{esc(flbl)}" '
                f'style="vertical-align:-2px;margin-right:5px;border-radius:1px;">'
                f'<small style="color:#9aa0a6;margin-right:5px;">{esc(flbl)}</small>'
            )
        badge = '<span class="badge on">Ativa</span>' if r['active'] else '<span class="badge off">Histórico</span>'
        fam_badge = f'<span class="fam {esc(r["family"])}">{esc(r["family"].upper())}</span>'
        protos_str = ', '.join(p.upper() for p in r.get('protos', ())) or '--'
        coords = (
            f"{info.get('latitude'):.4f}, {info.get('longitude'):.4f}"
            if info.get('latitude') is not None and info.get('longitude') is not None
            else '--'
        )
        detail_pairs = [
            ('PTR / rDNS', info.get('ptr') or '--'),
            ('País / Continente', ' · '.join(x for x in (info.get('country'), info.get('country_code'), info.get('continent')) if x) or '--'),
            ('Estado / Cidade / CEP', ' · '.join(x for x in (info.get('region'), info.get('city'), info.get('postal')) if x) or '--'),
            ('Coordenadas / Fuso', f"{coords} · {info.get('timezone') or '--'}"),
            ('ASN / Organização', ' · '.join(x for x in (info.get('asn'), info.get('org')) if x) or '--'),
            ('Provedor (ISP) / Domínio', ' · '.join(x for x in (info.get('isp'), info.get('domain'), info.get('conn_type')) if x) or '--'),
            ('Bloco CIDR / NetName / RIR', ' · '.join(x for x in (info.get('cidr'), info.get('net_name'), info.get('rir')) if x) or '--'),
            ('Abuse / Registro RDAP', ' · '.join(x for x in (info.get('abuse_email'), info.get('rdap_registered'), info.get('rdap_changed')) if x) or '--'),
            ('Portas remotas', ', '.join(r.get('ports', ())) or '--'),
            ('1ª / Última conexão', f"{format_timestamp(r.get('first_seen'))} → {format_timestamp(r.get('last_seen'))}"),
        ]
        if row_rep_reasons := (r.get('rep_reasons') or ()):
            detail_pairs.append((
                'Reputação / Risco',
                f"{r.get('rep_label', '--')} ({r.get('rep_score', 0)}/100) · {' | '.join(row_rep_reasons)}",
            ))
        if info.get('rdap_remarks'):
            detail_pairs.append(('Observações RDAP', info.get('rdap_remarks')))
        detail_html = ''.join(
            f'<div><strong>{esc(k)}:</strong> {esc(str(v))}</div>' for k, v in detail_pairs
        )
        tr_blocks.append(f"""
        <tr>
          <td>{flag_html}<code>{esc(r['ip'])}</code><br>{fam_badge} <small>{esc(protos_str)}</small></td>
          <td>{badge}</td>
          <td>{esc(r.get('origin', ''))}<details><summary>Detalhes completos</summary><div class="det">{detail_html}</div></details></td>
          <td>{esc(', '.join(r.get('procs', ())) or '--')}</td>
          <td class="num">↓ {esc(format_rate_bps(r.get('live_rx_bps'), unit=unit))}<br>↑ {esc(format_rate_bps(r.get('live_tx_bps'), unit=unit))}</td>
          <td class="num">↓ {esc(format_bytes(r.get('rx_bytes')))}<br>↑ {esc(format_bytes(r.get('tx_bytes')))}</td>
          <td class="num"><strong>{esc(format_bytes(r.get('total_bytes')))}</strong></td>
          <td class="num">{esc(format_duration(r.get('connected_s')))}<br><small>{r.get('session_count', 0)} sessão(ões)</small></td>
        </tr>""")

    doc = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<title>SysMonitor · Relatório de Conexões e IPs</title>
<style>
  body {{ background:#15171a; color:#e6e6e6; font-family:'Segoe UI',sans-serif; margin:20px; }}
  h1 {{ margin:0 0 6px 0; font-size:20px; }}
  .sub {{ color:#9aa0a6; font-size:13px; margin-bottom:16px; }}
  .kpis {{ display:flex; flex-wrap:wrap; gap:10px; margin-bottom:16px; }}
  .kpi {{ background:#1e2126; border:1px solid #2c3038; border-radius:6px; padding:10px 14px; min-width:140px; }}
  .kpi .lbl {{ color:#8a8f96; font-size:11px; text-transform:uppercase; }}
  .kpi .val {{ font-size:16px; font-weight:600; margin-top:2px; }}
  table {{ width:100%; border-collapse:collapse; background:#1e2126; font-size:12.5px; }}
  th, td {{ border-bottom:1px solid #2c3038; padding:8px 10px; text-align:left; vertical-align:top; }}
  th {{ background:#22262c; color:#b8c0cc; position:sticky; top:0; }}
  tr:hover {{ background:#242931; }}
  .num {{ text-align:right; white-space:nowrap; }}
  .badge {{ padding:2px 7px; border-radius:10px; font-size:11px; font-weight:600; }}
  .badge.on {{ background:#1d4a2d; color:#6ee7a0; }}
  .badge.off {{ background:#2c3038; color:#9aa0a6; }}
  .fam {{ padding:1px 5px; border-radius:4px; font-size:10px; font-weight:600; }}
  .fam.ipv4 {{ background:#1e3a5f; color:#7fb8ff; }}
  .fam.ipv6 {{ background:#3b2654; color:#cfa8ff; }}
  details {{ margin-top:4px; color:#b8c0cc; font-size:11.5px; }}
  summary {{ cursor:pointer; color:#5fb0ff; }}
  .det {{ margin-top:6px; padding:6px 8px; background:#15171a; border-radius:4px; line-height:1.5; }}
  code {{ font-family:Consolas,monospace; font-size:12px; }}
</style>
</head>
<body>
  <h1>SysMonitor · Relatório de Conexões e IPs</h1>
  <div class="sub">Período: {esc(period_str)} · Gerado em {esc(format_timestamp(report.get('generated_ts')))}</div>
  <div class="kpis">
    <div class="kpi"><div class="lbl">IPs no relatório</div><div class="val">{s.get('total_ips', 0)} ({s.get('active_ips', 0)} ativos)</div></div>
    <div class="kpi"><div class="lbl">IPv4 / IPv6</div><div class="val">{s.get('ipv4_count', 0)} / {s.get('ipv6_count', 0)}</div></div>
    <div class="kpi"><div class="lbl">↓ Recebido no período</div><div class="val">{esc(format_bytes(s.get('rx_bytes', 0)))}</div></div>
    <div class="kpi"><div class="lbl">↑ Enviado no período</div><div class="val">{esc(format_bytes(s.get('tx_bytes', 0)))}</div></div>
    <div class="kpi"><div class="lbl">Total transferido</div><div class="val">{esc(format_bytes(s.get('total_bytes', 0)))}</div></div>
  </div>
  <table>
    <thead>
      <tr>
        <th>IP / Proto</th><th>Estado</th><th>Origem e Detalhes</th><th>Processos</th>
        <th class="num">Taxa agora ({esc(unit)})</th><th class="num">↓ / ↑ Período</th>
        <th class="num">Total</th><th class="num">Tempo conectado</th>
      </tr>
    </thead>
    <tbody>
      {''.join(tr_blocks) or '<tr><td colspan="8">Nenhum IP encontrado para os filtros selecionados.</td></tr>'}
    </tbody>
  </table>
</body>
</html>
"""
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(doc)
    return str(path)
