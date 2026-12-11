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

from country_flags import FlagImageCache, resolve_flag_key
from disk_etw import launch_etw_helper
from firewall_manager import (
    FirewallManager,
    assess_target_risk,
    find_running_exe_by_name,
    index_rules_for_ui,
    row_firewall_status,
)
from ip_history import (
    export_report_csv,
    export_report_html,
    format_bytes,
    format_duration,
    format_rate_bps,
    format_timestamp,
    parse_period_input,
)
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
SELECT_BG = '#284566'

CONFIG_SECTION = 'ip_report'
CONFIG_COLUMNS_KEY = 'columns'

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
    ('family', 'Fam', 'family', 46, 'center', True),
    ('proto', 'Proto', 'active', 64, 'center', True),
    ('state', 'Estado', 'active', 88, 'w', True),
    ('origin', 'Origem (Organização · Local)', 'origin', 225, 'w', True),
    ('procs', 'Processos', 'procs', 130, 'w', True),
    ('ports', 'Portas', 'ports', 84, 'w', False),
    ('asn', 'ASN', 'asn', 74, 'w', False),
    ('ptr', 'PTR / rDNS', 'ptr', 165, 'w', False),
    ('live', 'Agora ↓ / ↑', 'live_rate', 124, 'e', True),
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


def format_detail_sections(row):
    """Build pure structured detail pairs (left_col, mid_col, right_col, remarks, sources) for a row."""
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

    mid = (
        ('ASN', info.get('asn') or '--'),
        ('Organização', info.get('org') or '--'),
        ('Provedor (ISP)', info.get('isp') or '--'),
        ('Domínio / Tipo', ' · '.join(p for p in (info.get('domain'), info.get('conn_type')) if p) or '--'),
        ('CIDR / NetName / RIR', ' · '.join(p for p in (info.get('cidr'), info.get('net_name'), info.get('rir')) if p) or '--'),
        ('Abuse / Registro', ' · '.join(p for p in (info.get('abuse_email'), info.get('rdap_registered'), info.get('rdap_changed')) if p) or '--'),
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
        ('Taxa agora', f"↓ {format_rate_bps(row.get('live_rx_bps'))}  ↑ {format_rate_bps(row.get('live_tx_bps'))}"),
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
                 enable_etw=None, clock=time.time, firewall=None, config=None, config_path=None):
        self.master = master
        self.monitor = monitor
        self.enricher = enricher
        self.work_area = work_area or pointer_work_area
        self.scale_fn = scale_fn or (lambda: 100)
        self.enable_etw = enable_etw or launch_etw_helper
        self.clock = clock
        self.firewall = firewall if firewall is not None else FirewallManager()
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
        self._state_filter = 'all'
        self._family_filter = 'all'
        self._proto_filter = 'all'
        self._scope_filter = 'no_loopback'
        self._search_text = ''
        self._sort_by = 'total_bytes'
        self._sort_desc = True
        self._visible_columns = list(load_ip_report_columns(config))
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

        # Widget references
        self._flag_cache = None
        self._preset_btns = {}
        self._tree = None
        self._summary_lbl = None
        self._etw_lbl = None
        self._etw_btn = None
        self._pause_btn = None
        self._fw_mgr_btn = None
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
            return
        self._scale = self._cur_scale()
        self._build_window()
        self._lift()
        self._sync_fw_indexes()
        self._refresh_now()
        self._refresh_firewall_async()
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
        if self.window is not None:
            for attr in ('_after_id', '_raise_after_id', '_fw_poll_after_id'):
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
        e_search = tk.Entry(flt, textvariable=self._search_var, width=22,
                            bg=ENTRY_BG, fg=FG, insertbackground=FG, relief='flat',
                            highlightthickness=1, highlightbackground=CARD_BORDER,
                            font=('Segoe UI', pt_sm))
        e_search.pack(side='left', padx=(0, 10))

        self._state_var = self._add_filter_menu(flt, 'Estado:', STATE_FILTERS, self._state_filter, pt_sm)
        self._family_var = self._add_filter_menu(flt, 'Família:', FAMILY_FILTERS, self._family_filter, pt_sm)
        self._proto_var = self._add_filter_menu(flt, 'Proto:', PROTO_FILTERS, self._proto_filter, pt_sm)
        self._scope_var = self._add_filter_menu(flt, 'Escopo:', SCOPE_FILTERS, self._scope_filter, pt_sm)

        _flat_btn(flt, 'Limpar', self._reset_filters, font_pt=pt_sm).pack(side='right', padx=(4, 0))
        self._cols_btn = _flat_btn(flt, 'Colunas ▾', self._popup_columns_menu, font_pt=pt_sm)
        self._cols_btn.pack(side='right', padx=(4, 0))
        self._build_columns_menu(win, pt_sm)

        # -- Row 4: Summary KPI strip -----------------------------------------
        self._summary_lbl = tk.Label(win, text='', bg=BG, fg=FG, anchor='w',
                                     padx=12, pady=3, font=('Segoe UI', pt_md))
        self._summary_lbl.pack(fill='x')

        # -- Row 5: Main Treeview table (with #0 flag column) -----------------
        table_frame = tk.Frame(win, bg=BG, padx=10)
        table_frame.pack(fill='both', expand=True)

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

        tree = ttk.Treeview(table_frame, columns=DATA_COLUMN_IDS, show='tree headings',
                            selectmode='browse', style=style_name)
        tree.heading('#0', text=COUNTRY_COL[1], command=lambda: self._toggle_sort(COUNTRY_COL[2]))
        tree.column('#0', width=scaled_px(COUNTRY_COL[3], s, minimum=54), minwidth=48, anchor='w', stretch=False)

        for col_id, heading, sort_key, width_px, anchor, _def in DATA_COLUMNS:
            tree.heading(col_id, text=heading, command=lambda sk=sort_key: self._toggle_sort(sk))
            tree.column(col_id, width=scaled_px(width_px, s, minimum=42), anchor=anchor, stretch=(col_id == 'origin'))

        tree.tag_configure('active_even', background=CARD_BG, foreground=FG)
        tree.tag_configure('active_odd', background=ROW_ALT_BG, foreground=FG)
        tree.tag_configure('hist_even', background=CARD_BG, foreground='#aeb4bd')
        tree.tag_configure('hist_odd', background=ROW_ALT_BG, foreground='#aeb4bd')
        tree.tag_configure('blocked_even', background=BLOCKED_EVEN_BG, foreground='#ffd2d2')
        tree.tag_configure('blocked_odd', background=BLOCKED_ODD_BG, foreground='#ffd2d2')
        tree.tag_configure('disabled_even', background=DISABLED_EVEN_BG, foreground='#f3d8a8')
        tree.tag_configure('disabled_odd', background=DISABLED_ODD_BG, foreground='#f3d8a8')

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
        self._tree = tree
        self._apply_visible_columns(persist=False)

        self._row_menu = tk.Menu(win, tearoff=0, bg=CARD_BG, fg=FG,
                                 activebackground=ACTIVE_BG, activeforeground='#ffffff',
                                 font=('Segoe UI', pt_sm))

        # -- Row 6: Selected IP full details card -----------------------------
        det = tk.Frame(win, bg=CARD_BG, padx=10, pady=8, highlightbackground=CARD_BORDER, highlightthickness=1)
        det.pack(fill='x', padx=10, pady=(6, 10))

        det_head = tk.Frame(det, bg=CARD_BG)
        det_head.pack(fill='x', pady=(0, 6))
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

        cols_frame = tk.Frame(det, bg=CARD_BG)
        cols_frame.pack(fill='x')
        col_widgets = []
        for idx, title_txt in enumerate(('Localização & DNS', 'Rede, Provedor & Registro (RDAP)', 'Conexão & Tráfego no Período')):
            cf = tk.Frame(cols_frame, bg=CARD_BG)
            cf.grid(row=0, column=idx, sticky='nsew', padx=(0 if idx == 0 else 12, 0))
            cols_frame.grid_columnconfigure(idx, weight=1, uniform='detcol')
            tk.Label(cf, text=title_txt, bg=CARD_BG, fg=DOWN_FG,
                     font=('Segoe UI', pt_sm, 'bold'), anchor='w').pack(fill='x', pady=(0, 2))
            body = tk.Label(cf, text='', bg=CARD_BG, fg=FG, font=('Segoe UI', pt_sm),
                            anchor='nw', justify='left', wraplength=scaled_px(350, s, minimum=240))
            body.pack(fill='x', anchor='nw')
            col_widgets.append(body)
        self._detail_cols = tuple(col_widgets)

        self._detail_remarks = tk.Label(det, text='', bg=CARD_BG, fg=DIM_FG,
                                        font=('Segoe UI', max(7, pt_sm - 1)), anchor='w', justify='left',
                                        wraplength=scaled_px(1100, s, minimum=780))
        self._detail_remarks.pack(fill='x', pady=(4, 0))

        self._update_preset_buttons()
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
        self._refresh_now()

    def _reset_filters(self):
        self._search_text = ''
        self._state_filter = 'all'
        self._family_filter = 'all'
        self._proto_filter = 'all'
        self._scope_filter = 'no_loopback'
        if self._search_var is not None:
            self._search_var.set('')
        if self._state_var is not None:
            self._state_var.set(STATE_FILTERS[0][1])
        if self._family_var is not None:
            self._family_var.set(FAMILY_FILTERS[0][1])
        if self._proto_var is not None:
            self._proto_var.set(PROTO_FILTERS[0][1])
        if self._scope_var is not None:
            self._scope_var.set(SCOPE_FILTERS[0][1])
        self._refresh_now()

    def _select_preset(self, key):
        self._preset = key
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
            start_ts = parse_period_input(raw_from, ref_now=now)
            end_ts = parse_period_input(raw_to, ref_now=now) if raw_to else now
            if end_ts < start_ts:
                raise ValueError('"Até" deve ser maior ou igual a "De"')
        except ValueError as exc:
            if self._period_err_lbl is not None:
                self._period_err_lbl.config(text=str(exc))
            return
        if self._period_err_lbl is not None:
            self._period_err_lbl.config(text='')
        self._custom_start = start_ts
        self._custom_end = end_ts if raw_to else None
        self._preset = 'custom'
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
            text = f'{heading}{arrow}' if sort_key == self._sort_by else heading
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
        tree.column('kind', width=scaled_px(76, s, minimum=60), anchor='center', stretch=False)
        tree.column('display', width=scaled_px(170, s, minimum=120), anchor='w', stretch=False)
        tree.column('state', width=scaled_px(108, s, minimum=90), anchor='center', stretch=False)
        tree.column('target', width=scaled_px(360, s, minimum=220), anchor='w', stretch=True)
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

    # -- Table rendering & selection ------------------------------------------
    def _refresh_now(self):
        if self.window is None or not self.window.winfo_exists() or self._tree is None:
            return
        now = self.clock()
        start_ts, end_ts, preset_live, period_label = compute_window_bounds(
            self._preset, self._custom_start, self._custom_end, now=now,
        )
        live_only = preset_live or (self._state_filter == 'active')
        query_sort = 'total_bytes' if self._sort_by == 'firewall' else self._sort_by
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

        # Attach Firewall status to each row.
        rows = []
        for r in report['rows']:
            fw_code, fw_label, ip_rule, app_rules = row_firewall_status(
                r, self._fw_by_ip, self._fw_by_app_path, self._fw_by_app_name,
            )
            r_copy = dict(r)
            r_copy['fw_status'] = fw_code
            r_copy['fw_label'] = fw_label
            r_copy['fw_ip_rule'] = ip_rule
            r_copy['fw_app_rules'] = app_rules
            rows.append(r_copy)

        if self._state_filter == 'history':
            rows = [r for r in rows if not r['active']]
        elif self._state_filter == 'blocked':
            rows = [r for r in rows if r['fw_status'] in ('blocked', 'disabled')]

        if self._sort_by == 'firewall':
            rank = {'blocked': 2, 'disabled': 1, 'none': 0}
            rows.sort(
                key=lambda r: (rank.get(r['fw_status'], 0), r['total_bytes'], r['ip']),
                reverse=bool(self._sort_desc),
            )

        report = dict(report, rows=rows)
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
        q_txt = ('  ·  ' + ' · '.join(extras)) if extras else ''
        summary_text = (
            f"{period_label}   |   IPs: {len(report['rows'])} ({s['active_ips']} ativos)   "
            f"|   IPv4: {s['ipv4_count']}  IPv6: {s['ipv6_count']}   "
            f"|   Agora: ↓ {format_rate_bps(s['live_rx_bps'])}  ↑ {format_rate_bps(s['live_tx_bps'])}   "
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
            if r['active'] and (r['live_rx_bps'] > 0 or r['live_tx_bps'] > 0):
                live_str = f"↓{format_rate_bps(r['live_rx_bps'])} ↑{format_rate_bps(r['live_tx_bps'])}"
            elif r['active']:
                live_str = '0 B/s'
            else:
                live_str = '--'
            dur_str = format_duration(r.get('connected_s'))
            if r.get('session_count', 0) > 1:
                dur_str += f" ({r['session_count']}x)"
            last_str = format_timestamp(r.get('last_seen'))

            vals = (
                ip, r.get('fw_label', '--'), fam, protos, state_str, r.get('origin', ''),
                procs_str, ports_str, asn_str, ptr_str,
                live_str, format_bytes(r.get('rx_bytes')), format_bytes(r.get('tx_bytes')),
                format_bytes(r.get('total_bytes')), dur_str, last_str,
            )
            fw_status = r.get('fw_status', 'none')
            if fw_status == 'blocked':
                tag = 'blocked_even' if idx % 2 == 0 else 'blocked_odd'
            elif fw_status == 'disabled':
                tag = 'disabled_even' if idx % 2 == 0 else 'disabled_odd'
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

        left, mid, right, remarks, sources = format_detail_sections(row)
        state_lbl = 'ATIVA AGORA' if row['active'] else 'HISTÓRICO'
        fw_tag = ''
        if row.get('fw_status') == 'blocked':
            fw_tag = f"   [{row.get('fw_label', '⛔ BLOQUEADO')}]"
        elif row.get('fw_status') == 'disabled':
            fw_tag = '   [⏸ REGRA DESABILITADA]'
        self._detail_title.config(
            text=f"{row['ip']}   [{row['family'].upper()}]   [{state_lbl}]{fw_tag}   ·   {row.get('origin', '')}"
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
        left, mid, right, remarks, sources = format_detail_sections(row)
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
            export_report_html(path, self._last_report, period_label=self._last_period_label)
            if messagebox.askyesno(self.title, f'Relatório HTML salvo em:\n{path}\n\nDeseja abrir agora?',
                                   parent=self.window):
                try:
                    os.startfile(path)
                except OSError:
                    pass
        except OSError as exc:
            messagebox.showerror(self.title, f'Erro ao salvar HTML:\n{exc}', parent=self.window)
