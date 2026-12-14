"""SysMonitor · Conexões e IPs window.

Displays live established connections (IPv4 & IPv6, TCP & UDP/QUIC) and historical
per-IP traffic & connection duration over preset or custom user-defined time periods,
with country flags, configurable table columns, Windows Firewall IP/process blocking
(enable/disable/remove), rich origin details (rDNS, GeoIP, ASN/ISP, RDAP), and CSV/HTML export.
"""
import configparser
from datetime import datetime
import os
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser

from country_flags import FlagImageCache, resolve_flag_key
from disk_etw import launch_etw_helper
from firewall_manager import (
    FirewallManager,
    assess_target_risk,
    find_running_exe_by_name,
    index_rules_for_ui,
    row_firewall_status,
)
from ip_reputation import (
    IpReputationChecker,
    build_lookup_urls,
)
from ip_history import (
    DEFAULT_RATE_UNIT,
    RATE_UNITS,
    classify_ip_scope,
    export_report_csv,
    export_report_html,
    format_bytes,
    format_duration,
    format_origin_short,
    format_rate_bps,
    format_timestamp,
    normalize_rate_unit,
    parse_period_input,
    recompute_report_summary,
)
from net_etw import normalize_ip
from ping_config import save_settings
from traffic_history_ui import BG, FG, bring_window_to_front, centered_geometry, pointer_work_area
from ui_scale import clamp_details_scale, scaled_pt, scaled_px

REFRESH_MS = 2000
CARD_BG = '#1e2126'
CARD_BORDER = '#2c3038'
BTN_BG = '#2b3038'
BTN_ACTIVE = '#3a424d'
ACTIVE_BG = '#2a4a6b'
DANGER_BG = '#69262b'
DANGER_ACTIVE = '#853238'
WARN_BTN_BG = '#5e421b'
OK_BTN_BG = '#1f5134'
ENTRY_BG = '#15181d'
DIM_FG = '#8a8f96'
OK_FG = '#6ee7a0'
WARN_FG = '#ff9d5f'
ERR_FG = '#ff6b6b'
DOWN_FG = '#5fb0ff'
UP_FG = '#ff9d5f'
HEADER_BG = '#22262c'
ROW_ALT_BG = '#191c21'
BLOCKED_EVEN_BG = '#331c20'
BLOCKED_ODD_BG = '#2b161a'
DISABLED_EVEN_BG = '#2e271a'
DISABLED_ODD_BG = '#272116'
SUSP_HIGH_EVEN_BG = '#3a2018'
SUSP_HIGH_ODD_BG = '#321b14'
SUSP_WARN_EVEN_BG = '#302917'
SUSP_WARN_ODD_BG = '#292313'
SELECT_BG = '#284566'
SASH_BG = '#2f3540'

CONFIG_SECTION = 'ip_report'
CONFIG_COLUMNS_KEY = 'columns'
CONFIG_RATE_UNIT_KEY = 'rate_unit'
CONFIG_COLUMN_WIDTHS_KEY = 'column_widths'
CONFIG_DETAILS_HEIGHT_KEY = 'details_height'
CONFIG_DETAIL_RATIOS_KEY = 'detail_ratios'

MIN_COLUMN_WIDTH = 32
MAX_COLUMN_WIDTH = 1600
MIN_DETAILS_HEIGHT = 72
MAX_DETAILS_HEIGHT = 560
DEFAULT_DETAILS_HEIGHT = 185
DEFAULT_DETAIL_RATIOS = (1.0 / 3.0, 2.0 / 3.0)
MIN_DETAIL_SECTION_RATIO = 0.12

# (key, label, duration_seconds_or_None, live_only_default)
PERIOD_PRESETS = (
    ('live', 'Agora', 3600, True),
    ('15m', '15 min', 900, False),
    ('1h', '1 h', 3600, False),
    ('4h', '4 h', 14400, False),
    ('24h', '24 h', 86400, False),
    ('7d', '7 dias', 7 * 86400, False),
    ('30d', '30 dias', 30 * 86400, False),
    ('all', 'Tudo', None, False),
)

STATE_FILTERS = (
    ('all', 'Todos'),
    ('active', 'Ativas agora'),
    ('history', 'Só histórico'),
    ('blocked', 'Bloqueados (Firewall)'),
    ('suspicious', 'Suspeitos / Reputação'),
)
FAMILY_FILTERS = (('all', 'v4 + v6'), ('ipv4', 'Só IPv4'), ('ipv6', 'Só IPv6'))
PROTO_FILTERS = (('all', 'TCP + UDP'), ('tcp', 'Só TCP'), ('udp', 'Só UDP/QUIC'))
SCOPE_FILTERS = (
    ('no_loopback', 'Sem loopback'),
    ('public', 'Só públicos'),
    ('local', 'Só locais/LAN'),
    ('all', 'Todos (c/ loopback)'),
)

# Column #0 is the special tree column (displays the colored country flag PhotoImage + code).
COUNTRY_COL = ('country', 'País', 'country', 66, 'w', True)

# Data columns: (column_id, heading_text, sort_key, width_px, anchor, default_visible)
DATA_COLUMNS = (
    ('ip', 'IP', 'ip', 150, 'w', True),
    ('firewall', 'Firewall', 'firewall', 78, 'center', True),
    ('risk', 'Risco', 'risk', 92, 'center', True),
    ('family', 'Fam', 'family', 46, 'center', True),
    ('proto', 'Proto', 'active', 64, 'center', True),
    ('state', 'Estado', 'active', 88, 'w', True),
    ('origin', 'Origem (Organização · Local)', 'origin', 225, 'w', True),
    ('procs', 'Processos', 'procs', 130, 'w', True),
    ('ports', 'Portas', 'ports', 84, 'w', False),
    ('asn', 'ASN', 'asn', 74, 'w', False),
    ('ptr', 'PTR / rDNS', 'ptr', 165, 'w', False),
    ('live', 'Agora ↓ / ↑', 'live_rate', 136, 'e', True),
    ('rx', '↓ Período', 'rx_bytes', 80, 'e', True),
    ('tx', '↑ Período', 'tx_bytes', 80, 'e', True),
    ('total', 'Total', 'total_bytes', 82, 'e', True),
    ('duration', 'Conectado', 'connected_s', 100, 'e', True),
    ('last_seen', 'Última vez', 'last_seen', 125, 'e', False),
)

ALL_COLUMNS = (COUNTRY_COL,) + DATA_COLUMNS
ALL_COLUMN_IDS = tuple(c[0] for c in ALL_COLUMNS)
DATA_COLUMN_IDS = tuple(c[0] for c in DATA_COLUMNS)
DEFAULT_VISIBLE_COLUMNS = tuple(c[0] for c in ALL_COLUMNS if c[5])
DEFAULT_COLUMN_WIDTHS = {c[0]: c[3] for c in ALL_COLUMNS}

# Backward-compatible alias for any callers importing TABLE_COLUMNS
TABLE_COLUMNS = tuple((c[0], c[1], c[2], c[3], c[4]) for c in DATA_COLUMNS)


# -- Pure helpers (column preferences, bounds, details) -----------------------
def validate_visible_columns(columns):
    """Validate and order a collection of column IDs; requires at least one valid column."""
    if isinstance(columns, str):
        raw = [tok.strip().lower() for tok in columns.split(',') if tok.strip()]
    elif isinstance(columns, (list, tuple, set)):
        raw = [str(tok).strip().lower() for tok in columns if str(tok).strip()]
    else:
        raw = []
    wanted = set(raw)
    ordered = tuple(cid for cid in ALL_COLUMN_IDS if cid in wanted)
    if not ordered:
        return DEFAULT_VISIBLE_COLUMNS
    return ordered


def load_ip_report_columns(cfg):
    """Load persisted visible column IDs from [ip_report] columns, falling back cleanly."""
    if not isinstance(cfg, configparser.ConfigParser) or not cfg.has_section(CONFIG_SECTION):
        return DEFAULT_VISIBLE_COLUMNS
    raw = cfg[CONFIG_SECTION].get(CONFIG_COLUMNS_KEY, '')
    if not raw or not raw.strip():
        return DEFAULT_VISIBLE_COLUMNS
    return validate_visible_columns(raw)


def save_ip_report_columns(path, cfg, columns):
    """Atomically persist [ip_report] columns to config.ini and update shared ConfigParser."""
    ordered = validate_visible_columns(columns)
    val = ','.join(ordered)
    if path is not None:
        save_settings(path, CONFIG_SECTION, {CONFIG_COLUMNS_KEY: val})
    if isinstance(cfg, configparser.ConfigParser):
        if not cfg.has_section(CONFIG_SECTION):
            cfg.add_section(CONFIG_SECTION)
        cfg[CONFIG_SECTION][CONFIG_COLUMNS_KEY] = val
    return ordered


def load_ip_report_rate_unit(cfg):
    """Load persisted live speed unit ('B/s' or 'bps') from [ip_report] rate_unit."""
    if not isinstance(cfg, configparser.ConfigParser) or not cfg.has_section(CONFIG_SECTION):
        return DEFAULT_RATE_UNIT
    return normalize_rate_unit(cfg[CONFIG_SECTION].get(CONFIG_RATE_UNIT_KEY, DEFAULT_RATE_UNIT))


def save_ip_report_rate_unit(path, cfg, unit):
    """Atomically persist [ip_report] rate_unit ('B/s' or 'bps') to config.ini."""
    norm = normalize_rate_unit(unit)
    if path is not None:
        save_settings(path, CONFIG_SECTION, {CONFIG_RATE_UNIT_KEY: norm})
    if isinstance(cfg, configparser.ConfigParser):
        if not cfg.has_section(CONFIG_SECTION):
            cfg.add_section(CONFIG_SECTION)
        cfg[CONFIG_SECTION][CONFIG_RATE_UNIT_KEY] = norm
    return norm


def parse_column_widths(raw):
    """Parse 'col:px,col2:px' or a dict into a validated {col_id: base_width_px} mapping."""
    out = {}
    if isinstance(raw, dict):
        items = raw.items()
    elif isinstance(raw, str) and raw.strip():
        pairs = []
        for token in raw.split(','):
            if ':' in token:
                k, v = token.split(':', 1)
                pairs.append((k, v))
        items = pairs
    else:
        return out
    for k, v in items:
        cid = str(k).strip().lower()
        if cid not in DEFAULT_COLUMN_WIDTHS:
            continue
        try:
            px = int(round(float(v)))
        except (TypeError, ValueError):
            continue
        out[cid] = max(MIN_COLUMN_WIDTH, min(MAX_COLUMN_WIDTH, px))
    return out


def format_column_widths(widths):
    valid = parse_column_widths(widths)
    return ','.join(f'{cid}:{valid[cid]}' for cid in ALL_COLUMN_IDS if cid in valid)


def load_ip_report_column_widths(cfg):
    if not isinstance(cfg, configparser.ConfigParser) or not cfg.has_section(CONFIG_SECTION):
        return {}
    return parse_column_widths(cfg[CONFIG_SECTION].get(CONFIG_COLUMN_WIDTHS_KEY, ''))


def save_ip_report_column_widths(path, cfg, widths):
    valid = parse_column_widths(widths)
    serialized = format_column_widths(valid)
    if path is not None:
        save_settings(path, CONFIG_SECTION, {CONFIG_COLUMN_WIDTHS_KEY: serialized})
    if isinstance(cfg, configparser.ConfigParser):
        if not cfg.has_section(CONFIG_SECTION):
            cfg.add_section(CONFIG_SECTION)
        cfg[CONFIG_SECTION][CONFIG_COLUMN_WIDTHS_KEY] = serialized
    return valid


def validate_details_height(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        px = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(MIN_DETAILS_HEIGHT, min(MAX_DETAILS_HEIGHT, px))


def load_ip_report_details_height(cfg):
    if not isinstance(cfg, configparser.ConfigParser) or not cfg.has_section(CONFIG_SECTION):
        return None
    return validate_details_height(cfg[CONFIG_SECTION].get(CONFIG_DETAILS_HEIGHT_KEY, ''))


def save_ip_report_details_height(path, cfg, height):
    norm = validate_details_height(height)
    serialized = '' if norm is None else str(norm)
    if path is not None:
        save_settings(path, CONFIG_SECTION, {CONFIG_DETAILS_HEIGHT_KEY: serialized})
    if isinstance(cfg, configparser.ConfigParser):
        if not cfg.has_section(CONFIG_SECTION):
            cfg.add_section(CONFIG_SECTION)
        cfg[CONFIG_SECTION][CONFIG_DETAILS_HEIGHT_KEY] = serialized
    return norm


def validate_detail_ratios(value):
    """Validate 2 horizontal sash ratios (r1, r2) dividing the 3 detail sections."""
    parts = None
    if isinstance(value, str) and ',' in value:
        raw_parts = [p.strip() for p in value.split(',') if p.strip()]
        if len(raw_parts) == 2:
            parts = raw_parts
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        parts = value
    if parts is None:
        return DEFAULT_DETAIL_RATIOS
    try:
        r1 = float(parts[0])
        r2 = float(parts[1])
    except (TypeError, ValueError):
        return DEFAULT_DETAIL_RATIOS
    if not (0.0 < r1 < 1.0 and 0.0 < r2 < 1.0):
        return DEFAULT_DETAIL_RATIOS
    m = MIN_DETAIL_SECTION_RATIO
    r1 = max(m, min(1.0 - 2.0 * m, r1))
    r2 = max(r1 + m, min(1.0 - m, r2))
    return (round(r1, 4), round(r2, 4))


def load_ip_report_detail_ratios(cfg):
    if not isinstance(cfg, configparser.ConfigParser) or not cfg.has_section(CONFIG_SECTION):
        return DEFAULT_DETAIL_RATIOS
    raw = cfg[CONFIG_SECTION].get(CONFIG_DETAIL_RATIOS_KEY, '')
    if not raw or not raw.strip():
        return DEFAULT_DETAIL_RATIOS
    return validate_detail_ratios(raw)


def save_ip_report_detail_ratios(path, cfg, ratios):
    norm = validate_detail_ratios(ratios)
    serialized = f'{norm[0]:.4f},{norm[1]:.4f}'
    if path is not None:
        save_settings(path, CONFIG_SECTION, {CONFIG_DETAIL_RATIOS_KEY: serialized})
    if isinstance(cfg, configparser.ConfigParser):
        if not cfg.has_section(CONFIG_SECTION):
            cfg.add_section(CONFIG_SECTION)
        cfg[CONFIG_SECTION][CONFIG_DETAIL_RATIOS_KEY] = serialized
    return norm


def compute_window_bounds(preset_key, custom_start=None, custom_end=None, now=None):
    """Return (start_ts, end_ts, live_only, period_label) for the selected preset or custom window."""
    wall = time.time() if now is None else float(now)
    if preset_key == 'custom':
        label = f"{format_timestamp(custom_start)} até {format_timestamp(custom_end or wall)}"
        return custom_start, custom_end, False, label
    for key, label, seconds, live_only in PERIOD_PRESETS:
        if key == preset_key:
            if seconds is None:
                return None, None, live_only, 'Todo o histórico'
            if live_only:
                return wall - seconds, None, True, 'Conexões ativas agora (tráfego na última 1 h)'
            return wall - seconds, None, False, f'Últimos {label}'
    return wall - 3600, None, False, 'Última 1 h'


def format_detail_sections(row, rate_unit=DEFAULT_RATE_UNIT):
    """Build pure structured detail pairs (left_col, mid_col, right_col, remarks, sources) for a row."""
    unit = normalize_rate_unit(rate_unit)
    info = row.get('info') or {}
    lat = info.get('latitude')
    lon = info.get('longitude')
    coords = f'{lat:.4f}, {lon:.4f}' if lat is not None and lon is not None else '--'

    country_parts = [p for p in (info.get('country'), info.get('country_code'), info.get('continent')) if p]
    place_parts = [p for p in (info.get('city'), info.get('region'), info.get('postal')) if p]

    left = (
        ('PTR / rDNS', info.get('ptr') or '--'),
        ('Escopo', row.get('scope_label') or info.get('scope_label') or '--'),
        ('País / Continente', ' · '.join(country_parts) or '--'),
        ('Cidade / Estado / CEP', ' · '.join(place_parts) or '--'),
        ('Coordenadas / Fuso', f"{coords} · {info.get('timezone') or '--'}"),
    )

    rep_label = row.get('rep_label') or '--'
    rep_score = int(row.get('rep_score') or 0)
    rep_reasons = row.get('rep_reasons') or ()
    if rep_reasons:
        rep_txt = f"{rep_label} ({rep_score}/100) · {' | '.join(rep_reasons)}"
    elif rep_label != '--':
        rep_txt = rep_label
    else:
        rep_txt = '--'

    mid = (
        ('ASN', info.get('asn') or '--'),
        ('Organização', info.get('org') or '--'),
        ('Provedor (ISP)', info.get('isp') or '--'),
        ('Domínio / Tipo', ' · '.join(p for p in (info.get('domain'), info.get('conn_type')) if p) or '--'),
        ('CIDR / NetName / RIR', ' · '.join(p for p in (info.get('cidr'), info.get('net_name'), info.get('rir')) if p) or '--'),
        ('Abuse / Registro', ' · '.join(p for p in (info.get('abuse_email'), info.get('rdap_registered'), info.get('rdap_changed')) if p) or '--'),
        ('Reputação / Risco', rep_txt),
    )

    protos = ', '.join(p.upper() for p in row.get('protos', ())) or '--'
    procs = ', '.join(row.get('procs', ())) or '--'
    ports = ', '.join(row.get('ports', ())[:12]) or '--'
    lports = ', '.join(str(p) for p in row.get('local_ports', ())[:8]) or '--'
    dur_str = f"{format_duration(row.get('connected_s'))} ({row.get('session_count', 0)} sessão(ões))"
    if row.get('active') and row.get('current_session_s', 0) > 0:
        dur_str += f" · atual {format_duration(row.get('current_session_s'))}"

    right = (
        ('Protocolos / Conexões', f"{protos} · {row.get('tcp_conns', 0)} TCP ativa(s)"),
        ('Processos', procs),
        ('Portas remotas / locais', f"Rem: {ports} | Loc: {lports}"),
        ('Taxa agora', f"↓ {format_rate_bps(row.get('live_rx_bps'), unit=unit)}  ↑ {format_rate_bps(row.get('live_tx_bps'), unit=unit)}"),
        ('Dados no período', f"↓ {format_bytes(row.get('rx_bytes'))}  ↑ {format_bytes(row.get('tx_bytes'))}  (Total {format_bytes(row.get('total_bytes'))})"),
        ('Duração / Janela', f"{dur_str} | {format_timestamp(row.get('first_seen'))} → {format_timestamp(row.get('last_seen'))}"),
    )
    remarks = info.get('rdap_remarks') or ''
    sources = info.get('sources') or info.get('status') or '--'
    return left, mid, right, remarks, sources


def _flat_btn(parent, text, command, font_pt=8, bg=BTN_BG, active_bg=BTN_ACTIVE):
    return tk.Button(
        parent, text=text, command=command,
        fg=FG, bg=bg, activebackground=active_bg, activeforeground=FG,
        relief='flat', bd=0, padx=7, pady=2, font=('Segoe UI', font_pt), cursor='hand2',
    )


class IpReportWindow:
    """Toplevel window showing live & historical per-IP connections, flags, columns, and Firewall controls."""

    title = 'SysMonitor · Conexões e IPs'

    def __init__(self, master, monitor, enricher=None, work_area=None, scale_fn=None,
                 enable_etw=None, clock=time.time, firewall=None, config=None, config_path=None,
                 reputation=None):
        self.master = master
        self.monitor = monitor
        self.enricher = enricher
        self.work_area = work_area or pointer_work_area
        self.scale_fn = scale_fn or (lambda: 100)
        self.enable_etw = enable_etw or launch_etw_helper
        self.clock = clock
        self.firewall = firewall if firewall is not None else FirewallManager()
        self.reputation = reputation if reputation is not None else IpReputationChecker(cache_path=None)
        self.config = config
        self.config_path = config_path

        self.window = None
        self._after_id = None
        self._raise_after_id = None
        self._scale = 100

        # Filter / view state
        self._preset = 'live'
        self._custom_start = None
        self._custom_end = None
        self._state_filter = 'active'
        self._family_filter = 'all'
        self._proto_filter = 'all'
        self._scope_filter = 'no_loopback'
        self._search_text = ''
        self._sort_by = 'total_bytes'
        self._sort_desc = True
        self._visible_columns = list(load_ip_report_columns(config))
        self._rate_unit = load_ip_report_rate_unit(config)
        self._column_widths = dict(load_ip_report_column_widths(config))
        self._details_height = load_ip_report_details_height(config)
        self._detail_ratios = load_ip_report_detail_ratios(config)
        self._selected_ip = None
        self._rows_by_ip = {}
        self._last_report = None
        self._last_period_label = ''
        self._fw_busy = False
        self._fw_status_msg = ''
        self._fw_lock = threading.Lock()
        self._fw_pending_refresh = False
        self._fw_pending_result = None  # (res_dict, on_done_cb)
        self._fw_poll_after_id = None
        self._fw_by_ip = {}
        self._fw_by_app_path = {}
        self._fw_by_app_name = {}
        self._fw_dialog = None
        self._fw_dialog_tree = None
        self._susp_dialog = None
        self._susp_dialog_tree = None
        self._susp_status_lbl = None
        self._susp_rows_by_ip = {}
        self._rep_poll_after_id = None
        self._rep_was_refreshing = False

        # Widget references
        self._flag_cache = None
        self._preset_btns = {}
        self._unit_btns = {}
        self._v_paned = None
        self._h_paned = None
        self._v_sash_applied = False
        self._h_sash_applied = False
        self._tree = None
        self._summary_lbl = None
        self._etw_lbl = None
        self._etw_btn = None
        self._pause_btn = None
        self._fw_mgr_btn = None
        self._susp_btn = None
        self._cols_btn = None
        self._cols_menu = None
        self._col_vars = {}
        self._from_var = None
        self._to_var = None
        self._period_err_lbl = None
        self._search_var = None
        self._state_var = None
        self._family_var = None
        self._proto_var = None
        self._scope_var = None
        self._detail_flag_lbl = None
        self._detail_title = None
        self._detail_cols = ()
        self._detail_remarks = None
        self._detail_btns = ()
        self._btn_fw_ip = None
        self._btn_fw_proc = None
        self._row_menu = None

    def _cur_scale(self):
        try:
            return clamp_details_scale(self.scale_fn())
        except Exception:
            return 100

    def apply_scale(self):
        if self.window is None or not self.window.winfo_exists():
            return
        new_scale = self._cur_scale()
        if new_scale == self._scale:
            return
        self.close()
        self.show()

    def show(self):
        if self.window is not None and self.window.winfo_exists():
            self._lift()
            self._refresh_now()
            self._refresh_firewall_async()
            self._maybe_refresh_reputation_async()
            return
        self._scale = self._cur_scale()
        self._build_window()
        self._lift()
        self._sync_fw_indexes()
        self._refresh_now()
        self._refresh_firewall_async()
        self._maybe_refresh_reputation_async()
        self._schedule_refresh()

    def _lift(self):
        if self.window is None or not self.window.winfo_exists():
            return
        bring_window_to_front(self.window)
        if self._raise_after_id is not None:
            try:
                self.window.after_cancel(self._raise_after_id)
            except tk.TclError:
                pass
        self._raise_after_id = self.window.after_idle(self._deferred_lift)

    def _deferred_lift(self):
        self._raise_after_id = None
        if self.window is not None and self.window.winfo_exists():
            bring_window_to_front(self.window)

    def close(self):
        self._close_fw_dialog()
        self._close_suspicious_dialog()
        if self.window is not None:
            for attr in ('_after_id', '_raise_after_id', '_fw_poll_after_id', '_rep_poll_after_id'):
                aid = getattr(self, attr, None)
                if aid is not None:
                    try:
                        self.window.after_cancel(aid)
                    except tk.TclError:
                        pass
                    setattr(self, attr, None)
            try:
                if self.window.winfo_exists():
                    self.window.destroy()
            except tk.TclError:
                pass
        self.window = None
        self._tree = None
        self._v_paned = None
        self._h_paned = None
        self._v_sash_applied = False
        self._h_sash_applied = False
        self._unit_btns = {}
        if self._flag_cache is not None:
            self._flag_cache.clear()
            self._flag_cache = None

    def _build_window(self):
        s = self._scale
        win = tk.Toplevel(self.master)
        win.withdraw()
        win.title(self.title)
        win.configure(bg=BG)
        w = scaled_px(1200, s, minimum=900)
        h = scaled_px(710, s, minimum=520)
        win.minsize(scaled_px(880, s, minimum=780), scaled_px(520, s, minimum=450))
        work = self.work_area()
        if work:
            max_w = max(800, work[2] - work[0] - 40)
            max_h = max(480, work[3] - work[1] - 40)
            w = min(w, max_w)
            h = min(h, max_h)
            win.geometry(centered_geometry(work, w, h))
        else:
            win.geometry(f'{w}x{h}')
        win.protocol('WM_DELETE_WINDOW', self.close)
        win.bind('<Escape>', lambda _e: self.close())
        self.window = win

        flag_w = max(15, min(30, int(round(18 * s / 100))))
        flag_h = max(10, min(20, int(round(12 * s / 100))))
        self._flag_cache = FlagImageCache(win, width=flag_w, height=flag_h)

        pt_sm = scaled_pt(8, s)
        pt_md = scaled_pt(9, s)
        pt_title = scaled_pt(10, s)

        # -- Row 1: Period presets + Firewall manager + Export buttons --------
        top = tk.Frame(win, bg=BG, padx=10, pady=6)
        top.pack(fill='x')

        tk.Label(top, text='Período:', bg=BG, fg=DIM_FG, font=('Segoe UI', pt_sm)).pack(side='left', padx=(0, 4))
        self._preset_btns = {}
        for key, label, _secs, _live in PERIOD_PRESETS:
            btn = _flat_btn(top, label, lambda k=key: self._select_preset(k), font_pt=pt_sm)
            btn.pack(side='left', padx=2)
            self._preset_btns[key] = btn

        _flat_btn(top, 'Exportar HTML', self._export_html, font_pt=pt_sm).pack(side='right', padx=(4, 0))
        _flat_btn(top, 'Exportar CSV', self._export_csv, font_pt=pt_sm).pack(side='right', padx=(4, 0))
        self._fw_mgr_btn = _flat_btn(top, 'Firewall (0)', self._open_fw_manager_dialog, font_pt=pt_sm)
        self._fw_mgr_btn.pack(side='right', padx=(4, 0))
        self._susp_btn = _flat_btn(top, 'Suspeitos (0)', self._open_suspicious_dialog, font_pt=pt_sm)
        self._susp_btn.pack(side='right', padx=(4, 0))
        _flat_btn(top, 'Atualizar', self._on_manual_refresh, font_pt=pt_sm).pack(side='right', padx=(4, 0))

        # -- Row 2: Custom period (De / Até) ----------------------------------
        custom_bar = tk.Frame(win, bg=BG, padx=10, pady=2)
        custom_bar.pack(fill='x')

        tk.Label(custom_bar, text='Personalizado · De:', bg=BG, fg=DIM_FG,
                 font=('Segoe UI', pt_sm)).pack(side='left', padx=(0, 4))
        self._from_var = tk.StringVar(master=win)
        e_from = tk.Entry(custom_bar, textvariable=self._from_var, width=17,
                          bg=ENTRY_BG, fg=FG, insertbackground=FG, relief='flat',
                          highlightthickness=1, highlightbackground=CARD_BORDER,
                          font=('Consolas', pt_sm))
        e_from.pack(side='left', padx=(0, 6))
        e_from.bind('<Return>', lambda _e: self._apply_custom_period())

        tk.Label(custom_bar, text='Até:', bg=BG, fg=DIM_FG, font=('Segoe UI', pt_sm)).pack(side='left', padx=(0, 4))
        self._to_var = tk.StringVar(master=win)
        e_to = tk.Entry(custom_bar, textvariable=self._to_var, width=17,
                        bg=ENTRY_BG, fg=FG, insertbackground=FG, relief='flat',
                        highlightthickness=1, highlightbackground=CARD_BORDER,
                        font=('Consolas', pt_sm))
        e_to.pack(side='left', padx=(0, 6))
        e_to.bind('<Return>', lambda _e: self._apply_custom_period())

        _flat_btn(custom_bar, 'Aplicar período', self._apply_custom_period, font_pt=pt_sm).pack(side='left', padx=(0, 6))
        tk.Label(custom_bar, text='(ex.: 10/12/2026 18:00 ou 18:00)', bg=BG, fg=DIM_FG,
                 font=('Segoe UI', max(7, pt_sm - 1))).pack(side='left', padx=(0, 8))
        self._period_err_lbl = tk.Label(custom_bar, text='', bg=BG, fg=ERR_FG, font=('Segoe UI', pt_sm))
        self._period_err_lbl.pack(side='left')

        # Right side of row 2: ETW status + Pause enrichment toggle
        self._pause_btn = _flat_btn(custom_bar, 'Consultas: Ativas', self._toggle_enricher_pause, font_pt=pt_sm)
        self._pause_btn.pack(side='right', padx=(6, 0))
        self._etw_btn = _flat_btn(custom_bar, 'Ativar medição por IP', self._on_enable_etw, font_pt=pt_sm, bg='#4a351c')
        self._etw_lbl = tk.Label(custom_bar, text='', bg=BG, fg=DIM_FG, font=('Segoe UI', pt_sm))
        self._etw_lbl.pack(side='right', padx=(0, 6))

        # -- Row 3: Search, Filters & Column Chooser --------------------------
        flt = tk.Frame(win, bg=CARD_BG, padx=8, pady=5, highlightbackground=CARD_BORDER, highlightthickness=1)
        flt.pack(fill='x', padx=10, pady=(4, 4))

        tk.Label(flt, text='Buscar:', bg=CARD_BG, fg=DIM_FG, font=('Segoe UI', pt_sm)).pack(side='left', padx=(0, 4))
        self._search_var = tk.StringVar(master=win)
        self._search_var.trace_add('write', lambda *_: self._on_filter_change())
        e_search = tk.Entry(flt, textvariable=self._search_var, width=18,
                            bg=ENTRY_BG, fg=FG, insertbackground=FG, relief='flat',
                            highlightthickness=1, highlightbackground=CARD_BORDER,
                            font=('Segoe UI', pt_sm))
        e_search.pack(side='left', padx=(0, 8))

        self._state_var = self._add_filter_menu(flt, 'Estado:', STATE_FILTERS, self._state_filter, pt_sm)
        self._family_var = self._add_filter_menu(flt, 'Família:', FAMILY_FILTERS, self._family_filter, pt_sm)
        self._proto_var = self._add_filter_menu(flt, 'Proto:', PROTO_FILTERS, self._proto_filter, pt_sm)
        self._scope_var = self._add_filter_menu(flt, 'Escopo:', SCOPE_FILTERS, self._scope_filter, pt_sm)

        _flat_btn(flt, 'Limpar', self._reset_filters, font_pt=pt_sm).pack(side='right', padx=(4, 0))
        self._cols_btn = _flat_btn(flt, 'Colunas ▾', self._popup_columns_menu, font_pt=pt_sm)
        self._cols_btn.pack(side='right', padx=(4, 0))

        unit_box = tk.Frame(flt, bg=CARD_BG)
        unit_box.pack(side='right', padx=(4, 4))
        tk.Label(unit_box, text='Taxa:', bg=CARD_BG, fg=DIM_FG, font=('Segoe UI', pt_sm)).pack(side='left', padx=(0, 3))
        self._unit_btns = {}
        for u_key in RATE_UNITS:
            ubtn = _flat_btn(unit_box, u_key, lambda u=u_key: self.set_rate_unit(u), font_pt=pt_sm)
            ubtn.pack(side='left', padx=1)
            self._unit_btns[u_key] = ubtn

        self._build_columns_menu(win, pt_sm)

        # -- Row 4: Summary KPI strip -----------------------------------------
        self._summary_lbl = tk.Label(win, text='', bg=BG, fg=FG, anchor='w',
                                     padx=12, pady=3, font=('Segoe UI', pt_md))
        self._summary_lbl.pack(fill='x')

        # -- Rows 5 & 6: Vertical PanedWindow (Resizable Table + Details Card) -
        v_sash_w = scaled_px(6, s, minimum=5)
        v_paned = tk.PanedWindow(
            win, orient='vertical', bg=SASH_BG,
            sashwidth=v_sash_w, sashpad=0, sashrelief='flat',
            bd=0, opaqueresize=True,
        )
        v_paned.pack(fill='both', expand=True, padx=10, pady=(0, 10))
        self._v_paned = v_paned
        self._v_sash_applied = False

        table_frame = tk.Frame(v_paned, bg=BG)
        v_paned.add(table_frame, minsize=scaled_px(120, s, minimum=95), stretch='always')

        style = ttk.Style(win)
        try:
            style.theme_use('clam')
        except tk.TclError:
            pass
        style_name = f'SysMonIP_{s}.Treeview'
        row_h = scaled_px(23, s, minimum=19)
        style.configure(
            style_name,
            background=CARD_BG,
            fieldbackground=CARD_BG,
            foreground=FG,
            rowheight=row_h,
            borderwidth=0,
            font=('Segoe UI', pt_sm),
        )
        # Remove tree disclosure arrow from #0 so the flag icon sits flush left.
        try:
            style.layout(
                f'{style_name}.Item',
                [('Treeitem.padding', {'sticky': 'nswe', 'children': [
                    ('Treeitem.image', {'side': 'left', 'sticky': ''}),
                    ('Treeitem.text', {'sticky': 'nswe'}),
                ]})],
            )
        except tk.TclError:
            pass
        style.configure(
            f'{style_name}.Heading',
            background=HEADER_BG,
            foreground='#c8d0dc',
            relief='flat',
            font=('Segoe UI', pt_sm, 'bold'),
        )
        style.map(
            style_name,
            background=[('selected', SELECT_BG)],
            foreground=[('selected', '#ffffff')],
        )
        style.map(
            f'{style_name}.Heading',
            background=[('active', BTN_ACTIVE)],
        )

        col_min_px = scaled_px(MIN_COLUMN_WIDTH, s, minimum=28)
        tree = ttk.Treeview(table_frame, columns=DATA_COLUMN_IDS, show='tree headings',
                            selectmode='browse', style=style_name)
        tree.heading('#0', text=COUNTRY_COL[1], command=lambda: self._toggle_sort(COUNTRY_COL[2]))
        tree.column('#0', width=self._scaled_col_width('country'), minwidth=col_min_px, anchor='w', stretch=False)

        for col_id, heading, sort_key, _width_px, anchor, _def in DATA_COLUMNS:
            tree.heading(col_id, text=heading, command=lambda sk=sort_key: self._toggle_sort(sk))
            tree.column(col_id, width=self._scaled_col_width(col_id), minwidth=col_min_px, anchor=anchor, stretch=False)

        tree.tag_configure('active_even', background=CARD_BG, foreground=FG)
        tree.tag_configure('active_odd', background=ROW_ALT_BG, foreground=FG)
        tree.tag_configure('hist_even', background=CARD_BG, foreground='#aeb4bd')
        tree.tag_configure('hist_odd', background=ROW_ALT_BG, foreground='#aeb4bd')
        tree.tag_configure('blocked_even', background=BLOCKED_EVEN_BG, foreground='#ffd2d2')
        tree.tag_configure('blocked_odd', background=BLOCKED_ODD_BG, foreground='#ffd2d2')
        tree.tag_configure('disabled_even', background=DISABLED_EVEN_BG, foreground='#f3d8a8')
        tree.tag_configure('disabled_odd', background=DISABLED_ODD_BG, foreground='#f3d8a8')
        tree.tag_configure('susp_high_even', background=SUSP_HIGH_EVEN_BG, foreground='#ffcfbe')
        tree.tag_configure('susp_high_odd', background=SUSP_HIGH_ODD_BG, foreground='#ffcfbe')
        tree.tag_configure('susp_warn_even', background=SUSP_WARN_EVEN_BG, foreground='#f6e2a6')
        tree.tag_configure('susp_warn_odd', background=SUSP_WARN_ODD_BG, foreground='#f6e2a6')

        ysb = ttk.Scrollbar(table_frame, orient='vertical', command=tree.yview)
        xsb = ttk.Scrollbar(table_frame, orient='horizontal', command=tree.xview)
        tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        tree.grid(row=0, column=0, sticky='nsew')
        ysb.grid(row=0, column=1, sticky='ns')
        xsb.grid(row=1, column=0, sticky='ew')
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        tree.bind('<<TreeviewSelect>>', self._on_row_select)
        tree.bind('<Button-3>', self._on_tree_right_click)
        tree.bind('<ButtonRelease-1>', self._on_tree_button_release, add='+')
        self._tree = tree
        self._apply_visible_columns(persist=False)

        self._row_menu = tk.Menu(win, tearoff=0, bg=CARD_BG, fg=FG,
                                 activebackground=ACTIVE_BG, activeforeground='#ffffff',
                                 font=('Segoe UI', pt_sm))

        # -- Row 6: Selected IP full details card (resizable vertically & horizontally)
        det = tk.Frame(
            v_paned, bg=CARD_BG, padx=10, pady=8,
            highlightbackground=CARD_BORDER, highlightthickness=1,
            height=scaled_px(self._details_height or DEFAULT_DETAILS_HEIGHT, s, minimum=68),
        )
        v_paned.add(det, minsize=scaled_px(MIN_DETAILS_HEIGHT, s, minimum=68), stretch='never')
        v_paned.bind('<Configure>', self._on_v_paned_configure)
        v_paned.bind('<ButtonRelease-1>', self._on_v_sash_release)

        det_head = tk.Frame(det, bg=CARD_BG)
        det_head.pack(side='top', fill='x', pady=(0, 6))
        self._detail_flag_lbl = tk.Label(det_head, bg=CARD_BG)
        self._detail_flag_lbl.pack(side='left', padx=(0, 6))
        self._detail_title = tk.Label(det_head, text='Selecione um IP na tabela para ver todos os detalhes de origem, rede e tráfego.',
                                      bg=CARD_BG, fg=FG, font=('Segoe UI', pt_title, 'bold'), anchor='w')
        self._detail_title.pack(side='left', fill='x', expand=True)

        b_req = _flat_btn(det_head, 'Reconsultar', self._requery_selected, font_pt=pt_sm)
        b_req.pack(side='right', padx=(4, 0))
        b_cdet = _flat_btn(det_head, 'Copiar detalhes', self._copy_selected_details, font_pt=pt_sm)
        b_cdet.pack(side='right', padx=(4, 0))
        b_cip = _flat_btn(det_head, 'Copiar IP', self._copy_selected_ip, font_pt=pt_sm)
        b_cip.pack(side='right', padx=(4, 0))
        self._btn_fw_proc = _flat_btn(det_head, 'Bloquear processo…', self._on_click_block_proc_btn,
                                      font_pt=pt_sm, bg=DANGER_BG, active_bg=DANGER_ACTIVE)
        self._btn_fw_proc.pack(side='right', padx=(4, 0))
        self._btn_fw_ip = _flat_btn(det_head, 'Bloquear IP', self._on_click_fw_ip_btn,
                                    font_pt=pt_sm, bg=DANGER_BG, active_bg=DANGER_ACTIVE)
        self._btn_fw_ip.pack(side='right', padx=(4, 0))
        self._detail_btns = (self._btn_fw_ip, self._btn_fw_proc, b_cip, b_cdet, b_req)

        self._detail_remarks = tk.Label(det, text='', bg=CARD_BG, fg=DIM_FG,
                                        font=('Segoe UI', max(7, pt_sm - 1)), anchor='w', justify='left',
                                        wraplength=scaled_px(1100, s, minimum=300))
        self._detail_remarks.pack(side='bottom', fill='x', pady=(4, 0))
        det.bind('<Configure>', self._on_det_configure)

        h_sash_w = scaled_px(5, s, minimum=4)
        h_paned = tk.PanedWindow(
            det, orient='horizontal', bg=SASH_BG,
            sashwidth=h_sash_w, sashpad=0, sashrelief='flat',
            bd=0, opaqueresize=True,
        )
        h_paned.pack(side='top', fill='both', expand=True)
        self._h_paned = h_paned
        self._h_sash_applied = False

        col_widgets = []
        for idx, title_txt in enumerate(('Localização & DNS', 'Rede, Provedor & Registro (RDAP)', 'Conexão & Tráfego no Período')):
            cf = tk.Frame(h_paned, bg=CARD_BG, padx=(0 if idx == 0 else 8))
            tk.Label(cf, text=title_txt, bg=CARD_BG, fg=DOWN_FG,
                     font=('Segoe UI', pt_sm, 'bold'), anchor='w').pack(fill='x', pady=(0, 2))
            body = tk.Label(cf, text='', bg=CARD_BG, fg=FG, font=('Segoe UI', pt_sm),
                            anchor='nw', justify='left', wraplength=scaled_px(340, s, minimum=110))
            body.pack(fill='x', anchor='nw')
            cf.bind('<Configure>', lambda e, lbl=body: self._on_detail_col_configure(e, lbl))
            h_paned.add(cf, minsize=scaled_px(130, s, minimum=95), stretch='always')
            col_widgets.append(body)
        self._detail_cols = tuple(col_widgets)
        h_paned.bind('<Configure>', self._on_h_paned_configure)
        h_paned.bind('<ButtonRelease-1>', self._on_h_sash_release)

        self._update_preset_buttons()
        self._update_unit_buttons()
        self._update_headings()
        self._sync_enricher_btn()
        self._sync_fw_buttons()

    # -- Column visibility menu & persistence ---------------------------------
    def _build_columns_menu(self, win, pt_sm):
        menu = tk.Menu(win, tearoff=0, bg=CARD_BG, fg=FG,
                       activebackground=ACTIVE_BG, activeforeground='#ffffff',
                       selectcolor=OK_FG, font=('Segoe UI', pt_sm))
        self._col_vars = {}
        vis_set = set(self._visible_columns)
        for col in ALL_COLUMNS:
            cid, heading = col[0], col[1]
            var = tk.BooleanVar(master=win, value=(cid in vis_set))
            self._col_vars[cid] = var
            menu.add_checkbutton(
                label=heading,
                variable=var,
                command=lambda c=cid: self._on_toggle_column(c),
            )
        menu.add_separator()
        menu.add_command(label='Restaurar padrão', command=lambda: self.set_visible_columns(DEFAULT_VISIBLE_COLUMNS))
        menu.add_command(label='Mostrar todas', command=lambda: self.set_visible_columns(ALL_COLUMN_IDS))
        menu.add_command(label='Restaurar comprimento das seções', command=self.reset_section_sizes)
        self._cols_menu = menu

    def _popup_columns_menu(self, x_root=None, y_root=None):
        if self._cols_menu is None or self._cols_btn is None:
            return
        if x_root is None or y_root is None:
            x_root = self._cols_btn.winfo_rootx()
            y_root = self._cols_btn.winfo_rooty() + self._cols_btn.winfo_height()
        try:
            self._cols_menu.tk_popup(x_root, y_root)
        finally:
            self._cols_menu.grab_release()

    def _on_toggle_column(self, col_id):
        chosen = [cid for cid in ALL_COLUMN_IDS if self._col_vars[cid].get()]
        if not chosen:
            # Always keep at least one column visible.
            self._col_vars[col_id].set(True)
            return
        self.set_visible_columns(chosen)

    def set_visible_columns(self, columns, persist=True):
        """Programmatically set which columns are displayed and optionally persist to config.ini."""
        ordered = validate_visible_columns(columns)
        self._visible_columns = list(ordered)
        vis_set = set(ordered)
        for cid, var in self._col_vars.items():
            var.set(cid in vis_set)
        self._apply_visible_columns(persist=persist)

    def _apply_visible_columns(self, persist=False):
        if self._tree is not None:
            show_country = 'country' in self._visible_columns
            data_vis = [cid for cid in DATA_COLUMN_IDS if cid in self._visible_columns]
            self._tree.configure(
                show='tree headings' if show_country else 'headings',
                displaycolumns=data_vis,
            )
        if self._cols_btn is not None:
            self._cols_btn.config(text=f'Colunas ({len(self._visible_columns)}/{len(ALL_COLUMN_IDS)}) ▾')
        if persist and (self.config_path is not None or self.config is not None):
            try:
                save_ip_report_columns(self.config_path, self.config, self._visible_columns)
            except Exception:
                pass

    # -- Rate unit (B/s vs bps) & Section/Column resizing ---------------------
    def set_rate_unit(self, unit, persist=True):
        """Switch live speed display between Bytes/s ('B/s') and bits/s ('bps')."""
        norm = normalize_rate_unit(unit)
        self._rate_unit = norm
        self._update_unit_buttons()
        self._update_headings()
        if persist and (self.config_path is not None or self.config is not None):
            try:
                save_ip_report_rate_unit(self.config_path, self.config, norm)
            except Exception:
                pass
        if self._last_report is not None:
            self._render_status(self._last_report, self._last_period_label)
            self._render_table(self._last_report['rows'])
            self._render_selected_details()
        else:
            self._refresh_now()
        return norm

    def toggle_rate_unit(self, persist=True):
        next_unit = 'bps' if self._rate_unit == 'B/s' else 'B/s'
        return self.set_rate_unit(next_unit, persist=persist)

    def _update_unit_buttons(self):
        for u_key, btn in self._unit_btns.items():
            btn.config(bg=ACTIVE_BG if u_key == self._rate_unit else BTN_BG)

    def _scaled_col_width(self, col_id):
        base = self._column_widths.get(col_id, DEFAULT_COLUMN_WIDTHS.get(col_id, 90))
        return scaled_px(base, self._scale, minimum=28)

    def set_column_width(self, col_id, base_width_px, persist=True):
        """Programmatically resize a table column (in 100%-scale base px) and optionally persist."""
        cid = str(col_id).strip().lower()
        if cid not in DEFAULT_COLUMN_WIDTHS:
            return
        clamped = max(MIN_COLUMN_WIDTH, min(MAX_COLUMN_WIDTH, int(round(float(base_width_px)))))
        self._column_widths[cid] = clamped
        if self._tree is not None:
            tk_col = '#0' if cid == 'country' else cid
            self._tree.column(tk_col, width=self._scaled_col_width(cid))
        if persist and (self.config_path is not None or self.config is not None):
            try:
                save_ip_report_column_widths(self.config_path, self.config, self._column_widths)
            except Exception:
                pass

    def _on_tree_button_release(self, _event=None):
        if self._tree is None:
            return
        changed = False
        vis_set = set(self._visible_columns)
        for cid in ALL_COLUMN_IDS:
            if cid not in vis_set:
                continue
            tk_col = '#0' if cid == 'country' else cid
            try:
                actual_px = int(self._tree.column(tk_col, 'width'))
            except (tk.TclError, TypeError, ValueError):
                continue
            expected_px = self._scaled_col_width(cid)
            if abs(actual_px - expected_px) >= 2:
                base_w = max(MIN_COLUMN_WIDTH, min(MAX_COLUMN_WIDTH, int(round(actual_px * 100.0 / max(1, self._scale)))))
                if self._column_widths.get(cid) != base_w:
                    self._column_widths[cid] = base_w
                    changed = True
        if changed and (self.config_path is not None or self.config is not None):
            try:
                save_ip_report_column_widths(self.config_path, self.config, self._column_widths)
            except Exception:
                pass

    def _place_v_sash(self, base_details_h):
        if self._v_paned is None:
            return False
        total_h = self._v_paned.winfo_height()
        if total_h < 220:
            return False
        sash_w = scaled_px(6, self._scale, minimum=5)
        det_px = scaled_px(base_details_h, self._scale, minimum=68)
        min_top = scaled_px(120, self._scale, minimum=95)
        y = max(min_top, min(total_h - scaled_px(MIN_DETAILS_HEIGHT, self._scale, minimum=68) - sash_w, total_h - det_px - sash_w))
        try:
            self._v_paned.sash_place(0, 0, int(y))
            return True
        except tk.TclError:
            return False

    def _on_v_paned_configure(self, _event=None):
        if self._v_sash_applied or self._v_paned is None:
            return
        target_h = self._details_height if self._details_height is not None else DEFAULT_DETAILS_HEIGHT
        if self._place_v_sash(target_h):
            self._v_sash_applied = True

    def _on_v_sash_release(self, _event=None):
        if self._v_paned is None:
            return
        total_h = self._v_paned.winfo_height()
        if total_h < 220:
            return
        try:
            _sx, sy = self._v_paned.sash_coord(0)
        except tk.TclError:
            return
        sash_w = scaled_px(6, self._scale, minimum=5)
        det_px = max(68, total_h - int(sy) - sash_w)
        base_h = validate_details_height(int(round(det_px * 100.0 / max(1, self._scale))))
        if base_h is not None and base_h != self._details_height:
            self._details_height = base_h
            if self.config_path is not None or self.config is not None:
                try:
                    save_ip_report_details_height(self.config_path, self.config, base_h)
                except Exception:
                    pass

    def set_details_height(self, base_height_px, persist=True):
        norm = validate_details_height(base_height_px)
        self._details_height = norm
        if norm is not None:
            self._place_v_sash(norm)
        if persist and (self.config_path is not None or self.config is not None):
            try:
                save_ip_report_details_height(self.config_path, self.config, norm)
            except Exception:
                pass
        return norm

    def _place_h_sashes(self, ratios):
        if self._h_paned is None:
            return False
        w = self._h_paned.winfo_width()
        if w < 340:
            return False
        r1, r2 = validate_detail_ratios(ratios)
        try:
            self._h_paned.sash_place(0, int(round(w * r1)), 0)
            self._h_paned.sash_place(1, int(round(w * r2)), 0)
            return True
        except tk.TclError:
            return False

    def _on_h_paned_configure(self, _event=None):
        if self._h_sash_applied or self._h_paned is None:
            return
        if self._place_h_sashes(self._detail_ratios):
            self._h_sash_applied = True

    def _on_h_sash_release(self, _event=None):
        if self._h_paned is None:
            return
        w = self._h_paned.winfo_width()
        if w < 340:
            return
        try:
            x0, _ = self._h_paned.sash_coord(0)
            x1, _ = self._h_paned.sash_coord(1)
        except tk.TclError:
            return
        ratios = validate_detail_ratios((x0 / float(w), x1 / float(w)))
        if ratios != self._detail_ratios:
            self._detail_ratios = ratios
            if self.config_path is not None or self.config is not None:
                try:
                    save_ip_report_detail_ratios(self.config_path, self.config, ratios)
                except Exception:
                    pass

    def set_detail_ratios(self, ratios, persist=True):
        norm = validate_detail_ratios(ratios)
        self._detail_ratios = norm
        self._place_h_sashes(norm)
        if persist and (self.config_path is not None or self.config is not None):
            try:
                save_ip_report_detail_ratios(self.config_path, self.config, norm)
            except Exception:
                pass
        return norm

    def _on_detail_col_configure(self, event, label):
        try:
            new_wrap = max(80, int(event.width) - 18)
            cur_wrap = int(label.cget('wraplength'))
            if abs(new_wrap - cur_wrap) >= 6:
                label.configure(wraplength=new_wrap)
        except (tk.TclError, TypeError, ValueError):
            pass

    def _on_det_configure(self, event):
        if self._detail_remarks is None:
            return
        try:
            new_wrap = max(200, int(event.width) - 24)
            cur_wrap = int(self._detail_remarks.cget('wraplength'))
            if abs(new_wrap - cur_wrap) >= 8:
                self._detail_remarks.configure(wraplength=new_wrap)
        except (tk.TclError, TypeError, ValueError):
            pass

    def reset_section_sizes(self, persist=True):
        """Restore default table column widths and vertical/horizontal section dividers."""
        self._column_widths = {}
        self._details_height = None
        self._detail_ratios = DEFAULT_DETAIL_RATIOS
        if self._tree is not None:
            self._tree.column('#0', width=self._scaled_col_width('country'))
            for cid in DATA_COLUMN_IDS:
                self._tree.column(cid, width=self._scaled_col_width(cid))
        self._place_v_sash(DEFAULT_DETAILS_HEIGHT)
        self._place_h_sashes(DEFAULT_DETAIL_RATIOS)
        if persist and (self.config_path is not None or self.config is not None):
            try:
                save_ip_report_column_widths(self.config_path, self.config, {})
                save_ip_report_details_height(self.config_path, self.config, None)
                save_ip_report_detail_ratios(self.config_path, self.config, DEFAULT_DETAIL_RATIOS)
            except Exception:
                pass

    # -- Filters & sorting ----------------------------------------------------
    def _add_filter_menu(self, parent, label_txt, options, initial_key, font_pt):
        tk.Label(parent, text=label_txt, bg=CARD_BG, fg=DIM_FG, font=('Segoe UI', font_pt)).pack(side='left', padx=(0, 3))
        label_by_key = {k: lbl for k, lbl in options}
        var = tk.StringVar(master=self.window, value=label_by_key.get(initial_key, options[0][1]))
        om = tk.OptionMenu(parent, var, *[lbl for _, lbl in options],
                           command=lambda _val: self._on_filter_change())
        om.config(bg=BTN_BG, fg=FG, activebackground=BTN_ACTIVE, activeforeground=FG,
                  highlightthickness=0, bd=0, relief='flat', font=('Segoe UI', font_pt), padx=6, pady=1)
        om['menu'].config(bg=CARD_BG, fg=FG, activebackground=ACTIVE_BG, activeforeground='#ffffff',
                          font=('Segoe UI', font_pt))
        om.pack(side='left', padx=(0, 8))
        return var

    def _key_from_label(self, options, label):
        for k, lbl in options:
            if lbl == label:
                return k
        return options[0][0]

    def _on_filter_change(self):
        if self._search_var is not None:
            self._search_text = self._search_var.get()
        if self._state_var is not None:
            self._state_filter = self._key_from_label(STATE_FILTERS, self._state_var.get())
        if self._family_var is not None:
            self._family_filter = self._key_from_label(FAMILY_FILTERS, self._family_var.get())
        if self._proto_var is not None:
            self._proto_filter = self._key_from_label(PROTO_FILTERS, self._proto_var.get())
        if self._scope_var is not None:
            self._scope_filter = self._key_from_label(SCOPE_FILTERS, self._scope_var.get())
        # Choosing Todos / Só histórico / Bloqueados while on 'Agora' switches period to 'Tudo'
        # so active + historical + blocked rows are actually shown instead of being hidden by 'live'.
        if self._preset == 'live' and self._state_filter != 'active':
            self._preset = 'all'
            self._update_preset_buttons()
        self._refresh_now()

    def _reset_filters(self):
        if self._preset == 'live':
            self._preset = 'all'
            self._update_preset_buttons()
        if self._state_var is not None:
            self._state_var.set(STATE_FILTERS[0][1])
        if self._family_var is not None:
            self._family_var.set(FAMILY_FILTERS[0][1])
        if self._proto_var is not None:
            self._proto_var.set(PROTO_FILTERS[0][1])
        if self._scope_var is not None:
            self._scope_var.set(SCOPE_FILTERS[0][1])
        if self._search_var is not None:
            self._search_var.set('')
        self._search_text = ''
        self._state_filter = 'all'
        self._family_filter = 'all'
        self._proto_filter = 'all'
        self._scope_filter = 'no_loopback'
        self._refresh_now()

    def _select_preset(self, key):
        prev = self._preset
        self._preset = key
        if key == 'live':
            self._state_filter = 'active'
            if self._state_var is not None:
                self._state_var.set(dict(STATE_FILTERS)['active'])
        elif prev == 'live' and self._state_filter == 'active':
            self._state_filter = 'all'
            if self._state_var is not None:
                self._state_var.set(dict(STATE_FILTERS)['all'])
        if self._period_err_lbl is not None:
            self._period_err_lbl.config(text='')
        self._update_preset_buttons()
        self._refresh_now()

    def _apply_custom_period(self):
        if self._from_var is None or self._to_var is None:
            return
        now = self.clock()
        raw_from = self._from_var.get().strip()
        raw_to = self._to_var.get().strip()
        try:
            start_ts = parse_period_input(raw_from, ref_now=now, end_of_day=False)
            end_ts = parse_period_input(raw_to, ref_now=now, end_of_day=True) if raw_to else now
            if end_ts < start_ts:
                raise ValueError('"Até" deve ser maior ou igual a "De"')
        except ValueError as exc:
            if self._period_err_lbl is not None:
                self._period_err_lbl.config(text=str(exc))
            return
        if self._period_err_lbl is not None:
            self._period_err_lbl.config(text='')
        prev = self._preset
        self._custom_start = start_ts
        self._custom_end = end_ts if raw_to else None
        self._preset = 'custom'
        if prev == 'live' and self._state_filter == 'active':
            self._state_filter = 'all'
            if self._state_var is not None:
                self._state_var.set(dict(STATE_FILTERS)['all'])
        self._update_preset_buttons()
        self._refresh_now()

    def _update_preset_buttons(self):
        for key, btn in self._preset_btns.items():
            btn.config(bg=ACTIVE_BG if key == self._preset else BTN_BG)

    def _toggle_sort(self, sort_key):
        if self._sort_by == sort_key:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_by = sort_key
            self._sort_desc = sort_key not in ('country', 'ip', 'family', 'origin', 'procs', 'ports', 'asn', 'ptr')
        self._update_headings()
        self._refresh_now()

    def _update_headings(self):
        if self._tree is None:
            return
        arrow = ' ▼' if self._sort_desc else ' ▲'
        c_txt = f'{COUNTRY_COL[1]}{arrow}' if COUNTRY_COL[2] == self._sort_by else COUNTRY_COL[1]
        self._tree.heading('#0', text=c_txt)
        for col_id, heading, sort_key, _w, _a, _d in DATA_COLUMNS:
            base_heading = f'Agora ↓/↑ ({self._rate_unit})' if col_id == 'live' else heading
            text = f'{base_heading}{arrow}' if sort_key == self._sort_by else base_heading
            self._tree.heading(col_id, text=text)

    def _toggle_enricher_pause(self):
        if self.enricher is None:
            return
        self.enricher.set_paused(not self.enricher.paused)
        self._sync_enricher_btn()

    def _sync_enricher_btn(self):
        if self._pause_btn is None:
            return
        if self.enricher is None:
            self._pause_btn.config(text='Consultas: Indisp.', state='disabled')
            return
        if self.enricher.paused:
            self._pause_btn.config(text='Consultas: Pausadas', bg='#4a2f2f')
        else:
            self._pause_btn.config(text='Consultas: Ativas', bg=BTN_BG)

    def _on_enable_etw(self):
        try:
            self.enable_etw()
        except Exception:
            pass
        if self.window is not None and self.window.winfo_exists():
            self.window.after(1200, self._refresh_now)

    def _on_manual_refresh(self):
        self._refresh_now()
        self._refresh_firewall_async()

    def _schedule_refresh(self):
        if self.window is None or not self.window.winfo_exists():
            return
        self._after_id = self.window.after(REFRESH_MS, self._tick_refresh)

    def _tick_refresh(self):
        self._after_id = None
        if self.window is None or not self.window.winfo_exists():
            return
        self._drain_fw_results()
        self._refresh_now()
        self._schedule_refresh()

    # -- Firewall sync & actions ----------------------------------------------
    def _sync_fw_indexes(self):
        rules = self.firewall.rules() if self.firewall is not None else []
        self._fw_by_ip, self._fw_by_app_path, self._fw_by_app_name = index_rules_for_ui(rules)
        if self._fw_mgr_btn is not None:
            active_n = sum(1 for r in rules if r.get('enabled'))
            total_n = len(rules)
            if total_n == 0:
                self._fw_mgr_btn.config(text='Firewall (0)', bg=BTN_BG)
            elif active_n > 0:
                self._fw_mgr_btn.config(text=f'Firewall ({active_n}/{total_n})', bg=DANGER_BG)
            else:
                self._fw_mgr_btn.config(text=f'Firewall (0/{total_n})', bg=WARN_BTN_BG)

    def _schedule_fw_poll(self):
        if self.window is None or not self.window.winfo_exists():
            return
        if self._fw_poll_after_id is not None:
            return
        self._fw_poll_after_id = self.window.after(120, self._drain_fw_results)

    def _drain_fw_results(self):
        self._fw_poll_after_id = None
        if self.window is None or not self.window.winfo_exists():
            return
        with self._fw_lock:
            did_refresh = self._fw_pending_refresh
            self._fw_pending_refresh = False
            pending_res = self._fw_pending_result
            self._fw_pending_result = None
            still_busy = self._fw_busy

        if pending_res is not None:
            res, on_done = pending_res
            self._finish_fw_action(res, on_done)
        elif did_refresh:
            self._on_fw_refreshed()

        if still_busy and pending_res is None:
            self._schedule_fw_poll()

    def _refresh_firewall_async(self):
        if self.firewall is None:
            return

        def _worker():
            try:
                self.firewall.refresh()
            except Exception:
                return
            with self._fw_lock:
                self._fw_pending_refresh = True

        threading.Thread(target=_worker, daemon=True, name='FwRulesRefresh').start()
        self._schedule_fw_poll()

    def _on_fw_refreshed(self):
        if self.window is None or not self.window.winfo_exists():
            return
        self._sync_fw_indexes()
        self._refresh_now()
        self._populate_fw_dialog_tree()
        self._populate_suspicious_dialog()

    def _run_fw_action_async(self, label, fn, on_done=None):
        if self._fw_busy:
            messagebox.showinfo(self.title, 'Aguarde a operação de Firewall em andamento.', parent=self.window)
            return
        self._fw_busy = True
        self._fw_status_msg = label
        self._sync_fw_buttons()
        if self._last_report is not None:
            self._render_status(self._last_report, self._last_period_label)

        def _worker():
            try:
                res = fn()
            except Exception as exc:
                res = {'ok': False, 'error': str(exc)}
            with self._fw_lock:
                self._fw_pending_result = (res, on_done)

        threading.Thread(target=_worker, daemon=True, name='FwApplyWorker').start()
        self._schedule_fw_poll()

    def _finish_fw_action(self, res, on_done=None):
        self._fw_busy = False
        self._fw_status_msg = ''
        if self.window is None or not self.window.winfo_exists():
            return
        self._sync_fw_indexes()
        self._refresh_now()
        self._populate_fw_dialog_tree()
        self._populate_suspicious_dialog()
        if not res.get('ok') and not res.get('cancelled'):
            messagebox.showerror(
                self.title,
                f"Não foi possível atualizar o Firewall do Windows:\n\n{res.get('error', 'Erro desconhecido')}",
                parent=self.window,
            )
        if on_done is not None:
            on_done(res)

    def _confirm_firewall_block(self, kind, target, display):
        risky, warn_txt = assess_target_risk(kind, target)
        if kind == 'ip':
            msg = (
                f'Criar regra no Firewall do Windows bloqueando TODO o tráfego '
                f'(entrada e saída) para o IP:\n\n  {display}\n\n'
                'Você poderá desabilitar ou remover esta regra depois pelo SysMonitor.'
            )
        else:
            msg = (
                f'Criar regra no Firewall do Windows bloqueando TODO o acesso à rede '
                f'(entrada e saída) para o programa:\n\n  {display}\n  {target}\n\n'
                'Você poderá desabilitar ou remover esta regra depois pelo SysMonitor.'
            )
        if risky:
            msg = f'{warn_txt}\n\n{msg}'
            return messagebox.askyesno(
                f'{self.title} · Confirmação de segurança',
                msg,
                icon='warning',
                default='no',
                parent=self.window,
            )
        return messagebox.askyesno(f'{self.title} · Firewall do Windows', msg, parent=self.window)

    def _action_block_ip(self, ip):
        if not ip or self.firewall is None:
            return
        if not self._confirm_firewall_block('ip', ip, ip):
            return
        self._run_fw_action_async(f'Bloqueando IP {ip}…', lambda: self.firewall.block_ip(ip, enabled=True))

    def _action_toggle_rule(self, rule, enable):
        if not rule or self.firewall is None:
            return
        verb = 'Reabilitando' if enable else 'Desabilitando'
        self._run_fw_action_async(
            f"{verb} regra ({rule['display']})…",
            lambda: self.firewall.set_rule_enabled(rule, enable),
        )

    def _action_delete_rule(self, rule):
        if not rule or self.firewall is None:
            return
        if not messagebox.askyesno(
            f'{self.title} · Remover regra',
            f"Remover permanentemente a regra do Firewall do Windows para:\n\n  {rule['display']}\n  ({rule['target']})?",
            parent=self.window,
        ):
            return
        self._run_fw_action_async(
            f"Removendo regra ({rule['display']})…",
            lambda: self.firewall.delete_rule(rule),
        )

    def _resolve_proc_exe(self, row, proc_name):
        proc_paths = (row or {}).get('proc_paths') or {}
        exe = proc_paths.get(proc_name) or proc_paths.get(proc_name.lower()) or ''
        if exe and os.path.isfile(exe):
            return exe
        live_exe = find_running_exe_by_name(proc_name)
        if live_exe:
            return live_exe
        if exe:
            return exe
        if self.window is not None:
            picked = filedialog.askopenfilename(
                parent=self.window,
                title=f'Localizar executável para bloquear ({proc_name})',
                filetypes=[('Executável Windows', '*.exe')],
                initialfile=proc_name if proc_name.lower().endswith('.exe') else '',
            )
            if picked:
                return os.path.normpath(picked)
        return ''

    def _action_block_process(self, row, proc_name):
        if not proc_name or self.firewall is None:
            return
        exe = self._resolve_proc_exe(row, proc_name)
        if not exe:
            messagebox.showwarning(
                self.title,
                f'Não foi possível determinar o caminho completo (.exe) de "{proc_name}".\n'
                'O Firewall do Windows exige o caminho completo do executável.',
                parent=self.window,
            )
            return
        if not self._confirm_firewall_block('app', exe, proc_name):
            return
        self._run_fw_action_async(
            f'Bloqueando processo {proc_name}…',
            lambda: self.firewall.block_app(exe, enabled=True),
        )

    def _find_app_rule_for_proc(self, row, proc_name):
        proc_paths = (row or {}).get('proc_paths') or {}
        exe = proc_paths.get(proc_name) or proc_paths.get(proc_name.lower()) or ''
        if exe:
            hit = self._fw_by_app_path.get(os.path.normpath(exe).lower())
            if hit is not None:
                return hit
        return self._fw_by_app_name.get(proc_name.lower())

    def _on_click_fw_ip_btn(self):
        row = self._rows_by_ip.get(self._selected_ip) if self._selected_ip else None
        if not row:
            return
        ip = row['ip']
        ip_rule = self._fw_by_ip.get(ip)
        if ip_rule is None:
            self._action_block_ip(ip)
        elif ip_rule.get('enabled'):
            self._action_toggle_rule(ip_rule, False)
        else:
            self._action_toggle_rule(ip_rule, True)

    def _on_click_block_proc_btn(self):
        row = self._rows_by_ip.get(self._selected_ip) if self._selected_ip else None
        if not row:
            return
        procs = [p for p in (row.get('procs') or ()) if p]
        if not procs:
            messagebox.showinfo(
                self.title,
                'Nenhum processo foi associado a este IP neste período.',
                parent=self.window,
            )
            return
        if len(procs) == 1:
            pname = procs[0]
            rule = self._find_app_rule_for_proc(row, pname)
            if rule is None:
                self._action_block_process(row, pname)
            elif rule.get('enabled'):
                self._action_toggle_rule(rule, False)
            else:
                self._action_toggle_rule(rule, True)
            return

        # Multiple processes: popup picker right under the button.
        pt_sm = scaled_pt(8, self._scale)
        pmenu = tk.Menu(self.window, tearoff=0, bg=CARD_BG, fg=FG,
                        activebackground=ACTIVE_BG, activeforeground='#ffffff',
                        font=('Segoe UI', pt_sm))
        for pname in procs:
            rule = self._find_app_rule_for_proc(row, pname)
            if rule is None:
                pmenu.add_command(
                    label=f'⛔ Bloquear {pname}',
                    command=lambda p=pname, r=row: self._action_block_process(r, p),
                )
            elif rule.get('enabled'):
                pmenu.add_command(
                    label=f'⏸ Desabilitar bloqueio de {pname}',
                    command=lambda rl=rule: self._action_toggle_rule(rl, False),
                )
                pmenu.add_command(
                    label=f'🗑 Remover regra de {pname}',
                    command=lambda rl=rule: self._action_delete_rule(rl),
                )
            else:
                pmenu.add_command(
                    label=f'⛔ Reabilitar bloqueio de {pname}',
                    command=lambda rl=rule: self._action_toggle_rule(rl, True),
                )
                pmenu.add_command(
                    label=f'🗑 Remover regra de {pname}',
                    command=lambda rl=rule: self._action_delete_rule(rl),
                )
        x = self._btn_fw_proc.winfo_rootx()
        y = self._btn_fw_proc.winfo_rooty() + self._btn_fw_proc.winfo_height()
        try:
            pmenu.tk_popup(x, y)
        finally:
            pmenu.grab_release()

    def _sync_fw_buttons(self):
        if self._btn_fw_ip is None or self._btn_fw_proc is None:
            return
        row = self._rows_by_ip.get(self._selected_ip) if self._selected_ip else None
        if not row or self._fw_busy:
            state = 'disabled'
            self._btn_fw_ip.config(text='Bloquear IP', bg=BTN_BG, state=state)
            self._btn_fw_proc.config(text='Bloquear processo…', bg=BTN_BG, state=state)
            return

        ip_rule = self._fw_by_ip.get(row['ip'])
        if ip_rule is None:
            self._btn_fw_ip.config(text='⛔ Bloquear IP', bg=DANGER_BG, state='normal')
        elif ip_rule.get('enabled'):
            self._btn_fw_ip.config(text='⏸ Desabilitar IP', bg=WARN_BTN_BG, state='normal')
        else:
            self._btn_fw_ip.config(text='⛔ Reabilitar IP', bg=OK_BTN_BG, state='normal')

        procs = [p for p in (row.get('procs') or ()) if p]
        if not procs:
            self._btn_fw_proc.config(text='Bloquear processo', bg=BTN_BG, state='disabled')
        elif len(procs) == 1:
            pname = procs[0]
            rule = self._find_app_rule_for_proc(row, pname)
            if rule is None:
                self._btn_fw_proc.config(text=f'⛔ Bloquear {pname[:18]}', bg=DANGER_BG, state='normal')
            elif rule.get('enabled'):
                self._btn_fw_proc.config(text=f'⏸ Desab. {pname[:18]}', bg=WARN_BTN_BG, state='normal')
            else:
                self._btn_fw_proc.config(text=f'⛔ Reab. {pname[:18]}', bg=OK_BTN_BG, state='normal')
        else:
            any_blocked = any(
                (self._find_app_rule_for_proc(row, p) or {}).get('enabled') for p in procs
            )
            self._btn_fw_proc.config(
                text=f'Firewall proc. ({len(procs)}) ▾',
                bg=WARN_BTN_BG if any_blocked else DANGER_BG,
                state='normal',
            )

    # -- Firewall Rules Manager Dialog ----------------------------------------
    def _close_fw_dialog(self):
        if self._fw_dialog is not None:
            try:
                if self._fw_dialog.winfo_exists():
                    self._fw_dialog.destroy()
            except tk.TclError:
                pass
        self._fw_dialog = None
        self._fw_dialog_tree = None

    def _open_fw_manager_dialog(self):
        if self.window is None or not self.window.winfo_exists():
            return
        if self._fw_dialog is not None and self._fw_dialog.winfo_exists():
            bring_window_to_front(self._fw_dialog)
            self._populate_fw_dialog_tree()
            self._refresh_firewall_async()
            return

        s = self._scale
        pt_sm = scaled_pt(8, s)
        pt_md = scaled_pt(9, s)
        dlg = tk.Toplevel(self.window)
        dlg.title('SysMonitor · Regras de Firewall')
        dlg.configure(bg=BG)
        dlg.transient(self.window)
        dw = scaled_px(760, s, minimum=600)
        dh = scaled_px(400, s, minimum=320)
        work = self.work_area()
        if work:
            dlg.geometry(centered_geometry(work, dw, dh))
        else:
            dlg.geometry(f'{dw}x{dh}')
        dlg.protocol('WM_DELETE_WINDOW', self._close_fw_dialog)
        dlg.bind('<Escape>', lambda _e: self._close_fw_dialog())
        self._fw_dialog = dlg

        hdr = tk.Frame(dlg, bg=BG, padx=10, pady=8)
        hdr.pack(fill='x')
        tk.Label(
            hdr,
            text='Regras de bloqueio criadas pelo SysMonitor no Firewall do Windows (entrada e saída):',
            bg=BG, fg=FG, font=('Segoe UI', pt_md, 'bold'), anchor='w',
        ).pack(side='left', fill='x', expand=True)

        body = tk.Frame(dlg, bg=BG, padx=10)
        body.pack(fill='both', expand=True)

        style_name = f'SysMonIP_{s}.Treeview'
        cols = ('kind', 'display', 'state', 'target')
        tree = ttk.Treeview(body, columns=cols, show='headings', selectmode='browse', style=style_name)
        tree.heading('kind', text='Tipo')
        tree.heading('display', text='Alvo')
        tree.heading('state', text='Estado')
        tree.heading('target', text='IP / Caminho do executável')
        fw_min = scaled_px(45, s, minimum=36)
        tree.column('kind', width=scaled_px(76, s, minimum=60), minwidth=fw_min, anchor='center', stretch=False)
        tree.column('display', width=scaled_px(170, s, minimum=120), minwidth=fw_min, anchor='w', stretch=False)
        tree.column('state', width=scaled_px(108, s, minimum=90), minwidth=fw_min, anchor='center', stretch=False)
        tree.column('target', width=scaled_px(360, s, minimum=220), minwidth=fw_min, anchor='w', stretch=True)
        tree.tag_configure('fw_on', background=BLOCKED_EVEN_BG, foreground='#ffd2d2')
        tree.tag_configure('fw_off', background=DISABLED_EVEN_BG, foreground='#f3d8a8')

        ysb = ttk.Scrollbar(body, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=ysb.set)
        tree.grid(row=0, column=0, sticky='nsew')
        ysb.grid(row=0, column=1, sticky='ns')
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        self._fw_dialog_tree = tree

        btns = tk.Frame(dlg, bg=BG, padx=10, pady=8)
        btns.pack(fill='x')
        _flat_btn(btns, 'Habilitar / Desabilitar', self._fw_dialog_toggle_selected, font_pt=pt_sm, bg=WARN_BTN_BG).pack(side='left', padx=(0, 6))
        _flat_btn(btns, 'Remover regra', self._fw_dialog_delete_selected, font_pt=pt_sm, bg=DANGER_BG).pack(side='left', padx=(0, 6))
        _flat_btn(btns, 'Atualizar', self._refresh_firewall_async, font_pt=pt_sm).pack(side='left', padx=(0, 6))
        _flat_btn(btns, 'Abrir Firewall do Windows (wf.msc)', self._open_windows_firewall_mmc, font_pt=pt_sm).pack(side='left')
        _flat_btn(btns, 'Fechar', self._close_fw_dialog, font_pt=pt_sm).pack(side='right')

        self._populate_fw_dialog_tree()
        self._refresh_firewall_async()

    def _populate_fw_dialog_tree(self):
        tree = self._fw_dialog_tree
        if tree is None or self._fw_dialog is None or not self._fw_dialog.winfo_exists():
            return
        sel = tree.selection()
        sel_id = sel[0] if sel else None
        for item in tree.get_children(''):
            tree.delete(item)
        rules = self.firewall.rules() if self.firewall is not None else []
        for r in rules:
            kind_lbl = 'IP' if r['kind'] == 'ip' else 'Processo'
            state_lbl = '⛔ Ativa' if r['enabled'] else '⏸ Desabilitada'
            tag = 'fw_on' if r['enabled'] else 'fw_off'
            tree.insert('', 'end', iid=r['id'], values=(kind_lbl, r['display'], state_lbl, r['target']), tags=(tag,))
        if sel_id and tree.exists(sel_id):
            tree.selection_set(sel_id)

    def _fw_dialog_selected_rule(self):
        if self._fw_dialog_tree is None or self.firewall is None:
            return None
        sel = self._fw_dialog_tree.selection()
        if not sel:
            return None
        rid = sel[0]
        for r in self.firewall.rules():
            if r['id'] == rid:
                return r
        return None

    def _fw_dialog_toggle_selected(self):
        rule = self._fw_dialog_selected_rule()
        if rule is None:
            return
        self._action_toggle_rule(rule, not rule.get('enabled'))

    def _fw_dialog_delete_selected(self):
        rule = self._fw_dialog_selected_rule()
        if rule is None:
            return
        self._action_delete_rule(rule)

    def _open_windows_firewall_mmc(self):
        if os.name != 'nt':
            return
        try:
            subprocess.Popen(['mmc.exe', 'wf.msc'])
        except OSError:
            pass

    # -- IP Reputation & Suspicious IPs Dialog --------------------------------
    def _attach_reputation(self, row):
        if self.reputation is None:
            rep = {'level': 'none', 'score': 0, 'label': '--', 'is_suspicious': False, 'sources': [], 'reasons': []}
        else:
            rep = self.reputation.assess_row(row)
        row['rep_level'] = rep['level']
        row['rep_score'] = rep['score']
        row['rep_label'] = rep['label']
        row['rep_suspicious'] = rep['is_suspicious']
        row['rep_sources'] = rep['sources']
        row['rep_reasons'] = rep['reasons']
        return row

    def _maybe_refresh_reputation_async(self, force=False):
        if self.reputation is None:
            return
        if not force:
            # Skip auto network fetch when running without a disk cache (e.g. unit tests) or while paused.
            if self.reputation.cache_path is None:
                return
            if self.enricher is not None and self.enricher.paused:
                return
        if self.reputation.refresh_async(force=force):
            self._rep_was_refreshing = True
            self._schedule_rep_poll()
            self._update_suspicious_status_label()

    def _schedule_rep_poll(self):
        if self.window is None or not self.window.winfo_exists():
            return
        if self._rep_poll_after_id is not None:
            return
        self._rep_poll_after_id = self.window.after(300, self._poll_reputation_refresh)

    def _poll_reputation_refresh(self):
        self._rep_poll_after_id = None
        if self.window is None or not self.window.winfo_exists():
            return
        if self.reputation is not None and self.reputation.refreshing:
            self._update_suspicious_status_label()
            self._schedule_rep_poll()
            return
        if self._rep_was_refreshing:
            self._rep_was_refreshing = False
            self._refresh_now()
            self._populate_suspicious_dialog()

    def _collect_all_suspicious_rows(self):
        """Scan all known IPs (active + full history + Firewall-blocked) and return suspicious rows sorted by risk."""
        now = self.clock()
        rep = self.monitor.query_report(
            start_ts=None,
            end_ts=None,
            live_only=False,
            family='all',
            proto='all',
            scope='public',
            search='',
            sort_by='total_bytes',
            descending=True,
            now=now,
        )
        rows = []
        seen = set()
        for r in rep['rows']:
            fw_code, fw_label, ip_rule, app_rules = row_firewall_status(
                r, self._fw_by_ip, self._fw_by_app_path, self._fw_by_app_name,
            )
            rc = dict(r)
            rc['fw_status'] = fw_code
            rc['fw_label'] = fw_label
            rc['fw_ip_rule'] = ip_rule
            rc['fw_app_rules'] = app_rules
            self._attach_reputation(rc)
            seen.add(r['ip'])
            if rc['rep_suspicious']:
                rows.append(rc)

        if self._fw_by_ip:
            for extra in self._build_fw_only_rows(seen, ignore_filters=True):
                if extra.get('scope') != 'public':
                    continue
                self._attach_reputation(extra)
                if extra['rep_suspicious']:
                    rows.append(extra)

        rows.sort(
            key=lambda r: (r.get('rep_score', 0), 1 if r.get('active') else 0, r.get('total_bytes', 0), r['ip']),
            reverse=True,
        )
        return rows

    def _update_suspicious_button(self, rows):
        if self._susp_btn is None:
            return
        susp = [r for r in rows if r.get('rep_suspicious')]
        n = len(susp)
        if n == 0:
            self._susp_btn.config(text='Suspeitos (0)', bg=BTN_BG)
        elif any(r.get('rep_level') in ('critical', 'high') for r in susp):
            self._susp_btn.config(text=f'⚠ Suspeitos ({n})', bg=DANGER_BG)
        else:
            self._susp_btn.config(text=f'⚠ Suspeitos ({n})', bg=WARN_BTN_BG)

    def _close_suspicious_dialog(self):
        if self._susp_dialog is not None:
            try:
                if self._susp_dialog.winfo_exists():
                    self._susp_dialog.destroy()
            except tk.TclError:
                pass
        self._susp_dialog = None
        self._susp_dialog_tree = None
        self._susp_status_lbl = None

    def _open_suspicious_dialog(self):
        if self.window is None or not self.window.winfo_exists():
            return
        if self._susp_dialog is not None and self._susp_dialog.winfo_exists():
            bring_window_to_front(self._susp_dialog)
            self._populate_suspicious_dialog()
            return

        s = self._scale
        pt_sm = scaled_pt(8, s)
        pt_md = scaled_pt(9, s)
        dlg = tk.Toplevel(self.window)
        dlg.title('SysMonitor · IPs Suspeitos e Reputação')
        dlg.configure(bg=BG)
        dlg.transient(self.window)
        dw = scaled_px(1020, s, minimum=760)
        dh = scaled_px(500, s, minimum=380)
        work = self.work_area()
        if work:
            dlg.geometry(centered_geometry(work, dw, dh))
        else:
            dlg.geometry(f'{dw}x{dh}')
        dlg.protocol('WM_DELETE_WINDOW', self._close_suspicious_dialog)
        dlg.bind('<Escape>', lambda _e: self._close_suspicious_dialog())
        self._susp_dialog = dlg

        hdr = tk.Frame(dlg, bg=BG, padx=10, pady=8)
        hdr.pack(fill='x')
        tk.Label(
            hdr,
            text='IPs suspeitos ou com reputação baixa (todo o histórico + conexões ativas + bloqueados):',
            bg=BG, fg=FG, font=('Segoe UI', pt_md, 'bold'), anchor='w',
        ).pack(fill='x')
        tk.Label(
            hdr,
            text='Cruzamento 100% local com listas públicas (Spamhaus DROP v4/v6/ASN, Feodo C2, Emerging Threats, CINS Army, Tor Exit) + heurísticas locais de portas, processos e upload. Seus IPs nunca são enviados para serviços de reputação.',
            bg=BG, fg=DIM_FG, font=('Segoe UI', max(7, pt_sm - 1)), anchor='w', justify='left',
            wraplength=scaled_px(980, s, minimum=680),
        ).pack(fill='x', pady=(2, 4))

        status_bar = tk.Frame(dlg, bg=CARD_BG, padx=8, pady=5, highlightbackground=CARD_BORDER, highlightthickness=1)
        status_bar.pack(fill='x', padx=10, pady=(0, 6))
        self._susp_status_lbl = tk.Label(status_bar, text='', bg=CARD_BG, fg=FG, font=('Segoe UI', pt_sm), anchor='w')
        self._susp_status_lbl.pack(side='left', fill='x', expand=True)
        _flat_btn(status_bar, 'Ver fontes', self._show_reputation_sources_info, font_pt=pt_sm).pack(side='right', padx=(4, 0))
        _flat_btn(status_bar, 'Atualizar listas agora', lambda: self._maybe_refresh_reputation_async(force=True),
                  font_pt=pt_sm, bg=ACTIVE_BG).pack(side='right', padx=(4, 0))

        body = tk.Frame(dlg, bg=BG, padx=10)
        body.pack(fill='both', expand=True)

        style_name = f'SysMonIP_{s}.Treeview'
        cols = ('risk', 'score', 'ip', 'country', 'state', 'firewall', 'procs', 'origin', 'reasons')
        tree = ttk.Treeview(body, columns=cols, show='headings', selectmode='browse', style=style_name)
        headings = (
            ('risk', 'Risco', 94, 'center'),
            ('score', 'Score', 48, 'center'),
            ('ip', 'IP', 136, 'w'),
            ('country', 'País', 46, 'center'),
            ('state', 'Estado', 82, 'center'),
            ('firewall', 'Firewall', 72, 'center'),
            ('procs', 'Processos', 120, 'w'),
            ('origin', 'Origem', 175, 'w'),
            ('reasons', 'Motivos (por que é suspeito)', 300, 'w'),
        )
        smin = scaled_px(40, s, minimum=32)
        for cid, htxt, wpx, anc in headings:
            tree.heading(cid, text=htxt)
            tree.column(cid, width=scaled_px(wpx, s, minimum=36), minwidth=smin, anchor=anc, stretch=(cid == 'reasons'))

        tree.tag_configure('susp_crit', background=BLOCKED_EVEN_BG, foreground='#ffd2d2')
        tree.tag_configure('susp_high', background=SUSP_HIGH_EVEN_BG, foreground='#ffcfbe')
        tree.tag_configure('susp_med', background=SUSP_WARN_EVEN_BG, foreground='#f6e2a6')
        tree.tag_configure('susp_low', background=CARD_BG, foreground='#f3e3b0')

        ysb = ttk.Scrollbar(body, orient='vertical', command=tree.yview)
        xsb = ttk.Scrollbar(body, orient='horizontal', command=tree.xview)
        tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        tree.grid(row=0, column=0, sticky='nsew')
        ysb.grid(row=0, column=1, sticky='ns')
        xsb.grid(row=1, column=0, sticky='ew')
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        tree.bind('<Double-1>', lambda _e: self._susp_dialog_focus_main())
        self._susp_dialog_tree = tree

        btns = tk.Frame(dlg, bg=BG, padx=10, pady=8)
        btns.pack(fill='x')
        _flat_btn(btns, '⛔ Bloquear IP no Firewall', self._susp_dialog_block_selected, font_pt=pt_sm, bg=DANGER_BG, active_bg=DANGER_ACTIVE).pack(side='left', padx=(0, 6))
        _flat_btn(btns, 'Ver na tabela principal', self._susp_dialog_focus_main, font_pt=pt_sm).pack(side='left', padx=(0, 6))
        _flat_btn(btns, 'AbuseIPDB ↗', lambda: self._susp_dialog_open_url('abuseipdb'), font_pt=pt_sm).pack(side='left', padx=(0, 4))
        _flat_btn(btns, 'VirusTotal ↗', lambda: self._susp_dialog_open_url('virustotal'), font_pt=pt_sm).pack(side='left', padx=(0, 4))
        _flat_btn(btns, 'Shodan ↗', lambda: self._susp_dialog_open_url('shodan'), font_pt=pt_sm).pack(side='left', padx=(0, 6))
        _flat_btn(btns, 'Fechar', self._close_suspicious_dialog, font_pt=pt_sm).pack(side='right')

        self._populate_suspicious_dialog()

    def _update_suspicious_status_label(self):
        if self._susp_status_lbl is None or self._susp_dialog is None or not self._susp_dialog.winfo_exists():
            return
        if self.reputation is None:
            self._susp_status_lbl.config(text='Verificador de reputação indisponível.')
            return
        st = self.reputation.stats()
        if st['refreshing']:
            self._susp_status_lbl.config(text='Atualizando listas públicas de reputação em segundo plano…', fg=DOWN_FG)
            return
        if st['total_entries'] > 0:
            ts_str = format_timestamp(st['last_refresh_ts']) if st['last_refresh_ts'] else '--'
            self._susp_status_lbl.config(
                text=(
                    f"Base local carregada: {st['total_entries']:,} entradas "
                    f"({st['total_ips']:,} IPs · {st['total_cidrs']:,} CIDRs · {st['total_asns']:,} ASNs)   |   "
                    f"Listas OK: {st['feeds_ok']}/{st['feeds_total']}   |   Atualizada: {ts_str}"
                ).replace(',', '.'),
                fg=OK_FG,
            )
        else:
            self._susp_status_lbl.config(
                text='Listas públicas ainda não baixadas (apenas heurísticas locais ativas). Clique em "Atualizar listas agora".',
                fg=WARN_FG,
            )

    def _populate_suspicious_dialog(self):
        self._update_suspicious_status_label()
        tree = self._susp_dialog_tree
        if tree is None or self._susp_dialog is None or not self._susp_dialog.winfo_exists():
            return
        sel = tree.selection()
        sel_ip = sel[0] if sel else None
        for item in tree.get_children(''):
            tree.delete(item)
        susp_rows = self._collect_all_suspicious_rows()
        self._susp_rows_by_ip = {r['ip']: r for r in susp_rows}
        for r in susp_rows:
            if r['active']:
                st_lbl = f"● Ativa ({r['tcp_conns']})" if r.get('tcp_conns', 0) > 0 else '● Ativa'
            elif r.get('fw_only'):
                st_lbl = '⛔ Bloqueado' if r.get('fw_status') == 'blocked' else '⏸ Regra desab.'
            else:
                st_lbl = 'Histórico'
            procs_str = ', '.join(r.get('procs', ())[:3]) or '--'
            reasons_str = ' | '.join(r.get('rep_reasons') or ()) or '--'
            lvl = r.get('rep_level', 'low')
            tag = 'susp_crit' if lvl == 'critical' else ('susp_high' if lvl == 'high' else ('susp_med' if lvl == 'medium' else 'susp_low'))
            tree.insert(
                '', 'end', iid=r['ip'],
                values=(
                    r.get('rep_label', '--'),
                    f"{r.get('rep_score', 0)}",
                    r['ip'],
                    r.get('country_code') or '--',
                    st_lbl,
                    r.get('fw_label', '--'),
                    procs_str,
                    r.get('origin', ''),
                    reasons_str,
                ),
                tags=(tag,),
            )
        if sel_ip and tree.exists(sel_ip):
            tree.selection_set(sel_ip)

    def _show_reputation_sources_info(self):
        if self.reputation is None or self._susp_dialog is None:
            return
        st = self.reputation.stats()
        lines = []
        for f in st['feeds']:
            icon = '✓' if f['ok'] else '✗'
            detail = f"{f['count']} entradas" if f['ok'] else (f['error'] or 'não baixada ainda')
            lines.append(f"{icon} {f['name']}: {detail}")
        messagebox.showinfo(
            'SysMonitor · Fontes de Reputação',
            'Fontes públicas baixadas localmente (seus IPs nunca são enviados para fora):\n\n'
            + '\n'.join(lines)
            + '\n\nHeurísticas locais (sempre ativas offline):\n'
              '• Portas remotas de alto risco (4444, 1337, 31337, IRC, Telnet, SMB/RDP/VNC públicos, Stratum, Tor)\n'
              '• Executáveis conectando à internet a partir de pastas Temp/Downloads/Users\\Public\n'
              '• Upload elevado (>10 MB e ≥5× download) para destino sem organização/rDNS',
            parent=self._susp_dialog,
        )

    def _susp_dialog_selected_ip(self):
        if self._susp_dialog_tree is None:
            return None
        sel = self._susp_dialog_tree.selection()
        return sel[0] if sel else None

    def _susp_dialog_block_selected(self):
        ip = self._susp_dialog_selected_ip()
        if not ip:
            return
        ip_rule = self._fw_by_ip.get(ip)
        if ip_rule is None:
            self._action_block_ip(ip)
        elif ip_rule.get('enabled'):
            messagebox.showinfo(self.title, f'O IP {ip} já está bloqueado no Firewall do Windows.', parent=self._susp_dialog)
        else:
            self._action_toggle_rule(ip_rule, True)

    def _susp_dialog_focus_main(self):
        ip = self._susp_dialog_selected_ip()
        if not ip:
            return
        self._preset = 'all'
        self._state_filter = 'all'
        if self._state_var is not None:
            self._state_var.set(dict(STATE_FILTERS)['all'])
        if self._search_var is not None:
            self._search_var.set('')
        self._search_text = ''
        self._update_preset_buttons()
        self._refresh_now()
        if self._tree is not None and self._tree.exists(ip):
            self._tree.selection_set(ip)
            self._tree.see(ip)
            self._selected_ip = ip
            self._render_selected_details()
            bring_window_to_front(self.window)

    def _susp_dialog_open_url(self, service):
        ip = self._susp_dialog_selected_ip()
        if ip:
            self._open_ip_lookup_url(ip, service)

    def _open_ip_lookup_url(self, ip, service):
        urls = build_lookup_urls(ip)
        url = urls.get(service)
        if not url:
            return
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def _build_fw_only_rows(self, existing_ips, ignore_filters=False):
        """Build synthetic rows for Firewall-blocked IPs that have no traffic/session in the current window."""
        missing_ips = [ip for ip in self._fw_by_ip if ip not in existing_ips]
        if not missing_ips:
            return []
        store = getattr(self.monitor, 'store', None)
        infos = store.get_ip_infos(missing_ips) if store is not None else {}
        search_q = '' if ignore_filters else (self._search_text or '').strip().lower()
        extra = []
        for ip in missing_ips:
            rule = self._fw_by_ip[ip]
            info = infos.get(ip)
            norm_ip, fam = normalize_ip(ip)
            ip_fam = (info.get('family') if info else None) or fam or 'ipv4'
            if not ignore_filters and self._family_filter in ('ipv4', 'ipv6') and ip_fam != self._family_filter:
                continue
            ip_scope, ip_scope_label = (
                (info['scope'], info['scope_label'])
                if info and info.get('scope')
                else classify_ip_scope(ip)
            )
            if not ignore_filters:
                if self._scope_filter == 'no_loopback' and ip_scope == 'loopback':
                    continue
                elif self._scope_filter == 'public' and ip_scope != 'public':
                    continue
                elif self._scope_filter == 'local' and ip_scope == 'public':
                    continue
            info_view = dict(info) if info else {
                'ip': norm_ip or ip, 'family': ip_fam, 'scope': ip_scope, 'scope_label': ip_scope_label,
                'status': 'local' if ip_scope != 'public' else 'pending',
            }
            origin_short = format_origin_short(info_view)
            eff_cc = (info_view.get('country_code') or info_view.get('rdap_country') or '').strip().upper()
            if search_q:
                haystack = ' '.join([
                    ip, origin_short,
                    info_view.get('ptr', ''), info_view.get('org', ''), info_view.get('isp', ''),
                    info_view.get('asn', ''), info_view.get('country', ''), info_view.get('region', ''),
                    info_view.get('city', ''), info_view.get('domain', ''), info_view.get('cidr', ''),
                    info_view.get('net_name', ''), info_view.get('rir', ''),
                ]).lower()
                if search_q not in haystack:
                    continue
            fw_code = 'blocked' if rule.get('enabled') else 'disabled'
            fw_label = '⛔ IP' if rule.get('enabled') else '⏸ IP'
            extra.append({
                'ip': ip,
                'family': ip_fam,
                'scope': ip_scope,
                'scope_label': ip_scope_label,
                'country_code': eff_cc,
                'active': False,
                'fw_only': True,
                'tcp_conns': 0,
                'protos': [],
                'procs': [],
                'proc_paths': {},
                'ports': [],
                'local_ports': [],
                'live_rx_bps': 0.0,
                'live_tx_bps': 0.0,
                'live_total_bps': 0.0,
                'rx_bytes': 0,
                'tx_bytes': 0,
                'total_bytes': 0,
                'connected_s': 0.0,
                'current_session_s': 0.0,
                'session_count': 0,
                'first_seen': None,
                'last_seen': None,
                'origin': origin_short,
                'info': info_view,
                'fw_status': fw_code,
                'fw_label': fw_label,
                'fw_ip_rule': rule,
                'fw_app_rules': [],
            })
        return extra

    def _sort_rows_in_place(self, rows):
        if self._sort_by == 'firewall':
            rank = {'blocked': 2, 'disabled': 1, 'none': 0}
            rows.sort(
                key=lambda r: (rank.get(r.get('fw_status', 'none'), 0), r['total_bytes'], r['ip']),
                reverse=bool(self._sort_desc),
            )
            return
        if self._sort_by == 'risk':
            rows.sort(
                key=lambda r: (r.get('rep_score', 0), 1 if r.get('active') else 0, r['total_bytes'], r['ip']),
                reverse=bool(self._sort_desc),
            )
            return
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
        key_fn = sort_keys.get(self._sort_by, sort_keys['total_bytes'])
        rows.sort(key=key_fn, reverse=bool(self._sort_desc))

    # -- Table rendering & selection ------------------------------------------
    def _refresh_now(self):
        if self.window is None or not self.window.winfo_exists() or self._tree is None:
            return
        now = self.clock()
        start_ts, end_ts, _preset_live, period_label = compute_window_bounds(
            self._preset, self._custom_start, self._custom_end, now=now,
        )
        live_only = (self._state_filter == 'active')
        query_sort = 'total_bytes' if self._sort_by in ('firewall', 'risk') else self._sort_by
        report = self.monitor.query_report(
            start_ts=start_ts,
            end_ts=end_ts,
            live_only=live_only,
            family=self._family_filter,
            proto=self._proto_filter,
            scope=self._scope_filter,
            search=self._search_text,
            sort_by=query_sort,
            descending=self._sort_desc,
            now=now,
        )

        # Attach Firewall status and Reputation risk to each row.
        rows = []
        seen_ips = set()
        for r in report['rows']:
            fw_code, fw_label, ip_rule, app_rules = row_firewall_status(
                r, self._fw_by_ip, self._fw_by_app_path, self._fw_by_app_name,
            )
            r_copy = dict(r)
            r_copy['fw_status'] = fw_code
            r_copy['fw_label'] = fw_label
            r_copy['fw_ip_rule'] = ip_rule
            r_copy['fw_app_rules'] = app_rules
            self._attach_reputation(r_copy)
            rows.append(r_copy)
            seen_ips.add(r['ip'])

        # Include Firewall-blocked IPs even if they had zero traffic/sessions in the selected window.
        added_fw = False
        if self._state_filter in ('all', 'blocked', 'suspicious') and self._fw_by_ip:
            extra_fw = self._build_fw_only_rows(seen_ips)
            if extra_fw:
                for er in extra_fw:
                    self._attach_reputation(er)
                rows.extend(extra_fw)
                added_fw = True

        # Update top Suspeitos (N) counter before narrowing by state filter (so user always sees alerts).
        self._update_suspicious_button(rows)

        if self._state_filter == 'history':
            rows = [r for r in rows if not r['active']]
        elif self._state_filter == 'blocked':
            rows = [r for r in rows if r['fw_status'] in ('blocked', 'disabled')]
        elif self._state_filter == 'suspicious':
            rows = [r for r in rows if r.get('rep_suspicious')]

        if self._state_filter == 'suspicious' and self._sort_by == 'total_bytes':
            rows.sort(
                key=lambda r: (r.get('rep_score', 0), 1 if r.get('active') else 0, r['total_bytes'], r['ip']),
                reverse=True,
            )
        elif added_fw or self._sort_by in ('firewall', 'risk'):
            self._sort_rows_in_place(rows)

        report = dict(report, rows=rows, summary=recompute_report_summary(rows))
        self._last_report = report
        self._last_period_label = period_label

        # Ensure visible pending public IPs are queued for background enrichment.
        if self.enricher is not None and not self.enricher.paused:
            for r in rows[:40]:
                info = r.get('info') or {}
                if info.get('status') in ('pending', None, ''):
                    self.enricher.enqueue(r['ip'], r['family'], priority=1)

        self._render_status(report, period_label)
        self._render_table(rows)
        self._render_selected_details()

    def _render_status(self, report, period_label):
        s = report['summary']
        extras = []
        if self.enricher is not None:
            pend = self.enricher.pending_count()
            if pend > 0:
                extras.append(f'Consultando {pend} IP(s)…')
        if self._fw_status_msg:
            extras.append(self._fw_status_msg)
        if s.get('suspicious_ips', 0) > 0:
            extras.append(f"⚠ Suspeitos: {s['suspicious_ips']}")
        if self.reputation is not None and self.reputation.refreshing:
            extras.append('Atualizando listas de reputação…')
        q_txt = ('  ·  ' + ' · '.join(extras)) if extras else ''
        summary_text = (
            f"{period_label}   |   IPs: {len(report['rows'])} ({s['active_ips']} ativos)   "
            f"|   IPv4: {s['ipv4_count']}  IPv6: {s['ipv6_count']}   "
            f"|   Agora: ↓ {format_rate_bps(s['live_rx_bps'], unit=self._rate_unit)}  "
            f"↑ {format_rate_bps(s['live_tx_bps'], unit=self._rate_unit)}   "
            f"|   Período: ↓ {format_bytes(s['rx_bytes'])}  ↑ {format_bytes(s['tx_bytes'])} "
            f"(Total {format_bytes(s['total_bytes'])}){q_txt}"
        )
        if self._summary_lbl is not None:
            self._summary_lbl.config(text=summary_text)
        if self._etw_lbl is not None and self._etw_btn is not None:
            if report.get('etw_available'):
                self._etw_lbl.config(text='● Medição real por IP (ETW ativo)', fg=OK_FG)
                self._etw_btn.pack_forget()
            else:
                self._etw_lbl.config(text='⚠ Sem bytes/UDP (helper ETW parado)', fg=WARN_FG)
                if not self._etw_btn.winfo_ismapped():
                    self._etw_btn.pack(side='right', padx=(6, 0))

    def _render_table(self, rows):
        tree = self._tree
        if tree is None:
            return
        y_first = tree.yview()[0]
        self._rows_by_ip = {r['ip']: r for r in rows}

        existing = set(tree.get_children(''))
        new_order = []
        for idx, r in enumerate(rows):
            ip = r['ip']
            new_order.append(ip)
            info = r.get('info') or {}
            fkey, flbl = resolve_flag_key(r)
            flag_img = self._flag_cache.get(fkey) if self._flag_cache is not None else ''

            fam = 'IPv4' if r['family'] == 'ipv4' else 'IPv6'
            protos = '+'.join(p.upper() for p in r.get('protos', ())) or '--'
            if r['active']:
                state_str = f"● Ativa ({r['tcp_conns']})" if r.get('tcp_conns', 0) > 0 else '● Ativa'
            elif r.get('fw_only'):
                state_str = '⛔ Bloqueado' if r.get('fw_status') == 'blocked' else '⏸ Regra desab.'
            else:
                state_str = 'Encerrada'
            procs_str = ', '.join(r.get('procs', ())[:3]) or '--'
            if len(r.get('procs', ())) > 3:
                procs_str += f" +{len(r['procs']) - 3}"
            ports_str = ', '.join(r.get('ports', ())[:4]) or '--'
            if len(r.get('ports', ())) > 4:
                ports_str += f" +{len(r['ports']) - 4}"
            asn_str = info.get('asn') or '--'
            ptr_str = info.get('ptr') or '--'
            u = self._rate_unit
            if r['active'] and (r['live_rx_bps'] > 0 or r['live_tx_bps'] > 0):
                live_str = f"↓{format_rate_bps(r['live_rx_bps'], unit=u)} ↑{format_rate_bps(r['live_tx_bps'], unit=u)}"
            elif r['active']:
                live_str = format_rate_bps(0, unit=u)
            else:
                live_str = '--'
            dur_str = format_duration(r.get('connected_s'))
            if r.get('session_count', 0) > 1:
                dur_str += f" ({r['session_count']}x)"
            last_str = format_timestamp(r.get('last_seen'))

            vals = (
                ip, r.get('fw_label', '--'), r.get('rep_label', '--'), fam, protos, state_str, r.get('origin', ''),
                procs_str, ports_str, asn_str, ptr_str,
                live_str, format_bytes(r.get('rx_bytes')), format_bytes(r.get('tx_bytes')),
                format_bytes(r.get('total_bytes')), dur_str, last_str,
            )
            fw_status = r.get('fw_status', 'none')
            rep_lvl = r.get('rep_level', 'none')
            if fw_status == 'blocked':
                tag = 'blocked_even' if idx % 2 == 0 else 'blocked_odd'
            elif fw_status == 'disabled':
                tag = 'disabled_even' if idx % 2 == 0 else 'disabled_odd'
            elif rep_lvl in ('critical', 'high'):
                tag = 'susp_high_even' if idx % 2 == 0 else 'susp_high_odd'
            elif rep_lvl in ('medium', 'low'):
                tag = 'susp_warn_even' if idx % 2 == 0 else 'susp_warn_odd'
            elif r['active']:
                tag = 'active_even' if idx % 2 == 0 else 'active_odd'
            else:
                tag = 'hist_even' if idx % 2 == 0 else 'hist_odd'

            tree_text = f' {flbl}'
            if ip in existing:
                tree.item(ip, text=tree_text, image=flag_img, values=vals, tags=(tag,))
                existing.discard(ip)
            else:
                tree.insert('', 'end', iid=ip, text=tree_text, image=flag_img, values=vals, tags=(tag,))

        for obsolete in existing:
            tree.delete(obsolete)
        for idx, ip in enumerate(new_order):
            tree.move(ip, '', idx)

        if self._selected_ip and self._selected_ip in self._rows_by_ip:
            if tree.selection() != (self._selected_ip,):
                tree.selection_set(self._selected_ip)
        tree.yview_moveto(y_first)

    def _on_row_select(self, _event=None):
        if self._tree is None:
            return
        sel = self._tree.selection()
        if not sel:
            return
        ip = sel[0]
        self._selected_ip = ip
        row = self._rows_by_ip.get(ip)
        if row and self.enricher is not None:
            info = row.get('info') or {}
            if info.get('status') in ('pending', 'partial', 'error', None, ''):
                self.enricher.enqueue(ip, row['family'], priority=0)
        self._render_selected_details()

    def _rebuild_row_menu(self, row):
        menu = self._row_menu
        menu.delete(0, 'end')
        ip = row['ip']
        menu.add_command(label='Copiar IP', command=self._copy_selected_ip)
        menu.add_command(label='Copiar todos os detalhes', command=self._copy_selected_details)
        menu.add_separator()

        # Firewall IP actions
        ip_rule = self._fw_by_ip.get(ip)
        if ip_rule is None:
            menu.add_command(label=f'⛔ Bloquear IP no Firewall ({ip})', command=lambda: self._action_block_ip(ip))
        elif ip_rule.get('enabled'):
            menu.add_command(label=f'⏸ Desabilitar bloqueio do IP ({ip})',
                             command=lambda r=ip_rule: self._action_toggle_rule(r, False))
            menu.add_command(label=f'🗑 Remover regra do IP ({ip})',
                             command=lambda r=ip_rule: self._action_delete_rule(r))
        else:
            menu.add_command(label=f'⛔ Reabilitar bloqueio do IP ({ip})',
                             command=lambda r=ip_rule: self._action_toggle_rule(r, True))
            menu.add_command(label=f'🗑 Remover regra do IP ({ip})',
                             command=lambda r=ip_rule: self._action_delete_rule(r))

        # Firewall Process actions
        procs = [p for p in (row.get('procs') or ()) if p]
        if len(procs) == 1:
            pname = procs[0]
            prule = self._find_app_rule_for_proc(row, pname)
            if prule is None:
                menu.add_command(label=f'⛔ Bloquear processo ({pname})',
                                 command=lambda p=pname, r=row: self._action_block_process(r, p))
            elif prule.get('enabled'):
                menu.add_command(label=f'⏸ Desabilitar bloqueio de {pname}',
                                 command=lambda r=prule: self._action_toggle_rule(r, False))
                menu.add_command(label=f'🗑 Remover regra de {pname}',
                                 command=lambda r=prule: self._action_delete_rule(r))
            else:
                menu.add_command(label=f'⛔ Reabilitar bloqueio de {pname}',
                                 command=lambda r=prule: self._action_toggle_rule(r, True))
                menu.add_command(label=f'🗑 Remover regra de {pname}',
                                 command=lambda r=prule: self._action_delete_rule(r))
        elif len(procs) > 1:
            pt_sm = scaled_pt(8, self._scale)
            sub = tk.Menu(menu, tearoff=0, bg=CARD_BG, fg=FG,
                          activebackground=ACTIVE_BG, activeforeground='#ffffff',
                          font=('Segoe UI', pt_sm))
            for pname in procs:
                prule = self._find_app_rule_for_proc(row, pname)
                if prule is None:
                    sub.add_command(label=f'⛔ Bloquear {pname}',
                                    command=lambda p=pname, r=row: self._action_block_process(r, p))
                elif prule.get('enabled'):
                    sub.add_command(label=f'⏸ Desabilitar bloqueio de {pname}',
                                    command=lambda r=prule: self._action_toggle_rule(r, False))
                    sub.add_command(label=f'🗑 Remover regra de {pname}',
                                    command=lambda r=prule: self._action_delete_rule(r))
                else:
                    sub.add_command(label=f'⛔ Reabilitar bloqueio de {pname}',
                                    command=lambda r=prule: self._action_toggle_rule(r, True))
                    sub.add_command(label=f'🗑 Remover regra de {pname}',
                                    command=lambda r=prule: self._action_delete_rule(r))
            menu.add_cascade(label='Firewall por processo', menu=sub)

        menu.add_separator()
        if row.get('scope') == 'public':
            pt_sm = scaled_pt(8, self._scale)
            inv = tk.Menu(menu, tearoff=0, bg=CARD_BG, fg=FG,
                          activebackground=ACTIVE_BG, activeforeground='#ffffff',
                          font=('Segoe UI', pt_sm))
            inv.add_command(label='AbuseIPDB (reputação) ↗', command=lambda target=ip: self._open_ip_lookup_url(target, 'abuseipdb'))
            inv.add_command(label='VirusTotal (malware/histórico) ↗', command=lambda target=ip: self._open_ip_lookup_url(target, 'virustotal'))
            inv.add_command(label='Shodan (portas/serviços) ↗', command=lambda target=ip: self._open_ip_lookup_url(target, 'shodan'))
            menu.add_cascade(label='🔍 Investigar IP online', menu=inv)
        menu.add_command(label='Abrir lista de IPs suspeitos…', command=self._open_suspicious_dialog)
        menu.add_command(label='Gerenciar regras de Firewall…', command=self._open_fw_manager_dialog)
        menu.add_command(label='Reconsultar origem (rDNS + GeoIP + RDAP)', command=self._requery_selected)

    def _on_tree_right_click(self, event):
        if self._tree is None:
            return
        region = self._tree.identify_region(event.x, event.y)
        if region == 'heading':
            self._popup_columns_menu(event.x_root, event.y_root)
            return
        iid = self._tree.identify_row(event.y)
        if iid and self._row_menu is not None:
            self._tree.selection_set(iid)
            self._selected_ip = iid
            self._render_selected_details()
            row = self._rows_by_ip.get(iid)
            if row:
                self._rebuild_row_menu(row)
                try:
                    self._row_menu.tk_popup(event.x_root, event.y_root)
                finally:
                    self._row_menu.grab_release()

    def _render_selected_details(self):
        if self._detail_title is None:
            return
        row = self._rows_by_ip.get(self._selected_ip) if self._selected_ip else None
        self._sync_fw_buttons()
        if row is None:
            if self._detail_flag_lbl is not None:
                self._detail_flag_lbl.config(image='')
            self._detail_title.config(
                text='Selecione um IP na tabela para ver todos os detalhes de origem, rede e tráfego.'
            )
            for lbl in self._detail_cols:
                lbl.config(text='')
            if self._detail_remarks is not None:
                self._detail_remarks.config(text='')
            return

        if self._detail_flag_lbl is not None and self._flag_cache is not None:
            fkey, _flbl = resolve_flag_key(row)
            self._detail_flag_lbl.config(image=self._flag_cache.get(fkey))

        left, mid, right, remarks, sources = format_detail_sections(row, rate_unit=self._rate_unit)
        state_lbl = 'ATIVA AGORA' if row['active'] else 'HISTÓRICO'
        fw_tag = ''
        if row.get('fw_status') == 'blocked':
            fw_tag = f"   [{row.get('fw_label', '⛔ BLOQUEADO')}]"
        elif row.get('fw_status') == 'disabled':
            fw_tag = '   [⏸ REGRA DESABILITADA]'
        rep_tag = ''
        if row.get('rep_suspicious'):
            rep_tag = f"   [{row.get('rep_label', 'SUSPEITO')} {row.get('rep_score', 0)}/100]"
        self._detail_title.config(
            text=f"{row['ip']}   [{row['family'].upper()}]   [{state_lbl}]{fw_tag}{rep_tag}   ·   {row.get('origin', '')}"
        )
        for lbl, pairs in zip(self._detail_cols, (left, mid, right)):
            lbl.config(text='\n'.join(f'{k}: {v}' for k, v in pairs))
        foot = f'Fontes: {sources}'
        if remarks:
            foot = f'Observações RDAP: {remarks}   ·   {foot}'
        if self._detail_remarks is not None:
            self._detail_remarks.config(text=foot)

    def _copy_selected_ip(self):
        if not self._selected_ip or self.window is None:
            return
        self.window.clipboard_clear()
        self.window.clipboard_append(self._selected_ip)

    def _copy_selected_details(self):
        if not self._selected_ip or self.window is None:
            return
        row = self._rows_by_ip.get(self._selected_ip)
        if not row:
            return
        left, mid, right, remarks, sources = format_detail_sections(row, rate_unit=self._rate_unit)
        lines = [f"IP: {row['ip']} ({row['family'].upper()}) - {'Ativa' if row['active'] else 'Histórico'}"]
        for title_s, pairs in (('Localização & DNS', left), ('Rede & RDAP', mid), ('Conexão & Tráfego', right)):
            lines.append(f'\n[{title_s}]')
            for k, v in pairs:
                lines.append(f'{k}: {v}')
        if remarks:
            lines.append(f'\nObservações RDAP: {remarks}')
        lines.append(f'Fontes: {sources}')
        self.window.clipboard_clear()
        self.window.clipboard_append('\n'.join(lines))

    def _requery_selected(self):
        if not self._selected_ip or self.enricher is None:
            return
        row = self._rows_by_ip.get(self._selected_ip)
        fam = row['family'] if row else None
        was_paused = self.enricher.paused
        if was_paused:
            self.enricher.set_paused(False)
            self._sync_enricher_btn()
        self.enricher.enqueue(self._selected_ip, fam, priority=0, force=True)
        if self.window is not None and self.window.winfo_exists():
            self.window.after(1500, self._refresh_now)

    def _default_export_name(self, ext):
        stamp = datetime.fromtimestamp(self.clock()).strftime('%Y-%m-%d_%H-%M')
        return f'sysmonitor-ips-{stamp}.{ext}'

    def _export_csv(self):
        if not self._last_report or self.window is None:
            return
        path = filedialog.asksaveasfilename(
            parent=self.window,
            title='Exportar relatório de IPs (CSV)',
            defaultextension='.csv',
            initialfile=self._default_export_name('csv'),
            filetypes=[('Arquivo CSV', '*.csv'), ('Todos os arquivos', '*.*')],
        )
        if not path:
            return
        try:
            export_report_csv(path, self._last_report)
            messagebox.showinfo(self.title, f'Relatório CSV salvo em:\n{path}', parent=self.window)
        except OSError as exc:
            messagebox.showerror(self.title, f'Erro ao salvar CSV:\n{exc}', parent=self.window)

    def _export_html(self):
        if not self._last_report or self.window is None:
            return
        path = filedialog.asksaveasfilename(
            parent=self.window,
            title='Exportar relatório de IPs (HTML)',
            defaultextension='.html',
            initialfile=self._default_export_name('html'),
            filetypes=[('Página HTML', '*.html'), ('Todos os arquivos', '*.*')],
        )
        if not path:
            return
        try:
            export_report_html(path, self._last_report, period_label=self._last_period_label, rate_unit=self._rate_unit)
            if messagebox.askyesno(self.title, f'Relatório HTML salvo em:\n{path}\n\nDeseja abrir agora?',
                                   parent=self.window):
                try:
                    os.startfile(path)
                except OSError:
                    pass
        except OSError as exc:
            messagebox.showerror(self.title, f'Erro ao salvar HTML:\n{exc}', parent=self.window)
